from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import agv_title  # noqa: E402
from model_client import normalize_project_prefix  # noqa: E402


class FakeBackend:
    def __init__(self, convs: dict[str, dict]):
        self.convs = convs

    def read(self, conversation_id: str, *, transcript_path=None, cwd=None):
        return self.convs[conversation_id]

    def rename(self, conversation_id: str, new_title: str):
        self.convs[conversation_id]["name"] = new_title


class TestTitleLogic(unittest.TestCase):
    def test_validate_candidate(self):
        ok = agv_title.validate_candidate({"action": "rename", "title": "🧩 邮箱验证码｜过期修复", "reason": "ok"}, "")
        self.assertEqual(ok["title"], "🧩 邮箱验证码｜过期修复")

        for bad in (
            "邮箱验证码｜过期修复",  # 缺少 emoji
            "🧩 邮箱验证码 | 过期修复",  # 半角竖线
            "🧩 邮箱验证码｜",  # 目标为空
            "🧩 C:\\secret\\file｜修复",  # 绝对路径
            "🧩 " + "a" * 50 + "｜目标",  # 超长
        ):
            with self.assertRaises(ValueError, msg=bad):
                agv_title.validate_candidate({"action": "rename", "title": bad, "reason": "x"}, "")

    def test_normalize_project_prefix(self):
        cand = {"action": "rename", "title": "🧩 agv-title 登录模块｜修复", "reason": "ok"}
        norm = normalize_project_prefix(cand, {"project_hint": "agv-title"})
        self.assertEqual(norm["title"], "🧩 登录模块｜修复")

    def test_confirmation_only_skips_up_to_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            config = dict(agv_title.DEFAULTS)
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

            res = agv_title.process_conversation(backend, gen, cid, root, config, apply=True)
            self.assertEqual(res["status"], "renamed")
            self.assertEqual(len(calls), 1)

            # 第 1 轮纯确认：跳过模型
            conv["turns"].append({"id": "2", "messages": [{"role": "user", "text": "好的"}]})
            res2 = agv_title.process_conversation(backend, gen, cid, root, config, apply=True)
            self.assertEqual(res2["status"], "kept")
            self.assertEqual(res2.get("skip_reason"), "confirmation_only")
            self.assertEqual(len(calls), 1)

            # 第 2 轮纯确认：跳过模型
            conv["turns"].append({"id": "3", "messages": [{"role": "user", "text": "继续"}]})
            res3 = agv_title.process_conversation(backend, gen, cid, root, config, apply=True)
            self.assertEqual(res3["status"], "kept")
            self.assertEqual(len(calls), 1)

            # 第 3 轮纯确认：超过 2 轮，重新调用模型
            conv["turns"].append({"id": "4", "messages": [{"role": "user", "text": "ok"}]})
            res4 = agv_title.process_conversation(backend, gen, cid, root, config, apply=True)
            self.assertEqual(res4["status"], "kept")
            self.assertEqual(len(calls), 2)

    def test_manual_rename_auto_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            config = dict(agv_title.DEFAULTS)
            conv = {
                "id": cid,
                "name": "Initial",
                "cwd": "/repo/app",
                "turns": [{"id": "1", "messages": [{"role": "user", "text": "修复登录验证码过期"}]}],
                "is_subagent": False,
            }
            backend = FakeBackend({cid: conv})
            res = agv_title.process_conversation(
                backend,
                lambda ctx: ({"action": "rename", "title": "🧩 登录验证码｜过期修复", "reason": "ok"}, {}),
                cid,
                root,
                config,
                apply=True,
            )
            self.assertEqual(res["status"], "renamed")

            # 外部手动改名
            conv["name"] = "我的自定义标题"
            conv["turns"].append({"id": "2", "messages": [{"role": "user", "text": "再加个单元测试"}]})
            res2 = agv_title.process_conversation(backend, lambda ctx: self.fail("should not call model"), cid, root, config, apply=True)
            self.assertEqual(res2["status"], "manual_title")

            # 再次触发应保持 locked
            res3 = agv_title.process_conversation(backend, lambda ctx: self.fail("should not call model"), cid, root, config, apply=True)
            self.assertEqual(res3["status"], "locked")

    def test_subagent_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            backend = FakeBackend({cid: {"id": cid, "name": "Sub", "cwd": "", "turns": [], "is_subagent": True}})
            res = agv_title.process_conversation(backend, lambda ctx: ({}, {}), cid, root, dict(agv_title.DEFAULTS), apply=True)
            self.assertEqual(res["status"], "subagent_skipped")


if __name__ == "__main__":
    unittest.main()
