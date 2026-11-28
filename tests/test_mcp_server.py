from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import agy_title  # noqa: E402
import mcp_server  # noqa: E402


class TestMcpServerAndPanel(unittest.TestCase):
    def test_mcp_protocol_initialize_resources_and_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            server = mcp_server.AgyTitleMcpServer(root=root)

            init_resp = server.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2026-01-26"},
            })
            self.assertEqual(init_resp["result"]["protocolVersion"], "2026-01-26")
            self.assertIn("resources", init_resp["result"]["capabilities"])
            self.assertIn("tools", init_resp["result"]["capabilities"])

            res_list = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "resources/list"})
            resources = res_list["result"]["resources"]
            self.assertEqual(len(resources), 1)
            self.assertEqual(resources[0]["uri"], mcp_server.SETTINGS_URI)
            self.assertEqual(resources[0]["mimeType"], mcp_server.HTML_MIME)

            res_read = server.handle_message({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "resources/read",
                "params": {"uri": mcp_server.SETTINGS_URI},
            })
            html = res_read["result"]["contents"][0]["text"]
            self.assertIn("ui/initialize", html)
            self.assertIn("ui/notifications/initialized", html)
            self.assertIn("ui/notifications/host-context-changed", html)
            self.assertNotRegex(html, r'<script[^>]+src=')
            self.assertNotRegex(html, r'<link[^>]+href="https?:')

            tools_resp = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
            tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
            open_meta = tools["open_settings"]["_meta"]
            self.assertEqual(open_meta["ui"]["resourceUri"], mcp_server.SETTINGS_URI)
            ep_types = [e["type"] for e in open_meta["com.google.antigravity/ui"]["entrypoints"]]
            self.assertEqual(ep_types, ["aux_pane", "global"])
            self.assertEqual(tools["app_save_config"]["_meta"]["ui"]["visibility"], ["app"])

    def test_app_save_config_update_and_secret_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            oc_path = Path(tmp) / "opencode.json"
            secret_token = "sk-super-secret-value-9999"
            oc_path.write_text(
                json.dumps({
                    "small_model": "deepseek/deepseek-v4-flash",
                    "provider": {
                        "deepseek": {
                            "options": {
                                "baseURL": "https://api.deepseek.com",
                                "apiKey": secret_token,
                            },
                            "models": {"deepseek-v4-flash": {}},
                        }
                    },
                }),
                encoding="utf-8",
            )
            server = mcp_server.AgyTitleMcpServer(root=root)

            with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-env-secret-1234"}, clear=False):
                save_resp = server.call_tool(
                    "app_save_config",
                    {
                        "patch": {
                            "provider": "opencode",
                            "model": "auto",
                            "opencode_config_path": str(oc_path),
                            "recent_turns": 4,
                        }
                    },
                )
                self.assertFalse(save_resp.get("isError"))
                sc = save_resp["structuredContent"]
                self.assertEqual(sc["config"]["provider"], "opencode")
                self.assertEqual(sc["config"]["model"], "auto")
                self.assertEqual(sc["config"]["recent_turns"], 4)

                # 确保所有结构化返回文本绝不泄露 API Key 原文
                serialized = json.dumps(sc, ensure_ascii=False)
                self.assertNotIn(secret_token, serialized)
                self.assertNotIn("sk-env-secret-1234", serialized)
                self.assertTrue(sc["env_keys"]["OPENAI_API_KEY"])
                self.assertIn("deepseek/deepseek-v4-flash", sc["opencode_env"]["suggested_models"])

                test_resp = server.call_tool(
                    "app_test_model",
                    {
                        "draft_config": {
                            "provider": "opencode",
                            "model": "deepseek/deepseek-v4-flash",
                            "opencode_config_path": str(oc_path),
                        },
                        "run_sample": False,
                    },
                )
                self.assertFalse(test_resp.get("isError"))
                self.assertTrue(test_resp["structuredContent"]["ok"])
                self.assertEqual(test_resp["structuredContent"]["readiness"]["provider_id"], "deepseek")

                reset_resp = server.call_tool("app_save_config", {"reset_defaults": True})
                self.assertEqual(reset_resp["structuredContent"]["config"]["provider"], "agy")
                self.assertEqual(reset_resp["structuredContent"]["config"]["model"], "flash_lite")

    def test_app_test_model_sample_and_conversation_action(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            server = mcp_server.AgyTitleMcpServer(root=root)
            with patch("mcp_server.validate_backend_readiness", return_value={"ready": True, "detail": "mock ok"}), \
                 patch("mcp_server.generate_title", return_value=(
                     {"action": "rename", "title": "🧩 登录校验｜时区修复", "reason": "ok"},
                     {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
                 )):
                res = server.call_tool("app_test_model", {"run_sample": True})
                self.assertFalse(res.get("isError"))
                sc = res["structuredContent"]
                self.assertTrue(sc["ok"])
                self.assertEqual(sc["candidate"]["title"], "🧩 登录校验｜时区修复")
                self.assertEqual(sc["usage"]["total_tokens"], 15)

            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            fake_conv = {
                "id": cid,
                "name": "Initial",
                "cwd": "/repo/app",
                "turns": [{"id": "1", "messages": [{"role": "user", "text": "fix"}]}],
                "is_subagent": False,
            }
            with patch.object(mcp_server.AntigravityBackend, "read", return_value=fake_conv), \
                 patch.object(mcp_server.AntigravityBackend, "list_conversations", return_value=[{"id": cid, "title": "Initial"}]):
                lock_res = server.call_tool("app_conversation_action", {"conversation_id": cid, "action": "lock"})
                self.assertEqual(lock_res["structuredContent"]["result"]["status"], "locked")
                self.assertTrue(lock_res["structuredContent"]["conversations"][0]["locked"])

                unlock_res = server.call_tool("app_conversation_action", {"conversation_id": cid, "action": "unlock"})
                self.assertEqual(unlock_res["structuredContent"]["result"]["status"], "unlocked")
                self.assertFalse(unlock_res["structuredContent"]["conversations"][0]["locked"])

    def test_stdio_ndjson_end_to_end_and_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp) / "data"
            plugin_target = Path(tmp) / "plugin"
            install_info = agy_title.install_plugin(plugin_target)
            self.assertEqual(install_info["status"], "installed")
            self.assertTrue((plugin_target / "mcp_config.json").is_file())
            self.assertTrue((plugin_target / "assets" / "settings.html").is_file())
            self.assertTrue((plugin_target / "scripts" / "mcp_server.py").is_file())

            mcp_cfg = json.loads((plugin_target / "mcp_config.json").read_text(encoding="utf-8"))
            self.assertIn("settings", mcp_cfg["mcpServers"])
            self.assertNotIn("PLUGIN_ROOT", mcp_cfg["mcpServers"]["settings"].get("env", {}))

            env = os.environ.copy()
            env["AGY_TITLE_DATA"] = str(data_root)
            requests_payload = "\n".join([
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": mcp_server.SETTINGS_URI}}),
            ]) + "\n"
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", str(plugin_target / "scripts" / "mcp_server.py")],
                input=requests_payload,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
            self.assertEqual([item["id"] for item in lines], [1, 2, 3])
            self.assertIn("open_settings", [t["name"] for t in lines[1]["result"]["tools"]])
            self.assertIn("AGY Title 设置", lines[2]["result"]["contents"][0]["text"])


if __name__ == "__main__":
    unittest.main()
