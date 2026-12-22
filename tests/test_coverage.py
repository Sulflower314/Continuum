import io
import json
import unittest
from contextlib import redirect_stdout

from continuum.cli import main
from continuum.sessions import CoverageStatus, default_coverage_report


class CoverageReportTests(unittest.TestCase):
    def test_default_report_exposes_all_auditable_statuses(self) -> None:
        report = default_coverage_report()
        statuses = {entry.status for entry in report.entries}
        self.assertEqual(statuses, {
            CoverageStatus.COVERED,
            CoverageStatus.PARTIAL,
            CoverageStatus.UNAVAILABLE,
        })
        payload = report.to_dict()
        self.assertEqual(payload["counts"]["covered"], 2)
        self.assertEqual(payload["counts"]["partial"], 7)
        self.assertEqual(payload["counts"]["unavailable"], 2)
        self.assertEqual(report.by_source("Claude Code").status, CoverageStatus.COVERED)

    def test_cli_json_uses_stable_status_values(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            result = main(["sessions", "coverage", "--json"])
        self.assertEqual(result, 0)
        payload = json.loads(output.getvalue())
        self.assertIn("entries", payload)
        self.assertEqual({item["status"] for item in payload["entries"]}, {"covered", "partial", "unavailable"})


if __name__ == "__main__":
    unittest.main()
