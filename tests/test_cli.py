import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from continuum.cli import main
from continuum.tasks import TaskStore


class CliTests(unittest.TestCase):
    def test_empty_command_succeeds(self) -> None:
        self.assertEqual(main([]), 0)

    def test_version_output(self) -> None:
        output = io.StringIO()
        with self.assertRaises(SystemExit) as result:
            with redirect_stdout(output):
                main(["--version"])
        self.assertEqual(result.exception.code, 0)
        self.assertIn("ctm 0.1.0", output.getvalue())

    def test_help_output(self) -> None:
        output = io.StringIO()
        with self.assertRaises(SystemExit) as result:
            with redirect_stdout(output):
                main(["--help"])
        self.assertEqual(result.exception.code, 0)
        self.assertIn("Continuum", output.getvalue())


class TaskCliTests(unittest.TestCase):
    def setUp(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.database = Path(root) / "tasks.db"
        with TaskStore(self.database) as store:
            store.create_task("t", "p", "目标", actor="user")

    def run_task(self, *args: str) -> dict:
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = main([
                "task", "--db", str(self.database), *args,
                "--expected-revision", "1", "--actor", "codex",
            ])
        self.assertEqual(code, 0, errors.getvalue())
        return json.loads(output.getvalue())

    def test_update_only_uses_update_arguments(self) -> None:
        result = self.run_task("update", "t", "--next-action", "复审")
        self.assertEqual((result["revision"], result["next_action"]), (2, "复审"))
        with TaskStore(self.database) as store:
            self.assertEqual(store.get_task("t").to_dict(), result)

    def test_complete_with_verification(self) -> None:
        result = self.run_task("transition", "t", "completed", "--verification", "tests passed")
        self.assertEqual(result["status"], "completed")
        with TaskStore(self.database) as store:
            event = store.list_events("t")[-1]
            self.assertEqual(event.verification, "tests passed")
            self.assertIs(event.user_confirmed, False)

    def test_complete_with_user_confirmation_and_reason(self) -> None:
        self.run_task("transition", "t", "completed", "--user-confirmed", "--reason", "ready")
        with TaskStore(self.database) as store:
            event = store.get_handoff("t").to_dict()["decisions"][-1]
            self.assertIs(event["user_confirmed"], True)
            self.assertEqual(event["reason"], "ready")
            self.assertIsNone(event["verification"])

    def test_reason_alone_cannot_complete_task(self) -> None:
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = main([
                "task", "--db", str(self.database), "transition", "t", "completed",
                "--expected-revision", "1", "--actor", "codex", "--reason", "ready",
            ])
        self.assertEqual(code, 2)
        self.assertIn("verification", errors.getvalue())
        self.assertEqual(output.getvalue(), "")
        with TaskStore(self.database) as store:
            self.assertEqual(store.get_task("t").revision, 1)
            self.assertEqual(len(store.list_events("t")), 1)


if __name__ == "__main__":
    unittest.main()
