import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from continuum.cli import main
from continuum.evidence import EvidenceStore, import_jsonl
from continuum.maintenance import (
    MaintenanceError,
    create_backup,
    delete_data,
    measure_data,
    migrate_data,
    restore_backup,
    verify_maintenance_flow,
)
from continuum.tasks import TaskStore


class MaintenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(root)
        self.data = self.root / "data"
        self.archive = self.data / "archive"
        self.data.mkdir()
        self.generated = self.root / "generated"
        self.generated.mkdir()
        self.source = self.root / "source.jsonl"
        self.source.write_text(
            json.dumps(
                {
                    "source": "synthetic",
                    "session_id": "s",
                    "message_id": "m1",
                    "content": "备份测试",
                    "event_time": "2026-01-01",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        import_jsonl(self.source, self.archive, self.data / "evidence.db", source="synthetic")
        with TaskStore(self.data / "tasks.db") as store:
            store.create_task("task-1", "demo", "测试任务", actor="test")
        (self.generated / "视图.md").write_text("generated", encoding="utf-8")

    def test_backup_manifest_rotation_and_restore(self) -> None:
        backup_root = self.root / "backups"
        first = create_backup(
            self.data,
            backup_root,
            generated_dir=self.generated,
            keep=2,
            created_at="2026-01-01T00:00:00Z",
            retention_days=7,
        )
        manifest = json.loads(first.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["cleanup_after"], "2026-01-08T00:00:00+00:00")
        self.assertIn("data/evidence.db", [item["path"] for item in manifest["files"]])
        second = create_backup(
            self.data,
            backup_root,
            generated_dir=self.generated,
            keep=1,
            created_at="2026-01-02T00:00:00Z",
        )
        self.assertIn(first.backup_dir.name, second.removed_backups)

        restored_data = self.root / "restored-data"
        restored_generated = self.root / "restored-generated"
        result = restore_backup(second.backup_dir, restored_data, generated_dir=restored_generated)
        self.assertTrue(result["verified"])
        self.assertTrue((restored_data / "evidence.db").is_file())
        self.assertTrue((restored_data / "tasks.db").is_file())
        self.assertTrue((restored_generated / "视图.md").is_file())
        self.assertEqual(result["migration"]["databases"]["evidence.db"], "migrated")
        self.assertEqual(result["migration"]["indexes"]["evidence_fts"], "rebuilt")
        with EvidenceStore(restored_data / "evidence.db", restored_data / "archive") as store:
            self.assertEqual(len(store.search("备份测试")), 1)

    def test_restore_rejects_tampered_file(self) -> None:
        backup = create_backup(self.data, self.root / "backups")
        database = backup.backup_dir / "data" / "evidence.db"
        database.write_bytes(database.read_bytes() + b"tampered")
        with self.assertRaises(MaintenanceError):
            restore_backup(backup.backup_dir, self.root / "restored")

    def test_delete_requires_confirmation_and_allows_reimport(self) -> None:
        with self.assertRaises(MaintenanceError):
            delete_data(self.data, generated_dir=self.generated, confirmation="delete")
        result = delete_data(self.data, generated_dir=self.generated, confirmation="DELETE")
        self.assertTrue(result["verified_empty"])
        reimport = import_jsonl(self.source, self.data / "archive", self.data / "evidence.db", source="synthetic")
        self.assertEqual(reimport.messages_imported, 1)
        self.assertTrue((self.data / "evidence.db").is_file())

    def test_migrate_and_measure_report_methods(self) -> None:
        migrated = migrate_data(self.data)
        self.assertEqual(set(migrated["databases"]), {"tasks.db", "evidence.db"})
        measured = measure_data(self.data, generated_dir=self.generated)
        self.assertGreater(measured["storage"]["files"], 0)
        self.assertIn("storage", measured["measurement_method"])
        self.assertIsNone(measured["actual_inference_cost"])

    def test_verify_flow_covers_issue_acceptance(self) -> None:
        result = verify_maintenance_flow()
        self.assertTrue(result["passed"])
        self.assertTrue(result["checks"]["backup_retention"]["passed"])
        self.assertTrue(result["checks"]["restored_indexes_and_views"]["passed"])
        self.assertTrue(result["checks"]["reimport_after_delete"]["passed"])

    def test_cli_verify_is_normal_entry_point(self) -> None:
        output = io.StringIO()
        errors = io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = main(["maintenance", "verify", "--json"])
        self.assertEqual(code, 0, errors.getvalue())
        self.assertTrue(json.loads(output.getvalue())["passed"])


if __name__ == "__main__":
    unittest.main()
