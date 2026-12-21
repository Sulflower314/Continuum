import io
import unittest
from contextlib import redirect_stdout

from continuum.cli import main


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


if __name__ == "__main__":
    unittest.main()
