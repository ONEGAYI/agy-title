from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from agy_adapter import EPHEMERAL_MARKER, EPHEMERAL_WORKER_TAG  # noqa: E402
import model_client  # noqa: E402
from usage_ledger import usage_report, usage_scope  # noqa: E402


class _FakeHTTPResponse:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class _FakeRPC:
    def __init__(self, agy_home: Path, reply_texts: str | list[str], *, fail_parse: bool = False, executed_model: str = ""):
        self.agy_home = agy_home
        self.reply_texts = [reply_texts] if isinstance(reply_texts, str) else list(reply_texts)
        self.fail_parse = fail_parse
        self.executed_model = executed_model
        self.created: list[dict] = []
        self.deleted: list[str] = []
        self.polls = 0
        self.temp_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    def create_conversation(self, prompt: str, *, model: str = "flash_lite", title: str = "", tags=None, project_id=None, timeout=10.0):
        idx = min(len(self.created), len(self.reply_texts) - 1)
        reply = self.reply_texts[idx]
        self.polls = 0
        self.created.append({"prompt": prompt, "model": model, "title": title, "tags": tags})
        t_path = self.agy_home / "brain" / self.temp_id / ".system_generated" / "logs" / "transcript_full.jsonl"
        t_path.parent.mkdir(parents=True, exist_ok=True)
        step_payload = {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "input_tokens": 500,
            "output_tokens": 20,
            "content": "not json" if self.fail_parse else reply,
        }
        if self.executed_model:
            step_payload["model"] = self.executed_model
        t_path.write_text(json.dumps(step_payload, ensure_ascii=False) + "\n", encoding="utf-8")
        return {"id": self.temp_id, "state": {"runState": "RUN_STATE_RUNNING"}}

    def get_conversation(self, conversation_id: str, *, timeout=5.0):
        self.polls += 1
        return {
            "id": conversation_id,
            "state": {"runState": "RUN_STATE_RUNNING" if self.polls < 2 else "RUN_STATE_IDLE"},
        }

    def delete_conversation(self, conversation_id: str, *, timeout=5.0):
        self.deleted.append(conversation_id)


class TestModelClient(unittest.TestCase):
    def setUp(self):
        self._isolated_data_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._isolated_data_dir.cleanup)
        env_patcher = patch.dict(os.environ, {"AGY_TITLE_DATA": self._isolated_data_dir.name}, clear=False)
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def test_agy_rpc_ephemeral_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            agy_home = Path(tmp) / "agy_home"
            root = Path(tmp) / "data"
            plugin_root = Path(__file__).resolve().parents[1]
            fake_rpc = _FakeRPC(
                agy_home,
                json.dumps({"action": "rename", "title": "🧩 agy-title｜内置模型调用", "reason": "ok"}, ensure_ascii=False),
            )
            config = {"provider": "agy", "model": "flash_lite", "agy_mode": "rpc", "model_timeout_seconds": 15}
            context = {
                "current_title": "New Chat",
                "project_hint": "agy-title",
                "original_goal": "支持内置模型",
                "recent_turns": [{"id": "1", "messages": [{"role": "user", "text": "支持内置模型"}]}],
            }
            with patch.dict(os.environ, {"AGY_TITLE_HOME": str(agy_home)}):
                with usage_scope(root, "naming", "conv-1"):
                    res, usage = model_client.generate_title(config, context, plugin_root, rpc_client=fake_rpc)

            self.assertEqual(res["title"], "🧩 agy-title｜内置模型调用")
            self.assertEqual(usage["total_tokens"], 520)
            self.assertEqual(len(fake_rpc.created), 1)
            self.assertEqual(fake_rpc.created[0]["tags"], [EPHEMERAL_WORKER_TAG])
            self.assertIn(EPHEMERAL_MARKER, fake_rpc.created[0]["prompt"])
            self.assertEqual(fake_rpc.deleted, [fake_rpc.temp_id])

            # 即使响应解析失败，也必须调用 delete_conversation 清理临时会话
            bad_rpc = _FakeRPC(agy_home, "", fail_parse=True)
            with patch.dict(os.environ, {"AGY_TITLE_HOME": str(agy_home)}):
                with self.assertRaises(model_client.BackendError):
                    model_client.generate_title(config, context, plugin_root, rpc_client=bad_rpc)
            self.assertEqual(bad_rpc.deleted, [bad_rpc.temp_id])

    def test_agy_cli_mode(self):
        plugin_root = Path(__file__).resolve().parents[1]
        config = {"provider": "agy", "model": "gemini-3.5-flash-lite", "agy_mode": "cli", "model_timeout_seconds": 15}
        context = {
            "current_title": "New Chat",
            "project_hint": "",
            "original_goal": "测试 CLI 调用",
            "recent_turns": [{"id": "1", "messages": [{"role": "user", "text": "测试 CLI 调用"}]}],
        }

        class FakeProc:
            returncode = 0
            stdout = json.dumps({
                "result": json.dumps({"action": "rename", "title": "🧩 agy CLI｜集成测试", "reason": "ok"}, ensure_ascii=False),
                "usage": {"input_tokens": 30, "output_tokens": 10, "total_tokens": 40},
            })
            stderr = ""

        with patch("shutil.which", return_value="C:/bin/agy.exe"), \
             patch("subprocess.run", return_value=FakeProc()) as mock_run:
            res, usage = model_client.generate_title(config, context, plugin_root)
        self.assertEqual(res["title"], "🧩 agy CLI｜集成测试")
        self.assertEqual(usage["total_tokens"], 40)
        self.assertEqual(mock_run.call_args.kwargs["env"]["AGY_TITLE_WORKER"], "1")

        # auto 模式应优先 RPC；仅当无可用 RPC 时回退到 PATH 中的 agy CLI
        auto_cfg = {"provider": "agy", "model": "flash_lite", "agy_mode": "auto", "model_timeout_seconds": 15}
        with patch.object(model_client.LanguageServerClient, "discover", return_value=None), \
             patch("shutil.which", return_value="C:/bin/agy.exe"), \
             patch("subprocess.run", return_value=FakeProc()) as mock_auto:
            res_auto, _ = model_client.generate_title(auto_cfg, context, plugin_root)
        self.assertEqual(res_auto["title"], "🧩 agy CLI｜集成测试")
        self.assertEqual(mock_auto.call_args[0][0][0], "C:/bin/agy.exe")

        with tempfile.TemporaryDirectory() as tmp:
            agy_home = Path(tmp) / "agy_home"
            fake_rpc = _FakeRPC(
                agy_home,
                json.dumps({"action": "rename", "title": "🧩 RPC｜优先命中", "reason": "ok"}, ensure_ascii=False),
            )
            auto_with_bin = {**auto_cfg, "agy_bin": "agy"}
            with patch.dict(os.environ, {"AGY_TITLE_HOME": str(agy_home)}), \
                 patch.object(model_client.LanguageServerClient, "discover", return_value=fake_rpc), \
                 patch("shutil.which", return_value="C:/bin/agy.exe"), \
                 patch("subprocess.run", side_effect=AssertionError("auto 模式有可用 RPC 时不应抢先走 CLI")):
                res_rpc, _ = model_client.generate_title(auto_with_bin, context, plugin_root)
            self.assertEqual(res_rpc["title"], "🧩 RPC｜优先命中")

    def test_opencode_profile_and_four_wire_apis(self):
        plugin_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            oc_path = Path(tmp) / "opencode.jsonc"
            oc_path.write_text(
                """
                {
                  // DeepSeek 小模型默认配置
                  "small_model": "deepseek/deepseek-v4-flash",
                  "provider": {
                    "deepseek": {
                      "options": {
                        "apiKey": "{env:TEST_OC_DS_KEY}",
                        "headers": {"X-Custom-Client": "my-tag"},
                      },
                    },
                  },
                }
                """,
                encoding="utf-8",
            )
            context = {
                "current_title": "New Chat",
                "project_hint": "",
                "original_goal": "配置 OpenCode 网关",
                "recent_turns": [{"id": "1", "messages": [{"role": "user", "text": "配置 OpenCode 网关"}]}],
            }

            # 1) Chat Completions + 降级重试（首次 400 -> 剥离 reasoning_effort 与切 json_object）
            calls = []

            def fake_urlopen(req, timeout=15):
                calls.append(req)
                body = json.loads(req.data.decode("utf-8"))
                if len(calls) == 1 and "reasoning_effort" in body:
                    raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(b"{}"))
                return _FakeHTTPResponse({
                    "choices": [{"message": {"content": json.dumps({"action": "rename", "title": "⚙️ OpenCode｜网关请求配置", "reason": "ok"}, ensure_ascii=False)}}],
                    "usage": {"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100},
                })

            cfg_cc = {
                "provider": "opencode",
                "model": "auto",
                "opencode_config_path": str(oc_path),
                "opencode_version": "1.18.18",
                "reasoning_effort": "low",
                "model_timeout_seconds": 15,
            }
            with patch.dict(os.environ, {"TEST_OC_DS_KEY": "sk-test-123"}), \
                 patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res, usage = model_client.generate_title(cfg_cc, context, plugin_root)
            self.assertEqual(res["title"], "⚙️ OpenCode｜网关请求配置")
            self.assertEqual(usage["total_tokens"], 100)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1].full_url, "https://api.deepseek.com/chat/completions")
            self.assertEqual(calls[1].headers["User-agent"], "opencode/1.18.18")
            self.assertEqual(calls[1].headers["X-custom-client"], "my-tag")

            # 未设置 reasoning_effort 时不应强行注入 reasoning_effort
            cfg_no_effort = {
                "provider": "opencode",
                "model": "auto",
                "opencode_config_path": str(oc_path),
                "opencode_version": "1.18.18",
                "reasoning_effort": None,
                "model_timeout_seconds": 15,
            }
            no_effort_payload = _FakeHTTPResponse({
                "choices": [{"message": {"content": json.dumps({"action": "rename", "title": "⚙️ OpenCode｜默认无推理参数", "reason": "ok"}, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            })
            with patch.dict(os.environ, {"TEST_OC_DS_KEY": "sk-test-123"}), \
                 patch("urllib.request.urlopen", return_value=no_effort_payload) as mock_plain:
                model_client.generate_title(cfg_no_effort, context, plugin_root)
            sent_plain = json.loads(mock_plain.call_args[0][0].data.decode("utf-8"))
            self.assertNotIn("reasoning_effort", sent_plain)

            # 2) OpenAI Responses API 请求体
            cfg_resp = {
                "provider": "opencode",
                "model": "openai/gpt-5-mini",
                "opencode_wire_api": "responses",
                "base_url": "https://proxy.example.com/v1",
                "api_key_env": "TEST_OC_DS_KEY",
                "model_timeout_seconds": 15,
            }
            resp_payload = _FakeHTTPResponse({
                "output_text": json.dumps({"action": "rename", "title": "🧩 Responses｜协议体适配", "reason": "ok"}, ensure_ascii=False),
                "usage": {"input_tokens": 50, "output_tokens": 15, "total_tokens": 65},
            })
            with patch.dict(os.environ, {"TEST_OC_DS_KEY": "sk-test-123"}), \
                 patch("urllib.request.urlopen", return_value=resp_payload) as mock_resp:
                res2, usage2 = model_client.generate_title(cfg_resp, context, plugin_root)
            self.assertEqual(res2["title"], "🧩 Responses｜协议体适配")
            self.assertEqual(usage2["total_tokens"], 65)
            req_resp = mock_resp.call_args[0][0]
            self.assertEqual(req_resp.full_url, "https://proxy.example.com/v1/responses")
            sent_resp = json.loads(req_resp.data.decode("utf-8"))
            self.assertIn("instructions", sent_resp)
            self.assertEqual(sent_resp["input"][0]["content"][0]["type"], "input_text")

            # 3) Anthropic Messages API 请求体
            cfg_ant = {
                "provider": "opencode",
                "model": "anthropic/claude-haiku",
                "opencode_wire_api": "anthropic",
                "base_url": "https://proxy.example.com/v1",
                "api_key_env": "TEST_OC_DS_KEY",
                "model_timeout_seconds": 15,
            }
            ant_payload = _FakeHTTPResponse({
                "content": [{"type": "text", "text": json.dumps({"action": "rename", "title": "🧩 Anthropic｜协议体适配", "reason": "ok"}, ensure_ascii=False)}],
                "usage": {"input_tokens": 40, "output_tokens": 12},
            })
            with patch.dict(os.environ, {"TEST_OC_DS_KEY": "sk-ant-123"}), \
                 patch("urllib.request.urlopen", return_value=ant_payload) as mock_ant:
                res3, usage3 = model_client.generate_title(cfg_ant, context, plugin_root)
            self.assertEqual(res3["title"], "🧩 Anthropic｜协议体适配")
            self.assertEqual(usage3["total_tokens"], 52)
            req_ant = mock_ant.call_args[0][0]
            self.assertEqual(req_ant.full_url, "https://proxy.example.com/v1/messages")
            self.assertEqual(req_ant.headers["X-api-key"], "sk-ant-123")
            self.assertEqual(req_ant.headers["User-agent"], "opencode/1.18.18")

            # 4) 同时存在 opencode.json 与空 opencode.jsonc 时应深合并而不丢失配置
            xdg_dir = Path(tmp) / "xdg"
            oc_dir = xdg_dir / "opencode"
            oc_dir.mkdir(parents=True)
            (oc_dir / "opencode.json").write_text(
                json.dumps({
                    "small_model": "deepseek/deepseek-v4-flash",
                    "provider": {"deepseek": {"options": {"apiKey": "{env:TEST_OC_DS_KEY}"}}},
                }),
                encoding="utf-8",
            )
            (oc_dir / "opencode.jsonc").write_text('{"$schema": "https://opencode.ai/config.json"}\n', encoding="utf-8")
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(xdg_dir), "TEST_OC_DS_KEY": "sk-merged", "OPENCODE_CONFIG": ""}):
                merged_profile = model_client.resolve_opencode_profile({"provider": "opencode", "model": "auto"})
            self.assertEqual(merged_profile["model_id"], "deepseek-v4-flash")
            self.assertEqual(merged_profile["api_key"], "sk-merged")

    def test_opencode_auto_injects_session_headers_and_go_defaults(self):
        plugin_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            context = {
                "current_title": "New Chat",
                "project_hint": "agy-title",
                "original_goal": "修复 OpenCode Go 会话头缺失",
                "recent_turns": [{"id": "1", "messages": [{"role": "user", "text": "修复 OpenCode Go 会话头缺失"}]}],
            }
            cfg_go = {
                "provider": "opencode",
                "model": "opencode-go/deepseek-v4-flash",
                "model_timeout_seconds": 15,
            }

            sent_reqs = []

            def fake_urlopen(req, timeout=15):
                sent_reqs.append(req)
                return _FakeHTTPResponse({
                    "choices": [{"message": {"content": json.dumps({"action": "rename", "title": "🧩 OpenCode｜自动注入会话头", "reason": "ok"}, ensure_ascii=False)}}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                })

            with patch.dict(os.environ, {"OPENCODE_API_KEY": "oc-go-test-key"}, clear=False), \
                 patch("urllib.request.urlopen", side_effect=fake_urlopen):
                with usage_scope(root, "naming", "conv-alpha"):
                    model_client.generate_title(cfg_go, context, plugin_root)
                    model_client.generate_title(cfg_go, context, plugin_root)
                with usage_scope(root, "naming", "conv-beta"):
                    model_client.generate_title(cfg_go, context, plugin_root)

            self.assertEqual(len(sent_reqs), 3)
            self.assertEqual(sent_reqs[0].full_url, "https://opencode.ai/zen/go/v1/chat/completions")
            sess_a1 = sent_reqs[0].get_header("X-opencode-session")
            sess_a2 = sent_reqs[1].get_header("X-opencode-session")
            sess_b1 = sent_reqs[2].get_header("X-opencode-session")
            req_a1 = sent_reqs[0].get_header("X-opencode-request")
            req_a2 = sent_reqs[1].get_header("X-opencode-request")

            self.assertIsNotNone(sess_a1)
            self.assertRegex(sess_a1, r"^ses_[0-9a-f]{12}[0-9A-Za-z]{14}$")
            self.assertEqual(sess_a1, sess_a2)
            self.assertNotEqual(sess_a1, sess_b1)
            self.assertIsNotNone(req_a1)
            self.assertRegex(req_a1, r"^msg_[0-9a-f]{12}[0-9A-Za-z]{14}$")
            self.assertNotEqual(req_a1, req_a2)
            self.assertEqual(sent_reqs[0].get_header("X-opencode-client"), "cli")
            self.assertTrue(sent_reqs[0].get_header("X-opencode-project"))

            # 中文 project_hint 必须安全派生为纯 ASCII
            zh_context = {**context, "project_hint": "中文项目名"}
            with patch.dict(os.environ, {"OPENCODE_API_KEY": "oc-go-test-key"}, clear=False), \
                 patch("urllib.request.urlopen", side_effect=fake_urlopen):
                with usage_scope(root, "naming", "conv-zh"):
                    model_client.generate_title(cfg_go, zh_context, plugin_root)
            zh_proj = sent_reqs[3].get_header("X-opencode-project")
            self.assertTrue(zh_proj and zh_proj.isascii())

            # 用户在 opencode_headers 中使用不同大小写覆写时应去重生效
            cfg_override = {
                **cfg_go,
                "opencode_headers": {"X-OpenCode-Session": "ses_custom_override", "X-OpenCode-Client": "desktop"},
            }
            with patch.dict(os.environ, {"OPENCODE_API_KEY": "oc-go-test-key"}, clear=False):
                prof = model_client.resolve_opencode_profile(cfg_override, data_root=root)
            lower_keys = [k.lower() for k in prof["headers"]]
            self.assertEqual(lower_keys.count("x-opencode-session"), 1)
            self.assertEqual(prof["headers"]["X-OpenCode-Session"], "ses_custom_override")
            self.assertEqual(prof["headers"]["X-OpenCode-Client"], "desktop")

    def test_encrypted_secret_store_and_explicit_env_guard(self):
        import secret_store

        plugin_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "data"
            oc_path = Path(tmp) / "opencode.json"
            oc_path.write_text(
                json.dumps({
                    "small_model": "deepseek/deepseek-v4-flash",
                    "provider": {"deepseek": {"options": {"apiKey": "sk-deepseek-inline"}}},
                }),
                encoding="utf-8",
            )

            # 1) 加密持久化后，调用时在内存中解密并发送
            secret_store.set_secret(root, "opencode", "oc_sk_stored_encrypted_token_8899")
            secret_store.set_secret(root, "gemini", "AIza-stored-gemini-token-1234")
            secret_store.set_secret(root, "openai_compat", "sk-stored-openai-token-5678")

            prof_oc = model_client.resolve_opencode_profile(
                {
                    "provider": "opencode",
                    "model": "opencode-go/deepseek-v4-flash",
                    "opencode_config_path": str(oc_path),
                },
                data_root=root,
            )
            self.assertEqual(prof_oc["api_key"], "oc_sk_stored_encrypted_token_8899")
            self.assertEqual(
                model_client.resolve_api_key({"provider": "gemini", "model": "gemini-2.5-flash-lite"}, data_root=root),
                "AIza-stored-gemini-token-1234",
            )
            self.assertEqual(
                model_client.resolve_api_key({"provider": "openai_compat", "model": "gpt-4o-mini"}, data_root=root),
                "sk-stored-openai-token-5678",
            )

            # 2) 未保存的草稿明文 api_key 通过独立 SecretOverride 传入，优先级高于已保存密钥且不落盘
            prof_draft = model_client.resolve_opencode_profile(
                {
                    "provider": "opencode",
                    "model": "opencode-go/deepseek-v4-flash",
                    "opencode_config_path": str(oc_path),
                },
                data_root=root,
                secret_override=model_client.SecretOverride(api_key="oc_sk_transient_draft_only"),
            )
            self.assertEqual(prof_draft["api_key"], "oc_sk_transient_draft_only")
            self.assertEqual(secret_store.get_secret(root, "opencode"), "oc_sk_stored_encrypted_token_8899")

            # ignore_stored=True 时应忽略已存密钥并回退到其他来源/报错
            with patch.dict(os.environ, {"OPENCODE_API_KEY": "", "OPENCODE_GO_API_KEY": ""}, clear=False), \
                 patch.object(model_client, "_read_windows_registry_env", return_value=""):
                with self.assertRaises(model_client.BackendError):
                    model_client.resolve_opencode_profile(
                        {
                            "provider": "opencode",
                            "model": "opencode-go/deepseek-v4-flash",
                            "opencode_config_path": str(oc_path),
                        },
                        data_root=root,
                        secret_override=model_client.SecretOverride(ignore_stored=True),
                    )

            # 2.5) 合法大写环境变量名（如 SK_API_KEY / GSK_TOKEN / AIZA_KEY）不应被前缀规则误拦
            for valid_env in ("SK_API_KEY", "GSK_TOKEN", "AIZA_KEY", "OPENCODE_GO_API_KEY"):
                self.assertEqual(model_client.validate_api_key_env_name(valid_env), valid_env)
            for bad_secret in ("oc_sk_3abcdef1234567890jiCEWPsQ5CiRN", "sk-proj-123456", "AIzaSyAbc1234567890", "gsk_1234567890"):
                with self.assertRaises(ValueError, msg=bad_secret):
                    model_client.validate_api_key_env_name(bad_secret)

            # 3) 清除加密密钥后，往 api_key_env 误填明文 Key 时必须报错，绝不静默回退到 opencode.json
            secret_store.delete_secret(root, "opencode")
            with self.assertRaisesRegex(model_client.BackendError, "环境变量名"):
                model_client.resolve_opencode_profile(
                    {
                        "provider": "opencode",
                        "model": "auto",
                        "base_url": "https://opencode.ai/zen/go/v1",
                        "api_key_env": "oc_sk_3abcdef1234567890jiCEWPsQ5CiRN",
                        "opencode_config_path": str(oc_path),
                    },
                    data_root=root,
                )

            # 4) 显式指定了不存在的环境变量名时，不静默回退到 deepseek 的 inline key
            with patch.dict(os.environ, {}, clear=False), \
                 patch.object(model_client, "_read_windows_registry_env", return_value=""):
                os.environ.pop("MISSING_OPENCODE_KEY_FOR_TEST", None)
                with self.assertRaisesRegex(model_client.BackendError, "MISSING_OPENCODE_KEY_FOR_TEST"):
                    model_client.resolve_opencode_profile(
                        {
                            "provider": "opencode",
                            "model": "auto",
                            "base_url": "https://opencode.ai/zen/go/v1",
                            "api_key_env": "MISSING_OPENCODE_KEY_FOR_TEST",
                            "opencode_config_path": str(oc_path),
                        },
                        data_root=root,
                    )

            # 5) 进程 os.environ 未刷新时，可通过 Windows 注册表回退读取新设置的 OPENCODE_GO_API_KEY（即使未手填 api_key_env）
            with patch.dict(os.environ, {"OPENCODE_API_KEY": ""}, clear=False), \
                 patch.object(model_client, "_read_windows_registry_env", side_effect=lambda k: "oc_from_reg" if k == "OPENCODE_GO_API_KEY" else ""):
                os.environ.pop("OPENCODE_GO_API_KEY", None)
                prof_reg = model_client.resolve_opencode_profile(
                    {
                        "provider": "opencode",
                        "model": "opencode-go/deepseek-v4.1-flash",
                    },
                    data_root=root,
                )
            self.assertEqual(prof_reg["api_key"], "oc_from_reg")

            # 6) auth.json 仅存 opencode 时，opencode-go 应自动复用
            data_home = Path(tmp) / "xdg_data"
            auth_file = data_home / "opencode" / "auth.json"
            auth_file.parent.mkdir(parents=True)
            auth_file.write_text(json.dumps({"opencode": {"key": "oc-auth-key"}}), encoding="utf-8")
            with patch.dict(os.environ, {"XDG_DATA_HOME": str(data_home), "OPENCODE_API_KEY": "", "OPENCODE_GO_API_KEY": ""}, clear=False), \
                 patch.object(model_client, "_read_windows_registry_env", return_value=""):
                prof_auth = model_client.resolve_opencode_profile(
                    {
                        "provider": "opencode",
                        "model": "opencode-go/deepseek-v4-flash",
                        "opencode_config_path": str(oc_path),
                    },
                    data_root=root,
                )
            self.assertEqual(prof_auth["api_key"], "oc-auth-key")

            # 7) 通过 usage_scope 自动定位 data_root 解密并调用真实 HTTP 请求
            secret_store.set_secret(root, "opencode", "oc_sk_live_call_decrypted")
            context = {
                "current_title": "New Chat",
                "project_hint": "",
                "original_goal": "加密密钥解密调用验证",
                "recent_turns": [{"id": "1", "messages": [{"role": "user", "text": "加密密钥解密调用验证"}]}],
            }
            fake_resp = _FakeHTTPResponse({
                "choices": [{"message": {"content": json.dumps({"action": "rename", "title": "⚙️ 密钥存储｜加密解密验证", "reason": "ok"}, ensure_ascii=False)}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
            })
            with patch("urllib.request.urlopen", return_value=fake_resp) as mock_open:
                with usage_scope(root, "naming", "conv-secret"):
                    res, _ = model_client.generate_title(
                        {"provider": "opencode", "model": "opencode-go/deepseek-v4.1-flash", "model_timeout_seconds": 15},
                        context,
                        plugin_root,
                    )
            self.assertEqual(res["title"], "⚙️ 密钥存储｜加密解密验证")
            self.assertEqual(mock_open.call_args[0][0].get_header("Authorization"), "Bearer oc_sk_live_call_decrypted")

    def test_http_400_non_schema_error_does_not_blindly_retry(self):
        plugin_root = Path(__file__).resolve().parents[1]
        context = {
            "current_title": "New Chat",
            "project_hint": "",
            "original_goal": "测试 400 错误不盲目重试",
            "recent_turns": [{"id": "1", "messages": [{"role": "user", "text": "测试 400 错误不盲目重试"}]}],
        }
        calls = []

        def fake_err(req, timeout=15):
            calls.append(req)
            body = json.dumps({"type": "error", "error": {"type": "MissingSessionID", "message": "missing"}}).encode("utf-8")
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(body))

        cfg = {
            "provider": "openai_compat",
            "model": "deepseek-v4-flash",
            "base_url": "https://opencode.ai/zen/go/v1",
            "api_key_env": "OPENCODE_API_KEY",
            "model_timeout_seconds": 15,
        }
        with patch.dict(os.environ, {"OPENCODE_API_KEY": "oc-test"}), \
             patch("urllib.request.urlopen", side_effect=fake_err):
            with self.assertRaisesRegex(model_client.BackendError, "MissingSessionID"):
                model_client.generate_title(cfg, context, plugin_root)
        self.assertEqual(len(calls), 1)

    def test_direct_gemini_call_and_usage_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin_root = Path(__file__).resolve().parents[1]
            config = {
                "provider": "gemini",
                "model": "gemini-2.5-flash-lite",
                "model_timeout_seconds": 15,
            }
            context = {
                "current_title": "New Chat",
                "project_hint": "agy-title",
                "original_goal": "移植 oil-codex-title 到 Antigravity",
                "recent_turns": [{"id": "1", "messages": [{"role": "user", "text": "移植 oil-codex-title 到 Antigravity"}]}],
            }
            fake_resp = _FakeHTTPResponse({
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": json.dumps({"action": "rename", "title": "🧩 agy-title｜Antigravity 移植", "reason": "目标明确"}, ensure_ascii=False)}
                            ]
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 30, "totalTokenCount": 150},
            })
            with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}), \
                 patch("urllib.request.urlopen", return_value=fake_resp) as mock_open:
                with usage_scope(root, "naming", "conv-1"):
                    res, usage = model_client.generate_title(config, context, plugin_root)
            self.assertEqual(res["action"], "rename")
            self.assertEqual(res["title"], "🧩 agy-title｜Antigravity 移植")
            self.assertEqual(usage["total_tokens"], 150)
            req = mock_open.call_args[0][0]
            self.assertIn("gemini-2.5-flash-lite:generateContent", req.full_url)
            self.assertEqual(req.headers["X-goog-api-key"], "test-key")

            report = usage_report(root)
            self.assertEqual(len(report["days"]), 1)
            bucket = report["by_model"]["naming:gemini/gemini-2.5-flash-lite"]
            self.assertEqual(bucket["attempts"], 1)
            self.assertEqual(bucket["completed"], 1)
            self.assertEqual(bucket["total_tokens"], 150)

    def test_generate_title_legacy_retry_merges_executed_model_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            agy_home = Path(tmp) / "agy_home"
            plugin_root = Path(__file__).resolve().parents[1]
            fake_rpc = _FakeRPC(
                agy_home,
                [
                    json.dumps({"action": "keep", "title": "New Chat", "reason": "unsure"}, ensure_ascii=False),
                    json.dumps({"action": "rename", "title": "🧩 标题重试｜格式迁移", "reason": "ok"}, ensure_ascii=False),
                ],
                executed_model="gemini-3.5-flash-lite",
            )
            config = {"provider": "agy", "model": "flash_lite", "agy_mode": "rpc", "model_timeout_seconds": 15}
            context = {
                "current_title": "New Chat",
                "project_hint": "",
                "original_goal": "修复旧标题迁移",
                "recent_turns": [{"id": "1", "messages": [{"role": "user", "text": "修复旧标题迁移"}]}],
            }
            with patch.dict(os.environ, {"AGY_TITLE_HOME": str(agy_home)}):
                res, usage = model_client.generate_title(config, context, plugin_root, rpc_client=fake_rpc)

            self.assertEqual(res["action"], "rename")
            self.assertEqual(res["title"], "🧩 标题重试｜格式迁移")
            self.assertEqual(len(fake_rpc.created), 2)
            self.assertEqual(usage["total_tokens"], 1040)
            self.assertEqual(usage["executed_model"], "gemini-3.5-flash-lite")

    def test_merge_usage_handles_non_numeric_and_empty_values(self):
        from usage_ledger import merge_usage

        left = {"input_tokens": 100, "cached_input_tokens": 0, "executed_model": "m1", "flag": True}
        right = {"input_tokens": 50, "cached_input_tokens": 0, "output_tokens": 10, "executed_model": "m2", "flag": False}
        left_snap = dict(left)
        right_snap = dict(right)

        merged = merge_usage(left, right)
        self.assertEqual(left, left_snap)
        self.assertEqual(right, right_snap)
        self.assertEqual(merged["input_tokens"], 150)
        self.assertEqual(merged["cached_input_tokens"], 0)
        self.assertEqual(merged["output_tokens"], 10)
        self.assertEqual(merged["executed_model"], "m2")
        self.assertIs(merged["flag"], False)

        # 空左字典保留 0 值整数字段与 executed_model；右字典空串或 None 不覆盖已有非空值
        from_empty = merge_usage({}, {"cached_input_tokens": 0, "total_tokens": 120, "executed_model": "gemini-3.5-flash-lite"})
        self.assertEqual(from_empty, {"cached_input_tokens": 0, "total_tokens": 120, "executed_model": "gemini-3.5-flash-lite"})

        kept_non_empty = merge_usage({"executed_model": "m1"}, {"executed_model": "", "extra": None})
        self.assertEqual(kept_non_empty["executed_model"], "m1")
        self.assertNotIn("extra", kept_non_empty)


if __name__ == "__main__":
    unittest.main()
