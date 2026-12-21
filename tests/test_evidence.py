import hashlib
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from continuum.evidence import EvidenceStore, import_jsonl


class EvidenceImportTests(unittest.TestCase):
    def write_input(self, directory: Path) -> Path:
        path = directory / "messages.jsonl"
        rows = [
            {
                "source": "codex",
                "account": "demo",
                "workspace": "alpha",
                "session_id": "s1",
                "message_id": "m1",
                "role": "user",
                "content": "记忆系统需要可追溯证据",
                "event_time": "2026-01-02T10:00:00+08:00",
            },
            {
                "source": "codex",
                "account": "demo",
                "workspace": "alpha",
                "session_id": "s1",
                "message_id": "m1",
                "role": "user",
                "content": "记忆系统需要可追溯证据并支持审核",
                "event_time": "2026-01-02T10:00:00+08:00",
            },
            {
                "source": "codex",
                "account": "demo",
                "workspace": "alpha",
                "session_id": "s1",
                "message_id": "m2",
                "role": "assistant",
                "content": "时间线报告需要回查原文",
            },
            "坏 JSON",
        ]
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                if isinstance(row, str):
                    handle.write(row + "\n")
                else:
                    handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        return path

    def test_import_is_reentrant_and_preserves_versions(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = self.write_input(root)
            archive = root / "archive"
            database = root / "evidence.db"
            first = import_jsonl(input_path, archive, database, source="codex")
            self.assertEqual(first.messages_seen, 4)
            self.assertEqual(first.failed_count, 1)
            self.assertEqual(first.unknown_time_count, 1)
            self.assertEqual(first.messages_imported, 3)
            self.assertEqual(first.duplicates, 0)
            self.assertEqual(first.start_time, "2026-01-02T02:00:00+00:00")
            self.assertEqual(first.end_time, "2026-01-02T02:00:00+00:00")
            with EvidenceStore(database, archive) as store:
                self.assertEqual(store.count_messages(), 2)
                result = store.search("审核")
                self.assertEqual(len(result), 1)
                self.assertEqual(store.count_versions(result[0].evidence_id), 2)
            second = import_jsonl(input_path, archive, database, source="codex")
            self.assertEqual(second.messages_seen, 0)
            self.assertEqual(second.failed_count, 0)

    def test_dry_run_does_not_write(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = self.write_input(root)
            report = import_jsonl(input_path, root / "archive", root / "evidence.db", dry_run=True)
            self.assertTrue(report.dry_run)
            self.assertEqual(report.messages_seen, 4)
            self.assertFalse((root / "evidence.db").exists())
            self.assertFalse((root / "archive").exists())

    def test_time_filter_and_checkpoint_resume(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = root / "messages.jsonl"
            rows = [
                {"session_id": "s", "message_id": "old", "content": "旧消息", "event_time": "2025-01-01"},
                {"session_id": "s", "message_id": "new", "content": "新消息", "event_time": "2026-01-01"},
            ]
            input_path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
            database = root / "evidence.db"
            archive = root / "archive"
            import_jsonl(input_path, archive, database)
            with EvidenceStore(database, archive) as store:
                result = store.search("消息", start_time="2026-01-01T00:00:00+00:00")
                self.assertEqual([item.content for item in result], ["新消息"])

    def test_archive_failure_does_not_advance_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = root / "messages.jsonl"
            rows = [
                {"session_id": "s", "message_id": "one", "content": "第一条"},
                {"session_id": "s", "message_id": "two", "content": "第二条"},
            ]
            input_path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
            database = root / "evidence.db"
            archive = root / "archive"
            with patch.object(EvidenceStore, "archive_record", side_effect=OSError("模拟归档失败")):
                with self.assertRaises(OSError):
                    import_jsonl(input_path, archive, database)
            report = import_jsonl(input_path, archive, database)
            self.assertEqual(report.messages_imported, 1)
            archive_files = list(archive.glob("*.jsonl"))
            self.assertEqual(len(archive_files), 1)
            self.assertEqual(len(archive_files[0].read_text(encoding="utf-8").splitlines()), 2)
            with EvidenceStore(database, archive) as store:
                self.assertEqual(store.count_messages(), 2)

    def test_equal_length_edit_restarts_after_prefix_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = root / "messages.jsonl"
            row = {"session_id": "s", "message_id": "one", "content": "旧消息"}
            input_path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
            database = root / "evidence.db"
            archive = root / "archive"
            import_jsonl(input_path, archive, database)
            row["content"] = "新消息"
            input_path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
            report = import_jsonl(input_path, archive, database)
            self.assertEqual(report.messages_seen, 1)
            with EvidenceStore(database, archive) as store:
                result = store.search("新消息")
                self.assertEqual(len(result), 1)
                self.assertEqual(store.count_versions(result[0].evidence_id), 2)

    def test_source_archive_isolated_and_search_can_filter_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "evidence.db"
            archive = root / "archive"
            for source, content in (("alpha", "证据"), ("beta", "原始证据记录")):
                path = root / f"{source}.jsonl"
                row = {
                    "source": source,
                    "session_id": "s",
                    "message_id": "same",
                    "content": content,
                }
                path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
                import_jsonl(path, archive, database)
            with EvidenceStore(database, archive) as store:
                self.assertEqual(len(store.search("证据")), 2)
                self.assertEqual(len(store.search("证据", source="alpha")), 1)
            self.assertEqual(len(list(archive.glob("*.jsonl"))), 2)

    def test_separate_message_time_and_timezone(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = root / "messages.jsonl"
            row = {
                "session_id": "s",
                "message_id": "one",
                "content": "带有两个时间",
                "event_time": "2026-01-02T10:00:00",
                "event_time_timezone": "+08:00",
                "message_time": "2026-01-01T10:00:00",
                "message_time_timezone": "+00:00",
            }
            input_path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
            database = root / "evidence.db"
            archive = root / "archive"
            report = import_jsonl(input_path, archive, database)
            self.assertEqual(report.start_time, "2026-01-01T10:00:00+00:00")
            self.assertEqual(report.end_time, "2026-01-02T02:00:00+00:00")
            with EvidenceStore(database, archive) as store:
                self.assertEqual(
                    len(store.search("两个时间", start_time="2026-01-02T01:00:00+00:00")),
                    1,
                )
                self.assertEqual(
                    len(store.search("两个时间", start_time="2026-01-01T09:00:00+00:00", time_kind="message")),
                    1,
                )

    def test_unparseable_time_is_counted_as_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = root / "messages.jsonl"
            row = {"session_id": "s", "message_id": "one", "content": "未知时间", "event_time": "bad-time"}
            input_path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
            report = import_jsonl(input_path, root / "archive", root / "evidence.db")
            self.assertEqual(report.unknown_time_count, 1)
            self.assertIsNone(report.start_time)

    def test_partial_archive_tail_is_truncated_before_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = root / "messages.jsonl"
            row = {"session_id": "s", "message_id": "one", "content": "完整原文"}
            input_path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
            archive = root / "archive"
            archive.mkdir()
            partial = {"session_id": "s", "message_id": "one", "content": "完整"}
            source_hash = hashlib.sha256("messages".encode("utf-8")).hexdigest()[:20]
            (archive / f"source-{source_hash}.jsonl").write_text(
                json.dumps(partial, ensure_ascii=False)[:-2], encoding="utf-8"
            )
            database = root / "evidence.db"
            import_jsonl(input_path, archive, database)
            archive_files = list(archive.glob("*.jsonl"))
            self.assertEqual(len(archive_files), 1)
            records = [json.loads(line) for line in archive_files[0].read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0]["content"], "完整原文")

    def test_rescan_does_not_create_old_versions_again(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = root / "messages.jsonl"
            rows = [
                {"session_id": "s", "message_id": "one", "content": "甲"},
                {"session_id": "s", "message_id": "two", "content": "不变"},
            ]
            database = root / "evidence.db"
            archive = root / "archive"
            input_path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
            import_jsonl(input_path, archive, database)
            rows[0]["content"] = "乙"
            input_path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
            import_jsonl(input_path, archive, database)
            rows[1]["content"] = "已修改"
            input_path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
            import_jsonl(input_path, archive, database)
            with EvidenceStore(database, archive) as store:
                one = store.search("乙")[0]
                self.assertEqual(store.count_versions(one.evidence_id), 2)

    def test_same_path_can_be_imported_for_two_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = root / "messages.jsonl"
            input_path.write_text(json.dumps({"session_id": "s", "message_id": "one", "content": "共享原文"}, ensure_ascii=False) + "\n", encoding="utf-8")
            database = root / "evidence.db"
            archive = root / "archive"
            import_jsonl(input_path, archive, database, source="alpha")
            second = import_jsonl(input_path, archive, database, source="beta")
            self.assertEqual(second.messages_seen, 1)
            with EvidenceStore(database, archive) as store:
                self.assertEqual(store.count_messages(), 2)
            self.assertEqual(len(list(archive.glob("*.jsonl"))), 2)

    def test_like_search_treats_percent_as_literal(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = root / "messages.jsonl"
            rows = [
                {"session_id": "s", "message_id": "one", "content": "折扣 50%"},
                {"session_id": "s", "message_id": "two", "content": "折扣 500"},
            ]
            input_path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
            database = root / "evidence.db"
            archive = root / "archive"
            import_jsonl(input_path, archive, database)
            with EvidenceStore(database, archive) as store:
                result = store.search("50%")
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0].content, "折扣 50%")

    def test_normal_import_does_not_rescan_prefix_or_archive(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = root / "messages.jsonl"
            rows = [{"session_id": "s", "message_id": str(i), "content": f"记录 {i}"} for i in range(4)]
            input_path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
            with patch("continuum.evidence.store._file_prefix_hash", wraps=lambda path, length: "") as prefix_hash:
                with patch("continuum.evidence.store._archive_contains_hash") as archive_scan:
                    import_jsonl(input_path, root / "archive", root / "evidence.db")
            self.assertEqual(prefix_hash.call_count, 0)
            self.assertEqual(archive_scan.call_count, 0)

    def test_message_can_change_back_to_an_old_body(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = root / "messages.jsonl"
            rows = [
                {"session_id": "s", "message_id": "one", "content": "甲"},
                {"session_id": "s", "message_id": "two", "content": "其他"},
            ]
            database = root / "evidence.db"
            archive = root / "archive"
            input_path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
            import_jsonl(input_path, archive, database)
            rows[0]["content"] = "乙"
            input_path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
            import_jsonl(input_path, archive, database)
            with input_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps({"session_id": "s", "message_id": "one", "content": "甲"}, ensure_ascii=False) + "\n")
            import_jsonl(input_path, archive, database)
            with EvidenceStore(database, archive) as store:
                result = store.search("甲")
                self.assertEqual(len(result), 1)
                self.assertEqual(store.count_versions(result[0].evidence_id), 3)

    def test_relative_and_absolute_paths_share_source_identity(self) -> None:
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            root = Path(temp)
            input_path = root / "messages.jsonl"
            rows = [
                {"session_id": "s", "message_id": "one", "content": "甲"},
                {"session_id": "s", "message_id": "two", "content": "旧"},
            ]
            database = root / "evidence.db"
            archive = root / "archive"
            input_path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
            relative_path = input_path.relative_to(Path.cwd())
            import_jsonl(relative_path, archive, database)
            rows[1]["content"] = "新"
            input_path.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
            import_jsonl(input_path, archive, database)
            with EvidenceStore(database, archive) as store:
                result = store.search("甲")
                self.assertEqual(len(result), 1)
                self.assertEqual(store.count_versions(result[0].evidence_id), 1)

    def test_time_only_edit_updates_current_index(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            input_path = root / "messages.jsonl"
            row = {
                "session_id": "s",
                "message_id": "one",
                "content": "固定正文",
                "message_time": "2026-01-02T10:00:00+00:00",
            }
            input_path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
            database = root / "evidence.db"
            archive = root / "archive"
            import_jsonl(input_path, archive, database)
            row["message_time"] = "2026-01-03T10:00:00+00:00"
            input_path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
            import_jsonl(input_path, archive, database)
            with EvidenceStore(database, archive) as store:
                result = store.search("固定正文", start_time="2026-01-03T00:00:00+00:00", time_kind="message")
                self.assertEqual(len(result), 1)
                self.assertEqual(store.count_versions(result[0].evidence_id), 2)


if __name__ == "__main__":
    unittest.main()
