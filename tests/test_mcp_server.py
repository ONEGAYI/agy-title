from __future__ import annotations

import json
import os
from pathlib import Path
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
            self.assertIn("ocHeadersInput", html)
            self.assertIn("ocApiKeyInput", html)
            self.assertIn("directApiKeyInput", html)
            self.assertIn("checkBackendCapabilities", html)
            self.assertIn("agyModelSelect", html)
            self.assertIn("agyModelSearch", html)
            self.assertIn("agyPickerTrigger", html)
            self.assertIn("agyContextWarning", html)
            self.assertIn("agySwitchThirdPartyBtn", html)
            self.assertIn("AGENTS.md", html)
            self.assertIn("--tea-green", html)
            self.assertIn("--beige", html)
            self.assertIn("--cornsilk", html)
            self.assertIn("--papaya-whip", html)
            self.assertIn("--light-bronze", html)
            self.assertNotIn("tab-conversations", html)
            self.assertNotRegex(html, r"<script[^>]+src=")
            self.assertNotRegex(html, r'<link[^>]+href="https?:')

            tools_resp = server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
            tools = {t["name"]: t for t in tools_resp["result"]["tools"]}
            self.assertEqual(
                set(tools.keys()),
                {
                    "open_settings",
                    "get_title_settings",
                    "update_title_settings",
                    "app_get_dashboard",
                    "app_save_config",
                    "app_test_model",
                },
            )
            open_meta = tools["open_settings"]["_meta"]
            self.assertEqual(open_meta["ui"]["resourceUri"], mcp_server.SETTINGS_URI)
            ep_types = [e["type"] for e in open_meta["com.google.antigravity/ui"]["entrypoints"]]
            self.assertEqual(ep_types, ["aux_pane", "global"])
            self.assertEqual(tools["app_save_config"]["_meta"]["ui"]["visibility"], ["app"])

            update_props = tools["update_title_settings"]["inputSchema"]["properties"]
            for required_key in (
                "agy_bin",
                "opencode_config_path",
                "opencode_version",
                "opencode_headers",
                "max_context_chars",
                "max_parallel_workers",
            ):
                self.assertIn(required_key, update_props)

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
                upd_resp = server.call_tool(
                    "update_title_settings",
                    {
                        "provider": "opencode",
                        "model": "auto",
                        "opencode_config_path": str(oc_path),
                        "opencode_version": "1.19.0",
                        "opencode_headers": {"X-Tag": "custom"},
                        "max_context_chars": 12000,
                        "max_parallel_workers": 3,
                        "recent_turns": 4,
                    },
                )
                self.assertFalse(upd_resp.get("isError"))
                sc = upd_resp["structuredContent"]
                self.assertEqual(sc["config"]["provider"], "opencode")
                self.assertEqual(sc["config"]["model"], "auto")
                self.assertEqual(sc["config"]["opencode_version"], "1.19.0")
                self.assertEqual(sc["config"]["opencode_headers"], {"X-Tag": "custom"})
                self.assertEqual(sc["config"]["max_context_chars"], 12000)
                self.assertEqual(sc["config"]["max_parallel_workers"], 3)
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

                # 1) 直接保存明文 API Key：应加密落盘到 secrets.json，config.json 与所有返回体绝不含明文与密文
                raw_go_key = "oc_sk_303208f7145f_mcp_secret_CiRN"
                save_secret_resp = server.call_tool(
                    "app_save_config",
                    {
                        "patch": {
                            "provider": "opencode",
                            "model": "opencode-go/deepseek-v4.1-flash",
                            "opencode_wire_api": "chat_completions",
                            "api_key": raw_go_key,
                        }
                    },
                )
                self.assertFalse(save_secret_resp.get("isError"))
                sc_secret = save_secret_resp["structuredContent"]
                self.assertTrue(sc_secret["stored_secrets"]["opencode"]["configured"])
                self.assertEqual(sc_secret["stored_secrets"]["opencode"]["hint"], "oc_s••••CiRN")
                self.assertNotIn(raw_go_key, json.dumps(save_secret_resp, ensure_ascii=False))
                self.assertNotIn("enc:", json.dumps(save_secret_resp, ensure_ascii=False))

                cfg_disk = (root / "config.json").read_text(encoding="utf-8")
                self.assertNotIn(raw_go_key, cfg_disk)
                self.assertNotIn("api_key\":", cfg_disk)
                secrets_disk = (root / "secrets.json").read_text(encoding="utf-8")
                self.assertNotIn(raw_go_key, secrets_disk)

                # 2) 使用已加密保存的密钥执行 readiness 校验应直接通过，且回传最新 env_keys / stored_secrets 且不泄露密钥
                ready_resp = server.call_tool(
                    "app_test_model",
                    {
                        "draft_config": {
                            "provider": "opencode",
                            "model": "opencode-go/deepseek-v4.1-flash",
                        },
                        "run_sample": False,
                    },
                )
                self.assertFalse(ready_resp.get("isError"))
                self.assertTrue(ready_resp["structuredContent"]["ok"])
                self.assertIn("env_keys", ready_resp["structuredContent"])
                self.assertIn("stored_secrets", ready_resp["structuredContent"])
                self.assertNotIn(raw_go_key, json.dumps(ready_resp, ensure_ascii=False))

                # 3) 清除密钥后不再处于已保存状态，且失败试跑同样回传最新 env_keys / stored_secrets
                clear_resp = server.call_tool(
                    "app_save_config",
                    {
                        "patch": {
                            "provider": "opencode",
                            "model": "opencode-go/deepseek-v4.1-flash",
                            "clear_api_key": True,
                        }
                    },
                )
                self.assertFalse(clear_resp.get("isError"))
                self.assertFalse(clear_resp["structuredContent"]["stored_secrets"]["opencode"]["configured"])

                fail_test = server.call_tool(
                    "app_test_model",
                    {
                        "draft_config": {
                            "provider": "opencode",
                            "model": "opencode-go/deepseek-v4.1-flash",
                            "api_key_env": "MISSING_TEST_KEY_FOR_REFRESH",
                        },
                        "run_sample": False,
                    },
                )
                self.assertTrue(fail_test.get("isError"))
                self.assertIn("env_keys", fail_test["structuredContent"])
                self.assertIn("MISSING_TEST_KEY_FOR_REFRESH", fail_test["structuredContent"]["env_keys"])
                self.assertIn("stored_secrets", fail_test["structuredContent"])

                # 4) 往 api_key_env 误填明文 API Key 必须被拦截且不写入 config.json
                bad_save = server.call_tool(
                    "app_save_config",
                    {
                        "patch": {
                            "provider": "opencode",
                            "model": "opencode-go/deepseek-v4-flash",
                            "api_key_env": "oc_sk_3abcdef1234567890jiCEWPsQ5CiRN",
                        }
                    },
                )
                self.assertTrue(bad_save.get("isError"))
                self.assertIn("环境变量名", bad_save["structuredContent"]["error"])
                dash = server.call_tool("app_get_dashboard", {})["structuredContent"]
                self.assertIn("OPENCODE_API_KEY", dash["env_keys"])
                self.assertNotIn("oc_sk_", json.dumps(dash["config"], ensure_ascii=False))

                # 5) 历史 config.json 若残存明文 api_key 或非法明文 api_key_env，面板与诊断绝不回传明文
                legacy_secret = "oc_sk_legacy_leaked_in_old_config_7788"
                (root / "config.json").write_text(
                    json.dumps({
                        "provider": "opencode",
                        "model": "auto",
                        "api_key": legacy_secret,
                        "api_key_env": legacy_secret,
                    }),
                    encoding="utf-8",
                )
                legacy_dash = server.call_tool("app_get_dashboard", {})
                self.assertFalse(legacy_dash.get("isError"))
                self.assertNotIn(legacy_secret, json.dumps(legacy_dash, ensure_ascii=False))
                self.assertIsNone(legacy_dash["structuredContent"]["config"]["api_key_env"])

    def test_app_test_model_sample_and_auto_fallback_readiness(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            server = mcp_server.AgyTitleMcpServer(root=root)
            with patch("mcp_server.validate_backend_readiness", return_value={"ready": True, "detail": "mock ok"}), \
                 patch("mcp_server.generate_title", return_value=(
                     {"action": "rename", "title": "🧩 登录校验｜时区修复", "reason": "ok"},
                     {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15, "executed_model": "gemini-3.8-flash-low"},
                 )):
                res = server.call_tool("app_test_model", {"run_sample": True})
                self.assertFalse(res.get("isError"))
                sc = res["structuredContent"]
                self.assertTrue(sc["ok"])
                self.assertEqual(sc["candidate"]["title"], "🧩 登录校验｜时区修复")
                self.assertEqual(sc["usage"]["total_tokens"], 15)
                self.assertEqual(sc["executed_model"], "gemini-3.8-flash-low")

            with patch("mcp_server.inspect_agy_models", return_value={
                "source": "mock",
                "connected": True,
                "models": [{"id": "gemini-3.8-flash-low", "label": "Gemini 3.8 Flash (Low)", "enum": "M320", "tag_title": "Leaving Soon", "remaining_fraction": 0.41}],
                "aliases": [{"id": "flash_lite", "label": "内置极速别名"}],
            }):
                open_res = server.call_tool("open_settings", {})
                self.assertEqual(open_res["structuredContent"]["agy_models"]["models"][0]["id"], "gemini-3.8-flash-low")

            with patch("model_client.LanguageServerClient.discover", return_value=None), \
                 patch("shutil.which", return_value="C:/bin/agy.exe"):
                auto_check = server.call_tool(
                    "app_test_model",
                    {"draft_config": {"provider": "agy", "agy_mode": "auto"}, "run_sample": False},
                )
                self.assertFalse(auto_check.get("isError"))
                self.assertEqual(auto_check["structuredContent"]["readiness"]["mode"], "cli")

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

    def test_install_plugin_rewrites_docs_links_in_installed_readme(self):
        sample = (
            "![hero](docs/images/hero-banner.png)\n"
            "![sub](./docs/images/sub-pic.gif \"title\")\n"
            "[边界](docs/使用与边界.md)\n"
            "[许可](LICENSE)\n"
            "保留行内代码 `docs/images/hero-banner.png` 不改写。\n"
        )
        rewritten_sample = agy_title.rewrite_readme_for_install(sample)
        self.assertIn(
            "![hero](https://raw.githubusercontent.com/ONEGAYI/agy-title/master/docs/images/hero-banner.png)",
            rewritten_sample,
        )
        self.assertIn(
            '![sub](https://raw.githubusercontent.com/ONEGAYI/agy-title/master/docs/images/sub-pic.gif "title")',
            rewritten_sample,
        )
        self.assertIn(
            "[边界](https://github.com/ONEGAYI/agy-title/blob/master/docs/%E4%BD%BF%E7%94%A8%E4%B8%8E%E8%BE%B9%E7%95%8C.md)",
            rewritten_sample,
        )
        self.assertIn("[许可](LICENSE)", rewritten_sample)
        self.assertIn("`docs/images/hero-banner.png`", rewritten_sample)

        with tempfile.TemporaryDirectory() as tmp:
            plugin_target = Path(tmp) / "plugin"
            agy_title.install_plugin(plugin_target)
            installed_readme = (plugin_target / "README.md").read_text(encoding="utf-8")
            source_readme = (agy_title.ROOT / "README.md").read_text(encoding="utf-8")

            self.assertIn("](docs/images/hero-banner.png)", source_readme)
            self.assertNotIn("](docs/", installed_readme)
            self.assertNotIn("](./docs/", installed_readme)
            self.assertIn(
                "![agy-title 首屏横幅](https://raw.githubusercontent.com/ONEGAYI/agy-title/master/docs/images/hero-banner.png)",
                installed_readme,
            )
            self.assertIn(
                "[详细使用与数据边界](https://github.com/ONEGAYI/agy-title/blob/master/docs/%E4%BD%BF%E7%94%A8%E4%B8%8E%E8%BE%B9%E7%95%8C.md)",
                installed_readme,
            )
            self.assertIn("[MIT 许可证](LICENSE)", installed_readme)


if __name__ == "__main__":
    unittest.main()
