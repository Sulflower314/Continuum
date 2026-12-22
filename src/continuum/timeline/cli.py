"""时间线报告命令行入口。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .report import (
    TimelineReportError,
    compare_reports,
    generate_timeline_report,
    list_reports,
    resolve_report_window,
)


def _data_dir() -> Path:
    return Path(os.environ.get("CONTINUUM_DATA_DIR") or Path.home() / ".continuum")


def _default_evidence_database() -> Path:
    return Path(os.environ.get("CONTINUUM_EVIDENCE_DB") or _data_dir() / "evidence.db")


def _default_task_database() -> Path:
    return Path(os.environ.get("CONTINUUM_TASK_DB") or _data_dir() / "tasks.db")


def _default_timeline_database() -> Path:
    return Path(os.environ.get("CONTINUUM_TIMELINE_DB") or _data_dir() / "timeline.db")


def _default_generated_dir() -> Path:
    configured = os.environ.get("CONTINUUM_OBSIDIAN_GENERATED_DIR") or os.environ.get("CONTINUUM_OBSIDIAN_DIR")
    return Path(configured) if configured else _data_dir() / "obsidian"


def add_timeline_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    timeline = subparsers.add_parser("timeline", help="生成和比较个人时间线报告。")
    commands = timeline.add_subparsers(dest="timeline_command", required=True)
    report = commands.add_parser("report", help="生成一个版本化的月度或年度报告。")
    report.add_argument("--evidence-db", type=Path, default=_default_evidence_database())
    report.add_argument("--task-db", type=Path, default=_default_task_database())
    report.add_argument("--timeline-db", type=Path, default=_default_timeline_database())
    report.add_argument("--generated-dir", type=Path, default=_default_generated_dir())
    report.add_argument("--period", choices=("monthly", "annual"), required=True)
    report.add_argument("--year", type=int)
    report.add_argument("--month", type=int)
    report.add_argument("--start")
    report.add_argument("--end")
    report.add_argument("--timeline", choices=("event", "message"), default="event")
    report.add_argument("--project-id", action="append", default=[])
    report.add_argument("--generated-at")
    report.add_argument("--json", action="store_true")
    listing = commands.add_parser("list", help="列出已保存的报告版本。")
    listing.add_argument("--timeline-db", type=Path, default=_default_timeline_database())
    listing.add_argument("--json", action="store_true")
    compare = commands.add_parser("compare", help="比较两个已保存的报告版本。")
    compare.add_argument("left_report_id")
    compare.add_argument("right_report_id")
    compare.add_argument("--timeline-db", type=Path, default=_default_timeline_database())
    compare.add_argument("--json", action="store_true")
    return timeline


def run_timeline_command(arguments: argparse.Namespace) -> int:
    try:
        if arguments.timeline_command == "report":
            window = resolve_report_window(
                arguments.period,
                year=arguments.year,
                month=arguments.month,
                start=arguments.start,
                end=arguments.end,
            )
            result = generate_timeline_report(
                arguments.evidence_db,
                arguments.task_db,
                arguments.timeline_db,
                arguments.generated_dir,
                window=window,
                timeline=arguments.timeline,
                project_ids=arguments.project_id,
                generated_at=arguments.generated_at,
            ).to_dict()
        elif arguments.timeline_command == "list":
            result = list_reports(arguments.timeline_db)
        else:
            result = compare_reports(arguments.timeline_db, arguments.left_report_id, arguments.right_report_id)
    except (TimelineReportError, OSError, ValueError) as error:
        print(f"错误: {error}", file=sys.stderr)
        return 2
    if arguments.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    elif isinstance(result, list):
        for item in result:
            print(f"{item['report_id']}\t{item['status']}\t{item['generated_at']}")
    elif "diff" in result:
        print(f"左侧：{result['left']['report_id']}")
        print(f"右侧：{result['right']['report_id']}")
        print("\n".join(result["diff"]) or "无差异")
    else:
        print(f"已生成时间线报告：{result['output_path']}（version {result['version']}）")
    return 0
