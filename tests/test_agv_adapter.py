from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from agv_adapter import (  # noqa: E402
    AntigravityBackend,
    _encode_varint,
    parse_transcript_turns,
    patch_raw_summary_title,
)


def _pb_str(field_num: int, text: str) -> bytes:
    data = text.encode("utf-8")
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def _pb_bytes(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def _pb_varint(field_num: int, val: int) -> bytes:
    return _encode_varint(field_num << 3) + _encode_varint(val)


class TestAgvAdapter(unittest.TestCase):
    def test_parse_transcript_turns_cleans_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "transcript.jsonl"
            lines = [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>\n请帮我修复登录验证码过期问题\n</USER_REQUEST>\n<ADDITIONAL_METADATA>ignore</ADDITIONAL_METADATA>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "content": "已定位到 token TTL 计算逻辑。",
                },
            ]
            p.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines), encoding="utf-8")
            turns = parse_transcript_turns(p)
            self.assertEqual(len(turns), 1)
            self.assertEqual(turns[0]["id"], "1")
            self.assertEqual(turns[0]["messages"][0], {"role": "user", "text": "请帮我修复登录验证码过期问题"})
            self.assertEqual(turns[0]["messages"][1], {"role": "assistant", "text": "已定位到 token TTL 计算逻辑。"})

    def test_patch_raw_summary_title_preserves_other_fields(self):
        nested = _pb_str(1, "Old Title") + _pb_varint(12, 1)
        blob = _pb_str(1, "Old Title") + _pb_varint(2, 26) + _pb_str(4, "uuid-1234") + _pb_bytes(15, nested) + _pb_varint(22, 4)
        new_title = "🧩 登录验证码｜过期修复"
        patched = patch_raw_summary_title(blob, new_title)
        expected_nested = _pb_str(1, new_title) + _pb_varint(12, 1)
        expected = _pb_str(1, new_title) + _pb_varint(2, 26) + _pb_str(4, "uuid-1234") + _pb_bytes(15, expected_nested) + _pb_varint(22, 4)
        self.assertEqual(patched, expected)

    def test_sqlite_backend_read_rename_and_subagent(self):
        with tempfile.TemporaryDirectory() as tmp:
            agv_home = Path(tmp)
            db_path = agv_home / "conversation_summaries.db"
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            sub_id = "11111111-2222-3333-4444-555555555555"
            transcript = agv_home / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text(
                json.dumps({"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "移植 agv-title"}) + "\n",
                encoding="utf-8",
            )
            raw_blob = _pb_str(1, "Initial Title") + _pb_bytes(15, _pb_str(1, "Initial Title"))
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        title TEXT NOT NULL DEFAULT '',
                        preview TEXT NOT NULL DEFAULT '',
                        step_count INTEGER NOT NULL DEFAULT 0,
                        last_modified_time TEXT NOT NULL,
                        workspace_uris TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT '',
                        source TEXT NOT NULL DEFAULT '',
                        project_id TEXT NOT NULL DEFAULT '',
                        agent_name TEXT NOT NULL DEFAULT '',
                        parent_conversation_id TEXT NOT NULL DEFAULT '',
                        nesting_depth INTEGER NOT NULL DEFAULT 0,
                        raw_summary BLOB
                    )
                    """
                )
                conn.execute(
                    "CREATE VIRTUAL TABLE conversations_fts USING fts5(conversation_id UNINDEXED, title)"
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, '', 2, '2026-11-21', '[\"file:///D:/CODE/agv-title\"]', '', '', '', '', '', 0, ?)",
                    (cid, "Initial Title", raw_blob),
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, '', 1, '2026-11-21', '[]', '', '', '', '', ?, 1, NULL)",
                    (sub_id, "Subagent", cid),
                )
                conn.execute("INSERT INTO conversations_fts (conversation_id, title) VALUES (?, ?)", (cid, "Initial Title"))
                conn.commit()

            backend = AntigravityBackend(agv_home)
            self.assertFalse(backend.is_subagent(cid))
            self.assertTrue(backend.is_subagent(sub_id))

            conv = backend.read(cid)
            self.assertEqual(conv["name"], "Initial Title")
            self.assertEqual(conv["cwd"], "D:/CODE/agv-title")
            self.assertEqual(len(conv["turns"]), 1)

            new_title = "🧩 agv-title｜Antigravity 移植"
            backend.rename(cid, new_title)
            updated = backend.read(cid)
            self.assertEqual(updated["name"], new_title)

            with closing(sqlite3.connect(db_path)) as conn:
                fts_title = conn.execute("SELECT title FROM conversations_fts WHERE conversation_id = ?", (cid,)).fetchone()[0]
                self.assertEqual(fts_title, new_title)


if __name__ == "__main__":
    unittest.main()
