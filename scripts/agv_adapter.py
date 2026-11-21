"""Antigravity 存储与 Transcript 适配器：读取 transcript.jsonl，读写 conversation_summaries.db。"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import unquote, urlparse

from model_client import BackendError


def resolve_antigravity_home() -> Path:
    override = os.environ.get("AGV_TITLE_AGV_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".gemini" / "antigravity"


def resolve_transcript_path(agv_home: Path, conversation_id: str, explicit_path: str | None = None) -> Path | None:
    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            return p
    for sub in ("antigravity", "antigravity-cli", "antigravity-ide"):
        base = agv_home.parent / sub if sub != "antigravity" else agv_home
        candidate = base / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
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
    """将 transcript.jsonl 解析为按用户消息切分的轮次列表。"""
    if not transcript_path or not transcript_path.is_file():
        return []
    turns: list[dict] = []
    current: dict | None = None
    for raw_line in transcript_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw_line.strip():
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


class AntigravityBackend:
    """读取/更新 Antigravity 本地 conversation_summaries.db 与 transcript.jsonl。"""

    def __init__(self, agv_home: Path | None = None):
        self.agv_home = agv_home or resolve_antigravity_home()
        self.db_path = self.agv_home / "conversation_summaries.db"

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
                       parent_conversation_id, nesting_depth, status, last_modified_time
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
        }

    def is_subagent(self, conversation_id: str) -> bool:
        summary = self.get_summary(conversation_id)
        if not summary:
            return False
        return bool(summary["parent_conversation_id"]) or int(summary["nesting_depth"]) > 0

    def read(self, conversation_id: str, *, transcript_path: str | None = None, cwd: str | None = None) -> dict:
        summary = self.get_summary(conversation_id)
        t_path = resolve_transcript_path(self.agv_home, conversation_id, transcript_path)
        turns = parse_transcript_turns(t_path) if t_path else []
        effective_cwd = cwd or (workspace_dir_from_uris(summary["workspace_uris"]) if summary else "")
        return {
            "id": conversation_id,
            "name": summary["title"] if summary else "",
            "cwd": effective_cwd,
            "turns": turns,
            "is_subagent": self.is_subagent(conversation_id),
            "transcript_path": str(t_path) if t_path else "",
        }

    def rename(self, conversation_id: str, new_title: str) -> None:
        with closing(self._connect(readonly=False)) as conn:
            row = conn.execute(
                "SELECT raw_summary FROM conversation_summaries WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            if row is None:
                raise BackendError(f"会话不存在于数据库中: {conversation_id}")
            patched_blob = patch_raw_summary_title(row[0], new_title)
            conn.execute(
                "UPDATE conversation_summaries SET title = ?, raw_summary = ? WHERE conversation_id = ?",
                (new_title, patched_blob, conversation_id),
            )
            # 同步更新 FTS5 索引（仅更新有非空 title 或首条记录的索引，保持检索一致）
            fts_rows = conn.execute(
                "SELECT rowid, title FROM conversations_fts WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchall()
            for rowid, old_fts_title in fts_rows:
                if old_fts_title or len(fts_rows) == 1:
                    conn.execute(
                        "UPDATE conversations_fts SET title = ? WHERE rowid = ?",
                        (new_title, rowid),
                    )
            conn.commit()
