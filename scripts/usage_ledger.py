"""按日记录独立命名模型用量与处理结果的账本。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import json
import os
from pathlib import Path
import time
import uuid

_ACTIVE_SCOPE: ContextVar["UsageScope | None"] = ContextVar("_ACTIVE_SCOPE", default=None)


class UsageScope:
    def __init__(self, root: Path, purpose: str, conversation_id: str | None = None):
        self.root = root
        self.purpose = purpose
        self.conversation_id = conversation_id or ""
        self.outcome = "unknown"


@contextmanager
def usage_scope(root: Path, purpose: str, conversation_id: str | None = None):
    scope = UsageScope(root, purpose, conversation_id)
    token = _ACTIVE_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _ACTIVE_SCOPE.reset(token)


def current_conversation_id() -> str:
    """只读返回当前活跃 usage_scope 中的会话 ID（无活跃作用域时返回空串）。"""
    scope = _ACTIVE_SCOPE.get()
    return scope.conversation_id if scope is not None else ""


def current_data_root() -> Path | None:
    """只读返回当前活跃 usage_scope 绑定的数据目录（无活跃作用域时返回 None）。"""
    scope = _ACTIVE_SCOPE.get()
    return scope.root if scope is not None else None


class AttemptRecorder:
    def __init__(self, root: Path, purpose: str, conversation_id: str, model: str, provider: str):
        self.root = root
        self.attempt_id = str(uuid.uuid4())
        self.purpose = purpose
        self.conversation_id = conversation_id
        self.model = model
        self.provider = provider
        self.started_at = time.time()
        self._write({"phase": "start", "ts": int(self.started_at)})

    def _ledger_path(self) -> Path:
        day = datetime.fromtimestamp(self.started_at).strftime("%Y-%m-%d")
        return self.root / "usage" / day / "ledger.jsonl"

    def _write(self, extra: dict) -> None:
        path = self._ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "attempt_id": self.attempt_id,
            "purpose": self.purpose,
            "conversation_id": self.conversation_id,
            "provider": self.provider,
            "model": self.model,
            **extra,
        }
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def finish(self, status: str, usage: dict | None = None) -> None:
        elapsed_ms = int((time.time() - self.started_at) * 1000)
        self._write({
            "phase": "finish",
            "ts": int(time.time()),
            "elapsed_ms": elapsed_ms,
            "status": status,
            "usage": usage or {},
        })


def _is_numeric_usage(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def merge_usage(left: dict | None, right: dict | None) -> dict:
    """合并两次模型调用的 usage 字典：数值字段求和，非数值元数据（如 executed_model）保留最新非空值。"""
    merged: dict = dict(left or {})
    for key, value in (right or {}).items():
        if value is None or value == "":
            continue
        existing = merged.get(key)
        if _is_numeric_usage(value):
            base = existing if _is_numeric_usage(existing) else 0
            merged[key] = base + value
        else:
            merged[key] = value
    return merged


def begin_attempt(config: dict) -> AttemptRecorder | None:
    scope = _ACTIVE_SCOPE.get()
    if scope is None:
        return None
    return AttemptRecorder(
        scope.root,
        scope.purpose,
        scope.conversation_id,
        config.get("model", ""),
        config.get("provider", ""),
    )


def usage_report(root: Path) -> dict:
    usage_dir = root / "usage"
    summary: dict[str, dict] = {}
    days: list[str] = []
    if usage_dir.is_dir():
        for day_dir in sorted(usage_dir.iterdir()):
            ledger = day_dir / "ledger.jsonl"
            if not day_dir.is_dir() or not ledger.is_file():
                continue
            days.append(day_dir.name)
            for line in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("phase") != "finish":
                    continue
                key = f"{row.get('purpose', 'naming')}:{row.get('provider', '')}/{row.get('model', '')}"
                bucket = summary.setdefault(key, {
                    "attempts": 0,
                    "completed": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "unknown_usage": 0,
                })
                bucket["attempts"] += 1
                if row.get("status") == "completed":
                    bucket["completed"] += 1
                u = row.get("usage") or {}
                if not u:
                    bucket["unknown_usage"] += 1
                else:
                    bucket["input_tokens"] += int(u.get("input_tokens", 0) or 0)
                    bucket["output_tokens"] += int(u.get("output_tokens", 0) or 0)
                    bucket["total_tokens"] += int(u.get("total_tokens", 0) or 0)
    return {"days": days, "by_model": summary}
