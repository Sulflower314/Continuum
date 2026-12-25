import json
import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from continuum.evidence import import_jsonl
from continuum.cli import main
from continuum.tasks import TaskStore
from continuum.timeline import (
    TimelineReportError,
    compare_reports,
    generate_timeline_report,
    list_reports,
    resolve_report_window,
)


class TimelineReportTests(unittest.TestCase):
    def setUp(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(root)
        self.evidence = self.root / "evidence.db"
        self.archive = self.root / "archive"
        self.tasks = self.root / "tasks.db"
        self.timeline = self.root / "timeline.db"
        self.generated = self.root / "generated"
        input_path = self.root / "messages.jsonl"
        rows = [
            {
                "source": "codex",
                "account": "demo",
                "workspace": "项目甲",
                "session_id": "s1",
                "message_id": "m1",
                "role": "user",
                "content": "一月的事件消息",
                "event_time": "2026-01-02",
                "event_time_precision": "day",
                "message_time": "2025-12-31T23:00:00+00:00",
            },
            {
                "source": "claude",
                "account": "demo",
                "workspace": "项目甲",
                "session_id": "s1",
                "message_id": "m2",
                "role": "assistant",
                "content": "模糊日期的说明",
                "event_time": "2026-01-10",
                "event_time_precision": "day",
            },
            {
                "source": "codex",
                "account": "demo",
                "workspace": "项目乙",
                "session_id": "s2",
                "message_id": "m3",
                "role": "user",
                "content": "只有消息时间的记录",
                "message_time": "2026-01-11T12:00:00+00:00",
            },
            {
                "source": "codex",
                "account": "demo",
                "workspace": "项目甲",
                "session_id": "s1",
                "message_id": "m4",
                "role": "user",
                "content": "范围外消息",
                "event_time": "2025-12-31T23:00:00+00:00",
            },
        ]
        input_path.write_text(
            "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
            encoding="utf-8",
        )
        import_jsonl(input_path, self.archive, self.evidence, source="synthetic")
        with patch("continuum.tasks.store.utc_now", return_value="2026-01-15T09:00:00+00:00"):
            with TaskStore(self.tasks) as store:
                store.create_task("task-1", "项目甲", "完成一月任务", actor="user")
                store.transition_task(
                    "task-1",
                    "in_progress",
                    expected_revision=1,
                    actor="user",
                    evidence_refs=["evidence-task-1"],
                )

    def test_monthly_event_report_keeps_unknown_times_and_versions_history(self) -> None:
        window = resolve_report_window("monthly", year=2026, month=1)
        first = generate_timeline_report(
            self.evidence,
            self.tasks,
            self.timeline,
            self.generated,
            window=window,
            timeline="event",
            generated_at="2026-02-01T00:00:00+00:00",
        )
        self.assertEqual(first.report_id, "monthly-2026-01-event-v1")
        self.assertEqual(first.summary["evidence_count"], 3)
        self.assertEqual(first.summary["unknown_time_count"], 1)
        self.assertEqual(first.summary["task_event_count"], 2)
        self.assertTrue(first.output_path.is_file())
        self.assertTrue(first.index_path.is_file())
        text = first.output_path.read_text(encoding="utf-8")
        self.assertIn("一月的事件消息", text)
        self.assertIn("模糊日期的说明", text)
        self.assertIn("只有消息时间的记录", text)
        self.assertIn("evidence_id：", text)
        self.assertIn("未知时间与数据缺口", text)
        self.assertIn("推测", text)

        second = generate_timeline_report(
            self.evidence,
            self.tasks,
            self.timeline,
            self.generated,
            window=window,
            timeline="event",
            generated_at="2026-03-01T00:00:00+00:00",
        )
        self.assertEqual(second.report_id, "monthly-2026-01-event-v2")
        self.assertTrue((self.generated / "报告" / "时间线" / "monthly-2026-01-event-v1.md").is_file())
        reports = list_reports(self.timeline)
        self.assertEqual([item["report_id"] for item in reports], [first.report_id, second.report_id])
        comparison = compare_reports(self.timeline, first.report_id, second.report_id)
        self.assertTrue(comparison["diff"])

    def test_message_timeline_uses_message_time_and_project_scope(self) -> None:
        window = resolve_report_window("monthly", year=2026, month=1)
        result = generate_timeline_report(
            self.evidence,
            self.tasks,
            self.timeline,
            self.generated,
            window=window,
            timeline="message",
            project_ids=["项目乙"],
            generated_at="2026-02-01T00:00:00+00:00",
        )
        self.assertEqual(result.summary["evidence_count"], 1)
        text = result.output_path.read_text(encoding="utf-8")
        self.assertIn("只有消息时间的记录", text)
        self.assertNotIn("一月的事件消息", text)
        self.assertEqual(result.summary["unknown_time_count"], 0)

    def test_window_validation_rejects_invalid_ranges(self) -> None:
        with self.assertRaises(TimelineReportError):
            resolve_report_window("monthly", year=2026)
        with self.assertRaises(TimelineReportError):
            resolve_report_window(
                "annual",
                start="2026-02-01",
                end="2026-01-01",
            )

    def test_cli_report_uses_normal_entry_point(self) -> None:
        output = io.StringIO()
        errors = io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = main(
                [
                    "timeline",
                    "report",
                    "--evidence-db",
                    str(self.evidence),
                    "--task-db",
                    str(self.tasks),
                    "--timeline-db",
                    str(self.timeline),
                    "--generated-dir",
                    str(self.generated),
                    "--period",
                    "monthly",
                    "--year",
                    "2026",
                    "--month",
                    "1",
                    "--json",
                ]
            )
        self.assertEqual(code, 0, errors.getvalue())
        self.assertEqual(json.loads(output.getvalue())["version"], 1)

    def test_report_truncates_long_content_and_escapes_html(self) -> None:
        html_input = self.root / "html_messages.jsonl"
        long_html = "<!DOCTYPE html><html><body><script>alert(1)</script>" + ("测试内容" * 120) + "</body></html>"
        html_input.write_text(
            json.dumps(
                {
                    "source": "codex",
                    "account": "demo",
                    "workspace": "项目甲",
                    "session_id": "s-html",
                    "message_id": "m-html",
                    "role": "assistant",
                    "content": long_html + "\x00tail",
                    "event_time": "2026-01-12T10:00:00+00:00",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        import_jsonl(html_input, self.archive, self.evidence, source="synthetic")
        window = resolve_report_window("monthly", year=2026, month=1)
        compact = generate_timeline_report(
            self.evidence,
            self.tasks,
            self.timeline,
            self.generated,
            window=window,
            timeline="event",
            generated_at="2026-02-01T00:00:00+00:00",
            max_content_chars=80,
        )
        text = compact.output_path.read_text(encoding="utf-8")
        day_file = self.generated / "报告" / "时间线" / compact.report_id / "日" / "2026-01-12.md"
        self.assertTrue(day_file.is_file())
        day_text = day_file.read_text(encoding="utf-8")
        self.assertIn("2026-01-12", text)
        self.assertIn("&lt;!DOCTYPE html&gt;", day_text)
        self.assertNotIn("<script>", text)
        self.assertNotIn("<script>", day_text)
        self.assertNotIn("\x00", day_text)
        self.assertIn("共 ", day_text)

        full = generate_timeline_report(
            self.evidence,
            self.tasks,
            self.timeline,
            self.generated,
            window=window,
            timeline="event",
            generated_at="2026-02-02T00:00:00+00:00",
            max_content_chars=0,
        )
        full_day = (self.generated / "报告" / "时间线" / full.report_id / "日" / "2026-01-12.md").read_text(encoding="utf-8")
        self.assertIn("&lt;/html&gt;", full_day)
        self.assertNotIn("…（共 ", full_day)

    def test_protocol_cleaning_dedup_timezone_and_activity_view(self) -> None:
        noisy = self.root / "noisy.jsonl"
        rows = [
            {
                "source": "antigravity",
                "account": "demo",
                "workspace": "D:\\Projects\\demo",
                "session_id": "ag-1",
                "message_id": "ag-m1",
                "role": "user",
                "content": "<USER_REQUEST>如何优化月报</USER_REQUEST><ADDITIONAL_METADATA>The current local time is: 2026-01-15T00:10:00+08:00.</ADDITIONAL_METADATA><USER_SETTINGS_CHANGE>Model changed</USER_SETTINGS_CHANGE>",
                "event_time": "2026-01-14T16:10:00Z",
            },
            {
                "source": "codex",
                "account": "demo",
                "workspace": "D:\\Projects\\demo",
                "session_id": "cx-1",
                "message_id": "cx-m1",
                "role": "user",
                "content": "同一句测试提问",
                "event_time": "2026-01-14T16:20:00.100Z",
            },
            {
                "source": "codex",
                "account": "demo",
                "workspace": "D:\\Projects\\demo",
                "session_id": "cx-1",
                "message_id": "cx-m2",
                "role": "user",
                "content": "同一句测试提问",
                "event_time": "2026-01-14T16:20:00.101Z",
            },
            {
                "source": "codex",
                "account": "demo",
                "workspace": "D:\\Projects\\demo",
                "session_id": "cx-1",
                "message_id": "cx-m3",
                "role": "user",
                "content": '<send_user_message_question_reply>[{"question":"选哪个","answer":"方案 C"}]</send_user_message_question_reply>',
                "event_time": "2026-01-14T16:21:00Z",
            },
        ]
        noisy.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        import_jsonl(noisy, self.archive, self.evidence, source="synthetic")
        window = resolve_report_window("monthly", year=2026, month=1)
        result = generate_timeline_report(
            self.evidence,
            self.tasks,
            self.timeline,
            self.generated,
            window=window,
            timeline="event",
            display_timezone="Asia/Shanghai",
            generated_at="2026-02-01T00:00:00+00:00",
        )
        # 2026-01-14T16:10:00Z 在 +08:00 应归入 2026-01-15
        day_15 = self.generated / "报告" / "时间线" / result.report_id / "日" / "2026-01-15.md"
        self.assertTrue(day_15.is_file())
        day_15_text = day_15.read_text(encoding="utf-8")
        self.assertIn("如何优化月报", day_15_text)
        self.assertNotIn("ADDITIONAL_METADATA", day_15_text)
        self.assertNotIn("USER_SETTINGS_CHANGE", day_15_text)
        self.assertIn("选择了：「方案 C」", day_15_text)
        self.assertEqual(result.summary["merged_duplicates"], 1)
        self.assertTrue((self.generated / "视图" / "活跃度.md").is_file())

    def test_ai_summary_supports_generic_command_cache_and_offline_fallback(self) -> None:
        import os
        import sys

        window = resolve_report_window("monthly", year=2026, month=1)
        # 未配置任何模型后端时应安全降级为离线确定性摘要
        with patch.dict(os.environ, {}, clear=False):
            for key in ("CONTINUUM_AI_COMMAND", "CONTINUUM_AI_BASE_URL", "CONTINUUM_AI_MODEL", "CONTINUUM_AI_API_KEY"):
                os.environ.pop(key, None)
            fallback = generate_timeline_report(
                self.evidence,
                self.tasks,
                self.timeline,
                self.generated,
                window=window,
                timeline="event",
                generated_at="2026-02-01T00:00:00+00:00",
                ai_summary=True,
            )
            self.assertEqual(fallback.summary["ai_summary_mode"], "offline_deterministic")

        # 通过通用外部命令生成摘要，并验证第二次命中缓存
        helper = self.root / "fake_ai.py"
        helper.write_text(
            (
                "import json, sys\n"
                "text = sys.stdin.read()\n"
                "print(json.dumps({'overview': '通用外部模型生成的复盘总览', 'highlights': [], 'session_titles': {}}, ensure_ascii=False))\n"
            ),
            encoding="utf-8",
        )
        cmd = f'"{sys.executable}" "{helper}"'
        first = generate_timeline_report(
            self.evidence,
            self.tasks,
            self.timeline,
            self.generated,
            window=window,
            timeline="event",
            generated_at="2026-02-02T00:00:00+00:00",
            ai_summary=True,
            ai_command=cmd,
            ai_model="demo-cli-model",
        )
        self.assertEqual(first.summary["ai_summary_mode"], "ai_generated")
        self.assertEqual(first.summary["ai_summary_model"], "demo-cli-model")
        self.assertIn("通用外部模型生成的复盘总览", first.output_path.read_text(encoding="utf-8"))

        second = generate_timeline_report(
            self.evidence,
            self.tasks,
            self.timeline,
            self.generated,
            window=window,
            timeline="event",
            generated_at="2026-02-03T00:00:00+00:00",
            ai_summary=True,
            ai_command=cmd,
            ai_model="demo-cli-model",
        )
        self.assertEqual(second.summary["ai_summary_mode"], "ai_cached")


if __name__ == "__main__":
    unittest.main()
