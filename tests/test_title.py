from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from agy_adapter import EPHEMERAL_MARKER  # noqa: E402
import agy_title  # noqa: E402
from model_client import normalize_project_prefix  # noqa: E402


class FakeBackend:
    def __init__(self, convs: dict[str, dict]):
        self.convs = convs

    def read(self, conversation_id: str, *, transcript_path=None, cwd=None):
        return self.convs[conversation_id]

    def list_active_titles(self, *, project_id: str | None = None):
        return {
            cid: c.get("name", "")
            for cid, c in self.convs.items()
            if c.get("name") and (not project_id or c.get("project_id") == project_id)
        }

    def rename(self, conversation_id: str, new_title: str):
        self.convs[conversation_id]["name"] = new_title
        self.convs[conversation_id]["source"] = "rpc"


class TestTitleLogic(unittest.TestCase):
    def test_validate_candidate(self):
        ok = agy_title.validate_candidate({"action": "rename", "title": "🧩 邮箱验证码｜过期修复", "reason": "ok"}, "")
        self.assertEqual(ok["title"], "🧩 邮箱验证码｜过期修复")

        for bad in (
            "邮箱验证码｜过期修复",  # 缺少 emoji
            "🧩 邮箱验证码 | 过期修复",  # 半角竖线
            "🧩 邮箱验证码｜",  # 目标为空
            "🧩 C:\\secret\\file｜修复",  # 绝对路径
            "🧩 " + "a" * 50 + "｜目标",  # 超长
        ):
            with self.assertRaises(ValueError, msg=bad):
                agy_title.validate_candidate({"action": "rename", "title": bad, "reason": "x"}, "")

    def test_normalize_project_prefix(self):
        cand = {"action": "rename", "title": "🧩 agy-title 登录模块｜修复", "reason": "ok"}
        norm = normalize_project_prefix(cand, {"project_hint": "agy-title"})
        self.assertEqual(norm["title"], "🧩 登录模块｜修复")

    def test_confirmation_only_skips_up_to_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            config = dict(agy_title.DEFAULTS)
            conv = {
                "id": cid,
                "name": "Initial",
                "cwd": "/repo/app",
                "turns": [{"id": "1", "messages": [{"role": "user", "text": "修复登录验证码过期"}]}],
                "is_subagent": False,
            }
            backend = FakeBackend({cid: conv})
            calls = []

            def gen(ctx):
                calls.append(ctx)
                return {"action": "rename", "title": "🧩 登录验证码｜过期修复", "reason": "主线明确"}, {"total_tokens": 10}

            res = agy_title.process_conversation(backend, gen, cid, root, config, apply=True)
            self.assertEqual(res["status"], "renamed")
            self.assertEqual(res["verification"], "conversation_service_rpc")
            self.assertEqual(len(calls), 1)

            conv["turns"].append({"id": "2", "messages": [{"role": "user", "text": "好的"}]})
            res2 = agy_title.process_conversation(backend, gen, cid, root, config, apply=True)
            self.assertEqual(res2["status"], "kept")
            self.assertEqual(res2.get("skip_reason"), "confirmation_only")
            self.assertEqual(len(calls), 1)

            conv["turns"].append({"id": "3", "messages": [{"role": "user", "text": "继续"}]})
            res3 = agy_title.process_conversation(backend, gen, cid, root, config, apply=True)
            self.assertEqual(res3["status"], "kept")
            self.assertEqual(len(calls), 1)

            conv["turns"].append({"id": "4", "messages": [{"role": "user", "text": "ok"}]})
            res4 = agy_title.process_conversation(backend, gen, cid, root, config, apply=True)
            self.assertEqual(res4["status"], "kept")
            self.assertEqual(len(calls), 2)

    def test_manual_rename_auto_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            config = dict(agy_title.DEFAULTS)
            conv = {
                "id": cid,
                "name": "Initial",
                "cwd": "/repo/app",
                "turns": [{"id": "1", "messages": [{"role": "user", "text": "修复登录验证码过期"}]}],
                "is_subagent": False,
            }
            backend = FakeBackend({cid: conv})
            res = agy_title.process_conversation(
                backend,
                lambda ctx: ({"action": "rename", "title": "🧩 登录验证码｜过期修复", "reason": "ok"}, {}),
                cid,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res["status"], "renamed")

            conv["name"] = "我的自定义标题"
            conv["turns"].append({"id": "2", "messages": [{"role": "user", "text": "再加个单元测试"}]})
            res2 = agy_title.process_conversation(backend, lambda ctx: self.fail("should not call model"), cid, root, config, apply=True)
            self.assertEqual(res2["status"], "manual_title")

            res3 = agy_title.process_conversation(backend, lambda ctx: self.fail("should not call model"), cid, root, config, apply=True)
            self.assertEqual(res3["status"], "locked")

    def test_first_turn_host_summary_race_recomputes_while_established_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            config = dict(agy_title.DEFAULTS)
            conv = {
                "id": cid,
                "name": "",
                "cwd": "/repo/app",
                "turns": [{"id": "1", "messages": [{"role": "user", "text": "排查支付回调问题"}]}],
                "is_subagent": False,
            }
            backend = FakeBackend({cid: conv})
            seen_titles = []

            def gen_race(ctx):
                seen_titles.append(ctx["current_title"])
                if len(seen_titles) == 1:
                    # 模拟首轮模型计算期间，宿主异步把标题写成了普通摘要
                    conv["name"] = "支付回调排查"
                return {"action": "rename", "title": "🧩 支付回调｜异常排查", "reason": "ok"}, {"total_tokens": 10}

            res = agy_title.process_conversation(backend, gen_race, cid, root, config, apply=True)
            self.assertEqual(res["status"], "renamed")
            self.assertEqual(seen_titles, ["", "支付回调排查"])
            self.assertEqual(conv["name"], "🧩 支付回调｜异常排查")

            # 已建基线后的第 2 轮，若生成期间用户改名，不得覆盖而应锁定
            conv["turns"].append({"id": "2", "messages": [{"role": "user", "text": "加一个回调测试"}]})

            def gen_manual(ctx):
                conv["name"] = "手工锁定名称"
                return {"action": "rename", "title": "🧩 支付回调｜补充单测", "reason": "ok"}, {}

            res2 = agy_title.process_conversation(backend, gen_manual, cid, root, config, apply=True)
            self.assertEqual(res2["status"], "manual_title")
            self.assertEqual(conv["name"], "手工锁定名称")

    def test_subagent_and_ephemeral_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            backend = FakeBackend({cid: {"id": cid, "name": "Sub", "cwd": "", "turns": [], "is_subagent": True}})
            res = agy_title.process_conversation(backend, lambda ctx: ({}, {}), cid, root, dict(agy_title.DEFAULTS), apply=True)
            self.assertEqual(res["status"], "subagent_skipped")

            backend2 = FakeBackend({
                cid: {
                    "id": cid,
                    "name": "Temp",
                    "cwd": "",
                    "turns": [{"id": "1", "messages": [{"role": "user", "text": f"{EPHEMERAL_MARKER}\n请输出JSON"}]}],
                    "is_ephemeral_worker": True,
                }
            })
            res2 = agy_title.process_conversation(backend2, lambda ctx: ({}, {}), cid, root, dict(agy_title.DEFAULTS), apply=True)
            self.assertEqual(res2["status"], "ephemeral_skipped")

            # Hook 入口收到内部标记时应静默退出且不派生 Worker
            payload = json.dumps({
                "hookEventName": "Stop",
                "conversationId": cid,
                "continuationActive": False,
                "terminationReason": "NO_TOOL_CALL",
                "lastUserInput": f"{EPHEMERAL_MARKER} 内部任务",
            })
            stdout = io.StringIO()
            with tempfile.TemporaryDirectory() as data_tmp, \
                 patch.dict("os.environ", {"AGY_TITLE_DATA": data_tmp}), \
                 patch.object(sys, "argv", ["agy_title.py", "hook"]), \
                 patch.object(sys, "stdin", io.StringIO(payload)), \
                 patch.object(sys, "stdout", stdout), \
                 patch.object(agy_title, "spawn_detached_worker") as mock_spawn:
                rc = agy_title.main()
            self.assertEqual(rc, 0)
            self.assertEqual(stdout.getvalue().strip(), "{}")
            mock_spawn.assert_not_called()

    def test_update_config_clears_cross_provider_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg1 = agy_title.update_config(
                root,
                {
                    "provider": "openai_compat",
                    "model": "gpt-4o-mini",
                    "base_url": "https://proxy.example.com/v1",
                    "api_key_env": "MY_CUSTOM_KEY",
                },
            )
            self.assertEqual(cfg1["base_url"], "https://proxy.example.com/v1")
            self.assertEqual(cfg1["api_key_env"], "MY_CUSTOM_KEY")

            cfg2 = agy_title.update_config(root, {"provider": "opencode"})
            self.assertEqual(cfg2["provider"], "opencode")
            self.assertEqual(cfg2["model"], "auto")
            self.assertIsNone(cfg2["base_url"])
            self.assertIsNone(cfg2["api_key_env"])
            self.assertEqual(cfg2["opencode_wire_api"], "auto")

            with self.assertRaises(ValueError):
                agy_title.update_config(root, {"provider": "invalid_provider"})

    def test_initial_greeting_keep_does_not_lock_when_host_fills_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            config = dict(agy_title.DEFAULTS)
            conv = {
                "id": cid,
                "name": "",
                "cwd": "/repo/app",
                "turns": [{"id": "1", "messages": [{"role": "user", "text": "你好"}]}],
                "is_subagent": False,
            }
            backend = FakeBackend({cid: conv})

            res1 = agy_title.process_conversation(
                backend,
                lambda ctx: ({"action": "keep", "title": "", "reason": "问候保留"}, {}),
                cid,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res1["status"], "kept")

            # 宿主异步填充普通摘要后，第二轮正式目标不得被误锁为 manual_title
            conv["name"] = "Greeting"
            conv["turns"].append({"id": "2", "messages": [{"role": "user", "text": "修复支付回调重复发货"}]})
            res2 = agy_title.process_conversation(
                backend,
                lambda ctx: ({"action": "rename", "title": "🧩 支付回调｜重复发货修复", "reason": "明确"}, {"total_tokens": 12}),
                cid,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res2["status"], "renamed")
            self.assertEqual(conv["name"], "🧩 支付回调｜重复发货修复")

    def test_process_conversation_with_executed_model_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            other_cid = "e2183411-8fd5-4a8b-8691-22266b2efdbb"
            config = dict(agy_title.DEFAULTS)
            convs = {
                cid: {
                    "id": cid,
                    "name": "Initial",
                    "cwd": "/repo/app",
                    "project_id": "proj-1",
                    "turns": [{"id": "1", "messages": [{"role": "user", "text": "排查远程会话改名失败"}]}],
                    "is_subagent": False,
                },
                other_cid: {
                    "id": other_cid,
                    "name": "🧩 远程会话｜排查",
                    "cwd": "/repo/app",
                    "project_id": "proj-1",
                    "turns": [],
                    "is_subagent": False,
                },
            }
            backend = FakeBackend(convs)

            res = agy_title.process_conversation(
                backend,
                lambda ctx: (
                    {"action": "rename", "title": "🧩 远程会话｜异常排查", "reason": "ok"},
                    {
                        "input_tokens": 100,
                        "cached_input_tokens": 0,
                        "output_tokens": 20,
                        "total_tokens": 120,
                        "executed_model": "gemini-3.5-flash-lite",
                    },
                ),
                cid,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res["status"], "renamed")
            self.assertEqual(res["usage"]["total_tokens"], 120)
            self.assertEqual(res["usage"]["executed_model"], "gemini-3.5-flash-lite")

            # 冲突重试时数值累加且 executed_model 取最新非空值，不被拼接
            convs[cid]["turns"].append({"id": "2", "messages": [{"role": "user", "text": "继续修复 usage 合并逻辑"}]})
            attempts = []

            def gen_conflict(ctx):
                attempts.append(ctx)
                if len(attempts) == 1:
                    return (
                        {"action": "rename", "title": "🧩 远程会话｜排查", "reason": "dup"},
                        {"input_tokens": 80, "output_tokens": 15, "total_tokens": 95, "executed_model": "m1"},
                    )
                return (
                    {"action": "rename", "title": "🧩 usage 合并｜逻辑修复", "reason": "distinct"},
                    {"input_tokens": 90, "output_tokens": 25, "total_tokens": 115, "executed_model": "m2"},
                )

            res2 = agy_title.process_conversation(backend, gen_conflict, cid, root, config, apply=True)
            self.assertEqual(res2["status"], "renamed")
            self.assertEqual(len(attempts), 2)
            self.assertEqual(res2["usage"]["input_tokens"], 170)
            self.assertEqual(res2["usage"]["output_tokens"], 40)
            self.assertEqual(res2["usage"]["total_tokens"], 210)
            self.assertEqual(res2["usage"]["executed_model"], "m2")

    def test_worker_exception_writes_error_audit_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "ea900df3-921d-4557-807f-5f3f7df07640"
            event_file = root / "hook-err.json"
            event_file.write_text(json.dumps({"conversationId": cid}), encoding="utf-8")

            with patch.object(agy_title, "run_conversation_action", side_effect=RuntimeError("boom")):
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    agy_title._handle_worker_command(root, dict(agy_title.DEFAULTS), str(event_file))

            self.assertFalse(event_file.exists())
            log_path = root / "logs" / f"{cid}.jsonl"
            self.assertTrue(log_path.is_file())
            rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["status"], "error")
            self.assertEqual(rows[0]["error_type"], "RuntimeError")
            self.assertEqual(rows[0]["error"], "boom")

    def test_stop_without_new_user_message_skips_model_and_preserves_confirmation_and_unlock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            config = dict(agy_title.DEFAULTS)
            conv = {
                "id": cid,
                "name": "Initial",
                "cwd": "/repo/app",
                "turns": [
                    {
                        "id": "10",
                        "messages": [
                            {"role": "user", "text": "排查支付回调超时问题"},
                            {"role": "assistant", "text": "开始排查中"},
                        ],
                    }
                ],
                "is_subagent": False,
            }
            backend = FakeBackend({cid: conv})
            calls = []

            def gen(ctx):
                calls.append(ctx)
                if len(calls) == 1:
                    return {"action": "rename", "title": "🧩 支付回调｜超时排查", "reason": "首轮明确"}, {"total_tokens": 10}
                return {"action": "rename", "title": "🧩 支付回调｜超时修复与回归", "reason": "目标演进"}, {"total_tokens": 12}

            res1 = agy_title.process_conversation(backend, gen, cid, root, config, apply=True)
            self.assertEqual(res1["status"], "renamed")
            self.assertEqual(len(calls), 1)

            # 模拟后台任务/子代理唤醒导致同一 turn 追加多条 assistant 消息且 step id 递增，但无新用户消息
            conv["turns"][0]["id"] = "42"
            conv["turns"][0]["messages"].append({"role": "assistant", "text": "子代理已完成日志采样"})
            res2 = agy_title.process_conversation(
                backend,
                lambda ctx: self.fail("无新用户消息时不应调用模型"),
                cid,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res2["status"], "no_new_user_message")
            self.assertEqual(res2["title"], "🧩 支付回调｜超时排查")
            self.assertEqual(len(calls), 1)

            # 即使上一轮 id 与 assistant 已漂移，新来一条纯确认用户消息时 confirmation_only 仍应正常跳过
            conv["turns"].append({"id": "45", "messages": [{"role": "user", "text": "好的"}]})
            res3 = agy_title.process_conversation(
                backend,
                lambda ctx: self.fail("纯确认回复不应调用模型"),
                cid,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res3["status"], "kept")
            self.assertEqual(res3.get("skip_reason"), "confirmation_only")
            self.assertEqual(len(calls), 1)

            # 确认语之后再发生后台唤醒，仍因无新用户消息跳过
            conv["turns"][-1]["id"] = "49"
            conv["turns"][-1]["messages"].append({"role": "assistant", "text": "继续推进"})
            res4 = agy_title.process_conversation(
                backend,
                lambda ctx: self.fail("确认语后无新用户消息不应调用模型"),
                cid,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res4["status"], "no_new_user_message")
            self.assertEqual(len(calls), 1)

            # 用户发出新的实质消息时应进入命名
            conv["turns"].append({"id": "52", "messages": [{"role": "user", "text": "修复超时并补充回归测试"}]})
            res5 = agy_title.process_conversation(backend, gen, cid, root, config, apply=True)
            self.assertEqual(res5["status"], "renamed")
            self.assertEqual(res5["title"], "🧩 支付回调｜超时修复与回归")
            self.assertEqual(len(calls), 2)

            # unlock 必须清掉用户消息指纹，允许在无新用户消息时重新评估
            agy_title.set_conversation_lock(root, backend, cid, locked=True)
            agy_title.set_conversation_lock(root, backend, cid, locked=False)
            res6 = agy_title.process_conversation(
                backend,
                lambda ctx: ({"action": "keep", "title": "", "reason": "解锁重评"}, {"total_tokens": 5}),
                cid,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res6["status"], "kept")

    def test_assistant_update_during_model_call_not_stale_while_new_user_is_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            config = dict(agy_title.DEFAULTS)
            conv = {
                "id": cid,
                "name": "Initial",
                "cwd": "/repo/app",
                "turns": [{"id": "1", "messages": [{"role": "user", "text": "排查告警风暴"}]}],
                "is_subagent": False,
            }
            backend = FakeBackend({cid: conv})

            def gen_assistant_race(ctx):
                # 模型运行期间仅追加了 assistant 回复，无新用户消息，不应判定为 stale_result
                conv["turns"][0]["id"] = "9"
                conv["turns"][0]["messages"].append({"role": "assistant", "text": "后台补充输出"})
                return {"action": "rename", "title": "🧩 告警风暴｜根因排查", "reason": "ok"}, {"total_tokens": 10}

            res1 = agy_title.process_conversation(backend, gen_assistant_race, cid, root, config, apply=True)
            self.assertEqual(res1["status"], "renamed")
            self.assertEqual(conv["name"], "🧩 告警风暴｜根因排查")

            # 模型运行期间用户真的发了新消息，仍应返回 stale_result 避免旧结果覆盖
            conv["turns"].append({"id": "12", "messages": [{"role": "user", "text": "加上限流策略"}]})

            def gen_user_race(ctx):
                conv["turns"].append({"id": "15", "messages": [{"role": "user", "text": "顺便改写文档"}]})
                return {"action": "rename", "title": "🧩 告警风暴｜限流策略", "reason": "ok"}, {"total_tokens": 10}

            res2 = agy_title.process_conversation(backend, gen_user_race, cid, root, config, apply=True)
            self.assertEqual(res2["status"], "stale_result")
            self.assertEqual(conv["name"], "🧩 告警风暴｜根因排查")

    @staticmethod
    def _make_conflict_convs(
        cid: str,
        *,
        name: str = "Initial",
        text: str = "排查支付回调问题",
        other_cid: str = "e2183411-8fd5-4a8b-8691-22266b2efdbb",
        other_title: str = "🧩 支付回调｜异常排查",
    ) -> dict[str, dict]:
        return {
            cid: {
                "id": cid,
                "name": name,
                "cwd": "/repo/app",
                "project_id": "proj-1",
                "turns": [{"id": "1", "messages": [{"role": "user", "text": text}]}],
                "is_subagent": False,
            },
            other_cid: {
                "id": other_cid,
                "name": other_title,
                "cwd": "/repo/app",
                "project_id": "proj-1",
                "turns": [],
                "is_subagent": False,
            },
        }

    def test_ambiguous_title_records_user_fingerprint_and_preserves_retry_and_new_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            config = dict(agy_title.DEFAULTS)
            convs = self._make_conflict_convs(cid)
            backend = FakeBackend(convs)
            calls = []

            def gen_always_conflict(ctx):
                calls.append(ctx)
                return (
                    {"action": "rename", "title": "🧩 支付回调｜异常排查", "reason": "dup"},
                    {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60, "executed_model": "fake-m"},
                )

            # 预览模式（apply=False）撞名不得写入状态或审计日志
            preview_res = agy_title.process_conversation(backend, gen_always_conflict, cid, root, config, apply=False)
            self.assertEqual(preview_res["status"], "ambiguous_title")
            self.assertEqual(preview_res["title"], "Initial")
            self.assertEqual(set(preview_res), {"status", "title", "usage"})
            self.assertEqual(len(calls), 2)
            self.assertFalse(agy_title.state_path(root, cid).exists())
            self.assertFalse((root / "logs" / f"{cid}.jsonl").exists())

            # 正式应用（apply=True）两次撞名应记录本轮用户指纹并写入审计日志
            res1 = agy_title.process_conversation(backend, gen_always_conflict, cid, root, config, apply=True)
            self.assertEqual(res1["status"], "ambiguous_title")
            self.assertEqual(res1["title"], "Initial")
            self.assertEqual(set(res1), {"status", "title", "usage"})
            self.assertEqual(res1["usage"]["total_tokens"], 120)
            self.assertEqual(res1["usage"]["executed_model"], "fake-m")
            self.assertEqual(len(calls), 4)
            self.assertEqual(convs[cid]["name"], "Initial")

            saved_state = agy_title.read_json(agy_title.state_path(root, cid))
            self.assertTrue(saved_state.get("last_user_fingerprint"))
            self.assertEqual(saved_state.get("last_user_turn_count"), 1)
            log_rows = [
                json.loads(line)
                for line in (root / "logs" / f"{cid}.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(log_rows[-1]["status"], "ambiguous_title")

            # 下一次仅追加助手消息的 Stop 不应再次调用模型
            convs[cid]["turns"][0]["id"] = "9"
            convs[cid]["turns"][0]["messages"].append({"role": "assistant", "text": "已完成初步日志扫描"})
            res2 = agy_title.process_conversation(
                backend,
                lambda ctx: self.fail("撞名后纯助手追加 Stop 不应再次调用模型"),
                cid,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res2["status"], "no_new_user_message")
            self.assertEqual(res2["title"], "Initial")
            self.assertEqual(len(calls), 4)

            # 新用户消息进来时若模型超时，不写入新指纹，后续仍可重试并成功改名
            convs[cid]["turns"].append({"id": "12", "messages": [{"role": "user", "text": "改查微信回调验签失败"}]})

            def gen_timeout(ctx):
                calls.append(ctx)
                raise TimeoutError("model timed out")

            with self.assertRaises(TimeoutError):
                agy_title.process_conversation(backend, gen_timeout, cid, root, config, apply=True)
            self.assertEqual(len(calls), 5)

            # 超时后即使只有助手追加消息，因为新用户消息尚未成功处理，仍应允许重试
            convs[cid]["turns"][-1]["id"] = "15"
            convs[cid]["turns"][-1]["messages"].append({"role": "assistant", "text": "重试检查验签逻辑"})
            res3 = agy_title.process_conversation(
                backend,
                lambda ctx: (
                    calls.append(ctx) or {"action": "rename", "title": "🧩 微信回调｜验签失败排查", "reason": "distinct"},
                    {"total_tokens": 30},
                ),
                cid,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res3["status"], "renamed")
            self.assertEqual(convs[cid]["name"], "🧩 微信回调｜验签失败排查")
            self.assertEqual(len(calls), 6)

    def test_ambiguous_title_respects_concurrent_user_message_and_host_summary_without_false_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = dict(agy_title.DEFAULTS)

            # 场景 A：撞名推理期间有新用户消息进入，应返回 stale_result 且不落旧指纹
            cid_a = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            convs_a = self._make_conflict_convs(cid_a, name="", text="排查支付回调")
            backend_a = FakeBackend(convs_a)
            a_calls = []

            def gen_a_stale(ctx):
                a_calls.append(ctx)
                if len(a_calls) == 2:
                    convs_a[cid_a]["turns"].append({"id": "2", "messages": [{"role": "user", "text": "补充退款对账"}]})
                return {"action": "rename", "title": "🧩 支付回调｜异常排查", "reason": "dup"}, {}

            res_a = agy_title.process_conversation(backend_a, gen_a_stale, cid_a, root, config, apply=True)
            self.assertEqual(res_a["status"], "stale_result")
            self.assertFalse(agy_title.state_path(root, cid_a).exists())

            res_a2 = agy_title.process_conversation(
                backend_a,
                lambda ctx: ({"action": "rename", "title": "🧩 退款对账｜异常核对", "reason": "ok"}, {}),
                cid_a,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res_a2["status"], "renamed")
            self.assertEqual(convs_a[cid_a]["name"], "🧩 退款对账｜异常核对")

            # 场景 B：未建基线（非空旧标题）撞名期间宿主异步改写为普通标题，不重算且不写入 last_seen_title
            cid_b = "f2183411-8fd5-4a8b-8691-22266b2efdbc"
            convs_b = self._make_conflict_convs(cid_b, name="Initial", text="排查支付回调")
            backend_b = FakeBackend(convs_b)
            b_calls = []

            def gen_b_host_race(ctx):
                b_calls.append(ctx)
                if len(b_calls) == 1:
                    convs_b[cid_b]["name"] = "支付回调排查"
                return {"action": "rename", "title": "🧩 支付回调｜异常排查", "reason": "dup"}, {}

            res_b1 = agy_title.process_conversation(backend_b, gen_b_host_race, cid_b, root, config, apply=True)
            self.assertEqual(res_b1["status"], "ambiguous_title")
            self.assertEqual(res_b1["title"], "支付回调排查")
            self.assertEqual(len(b_calls), 2)
            state_b = agy_title.read_json(agy_title.state_path(root, cid_b))
            self.assertNotIn("last_seen_title", state_b)
            self.assertTrue(state_b.get("last_user_fingerprint"))

            # 纯助手追加跳过模型
            convs_b[cid_b]["turns"][0]["id"] = "5"
            convs_b[cid_b]["turns"][0]["messages"].append({"role": "assistant", "text": "处理中"})
            res_b2 = agy_title.process_conversation(
                backend_b,
                lambda ctx: self.fail("纯助手追加不应调用模型"),
                cid_b,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res_b2["status"], "no_new_user_message")

            # 即使宿主后续再次微调普通标题，下一轮新用户消息也不应被误锁为 manual_title
            convs_b[cid_b]["name"] = "支付回调排查（更新）"
            convs_b[cid_b]["turns"].append({"id": "8", "messages": [{"role": "user", "text": "增加幂等校验"}]})
            res_b3 = agy_title.process_conversation(
                backend_b,
                lambda ctx: ({"action": "rename", "title": "🧩 支付回调｜幂等校验补充", "reason": "ok"}, {}),
                cid_b,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res_b3["status"], "renamed")
            self.assertEqual(convs_b[cid_b]["name"], "🧩 支付回调｜幂等校验补充")

            # 场景 C：已建基线后撞名期间用户手工改名，应识别为 manual_title 并自动锁定
            cid_c = "a2183411-8fd5-4a8b-8691-22266b2efdbd"
            convs_c = self._make_conflict_convs(cid_c, name="Initial", text="排查订单同步")
            backend_c = FakeBackend(convs_c)
            res_c0 = agy_title.process_conversation(
                backend_c,
                lambda ctx: ({"action": "rename", "title": "🧩 订单同步｜状态排查", "reason": "ok"}, {}),
                cid_c,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res_c0["status"], "renamed")

            convs_c[cid_c]["turns"].append({"id": "2", "messages": [{"role": "user", "text": "再查支付回调"}]})
            c_calls = []

            def gen_c_manual_race(ctx):
                c_calls.append(ctx)
                if len(c_calls) == 2:
                    convs_c[cid_c]["name"] = "我的固定名称"
                return {"action": "rename", "title": "🧩 支付回调｜异常排查", "reason": "dup"}, {}

            res_c1 = agy_title.process_conversation(backend_c, gen_c_manual_race, cid_c, root, config, apply=True)
            self.assertEqual(res_c1["status"], "manual_title")
            self.assertEqual(res_c1["title"], "我的固定名称")
            res_c2 = agy_title.process_conversation(
                backend_c,
                lambda ctx: self.fail("手工改名锁定后不应调用模型"),
                cid_c,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res_c2["status"], "locked")

            # 场景 D：未建基线撞名期间外部已改为合规标题，应返回 stale_result 且不落盘
            cid_d = "b2183411-8fd5-4a8b-8691-22266b2efdbe"
            convs_d = self._make_conflict_convs(cid_d, name="", text="排查支付回调")
            backend_d = FakeBackend(convs_d)
            d_calls = []

            def gen_d_compliant_race(ctx):
                d_calls.append(ctx)
                if len(d_calls) == 2:
                    convs_d[cid_d]["name"] = "🧩 支付回调｜外部已命名"
                return {"action": "rename", "title": "🧩 支付回调｜异常排查", "reason": "dup"}, {}

            res_d = agy_title.process_conversation(backend_d, gen_d_compliant_race, cid_d, root, config, apply=True)
            self.assertEqual(res_d["status"], "stale_result")
            self.assertFalse(agy_title.state_path(root, cid_d).exists())

            # 场景 E：首轮空标题先因宿主异步普通标题触发重算，重算时两次撞名，不得把普通标题写成 last_seen_title
            cid_e = "c2183411-8fd5-4a8b-8691-22266b2efdbf"
            convs_e = self._make_conflict_convs(cid_e, name="", text="排查支付回调")
            backend_e = FakeBackend(convs_e)
            e_calls = []

            def gen_e_recompute_then_ambiguous(ctx):
                e_calls.append(ctx)
                if len(e_calls) == 1:
                    # 首次调用不撞名，但期间宿主补上普通标题触发重算
                    convs_e[cid_e]["name"] = "支付回调普通摘要"
                    return {"action": "rename", "title": "🧩 支付回调｜首轮临时名", "reason": "ok"}, {}
                # 重算后两次均撞名
                return {"action": "rename", "title": "🧩 支付回调｜异常排查", "reason": "dup"}, {}

            res_e1 = agy_title.process_conversation(
                backend_e, gen_e_recompute_then_ambiguous, cid_e, root, config, apply=True
            )
            self.assertEqual(res_e1["status"], "ambiguous_title")
            self.assertEqual(res_e1["title"], "支付回调普通摘要")
            self.assertEqual(len(e_calls), 3)
            state_e = agy_title.read_json(agy_title.state_path(root, cid_e))
            self.assertNotIn("last_seen_title", state_e)
            self.assertTrue(state_e.get("last_user_fingerprint"))

            # 宿主继续变动标题且用户发新消息时，仍应正常命名而不误锁
            convs_e[cid_e]["name"] = "支付回调摘要更新"
            convs_e[cid_e]["turns"].append({"id": "2", "messages": [{"role": "user", "text": "增加回调重试日志"}]})
            res_e2 = agy_title.process_conversation(
                backend_e,
                lambda ctx: ({"action": "rename", "title": "🧩 支付回调｜重试日志补充", "reason": "ok"}, {}),
                cid_e,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res_e2["status"], "renamed")
            self.assertEqual(convs_e[cid_e]["name"], "🧩 支付回调｜重试日志补充")


if __name__ == "__main__":
    unittest.main()
