#!/usr/bin/env python3
"""纯 Python 标准库 stdio MCP Server，提供 AGY Title 原生交互设置面板（MCP App）。"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import time
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agy_adapter import (  # noqa: E402
    BackendError,
    LanguageServerClient,
    resolve_antigravity_home,
)
import agy_title  # noqa: E402
from model_client import (  # noqa: E402
    SecretOverride,
    generate_title,
    inspect_agy_models,
    inspect_backend_status,
    inspect_opencode_environment,
    probe_environment_keys,
)
from secret_store import describe_secrets  # noqa: E402
from usage_ledger import usage_report, usage_scope  # noqa: E402

ROOT = SCRIPTS_DIR.parent
SETTINGS_URI = "ui://agy-title/settings.html"
HTML_MIME = "text/html;profile=mcp-app"
SUPPORTED_PROTOCOLS = (
    "2026-01-26",
    "2025-11-25",
    "2025-11-21",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
SERVER_VERSION = "0.3.0"


def _default_test_context(draft_config: dict) -> dict:
    return {
        "current_title": "New Conversation",
        "original_goal": "帮我排查登录接口返回 401 token 过期的问题并添加单元测试",
        "recent_turns": [
            {
                "id": "1",
                "messages": [
                    {
                        "role": "user",
                        "text": "帮我排查登录接口返回 401 token 过期的问题并添加单元测试",
                    },
                    {
                        "role": "assistant",
                        "text": "已定位是 refresh token 时区偏移导致提前失效，已修改校验逻辑并补充单测。",
                    },
                ],
            }
        ],
        "project_hint": "auth-service",
        "conflicting_titles": [],
        "recent_titles": [],
        "config_hint": {
            "provider": draft_config.get("provider"),
            "model": draft_config.get("model"),
        },
    }


def _redact_doctor(doc: dict) -> dict:
    return {
        "python": doc.get("python", ""),
        "agy_home": doc.get("agy_home", ""),
        "db_exists": bool(doc.get("db_exists")),
        "data_dir": doc.get("data_dir", ""),
        "rpc_server": doc.get("rpc_server") or {"status": "not_found"},
        "model_backend": doc.get("model_backend") or {},
        "plugin_installed": bool(doc.get("plugin_installed")),
        "mcp_configured": bool(doc.get("mcp_configured")),
    }


def build_dashboard(root: Path) -> dict:
    config = agy_title.load_config(root)
    safe_config = agy_title.redact_config_for_display(config)
    doc = agy_title.doctor(root, config)
    return {
        "version": SERVER_VERSION,
        "config": safe_config,
        "defaults": agy_title.DEFAULTS,
        "doctor": _redact_doctor(doc),
        "agy_models": inspect_agy_models(),
        "opencode_env": inspect_opencode_environment(safe_config),
        "env_keys": probe_environment_keys(safe_config),
        "stored_secrets": describe_secrets(root),
        "usage": usage_report(root),
    }


def validate_backend_readiness(
    draft_config: dict,
    *,
    data_root: Path | None = None,
    secret_override: SecretOverride | None = None,
) -> dict:
    status = inspect_backend_status(draft_config, data_root=data_root, secret_override=secret_override)
    if not status.get("ready"):
        raise BackendError(status.get("error") or "命名模型后端未就绪")
    return status


def _dashboard_summary_text(dashboard: dict) -> str:
    cfg = dashboard["config"]
    doc = dashboard["doctor"]
    rpc = doc.get("rpc_server") or {}
    backend = doc.get("model_backend") or {}
    lines = [
        f"AGY Title 设置面板已就绪 (v{dashboard['version']})",
        f"- 自动命名状态: {'已开启' if cfg.get('enabled') else '已暂停'}",
        f"- 命名后端 (provider): {cfg.get('provider')} | 模型 (model): {cfg.get('model')}",
        f"- Language Server RPC: {rpc.get('status')} ({rpc.get('address') or 'N/A'})",
        f"- 后端就绪状态: {'就绪' if backend.get('ready') else '未就绪'}",
    ]
    agy_list = (dashboard.get("agy_models") or {}).get("models") or []
    if agy_list:
        lines.append(f"- 探测到本机 AGY 可用模型: {len(agy_list)} 个")
    oc_small = (dashboard.get("opencode_env") or {}).get("small_model")
    if oc_small:
        lines.append(f"- 检测到本机 OpenCode small_model: {oc_small}")
    return "\n".join(lines)


class AgyTitleMcpServer:
    """实现 Antigravity MCP Apps 协议规范的本地状态与设置服务。"""

    def __init__(self, root: Path | None = None, plugin_root: Path | None = None):
        self.root = root or agy_title.data_dir()
        self.plugin_root = plugin_root or ROOT

    def _read_settings_html(self) -> str:
        html_path = self.plugin_root / "assets" / "settings.html"
        if not html_path.is_file():
            raise BackendError(f"缺少设置面板模板: {html_path}")
        return html_path.read_text(encoding="utf-8")

    def list_resources(self) -> list[dict]:
        return [
            {
                "uri": SETTINGS_URI,
                "name": "AGY Title 设置面板",
                "description": "配置自动命名模型后端（AGY 内置 / OpenCode / 直连 API）、测试连通性与查看诊断用量。",
                "mimeType": HTML_MIME,
                "_meta": {"ui": {"prefersBorder": False}},
            }
        ]

    def read_resource(self, uri: str) -> dict:
        if uri != SETTINGS_URI:
            raise ValueError(f"未知资源 URI: {uri}")
        return {
            "contents": [
                {
                    "uri": SETTINGS_URI,
                    "mimeType": HTML_MIME,
                    "text": self._read_settings_html(),
                    "_meta": {"ui": {"prefersBorder": False}},
                }
            ]
        }

    def list_tools(self) -> list[dict]:
        return [
            {
                "name": "open_settings",
                "title": "AGY Title 设置",
                "description": (
                    "打开 AGY Title 交互式设置面板（配置命名模型后端、运行参数、测试生成效果与查看用量诊断）。"
                    "所有参数均可选。"
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "section": {
                            "type": "string",
                            "enum": ["model", "usage"],
                            "description": "默认聚焦的面板标签页（model / usage）。",
                        }
                    },
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "openWorldHint": False},
                "_meta": {
                    "ui": {"resourceUri": SETTINGS_URI, "visibility": ["model", "app"]},
                    "com.google.antigravity/ui": {
                        "entrypoints": [
                            {"type": "aux_pane", "title": "AGY Title"},
                            {"type": "global", "title": "AGY Title"},
                        ]
                    },
                },
            },
            {
                "name": "get_title_settings",
                "title": "读取 AGY Title 配置",
                "description": "只读返回当前 AGY Title 模型配置、OpenCode 本机探测信息与运行健康状态。",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                "annotations": {"readOnlyHint": True, "openWorldHint": False},
                "_meta": {"ui": {"visibility": ["model", "app"]}},
            },
            {
                "name": "update_title_settings",
                "title": "更新 AGY Title 配置",
                "description": "修改 AGY Title 的模型后端（agy / opencode / gemini / openai_compat）、model 名、端点或运行参数并持久化。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "enabled": {"type": "boolean", "description": "是否启用自动命名"},
                        "provider": {
                            "type": "string",
                            "enum": ["agy", "opencode", "gemini", "openai_compat"],
                            "description": "模型后端类型",
                        },
                        "model": {"type": "string", "description": "模型名称或 provider/model"},
                        "base_url": {"type": ["string", "null"], "description": "自定义 API Base URL"},
                        "api_key": {
                            "type": ["string", "null"],
                            "description": "直接保存的 API Key（持久化时自动加密存入本地 secrets.json，不存明文）",
                        },
                        "clear_api_key": {
                            "type": "boolean",
                            "description": "是否清除当前后端已加密保存的 API Key",
                        },
                        "api_key_env": {"type": ["string", "null"], "description": "API Key 环境变量名（可选，勿填明文密钥）"},
                        "agy_mode": {"type": "string", "enum": ["auto", "rpc", "cli"]},
                        "agy_bin": {"type": ["string", "null"], "description": "显式指定 agy CLI 路径"},
                        "opencode_wire_api": {
                            "type": "string",
                            "enum": ["auto", "chat_completions", "responses", "anthropic", "google"],
                        },
                        "opencode_config_path": {"type": ["string", "null"], "description": "自定义 opencode.json(c) 路径"},
                        "opencode_version": {"type": ["string", "null"], "description": "自定义 OpenCode User-Agent 版本号"},
                        "opencode_headers": {
                            "type": ["object", "null"],
                            "additionalProperties": {"type": "string"},
                            "description": "附加到 OpenCode 请求的自定义 HTTP 头对象",
                        },
                        "reasoning_effort": {
                            "type": ["string", "null"],
                            "enum": ["none", "minimal", "low", "medium", "high", "max", None],
                        },
                        "recent_turns": {"type": "integer", "minimum": 3, "maximum": 5},
                        "max_context_chars": {"type": "integer", "minimum": 3000, "maximum": 20000},
                        "model_timeout_seconds": {"type": "integer", "minimum": 10, "maximum": 110},
                        "max_parallel_workers": {"type": "integer", "minimum": 1, "maximum": 8},
                    },
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
                "_meta": {"ui": {"visibility": ["model", "app"]}},
            },
            {
                "name": "app_get_dashboard",
                "title": "刷新设置面板状态",
                "description": "供设置面板 UI 刷新配置、本机 OpenCode 模型探测、环境变量检测、诊断与用量。",
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": True, "openWorldHint": False},
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "app_save_config",
                "title": "保存设置面板配置",
                "description": "校验并原子持久化插件配置。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "patch": {"type": "object"},
                        "reset_defaults": {"type": "boolean"},
                    },
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
                "_meta": {"ui": {"visibility": ["app"]}},
            },
            {
                "name": "app_test_model",
                "title": "测试命名模型",
                "description": "使用已保存配置或界面未保存草稿执行配置解析与可选实机样本试跑。",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "draft_config": {"type": "object"},
                        "run_sample": {"type": "boolean"},
                    },
                    "additionalProperties": False,
                },
                "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True},
                "_meta": {"ui": {"visibility": ["app"]}},
            },
        ]

    def call_tool(self, name: str, arguments: dict | None = None) -> dict:
        args = arguments if isinstance(arguments, dict) else {}
        try:
            if name == "open_settings":
                dashboard = build_dashboard(self.root)
                section = args.get("section") if args.get("section") in ("model", "usage") else "model"
                return {
                    "content": [{"type": "text", "text": _dashboard_summary_text(dashboard)}],
                    "structuredContent": {**dashboard, "initial_section": section},
                }

            if name == "get_title_settings":
                dashboard = build_dashboard(self.root)
                return {
                    "content": [{"type": "text", "text": _dashboard_summary_text(dashboard)}],
                    "structuredContent": dashboard,
                }

            if name == "update_title_settings":
                api_key = args.get("api_key") if isinstance(args.get("api_key"), str) else None
                clear_api_key = bool(args.get("clear_api_key"))
                clean_args = {k: v for k, v in args.items() if k not in ("api_key", "clear_api_key")}
                updated = agy_title.update_config(
                    self.root,
                    clean_args,
                    api_key=api_key,
                    clear_api_key=clear_api_key,
                )
                dashboard = build_dashboard(self.root)
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": f"已更新配置：provider={updated['provider']}, model={updated['model']}, enabled={updated['enabled']}",
                        }
                    ],
                    "structuredContent": dashboard,
                }

            if name == "app_get_dashboard":
                dashboard = build_dashboard(self.root)
                return {
                    "content": [{"type": "text", "text": "ok"}],
                    "structuredContent": dashboard,
                }

            if name == "app_save_config":
                patch = args.get("patch") if isinstance(args.get("patch"), dict) else {}
                reset_defaults = bool(args.get("reset_defaults"))
                api_key = patch.get("api_key") if isinstance(patch.get("api_key"), str) else None
                clear_api_key = bool(patch.get("clear_api_key"))
                clean_patch = {k: v for k, v in patch.items() if k not in ("api_key", "clear_api_key")}
                agy_title.update_config(
                    self.root,
                    clean_patch,
                    reset_defaults=reset_defaults,
                    api_key=api_key,
                    clear_api_key=clear_api_key,
                )
                dashboard = build_dashboard(self.root)
                return {
                    "content": [{"type": "text", "text": "配置已保存"}],
                    "structuredContent": dashboard,
                }

            if name == "app_test_model":
                current = agy_title.load_config(self.root)
                draft = args.get("draft_config") if isinstance(args.get("draft_config"), dict) else {}
                transient_api_key = str(draft.get("api_key") or "").strip()
                clear_api_key = bool(draft.get("clear_api_key"))
                clean_draft = {k: v for k, v in draft.items() if k not in ("api_key", "clear_api_key")}
                fresh_env_keys = probe_environment_keys(agy_title.redact_config_for_display(current))
                fresh_secrets = describe_secrets(self.root)
                try:
                    merged = agy_title.validate_config({**current, **clean_draft})
                    fresh_env_keys = probe_environment_keys(merged)
                    override = (
                        SecretOverride(api_key=transient_api_key, ignore_stored=clear_api_key and not transient_api_key)
                        if (transient_api_key or clear_api_key)
                        else None
                    )
                    readiness = validate_backend_readiness(merged, data_root=self.root, secret_override=override)
                    if not args.get("run_sample"):
                        return {
                            "content": [{"type": "text", "text": readiness["detail"]}],
                            "structuredContent": {
                                "ok": True,
                                "mode": "check",
                                "readiness": readiness,
                                "env_keys": fresh_env_keys,
                                "stored_secrets": fresh_secrets,
                            },
                        }
                    started = time.monotonic()
                    rpc_client = None
                    if merged.get("provider") == "agy":
                        rpc_client = LanguageServerClient.discover(resolve_antigravity_home())
                    with usage_scope(self.root, "settings_test", "settings-panel"):
                        candidate, usage = generate_title(
                            merged,
                            _default_test_context(merged),
                            self.plugin_root,
                            rpc_client=rpc_client,
                            secret_override=override,
                        )
                    candidate = agy_title.validate_candidate(candidate, "New Conversation")
                    elapsed_ms = int((time.monotonic() - started) * 1000)
                    executed_model = str((usage or {}).get("executed_model") or "")
                    exec_note = f" [实际执行模型: {executed_model}]" if executed_model else ""
                    return {
                        "content": [
                            {
                                "type": "text",
                                "text": f"模型试跑成功（{elapsed_ms} ms）{exec_note}：{candidate.get('title') or candidate.get('action')}",
                            }
                        ],
                        "structuredContent": {
                            "ok": True,
                            "mode": "sample",
                            "readiness": readiness,
                            "candidate": candidate,
                            "usage": usage,
                            "executed_model": executed_model,
                            "elapsed_ms": elapsed_ms,
                            "env_keys": fresh_env_keys,
                            "stored_secrets": fresh_secrets,
                        },
                    }
                except Exception as exc:
                    return {
                        "isError": True,
                        "content": [{"type": "text", "text": str(exc)}],
                        "structuredContent": {
                            "ok": False,
                            "error": str(exc),
                            "env_keys": fresh_env_keys,
                            "stored_secrets": fresh_secrets,
                        },
                    }

            raise ValueError(f"未知工具: {name}")
        except Exception as exc:
            return {
                "isError": True,
                "content": [{"type": "text", "text": str(exc)}],
                "structuredContent": {"ok": False, "error": str(exc)},
            }

    def handle_message(self, msg: dict) -> dict | None:
        if not isinstance(msg, dict):
            return None
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        if req_id is None:
            # 通知类消息（如 notifications/initialized, notifications/cancelled）无需回包
            return None

        try:
            if method == "initialize":
                req_ver = str(params.get("protocolVersion") or "").strip()
                protocol = req_ver if req_ver in SUPPORTED_PROTOCOLS else "2025-11-25"
                result: dict[str, Any] = {
                    "protocolVersion": protocol,
                    "capabilities": {
                        "tools": {},
                        "resources": {},
                    },
                    "serverInfo": {
                        "name": "agy-title",
                        "version": SERVER_VERSION,
                    },
                }
            elif method == "ping":
                result = {}
            elif method == "resources/list":
                result = {"resources": self.list_resources()}
            elif method == "resources/read":
                result = self.read_resource(str(params.get("uri") or ""))
            elif method == "tools/list":
                result = {"tools": self.list_tools()}
            elif method == "tools/call":
                tool_name = str(params.get("name") or "")
                tool_args = params.get("arguments")
                result = self.call_tool(tool_name, tool_args if isinstance(tool_args, dict) else {})
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": str(exc)},
            }


def _read_next_message(stdin_buf) -> dict | None:
    while True:
        line_bytes = stdin_buf.readline()
        if not line_bytes:
            return None
        stripped = line_bytes.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stdin_buf.readline()
                if not hdr or not hdr.strip():
                    break
            body = stdin_buf.read(length)
            return json.loads(body.decode("utf-8"))
        return json.loads(stripped.decode("utf-8"))


def main() -> int:
    server = AgyTitleMcpServer()
    stdin_buf = sys.stdin.buffer
    stdout_buf = sys.stdout.buffer
    while True:
        try:
            msg = _read_next_message(stdin_buf)
        except Exception as exc:
            sys.stderr.write(f"[agy-title mcp] JSON parse error: {exc}\n")
            sys.stderr.flush()
            continue
        if msg is None:
            break
        resp = server.handle_message(msg)
        if resp is not None:
            encoded = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
            stdout_buf.write(encoded)
            stdout_buf.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
