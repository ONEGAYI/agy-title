"""Antigravity 存储、Language Server RPC 与 Transcript 适配器。"""
from __future__ import annotations

from contextlib import closing
import ctypes
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import urllib.error
from urllib.parse import unquote, urlparse
import urllib.request

EPHEMERAL_WORKER_TAG = "agy-title-worker"
EPHEMERAL_WORKER_TITLE = "__agy_title_worker__"
EPHEMERAL_MARKER = "[AGY_TITLE_INTERNAL_WORKER]"

_TRANSCRIPT_MARKERS = ('"USER_INPUT"', '"USER_EXPLICIT"', '"PLANNER_RESPONSE"')
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class BackendError(RuntimeError):
    pass


class ModelSkipped(BackendError):
    """调用前发现状态已改变；不是模型失败，也不自动重试。"""

    def __init__(self, status: str):
        super().__init__(status)
        self.status = status


def resolve_antigravity_home() -> Path:
    override = os.environ.get("AGY_TITLE_HOME") or os.environ.get("AGV_TITLE_AGV_HOME")
    if override:
        return Path(override).expanduser()
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    if app_data:
        p = Path(app_data).expanduser()
        if p.name == "antigravity" or (p / "conversation_summaries.db").is_file():
            return p
    return Path.home() / ".gemini" / "antigravity"


def resolve_transcript_path(agy_home: Path, conversation_id: str, explicit_path: str | None = None) -> Path | None:
    if explicit_path:
        p = Path(explicit_path)
        if p.name == "transcript.jsonl":
            full_sibling = p.with_name("transcript_full.jsonl")
            if full_sibling.is_file():
                return full_sibling
        if p.is_file():
            return p
    for sub in ("antigravity", "antigravity-cli", "antigravity-ide"):
        base = agy_home.parent / sub if sub != "antigravity" else agy_home
        logs_dir = base / "brain" / conversation_id / ".system_generated" / "logs"
        for filename in ("transcript_full.jsonl", "transcript.jsonl"):
            candidate = logs_dir / filename
            if candidate.is_file():
                return candidate
    return None


def clean_text(text: str) -> str:
    """剔除宿主注入的元数据标签与附件块，保留真实用户意图与助手回复。"""
    for tag in (
        "in-app-browser-context",
        "environment_context",
        "recommended_plugins",
        "skills_instructions",
        "app-context",
        "skill",
        "ADDITIONAL_METADATA",
        "USER_SETTINGS_CHANGE",
        "SYSTEM_MESSAGE",
    ):
        text = re.sub(r"<" + tag + r"\b[^>]*>[\s\S]*?</" + tag + r">", "", text)
    m = re.search(r"<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>", text)
    if m:
        text = m.group(1)
    request = re.search(r"(?m)^#{1,3} My request:\s*\n", text)
    if request:
        text = text[request.end():]
    return text.strip()


def parse_transcript_turns(transcript_path: Path) -> list[dict]:
    """流式将 transcript(.jsonl/_full.jsonl) 解析为按用户消息切分的轮次列表。"""
    if not transcript_path or not transcript_path.is_file():
        return []
    turns: list[dict] = []
    current: dict | None = None
    with transcript_path.open("r", encoding="utf-8", errors="replace") as stream:
        for raw_line in stream:
            if not raw_line.strip():
                continue
            if not any(marker in raw_line for marker in _TRANSCRIPT_MARKERS):
                continue
            try:
                step = json.loads(raw_line)
            except ValueError:
                continue
            step_type = step.get("type", "")
            source = step.get("source", "")
            step_index = step.get("step_index")
            content = step.get("content") or ""
            if step_type == "USER_INPUT" or source == "USER_EXPLICIT":
                cleaned = clean_text(content)
                if not cleaned:
                    continue
                current = {
                    "id": str(step_index if step_index is not None else len(turns)),
                    "raw_user": content,
                    "messages": [{"role": "user", "text": cleaned}],
                }
                turns.append(current)
            elif step_type == "PLANNER_RESPONSE" and current is not None:
                cleaned = clean_text(content)
                if cleaned:
                    current["messages"].append({"role": "assistant", "text": cleaned})
                    current["id"] = str(step_index if step_index is not None else current["id"])
    return turns


def extract_last_planner_response(transcript_path: Path) -> tuple[str, dict]:
    """从临时会话的 transcript 中提取最后一条 PLANNER_RESPONSE 的内容与 token 用量。"""
    if not transcript_path or not transcript_path.is_file():
        return "", {}
    last_text = ""
    last_usage: dict = {}
    with transcript_path.open("r", encoding="utf-8", errors="replace") as stream:
        for raw_line in stream:
            if '"PLANNER_RESPONSE"' not in raw_line:
                continue
            try:
                step = json.loads(raw_line)
            except ValueError:
                continue
            if step.get("type") != "PLANNER_RESPONSE":
                continue
            content = (step.get("content") or "").strip()
            if content:
                last_text = content
            in_tok = int(step.get("input_tokens") or 0)
            out_tok = int(step.get("output_tokens") or 0)
            cached = int(step.get("cache_read_tokens") or 0)
            if in_tok or out_tok or cached:
                last_usage = {
                    "input_tokens": in_tok,
                    "cached_input_tokens": cached,
                    "output_tokens": out_tok,
                    "total_tokens": in_tok + out_tok,
                }
    return last_text, last_usage


def _encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val, shift = 0, 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise ValueError("Truncated varint in protobuf")


def _skip_field(buf: bytes, pos: int, wire_type: int) -> int:
    if wire_type == 0:
        _, pos = _read_varint(buf, pos)
        return pos
    if wire_type == 1:
        return pos + 8
    if wire_type == 2:
        length, pos = _read_varint(buf, pos)
        return pos + length
    if wire_type == 5:
        return pos + 4
    raise ValueError(f"Unsupported protobuf wire type: {wire_type}")


def _patch_field1_string(buf: bytes, new_text: str) -> bytes:
    """无损替换 protobuf 消息中 field 1 (string) 的值，保持其余字段原样不变。"""
    encoded = new_text.encode("utf-8")
    new_field1 = b"\x0a" + _encode_varint(len(encoded)) + encoded
    out = bytearray()
    pos = 0
    replaced = False
    while pos < len(buf):
        start = pos
        tag, pos = _read_varint(buf, pos)
        fn, wt = tag >> 3, tag & 7
        end = _skip_field(buf, pos, wt)
        if fn == 1 and wt == 2:
            if not replaced:
                out.extend(new_field1)
                replaced = True
        else:
            out.extend(buf[start:end])
        pos = end
    if not replaced:
        return new_field1 + bytes(out)
    return bytes(out)


def patch_raw_summary_title(blob: bytes | None, new_title: str) -> bytes | None:
    """更新 raw_summary protobuf 中顶层 field 1 与嵌套 field 15.1 的标题。"""
    if not blob:
        return blob
    encoded = new_title.encode("utf-8")
    new_field1 = b"\x0a" + _encode_varint(len(encoded)) + encoded
    out = bytearray()
    pos = 0
    replaced_top = False
    while pos < len(blob):
        start = pos
        tag, pos = _read_varint(blob, pos)
        fn, wt = tag >> 3, tag & 7
        if fn == 1 and wt == 2:
            length, val_start = _read_varint(blob, pos)
            pos = val_start + length
            if not replaced_top:
                out.extend(new_field1)
                replaced_top = True
        elif fn == 15 and wt == 2:
            length, val_start = _read_varint(blob, pos)
            nested = blob[val_start:val_start + length]
            pos = val_start + length
            patched_nested = _patch_field1_string(nested, new_title)
            out.extend(_encode_varint((15 << 3) | 2))
            out.extend(_encode_varint(len(patched_nested)))
            out.extend(patched_nested)
        else:
            end = _skip_field(blob, pos, wt)
            out.extend(blob[start:end])
            pos = end
    if not replaced_top:
        return new_field1 + bytes(out)
    return bytes(out)


def workspace_dir_from_uris(workspace_uris: str) -> str:
    if not workspace_uris:
        return ""
    try:
        parsed = json.loads(workspace_uris) if workspace_uris.startswith("[") else [workspace_uris]
    except ValueError:
        parsed = [workspace_uris]
    for uri in parsed:
        if isinstance(uri, str) and uri.startswith("file://"):
            p = unquote(urlparse(uri).path)
            if len(p) >= 3 and p[0] == "/" and p[2] == ":":
                p = p[1:]
            return p
        if isinstance(uri, str) and uri:
            return uri
    return ""


def _is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = kernel32.GetLastError()
            return err == 5  # ERROR_ACCESS_DENIED 表示进程存在但无权打开
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class LanguageServerClient:
    """与本机 Antigravity Language Server 通信的 Connect HTTP+JSON 客户端。"""

    def __init__(self, address: str, csrf_token: str, *, source: str = "env"):
        self.address = address.strip().removeprefix("http://").removeprefix("https://").rstrip("/")
        self.csrf_token = csrf_token.strip()
        self.source = source

    def _call(
        self,
        path: str,
        payload: dict | None = None,
        *,
        method: str = "POST",
        timeout: float = 5.0,
        allow_not_found: bool = False,
    ) -> dict | None:
        url = f"http://{self.address}/{path.lstrip('/')}"
        headers = {}
        body: bytes | None = None
        if method == "POST":
            headers = {
                "Content-Type": "application/json",
                "Connect-Protocol-Version": "1",
                "x-antigravity-csrf-token": self.csrf_token,
            }
            body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except OSError:
                pass
            if allow_not_found and (exc.code == 404 or "not_found" in detail.lower()):
                return None
            raise BackendError(f"Language Server RPC HTTP {exc.code} ({path}): {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise BackendError(f"Language Server RPC 调用失败 ({path}): {exc}") from exc

    def healthz(self, timeout: float = 1.5) -> bool:
        url = f"http://{self.address}/healthz"
        req = urllib.request.Request(url, method="GET")
        try:
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
                return 200 <= resp.status < 300
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
            return False

    def get_conversation(self, conversation_id: str, *, timeout: float = 5.0) -> dict | None:
        data = self._call(
            "product.v1.ConversationService/GetConversation",
            {"conversationId": conversation_id},
            timeout=timeout,
            allow_not_found=True,
        )
        if data is None:
            return None
        return data.get("conversation") if isinstance(data.get("conversation"), dict) else data

    def update_title(self, conversation_id: str, new_title: str, *, timeout: float = 5.0) -> dict:
        data = self._call(
            "product.v1.ConversationService/UpdateConversation",
            {"conversationId": conversation_id, "annotations": {"title": new_title}},
            timeout=timeout,
        )
        assert data is not None
        return data.get("conversation") if isinstance(data.get("conversation"), dict) else data

    def list_conversations(
        self,
        *,
        project_id: str | None = None,
        page_size: int = 100,
        include_archived: bool = False,
        timeout: float = 5.0,
    ) -> list[dict]:
        payload: dict = {"pageSize": min(max(1, page_size), 100), "includeArchived": include_archived}
        if project_id:
            payload["projectId"] = project_id
        data = self._call("product.v1.ConversationService/ListConversations", payload, timeout=timeout) or {}
        convs = data.get("conversations") or []
        return [c for c in convs if isinstance(c, dict)]

    def create_conversation(
        self,
        prompt: str,
        *,
        model: str = "flash_lite",
        title: str = EPHEMERAL_WORKER_TITLE,
        tags: list[str] | None = None,
        project_id: str | None = None,
        timeout: float = 10.0,
    ) -> dict:
        payload: dict = {
            "title": title,
            "model": model,
            "tags": tags if tags is not None else [EPHEMERAL_WORKER_TAG],
            "prompt": [{"text": prompt}],
        }
        if project_id and project_id != "outside-of-project":
            payload["projectId"] = project_id
        data = self._call("product.v1.ConversationService/CreateConversation", payload, timeout=timeout) or {}
        return data.get("conversation") if isinstance(data.get("conversation"), dict) else data

    def delete_conversation(self, conversation_id: str, *, timeout: float = 5.0) -> None:
        self._call(
            "product.v1.ConversationService/DeleteConversation",
            {"conversationId": conversation_id},
            timeout=timeout,
            allow_not_found=True,
        )

    @classmethod
    def discover(
        cls,
        agy_home: Path,
        *,
        conversation_id: str | None = None,
        timeout: float = 1.5,
    ) -> "LanguageServerClient | None":
        env_addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        env_csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if env_addr and env_csrf:
            client = cls(env_addr, env_csrf, source="env")
            if client.healthz(timeout=timeout):
                return client

        daemon_dir = agy_home / "daemon"
        if not daemon_dir.is_dir():
            return None
        hub_files = sorted(
            daemon_dir.glob("hub_*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        alive_clients: list[LanguageServerClient] = []
        for path in hub_files:
            try:
                info = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            pid = info.get("pid")
            http_port = info.get("httpPort")
            csrf = info.get("csrfToken")
            if not isinstance(http_port, int) or not http_port or not isinstance(csrf, str) or not csrf:
                continue
            if isinstance(pid, int) and not _is_pid_alive(pid):
                continue
            candidate = cls(f"127.0.0.1:{http_port}", csrf, source=f"daemon:{path.name}")
            if candidate.healthz(timeout=timeout):
                alive_clients.append(candidate)

        if not alive_clients:
            return None
        if len(alive_clients) == 1 or not conversation_id:
            return alive_clients[0]
        for client in alive_clients:
            try:
                if client.get_conversation(conversation_id, timeout=timeout) is not None:
                    return client
            except BackendError:
                continue
        return alive_clients[0]


class AntigravityBackend:
    """读取/更新 Antigravity 会话：优先官方 Language Server RPC，辅以本地 DB 与 Transcript。"""

    def __init__(
        self,
        agy_home: Path | None = None,
        *,
        rpc_client: LanguageServerClient | None = None,
        auto_discover_rpc: bool = True,
    ):
        self.agy_home = agy_home or resolve_antigravity_home()
        self.db_path = self.agy_home / "conversation_summaries.db"
        self._explicit_rpc = rpc_client
        self._auto_discover_rpc = auto_discover_rpc
        self._cached_rpc: LanguageServerClient | None = None

    def get_rpc(self, conversation_id: str | None = None) -> LanguageServerClient | None:
        if self._explicit_rpc is not None:
            return self._explicit_rpc
        if self._cached_rpc is not None:
            return self._cached_rpc
        if not self._auto_discover_rpc:
            return None
        client = LanguageServerClient.discover(self.agy_home, conversation_id=conversation_id)
        if client is not None:
            self._cached_rpc = client
        return client

    def _connect(self, *, readonly: bool = True) -> sqlite3.Connection:
        if not self.db_path.is_file():
            raise BackendError(f"未找到 Antigravity 会话数据库: {self.db_path}")
        if readonly:
            return sqlite3.connect(f"file:{self.db_path.as_posix()}?mode=ro", uri=True, timeout=10)
        return sqlite3.connect(str(self.db_path), timeout=10)

    def get_summary(self, conversation_id: str) -> dict | None:
        with closing(self._connect(readonly=True)) as conn:
            row = conn.execute(
                """
                SELECT conversation_id, title, preview, step_count, workspace_uris,
                       parent_conversation_id, nesting_depth, status, last_modified_time, project_id
                FROM conversation_summaries
                WHERE conversation_id = ?
                """,
                (conversation_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "conversation_id": row[0],
            "title": row[1] or "",
            "preview": row[2] or "",
            "step_count": row[3] or 0,
            "workspace_uris": row[4] or "",
            "parent_conversation_id": row[5] or "",
            "nesting_depth": row[6] or 0,
            "status": row[7] or "",
            "last_modified_time": row[8] or "",
            "project_id": row[9] or "",
        }

    def get_summary_safe(self, conversation_id: str) -> dict | None:
        if not self.db_path.is_file():
            return None
        try:
            return self.get_summary(conversation_id)
        except (BackendError, sqlite3.Error):
            return None

    def is_subagent(self, conversation_id: str) -> bool:
        rpc = self.get_rpc(conversation_id)
        if rpc is not None:
            try:
                conv = rpc.get_conversation(conversation_id)
                if conv is not None:
                    meta = conv.get("metadata") or {}
                    if meta.get("parentConversationId"):
                        return True
            except BackendError:
                pass
        summary = self.get_summary_safe(conversation_id)
        if not summary:
            return False
        return bool(summary["parent_conversation_id"]) or int(summary["nesting_depth"]) > 0

    def read(self, conversation_id: str, *, transcript_path: str | None = None, cwd: str | None = None) -> dict:
        rpc = self.get_rpc(conversation_id)
        rpc_conv = None
        if rpc is not None:
            try:
                rpc_conv = rpc.get_conversation(conversation_id)
            except BackendError:
                rpc_conv = None
        summary = self.get_summary_safe(conversation_id)
        t_path = resolve_transcript_path(self.agy_home, conversation_id, transcript_path)
        turns = parse_transcript_turns(t_path) if t_path else []
        effective_cwd = cwd or (workspace_dir_from_uris(summary["workspace_uris"]) if summary else "")

        if rpc_conv is not None:
            meta = rpc_conv.get("metadata") or {}
            annotations = rpc_conv.get("annotations") or {}
            state_obj = rpc_conv.get("state") or {}
            explicit_title = str(annotations.get("title") or "").strip()
            summary_title = str(state_obj.get("summary") or "").strip()
            effective_title = explicit_title or summary_title or (summary["title"] if summary else "")
            tags = [str(t) for t in (meta.get("tags") or [])]
            is_subagent = bool(meta.get("parentConversationId")) or (
                bool(summary and (summary["parent_conversation_id"] or int(summary["nesting_depth"]) > 0))
            )
            is_ephemeral = (EPHEMERAL_WORKER_TAG in tags) or (explicit_title == EPHEMERAL_WORKER_TITLE)
            project_id = str(meta.get("projectId") or "")
            run_state = str(state_obj.get("runState") or "")
            source = "rpc"
        else:
            explicit_title = ""
            summary_title = summary["title"] if summary else ""
            effective_title = summary_title
            tags = []
            is_subagent = bool(summary and (summary["parent_conversation_id"] or int(summary["nesting_depth"]) > 0))
            is_ephemeral = False
            project_id = str(summary.get("project_id") or "") if summary else ""
            run_state = ""
            source = "sqlite"

        return {
            "id": conversation_id,
            "name": effective_title,
            "explicit_title": explicit_title,
            "summary_title": summary_title,
            "cwd": effective_cwd,
            "project_id": project_id,
            "turns": turns,
            "is_subagent": is_subagent,
            "is_ephemeral_worker": is_ephemeral,
            "run_state": run_state,
            "transcript_path": str(t_path) if t_path else "",
            "source": source,
        }

    def list_active_titles(self, *, project_id: str | None = None) -> dict[str, str]:
        rpc = self.get_rpc()
        if rpc is None:
            return {}
        try:
            convs = rpc.list_conversations(project_id=project_id or None, page_size=100)
        except BackendError:
            return {}
        titles: dict[str, str] = {}
        for item in convs:
            cid = str(item.get("id") or "")
            if not cid:
                continue
            annotations = item.get("annotations") or {}
            state_obj = item.get("state") or {}
            title = str(annotations.get("title") or state_obj.get("summary") or "").strip()
            if title:
                titles[cid] = title
        return titles

    def list_conversations(self, *, project_id: str | None = None, limit: int = 30) -> list[dict]:
        """列出可见的非子代理/非临时会话，优先结合 RPC 与本地 SQLite 元数据。"""
        items_by_id: dict[str, dict] = {}
        if self.db_path.is_file():
            try:
                with closing(self._connect(readonly=True)) as conn:
                    rows = conn.execute(
                        """
                        SELECT conversation_id, title, step_count, parent_conversation_id,
                               nesting_depth, status, last_modified_time, project_id, workspace_uris
                        FROM conversation_summaries
                        ORDER BY last_modified_time DESC
                        LIMIT ?
                        """,
                        (max(limit * 3, 100),),
                    ).fetchall()
                for row in rows:
                    cid = str(row[0] or "").strip()
                    title = str(row[1] or "").strip()
                    parent_id = str(row[3] or "").strip()
                    depth = int(row[4] or 0)
                    proj = str(row[7] or "").strip()
                    if not cid or parent_id or depth > 0 or title == EPHEMERAL_WORKER_TITLE:
                        continue
                    if project_id and proj != project_id:
                        continue
                    items_by_id[cid] = {
                        "id": cid,
                        "title": title,
                        "explicit_title": "",
                        "summary_title": title,
                        "step_count": int(row[2] or 0),
                        "status": str(row[5] or ""),
                        "updated_at": str(row[6] or ""),
                        "project_id": proj,
                        "cwd": workspace_dir_from_uris(str(row[8] or "")),
                        "source": "sqlite",
                    }
            except (BackendError, sqlite3.Error):
                pass

        rpc = self.get_rpc()
        if rpc is not None:
            try:
                rpc_convs = rpc.list_conversations(project_id=project_id or None, page_size=100)
            except BackendError:
                rpc_convs = []
            for conv in rpc_convs:
                cid = str(conv.get("id") or "").strip()
                if not cid:
                    continue
                meta = conv.get("metadata") or {}
                annotations = conv.get("annotations") or {}
                state_obj = conv.get("state") or {}
                tags = [str(t) for t in (meta.get("tags") or [])]
                explicit_title = str(annotations.get("title") or "").strip()
                summary_title = str(state_obj.get("summary") or "").strip()
                if meta.get("parentConversationId") or EPHEMERAL_WORKER_TAG in tags or explicit_title == EPHEMERAL_WORKER_TITLE:
                    items_by_id.pop(cid, None)
                    continue
                prev = items_by_id.get(cid) or {}
                eff_title = explicit_title or summary_title or prev.get("title", "")
                items_by_id[cid] = {
                    "id": cid,
                    "title": eff_title,
                    "explicit_title": explicit_title,
                    "summary_title": summary_title,
                    "step_count": prev.get("step_count", 0),
                    "status": str(state_obj.get("runState") or prev.get("status", "")),
                    "updated_at": str(meta.get("updatedAt") or meta.get("lastUpdatedAt") or prev.get("updated_at") or ""),
                    "project_id": str(meta.get("projectId") or prev.get("project_id") or ""),
                    "cwd": prev.get("cwd", ""),
                    "source": "rpc",
                }

        ordered = sorted(
            items_by_id.values(),
            key=lambda item: (item.get("updated_at") or "", 1 if item.get("source") == "rpc" else 0),
            reverse=True,
        )
        return ordered[: max(1, limit)]

    def rename(self, conversation_id: str, new_title: str) -> None:
        rpc = self.get_rpc(conversation_id)
        if rpc is None:
            raise BackendError(
                "未检测到运行中的 Antigravity Language Server，无法通过官方 RPC 更新会话标题；"
                "请保持 Antigravity 运行后再重试"
            )
        rpc.update_title(conversation_id, new_title)
