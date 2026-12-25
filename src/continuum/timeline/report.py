"""生成可回查证据和任务事件的个人时间线报告（Linear 极简分层主视图 + 按日明细子页 + AI 增量提炼）。"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..obsidian.formatters import (
    clean_message_text,
    compact_preview,
    detect_generated_kind,
    escape_markdown_text,
    format_local_clock,
    format_local_date,
    format_local_hhmm,
    format_local_iso,
    parse_iso_datetime,
    resolve_display_timezone,
    wrap_v2_markdown,
)
from ..obsidian.views import VIEW_DIR_NAME, render_activity_page
from ..sessions.coverage import CoverageReport, default_coverage_report
from .ai_summary import (
    AISummaryBundle,
    ensure_ai_cache_schema,
    resolve_timeline_ai_summary,
)


REPORT_MARKER = re.compile(rb"^<!-- continuum:timeline-report:v1 sha256=([0-9a-f]{64}) -->$")
INDEX_MARKER = re.compile(rb"^<!-- continuum:timeline-index:v1 sha256=([0-9a-f]{64}) -->$")
REPORT_DIR_NAME = "报告"
TIMELINE_DIR_NAME = "时间线"
DAY_DIR_NAME = "日"
TIMELINE_DATABASE_VERSION = 1
DEFAULT_MAX_CONTENT_CHARS = 240
_CONTROL_CHAR_PATTERN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class TimelineReportError(Exception):
    """时间线报告输入、读取或写入失败。"""


@dataclass(frozen=True)
class ReportWindow:
    period: str
    label: str
    start: str
    end: str


@dataclass(frozen=True)
class TimelineMessage:
    evidence_id: str
    source: str
    workspace: str
    session_id: str
    role: str
    content: str
    selected_time: str | None
    selected_time_raw: str | None
    selected_precision: str | None
    event_time: str | None
    message_time: str | None
    version: int
    branch_id: str | None = None


@dataclass(frozen=True)
class CleanedMessage:
    """经过视图层清洗与去重后的展示消息（不改写原始证据库）。"""

    raw: TimelineMessage
    cleaned_text: str
    preview: str
    truncated: bool
    cleaning_tags: tuple[str, ...]
    local_date: str
    local_clock: str
    local_hhmm: str
    session_key: str
    workspace_label: str
    merged_evidence_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class TimelineTaskEvent:
    event_id: str
    task_id: str
    project_id: str
    revision: int
    event_type: str
    recorded_at: str
    actor: str
    reason: str | None
    verification: str | None
    evidence_refs: tuple[str, ...]
    after: dict[str, Any]


@dataclass(frozen=True)
class TimelineReportResult:
    report_id: str
    report_key: str
    version: int
    generated_at: str
    window: ReportWindow
    timeline: str
    output_path: Path
    index_path: Path
    summary: dict[str, Any]
    changed: bool
    day_paths: tuple[Path, ...] = ()
    activity_path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "report_key": self.report_key,
            "version": self.version,
            "generated_at": self.generated_at,
            "period": self.window.period,
            "label": self.window.label,
            "start": self.window.start,
            "end": self.window.end,
            "timeline": self.timeline,
            "output_path": str(self.output_path),
            "index_path": str(self.index_path),
            "day_page_count": len(self.day_paths),
            "activity_path": str(self.activity_path) if self.activity_path else None,
            "summary": self.summary,
            "changed": self.changed,
        }


def resolve_report_window(
    period: str,
    *,
    year: int | None = None,
    month: int | None = None,
    start: str | None = None,
    end: str | None = None,
) -> ReportWindow:
    """解析月度或年度报告的半开时间范围。"""

    normalized_period = period.strip().casefold()
    if normalized_period not in {"monthly", "annual"}:
        raise TimelineReportError("period 必须是 monthly 或 annual")
    if start is not None or end is not None:
        if start is None or end is None:
            raise TimelineReportError("自定义时间范围必须同时提供 start 和 end")
        start_value = _normalize_boundary(start, "start")
        end_value = _normalize_boundary(end, "end")
        if start_value >= end_value:
            raise TimelineReportError("end 必须晚于 start")
        label = f"{start_value[:10]}_to_{end_value[:10]}"
        return ReportWindow("custom", label, start_value, end_value)
    if year is None or year < 1:
        raise TimelineReportError("monthly 或 annual 报告必须提供正整数 year")
    if normalized_period == "monthly":
        if month is None or not 1 <= month <= 12:
            raise TimelineReportError("monthly 报告的 month 必须在 1 到 12 之间")
        start_date = datetime(year, month, 1, tzinfo=timezone.utc)
        if month == 12:
            end_date = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
        else:
            end_date = datetime(year, month + 1, 1, tzinfo=timezone.utc)
        return ReportWindow(
            "monthly",
            f"{year:04d}-{month:02d}",
            start_date.isoformat(timespec="seconds"),
            end_date.isoformat(timespec="seconds"),
        )
    if month is not None:
        raise TimelineReportError("annual 报告不需要 month")
    start_date = datetime(year, 1, 1, tzinfo=timezone.utc)
    end_date = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    return ReportWindow(
        "annual",
        f"{year:04d}",
        start_date.isoformat(timespec="seconds"),
        end_date.isoformat(timespec="seconds"),
    )


def generate_timeline_report(
    evidence_database: Path | str,
    task_database: Path | str,
    timeline_database: Path | str,
    generated_dir: Path | str,
    *,
    window: ReportWindow,
    timeline: str = "event",
    project_ids: Iterable[str] = (),
    generated_at: str | None = None,
    max_content_chars: int | None = DEFAULT_MAX_CONTENT_CHARS,
    display_timezone: str | None = None,
    ai_summary: bool = False,
    ai_base_url: str | None = None,
    ai_model: str | None = None,
    ai_api_key: str | None = None,
    ai_command: str | None = None,
) -> TimelineReportResult:
    """读取证据和任务快照，保存并生成主月报、按日明细子页、索引与活跃度页面。"""

    if timeline not in {"event", "message"}:
        raise TimelineReportError("timeline 必须是 event 或 message")
    if max_content_chars is not None and max_content_chars < 0:
        raise TimelineReportError("max_content_chars 不能为负数")
    content_limit = None if (max_content_chars is None or max_content_chars == 0) else max_content_chars
    tz, tz_label = resolve_display_timezone(display_timezone)

    evidence_path = _existing_file(evidence_database, "证据数据库")
    task_path = _existing_file(task_database, "任务数据库")
    timeline_path = Path(timeline_database).expanduser().resolve(strict=False)
    generated_root = Path(generated_dir).expanduser().resolve(strict=False)
    scope = tuple(sorted({str(item) for item in project_ids if str(item)}))

    raw_messages, evidence_gaps = _read_evidence(evidence_path, window, timeline, scope)
    task_events, task_gaps = _read_task_events(task_path, window, scope)
    coverage = default_coverage_report()
    timestamp = _generated_at(generated_at)

    cleaned_messages, dedup_count, cleaning_counts = _dedup_and_clean_messages(
        raw_messages,
        tz=tz,
        max_content_chars=content_limit,
    )
    sessions_data = _aggregate_sessions(cleaned_messages)
    days_data = _group_by_day(cleaned_messages)
    active_days = sum(1 for day in days_data if day != "未知时间")

    summary = _build_summary(
        cleaned_messages,
        task_events,
        coverage,
        evidence_gaps + task_gaps,
        raw_count=len(raw_messages),
        merged_duplicates=dedup_count,
        cleaning_counts=cleaning_counts,
        session_count=len(sessions_data),
        active_days=active_days,
        display_timezone=tz_label,
    )
    report_key = f"{window.period}:{window.label}:{timeline}"

    store = TimelineReportStore(timeline_path)
    day_paths: list[Path] = []
    activity_path: Path | None = None
    try:
        store.open()
        ai_bundle = resolve_timeline_ai_summary(
            store._db(),
            report_key=report_key,
            label=window.label,
            timezone_label=tz_label,
            sessions=[s for s in sessions_data if not s.get("is_internal_audit")] or sessions_data,
            task_events=[
                {
                    "event_id": ev.event_id,
                    "task_id": ev.task_id,
                    "project_id": ev.project_id,
                    "revision": ev.revision,
                    "event_type": ev.event_type,
                    "reason": ev.reason,
                }
                for ev in task_events
            ],
            total_messages=len(cleaned_messages),
            active_days=active_days,
            enable_ai=ai_summary,
            ai_base_url=ai_base_url,
            ai_model=ai_model,
            ai_api_key=ai_api_key,
            ai_command=ai_command,
            workdir=generated_root if generated_root.is_dir() else None,
        )
        summary["ai_summary_mode"] = ai_bundle.mode
        summary["ai_summary_model"] = ai_bundle.model

        report_id, version = store.begin(
            report_key=report_key,
            generated_at=timestamp,
            window=window,
            timeline=timeline,
            summary=summary,
        )

        output_dir = generated_root / REPORT_DIR_NAME / TIMELINE_DIR_NAME
        day_dir = output_dir / report_id / DAY_DIR_NAME

        # 1. 生成按日轻量化明细子页（每月 ≤31 个文件，Obsidian 秒开）
        daily_activity_rows: list[dict[str, object]] = []
        for day_label, day_messages in days_data.items():
            day_file_stem = _safe_day_filename(day_label)
            day_target = day_dir / f"{day_file_stem}.md"
            top_sources = ", ".join(
                f"{src}({cnt})"
                for src, cnt in Counter(m.raw.source for m in day_messages).most_common(3)
            )
            day_page = _render_day_page(
                report_id=report_id,
                period_label=window.label,
                day_label=day_label,
                messages=day_messages,
                ai_bundle=ai_bundle,
                generated_at=timestamp,
                tz=tz,
                tz_label=tz_label,
                max_content_chars=content_limit,
                top_sources=top_sources,
            )
            _write_generated(day_target, day_page, expected_kind="timeline-day")
            day_paths.append(day_target)
            if day_label != "未知时间":
                day_sessions = {m.session_key for m in day_messages}
                day_rel = f"{REPORT_DIR_NAME}/{TIMELINE_DIR_NAME}/{report_id}/{DAY_DIR_NAME}/{day_file_stem}"
                daily_activity_rows.append(
                    {
                        "local_date": day_label,
                        "message_count": len(day_messages),
                        "session_count": len(day_sessions),
                        "top_sources": top_sources,
                        "day_link": f"[[{day_rel}|查看明细]]",
                    }
                )

        # 2. 生成主月报（极简指挥官总览 + AI 复盘 + 每日概览 + 工作区/会话卡片）
        rendered_main = _render_main_report(
            report_id=report_id,
            version=version,
            generated_at=timestamp,
            window=window,
            timeline=timeline,
            cleaned_messages=cleaned_messages,
            days_data=days_data,
            sessions_data=sessions_data,
            task_events=task_events,
            coverage=coverage,
            summary=summary,
            project_ids=scope,
            ai_bundle=ai_bundle,
            tz=tz,
            tz_label=tz_label,
            max_content_chars=content_limit,
        )
        store.set_content(report_id, rendered_main)
        output_path = output_dir / f"{report_id}.md"
        _write_generated(output_path, rendered_main, expected_kind="timeline-report")
        store.mark_published(report_id, output_path)
        all_reports = store.list_reports()
        index_path = _write_index(output_dir, all_reports, tz=tz, tz_label=tz_label)

        # 3. 跨月聚合所有已发布报告的按日统计，同步更新 视图/活跃度.md（热力图 + 交互趋势图 + 全年统计表）
        merged_activity_rows, latest_monthly_id = _aggregate_all_activity_rows(
            output_dir,
            all_reports,
            current_rows=daily_activity_rows,
            fallback_report_id=report_id,
        )
        activity_target = generated_root / VIEW_DIR_NAME / "活跃度.md"
        activity_page = render_activity_page(
            generated_at=format_local_iso(timestamp, tz) or timestamp,
            display_timezone=tz_label,
            daily_rows=merged_activity_rows,
            latest_report_id=latest_monthly_id,
        )
        _write_generated(activity_target, activity_page, expected_kind="activity-view")
        activity_path = activity_target
    except (OSError, sqlite3.Error, TimelineReportError):
        raise
    finally:
        store.close()

    return TimelineReportResult(
        report_id=report_id,
        report_key=report_key,
        version=version,
        generated_at=timestamp,
        window=window,
        timeline=timeline,
        output_path=output_path,
        index_path=index_path,
        summary=summary,
        changed=True,
        day_paths=tuple(day_paths),
        activity_path=activity_path,
    )


def list_reports(timeline_database: Path | str) -> list[dict[str, Any]]:
    """列出已保存的时间线报告版本。"""

    store = TimelineReportStore(Path(timeline_database).expanduser().resolve(strict=False))
    try:
        store.open()
        return store.list_reports()
    finally:
        store.close()


def compare_reports(
    timeline_database: Path | str,
    left_report_id: str,
    right_report_id: str,
) -> dict[str, Any]:
    """比较两个已保存报告的摘要和正文差异。"""

    store = TimelineReportStore(Path(timeline_database).expanduser().resolve(strict=False))
    try:
        store.open()
        left = store.get_report(left_report_id)
        right = store.get_report(right_report_id)
    finally:
        store.close()
    diff = list(
        difflib.unified_diff(
            str(left["content"]).splitlines(),
            str(right["content"]).splitlines(),
            fromfile=left_report_id,
            tofile=right_report_id,
            lineterm="",
        )
    )
    return {
        "left": _public_report_row(left),
        "right": _public_report_row(right),
        "summary_changed": left["summary_json"] != right["summary_json"],
        "diff": diff,
    }


class TimelineReportStore:
    """保存报告版本、可重建的报告正文与 AI 增量摘要缓存。"""

    def __init__(self, database: Path) -> None:
        self.database = database
        self.connection: sqlite3.Connection | None = None

    def open(self) -> None:
        if self.connection is not None:
            return
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.database, timeout=30)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA busy_timeout = 5000")
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS timeline_reports (
                report_id TEXT PRIMARY KEY,
                report_key TEXT NOT NULL,
                version INTEGER NOT NULL,
                generated_at TEXT NOT NULL,
                period TEXT NOT NULL,
                label TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                timeline TEXT NOT NULL,
                summary_json TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                output_path TEXT,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(report_key, version)
            )
            """
        )
        self.connection.execute(
            "CREATE INDEX IF NOT EXISTS timeline_reports_key ON timeline_reports(report_key, version)"
        )
        ensure_ai_cache_schema(self.connection)
        self.connection.commit()

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def _db(self) -> sqlite3.Connection:
        if self.connection is None:
            raise RuntimeError("TimelineReportStore 尚未打开")
        return self.connection

    def begin(
        self,
        *,
        report_key: str,
        generated_at: str,
        window: ReportWindow,
        timeline: str,
        summary: Mapping[str, Any],
    ) -> tuple[str, int]:
        db = self._db()
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 AS next_version FROM timeline_reports WHERE report_key = ?",
            (report_key,),
        ).fetchone()
        version = int(row["next_version"])
        report_id = f"{window.period}-{window.label}-{timeline}-v{version}"
        now = _generated_at(None)
        db.execute(
            """
            INSERT INTO timeline_reports (
                report_id, report_key, version, generated_at, period, label, start_time, end_time,
                timeline, summary_json, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                report_id,
                report_key,
                version,
                generated_at,
                window.period,
                window.label,
                window.start,
                window.end,
                timeline,
                json.dumps(summary, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        db.commit()
        return report_id, version

    def set_content(self, report_id: str, content: str) -> None:
        db = self._db()
        db.execute("UPDATE timeline_reports SET content = ? WHERE report_id = ?", (content, report_id))
        db.commit()

    def mark_published(self, report_id: str, output_path: Path) -> None:
        db = self._db()
        db.execute(
            "UPDATE timeline_reports SET status = 'published', output_path = ? WHERE report_id = ?",
            (str(output_path), report_id),
        )
        db.commit()

    def list_reports(self) -> list[dict[str, Any]]:
        rows = self._db().execute(
            "SELECT * FROM timeline_reports ORDER BY created_at, report_id"
        ).fetchall()
        return [_public_report_row(dict(row)) for row in rows]

    def get_report(self, report_id: str) -> dict[str, Any]:
        row = self._db().execute(
            "SELECT * FROM timeline_reports WHERE report_id = ?", (report_id,)
        ).fetchone()
        if row is None:
            raise TimelineReportError(f"报告不存在: {report_id}")
        return dict(row)


def _read_evidence(
    database: Path,
    window: ReportWindow,
    timeline: str,
    project_ids: tuple[str, ...],
) -> tuple[list[TimelineMessage], list[str]]:
    selected = "event_time" if timeline == "event" else "message_time"
    selected_raw = f"{selected}_raw"
    selected_precision = f"{selected}_precision"
    gaps: list[str] = []
    connection = _open_read_only(database)
    try:
        tables = _table_names(connection)
        if not {"messages", "message_versions"}.issubset(tables):
            gaps.append("证据数据库缺少 messages 或 message_versions 表")
            return [], gaps
        conditions = [f"(m.{selected} IS NULL OR (m.{selected} >= ? AND m.{selected} < ?))"]
        values: list[Any] = [window.start, window.end]
        if project_ids:
            placeholders = ",".join("?" for _ in project_ids)
            conditions.append(f"m.workspace IN ({placeholders})")
            values.extend(project_ids)
        rows = connection.execute(
            f"""
            SELECT m.evidence_id, m.source, m.workspace, m.session_id, m.role,
                   m.event_time, m.message_time, m.{selected_raw} AS selected_time_raw,
                   m.{selected} AS selected_time, m.{selected_precision} AS selected_precision,
                   m.current_version, m.branch_id, v.content
            FROM messages AS m
            JOIN message_versions AS v
              ON v.evidence_id = m.evidence_id AND v.version = m.current_version
            WHERE {' AND '.join(conditions)}
            ORDER BY m.{selected} IS NULL, m.{selected}, m.evidence_id
            """,
            values,
        ).fetchall()
        return [
            TimelineMessage(
                evidence_id=str(row["evidence_id"]),
                source=str(row["source"]),
                workspace=str(row["workspace"]),
                session_id=str(row["session_id"]),
                role=str(row["role"]),
                content=str(row["content"]),
                selected_time=row["selected_time"],
                selected_time_raw=row["selected_time_raw"],
                selected_precision=row["selected_precision"],
                event_time=row["event_time"],
                message_time=row["message_time"],
                version=int(row["current_version"]),
                branch_id=row["branch_id"],
            )
            for row in rows
        ], gaps
    except sqlite3.Error as error:
        raise TimelineReportError(f"无法读取证据数据库 {database}: {error}") from error
    finally:
        connection.close()


def _read_task_events(
    database: Path,
    window: ReportWindow,
    project_ids: tuple[str, ...],
) -> tuple[list[TimelineTaskEvent], list[str]]:
    gaps: list[str] = []
    connection = _open_read_only(database)
    try:
        tables = _table_names(connection)
        if not {"tasks", "task_events"}.issubset(tables):
            gaps.append("任务数据库缺少 tasks 或 task_events 表")
            return [], gaps
        conditions = ["e.recorded_at >= ?", "e.recorded_at < ?"]
        values: list[Any] = [window.start, window.end]
        if project_ids:
            placeholders = ",".join("?" for _ in project_ids)
            conditions.append(f"t.project_id IN ({placeholders})")
            values.extend(project_ids)
        rows = connection.execute(
            f"""
            SELECT e.event_id, e.task_id, e.revision, e.event_type, e.recorded_at,
                   e.actor, e.reason, e.verification, e.evidence_refs_json,
                   e.after_json, t.project_id
            FROM task_events AS e
            JOIN tasks AS t ON t.task_id = e.task_id
            WHERE {' AND '.join(conditions)}
            ORDER BY e.recorded_at, e.task_id, e.revision, e.event_id
            """,
            values,
        ).fetchall()
        events: list[TimelineTaskEvent] = []
        for row in rows:
            try:
                refs = tuple(str(item) for item in json.loads(row["evidence_refs_json"]))
                after = dict(json.loads(row["after_json"]))
            except (TypeError, ValueError, json.JSONDecodeError) as error:
                raise TimelineReportError(f"任务事件数据损坏: {row['event_id']}") from error
            events.append(
                TimelineTaskEvent(
                    event_id=str(row["event_id"]),
                    task_id=str(row["task_id"]),
                    project_id=str(row["project_id"]),
                    revision=int(row["revision"]),
                    event_type=str(row["event_type"]),
                    recorded_at=str(row["recorded_at"]),
                    actor=str(row["actor"]),
                    reason=row["reason"],
                    verification=row["verification"],
                    evidence_refs=refs,
                    after=after,
                )
            )
        return events, gaps
    except sqlite3.Error as error:
        raise TimelineReportError(f"无法读取任务数据库 {database}: {error}") from error
    finally:
        connection.close()


def _dedup_and_clean_messages(
    messages: list[TimelineMessage],
    *,
    tz: tzinfo,
    max_content_chars: int | None,
) -> tuple[list[CleanedMessage], int, dict[str, int]]:
    """视图层清洗协议包裹，并合并同会话、同角色、同正文且时间差 <= 2s 的重复记录。"""

    cleaned_list: list[CleanedMessage] = []
    cleaning_counts: Counter[str] = Counter()
    merged_duplicates = 0
    last_by_session_role: dict[tuple[str, str, str], tuple[int, datetime | None, str]] = {}

    for message in messages:
        cleaned_text, tags = clean_message_text(message.content)
        for tag in tags:
            cleaning_counts[tag] += 1
        preview, _, truncated = compact_preview(message.content, max_chars=max_content_chars)
        parsed_ts = parse_iso_datetime(message.selected_time_raw or message.selected_time)
        norm_key = re.sub(r"\s+", " ", cleaned_text).strip()
        dedup_bucket = (message.source, message.session_id, message.role)

        # 检查是否与同一会话同角色刚出现过的消息在 2 秒内完全重复（治理 Codex 1ms 双写存量数据）
        prev_info = last_by_session_role.get(dedup_bucket)
        if prev_info is not None:
            prev_idx, prev_ts, prev_norm = prev_info
            if prev_norm == norm_key and prev_ts is not None and parsed_ts is not None:
                if abs((parsed_ts - prev_ts).total_seconds()) <= 2.0:
                    existing = cleaned_list[prev_idx]
                    cleaned_list[prev_idx] = CleanedMessage(
                        raw=existing.raw,
                        cleaned_text=existing.cleaned_text,
                        preview=existing.preview,
                        truncated=existing.truncated,
                        cleaning_tags=existing.cleaning_tags,
                        local_date=existing.local_date,
                        local_clock=existing.local_clock,
                        local_hhmm=existing.local_hhmm,
                        session_key=existing.session_key,
                        workspace_label=existing.workspace_label,
                        merged_evidence_ids=(*existing.merged_evidence_ids, message.evidence_id),
                    )
                    merged_duplicates += 1
                    continue

        local_date = format_local_date(
            message.selected_time,
            message.selected_time_raw,
            tz,
            precision=message.selected_precision,
        )
        local_clock = format_local_clock(
            message.selected_time,
            message.selected_time_raw,
            tz,
            precision=message.selected_precision,
        )
        local_hhmm = format_local_hhmm(
            message.selected_time,
            message.selected_time_raw,
            tz,
            precision=message.selected_precision,
        )
        ws_label = _short_workspace(message.workspace)
        session_key = hashlib.sha256(
            f"{message.source}|{message.workspace}|{message.session_id}".encode("utf-8")
        ).hexdigest()[:12]

        item = CleanedMessage(
            raw=message,
            cleaned_text=cleaned_text,
            preview=preview,
            truncated=truncated,
            cleaning_tags=tuple(tags),
            local_date=local_date,
            local_clock=local_clock,
            local_hhmm=local_hhmm,
            session_key=session_key,
            workspace_label=ws_label,
        )
        idx = len(cleaned_list)
        cleaned_list.append(item)
        last_by_session_role[dedup_bucket] = (idx, parsed_ts, norm_key)

    return cleaned_list, merged_duplicates, dict(sorted(cleaning_counts.items()))


def _short_workspace(workspace: str) -> str:
    text = workspace.strip()
    if not text:
        return "未指定工作区"
    normalized = text.replace("\\", "/").rstrip("/")
    parts = [p for p in normalized.split("/") if p]
    if len(parts) >= 2:
        return f"{parts[-2]}/{parts[-1]}"
    return parts[-1] if parts else text


def _aggregate_sessions(messages: list[CleanedMessage]) -> list[dict[str, Any]]:
    grouped: dict[str, list[CleanedMessage]] = defaultdict(list)
    for item in messages:
        grouped[item.session_key].append(item)

    sessions: list[dict[str, Any]] = []
    for session_key, items in grouped.items():
        first = items[0]
        last = items[-1]
        user_msgs = [m for m in items if m.raw.role == "user" and m.cleaned_text]
        assistant_msgs = [m for m in items if m.raw.role == "assistant" and m.cleaned_text]
        first_user = user_msgs[0].cleaned_text if user_msgs else items[0].cleaned_text
        last_assistant = assistant_msgs[-1].cleaned_text if assistant_msgs else ""
        dates = sorted({m.local_date for m in items})
        sample_eids = [m.raw.evidence_id for m in items[:3]]
        if items[-1].raw.evidence_id not in sample_eids:
            sample_eids.append(items[-1].raw.evidence_id)
        is_subagent = any((m.raw.branch_id or "").startswith("subagent:") for m in items)
        is_internal_audit = (
            is_subagent
            or first_user.lstrip().startswith(
                "The following is the Codex agent history whose request action you are assessing"
            )
            or (
                first.cleaned_text.lstrip().startswith("[运行约束]")
                and len(items) <= 4
            )
        )
        sessions.append(
            {
                "session_key": session_key,
                "session_id": first.raw.session_id,
                "source": first.raw.source,
                "workspace": first.raw.workspace,
                "workspace_label": first.workspace_label,
                "message_count": len(items),
                "user_count": len(user_msgs),
                "assistant_count": len(assistant_msgs),
                "first_local_date": first.local_date,
                "last_local_date": last.local_date,
                "first_local_clock": first.local_clock,
                "last_local_clock": last.local_clock,
                "dates": dates,
                "first_user_snippet": first_user[:220],
                "first_snippet": first.preview,
                "last_assistant_snippet": last_assistant[:220],
                "sample_evidence_ids": sample_eids,
                "is_internal_audit": is_internal_audit,
                "items": items,
            }
        )
    sessions.sort(key=lambda s: (s["first_local_date"] == "未知时间", s["first_local_clock"], s["session_key"]))
    return sessions


def _group_by_day(messages: list[CleanedMessage]) -> dict[str, list[CleanedMessage]]:
    grouped: dict[str, list[CleanedMessage]] = defaultdict(list)
    for item in messages:
        grouped[item.local_date].append(item)
    ordered_keys = sorted(grouped.keys(), key=lambda d: (d == "未知时间", d))
    return {k: grouped[k] for k in ordered_keys}


def _build_summary(
    cleaned_messages: list[CleanedMessage],
    task_events: list[TimelineTaskEvent],
    coverage: CoverageReport,
    gaps: list[str],
    *,
    raw_count: int,
    merged_duplicates: int,
    cleaning_counts: Mapping[str, int],
    session_count: int,
    active_days: int,
    display_timezone: str,
) -> dict[str, Any]:
    sources = Counter(item.raw.source for item in cleaned_messages)
    roles = Counter(item.raw.role for item in cleaned_messages)
    return {
        "evidence_count": len(cleaned_messages),
        "raw_evidence_count": raw_count,
        "merged_duplicates": merged_duplicates,
        "cleaning_counts": dict(cleaning_counts),
        "session_count": session_count,
        "active_days": active_days,
        "display_timezone": display_timezone,
        "unknown_time_count": sum(item.raw.selected_time is None for item in cleaned_messages),
        "source_counts": dict(sorted(sources.items())),
        "role_counts": dict(sorted(roles.items())),
        "task_event_count": len(task_events),
        "task_count": len({event.task_id for event in task_events}),
        "coverage_counts": coverage.to_dict()["counts"],
        "data_gaps": list(dict.fromkeys(gaps)),
    }


def _render_main_report(
    *,
    report_id: str,
    version: int,
    generated_at: str,
    window: ReportWindow,
    timeline: str,
    cleaned_messages: list[CleanedMessage],
    days_data: dict[str, list[CleanedMessage]],
    sessions_data: list[dict[str, Any]],
    task_events: list[TimelineTaskEvent],
    coverage: CoverageReport,
    summary: dict[str, Any],
    project_ids: tuple[str, ...],
    ai_bundle: AISummaryBundle,
    tz: tzinfo,
    tz_label: str,
    max_content_chars: int | None,
) -> str:
    timeline_label = "事件时间" if timeline == "event" else "消息时间"
    local_gen = format_local_iso(generated_at, tz) or generated_at
    frontmatter = {
        "cssclasses": ["continuum-linear", "table-100"],
        "continuum_kind": "timeline-report",
        "continuum_schema": 3,
        "continuum_generated": True,
        "report_id": report_id,
        "report_version": version,
        "period": window.label,
        "timeline": timeline,
        "message_count": summary["evidence_count"],
        "raw_evidence_count": summary["raw_evidence_count"],
        "merged_duplicates": summary["merged_duplicates"],
        "session_count": summary["session_count"],
        "active_days": summary["active_days"],
        "task_event_count": summary["task_event_count"],
        "unknown_time_count": summary["unknown_time_count"],
        "ai_summary_mode": ai_bundle.mode,
        "display_timezone": tz_label,
        "generated_at": generated_at,
        "local_generated_at": local_gen,
    }

    ai_heading = (
        f"✨ AI 本月复盘（非原始证据 · 模型 `{ai_bundle.model}` · {ai_bundle.mode}）"
        if ai_bundle.mode.startswith("ai_")
        else "📌 本月确定性概览（离线模式 · 非 AI 推测）"
    )
    lines = [
        f"# 🗓️ 时间线月报：{escape_markdown_text(window.label)}",
        "",
        f"> [!ai] {ai_heading}",
        f"> {escape_markdown_text(ai_bundle.overview)}",
    ]
    if ai_bundle.highlights:
        lines.append(">")
        for hl in ai_bundle.highlights:
            eids = hl.get("evidence_ids") or []
            eid_note = f"（证据：`{'`, `'.join(eids)}`）" if eids else "（`unverified`）"
            lines.append(
                f"> - **{escape_markdown_text(str(hl.get('title', '要点')))}**："
                f"{escape_markdown_text(str(hl.get('summary', '')))}{eid_note}"
            )
    if ai_bundle.fallback_reason:
        lines.append(f"> - *说明：{escape_markdown_text(ai_bundle.fallback_reason)}*")

    lines.extend(
        [
            "",
            "> [!metrics]",
            "> | 指标 | 数值 | 说明 |",
            "> | --- | ---: | --- |",
            f"> | 💬 有效消息 | {summary['evidence_count']:,} | 已去重 {summary['merged_duplicates']} 条 |",
            f"> | 📅 活跃天数 | {summary['active_days']} | 本地时区 {tz_label} |",
            f"> | 🧵 会话总数 | {summary['session_count']} | 按工作区聚合 |",
            f"> | ✅ 任务事件 | {summary['task_event_count']} | 涉及 {summary['task_count']} 个任务 |",
            "",
            "> [!nav]",
            f"> [[00 首页|🧭 指挥中心]] [[{REPORT_DIR_NAME}/{TIMELINE_DIR_NAME}/00 索引|📚 报告索引]] [[{VIEW_DIR_NAME}/活跃度|🔥 活跃热力图]] [[{VIEW_DIR_NAME}/时间线.base|📊 时间线表]]",
            "",
        ]
    )

    if summary["source_counts"]:
        src_labels = ", ".join(f'"{escape_markdown_text(k)}"' for k in summary["source_counts"].keys())
        src_values = ", ".join(str(v) for v in summary["source_counts"].values())
        lines.extend(
            [
                "## 📊 AI 来源分布",
                "",
                "```chart",
                "type: doughnut",
                f"labels: [{src_labels}]",
                "series:",
                "  - title: 有效消息数",
                f"    data: [{src_values}]",
                "width: 52%",
                "legendPosition: right",
                "```",
                "",
            ]
        )

    lines.extend(
        [
            "## 📅 每日概览（点击日期下钻轻量化明细页）",
            "",
        ]
    )

    if not days_data:
        lines.append("- 本期无记录")
    else:
        lines.extend(
            [
                "| 本地日期 | 有效消息 | 会话数 | 主要来源 | 当日主题预览 |",
                "| --- | ---: | ---: | --- | --- |",
            ]
        )
        internal_session_keys = {str(s["session_key"]) for s in sessions_data if s.get("is_internal_audit")}
        for day_label, day_msgs in days_data.items():
            day_stem = _safe_day_filename(day_label)
            day_rel = f"{REPORT_DIR_NAME}/{TIMELINE_DIR_NAME}/{report_id}/{DAY_DIR_NAME}/{day_stem}"
            day_sess_keys = list(dict.fromkeys(m.session_key for m in day_msgs))
            visible_day_keys = [sk for sk in day_sess_keys if sk not in internal_session_keys] or day_sess_keys
            top_src = "、".join(
                f"{s}({c})" for s, c in Counter(m.raw.source for m in day_msgs).most_common(2)
            )
            topic_titles = [
                ai_bundle.session_titles.get(sk) or next((m.preview[:36] for m in day_msgs if m.session_key == sk), "")
                for sk in visible_day_keys[:2]
            ]
            topic_text = escape_markdown_text("；".join(t for t in topic_titles if t)) or "—"
            lines.append(
                f"| [[{day_rel}\\|{escape_markdown_text(day_label)}]] | {len(day_msgs)} | {len(day_sess_keys)} | "
                f"{escape_markdown_text(top_src)} | {topic_text} |"
            )

    visible_sessions = [s for s in sessions_data if not s.get("is_internal_audit")]
    internal_sessions = [s for s in sessions_data if s.get("is_internal_audit")]

    lines.extend(["", "## 🗂️ 按工作区与会话聚合", ""])
    if not visible_sessions:
        lines.append("- 无")
    else:
        by_workspace: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for sess in visible_sessions:
            by_workspace[str(sess["workspace_label"])].append(sess)
        ordered_ws = sorted(
            by_workspace.items(),
            key=lambda kv: (-sum(int(s["message_count"]) for s in kv[1]), kv[0]),
        )
        for ws_label, ws_sessions in ordered_ws:
            ws_total = sum(int(s["message_count"]) for s in ws_sessions)
            lines.append(f"### {escape_markdown_text(ws_label)}（{len(ws_sessions)} 个会话 · {ws_total} 条）")
            lines.append("")
            for sess in ws_sessions:
                skey = str(sess["session_key"])
                title = ai_bundle.session_titles.get(skey) or str(sess["first_snippet"])[:48]
                day_stem = _safe_day_filename(str(sess["first_local_date"]))
                day_rel = f"{REPORT_DIR_NAME}/{TIMELINE_DIR_NAME}/{report_id}/{DAY_DIR_NAME}/{day_stem}"
                eids = list(sess["sample_evidence_ids"])
                time_span = (
                    f"{sess['first_local_clock']} ~ {sess['last_local_clock']}"
                    if sess["first_local_clock"] != sess["last_local_clock"]
                    else str(sess["first_local_clock"])
                )
                lines.append(
                    f"> [!active]- **{escape_markdown_text(title)}** · `{escape_markdown_text(str(sess['source']))}` · "
                    f"{sess['message_count']} 条 · {escape_markdown_text(time_span)}"
                )
                lines.append(
                    f"> - **下钻明细**：[[{day_rel}#会话-{skey}|{escape_markdown_text(str(sess['first_local_date']))} 完整会话流]]"
                )
                if len(cleaned_messages) <= 30:
                    # 轻量报告直接内联展示每条摘要，既清爽又便于直接全文检索
                    for item in sess["items"]:
                        role_cn = "用户" if item.raw.role == "user" else "AI"
                        lines.append(
                            f"> - `[{item.local_hhmm}]` **{role_cn}**：{item.preview} "
                            f"（evidence_id：`{escape_markdown_text(item.raw.evidence_id)}`）"
                        )
                else:
                    first_preview = compact_preview(str(sess["first_user_snippet"]), max_chars=160)[0]
                    lines.append(f"> - **起手问题**：{first_preview}")
                    if sess["last_assistant_snippet"]:
                        last_preview = compact_preview(str(sess["last_assistant_snippet"]), max_chars=160)[0]
                        lines.append(f"> - **收尾进展**：{last_preview}")
                    lines.append(
                        f"> - **回查锚点**：evidence_id：`{'`, `'.join(escape_markdown_text(e) for e in eids)}` · "
                        f"session_id：`{escape_markdown_text(str(sess['session_id']))}`"
                    )
                lines.append("")

    if internal_sessions:
        lines.append(f"> [!info]- 内部自动审批与子代理会话（已折叠，共 {len(internal_sessions)} 个）")
        for sess in internal_sessions[:40]:
            skey = str(sess["session_key"])
            day_stem = _safe_day_filename(str(sess["first_local_date"]))
            day_rel = f"{REPORT_DIR_NAME}/{TIMELINE_DIR_NAME}/{report_id}/{DAY_DIR_NAME}/{day_stem}"
            lines.append(
                f"> - [[{day_rel}#会话-{skey}|{escape_markdown_text(str(sess['first_local_clock']))}]] · "
                f"`{escape_markdown_text(str(sess['workspace_label']))}` · {sess['message_count']} 条 · "
                f"session_id：`{escape_markdown_text(str(sess['session_id']))}`"
            )
        if len(internal_sessions) > 40:
            lines.append(f"> - …其余 {len(internal_sessions) - 40} 个辅助会话可在对应按日明细页中回查")
        lines.append("")

    lines.extend(["## 任务变更", ""])
    if not task_events:
        lines.append("- 无")
    else:
        for event in task_events:
            local_ev_time = format_local_clock(event.recorded_at, event.recorded_at, tz)
            task_link = f"[[任务/{event.project_id}/{event.task_id}|{escape_markdown_text(event.task_id)}]]"
            proj_link = f"[[项目/{event.project_id}|{escape_markdown_text(event.project_id)}]]"
            details = [
                f"{task_link}（{proj_link}）",
                f"v{event.revision} · `{escape_markdown_text(event.event_type)}` · `{escape_markdown_text(event.actor)}`",
            ]
            if event.reason:
                details.append(f"原因：{escape_markdown_text(event.reason)}")
            if event.verification:
                details.append(f"验证：{escape_markdown_text(event.verification)}")
            if event.evidence_refs:
                details.append("证据：" + "、".join(f"`{escape_markdown_text(item)}`" for item in event.evidence_refs))
            lines.append(f"- **{local_ev_time}** · " + " · ".join(details) + f"（event_id：`{escape_markdown_text(event.event_id)}`）")

    lines.extend(["", "## 未知时间与数据缺口", ""])
    unknown = [item for item in cleaned_messages if item.raw.selected_time is None]
    if unknown:
        unknown_rel = f"{REPORT_DIR_NAME}/{TIMELINE_DIR_NAME}/{report_id}/{DAY_DIR_NAME}/{_safe_day_filename('未知时间')}"
        lines.append(
            f"本期有 **{len(unknown)} 条**证据在所选时间轴上缺少可排序时间，已集中归档至 [[{unknown_rel}|未知时间明细页]] 供人工补录："
        )
        for item in unknown[:15]:
            lines.append(
                f"- evidence_id：`{escape_markdown_text(item.raw.evidence_id)}`（{escape_markdown_text(item.raw.source)}），"
                f"原始时间：{escape_markdown_text(item.raw.selected_time_raw or '未提供')}"
            )
        if len(unknown) > 15:
            lines.append(f"- …其余 {len(unknown) - 15} 条请点击上方未知时间明细页查看")
    else:
        lines.append("- 未发现未知时间证据")
    if summary["data_gaps"]:
        lines.extend(["", "数据缺口："])
        lines.extend(f"- {escape_markdown_text(item)}" for item in summary["data_gaps"])

    # 折叠区：来源统计、覆盖矩阵、结论分类与技术元数据
    lines.extend(["", "> [!info]- 来源统计、覆盖摘要、结论分类与技术元数据（折叠）"])
    lines.append(
        f"> - **report_id**：`{escape_markdown_text(report_id)}` · 版本：v{version} · 时间轴：{timeline_label}（`{timeline}`）"
    )
    lines.append(
        f"> - **范围**：`{window.start}`（含）至 `{window.end}`（不含） · 项目：{', '.join(escape_markdown_text(i) for i in project_ids) if project_ids else '全部项目'}"
    )
    lines.append(
        f"> - **数据治理**：原始 {summary['raw_evidence_count']} 条 → 去重合并 {summary['merged_duplicates']} 条 → 展示 {summary['evidence_count']} 条；"
        f"协议清洗统计：{json.dumps(summary['cleaning_counts'], ensure_ascii=False)}"
    )
    if summary["source_counts"]:
        src_line = " · ".join(f"{escape_markdown_text(k)}={v}" for k, v in summary["source_counts"].items())
        role_line = " · ".join(f"{escape_markdown_text(k)}={v}" for k, v in summary["role_counts"].items())
        lines.append(f"> - **来源分布**：{src_line}")
        lines.append(f"> - **角色分布**：{role_line}")
    lines.append(">")
    lines.append("> ### 结论分类")
    lines.append(
        f"> - **证据**：本版本记录了 {summary['evidence_count']} 条去重后有效证据和 {summary['task_event_count']} 条任务事件，全部保留可回查的 evidence_id 与任务事件 ID。"
    )
    lines.append(
        "> - **推测**：顶部 AI 复盘区仅作人类阅读提炼且已与确定性事实严格分区，不替代原始证据，不自动写回任务或记忆库。"
    )
    lines.append(
        f"> - **数据缺口**：未知时间证据 {summary['unknown_time_count']} 条；来源覆盖：covered={summary['coverage_counts'].get('covered', 0)} / partial={summary['coverage_counts'].get('partial', 0)} / unavailable={summary['coverage_counts'].get('unavailable', 0)}。"
    )
    lines.append(">")
    lines.append("> | 来源 | 状态 | 证据 |")
    lines.append("> | --- | --- | --- |")
    for entry in coverage.entries:
        lines.append(
            f"> | {escape_markdown_text(entry.source)} | {escape_markdown_text(entry.status.value)} | {escape_markdown_text(entry.evidence)} |"
        )
    lines.append("")

    return wrap_v2_markdown("timeline-report", frontmatter, "\n".join(lines).rstrip() + "\n")


def _render_day_page(
    *,
    report_id: str,
    period_label: str,
    day_label: str,
    messages: list[CleanedMessage],
    ai_bundle: AISummaryBundle,
    generated_at: str,
    tz: tzinfo,
    tz_label: str,
    max_content_chars: int | None,
    top_sources: str = "",
) -> str:
    """渲染单日轻量化明细子页（按会话分组、纯净阅读流 + 暗色 evidence_id 锚点）。"""

    sessions_order: list[str] = []
    by_session: dict[str, list[CleanedMessage]] = defaultdict(list)
    for item in messages:
        if item.session_key not in by_session:
            sessions_order.append(item.session_key)
        by_session[item.session_key].append(item)

    frontmatter = {
        "cssclasses": ["continuum-linear", "continuum-day"],
        "continuum_kind": "timeline-day",
        "continuum_schema": 3,
        "continuum_generated": True,
        "report_id": report_id,
        "period": period_label,
        "local_date": day_label,
        "message_count": len(messages),
        "session_count": len(sessions_order),
        "top_sources": top_sources,
        "display_timezone": tz_label,
        "generated_at": generated_at,
    }

    main_rel = f"{REPORT_DIR_NAME}/{TIMELINE_DIR_NAME}/{report_id}"
    lines = [
        f"# 📅 {escape_markdown_text(day_label)} · 对话明细",
        "",
        "> [!nav]",
        f"> [[{main_rel}|🗓️ 返回 {escape_markdown_text(period_label)} 月报]] [[00 首页|🧭 指挥中心]] [[{VIEW_DIR_NAME}/活跃度|🔥 活跃热力图]]",
        "",
        f"> [!info] 当日共 **{len(messages)} 条**去重后消息，分布于 **{len(sessions_order)} 个**会话（时区：`{tz_label}`"
        + (f"，单条预览上限 {max_content_chars} 字" if max_content_chars else "，完整正文")
        + "）。",
        "",
    ]

    for session_key in sessions_order:
        items = by_session[session_key]
        first = items[0]
        last = items[-1]
        ai_title = ai_bundle.session_titles.get(session_key) or first.workspace_label
        time_span = f"{first.local_hhmm}–{last.local_hhmm}" if first.local_hhmm != last.local_hhmm else first.local_hhmm
        lines.extend(
            [
                f"### 会话-{session_key}",
                "",
                f"**{escape_markdown_text(ai_title)}** · `{escape_markdown_text(first.raw.source)}` · `{escape_markdown_text(first.workspace_label)}` · {time_span} · {len(items)} 条",
                "",
            ]
        )
        for item in items:
            role_tag = "👤 #ct/user" if item.raw.role == "user" else "🤖 #ct/ai"
            dup_note = f" · 合并重复 {len(item.merged_evidence_ids)} 条" if item.merged_evidence_ids else ""
            lines.append(
                f"- `[{item.local_hhmm}]` {role_tag} {item.preview}"
            )
            lines.append(
                f"  - *evidence_id：`{escape_markdown_text(item.raw.evidence_id)}`{dup_note}*"
            )
        lines.extend(
            [
                "",
                f"> [!info]- 会话技术信息（session_id：`{escape_markdown_text(first.raw.session_id)}`）",
                f"> - workspace：`{escape_markdown_text(first.raw.workspace or '未指定')}`",
                f"> - 起止时间：{first.local_clock} ~ {last.local_clock}",
                "",
            ]
        )

    return wrap_v2_markdown("timeline-day", frontmatter, "\n".join(lines).rstrip() + "\n")


def _safe_day_filename(day_label: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", day_label).strip()
    return cleaned or "未知时间"


def _parse_simple_frontmatter(path: Path) -> dict[str, str]:
    """轻量解析生成页面顶部 YAML Frontmatter 的单行标量字段。"""

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    if not raw.startswith("---\n"):
        return {}
    closing = raw.find("\n---\n", 4)
    if closing == -1:
        return {}
    result: dict[str, str] = {}
    for line in raw[4:closing].splitlines():
        if not line or line.startswith((" ", "\t", "-")):
            continue
        key, sep, val = line.partition(":")
        if not sep:
            continue
        cleaned = val.strip()
        if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
            try:
                cleaned = str(json.loads(cleaned))
            except json.JSONDecodeError:
                cleaned = cleaned[1:-1]
        result[key.strip()] = cleaned
    return result


def _aggregate_all_activity_rows(
    output_dir: Path,
    reports: list[dict[str, Any]],
    *,
    current_rows: list[dict[str, object]],
    fallback_report_id: str,
) -> tuple[list[dict[str, object]], str]:
    """聚合时间线目录下所有已发布报告的按日活跃度，保证热力图与趋势图展示全年全貌。"""

    latest_by_key: dict[str, dict[str, Any]] = {}
    for rep in reports:
        if str(rep.get("status", "")) != "published":
            continue
        key = str(rep.get("report_key", ""))
        prev = latest_by_key.get(key)
        if prev is None or int(rep.get("version", 0)) >= int(prev.get("version", 0)):
            latest_by_key[key] = rep

    # 优先读取月报（按周期升序），再由本次运行结果覆盖对应日期
    selected_reports = sorted(
        latest_by_key.values(),
        key=lambda r: (str(r.get("period", "")) != "monthly", str(r.get("label", "")), int(r.get("version", 0))),
    )
    by_date: dict[str, dict[str, object]] = {}
    for rep in selected_reports:
        rep_id = str(rep.get("report_id", ""))
        day_dir = output_dir / rep_id / DAY_DIR_NAME
        if not day_dir.is_dir():
            continue
        for md_file in sorted(day_dir.glob("*.md")):
            fm = _parse_simple_frontmatter(md_file)
            if fm.get("continuum_kind") != "timeline-day":
                continue
            local_date = fm.get("local_date", "")
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", local_date):
                continue
            try:
                msg_count = int(fm.get("message_count", "0"))
                sess_count = int(fm.get("session_count", "0"))
            except ValueError:
                continue
            top_sources = fm.get("top_sources", "")
            day_rel = f"{REPORT_DIR_NAME}/{TIMELINE_DIR_NAME}/{rep_id}/{DAY_DIR_NAME}/{md_file.stem}"
            # 如果同一天已被月报覆盖且当前是年报，保留月报链接
            if local_date in by_date and str(rep.get("period", "")) != "monthly":
                continue
            by_date[local_date] = {
                "local_date": local_date,
                "message_count": msg_count,
                "session_count": sess_count,
                "top_sources": top_sources or "—",
                "day_link": f"[[{day_rel}|查看明细]]",
            }

    for row in current_rows:
        local_date = str(row.get("local_date", ""))
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", local_date):
            by_date[local_date] = dict(row)

    merged = [by_date[d] for d in sorted(by_date)]

    monthly_candidates = [
        rep for rep in latest_by_key.values() if str(rep.get("period", "")) == "monthly"
    ]
    if monthly_candidates:
        latest_monthly = max(
            monthly_candidates,
            key=lambda r: (str(r.get("label", "")), int(r.get("version", 0)), str(r.get("generated_at", ""))),
        )
        latest_id = str(latest_monthly["report_id"])
    else:
        latest_id = fallback_report_id
    return merged, latest_id


def _write_index(
    directory: Path,
    reports: list[dict[str, Any]],
    *,
    tz: tzinfo,
    tz_label: str,
) -> Path:
    frontmatter = {
        "cssclasses": ["continuum-linear", "table-100"],
        "continuum_kind": "timeline-index",
        "continuum_schema": 3,
        "continuum_generated": True,
        "report_count": len(reports),
        "display_timezone": tz_label,
    }
    ordered_reports = sorted(
        reports,
        key=lambda r: (
            str(r.get("label", "")),
            int(r.get("version", 0)),
            str(r.get("generated_at", "")),
            str(r.get("report_id", "")),
        ),
        reverse=True,
    )
    lines = [
        "# 📚 时间线报告索引",
        "",
        "> [!nav]",
        f"> [[00 首页|🧭 指挥中心]] [[{VIEW_DIR_NAME}/时间线.base|📊 时间线动态表]] [[{VIEW_DIR_NAME}/活跃度|🔥 活跃热力图]]",
        "",
        "| 报告 | 周期 | 有效消息 | 活跃天数 | 版本 | 生成时间（本地） | 状态 |",
        "| --- | --- | ---: | ---: | ---: | --- | --- |",
    ]
    for report in ordered_reports:
        filename = Path(str(report.get("output_path") or f"{report['report_id']}.md")).name
        local_gen = format_local_clock(str(report["generated_at"]), str(report["generated_at"]), tz)
        raw_status = str(report["status"])
        status_cell = "#ct/completed `published`" if raw_status == "published" else escape_markdown_text(raw_status)
        try:
            summary_obj = json.loads(str(report.get("summary_json") or "{}"))
        except json.JSONDecodeError:
            summary_obj = {}
        ev_count = int(summary_obj.get("evidence_count", 0)) if isinstance(summary_obj, dict) else 0
        act_days = int(summary_obj.get("active_days", 0)) if isinstance(summary_obj, dict) else 0
        lines.append(
            f"| [[{filename[:-3]}\\|{escape_markdown_text(str(report['report_id']))}]] | "
            f"{escape_markdown_text(str(report.get('label', '')))} | {ev_count:,} | {act_days} | "
            f"v{report['version']} | {escape_markdown_text(local_gen)} | {status_cell} |"
        )
    if not ordered_reports:
        lines.append("| 无 |  |  |  |  |  |  |")
    body = "\n".join(lines).rstrip() + "\n"
    path = directory / "00 索引.md"
    _write_generated(path, wrap_v2_markdown("timeline-index", frontmatter, body), expected_kind="timeline-index")
    return path


def _write_generated(path: Path, content: str, *, expected_kind: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        previous = path.read_bytes()
        detected = detect_generated_kind(previous)
        if detected != expected_kind:
            raise TimelineReportError(f"拒绝覆盖非 Continuum 生成的报告文件: {path}")
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    except Exception:
        temporary_path.unlink(missing_ok=True)
        raise


def _open_read_only(path: Path) -> sqlite3.Connection:
    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        return connection
    except sqlite3.Error as error:
        raise TimelineReportError(f"无法打开数据库 {path}: {error}") from error


def _table_names(connection: sqlite3.Connection) -> set[str]:
    return {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _existing_file(value: Path | str, label: str) -> Path:
    path = Path(value).expanduser().resolve(strict=False)
    if not path.exists():
        raise TimelineReportError(f"{label}不存在: {path}")
    if not path.is_file():
        raise TimelineReportError(f"{label}路径不是文件: {path}")
    return path


def _normalize_boundary(value: str, field: str) -> str:
    text = value.strip()
    if not text:
        raise TimelineReportError(f"{field} 不能为空")
    if len(text) == 10:
        text += "T00:00:00+00:00"
    elif text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise TimelineReportError(f"{field} 必须是 ISO 8601 时间") from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def _generated_at(value: str | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")
    return _normalize_boundary(value, "generated_at")


def _public_report_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "report_id": row["report_id"],
        "report_key": row["report_key"],
        "version": int(row["version"]),
        "generated_at": row["generated_at"],
        "period": row["period"],
        "label": row["label"],
        "start_time": row["start_time"],
        "end_time": row["end_time"],
        "timeline": row["timeline"],
        "summary_json": row["summary_json"],
        "output_path": row["output_path"],
        "status": row["status"],
    }
