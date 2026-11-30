"""三类独立命名模型客户端：AGY 内置模型（RPC 临时会话 / CLI）、OpenCode 请求体直连、Gemini / OpenAI 兼容 API。"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

from agy_adapter import (
    EPHEMERAL_MARKER,
    EPHEMERAL_WORKER_TAG,
    EPHEMERAL_WORKER_TITLE,
    BackendError,
    LanguageServerClient,
    ModelSkipped,
    extract_last_planner_response,
    resolve_antigravity_home,
    resolve_transcript_path,
)
from secret_store import SecretStoreError, get_secret
from usage_ledger import begin_attempt, current_conversation_id, current_data_root, merge_usage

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

_OPENCODE_PROVIDER_DEFAULTS: dict[str, dict] = {
    "opencode-go": {
        "base_url": "https://opencode.ai/zen/go/v1",
        "wire_api": "chat_completions",
        "api_key_env": "OPENCODE_API_KEY",
        "api_key_envs": ("OPENCODE_GO_API_KEY", "OPENCODE_API_KEY"),
    },
    "opencode": {
        "base_url": "https://opencode.ai/zen/v1",
        "wire_api": "chat_completions",
        "api_key_env": "OPENCODE_API_KEY",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com",
        "wire_api": "chat_completions",
        "api_key_env": "DEEPSEEK_API_KEY",
    },
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "wire_api": "responses",
        "api_key_env": "OPENAI_API_KEY",
    },
    "anthropic": {
        "base_url": "https://api.anthropic.com/v1",
        "wire_api": "anthropic",
        "api_key_env": "ANTHROPIC_API_KEY",
    },
    "google": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "wire_api": "google",
        "api_key_env": "GEMINI_API_KEY",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "wire_api": "chat_completions",
        "api_key_env": "OPENROUTER_API_KEY",
    },
    "zhipuai": {
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "wire_api": "chat_completions",
        "api_key_env": "Z_AI_API_KEY",
    },
    "zai": {
        "base_url": "https://api.z.ai/api/paas/v4",
        "wire_api": "chat_completions",
        "api_key_env": "Z_AI_API_KEY",
    },
    "siliconflow": {
        "base_url": "https://api.siliconflow.cn/v1",
        "wire_api": "chat_completions",
        "api_key_env": "SILICONFLOW_API_KEY",
    },
    "xai": {
        "base_url": "https://api.x.ai/v1",
        "wire_api": "chat_completions",
        "api_key_env": "XAI_API_KEY",
    },
}

_NPM_TO_WIRE_API = {
    "@ai-sdk/openai": "responses",
    "@ai-sdk/openai-compatible": "chat_completions",
    "@ai-sdk/anthropic": "anthropic",
    "@ai-sdk/google": "google",
}

_BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CASE_SENSITIVE_SECRET_PREFIXES = (
    "oc_sk_",
    "sk_live_",
    "sk_test_",
    "sk_proj_",
    "AIza",
    "gsk_",
    "ghp_",
    "gho_",
    "github_pat_",
)
_NON_RETRYABLE_400_MARKERS = (
    "missingsessionid",
    "invalid_api_key",
    "authentication",
    "unauthorized",
    "model_not_found",
    "insufficient_quota",
    "permission_denied",
)


@dataclass(frozen=True)
class SecretOverride:
    """运行期临时密钥覆写参数，避免在配置字典中夹带明文或控制键。"""

    api_key: str = ""
    ignore_stored: bool = False


def _read_windows_registry_env(name: str) -> str:
    """在 Windows 下兜底实时读取注册表中的用户/系统环境变量，避免修改后必须重启 IDE。"""
    if sys.platform != "win32" or not name:
        return ""
    try:
        import winreg
    except ImportError:
        return ""
    targets = (
        (winreg.HKEY_CURRENT_USER, r"Environment"),
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    )
    for hive, subkey in targets:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, reg_type = winreg.QueryValueEx(key, name)
        except OSError:
            continue
        if not isinstance(val, str):
            continue
        text = os.path.expandvars(val) if reg_type == winreg.REG_EXPAND_SZ else val
        text = text.strip()
        if text:
            return text
    return ""


def _get_env_value(name: str) -> str:
    if not name:
        return ""
    if name in os.environ:
        return os.environ.get(name, "").strip()
    return _read_windows_registry_env(name)


def validate_api_key_env_name(raw: str | None) -> str:
    """校验 api_key_env 是否为合法环境变量名，精准拦截明文 API Key 且不误拦大写环境变量名。"""
    val = str(raw or "").strip()
    if not val:
        return ""
    if val in os.environ or _get_env_value(val):
        return val
    is_secret_like = (
        not _ENV_NAME_RE.fullmatch(val)
        or val.startswith(_CASE_SENSITIVE_SECRET_PREFIXES)
        or (val.startswith("sk_") and len(val) >= 16)
    )
    if is_secret_like:
        raise ValueError(
            "api_key_env 只能填写环境变量名（如 OPENCODE_API_KEY），不能填写 API Key 明文；"
            "如需直接填写密钥，请使用加密 API Key 输入框"
        )
    return val


def _parse_explicit_env_name(raw_env: str | None, *, strict: bool) -> str:
    text = str(raw_env or "").strip()
    if not text:
        return ""
    try:
        return validate_api_key_env_name(text)
    except ValueError as exc:
        if strict:
            raise BackendError(str(exc)) from exc
        return ""


def _resolve_data_root(data_root: Path | None = None) -> Path:
    if data_root is not None:
        return Path(data_root)
    active = current_data_root()
    if active is not None:
        return active
    override = os.environ.get("AGY_TITLE_DATA", "").strip()
    if override:
        return Path(override).expanduser()
    return resolve_antigravity_home() / "agy-title"


def _load_direct_or_stored_key(
    provider: str,
    *,
    data_root: Path | None = None,
    secret_override: SecretOverride | None = None,
) -> tuple[str, str]:
    """按优先级获取临时草稿密钥或本地加密持久化密钥，返回 (明文密钥, 来源标签)。"""
    if secret_override is not None:
        transient = secret_override.api_key.strip()
        if transient:
            return transient, "draft"
        if secret_override.ignore_stored:
            return "", ""
    try:
        stored = get_secret(_resolve_data_root(data_root), provider)
    except SecretStoreError as exc:
        raise BackendError(str(exc)) from exc
    if stored:
        return stored, "encrypted_store"
    return "", ""


def _make_opencode_id(prefix: str, seed: str | None = None) -> str:
    """生成符合 OpenCode 协议规范的资源 ID（<prefix>_<12hex><14base62>）。"""
    if seed:
        digest = hashlib.sha256(f"agy-title:opencode:{prefix}:{seed}".encode("utf-8")).digest()
        hex_part = digest[:6].hex()
        b62_part = "".join(_BASE62[b % 62] for b in digest[6:20])
        return f"{prefix}_{hex_part}{b62_part}"
    ts_hex = f"{int(time.time() * 1000):012x}"[-12:]
    rand_bytes = secrets.token_bytes(14)
    b62_part = "".join(_BASE62[b % 62] for b in rand_bytes)
    return f"{prefix}_{ts_hex}{b62_part}"


def _make_opencode_project_id(project_hint: str | None) -> str:
    hint = str(project_hint or "").strip()
    if not hint:
        return "global"
    return hashlib.sha256(f"agy-title:opencode-project:{hint}".encode("utf-8")).hexdigest()[:40]


def _set_header_ci(headers: dict[str, str], key: str, value: str) -> None:
    target = key.lower()
    for existing in [k for k in headers if k.lower() == target]:
        del headers[existing]
    headers[key] = value


def _is_non_retryable_400(msg: str) -> bool:
    lower = msg.lower()
    return any(marker in lower for marker in _NON_RETRYABLE_400_MARKERS)


def _strip_jsonc(raw: str) -> str:
    out: list[str] = []
    i, n = 0, len(raw)
    in_str = False
    while i < n:
        c = raw[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(raw[i + 1])
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
        else:
            if c == '"':
                in_str = True
                out.append(c)
                i += 1
            elif raw[i:i + 2] == "//":
                while i < n and raw[i] not in "\r\n":
                    i += 1
            elif raw[i:i + 2] == "/*":
                end = raw.find("*/", i + 2)
                i = end + 2 if end != -1 else n
            else:
                out.append(c)
                i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _read_jsonc(path: Path) -> dict:
    data = json.loads(_strip_jsonc(path.read_text(encoding="utf-8")))
    if not isinstance(data, dict):
        raise ValueError(f"配置文件必须是 JSON 对象: {path}")
    return data


def _extract_json_object(text: str) -> dict:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.DOTALL).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    match = re.search(r"\{[\s\S]*\}", cleaned)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    raise BackendError("模型返回了无效 JSON")


def _resolve_secret_value(raw_value: str | None) -> str:
    if not raw_value:
        return ""
    val = str(raw_value).strip()
    m = re.fullmatch(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}", val)
    if m:
        return _get_env_value(m.group(1))
    return val


def _opencode_config_candidates(explicit_path: str | None = None) -> list[Path]:
    if explicit_path:
        return [Path(explicit_path).expanduser()]
    env_cfg = os.environ.get("OPENCODE_CONFIG", "").strip()
    if env_cfg:
        return [Path(env_cfg).expanduser()]
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return [
        xdg / "opencode" / "opencode.json",
        xdg / "opencode" / "opencode.jsonc",
    ]


def _deep_merge_dict(base: dict, override: dict) -> dict:
    merged = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(merged.get(k), dict):
            merged[k] = _deep_merge_dict(merged[k], v)
        else:
            merged[k] = v
    return merged


def _load_opencode_auth(provider_id: str) -> str:
    data_home = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    auth_path = data_home / "opencode" / "auth.json"
    if not auth_path.is_file():
        return ""
    try:
        auth_data = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(auth_data, dict):
        return ""
    lookup_ids = [provider_id]
    if provider_id.lower() == "opencode-go":
        lookup_ids.append("opencode")
    for pid in lookup_ids:
        entry = auth_data.get(pid)
        if isinstance(entry, dict):
            token = str(entry.get("key") or entry.get("token") or entry.get("access") or "").strip()
            if token:
                return token
        elif isinstance(entry, str) and entry.strip():
            return entry.strip()
    return ""


def _detect_opencode_version(config: dict) -> str:
    explicit = (config.get("opencode_version") or "").strip()
    if explicit:
        return explicit
    return "1.18.18"


def _load_opencode_merged_config(explicit_path: str | None = None) -> tuple[dict, list[str]]:
    """读取并深度合并 opencode.json / opencode.jsonc，同时返回实际命中的配置文件路径。"""
    oc_cfg: dict = {}
    loaded_files: list[str] = []
    for candidate in _opencode_config_candidates(explicit_path):
        if candidate.is_file():
            try:
                oc_cfg = _deep_merge_dict(oc_cfg, _read_jsonc(candidate))
                loaded_files.append(str(candidate))
            except (OSError, ValueError):
                continue
    return oc_cfg, loaded_files


def _parse_provider_entry(provider_id: str, raw_cfg: dict | None) -> dict:
    """统一提取 OpenCode provider 节点中的选项、协议体、默认端点与预设。"""
    p_cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    p_opts = p_cfg.get("options") or p_cfg.get("settings") or {}
    p_opts = p_opts if isinstance(p_opts, dict) else {}
    defaults = _OPENCODE_PROVIDER_DEFAULTS.get(provider_id.lower(), {})
    npm_pkg = str(p_cfg.get("npm") or p_cfg.get("package") or "").strip()
    wire_api = _NPM_TO_WIRE_API.get(npm_pkg) or defaults.get("wire_api") or "chat_completions"
    base_url = str(
        p_opts.get("baseURL")
        or p_opts.get("baseUrl")
        or p_cfg.get("api")
        or defaults.get("base_url")
        or ""
    ).strip()
    return {
        "p_cfg": p_cfg,
        "p_opts": p_opts,
        "defaults": defaults,
        "wire_api": wire_api,
        "base_url": base_url,
    }


def _find_opencode_api_key(
    provider_id: str,
    p_cfg: dict,
    p_opts: dict,
    config: dict,
    *,
    data_root: Path | None = None,
    secret_override: SecretOverride | None = None,
    strict_explicit_env: bool = False,
) -> tuple[str, list[str], str]:
    """按优先级解析 OpenCode API Key，同时返回候选环境变量名清单与密钥来源。"""
    defaults = _OPENCODE_PROVIDER_DEFAULTS.get(provider_id.lower(), {})
    env_candidates: list[str] = []
    explicit_env = _parse_explicit_env_name(config.get("api_key_env"), strict=strict_explicit_env)
    if explicit_env:
        env_candidates.append(explicit_env)

    raw_inline = str(p_opts.get("apiKey") or "").strip()
    inline_env = re.fullmatch(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}", raw_inline)
    if inline_env and inline_env.group(1) not in env_candidates:
        env_candidates.append(inline_env.group(1))
    if isinstance(p_cfg.get("env"), list):
        for item in p_cfg["env"]:
            s = str(item).strip()
            if s and s not in env_candidates:
                env_candidates.append(s)
    for default_env in defaults.get("api_key_envs") or ():
        if default_env and default_env not in env_candidates:
            env_candidates.append(default_env)
    if defaults.get("api_key_env") and defaults["api_key_env"] not in env_candidates:
        env_candidates.append(defaults["api_key_env"])

    if strict_explicit_env:
        stored_key, source = _load_direct_or_stored_key(
            "opencode",
            data_root=data_root,
            secret_override=secret_override,
        )
        if stored_key:
            return stored_key, env_candidates, source

    if explicit_env:
        api_key = _get_env_value(explicit_env)
        if api_key:
            return api_key, env_candidates, f"env:{explicit_env}"
        if strict_explicit_env:
            raise BackendError(
                f"已指定覆写环境变量 {explicit_env}，但未检测到其值；"
                "请直接在设置面板的 API Key 输入框中加密保存密钥，或设置该环境变量后重试"
            )

    api_key = _resolve_secret_value(raw_inline)
    if api_key:
        return api_key, env_candidates, "opencode_config"
    for env_name in env_candidates:
        api_key = _get_env_value(env_name)
        if api_key:
            return api_key, env_candidates, f"env:{env_name}"
    api_key = _load_opencode_auth(provider_id)
    if api_key:
        return api_key, env_candidates, "opencode_auth"
    return "", env_candidates, ""


def inspect_opencode_environment(config: dict) -> dict:
    """只读探测本机 OpenCode 配置与可用模型（不泄露任何 API Key 明文）。"""
    oc_cfg, loaded_files = _load_opencode_merged_config(config.get("opencode_config_path"))
    small_model = str(oc_cfg.get("small_model") or "").strip()
    default_model = str(oc_cfg.get("model") or "").strip()
    providers = oc_cfg.get("provider") or oc_cfg.get("providers") or {}
    provider_list: list[dict] = []
    suggested_models: list[str] = []
    for candidate in (small_model, default_model):
        if candidate and candidate not in suggested_models:
            suggested_models.append(candidate)

    if isinstance(providers, dict):
        for pid, raw_cfg in providers.items():
            if not isinstance(raw_cfg, dict):
                continue
            parsed = _parse_provider_entry(str(pid), raw_cfg)
            models_map = parsed["p_cfg"].get("models") if isinstance(parsed["p_cfg"].get("models"), dict) else {}
            model_ids = [str(mid).strip() for mid in models_map.keys() if str(mid).strip()]
            for mid in model_ids:
                full = f"{pid}/{mid}"
                if full not in suggested_models:
                    suggested_models.append(full)
            api_key, env_candidates, _ = _find_opencode_api_key(
                str(pid),
                parsed["p_cfg"],
                parsed["p_opts"],
                config,
                strict_explicit_env=False,
            )
            provider_list.append({
                "id": str(pid),
                "name": str(parsed["p_cfg"].get("name") or pid),
                "wire_api": parsed["wire_api"],
                "base_url": parsed["base_url"],
                "models": model_ids,
                "env_candidates": env_candidates,
                "api_key_configured": bool(api_key),
            })

    return {
        "config_files": loaded_files,
        "small_model": small_model,
        "default_model": default_model,
        "suggested_models": suggested_models,
        "providers": provider_list,
    }


def probe_environment_keys(config: dict) -> dict[str, bool]:
    """只读返回常用 API Key 环境变量的存在布尔状态（不返回密钥原文）。"""
    names = [
        "OPENCODE_API_KEY",
        "OPENCODE_GO_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
        "SILICONFLOW_API_KEY",
        "Z_AI_API_KEY",
        "XAI_API_KEY",
    ]
    raw_custom = (config.get("api_key_env") or "").strip()
    if raw_custom:
        try:
            custom = validate_api_key_env_name(raw_custom)
        except ValueError:
            custom = ""
        if custom and custom not in names:
            names.insert(0, custom)
    return {name: bool(_get_env_value(name)) for name in names}


def resolve_opencode_profile(
    config: dict,
    *,
    data_root: Path | None = None,
    secret_override: SecretOverride | None = None,
    session_id: str | None = None,
    project_hint: str | None = None,
) -> dict:
    """结合用户显式配置、本地加密存储与本机 opencode.json(c) 解析最终请求参数。"""
    oc_cfg, _ = _load_opencode_merged_config(config.get("opencode_config_path"))

    raw_model = (config.get("model") or "").strip()
    if not raw_model or raw_model.lower() == "auto":
        raw_model = str(oc_cfg.get("small_model") or oc_cfg.get("model") or "").strip()
    if not raw_model:
        raise BackendError("OpenCode 模式未指定 model，且 opencode.json 中未找到 small_model/model")

    if "/" in raw_model:
        provider_id, model_id = raw_model.split("/", 1)
    else:
        provider_id, model_id = "openai", raw_model

    providers = oc_cfg.get("provider") or oc_cfg.get("providers") or {}
    raw_provider = providers.get(provider_id) if isinstance(providers, dict) else None
    parsed = _parse_provider_entry(provider_id, raw_provider)
    p_cfg = parsed["p_cfg"]
    p_opts = parsed["p_opts"]
    defaults = parsed["defaults"]
    m_cfg = ((p_cfg.get("models") or {}).get(model_id) if isinstance(p_cfg.get("models"), dict) else None) or {}
    m_cfg = m_cfg if isinstance(m_cfg, dict) else {}

    wire_api = (config.get("opencode_wire_api") or "auto").strip().lower()
    if wire_api == "auto":
        wire_api = parsed["wire_api"]

    base_url = (config.get("base_url") or parsed["base_url"]).strip()
    if not base_url:
        raise BackendError(f"OpenCode provider '{provider_id}' 缺少 base_url；请通过 configure --base-url 指定")

    api_key, _, key_source = _find_opencode_api_key(
        provider_id,
        p_cfg,
        p_opts,
        config,
        data_root=data_root,
        secret_override=secret_override,
        strict_explicit_env=True,
    )
    if not api_key:
        hint_env = config.get("api_key_env") or defaults.get("api_key_env") or "OPENCODE_API_KEY"
        raise BackendError(
            f"OpenCode provider '{provider_id}' 缺少 API Key；"
            f"请在设置面板的 API Key 输入框直接保存密钥，或设置环境变量 {hint_env} / 在 opencode.json 配置"
        )

    effective_session = (session_id or current_conversation_id() or "").strip()
    headers: dict[str, str] = {
        "User-Agent": f"opencode/{_detect_opencode_version(config)}",
        "x-opencode-client": "cli",
        "x-opencode-session": _make_opencode_id("ses", effective_session or None),
        "x-opencode-request": _make_opencode_id("msg"),
        "x-opencode-project": _make_opencode_project_id(project_hint),
    }
    for src in (p_opts.get("headers"), m_cfg.get("headers"), config.get("opencode_headers")):
        if isinstance(src, dict):
            for k, v in src.items():
                if k and v is not None:
                    _set_header_ci(headers, str(k), _resolve_secret_value(str(v)))

    return {
        "provider_id": provider_id,
        "model_id": model_id,
        "wire_api": wire_api,
        "base_url": base_url.rstrip("/"),
        "api_key": api_key,
        "key_source": key_source,
        "headers": headers,
        "reasoning_effort": config.get("reasoning_effort"),
    }


def resolve_api_key(
    config: dict,
    *,
    data_root: Path | None = None,
    secret_override: SecretOverride | None = None,
) -> str:
    provider = config.get("provider", "agy")
    if provider == "agy":
        return "built-in"
    if provider == "opencode":
        return resolve_opencode_profile(config, data_root=data_root, secret_override=secret_override)["api_key"]
    env_name = _parse_explicit_env_name(config.get("api_key_env"), strict=True)
    stored_key, _ = _load_direct_or_stored_key(
        provider,
        data_root=data_root,
        secret_override=secret_override,
    )
    if stored_key:
        return stored_key
    candidates = [env_name] if env_name else (
        ["GEMINI_API_KEY", "GOOGLE_API_KEY"]
        if provider == "gemini"
        else ["OPENAI_API_KEY"]
    )
    for name in candidates:
        if name:
            val = _get_env_value(name)
            if val:
                return val
    joined = " / ".join(c for c in candidates if c)
    raise BackendError(f"未找到命名模型 API Key；请在设置面板直接加密保存密钥，或设置环境变量 {joined}")


def _post_json(url: str, headers: dict[str, str], payload: dict, timeout: float) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:350]
        except OSError:
            pass
        finally:
            exc.close()
        raise BackendError(f"命名模型 HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise BackendError(f"命名模型网络/超时失败: {exc}") from exc


def _call_gemini(
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    context: dict,
    timeout: float,
    extra_headers: dict[str, str] | None = None,
) -> tuple[dict, dict]:
    base = (base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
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
        **(extra_headers or {}),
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
    return _extract_json_object(text), usage


def _call_chat_completions(
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    context: dict,
    timeout: float,
    *,
    extra_headers: dict[str, str] | None = None,
    reasoning_effort: str | None = None,
) -> tuple[dict, dict]:
    base = (base_url or "https://api.openai.com/v1").rstrip("/")
    url = f"{base}/chat/completions"
    payload: dict = {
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
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Bearer {api_key}",
        **(extra_headers or {}),
    }
    try:
        data = _post_json(url, headers, payload, timeout)
    except BackendError as exc:
        msg = str(exc)
        if not _is_non_retryable_400(msg) and any(
            code in msg for code in ("HTTP 400", "HTTP 422", "json_schema", "response_format", "reasoning_effort")
        ):
            payload.pop("reasoning_effort", None)
            payload["response_format"] = {"type": "json_object"}
            try:
                data = _post_json(url, headers, payload, timeout)
            except BackendError as exc2:
                msg2 = str(exc2)
                if not _is_non_retryable_400(msg2) and any(code in msg2 for code in ("HTTP 400", "HTTP 422", "response_format")):
                    payload.pop("response_format", None)
                    data = _post_json(url, headers, payload, timeout)
                else:
                    raise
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
        raise BackendError("Chat Completions API 未返回 choices")
    text = ((choices[0].get("message") or {}).get("content") or "").strip()
    if not text:
        raise BackendError("Chat Completions API 返回空内容")
    return _extract_json_object(text), usage


def _call_responses_api(
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    context: dict,
    timeout: float,
    *,
    extra_headers: dict[str, str] | None = None,
    reasoning_effort: str | None = None,
) -> tuple[dict, dict]:
    base = (base_url or "https://api.openai.com/v1").rstrip("/")
    url = f"{base}/responses"
    payload: dict = {
        "model": model,
        "instructions": system_prompt,
        "input": [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": json.dumps(context, ensure_ascii=False)}],
            }
        ],
        "text": {
            "format": {
                "type": "json_schema",
                "name": "title_decision",
                "strict": True,
                "schema": SCHEMA,
            }
        },
    }
    if reasoning_effort:
        payload["reasoning"] = {"effort": reasoning_effort}
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Bearer {api_key}",
        **(extra_headers or {}),
    }
    try:
        data = _post_json(url, headers, payload, timeout)
    except BackendError as exc:
        msg = str(exc)
        if not _is_non_retryable_400(msg) and any(
            code in msg for code in ("HTTP 400", "HTTP 422", "json_schema", "reasoning")
        ):
            payload.pop("reasoning", None)
            payload["text"] = {"format": {"type": "json_object"}}
            data = _post_json(url, headers, payload, timeout)
        else:
            raise
    raw_usage = data.get("usage") or {}
    in_tok = int(raw_usage.get("input_tokens", 0) or 0)
    out_tok = int(raw_usage.get("output_tokens", 0) or 0)
    usage = {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": int(raw_usage.get("total_tokens", in_tok + out_tok) or (in_tok + out_tok)),
    }
    text = str(data.get("output_text") or "").strip()
    if not text:
        texts: list[str] = []
        for item in data.get("output") or []:
            if not isinstance(item, dict) or item.get("type") != "message":
                continue
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                    texts.append(str(part.get("text") or ""))
        text = "".join(texts).strip()
    if not text:
        raise BackendError("Responses API 返回空内容")
    return _extract_json_object(text), usage


def _call_anthropic_messages(
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    context: dict,
    timeout: float,
    *,
    extra_headers: dict[str, str] | None = None,
) -> tuple[dict, dict]:
    base = (base_url or "https://api.anthropic.com/v1").rstrip("/")
    url = f"{base}/messages"
    payload = {
        "model": model,
        "max_tokens": 512,
        "temperature": 0.2,
        "system": system_prompt,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(context, ensure_ascii=False)
                        + "\n\n仅返回严格匹配要求的单个 JSON 对象，不要包含额外说明。",
                    }
                ],
            }
        ],
    }
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        **(extra_headers or {}),
    }
    data = _post_json(url, headers, payload, timeout)
    raw_usage = data.get("usage") or {}
    in_tok = int(raw_usage.get("input_tokens", 0) or 0)
    out_tok = int(raw_usage.get("output_tokens", 0) or 0)
    usage = {
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "total_tokens": in_tok + out_tok,
    }
    parts = data.get("content") or []
    text = "".join(
        str(p.get("text") or "")
        for p in parts
        if isinstance(p, dict) and p.get("type") == "text"
    ).strip()
    if not text:
        raise BackendError("Anthropic Messages API 返回空内容")
    return _extract_json_object(text), usage


def _call_opencode(
    config: dict,
    system_prompt: str,
    context: dict,
    timeout: float,
    *,
    secret_override: SecretOverride | None = None,
) -> tuple[dict, dict]:
    profile = resolve_opencode_profile(
        config,
        secret_override=secret_override,
        project_hint=context.get("project_hint"),
    )
    wire_api = profile["wire_api"]
    base_url = profile["base_url"]
    api_key = profile["api_key"]
    model_id = profile["model_id"]
    headers = profile["headers"]
    effort = profile.get("reasoning_effort")

    if wire_api == "chat_completions":
        return _call_chat_completions(
            base_url,
            api_key,
            model_id,
            system_prompt,
            context,
            timeout,
            extra_headers=headers,
            reasoning_effort=effort,
        )
    if wire_api == "responses":
        return _call_responses_api(
            base_url,
            api_key,
            model_id,
            system_prompt,
            context,
            timeout,
            extra_headers=headers,
            reasoning_effort=effort,
        )
    if wire_api == "anthropic":
        return _call_anthropic_messages(
            base_url,
            api_key,
            model_id,
            system_prompt,
            context,
            timeout,
            extra_headers=headers,
        )
    if wire_api == "google":
        return _call_gemini(
            base_url,
            api_key,
            model_id,
            system_prompt,
            context,
            timeout,
            extra_headers=headers,
        )
    raise BackendError(f"不支持的 OpenCode wire_api: {wire_api}")


def _build_agy_prompt(system_prompt: str, context: dict) -> str:
    return (
        f"{EPHEMERAL_MARKER}\n"
        "严格约束：严禁调用任何工具、读取文件、搜索或运行命令；只根据下方规则和输入 JSON 直接输出一行合法 JSON。\n"
        '输出格式必须恰好为：{"action":"keep"|"rename","title":"...","reason":"..."}\n\n'
        f"=== 命名规则 ===\n{system_prompt}\n\n"
        f"=== 输入上下文 JSON ===\n{json.dumps(context, ensure_ascii=False)}"
    )


def _call_agy_cli(agy_bin: str, model: str, system_prompt: str, context: dict, timeout: float) -> tuple[dict, dict]:
    prompt = _build_agy_prompt(system_prompt, context)
    env = os.environ.copy()
    env["AGY_TITLE_WORKER"] = "1"
    args = [
        agy_bin,
        "-p",
        prompt,
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(SCHEMA, ensure_ascii=False),
    ]
    if model and model not in ("flash_lite", "flash", "pro"):
        args.extend(["--model", model])
    kwargs: dict = {"capture_output": True, "encoding": "utf-8", "env": env, "timeout": timeout}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run(args, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise BackendError("agy CLI 调用超时；原标题保留") from exc
    except OSError as exc:
        raise BackendError(f"agy CLI 启动失败: {exc}") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:300]
        raise BackendError(f"agy CLI 返回非零退出码 ({proc.returncode}): {err}")
    raw = (proc.stdout or "").strip()
    if not raw:
        raise BackendError("agy CLI 返回空输出")
    parsed = _extract_json_object(raw)
    usage: dict = {}
    if "action" not in parsed and isinstance(parsed.get("result"), (str, dict)):
        raw_usage = parsed.get("usage") or {}
        if isinstance(raw_usage, dict):
            usage = {
                "input_tokens": int(raw_usage.get("input_tokens", 0) or 0),
                "output_tokens": int(raw_usage.get("output_tokens", 0) or 0),
                "total_tokens": int(raw_usage.get("total_tokens", 0) or 0),
            }
        inner = parsed["result"]
        parsed = inner if isinstance(inner, dict) else _extract_json_object(str(inner))
    return parsed, usage


def _call_agy_rpc(
    config: dict,
    system_prompt: str,
    context: dict,
    timeout: float,
    *,
    rpc_client: LanguageServerClient | None = None,
) -> tuple[dict, dict]:
    agy_home = resolve_antigravity_home()
    rpc = rpc_client or LanguageServerClient.discover(agy_home)
    if rpc is None:
        raise BackendError("未检测到运行中的 Antigravity Language Server，无法使用 AGY 内置模型")

    model = (config.get("model") or "flash_lite").strip()
    prompt = _build_agy_prompt(system_prompt, context)
    deadline = time.monotonic() + timeout
    created = rpc.create_conversation(
        prompt,
        model=model,
        title=EPHEMERAL_WORKER_TITLE,
        tags=[EPHEMERAL_WORKER_TAG],
        timeout=min(10.0, max(2.0, timeout)),
    )
    temp_id = str(created.get("id") or "").strip()
    if not temp_id:
        raise BackendError("CreateConversation 未返回临时会话 ID")

    try:
        delay = 0.25
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BackendError("AGY 内置命名模型超时；原标题保留")
            time.sleep(min(delay, remaining))
            delay = min(0.5, delay + 0.1)
            conv = rpc.get_conversation(temp_id, timeout=min(5.0, max(1.0, deadline - time.monotonic())))
            if not conv:
                raise BackendError("AGY 临时工作会话意外消失")
            run_state = (conv.get("state") or {}).get("runState")
            if run_state == "RUN_STATE_IDLE":
                break
            if run_state == "RUN_STATE_CANCELLING":
                raise BackendError("AGY 临时工作会话被取消")

        text, usage = "", {}
        settle_deadline = min(deadline, time.monotonic() + 1.5)
        while True:
            t_path = resolve_transcript_path(agy_home, temp_id)
            if t_path:
                text, usage = extract_last_planner_response(t_path)
                if text:
                    break
            if time.monotonic() >= settle_deadline:
                break
            time.sleep(0.15)
        if not text:
            raise BackendError("AGY 内置模型未生成有效回复")
        return _extract_json_object(text), usage
    finally:
        try:
            rpc.delete_conversation(temp_id, timeout=5.0)
        except BackendError:
            pass


def inspect_agy_models(
    *,
    agy_home: Path | None = None,
    rpc_client: LanguageServerClient | None = None,
) -> dict:
    """读取本机 Antigravity 真实模型列表与内置 tier 别名说明。"""
    aliases = [
        {"id": "flash_lite", "label": "内置极速别名 (实测路由 gemini-3.5-flash-lite)"},
        {"id": "flash", "label": "内置常规别名 (实测当前路由至默认高阶 Hydrogen)"},
        {"id": "pro", "label": "内置高阶别名 (实测当前路由至 Hydrogen XHigh)"},
    ]
    home = agy_home or resolve_antigravity_home()
    rpc = rpc_client or LanguageServerClient.discover(home)
    models: list[dict] = []
    source = "disconnected"
    if rpc is not None:
        source = rpc.source
        try:
            models = rpc.list_models()
        except BackendError:
            models = []
    return {
        "source": source,
        "connected": rpc is not None,
        "models": models,
        "aliases": aliases,
    }


def _find_agy_cli(config: dict) -> str | None:
    explicit_bin = config.get("agy_bin")
    return shutil.which(explicit_bin) if explicit_bin else shutil.which("agy")


def resolve_agy_execution(
    config: dict,
    agy_home: Path | None = None,
    *,
    rpc_client: LanguageServerClient | None = None,
) -> tuple[str, object]:
    """按 agy_mode 统一解析 AGY 执行通道（auto 模式严格优先 RPC，未命中再回退 CLI）。"""
    mode = (config.get("agy_mode") or "auto").strip().lower()
    cli_bin = _find_agy_cli(config)
    home = agy_home or resolve_antigravity_home()

    if mode == "cli":
        if not cli_bin:
            raise BackendError("已配置 agy_mode=cli 但未找到 agy 可执行文件")
        return "cli", cli_bin

    rpc = rpc_client or LanguageServerClient.discover(home)
    if mode == "rpc":
        if rpc is None:
            raise BackendError("未检测到运行中的 Antigravity Language Server，无法使用 AGY 内置模型")
        return "rpc", rpc

    if rpc is not None:
        return "rpc", rpc
    if cli_bin:
        return "cli", cli_bin
    raise BackendError("未检测到运行中的 Antigravity Language Server，且未找到 agy CLI")


def inspect_backend_status(
    config: dict,
    *,
    agy_home: Path | None = None,
    rpc_client: LanguageServerClient | None = None,
    data_root: Path | None = None,
    secret_override: SecretOverride | None = None,
) -> dict:
    """统一探测当前配置模型后端的健康与就绪状态，供 doctor 与 MCP App 共用。"""
    provider = config.get("provider", "agy")
    if provider == "agy":
        cli_bin = _find_agy_cli(config)
        try:
            channel, target = resolve_agy_execution(config, agy_home, rpc_client=rpc_client)
        except BackendError as exc:
            return {
                "provider": "agy",
                "mode": config.get("agy_mode", "auto"),
                "agy_cli": cli_bin or "not_found",
                "ready": False,
                "error": str(exc),
                "detail": str(exc),
            }
        detail = (
            f"已连接 Language Server ({target.address}，来源 {target.source})"
            if channel == "rpc"
            else f"将使用 CLI ({target})"
        )
        return {
            "provider": "agy",
            "mode": channel,
            "model": config.get("model"),
            "agy_cli": cli_bin or "not_found",
            "ready": True,
            "detail": detail,
        }
    if provider == "opencode":
        try:
            profile = resolve_opencode_profile(config, data_root=data_root, secret_override=secret_override)
            source_label = {
                "draft": "面板临时输入密钥",
                "encrypted_store": "本地加密密钥",
                "opencode_config": "opencode.json",
                "opencode_auth": "opencode auth.json",
            }.get(profile.get("key_source") or "", profile.get("key_source") or "环境变量")
            return {
                "provider": "opencode",
                "provider_id": profile["provider_id"],
                "model_id": profile["model_id"],
                "wire_api": profile["wire_api"],
                "base_url": profile["base_url"],
                "api_key": "configured",
                "key_source": profile.get("key_source") or "",
                "ready": True,
                "detail": (
                    f"已解析 {profile['provider_id']}/{profile['model_id']} "
                    f"[{profile['wire_api']}] -> {profile['base_url']}（凭证来源：{source_label}；已自动注入 x-opencode-session）"
                ),
            }
        except BackendError as exc:
            return {"provider": "opencode", "ready": False, "error": str(exc), "detail": str(exc)}
    try:
        resolve_api_key(config, data_root=data_root, secret_override=secret_override)
        base_url = config.get("base_url") or (
            "https://generativelanguage.googleapis.com/v1beta"
            if provider == "gemini"
            else "https://api.openai.com/v1"
        )
        return {
            "provider": provider,
            "model": config.get("model"),
            "base_url": base_url,
            "api_key": "configured",
            "ready": True,
            "detail": f"凭证已就绪，目标端点 {base_url}",
        }
    except BackendError as exc:
        return {
            "provider": provider,
            "api_key": f"missing ({exc})",
            "ready": False,
            "error": str(exc),
            "detail": str(exc),
        }


def _call_agy(
    config: dict,
    system_prompt: str,
    context: dict,
    timeout: float,
    *,
    rpc_client: LanguageServerClient | None = None,
) -> tuple[dict, dict]:
    channel, target = resolve_agy_execution(config, rpc_client=rpc_client)
    if channel == "cli":
        return _call_agy_cli(str(target), config.get("model", "flash_lite"), system_prompt, context, timeout)
    return _call_agy_rpc(config, system_prompt, context, timeout, rpc_client=target)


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


def generate_json(
    config: dict,
    context: dict,
    policy_path: Path,
    *,
    before_model=None,
    rpc_client: LanguageServerClient | None = None,
    secret_override: SecretOverride | None = None,
) -> tuple[dict, dict]:
    deadline = time.monotonic() + config["model_timeout_seconds"]
    system_prompt = policy_path.read_text(encoding="utf-8")
    if before_model:
        before_model()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise BackendError("状态复核已耗尽本次模型时间预算")

    provider = config.get("provider", "agy")
    attempt = begin_attempt(config)
    usage: dict = {}
    status = "interrupted"
    try:
        if provider == "agy":
            result, usage = _call_agy(config, system_prompt, context, remaining, rpc_client=rpc_client)
        elif provider == "opencode":
            result, usage = _call_opencode(
                config,
                system_prompt,
                context,
                remaining,
                secret_override=secret_override,
            )
        elif provider == "gemini":
            api_key = resolve_api_key(config, secret_override=secret_override)
            result, usage = _call_gemini(
                config.get("base_url") or "",
                api_key,
                config["model"],
                system_prompt,
                context,
                remaining,
            )
        elif provider == "openai_compat":
            api_key = resolve_api_key(config, secret_override=secret_override)
            result, usage = _call_chat_completions(
                config.get("base_url") or "",
                api_key,
                config["model"],
                system_prompt,
                context,
                remaining,
                reasoning_effort=config.get("reasoning_effort"),
            )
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


def _generate_title_once(
    config: dict,
    context: dict,
    plugin_root: Path,
    *,
    before_model=None,
    rpc_client: LanguageServerClient | None = None,
    secret_override: SecretOverride | None = None,
) -> tuple[dict, dict]:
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
    result, usage = generate_json(
        config,
        context,
        plugin_root / "prompts/naming.md",
        before_model=before_model,
        rpc_client=rpc_client,
        secret_override=secret_override,
    )
    return normalize_project_prefix(result, context), usage


def generate_title(
    config: dict,
    context: dict,
    plugin_root: Path,
    *,
    before_model=None,
    rpc_client: LanguageServerClient | None = None,
    secret_override: SecretOverride | None = None,
) -> tuple[dict, dict]:
    deadline = time.monotonic() + config.get("model_timeout_seconds", 30)
    candidate, usage = _generate_title_once(
        config,
        context,
        plugin_root,
        before_model=before_model,
        rpc_client=rpc_client,
        secret_override=secret_override,
    )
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
            rpc_client=rpc_client,
            secret_override=secret_override,
        )
        usage = merge_usage(usage, retry_usage)
    return candidate, usage
