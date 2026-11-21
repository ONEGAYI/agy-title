"""纯标准库独立命名模型客户端（支持 Gemini API 与 OpenAI-compatible API）。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request

from usage_ledger import begin_attempt


class BackendError(RuntimeError):
    pass


class ModelSkipped(BackendError):
    """调用前发现状态已改变；不是模型失败，也不自动重试。"""

    def __init__(self, status: str):
        super().__init__(status)
        self.status = status


SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "action": {"type": "string", "enum": ["keep", "rename"]},
        "title": {"type": "string"},
        "reason": {"type": "string"},
    },
    "required": ["action", "title", "reason"],
}

GEMINI_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "action": {"type": "STRING", "enum": ["keep", "rename"]},
        "title": {"type": "STRING"},
        "reason": {"type": "STRING"},
    },
    "required": ["action", "title", "reason"],
}


def resolve_api_key(config: dict) -> str:
    env_name = config.get("api_key_env")
    candidates = [env_name] if env_name else (
        ["GEMINI_API_KEY", "GOOGLE_API_KEY"]
        if config.get("provider", "gemini") == "gemini"
        else ["OPENAI_API_KEY"]
    )
    for name in candidates:
        if name:
            val = os.environ.get(name, "").strip()
            if val:
                return val
    joined = " / ".join(c for c in candidates if c)
    raise BackendError(f"未找到命名模型 API Key；请设置环境变量 {joined} 或运行 configure")


def _post_json(url: str, headers: dict[str, str], payload: dict, timeout: float) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
        except OSError:
            pass
        raise BackendError(f"命名模型 HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise BackendError(f"命名模型网络/超时失败: {exc}") from exc


def _call_gemini(config: dict, system_prompt: str, context: dict, timeout: float) -> tuple[dict, dict]:
    api_key = resolve_api_key(config)
    model = config["model"]
    base = (config.get("base_url") or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
    url = f"{base}/models/{model}:generateContent"
    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps(context, ensure_ascii=False)}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
            "responseSchema": GEMINI_SCHEMA,
        },
    }
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "x-goog-api-key": api_key,
    }
    data = _post_json(url, headers, payload, timeout)
    meta = data.get("usageMetadata") or {}
    usage = {
        "input_tokens": int(meta.get("promptTokenCount", 0) or 0),
        "output_tokens": int(meta.get("candidatesTokenCount", 0) or 0),
        "total_tokens": int(meta.get("totalTokenCount", 0) or 0),
    }
    candidates = data.get("candidates") or []
    if not candidates:
        raise BackendError("Gemini 未返回 candidates")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
    if not text:
        raise BackendError("Gemini 返回空内容")
    try:
        result = json.loads(text)
    except ValueError as exc:
        raise BackendError("Gemini 返回了无效 JSON") from exc
    return result, usage


def _call_openai_compat(config: dict, system_prompt: str, context: dict, timeout: float) -> tuple[dict, dict]:
    api_key = resolve_api_key(config)
    model = config["model"]
    base = (config.get("base_url") or "https://api.openai.com/v1").rstrip("/")
    url = f"{base}/chat/completions"
    payload = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "title_decision", "strict": True, "schema": SCHEMA},
        },
    }
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Bearer {api_key}",
    }
    try:
        data = _post_json(url, headers, payload, timeout)
    except BackendError as exc:
        if "HTTP 400" in str(exc) or "json_schema" in str(exc):
            payload["response_format"] = {"type": "json_object"}
            data = _post_json(url, headers, payload, timeout)
        else:
            raise
    raw_usage = data.get("usage") or {}
    usage = {
        "input_tokens": int(raw_usage.get("prompt_tokens", 0) or 0),
        "output_tokens": int(raw_usage.get("completion_tokens", 0) or 0),
        "total_tokens": int(raw_usage.get("total_tokens", 0) or 0),
    }
    choices = data.get("choices") or []
    if not choices:
        raise BackendError("OpenAI-compatible API 未返回 choices")
    text = ((choices[0].get("message") or {}).get("content") or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
    try:
        result = json.loads(text)
    except ValueError as exc:
        raise BackendError("OpenAI-compatible API 返回了无效 JSON") from exc
    return result, usage


def normalize_project_prefix(candidate: dict, context: dict) -> dict:
    """去掉与外层目录精确等价的重复前缀，不猜项目别名或修改 keep。"""
    hint = re.sub(r"[\W_]+", "", context.get("project_hint", ""))
    if candidate.get("action") != "rename" or not hint or " " not in candidate.get("title", ""):
        return candidate
    emoji, body = candidate["title"].split(" ", 1)
    pattern = r"^" + r"[\s._-]*".join(re.escape(c) for c in hint) + r"\s+(.+)$"
    match = re.match(pattern, body, re.IGNORECASE)
    if not match:
        return candidate
    remaining = match.group(1).strip()
    if len(remaining) < 2 or re.match(r"^(与|和|到|及|→|->|vs\b|to\b)", remaining, re.IGNORECASE):
        return candidate
    return {**candidate, "title": emoji + " " + remaining}


def generate_json(config: dict, context: dict, policy_path: Path, *, before_model=None) -> tuple[dict, dict]:
    deadline = time.monotonic() + config["model_timeout_seconds"]
    system_prompt = policy_path.read_text(encoding="utf-8")
    if before_model:
        before_model()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BackendError("状态复核已耗尽本次模型时间预算")

    provider = config.get("provider", "gemini")
    attempt = begin_attempt(config)
    usage: dict = {}
    status = "interrupted"
    try:
        if provider == "gemini":
            result, usage = _call_gemini(config, system_prompt, context, remaining)
        elif provider == "openai_compat":
            result, usage = _call_openai_compat(config, system_prompt, context, remaining)
        else:
            raise BackendError(f"不支持的 provider: {provider}")
        status = "completed"
        return result, usage
    except BackendError as exc:
        msg = str(exc)
        if "超时" in msg or "timed out" in msg.lower():
            status = "timeout"
        elif "JSON" in msg:
            status = "invalid_json"
        else:
            status = "process_error"
        raise
    finally:
        if attempt:
            attempt.finish(status, usage)


def _generate_title_once(config: dict, context: dict, plugin_root: Path, *, before_model=None) -> tuple[dict, dict]:
    trivial = {"", "你好", "您好", "hi", "hello", "嗨", "谢谢", "好的", "好", "ok", "收到", "继续", "嗯"}
    user_texts = [context.get("original_goal", "")] + [
        message.get("text", "")
        for turn in context.get("recent_turns", [])
        for message in turn.get("messages", [])
        if message.get("role") == "user"
    ]
    if all(re.sub(r"[\W_]+", "", text).casefold() in trivial for text in user_texts):
        return {
            "action": "keep",
            "title": context.get("current_title", ""),
            "reason": "只有问候或确认，缺少新的命名依据",
        }, {}
    result, usage = generate_json(config, context, plugin_root / "prompts/naming.md", before_model=before_model)
    return normalize_project_prefix(result, context), usage


def generate_title(config: dict, context: dict, plugin_root: Path, *, before_model=None) -> tuple[dict, dict]:
    deadline = time.monotonic() + config.get("model_timeout_seconds", 30)
    candidate, usage = _generate_title_once(config, context, plugin_root, before_model=before_model)
    current = context.get("current_title", "")
    legacy = bool(current) and (current.count("｜") != 1 or current.startswith("🛠"))
    remaining = deadline - time.monotonic()
    if candidate.get("action") == "keep" and legacy and usage and remaining > 0:
        retry_config = {**config, "model_timeout_seconds": remaining}
        candidate, retry_usage = _generate_title_once(
            retry_config,
            {
                **context,
                "naming_feedback": "原标题尚未符合 emoji 对象｜目标结构，或仍使用旧开发图标。请重新核对：有明确对象和目标时只迁移格式，保留准确主线；只有依据不足时 keep。不要误称旧格式已合规。",
            },
            plugin_root,
            before_model=before_model,
        )
        usage = {key: usage.get(key, 0) + retry_usage.get(key, 0) for key in usage.keys() | retry_usage.keys()}
    return candidate, usage
