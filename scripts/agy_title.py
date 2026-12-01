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
import urllib.parse
import uuid

from agy_adapter import (
    EPHEMERAL_MARKER,
    AntigravityBackend,
    BackendError,
    LanguageServerClient,
    ModelSkipped,
    resolve_antigravity_home,
    workspace_dir_from_uris,
)
import file_lock
from model_client import (
    generate_title,
    inspect_agy_models,
    inspect_backend_status,
    inspect_opencode_environment,
    validate_api_key_env_name,
)
from secret_store import delete_secret, describe_secrets, set_secret
from usage_ledger import merge_usage, usage_report, usage_scope

ROOT = Path(__file__).resolve().parents[1]
DEFAULTS = {
    "enabled": True,
    "provider": "agy",
    "model": "flash_lite",
    "base_url": None,
    "api_key_env": None,
    "agy_mode": "auto",
    "agy_bin": None,
    "opencode_wire_api": "auto",
    "opencode_config_path": None,
    "opencode_version": None,
    "opencode_headers": {},
    "reasoning_effort": None,
    "recent_turns": 5,
    "max_context_chars": 14000,
    "model_timeout_seconds": 30,
    "max_parallel_workers": 2,
}
EMOJI = ("🎬", "🧩", "🔎", "📝", "📅", "🎨", "⚙️", "💬")
POLICY_VERSION = 2
MANUAL_LOCK_REASON = "检测到外部改名"
VALID_PROVIDERS = ("agy", "opencode", "gemini", "openai_compat")
GITHUB_REPO = "ONEGAYI/agy-title"
GITHUB_BRANCH = "master"
_README_DOCS_LINK_RE = re.compile(
    r'(!?\[[^\]]*\]\()((?:\./)?docs/[^)\s]+)(\s*(?:"[^"]*"|\'[^\']*\')?\s*\))'
)


def data_dir() -> Path:
    override = os.environ.get("AGY_TITLE_DATA")
    if override:
        return Path(override).expanduser()
    return resolve_antigravity_home() / "agy-title"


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


def validate_config(raw: dict) -> dict:
    # 仅接受 DEFAULTS 白名单键，彻底剥离任何未知或历史遗留敏感字段
    config = {k: raw.get(k, default_val) for k, default_val in DEFAULTS.items()}
    if not isinstance(config["enabled"], bool):
        raise ValueError("enabled 必须是布尔值")
    if config["provider"] not in VALID_PROVIDERS:
        raise ValueError("provider 必须是 agy、opencode、gemini 或 openai_compat")
    if config["agy_mode"] not in ("auto", "rpc", "cli"):
        raise ValueError("agy_mode 必须是 auto、rpc 或 cli")
    if config["opencode_wire_api"] not in ("auto", "chat_completions", "responses", "anthropic", "google"):
        raise ValueError("opencode_wire_api 必须是 auto、chat_completions、responses、anthropic 或 google")
    if not isinstance(config["opencode_headers"], dict):
        raise ValueError("opencode_headers 必须是对象")
    if config["reasoning_effort"] not in (None, "low", "medium", "high", "minimal", "max"):
        raise ValueError("reasoning_effort 值无效")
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
    config["model"] = config["model"].strip()
    return config


def redact_config_for_display(config: dict) -> dict:
    """脱敏对外展示配置：若历史 config.json 中 api_key_env 疑似误填明文密钥，隐藏为 None 防止回传前端或终端。"""
    redacted = {k: config.get(k, default_val) for k, default_val in DEFAULTS.items()}
    env_name = redacted.get("api_key_env")
    if env_name:
        try:
            validate_api_key_env_name(env_name)
        except ValueError:
            redacted["api_key_env"] = None
    return redacted


def load_config(root: Path) -> dict:
    return validate_config(read_json(root / "config.json"))


def update_config(
    root: Path,
    patch: dict,
    *,
    reset_defaults: bool = False,
    api_key: str | None = None,
    clear_api_key: bool = False,
) -> dict:
    """校验并原子更新 config.json；密钥明文仅通过显式参数加密写入 secrets.json，绝不写入 config.json。"""
    config_path = root / "config.json"
    if reset_defaults:
        current = dict(DEFAULTS)
        stored: dict = {}
    else:
        try:
            current = load_config(root)
        except Exception:
            current = dict(DEFAULTS)
        stored = read_json(config_path)
    next_raw = {k: v for k, v in stored.items() if k in DEFAULTS}

    if "provider" in patch and patch["provider"]:
        new_provider = str(patch["provider"]).strip()
        if new_provider not in VALID_PROVIDERS:
            raise ValueError("provider 必须是 agy、opencode、gemini 或 openai_compat")
        if new_provider != current.get("provider"):
            if not str(patch.get("model") or "").strip():
                next_raw["model"] = _default_model_for_provider(new_provider)
            if "base_url" not in patch:
                next_raw["base_url"] = None
            if "api_key_env" not in patch:
                next_raw["api_key_env"] = None
            if "opencode_wire_api" not in patch:
                next_raw["opencode_wire_api"] = "auto"
        next_raw["provider"] = new_provider

    for key in (
        "enabled",
        "model",
        "base_url",
        "api_key_env",
        "agy_mode",
        "agy_bin",
        "opencode_wire_api",
        "opencode_config_path",
        "opencode_version",
        "opencode_headers",
        "reasoning_effort",
        "recent_turns",
        "max_context_chars",
        "model_timeout_seconds",
        "max_parallel_workers",
    ):
        if key not in patch:
            continue
        val = patch[key]
        if key in ("base_url", "api_key_env", "agy_bin", "opencode_config_path", "opencode_version"):
            next_raw[key] = str(val).strip() or None if val is not None else None
        elif key == "reasoning_effort":
            next_raw[key] = None if val in (None, "", "none") else str(val).strip()
        elif key == "model" and val is not None:
            next_raw[key] = str(val).strip()
        elif key == "opencode_headers":
            next_raw[key] = {} if val is None else val
        else:
            next_raw[key] = val

    if next_raw.get("api_key_env"):
        next_raw["api_key_env"] = validate_api_key_env_name(next_raw["api_key_env"])

    validated = validate_config(next_raw)

    target_provider = validated["provider"]
    raw_secret = str(api_key or "").strip() if api_key is not None else ""
    if clear_api_key and target_provider != "agy":
        delete_secret(root, target_provider)
    if raw_secret and target_provider != "agy":
        set_secret(root, target_provider, raw_secret)

    atomic_json(config_path, next_raw)
    return validated


def set_conversation_lock(
    root: Path,
    backend: AntigravityBackend,
    conversation_id: str,
    locked: bool,
) -> dict:
    """安全锁定或解锁单个会话的标题自动更新状态。"""
    cid = valid_id(conversation_id)
    current_title = ""
    read_ok = False
    try:
        current_title = backend.read(cid).get("name") or ""
        read_ok = True
    except BackendError:
        pass
    with thread_lock(root, cid, 5) as acquired:
        if not acquired:
            raise BackendError("会话正忙，请稍后重试")
        p = state_path(root, cid)
        state = read_json(p)
        state.update(
            locked=locked,
            lock_reason="manual_lock" if locked else "",
        )
        if read_ok:
            state["last_seen_title"] = current_title
        elif not locked:
            state.pop("last_seen_title", None)
            state.pop("last_generated_title", None)
        state.pop("last_fingerprint", None)
        state.pop("last_user_fingerprint", None)
        state.pop("last_user_turn_count", None)
        state.pop("pending_title", None)
        atomic_json(p, state)
        return {
            "status": "locked" if locked else "unlocked",
            "conversation_id": cid,
            "title": state.get("last_seen_title", ""),
        }


def run_conversation_action(
    root: Path,
    config: dict,
    conversation_id: str,
    *,
    apply: bool = False,
    transcript_path: str | None = None,
    cwd: str | None = None,
    wait_for_lock: bool = False,
) -> dict:
    """预览或立即应用单个会话的新标题，供 worker 与 rename 命令复用。"""
    cid = valid_id(conversation_id)
    backend = AntigravityBackend()
    rpc_client = backend.get_rpc(cid)
    return process_conversation(
        backend,
        lambda ctx: limited_title(
            root,
            config,
            ctx,
            before_model=lambda: ensure_title_active(cid, root),
            rpc_client=rpc_client,
        ),
        cid,
        root,
        config,
        apply=apply,
        transcript_path=transcript_path,
        cwd=cwd,
        wait_for_lock=wait_for_lock,
    )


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


def limited_title(
    root: Path,
    config: dict,
    context: dict,
    *,
    before_model=None,
    rpc_client: LanguageServerClient | None = None,
) -> tuple[dict, dict]:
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
            rpc_client=rpc_client,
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


def conflicting_titles(
    root: Path,
    conversation_id: str,
    candidate: str,
    scope_key: str = "",
    *,
    backend: AntigravityBackend | None = None,
    project_id: str = "",
) -> list[str]:
    conflicts = set()
    threads_dir = root / "threads"
    if threads_dir.is_dir():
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
    if backend is not None and project_id and project_id != "outside-of-project":
        for other_id, other_title in backend.list_active_titles(project_id=project_id).items():
            if other_id != conversation_id and other_title == candidate:
                conflicts.add(other_title)
    return sorted(conflicts)


def _effective_turns(turns: list[dict]) -> list[dict]:
    return [
        t for t in turns
        if any(m.get("role") == "user" and m.get("text") for m in t.get("messages", []))
    ]


def snapshot(conv: dict, config: dict) -> dict:
    turns = conv.get("turns", [])
    effective = _effective_turns(turns)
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
    user_messages = [
        [m["text"] for m in t.get("messages", []) if m.get("role") == "user" and m.get("text")]
        for t in effective
    ]
    user_signature = json.dumps(
        {
            "policy_version": POLICY_VERSION,
            "project_hint": context["project_hint"],
            "user_messages": user_messages,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    user_fingerprint = hashlib.sha256(user_signature.encode()).hexdigest()
    scope_key = hashlib.sha256(str(conv["cwd"]).encode()).hexdigest() if conv.get("cwd") else ""
    return {
        "title": title,
        "latest_id": latest_id,
        "fingerprint": fingerprint,
        "user_fingerprint": user_fingerprint,
        "user_turn_count": len(effective),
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


def _is_compliant_title(title: str) -> bool:
    if not title:
        return False
    try:
        validate_candidate({"action": "rename", "title": title, "reason": ""}, title)
        return True
    except ValueError:
        return False


def confirmation_only(conv: dict, state: dict, config: dict) -> int:
    if state.get("policy_version") != POLICY_VERSION:
        return 0
    if not state.get("last_user_fingerprint") and not state.get("last_fingerprint"):
        return 0
    current = conv.get("name") or ""
    if not _is_compliant_title(current):
        return 0
    turns = conv.get("turns", [])
    effective = _effective_turns(turns)
    prev_user_fp = state.get("last_user_fingerprint")
    prev_count = state.get("last_user_turn_count")
    if prev_user_fp and isinstance(prev_count, int) and 0 < prev_count < len(effective):
        if snapshot({**conv, "turns": effective[:prev_count]}, config)["user_fingerprint"] != prev_user_fp:
            return 0
        pending = effective[prev_count:]
    else:
        index = next((i for i, t in enumerate(turns) if t["id"] == state.get("last_turn_id")), None)
        if index is None:
            return 0
        pending = turns[index + 1:]
        if not pending or snapshot({**conv, "turns": turns[:index + 1]}, config)["fingerprint"] != state.get("last_fingerprint"):
            return 0
    if not pending or len(pending) + state.get("confirmation_skips", 0) > 2:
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


def _read_settled_conversation(
    backend: AntigravityBackend,
    conversation_id: str,
    *,
    transcript_path: str | None = None,
    cwd: str | None = None,
    wait_settled: bool = False,
    timeout: float = 1.5,
) -> dict:
    conv = backend.read(conversation_id, transcript_path=transcript_path, cwd=cwd)
    if not wait_settled:
        return conv
    deadline = time.monotonic() + timeout
    while not conv.get("turns") and time.monotonic() < deadline:
        time.sleep(0.15)
        conv = backend.read(conversation_id, transcript_path=transcript_path, cwd=cwd)
    return conv


def _contains_ephemeral_marker(conv: dict) -> bool:
    if conv.get("is_ephemeral_worker"):
        return True
    for turn in conv.get("turns", []):
        for msg in turn.get("messages", []):
            if EPHEMERAL_MARKER in msg.get("text", ""):
                return True
        if EPHEMERAL_MARKER in turn.get("raw_user", ""):
            return True
    return False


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


def _has_title_conflict(
    root: Path,
    conversation_id: str,
    candidate: dict,
    scope_key: str,
    backend: AntigravityBackend,
    project_id: str,
) -> list[str]:
    if candidate.get("action") != "rename":
        return []
    return conflicting_titles(
        root,
        conversation_id,
        candidate["title"],
        scope_key,
        backend=backend,
        project_id=project_id,
    )


def _generate_candidate_once(
    root: Path,
    conversation_id: str,
    conv: dict,
    before: dict,
    config: dict,
    state: dict,
    backend: AntigravityBackend,
    generator,
) -> tuple[dict | None, dict, dict, int]:
    skipped = confirmation_only(conv, state, config)
    total_usage: dict = {}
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
        return {"status": exc.status}, {}, {}, skipped

    total_usage = merge_usage(total_usage, usage)
    candidate = validate_candidate(candidate, before["title"])
    project_id = conv.get("project_id", "")
    conflicts = _has_title_conflict(root, conversation_id, candidate, before["scope_key"], backend, project_id)
    if conflicts:
        try:
            ensure_title_active(conversation_id, root)
            candidate, retry_usage = generator({
                **before["context"],
                "conflicting_titles": conflicts,
                "naming_feedback": "候选与已记录任务重名。用对话里真实的项目、模块或内容主题区分；无法区分就保留原名，不编造编号。",
            })
        except ModelSkipped as exc:
            return {"status": exc.status, "usage": total_usage}, {}, total_usage, skipped
        candidate = validate_candidate(candidate, before["title"])
        total_usage = merge_usage(total_usage, retry_usage)
        if _has_title_conflict(root, conversation_id, candidate, before["scope_key"], backend, project_id):
            return None, {"action": "ambiguous", "title": before["title"]}, total_usage, skipped
    return None, candidate, total_usage, skipped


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
        conv = _read_settled_conversation(
            backend,
            conversation_id,
            transcript_path=transcript_path,
            cwd=cwd,
            wait_settled=wait_for_lock,
        )
        if _contains_ephemeral_marker(conv):
            return {"status": "ephemeral_skipped"}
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
        has_seen_title = bool((state.get("last_seen_title") or "").strip())
        established = bool(state.get("last_generated_title") or has_seen_title)
        if state.get("locked") and state.get("lock_reason") == MANUAL_LOCK_REASON and not established:
            state.update(locked=False, lock_reason="首次标题尚未建立稳定基线")
            if apply:
                atomic_json(path, state)
                audit(root, conversation_id, {"status": "initial_baseline_recovered"})
        if state.get("locked"):
            return {"status": "locked", "title": before["title"]}
        if established and has_seen_title and state["last_seen_title"] != before["title"]:
            if apply:
                state.update(locked=True, lock_reason=MANUAL_LOCK_REASON, last_seen_title=before["title"])
                atomic_json(path, state)
            return {"status": "manual_title", "title": before["title"]}
        if state.get("last_fingerprint") == before["fingerprint"]:
            return {"status": "unchanged", "title": before["title"]}
        if state.get("last_user_fingerprint") == before["user_fingerprint"]:
            return {"status": "no_new_user_message", "title": before["title"]}

        recomputed = False
        while True:
            early_exit, candidate, total_usage, skipped = _generate_candidate_once(
                root,
                conversation_id,
                conv,
                before,
                config,
                state,
                backend,
                generator,
            )
            if early_exit is not None:
                return early_exit

            is_ambiguous = candidate["action"] == "ambiguous"
            if is_ambiguous:
                result = {"status": "ambiguous_title", "title": candidate["title"], "usage": total_usage}
            else:
                result = {"status": "preview", **candidate, "usage": total_usage}
                if skipped:
                    result["skip_reason"] = "confirmation_only"
            if not apply:
                return result

            if not load_config(root)["enabled"]:
                return {"status": "disabled"}
            if read_json(path).get("locked"):
                return {"status": "locked"}

            after_conv = backend.read(conversation_id, transcript_path=transcript_path, cwd=cwd)
            after = snapshot(after_conv, config)
            if after["user_fingerprint"] != before["user_fingerprint"]:
                return {"status": "stale_result"}
            if after["title"] != before["title"]:
                if established:
                    state.update(locked=True, lock_reason=MANUAL_LOCK_REASON, last_seen_title=after["title"])
                    atomic_json(path, state)
                    return {"status": "manual_title", "title": after["title"]}
                # 首次建立基线前，宿主异步摘要器可能刚补上普通标题；常规分支重算一次避免首轮丢命名，
                # 若本轮已两次撞名放弃改名则不再额外重算，仅刷新返回标题并记录本轮用户指纹。
                if not recomputed and not _is_compliant_title(after["title"]):
                    if is_ambiguous:
                        result["title"] = after["title"]
                        break
                    conv = after_conv
                    before = after
                    recomputed = True
                    continue
                return {"status": "stale_result"}
            break

        state.update(
            last_turn_id=after["latest_id"],
            scope_key=after["scope_key"],
            updated_at=int(time.time()),
            policy_version=POLICY_VERSION,
            confirmation_skips=state.get("confirmation_skips", 0) + skipped if skipped else 0,
        )
        if not recomputed and before["title"] and after["title"] == before["title"]:
            state["last_seen_title"] = before["title"]
        if candidate["action"] == "rename" and candidate["title"] != before["title"]:
            state["pending_title"] = candidate["title"]
            atomic_json(path, state)
            backend.rename(conversation_id, candidate["title"])
            verified_conv = backend.read(conversation_id, transcript_path=transcript_path, cwd=cwd)
            verified = snapshot(verified_conv, config)
            if verified["title"] != candidate["title"]:
                raise BackendError("标题写入后核验不一致")
            state.update(last_seen_title=candidate["title"], last_generated_title=candidate["title"])
            state.pop("pending_title", None)
            result["status"] = "renamed"
            result["verification"] = "conversation_service_rpc" if verified_conv.get("source") == "rpc" else "metadata_only"
        elif not is_ambiguous:
            result["status"] = "kept"
        state["last_fingerprint"] = after["fingerprint"]
        state["last_user_fingerprint"] = after["user_fingerprint"]
        state["last_user_turn_count"] = after["user_turn_count"]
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
    env["AGY_TITLE_WORKER"] = "1"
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
    agy_home = resolve_antigravity_home()
    db_path = agy_home / "conversation_summaries.db"
    rpc = LanguageServerClient.discover(agy_home, conversation_id=conversation_id)
    output: dict = {
        "python": sys.version.split()[0],
        "agy_home": str(agy_home),
        "db_exists": db_path.is_file(),
        "data_dir": str(root),
        "config": redact_config_for_display(config),
        "rpc_server": (
            {"status": "connected", "address": rpc.address, "source": rpc.source}
            if rpc is not None
            else {"status": "not_found"}
        ),
        "model_backend": inspect_backend_status(config, agy_home=agy_home, rpc_client=rpc, data_root=root),
        "stored_secrets": describe_secrets(root),
    }

    plugin_dir = Path.home() / ".gemini" / "config" / "plugins" / "agy-title"
    output["plugin_installed"] = (plugin_dir / "hooks.json").is_file() and (plugin_dir / "plugin.json").is_file()
    output["mcp_configured"] = (
        (plugin_dir / "mcp_config.json").is_file()
        and (plugin_dir / "scripts" / "mcp_server.py").is_file()
        and (plugin_dir / "assets" / "settings.html").is_file()
    )
    if conversation_id:
        cid = valid_id(conversation_id)
        backend = AntigravityBackend(agy_home, rpc_client=rpc)
        conv = backend.read(cid)
        snap = snapshot(conv, config)
        output["conversation"] = {
            "title": snap["title"],
            "explicit_title": conv.get("explicit_title", ""),
            "source": conv.get("source", ""),
            "latest_id": snap["latest_id"],
            "has_messages": snap["has_messages"],
            "is_subagent": conv.get("is_subagent", False),
            "transcript_found": bool(conv.get("transcript_path")),
        }
    return output


def build_mcp_config_payload() -> dict:
    if sys.platform == "win32":
        command = "py"
        args = ["-3", "-X", "utf8", "${PLUGIN_ROOT}/scripts/mcp_server.py"]
    else:
        command = "python3"
        args = ["-X", "utf8", "${PLUGIN_ROOT}/scripts/mcp_server.py"]
    return {
        "mcpServers": {
            "settings": {
                "command": command,
                "args": args,
                "env": {
                    "PYTHONUTF8": "1",
                },
            }
        }
    }


def rewrite_readme_for_install(content: str) -> str:
    """将安装版 README 中不随 install 复制的 docs/ 相对引用改为 GitHub 远端地址。"""

    def _replace(match: re.Match[str]) -> str:
        prefix, target, suffix = match.groups()
        rel_path, sep, fragment = target.partition("#")
        rel_path = rel_path.removeprefix("./")
        quoted_path = urllib.parse.quote(rel_path, safe="/")
        base = (
            f"https://raw.githubusercontent.com/{GITHUB_REPO}/{GITHUB_BRANCH}"
            if prefix.startswith("![")
            else f"https://github.com/{GITHUB_REPO}/blob/{GITHUB_BRANCH}"
        )
        remote_url = f"{base}/{quoted_path}"
        if sep:
            remote_url = f"{remote_url}#{urllib.parse.quote(fragment, safe='-_.~')}"
        return f"{prefix}{remote_url}{suffix}"

    return _README_DOCS_LINK_RE.sub(_replace, content)


def install_plugin(target_dir: Path | None = None) -> dict:
    dest = target_dir or (Path.home() / ".gemini" / "config" / "plugins" / "agy-title")
    dest.mkdir(parents=True, exist_ok=True)
    for rel in ("plugin.json", "LICENSE"):
        src = ROOT / rel
        if src.is_file():
            shutil.copy2(src, dest / rel)
    readme_src = ROOT / "README.md"
    if readme_src.is_file():
        rewritten = rewrite_readme_for_install(readme_src.read_text(encoding="utf-8"))
        (dest / "README.md").write_text(rewritten, encoding="utf-8")
    for folder in ("assets", "prompts", "scripts", "skills"):
        src_dir = ROOT / folder
        if src_dir.is_dir():
            shutil.copytree(
                src_dir,
                dest / folder,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )
    hook_cmd = (
        "py -3 -X utf8 scripts/agy_title.py hook"
        if sys.platform == "win32"
        else "python3 -X utf8 scripts/agy_title.py hook"
    )
    hooks_payload = {
        "agy-title": {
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
    mcp_payload = build_mcp_config_payload()
    atomic_json(dest / "mcp_config.json", mcp_payload)
    return {
        "status": "installed",
        "target": str(dest),
        "hook_command": hook_cmd,
        "mcp_server": mcp_payload["mcpServers"]["settings"]["command"],
    }


def _default_model_for_provider(provider: str) -> str:
    return {
        "agy": "flash_lite",
        "opencode": "auto",
        "gemini": "gemini-2.5-flash-lite",
        "openai_compat": "gpt-4o-mini",
    }[provider]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="独立模型驱动的 Antigravity 话题命名")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("hook", help="读取 Stop Hook stdin；派生后台 Worker 并立即返回空 JSON")
    p = sub.add_parser("worker", help="后台执行命名任务")
    p.add_argument("--event-file", required=True)
    p = sub.add_parser("doctor", help="只读检查运行环境")
    p.add_argument("--conversation")
    sub.add_parser("status", help="显示配置和本地记录数量")
    sub.add_parser("models", help="列出本机 Antigravity 与 OpenCode 真实可用模型")
    sub.add_parser("usage", help="汇总独立模型用量")
    sub.add_parser("pause", help="暂停自动命名")
    sub.add_parser("resume", help="恢复自动命名")
    p = sub.add_parser("install", help="安装或同步插件到 ~/.gemini/config/plugins/agy-title")
    p.add_argument("--target")
    p = sub.add_parser("configure", help="配置独立命名模型与 API 服务")
    p.add_argument("--provider", choices=("agy", "opencode", "gemini", "openai_compat"))
    p.add_argument("--model")
    p.add_argument("--base-url")
    p.add_argument("--api-key-env")
    p.add_argument("--agy-mode", choices=("auto", "rpc", "cli"))
    p.add_argument("--agy-bin")
    p.add_argument("--opencode-wire-api", choices=("auto", "chat_completions", "responses", "anthropic", "google"))
    p.add_argument("--opencode-config")
    p.add_argument("--opencode-version")
    p.add_argument("--reasoning-effort", choices=("none", "low", "medium", "high", "minimal", "max"))
    p.add_argument("--timeout", type=int)
    for name in ("rename", "lock", "unlock"):
        p = sub.add_parser(name)
        p.add_argument("conversation_id")
        if name == "rename":
            p.add_argument("--apply", action="store_true", help="写入；省略时只预览")
            p.add_argument("--transcript", help="显式指定 transcript(.jsonl/_full.jsonl) 路径")
    return parser


def _handle_hook_command(root: Path, config: dict) -> int:
    if os.environ.get("AGY_TITLE_WORKER") == "1" or not config["enabled"]:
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
        or EPHEMERAL_MARKER in str(event.get("lastUserInput") or "")
    ):
        print("{}")
        return 0
    valid_id(event["conversationId"])
    spawn_detached_worker(event, root)
    print("{}")
    return 0


def _handle_worker_command(root: Path, config: dict, event_file: str) -> int:
    event_path = Path(event_file)
    try:
        event = json.loads(event_path.read_text(encoding="utf-8"))
    finally:
        try:
            event_path.unlink(missing_ok=True)
        except OSError:
            pass
    cwd = event.get("cwd") or workspace_dir_from_uris(json.dumps(event.get("workspacePaths") or []))
    try:
        res = run_conversation_action(
            root,
            config,
            event["conversationId"],
            apply=True,
            transcript_path=event.get("transcriptPath"),
            cwd=cwd,
            wait_for_lock=True,
        )
    except Exception as exc:
        try:
            audit(
                root,
                valid_id(event["conversationId"]),
                {"status": "error", "error_type": type(exc).__name__, "error": str(exc)[:300]},
            )
        except Exception:
            pass
        raise
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _build_configure_patch(args: argparse.Namespace) -> dict:
    if args.command in ("pause", "resume"):
        return {"enabled": args.command == "resume"}
    mapping = (
        ("provider", "provider"),
        ("model", "model"),
        ("base_url", "base_url"),
        ("api_key_env", "api_key_env"),
        ("agy_mode", "agy_mode"),
        ("agy_bin", "agy_bin"),
        ("opencode_wire_api", "opencode_wire_api"),
        ("opencode_config", "opencode_config_path"),
        ("opencode_version", "opencode_version"),
        ("reasoning_effort", "reasoning_effort"),
        ("timeout", "model_timeout_seconds"),
    )
    return {
        cfg_key: getattr(args, attr)
        for attr, cfg_key in mapping
        if getattr(args, attr) is not None
    }


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = _build_parser().parse_args()
    root = data_dir()
    is_hook = args.command == "hook"
    try:
        if sys.version_info < (3, 10):
            raise BackendError("需要 Python 3.10 或更新版本")
        config = load_config(root)
        if is_hook:
            return _handle_hook_command(root, config)
        if args.command == "worker":
            return _handle_worker_command(root, config, args.event_file)
        if args.command in ("pause", "resume", "configure"):
            print(json.dumps(update_config(root, _build_configure_patch(args)), ensure_ascii=False, indent=2))
            return 0
        if args.command == "status":
            threads = list((root / "threads").glob("*.json")) if (root / "threads").is_dir() else []
            print(
                json.dumps(
                    {
                        "config": redact_config_for_display(config),
                        "data_dir": str(root),
                        "tracked_conversations": len(threads),
                        "stored_secrets": describe_secrets(root),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if args.command == "models":
            print(
                json.dumps(
                    {
                        "agy": inspect_agy_models(),
                        "opencode": inspect_opencode_environment(config),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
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
            res = set_conversation_lock(root, AntigravityBackend(), args.conversation_id, args.command == "lock")
            print(json.dumps(res, ensure_ascii=False))
            return 0
        if args.command == "rename":
            res = run_conversation_action(
                root,
                config,
                args.conversation_id,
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
