from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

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


class TestModelClient(unittest.TestCase):
    def test_gemini_call_and_usage_ledger(self):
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
                "project_hint": "agv-title",
                "original_goal": "移植 oil-codex-title 到 Antigravity",
                "recent_turns": [{"id": "1", "messages": [{"role": "user", "text": "移植 oil-codex-title 到 Antigravity"}]}],
            }
            fake_resp = _FakeHTTPResponse({
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": json.dumps({"action": "rename", "title": "🧩 agv-title｜Antigravity 移植", "reason": "目标明确"}, ensure_ascii=False)}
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
            self.assertEqual(res["title"], "🧩 agv-title｜Antigravity 移植")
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


if __name__ == "__main__":
    unittest.main()
