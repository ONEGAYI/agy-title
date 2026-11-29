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
