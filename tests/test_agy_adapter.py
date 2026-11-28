from __future__ import annotations

from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from agy_adapter import (  # noqa: E402
    EPHEMERAL_WORKER_TAG,
    AntigravityBackend,
    BackendError,
    LanguageServerClient,
    extract_last_planner_response,
    parse_transcript_turns,
)


class TestAgyAdapter(unittest.TestCase):
    def test_parse_transcript_turns_and_last_planner_response(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "transcript_full.jsonl"
            lines = [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>\n请帮我修复登录验证码过期问题\n</USER_REQUEST>\n<ADDITIONAL_METADATA>ignore</ADDITIONAL_METADATA><SYSTEM_MESSAGE>ignore</SYSTEM_MESSAGE>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-3.5-flash-lite",
                    "input_tokens": 100,
                    "cache_read_tokens": 20,
                    "output_tokens": 15,
                    "content": "已定位到 token TTL 计算逻辑。",
                },
            ]
            p.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines), encoding="utf-8")
            turns = parse_transcript_turns(p)
            self.assertEqual(len(turns), 1)
            self.assertEqual(turns[0]["id"], "1")
            self.assertEqual(turns[0]["messages"][0], {"role": "user", "text": "请帮我修复登录验证码过期问题"})
            self.assertEqual(turns[0]["messages"][1], {"role": "assistant", "text": "已定位到 token TTL 计算逻辑。"})

            text, usage = extract_last_planner_response(p)
            self.assertEqual(text, "已定位到 token TTL 计算逻辑。")
            self.assertEqual(usage["input_tokens"], 100)
            self.assertEqual(usage["output_tokens"], 15)
            self.assertEqual(usage["cached_input_tokens"], 20)
            self.assertEqual(usage["executed_model"], "gemini-3.5-flash-lite")

    def test_discover_daemon_hub_and_rpc_read_rename(self):
        cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
        worker_cid = "22222222-3333-4444-5555-666666666666"
        store = {
            cid: {
                "id": cid,
                "metadata": {"projectId": "proj-1", "rootConversationId": cid},
                "annotations": {},
                "state": {"summary": "移植插件并优化", "runState": "RUN_STATE_IDLE"},
            },
            worker_cid: {
                "id": worker_cid,
                "metadata": {"projectId": "outside-of-project", "tags": [EPHEMERAL_WORKER_TAG]},
                "annotations": {"title": "__agy_title_worker__"},
                "state": {"runState": "RUN_STATE_IDLE"},
            },
        }
        expected_token = "csrf-secret-123"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path == "/healthz":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"ok")
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                expected_hdr = (
                    "x-codeium-csrf-token"
                    if self.path.startswith("/exa.")
                    else "x-antigravity-csrf-token"
                )
                if self.headers.get(expected_hdr) != expected_token:
                    self.send_response(403)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == "/exa.language_server_pb.LanguageServerService/GetUserStatus":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(
                        json.dumps({
                            "userStatus": {
                                "cascadeModelConfigData": {
                                    "clientModelConfigs": [
                                        {
                                            "label": "Gemini 3.8 Flash (Low)",
                                            "modelId": "gemini-3.8-flash-low",
                                            "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M320"},
                                            "tagTitle": "Leaving Soon",
                                            "quotaInfo": {"remainingFraction": 0.41},
                                        },
                                        {
                                            "label": "Gemini 4 Neon (Low)",
                                            "modelId": "gemini-4-neon-low",
                                            "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M534"},
                                            "tagTitle": "New",
                                            "quotaInfo": {"remainingFraction": 0.85},
                                        },
                                    ],
                                    "clientModelSorts": [
                                        {
                                            "name": "Recommended",
                                            "groups": [{"modelLabels": ["Gemini 4 Neon (Low)", "Gemini 3.8 Flash (Low)"]}],
                                        }
                                    ],
                                }
                            }
                        }).encode("utf-8")
                    )
                    return
                if self.path == "/product.v1.ConversationService/GetConversation":
                    item = store.get(body.get("conversationId"))
                    if not item:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps(item).encode("utf-8"))
                    return
                if self.path == "/product.v1.ConversationService/UpdateConversation":
                    item = store[body["conversationId"]]
                    item.setdefault("annotations", {}).update(body.get("annotations") or {})
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps(item).encode("utf-8"))
                    return
                if self.path == "/product.v1.ConversationService/ListConversations":
                    pid = body.get("projectId")
                    items = [
                        v for v in store.values()
                        if not pid or v.get("metadata", {}).get("projectId") == pid
                    ]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps({"conversations": items}).encode("utf-8"))
                    return
                self.send_response(404)
                self.end_headers()

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                agy_home = Path(tmp)
                daemon_dir = agy_home / "daemon"
                daemon_dir.mkdir(parents=True)
                # 死亡 PID 应被自动过滤
                (daemon_dir / "hub_11111.json").write_text(
                    json.dumps({"pid": 9999999, "httpPort": 11111, "csrfToken": "dead"}),
                    encoding="utf-8",
                )
                (daemon_dir / f"hub_{port}.json").write_text(
                    json.dumps({"pid": os.getpid(), "httpPort": port, "csrfToken": expected_token}),
                    encoding="utf-8",
                )
                t_path = agy_home / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"
                t_path.parent.mkdir(parents=True)
                t_path.write_text(
                    json.dumps({"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "完善 agy-title"}) + "\n",
                    encoding="utf-8",
                )

                old_addr = os.environ.pop("ANTIGRAVITY_LS_ADDRESS", None)
                old_csrf = os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)
                try:
                    client = LanguageServerClient.discover(agy_home, conversation_id=cid)
                    self.assertIsNotNone(client)
                    self.assertEqual(client.source, f"daemon:hub_{port}.json")

                    backend = AntigravityBackend(agy_home, rpc_client=client)
                    conv = backend.read(cid)
                    self.assertEqual(conv["source"], "rpc")
                    self.assertEqual(conv["name"], "移植插件并优化")
                    self.assertEqual(conv["project_id"], "proj-1")
                    self.assertFalse(conv["is_ephemeral_worker"])

                    worker_conv = backend.read(worker_cid)
                    self.assertTrue(worker_conv["is_ephemeral_worker"])

                    backend.rename(cid, "🧩 agy-title｜插件移植完善")
                    updated = backend.read(cid)
                    self.assertEqual(updated["name"], "🧩 agy-title｜插件移植完善")
                    self.assertEqual(updated["explicit_title"], "🧩 agy-title｜插件移植完善")
                    self.assertEqual(
                        backend.list_active_titles(project_id="proj-1"),
                        {cid: "🧩 agy-title｜插件移植完善"},
                    )
                    models = client.list_models()
                    self.assertEqual([m["id"] for m in models], ["gemini-4-neon-low", "gemini-3.8-flash-low"])
                    self.assertEqual(models[1]["tag_title"], "Leaving Soon")
                    self.assertAlmostEqual(models[1]["remaining_fraction"], 0.41)
                finally:
                    if old_addr is not None:
                        os.environ["ANTIGRAVITY_LS_ADDRESS"] = old_addr
                    if old_csrf is not None:
                        os.environ["ANTIGRAVITY_CSRF_TOKEN"] = old_csrf
        finally:
            server.shutdown()
            server.server_close()

    def test_sqlite_fallback_read_and_no_rpc_rename_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            agy_home = Path(tmp)
            db_path = agy_home / "conversation_summaries.db"
            cid = "d2183411-8fd5-4a8b-8691-22266b2efdba"
            sub_id = "11111111-2222-3333-4444-555555555555"
            transcript = agy_home / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text(
                json.dumps({"step_index": 0, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "移植 agy-title"}) + "\n",
                encoding="utf-8",
            )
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
                    "INSERT INTO conversation_summaries VALUES (?, ?, '', 2, '2026-11-28', '[\"file:///D:/CODE/agy-title\"]', '', '', 'proj-db', '', '', 0, NULL)",
                    (cid, "Initial Title"),
                )
                conn.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, '', 1, '2026-11-28', '[]', '', '', '', '', ?, 1, NULL)",
                    (sub_id, "Subagent", cid),
                )
                conn.commit()

            backend = AntigravityBackend(agy_home, auto_discover_rpc=False)
            self.assertFalse(backend.is_subagent(cid))
            self.assertTrue(backend.is_subagent(sub_id))

            conv = backend.read(cid)
            self.assertEqual(conv["source"], "sqlite")
            self.assertEqual(conv["name"], "Initial Title")
            self.assertEqual(conv["cwd"], "D:/CODE/agy-title")
            self.assertEqual(conv["project_id"], "proj-db")
            self.assertEqual(len(conv["turns"]), 1)

            with self.assertRaises(BackendError):
                backend.rename(cid, "🧩 agy-title｜测试")


if __name__ == "__main__":
    unittest.main()
