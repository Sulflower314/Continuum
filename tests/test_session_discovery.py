import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from continuum.cli import main
from continuum.evidence import EvidenceStore
from unittest.mock import patch
from continuum.sessions.discovery import default_session_roots, discover_session_files, import_session_files


def write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


class SessionDiscoveryTests(unittest.TestCase):
    def test_default_roots_honor_configured_homes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.dict("os.environ", {
                "CODEX_HOME": str(root / "codex"),
                "CLAUDE_CONFIG_DIR": str(root / "claude"),
            }, clear=False):
                self.assertEqual(
                    default_session_roots("codex"),
                    (root / "codex" / "sessions", root / "codex" / "archived_sessions"),
                )
                self.assertEqual(default_session_roots("claude-code"), (root / "claude" / "projects",))

    def test_discovers_jsonl_files_without_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first = root / "a" / "one.jsonl"
            second = root / "b" / "two.jsonl"
            write_jsonl(first, [])
            write_jsonl(second, [])
            self.assertEqual(discover_session_files("codex", [root, first]), [first.resolve(), second.resolve()])

    def test_imports_codex_file_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "sessions" / "rollout.jsonl"
            write_jsonl(source, [
                {"type": "session_meta", "payload": {"id": "s1", "cwd": "/synthetic/project"}},
                {"type": "response_item", "timestamp": "2026-01-02T10:00:00Z", "payload": {
                    "type": "message", "role": "user", "content": [{"type": "input_text", "text": "导入测试"}],
                }},
            ])
            database = root / "evidence.db"
            archive = root / "archive"
            first = import_session_files("codex", archive, database, roots=[source], account="demo")
            second = import_session_files("codex", archive, database, roots=[source], account="demo")
            other_account = import_session_files("codex", archive, database, roots=[source], account="other")
            self.assertEqual((first.files_seen, first.messages_imported), (1, 1))
            self.assertEqual((second.files_seen, second.messages_seen, second.messages_imported, second.duplicates), (1, 0, 0, 0))
            self.assertEqual((other_account.messages_seen, other_account.messages_imported), (1, 1))
            with EvidenceStore(database, archive) as store:
                result = store.search("导入测试", source="codex")
                self.assertEqual(len(result), 2)
                self.assertEqual(result[0].session_id, "s1")

    def test_rescan_updates_current_source_line_and_archives_raw_record(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "sessions" / "rollout.jsonl"
            first = {
                "type": "response_item",
                "timestamp": "2026-01-02T10:00:00Z",
                "payload": {"type": "message", "role": "user", "content": "原始记录测试"},
            }
            write_jsonl(source, [
                {"type": "session_meta", "payload": {"id": "s1", "cwd": "/synthetic/project"}},
                first,
            ])
            database = root / "evidence.db"
            archive = root / "archive"
            import_session_files("codex", archive, database, roots=[source])
            write_jsonl(source, [{
                "type": "session_meta", "payload": {"id": "s1", "cwd": "/synthetic/project"},
            }, {
                "type": "response_item",
                "timestamp": "2026-01-02T10:00:01Z",
                "payload": {"type": "message", "role": "assistant", "content": "新增记录"},
            }, first])
            import_session_files("codex", archive, database, roots=[source])
            with EvidenceStore(database, archive) as store:
                content_hash = hashlib.sha256("原始记录测试".encode("utf-8")).hexdigest()
                row = store.connection.execute(
                    "SELECT line_number FROM messages WHERE content_hash = ?", (content_hash,)
                ).fetchone()
                self.assertEqual(row[0], 3)
            archive_rows = [
                json.loads(line)
                for path in archive.glob("*.jsonl")
                for line in path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(archive_rows[0]["type"], "response_item")
            self.assertEqual(archive_rows[0]["payload"]["type"], "message")

    def test_archive_failure_does_not_leave_session_message(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "sessions" / "rollout.jsonl"
            write_jsonl(source, [{
                "type": "response_item",
                "timestamp": "2026-01-02T10:00:00Z",
                "payload": {"type": "message", "role": "user", "content": "归档失败测试"},
            }])
            database = root / "evidence.db"
            archive = root / "archive"
            with patch.object(EvidenceStore, "archive_record", side_effect=OSError("模拟归档失败")):
                with self.assertRaises(OSError):
                    import_session_files("codex", archive, database, roots=[source])
            with EvidenceStore(database, archive) as store:
                self.assertEqual(store.count_messages(), 0)

    def test_appended_message_uses_file_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "sessions" / "rollout.jsonl"
            write_jsonl(source, [
                {"type": "session_meta", "payload": {"id": "s1", "cwd": "/synthetic/project"}},
                {"type": "response_item", "timestamp": "2026-01-02T10:00:00Z", "payload": {
                    "type": "message", "role": "user", "content": "第一条",
                }},
            ])
            database = root / "evidence.db"
            archive = root / "archive"
            import_session_files("codex", archive, database, roots=[source])
            with source.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps({
                    "type": "response_item", "timestamp": "2026-01-02T10:01:00Z", "payload": {
                        "type": "message", "role": "assistant", "content": "追加的一条",
                    },
                }, ensure_ascii=False) + "\n")
            report = import_session_files("codex", archive, database, roots=[source])
            self.assertEqual((report.messages_seen, report.messages_imported, report.duplicates), (1, 1, 0))

    def test_coverage_reports_bad_lines_and_missing_time(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "sessions" / "rollout.jsonl"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "s1", "cwd": "/synthetic/project"}})
                + "\n"
                + json.dumps({"type": "response_item", "payload": {
                    "type": "message", "role": "user", "content": "无消息时间",
                }}, ensure_ascii=False)
                + "\n坏 JSON\n",
                encoding="utf-8",
            )
            report = import_session_files("codex", root / "archive", root / "evidence.db", roots=[source])
            self.assertEqual(report.files_seen, 1)
            self.assertEqual(report.messages_seen, 1)
            self.assertEqual(report.unknown_time_count, 1)
            self.assertEqual((report.failed_count, report.parse_failed_lines), (1, 1))
            with EvidenceStore(root / "evidence.db", root / "archive") as store:
                row = store.connection.execute("SELECT line_number FROM messages").fetchone()
                self.assertEqual(row[0], 2)

    def test_explicit_missing_root_is_reported_as_unreadable(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            report = import_session_files(
                "codex",
                root / "archive",
                root / "evidence.db",
                roots=[root / "missing-root"],
                dry_run=True,
            )
            self.assertEqual((report.files_seen, report.unreadable_files, report.unauthorized_files), (1, 1, 0))

    def test_cli_json_dry_run_does_not_write(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "rollout.jsonl"
            data_dir = root / "data"
            write_jsonl(source, [
                {"type": "session_meta", "payload": {"id": "s1", "cwd": "/synthetic/project"}},
                {"type": "response_item", "payload": {
                    "type": "message", "role": "assistant", "content": "dry run",
                }},
            ])
            output = io.StringIO()
            with redirect_stdout(output):
                result = main([
                    "sessions", "import", "--source", "codex", "--root", str(source),
                    "--data-dir", str(data_dir), "--dry-run", "--json",
                ])
            payload = json.loads(output.getvalue())
            self.assertEqual(result, 0)
            self.assertEqual(payload["total"]["messages_seen"], 1)
            self.assertEqual(payload["total"]["dry_run"], True)
            self.assertFalse(data_dir.exists())


if __name__ == "__main__":
    unittest.main()
