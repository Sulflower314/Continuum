import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from continuum.evidence import EvidenceStore
from continuum.sessions import import_session_files
from continuum.sessions.local_history import read_history_records


def json_lines(rows):
    return [json.dumps(row).encode("utf-8") for row in rows]


class LocalHistoryTests(unittest.TestCase):
    def test_buddy_history_preserves_identity_and_treats_zero_time_as_unknown(self):
        rows = [
            {"type": "message", "role": "user", "id": "start", "sessionId": "chat",
             "cwd": "demo", "content": [{"type": "input_text", "text": "Visible question"}],
             "timestamp": 1767225600000},
            {"type": "message", "role": "assistant", "id": "reply", "parentId": "start",
             "sessionId": "chat", "cwd": "demo", "timestamp": 0,
             "content": [{"type": "thinking", "text": "Hidden"},
                         {"type": "output_text", "text": "Visible reply"}]},
            {"type": "function_call_result", "output": "Tool output"},
        ]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            file = root / "chat.jsonl"
            file.write_bytes(b"\n".join(json_lines(rows)))
            store_file = root / "evidence.db"
            archive = root / "archive"
            for source in ("codebuddy", "workbuddy"):
                dry_run = import_session_files(source, archive, store_file, roots=[file], dry_run=True)
                self.assertEqual((dry_run.messages_seen, dry_run.unknown_time_count), (2, 1))
                self.assertEqual(dry_run.start_time, "2026-01-01T00:00:00+00:00")
                report = import_session_files(source, archive, store_file, roots=[file])
                self.assertEqual(report.messages_imported, 2)
                repeat = import_session_files(source, archive, store_file, roots=[file])
                self.assertEqual((repeat.messages_imported, repeat.duplicates), (0, 2))
            with EvidenceStore(store_file, archive) as store:
                self.assertEqual(len(store.search("Visible reply")), 2)
                self.assertEqual(store.search("Hidden"), [])

    def test_antigravity_preserves_step_zero_and_discards_thinking(self):
        path = Path("brain/thread-1/.system_generated/logs/transcript.jsonl")
        rows = [
            {"type": "USER_INPUT", "step_index": 0, "content": "Question"},
            {"type": "SYSTEM_MESSAGE", "content": "Internal context"},
            {"type": "PLANNER_RESPONSE", "step_index": 2, "thinking": "Hidden", "content": "Answer"},
        ]
        records = list(read_history_records(path, "antigravity", "local", lines=json_lines(rows)))
        self.assertEqual(
            [(line, record["session_id"], record["message_id"], record["content"]) for line, record in records],
            [(1, "thread-1", "step:0", "Question"), (3, "thread-1", "step:2", "Answer")],
        )

    def test_dsh_discards_injected_user_shaped_events(self):
        path = Path("thread-1/session.v4.jsonl")
        review = {"role": "user", "content": [{"type": "text", "text": "Question"}]}
        rows = [
            {"type": "session", "id": "thread-1", "cwd": "demo"},
            {"type": "user/message", "data": {**review, "source": {"kind": "runtime-context"}}},
            {"type": "user/message", "time": 1767225600000, "data": {**review, "source": {"kind": "user"}}},
            {"type": "assistant/message", "data": {"message": {"role": "assistant", "content": [
                {"type": "reasoning", "text": "Hidden"}, {"type": "text", "text": "Answer"},
            ]}}},
        ]
        records = list(read_history_records(path, "deepseek-harness", "local", lines=json_lines(rows)))
        self.assertEqual([(line, record["content"]) for line, record in records], [(3, "Question"), (4, "Answer")])
        self.assertEqual(records[0][1]["workspace"], "demo")
        self.assertEqual(records[0][1]["event_time"], "2026-01-01T00:00:00+00:00")

    def test_chatgpt_zip_imports_numbered_files_and_preserves_parent_links(self):
        def message(role, identifier, text):
            return {
                "id": identifier, "author": {"role": role}, "recipient": "all",
                "create_time": 1767225600,
                "content": {"content_type": "text", "parts": [text]},
            }

        user = message("user", "ask", "A question")
        reply = message("assistant", "answer", "A visible reply")
        hidden = message("assistant", "hidden", "Hidden context")
        hidden["metadata"] = {"is_visually_hidden_from_conversation": True}
        conversation = {
            "id": "chat-1",
            "mapping": {
                "entry-1": {"message": user},
                "entry-2": {"message": reply, "parent": "entry-1"},
                "entry-3": {"message": hidden, "parent": "entry-1"},
            },
        }
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            file = root / "export.zip"
            with ZipFile(file, "w") as archive:
                archive.writestr("export/conversations-001.json", json.dumps([conversation]))
                archive.writestr("export/account.json", "not chat data")
            db = root / "evidence.db"
            archive_dir = root / "archive"
            report = import_session_files("chatgpt", archive_dir, db, roots=[file], dry_run=True)
            self.assertEqual((report.messages_seen, report.sessions_seen, report.failed_count), (2, 1, 0))
            self.assertFalse(db.exists())
            report = import_session_files("chatgpt", archive_dir, db, roots=[file])
            self.assertEqual((report.messages_imported, report.start_time), (2, "2026-01-01T00:00:00+00:00"))
            with EvidenceStore(db, archive_dir) as store:
                self.assertEqual(store.search("A visible reply")[0].parent_message_id, "ask")
                self.assertEqual(store.search("Hidden context"), [])


if __name__ == "__main__":
    unittest.main()
