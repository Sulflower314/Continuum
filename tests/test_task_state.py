import sqlite3
import tempfile
import unittest
from pathlib import Path

from continuum.tasks import (
    DuplicateTaskError,
    InvalidStatusTransitionError,
    RevisionConflictError,
    TaskNotFoundError,
    TaskStore,
    ValidationError,
)


class TaskStateTests(unittest.TestCase):
    def open_store(self, root: Path) -> TaskStore:
        store = TaskStore(root / "tasks.db")
        store.open()
        self.addCleanup(store.close)
        return store

    def test_create_persists_snapshot_and_event(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.open_store(root) as store:
                task = store.create_task(
                    "task-1",
                    "project-1",
                    "完成任务状态库",
                    actor="codex",
                    evidence_refs=["ev-1"],
                )
                self.assertEqual(task.revision, 1)
                self.assertEqual(task.status, "todo")
                event = store.list_events("task-1")[0]
                self.assertEqual(event.event_type, "created")
                self.assertEqual(event.evidence_refs, ("ev-1",))
                self.assertIsNone(event.before)
                self.assertNotIn("对话正文", event.to_dict())

            with TaskStore(root / "tasks.db") as reopened:
                self.assertEqual(reopened.get_task("task-1"), task)
                self.assertEqual(len(reopened.list_events("task-1")), 1)

    def test_task_display_name_uses_the_current_progress_and_revision(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with TaskStore(Path(temp) / "tasks.db") as store:
                planned = store.create_task("task-1", "example-project", "核对说明", actor="user")
                active = store.transition_task(
                    "task-1", "in_progress", expected_revision=1, actor="user",
                )
                completed = store.transition_task(
                    "task-1", "completed", expected_revision=2, actor="user", verification="已核对说明",
                )
                for task, label in ((planned, "planned"), (active, "active"), (completed, "completed")):
                    self.assertRegex(
                        task.display_name,
                        rf"^ctm-{label}-\d{{8}}T\d{{6}}-example_project-v{task.revision}$",
                    )
                    self.assertEqual(task.to_view()["task_id"], "task-1")
                handoff = store.get_handoff("task-1").to_dict()
                self.assertEqual(handoff["task"]["display_name"], completed.display_name)
                self.assertNotIn("display_name", handoff["events"][-1]["after"])

    def test_create_retry_is_idempotent_and_conflicts_on_different_parameters(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with self.open_store(Path(temp)) as store:
                first = store.create_task(
                    "task-1",
                    "p",
                    "目标",
                    actor="user",
                    next_action="开始",
                    evidence_refs=["ev-1"],
                )
                retry = store.create_task(
                    "task-1",
                    "p",
                    "目标",
                    actor="user",
                    next_action="开始",
                    evidence_refs=["ev-1"],
                )
                self.assertEqual(retry, first)
                self.assertEqual(len(store.list_events("task-1")), 1)
                with self.assertRaises(DuplicateTaskError):
                    store.create_task("task-1", "p", "另一个目标", actor="user")

    def test_create_retry_compares_original_request_and_returns_current_snapshot(self) -> None:
        request = dict(task_id="t", project_id="p", goal="初始", actor="user",
                       next_action="开始", owner="a", evidence_refs=["ev-1"])
        changes = dict(goal="新目标", next_action="复审", owner="b")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "tasks.db"
            with TaskStore(path) as store:
                store.create_task(**request)
                current = store.update_task("t", expected_revision=1, actor="codex", **changes)
            with TaskStore(path) as store:
                self.assertEqual(store.create_task(**request), current)
                for conflict in (changes, {"actor": "other"}, {"evidence_refs": []}):
                    with self.subTest(conflict=conflict), self.assertRaises(DuplicateTaskError):
                        store.create_task(**(request | conflict))
                self.assertEqual(store.get_task("t"), current)
                self.assertEqual(len(store.list_events("t")), 2)

    def test_confirmation_survives_custom_reason_and_verification(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "tasks.db"
            with TaskStore(path) as store:
                store.create_task("t", "p", "目标", actor="user")
                store.transition_task(
                    "t", "completed", expected_revision=1, actor="codex",
                    user_confirmed=True, reason="ready", verification="tests passed",
                )
            with TaskStore(path) as store:
                event = store.list_events("t")[-1]
                self.assertIs(event.user_confirmed, True)
                self.assertEqual(event.reason, "ready")
                self.assertEqual(event.verification, "tests passed")
                self.assertIs(store.get_handoff("t").to_dict()["events"][-1]["user_confirmed"], True)

    def test_both_v1_schemas_upgrade_and_preserve_event_history(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            for has_verification in (False, True):
                with self.subTest(has_verification=has_verification):
                    path = Path(temp) / f"tasks-{has_verification}.db"
                    with TaskStore(path) as store:
                        store.create_task("t", "p", "目标", actor="user")
                        store.update_task("t", actor="user", expected_revision=1, reason="user_confirmed")
                        db = store.connection
                        db.execute("ALTER TABLE task_events DROP COLUMN user_confirmed")
                        if not has_verification:
                            db.execute("ALTER TABLE task_events DROP COLUMN verification")
                        db.execute("PRAGMA user_version = 1")
                    with TaskStore(path) as store:
                        old_event = store.list_events("t")[-1]
                        self.assertEqual(old_event.reason, "user_confirmed")
                        self.assertIsNone(old_event.user_confirmed)
                        self.assertIsNone(old_event.verification)
                        store.transition_task(
                            "t", "completed", actor="user", expected_revision=2,
                            reason="ready", verification="测试通过", user_confirmed=True,
                        )
                    with TaskStore(path) as store:
                        handoff = store.get_handoff("t")
                        self.assertEqual(store.connection.execute("PRAGMA user_version").fetchone()[0], 2)
                        self.assertEqual(handoff.schema_version, 2)
                        self.assertIs(handoff.events[-1].user_confirmed, True)
                        self.assertEqual(handoff.events[-1].verification, "测试通过")

    def test_current_schema_marker_does_not_skip_repair_of_missing_column(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "tasks.db"
            with TaskStore(path) as store:
                store.create_task("t", "p", "目标", actor="user")
                store.connection.execute("ALTER TABLE task_events DROP COLUMN verification")
            with TaskStore(path) as store:
                self.assertIsNone(store.list_events("t")[0].verification)
                store.transition_task("t", "completed", actor="user", expected_revision=1, verification="复核通过")
                self.assertEqual(store.list_events("t")[-1].verification, "复核通过")

    def test_revision_conflict_does_not_change_history(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with TaskStore(root / "tasks.db") as first, TaskStore(root / "tasks.db") as second:
                first.create_task("task-1", "p", "目标", actor="user")
                first.transition_task("task-1", "in_progress", expected_revision=1, actor="codex")
                with self.assertRaises(RevisionConflictError) as raised:
                    second.update_task(
                        "task-1",
                        expected_revision=1,
                        actor="other",
                        goal="过期修改",
                    )
                self.assertEqual(raised.exception.actual_revision, 2)
                self.assertEqual(len(first.list_events("task-1")), 2)
                self.assertEqual(first.get_task("task-1").goal, "目标")

    def test_status_rules_and_explicit_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with self.open_store(Path(temp)) as store:
                store.create_task("task-1", "p", "目标", actor="user")
                with self.assertRaises(ValidationError):
                    store.transition_task(
                        "task-1",
                        "blocked",
                        expected_revision=1,
                        actor="codex",
                    )
                task = store.transition_task(
                    "task-1",
                    "blocked",
                    expected_revision=1,
                    actor="codex",
                    reason="等待外部输入",
                )
                self.assertEqual(task.blocker, "等待外部输入")
                task = store.transition_task(
                    "task-1",
                    "in_progress",
                    expected_revision=2,
                    actor="user",
                )
                task = store.transition_task(
                    "task-1",
                    "completed",
                    expected_revision=3,
                    actor="user",
                    reason="已完成",
                    verification="测试通过",
                )
                with self.assertRaises(InvalidStatusTransitionError):
                    store.transition_task(
                        "task-1",
                        "in_progress",
                        expected_revision=4,
                        actor="codex",
                    )
                task = store.reopen_task(
                    "task-1",
                    expected_revision=4,
                    actor="user",
                    reason="新增后续工作",
                )
                self.assertEqual((task.status, task.revision), ("todo", 5))

    def test_note_records_decision_without_changing_task_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with self.open_store(Path(temp)) as store:
                original = store.create_task("task-1", "p", "目标", actor="user")
                noted = store.update_task(
                    "task-1",
                    expected_revision=original.revision,
                    actor="codex",
                    reason="决定先补充测试",
                    evidence_refs=["ev-2"],
                )
                self.assertEqual(noted.goal, original.goal)
                self.assertEqual(noted.revision, 2)
                event = store.list_events("task-1")[1]
                self.assertEqual(event.event_type, "noted")
                self.assertEqual(event.reason, "决定先补充测试")
                handoff = store.get_handoff("task-1", recent_limit=1)
                self.assertEqual([item.revision for item in handoff.decisions], [2])

    def test_completed_requires_verification_or_user_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with self.open_store(Path(temp)) as store:
                store.create_task("task-1", "p", "目标", actor="user")
                store.transition_task("task-1", "in_progress", expected_revision=1, actor="codex")
                with self.assertRaises(ValidationError):
                    store.transition_task(
                        "task-1",
                        "completed",
                        expected_revision=2,
                        actor="codex",
                        reason="未做验证",
                    )
                task = store.transition_task(
                    "task-1",
                    "completed",
                    expected_revision=2,
                    actor="user",
                    user_confirmed=True,
                )
                self.assertEqual(task.status, "completed")
                self.assertTrue(store.list_events("task-1")[-1].reason)

    def test_handoff_is_bounded_and_contains_consistent_revision(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            with self.open_store(Path(temp)) as store:
                store.create_task("task-1", "p", "目标", actor="user")
                store.update_task(
                    "task-1",
                    expected_revision=1,
                    actor="codex",
                    next_action="下一步",
                )
                handoff = store.get_handoff("task-1", recent_limit=1)
                self.assertEqual(handoff.task.revision, 2)
                self.assertEqual([event.revision for event in handoff.events], [2])
                self.assertTrue(handoff.has_more_events)

    def test_write_rolls_back_if_event_append_fails(self) -> None:
        class BrokenTaskStore(TaskStore):
            def _insert_event(self, *args, **kwargs):
                raise sqlite3.IntegrityError("synthetic failure")

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "tasks.db"
            store = BrokenTaskStore(path)
            with store:
                with self.assertRaises(sqlite3.IntegrityError):
                    store.create_task("task-1", "p", "目标", actor="user")
                with self.assertRaises(TaskNotFoundError):
                    store.get_task("task-1")


if __name__ == "__main__":
    unittest.main()
