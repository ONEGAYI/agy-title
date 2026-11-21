#!/usr/bin/env python3
"""Antigravity 话题自动命名入口；Stop Hook 立即派生后台 Worker 并返回空 JSON。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid

from agv_adapter import AntigravityBackend, resolve_antigravity_home, workspace_dir_from_uris
import file_lock
from model_client import BackendError, ModelSkipped, generate_title, resolve_api_key
from usage_ledger import usage_report, usage_scope

ROOT = Path(__file__).resolve().parents[1]
DEFAULTS = {
    "enabled": True,
    "provider": "gemini",
    "model": "gemini-2.5-flash-lite",
    "base_url": None,
    "api_key_env": None,
    "recent_turns": 5,
    "max_context_chars": 14000,
    "model_timeout_seconds": 30,
    "max_parallel_workers": 2,
}
EMOJI = ("🎬", "🧩", "🔎", "📝", "📅", "🎨", "⚙️", "💬")
POLICY_VERSION = 1


def data_dir() -> Path:
    override = os.environ.get("AGV_TITLE_DATA")
    if override:
        return Path(override).expanduser()
    return resolve_antigravity_home() / "agv-title"


def read_json(path: Path, default=None) -> dict:
    if not path.exists():
        return {} if default is None else default
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("JSON 文件必须是对象")
    return value


def atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(filename, path)
    finally:
        if os.path.exists(filename):
            os.unlink(filename)


def load_config(root: Path) -> dict:
    config = DEFAULTS | read_json(root / "config.json")
    if not isinstance(config["enabled"], bool):
        raise ValueError("enabled 必须是布尔值")
    if config["provider"] not in ("gemini", "openai_compat"):
        raise ValueError("provider 必须是 gemini 或 openai_compat")
    for key, lower, upper in (
        ("recent_turns", 3, 5),
        ("max_context_chars", 3000, 20000),
        ("model_timeout_seconds", 10, 110),
        ("max_parallel_workers", 1, 8),
    ):
        if type(config[key]) is not int or not lower <= config[key] <= upper:
            raise ValueError(f"{key} 必须在 {lower}～{upper} 之间")
    if not isinstance(config["model"], str) or not config["model"].strip():
        raise ValueError("model 不能为空")
    return config


def valid_id(value: str) -> str:
    return str(uuid.UUID(value))


@contextmanager
def thread_lock(root: Path, conversation_id: str, wait_seconds: float = 0):
    path = root / "locks" / (conversation_id + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                file_lock.acquire(stream)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        try:
            yield True
        finally:
            file_lock.release(stream)


@contextmanager
def worker_slot(root: Path, limit: int, wait_seconds: float):
    deadline = time.monotonic() + wait_seconds
    while True:
        for index in range(limit):
            with thread_lock(root / "worker-pool", str(index)) as acquired:
                if acquired:
                    yield True
                    return
        if time.monotonic() >= deadline:
            yield False
            return
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))


def limited_title(root: Path, config: dict, context: dict, *, before_model=None) -> tuple[dict, dict]:
    deadline = time.monotonic() + config["model_timeout_seconds"]
    with worker_slot(root, config["max_parallel_workers"], config["model_timeout_seconds"]) as acquired:
        remaining = deadline - time.monotonic()
        if not acquired or remaining <= 0:
            raise BackendError("后台命名并发已满；本次保留原标题")
        return generate_title(
            {**config, "model_timeout_seconds": remaining},
            context,
            ROOT,
            before_model=before_model,
        )


def state_path(root: Path, conversation_id: str) -> Path:
    return root / "threads" / (conversation_id + ".json")


def audit(root: Path, conversation_id: str, result: dict) -> None:
    path = root / "logs" / (conversation_id + ".jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size > 256 * 1024:
        os.replace(path, path.with_suffix(".previous.jsonl"))
    entry = {"time": int(time.time()), **result}
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")


def project_hint(conv: dict) -> str:
    cwd = conv.get("cwd")
    if not cwd:
        return ""
    path = Path(cwd)
    if path == Path.home() or path.parent.name.lower() in ("users", "home"):
        return ""
    name = path.name
    if name.lower() in ("desktop", "documents", "downloads", "tmp", "project", "projects"):
        return ""
    return name[:64] if re.fullmatch(r"[\w .-]{1,64}", name) else ""


def conflicting_titles(root: Path, conversation_id: str, candidate: str, scope_key: str = "") -> list[str]:
    conflicts = set()
    threads_dir = root / "threads"
    if not threads_dir.is_dir():
        return []
    for path in threads_dir.glob("*.json"):
        if path.stem == conversation_id:
            continue
        try:
            state = read_json(path)
        except (ValueError, OSError):
            continue
        if state.get("scope_key", "") != scope_key:
            continue
        other = state.get("last_seen_title")
        if other == candidate:
            conflicts.add(other)
    return sorted(conflicts)


def snapshot(conv: dict, config: dict) -> dict:
    turns = conv.get("turns", [])
    effective = [t for t in turns if any(m.get("role") == "user" and m.get("text") for m in t.get("messages", []))]
    title = conv.get("name") or ""
    selected = effective[-config["recent_turns"]:]
    budget = config["max_context_chars"]
    per_message = max(200, (budget - 2000) // max(1, sum(len(t["messages"]) for t in selected)))
    recent = [
        {
            "id": t["id"],
            "messages": [
                {"role": m["role"], "text": m["text"][:min(per_message, 1200 if m["role"] == "user" else 500)]}
                for m in t["messages"]
            ],
        }
        for t in selected
    ]
    original = ""
    if effective:
        original = next(m["text"] for m in effective[0]["messages"] if m["role"] == "user")[:800]
    latest_id = turns[-1]["id"] if turns else None
    context = {
        "current_title": title,
        "project_hint": project_hint(conv),
        "original_goal": original,
        "recent_turns": recent,
    }
    signature = json.dumps(
        {
            "policy_version": POLICY_VERSION,
            "project_hint": context["project_hint"],
            "latest_id": latest_id,
            "effective": selected,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    fingerprint = hashlib.sha256(signature.encode()).hexdigest()
    scope_key = hashlib.sha256(str(conv["cwd"]).encode()).hexdigest() if conv.get("cwd") else ""
    return {
        "title": title,
        "latest_id": latest_id,
        "fingerprint": fingerprint,
        "context": context,
        "has_messages": bool(effective),
        "scope_key": scope_key,
    }


def validate_candidate(candidate: dict, current_title: str) -> dict:
    if not isinstance(candidate, dict) or set(candidate) != {"action", "title", "reason"}:
        raise ValueError("模型输出字段无效")
    if candidate["action"] not in ("rename", "keep") or not all(
        isinstance(candidate[k], str) for k in ("title", "reason")
    ):
        raise ValueError("模型输出类型无效")
    if candidate["action"] == "keep":
        candidate = {**candidate, "title": current_title}
    else:
        title = candidate["title"]
        if title != title.strip() or not 4 <= len(title) <= 48:
            raise ValueError("标题长度或空白无效")
        if not any(title.startswith(e + " ") for e in EMOJI):
            raise ValueError("标题缺少允许的类别 emoji")
        body = title.split(" ", 1)[1]
        if body.count("｜") != 1 or "|" in body:
            raise ValueError("标题必须采用对象｜目标结构")
        if any(not part or part != part.strip() for part in body.split("｜")):
            raise ValueError("标题对象与目标不能为空或带边缘空格")
        if (
            not body.strip()
            or any(e in body for e in EMOJI)
            or any(0x1F000 <= ord(c) <= 0x1FAFF or 0x2600 <= ord(c) <= 0x27BF for c in body)
        ):
            raise ValueError("标题正文无效或包含多个类别 emoji")
        if any(unicodedata.category(c).startswith("C") for c in title):
            raise ValueError("标题含控制字符")
        if re.search(r"[A-Za-z]:[\\/]|\\\\", title):
            raise ValueError("标题含 Windows 绝对路径")
        if any(x in title for x in ("\n", "\r", "`", "https://", "http://", "@", "/Users/", "sk-")):
            raise ValueError("标题含不允许的格式或私人信息")
    return {**candidate, "reason": candidate["reason"][:300]}


def confirmation_only(conv: dict, state: dict, config: dict) -> int:
    if state.get("policy_version") != POLICY_VERSION or not state.get("last_fingerprint"):
        return 0
    current = conv.get("name") or ""
    try:
        validate_candidate({"action": "rename", "title": current, "reason": ""}, current)
    except ValueError:
        return 0
    turns = conv.get("turns", [])
    index = next((i for i, t in enumerate(turns) if t["id"] == state.get("last_turn_id")), None)
    if index is None:
        return 0
    pending = turns[index + 1:]
    if not pending or len(pending) + state.get("confirmation_skips", 0) > 2:
        return 0
    if snapshot({**conv, "turns": turns[:index + 1]}, config)["fingerprint"] != state["last_fingerprint"]:
        return 0
    allowed = {"好", "好的", "可以", "收到", "谢谢", "继续", "ok", "okay", "thanks", "thank you", "continue"}
    for turn in pending:
        users = [m for m in turn.get("messages", []) if m.get("role") == "user"]
        if not users:
            return 0
        for message in users:
            raw = message.get("text", "")
            if raw.strip(" \t\r\n.!。！").casefold() not in allowed:
                return 0
    return len(pending)


def ensure_title_active(conversation_id: str, root: Path) -> None:
    if not load_config(root)["enabled"]:
        raise ModelSkipped("disabled")
    if read_json(state_path(root, conversation_id)).get("locked"):
        raise ModelSkipped("locked")


def process_conversation(
    backend: AntigravityBackend,
    generator,
    conversation_id: str,
    root: Path,
    config: dict,
    *,
    apply: bool = False,
    transcript_path: str | None = None,
    cwd: str | None = None,
    wait_for_lock: bool = False,
) -> dict:
    with usage_scope(root, "naming", conversation_id) as accounting:
        result = _process_conversation(
            backend,
            generator,
            conversation_id,
            root,
            config,
            apply=apply,
            transcript_path=transcript_path,
            cwd=cwd,
            wait_for_lock=wait_for_lock,
        )
        accounting.outcome = result["status"]
        return result


def _process_conversation(
    backend: AntigravityBackend,
    generator,
    conversation_id: str,
    root: Path,
    config: dict,
    *,
    apply: bool = False,
    transcript_path: str | None = None,
    cwd: str | None = None,
    wait_for_lock: bool = False,
) -> dict:
    conversation_id = valid_id(conversation_id)
    if not config["enabled"]:
        return {"status": "disabled"}
    wait_seconds = config["model_timeout_seconds"] * 2 + 20 if wait_for_lock else 0
    with thread_lock(root, conversation_id, wait_seconds) as acquired:
        if not acquired:
            return {"status": "busy"}
        path = state_path(root, conversation_id)
        state = read_json(path)
        conv = backend.read(conversation_id, transcript_path=transcript_path, cwd=cwd)
        if conv.get("is_subagent"):
            return {"status": "subagent_skipped"}
        before = snapshot(conv, config)
        if not before["has_messages"]:
            return {"status": "empty"}
        if state.get("pending_title") == before["title"]:
            state.update(last_seen_title=before["title"], last_generated_title=before["title"])
            state.pop("pending_title", None)
            if apply:
                atomic_json(path, state)
        established = bool(state.get("last_fingerprint") or state.get("last_generated_title"))
        if state.get("locked") and state.get("lock_reason") == "检测到外部改名" and not established:
            state.update(locked=False, lock_reason="首次标题尚未建立稳定基线")
            if apply:
                atomic_json(path, state)
                audit(root, conversation_id, {"status": "initial_baseline_recovered"})
        if state.get("locked"):
            return {"status": "locked", "title": before["title"]}
        if established and "last_seen_title" in state and state["last_seen_title"] != before["title"]:
            if apply:
                state.update(locked=True, lock_reason="检测到外部改名", last_seen_title=before["title"])
                atomic_json(path, state)
            return {"status": "manual_title", "title": before["title"]}
        if state.get("last_fingerprint") == before["fingerprint"]:
            return {"status": "unchanged", "title": before["title"]}
        skipped = confirmation_only(conv, state, config)
        try:
            ensure_title_active(conversation_id, root)
            if skipped:
                candidate, usage = {
                    "action": "keep",
                    "title": before["title"],
                    "reason": "新增内容仅为确认，保留稳定标题",
                }, {}
            else:
                candidate, usage = generator(before["context"])
        except ModelSkipped as exc:
            return {"status": exc.status}
        candidate = validate_candidate(candidate, before["title"])
        conflicts = conflicting_titles(root, conversation_id, candidate["title"], before["scope_key"])
        if candidate["action"] == "rename" and conflicts:
            try:
                ensure_title_active(conversation_id, root)
                candidate, retry_usage = generator({
                    **before["context"],
                    "conflicting_titles": conflicts,
                    "naming_feedback": "候选与已记录任务重名。用对话里真实的项目、模块或内容主题区分；无法区分就保留原名，不编造编号。",
                })
            except ModelSkipped as exc:
                return {"status": exc.status, "usage": usage}
            candidate = validate_candidate(candidate, before["title"])
            usage = {key: usage.get(key, 0) + retry_usage.get(key, 0) for key in usage.keys() | retry_usage.keys()}
            if candidate["action"] == "rename" and conflicting_titles(root, conversation_id, candidate["title"], before["scope_key"]):
                return {"status": "ambiguous_title", "title": before["title"], "usage": usage}
        result = {"status": "preview", **candidate, "usage": usage}
        if skipped:
            result["skip_reason"] = "confirmation_only"
        if not apply:
            return result
        if not load_config(root)["enabled"]:
            return {"status": "disabled"}
        if read_json(path).get("locked"):
            return {"status": "locked"}
        after = snapshot(backend.read(conversation_id, transcript_path=transcript_path, cwd=cwd), config)
        if after["title"] != before["title"] or after["fingerprint"] != before["fingerprint"]:
            return {"status": "stale_result"}
        state.update(
            last_seen_title=before["title"],
            last_turn_id=before["latest_id"],
            scope_key=before["scope_key"],
            updated_at=int(time.time()),
            policy_version=POLICY_VERSION,
            confirmation_skips=state.get("confirmation_skips", 0) + skipped if skipped else 0,
        )
        if candidate["action"] == "rename" and candidate["title"] != before["title"]:
            state["pending_title"] = candidate["title"]
            atomic_json(path, state)
            backend.rename(conversation_id, candidate["title"])
            verified = snapshot(backend.read(conversation_id, transcript_path=transcript_path, cwd=cwd), config)
            if verified["title"] != candidate["title"]:
                raise BackendError("标题写入后核验不一致")
            state.update(last_seen_title=candidate["title"], last_generated_title=candidate["title"])
            state.pop("pending_title", None)
            result["status"] = "renamed"
            result["verification"] = "sqlite_db_only"
        else:
            result["status"] = "kept"
        state["last_fingerprint"] = before["fingerprint"]
        atomic_json(path, state)
        audit(root, conversation_id, result)
        return result


def spawn_detached_worker(event: dict, root: Path) -> None:
    """派生脱离终端的后台 Worker，避免阻塞 Antigravity 同步 Stop Hook。"""
    root.mkdir(parents=True, exist_ok=True)
    tmp_dir = root / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fd, event_file = tempfile.mkstemp(prefix="hook-", suffix=".json", dir=tmp_dir)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(event, stream, ensure_ascii=False)
    env = os.environ.copy()
    env["AGV_TITLE_WORKER"] = "1"
    cmd = [sys.executable, "-X", "utf8", str(Path(__file__).resolve()), "worker", "--event-file", event_file]
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NO_WINDOW
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)


def doctor(root: Path, config: dict, conversation_id: str | None = None) -> dict:
    agv_home = resolve_antigravity_home()
    db_path = agv_home / "conversation_summaries.db"
    output: dict = {
        "python": sys.version.split()[0],
        "agv_home": str(agv_home),
        "db_exists": db_path.is_file(),
        "data_dir": str(root),
        "config": config,
    }
    try:
        resolve_api_key(config)
        output["api_key"] = "configured"
    except BackendError as exc:
        output["api_key"] = f"missing ({exc})"
    plugin_install = Path.home() / ".gemini" / "config" / "plugins" / "agv-title" / "hooks.json"
    output["plugin_installed"] = plugin_install.is_file()
    if conversation_id:
        backend = AntigravityBackend(agv_home)
        conv = backend.read(valid_id(conversation_id))
        snap = snapshot(conv, config)
        output["conversation"] = {
            "title": snap["title"],
            "latest_id": snap["latest_id"],
            "has_messages": snap["has_messages"],
            "is_subagent": conv.get("is_subagent", False),
            "transcript_found": bool(conv.get("transcript_path")),
        }
    return output


def install_plugin(target_dir: Path | None = None) -> dict:
    dest = target_dir or (Path.home() / ".gemini" / "config" / "plugins" / "agv-title")
    dest.mkdir(parents=True, exist_ok=True)
    for rel in ("plugin.json", "LICENSE", "README.md"):
        src = ROOT / rel
        if src.is_file():
            shutil.copy2(src, dest / rel)
    for folder in ("prompts", "scripts", "skills"):
        src_dir = ROOT / folder
        if src_dir.is_dir():
            shutil.copytree(
                src_dir,
                dest / folder,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
    hook_cmd = "py -3 -X utf8 scripts/agv_title.py hook" if sys.platform == "win32" else "python3 -X utf8 scripts/agv_title.py hook"
    hooks_payload = {
        "agv-title": {
            "Stop": [
                {
                    "type": "command",
                    "command": hook_cmd,
                    "timeout": 10,
                }
            ]
        }
    }
    atomic_json(dest / "hooks.json", hooks_payload)
    return {"status": "installed", "target": str(dest), "hook_command": hook_cmd}


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="独立模型驱动的 Antigravity 话题命名")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("hook", help="读取 Stop Hook stdin；派生后台 Worker 并立即返回空 JSON")
    p = sub.add_parser("worker", help="后台执行命名任务")
    p.add_argument("--event-file", required=True)
    p = sub.add_parser("doctor", help="只读检查运行环境")
    p.add_argument("--conversation")
    sub.add_parser("status", help="显示配置和本地记录数量")
    sub.add_parser("usage", help="汇总独立模型用量")
    sub.add_parser("pause", help="暂停自动命名")
    sub.add_parser("resume", help="恢复自动命名")
    p = sub.add_parser("install", help="安装或同步插件到 ~/.gemini/config/plugins/agv-title")
    p.add_argument("--target")
    p = sub.add_parser("configure", help="配置独立命名模型与 API 服务")
    p.add_argument("--provider", choices=("gemini", "openai_compat"))
    p.add_argument("--model")
    p.add_argument("--base-url")
    p.add_argument("--api-key-env")
    p.add_argument("--timeout", type=int)
    for name in ("rename", "lock", "unlock"):
        p = sub.add_parser(name)
        p.add_argument("conversation_id")
        if name == "rename":
            p.add_argument("--apply", action="store_true", help="写入；省略时只预览")
            p.add_argument("--transcript", help="显式指定 transcript.jsonl 路径")
    args = parser.parse_args()
    root = data_dir()
    is_hook = args.command == "hook"
    try:
        if sys.version_info < (3, 10):
            raise BackendError("需要 Python 3.10 或更新版本")
        config = load_config(root)
        if is_hook:
            if os.environ.get("AGV_TITLE_WORKER") == "1" or not config["enabled"]:
                print("{}")
                return 0
            raw = sys.stdin.read(1024 * 1024).strip()
            if not raw:
                print("{}")
                return 0
            event = json.loads(raw)
            if (
                event.get("hookEventName") != "Stop"
                or event.get("continuationActive")
                or event.get("terminationReason") not in (None, "", "NO_TOOL_CALL")
            ):
                print("{}")
                return 0
            valid_id(event["conversationId"])
            spawn_detached_worker(event, root)
            print("{}")
            return 0
        if args.command == "worker":
            event_path = Path(args.event_file)
            try:
                event = json.loads(event_path.read_text(encoding="utf-8"))
            finally:
                try:
                    event_path.unlink(missing_ok=True)
                except OSError:
                    pass
            cid = valid_id(event["conversationId"])
            cwd = event.get("cwd") or (
                workspace_dir_from_uris(json.dumps(event.get("workspacePaths") or []))
            )
            backend = AntigravityBackend()
            res = process_conversation(
                backend,
                lambda ctx: limited_title(root, config, ctx, before_model=lambda: ensure_title_active(cid, root)),
                cid,
                root,
                config,
                apply=True,
                transcript_path=event.get("transcriptPath"),
                cwd=cwd,
                wait_for_lock=True,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.command in ("pause", "resume", "configure"):
            config_path = root / "config.json"
            changes = read_json(config_path)
            if args.command in ("pause", "resume"):
                changes["enabled"] = args.command == "resume"
            else:
                if args.provider:
                    changes["provider"] = args.provider
                if args.model:
                    changes["model"] = args.model.strip()
                if args.base_url is not None:
                    changes["base_url"] = args.base_url.strip() or None
                if args.api_key_env is not None:
                    changes["api_key_env"] = args.api_key_env.strip() or None
                if args.timeout is not None:
                    changes["model_timeout_seconds"] = args.timeout
            atomic_json(config_path, changes)
            print(json.dumps(load_config(root), ensure_ascii=False, indent=2))
            return 0
        if args.command == "status":
            threads = list((root / "threads").glob("*.json")) if (root / "threads").is_dir() else []
            print(json.dumps({"config": config, "data_dir": str(root), "tracked_conversations": len(threads)}, ensure_ascii=False, indent=2))
            return 0
        if args.command == "usage":
            print(json.dumps(usage_report(root), ensure_ascii=False, indent=2))
            return 0
        if args.command == "doctor":
            print(json.dumps(doctor(root, config, args.conversation), ensure_ascii=False, indent=2))
            return 0
        if args.command == "install":
            print(json.dumps(install_plugin(Path(args.target) if args.target else None), ensure_ascii=False, indent=2))
            return 0
        if args.command in ("lock", "unlock"):
            cid = valid_id(args.conversation_id)
            with thread_lock(root, cid, 5) as acquired:
                if not acquired:
                    raise BackendError("会话正忙，请稍后重试")
                p = state_path(root, cid)
                state = read_json(p)
                if args.command == "lock":
                    state.update(locked=True, lock_reason="manual_lock")
                else:
                    state.update(locked=False, lock_reason="")
                atomic_json(p, state)
                print(json.dumps({"status": args.command + "ed", "conversation_id": cid}, ensure_ascii=False))
            return 0
        if args.command == "rename":
            cid = valid_id(args.conversation_id)
            backend = AntigravityBackend()
            res = process_conversation(
                backend,
                lambda ctx: limited_title(root, config, ctx, before_model=lambda: ensure_title_active(cid, root)),
                cid,
                root,
                config,
                apply=args.apply,
                transcript_path=args.transcript,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
    except Exception as exc:
        if is_hook:
            print("{}")
            return 0
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
