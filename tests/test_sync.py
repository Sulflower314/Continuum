import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from continuum.cli import main
from continuum.evidence import import_jsonl
from continuum.sessions import import_session_files
from continuum.sync import (
    load_sync_config,
    load_sync_state,
    refresh_control_panel,
    run_sync,
    save_sync_config,
)
from continuum.sync.panel import control_panel_path, parse_frontmatter
from continuum.sync.scheduler import build_cron_line, build_launchd_plist, build_windows_task_xml
from continuum.tasks import TaskStore


class SyncAndControlPanelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data_dir = self.root / "data"
        self.generated_dir = self.root / "obsidian"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.generated_dir.mkdir(parents=True, exist_ok=True)

        # 准备最小合成证据库与任务库
        self.evidence_db = self.data_dir / "evidence.db"
        self.archive_dir = self.data_dir / "archive"
        self.task_db = self.data_dir / "tasks.db"
        sample = self.root / "seed.jsonl"
        sample.write_text(
            json.dumps(
                {
                    "source": "codex",
                    "account": "demo",
                    "workspace": "D:/Projects/demo",
                    "session_id": "s-1",
                    "message_id": "m-1",
                    "role": "user",
                    "content": "完成同步控制面板初版",
                    "event_time": "2026-01-15T01:00:00Z",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        import_jsonl(sample, self.archive_dir, self.evidence_db, source="codex")
        with TaskStore(self.task_db) as store:
            store.create_task("task-sync-1", "demo", "同步测试任务", actor="user")

    def test_control_panel_bidirectional_edit_preserves_custom_notes_and_protects_manual_files(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(
                [
                    "sync",
                    "init",
                    "--data-dir",
                    str(self.data_dir),
                    "--generated-dir",
                    str(self.generated_dir),
                    "--every",
                    "15",
                    "--json",
                ]
            )
        self.assertEqual(code, 0, err.getvalue())
        panel_file = control_panel_path(self.generated_dir)
        self.assertTrue(panel_file.is_file())

        # 模拟用户在 Obsidian 顶部 Properties 里改配置，并在底部写个人备注
        raw = panel_file.read_text(encoding="utf-8")
        edited = (
            raw.replace("sync_interval_minutes: 15", "sync_interval_minutes: 30")
            .replace("ai_daily_first: true", "ai_daily_first: false")
            .replace("auto_backup_daily: false", "auto_backup_daily: true")
            .replace(
                "<!-- 可在此标题下方自由记录你的个人同步备注，每次自动刷新控制面板时会完整保留本节内容。 -->",
                "这是我手写的个人同步备注，不要被自动刷新覆盖。",
            )
        )
        panel_file.write_text(edited, encoding="utf-8")

        applied = refresh_control_panel(self.data_dir, apply_panel=True, sync_scheduler=False)
        self.assertEqual(applied["panel_overrides_applied"]["schedule_interval_minutes"], 30)
        self.assertEqual(applied["panel_overrides_applied"]["ai_daily_first"], False)
        self.assertEqual(applied["panel_overrides_applied"]["auto_backup_daily"], True)

        cfg = load_sync_config(self.data_dir)
        self.assertEqual(cfg.schedule_interval_minutes, 30)
        self.assertFalse(cfg.ai_daily_first)
        self.assertTrue(cfg.auto_backup_daily)

        refreshed_text = panel_file.read_text(encoding="utf-8")
        fm, _ = parse_frontmatter(refreshed_text)
        self.assertEqual(fm["sync_interval_minutes"], 30)
        self.assertEqual(fm["ai_daily_first"], False)
        self.assertIn("这是我手写的个人同步备注，不要被自动刷新覆盖。", refreshed_text)

        # 安全边界：普通手写文件（无 continuum_kind: control-panel）不得被覆盖
        panel_file.write_text("# 我的纯手写笔记\n不能被覆盖\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            refresh_control_panel(self.data_dir, apply_panel=False, sync_scheduler=False)

    def test_daily_first_ai_runs_once_per_day_skips_unchanged_and_recovers_after_failure(self) -> None:
        counter_file = self.root / "ai_calls.txt"
        mode_file = self.root / "ai_mode.txt"
        helper = self.root / "fake_ai.py"
        helper.write_text(
            (
                "import json, pathlib, sys\n"
                f"counter = pathlib.Path({str(counter_file)!r})\n"
                f"mode = pathlib.Path({str(mode_file)!r}).read_text(encoding='utf-8').strip()\n"
                "count = int(counter.read_text()) if counter.exists() else 0\n"
                "counter.write_text(str(count + 1))\n"
                "if mode == 'fail':\n"
                "    sys.exit(1)\n"
                "sys.stdin.read()\n"
                "print(json.dumps({'overview': f'第{count + 1}次AI复盘', 'highlights': [], 'session_titles': {}}, ensure_ascii=False))\n"
            ),
            encoding="utf-8",
        )
        ai_cmd = f'"{sys.executable}" "{helper}"'
        cfg = load_sync_config(
            self.data_dir,
            overrides={
                "generated_dir": str(self.generated_dir),
                "sources": ["codex"],
                "display_timezone": "Asia/Shanghai",
                "ai_daily_first": True,
                "ai_command": ai_cmd,
                "ai_model": "test-ai",
            },
        )
        save_sync_config(cfg)

        # 避免扫描宿主机真实会话目录
        with patch("continuum.sync.engine.import_session_files") as mock_import:
            from continuum.evidence.models import ImportReport

            mock_import.return_value = ImportReport(0, 0, 0, 0, 0, 0, 0, False, None, None)

            # 场景 1：Day 1 08:00 开机时断网失败 -> 降级，不锁定今日完成日期
            mode_file.write_text("fail", encoding="utf-8")
            r_fail = run_sync(
                self.data_dir,
                trigger="logon",
                sync_scheduler=False,
                now=datetime(2026, 1, 15, 0, 0, tzinfo=timezone.utc),  # 08:00 +08:00
            )
            self.assertEqual(r_fail.ai_mode, "offline_deterministic")
            self.assertFalse(r_fail.ai_daily_first_completed_today)
            self.assertEqual(int(counter_file.read_text()), 1)

            # 场景 2：Day 1 08:15 恢复联网 -> 自动补跑当日首次 AI 并锁定今日日期
            mode_file.write_text("ok", encoding="utf-8")
            r_ok = run_sync(
                self.data_dir,
                trigger="schedule",
                sync_scheduler=False,
                now=datetime(2026, 1, 15, 0, 15, tzinfo=timezone.utc),  # 08:15 +08:00
            )
            self.assertEqual(r_ok.ai_mode, "ai_generated")
            self.assertTrue(r_ok.ai_daily_first_completed_today)
            self.assertEqual(int(counter_file.read_text()), 2)

            # 场景 3：Day 1 08:30 再次 15 分钟同步（无新消息）-> 不再调 AI，且跳过月报刷新不刷版本号
            r_skip = run_sync(
                self.data_dir,
                trigger="schedule",
                sync_scheduler=False,
                now=datetime(2026, 1, 15, 0, 30, tzinfo=timezone.utc),
            )
            self.assertFalse(r_skip.ai_requested)
            self.assertFalse(r_skip.timeline_refreshed)
            self.assertEqual(int(counter_file.read_text()), 2)

            # 场景 4：Day 2 08:00 第二天首次开机 -> 自动再次触发当日 AI（同指纹命中缓存或新生成）
            r_day2 = run_sync(
                self.data_dir,
                trigger="logon",
                sync_scheduler=False,
                now=datetime(2026, 1, 16, 0, 0, tzinfo=timezone.utc),  # 次日 08:00 +08:00
            )
            self.assertTrue(r_day2.ai_requested)
            self.assertIn(r_day2.ai_mode, {"ai_generated", "ai_cached"})
            self.assertTrue(r_day2.ai_daily_first_completed_today)
            self.assertEqual(load_sync_state(self.data_dir).last_ai_summary_date, "2026-01-16")

            # 场景 5：首页自动挂出控制面板链接
            home_text = (self.generated_dir / "00 首页.md").read_text(encoding="utf-8")
            self.assertIn("[[视图/控制面板|🎛️ 同步控制面板]]", home_text)

    def test_sync_enabled_false_pauses_scheduled_runs_only(self) -> None:
        cfg = load_sync_config(
            self.data_dir,
            overrides={"generated_dir": str(self.generated_dir), "sync_enabled": False, "sources": ["codex"]},
        )
        save_sync_config(cfg)

        scheduled = run_sync(self.data_dir, trigger="schedule", sync_scheduler=False)
        self.assertEqual(scheduled.status, "skipped_disabled")

        with patch("continuum.sync.engine.import_session_files") as mock_import:
            from continuum.evidence.models import ImportReport

            mock_import.return_value = ImportReport(0, 0, 0, 0, 0, 0, 0, False, None, None)
            manual = run_sync(self.data_dir, trigger="manual", sync_scheduler=False, ai_mode="off")
            self.assertEqual(manual.status, "ok")

    def test_scheduler_definitions_include_logon_and_15m_interval(self) -> None:
        cfg = load_sync_config(
            self.data_dir,
            overrides={"generated_dir": str(self.generated_dir), "schedule_interval_minutes": 15, "schedule_on_logon": True},
        )
        xml = build_windows_task_xml(cfg)
        self.assertIn("<LogonTrigger>", xml)
        self.assertIn("<Delay>PT60S</Delay>", xml)
        self.assertIn("<Interval>PT15M</Interval>", xml)
        self.assertIn("<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>", xml)

        plist = build_launchd_plist(cfg)
        self.assertIn("<integer>900</integer>", plist)
        self.assertIn("<true/>", plist)

        cron = build_cron_line(cfg)
        self.assertTrue(cron.startswith("*/15 * * * * "))

    def test_local_history_stat_checkpoint_skips_unchanged_file(self) -> None:
        chat_file = self.root / "cb.jsonl"
        row = {
            "type": "message",
            "role": "user",
            "id": "m1",
            "sessionId": "s1",
            "cwd": "demo",
            "content": [{"type": "input_text", "text": "快速跳过测试"}],
            "timestamp": 1767225600000,
        }
        chat_file.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        first = import_session_files("codebuddy", self.archive_dir, self.evidence_db, roots=[chat_file])
        self.assertEqual(first.messages_imported, 1)

        with patch("continuum.sessions.discovery.read_history_records", side_effect=AssertionError("未变动文件不应重新解析")):
            second = import_session_files("codebuddy", self.archive_dir, self.evidence_db, roots=[chat_file])
            self.assertEqual(second.messages_imported, 0)

        # 追加一行改变文件大小后，应当自动重新解析并导入新消息
        row2 = {**row, "id": "m2", "content": [{"type": "input_text", "text": "新增第二条"}]}
        with chat_file.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row2, ensure_ascii=False) + "\n")
        third = import_session_files("codebuddy", self.archive_dir, self.evidence_db, roots=[chat_file])
        self.assertEqual(third.messages_imported, 1)

    def test_windows_scheduler_hides_console_window(self) -> None:
        from continuum.sync import scheduler

        config = load_sync_config(self.data_dir)
        fake_proc = type("Proc", (), {"returncode": 1, "stdout": "", "stderr": ""})()
        with patch("continuum.sync.scheduler.platform.system", return_value="Windows"):
            with patch("continuum.sync.scheduler.subprocess.run", return_value=fake_proc) as mocked_run:
                scheduler.get_schedule_status(config)
        mocked_run.assert_called_once()
        flag = getattr(scheduler.subprocess, "CREATE_NO_WINDOW", 0)
        if flag:
            self.assertEqual(mocked_run.call_args.kwargs.get("creationflags"), flag)


if __name__ == "__main__":
    unittest.main()
