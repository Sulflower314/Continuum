"""生成可回查证据和任务事件的个人时间线报告。"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..sessions.coverage import CoverageReport, default_coverage_report


REPORT_MARKER = re.compile(rb"^<!-- continuum:timeline-report:v1 sha256=([0-9a-f]{64}) -->$")
INDEX_MARKER = re.compile(rb"^<!-- continuum:timeline-index:v1 sha256=([0-9a-f]{64}) -->$")
REPORT_DIR_NAME = "报告"
TIMELINE_DIR_NAME = "时间线"
TIMELINE_DATABASE_VERSION = 1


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
) -> TimelineReportResult:
    """读取证据和任务快照，保存并生成一个版本化时间线报告。"""

    if timeline not in {"event", "message"}:
        raise TimelineReportError("timeline 必须是 event 或 message")
    evidence_path = _existing_file(evidence_database, "证据数据库")
    task_path = _existing_file(task_database, "任务数据库")
    timeline_path = Path(timeline_database).expanduser().resolve(strict=False)
    generated_root = Path(generated_dir).expanduser().resolve(strict=False)
    scope = tuple(sorted({str(item) for item in project_ids if str(item)}))
    messages, evidence_gaps = _read_evidence(evidence_path, window, timeline, scope)
    task_events, task_gaps = _read_task_events(task_path, window, scope)
    coverage = default_coverage_report()
    timestamp = _generated_at(generated_at)
    summary = _build_summary(messages, task_events, coverage, evidence_gaps + task_gaps)
    report_key = f"{window.period}:{window.label}:{timeline}"

    store = TimelineReportStore(timeline_path)
    try:
        store.open()
        report_id, version = store.begin(
            report_key=report_key,
            generated_at=timestamp,
            window=window,
            timeline=timeline,
            summary=summary,
        )
        body = _render_report(
            report_id,
            version,
            timestamp,
            window,
            timeline,
            messages,
            task_events,
            coverage,
            summary,
            scope,
        )
        store.set_content(report_id, body)
        output_dir = generated_root / REPORT_DIR_NAME / TIMELINE_DIR_NAME
        output_path = output_dir / f"{report_id}.md"
        _write_generated(output_path, _wrap_generated("timeline-report", body), REPORT_MARKER)
        store.mark_published(report_id, output_path)
        index_path = _write_index(output_dir, store.list_reports())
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
    """保存报告版本和可重建的报告正文。"""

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
                   m.current_version, v.content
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


def _build_summary(
    messages: list[TimelineMessage],
    task_events: list[TimelineTaskEvent],
    coverage: CoverageReport,
    gaps: list[str],
) -> dict[str, Any]:
    sources = Counter(message.source for message in messages)
    roles = Counter(message.role for message in messages)
    return {
        "evidence_count": len(messages),
        "unknown_time_count": sum(message.selected_time is None for message in messages),
        "source_counts": dict(sorted(sources.items())),
        "role_counts": dict(sorted(roles.items())),
        "task_event_count": len(task_events),
        "task_count": len({event.task_id for event in task_events}),
        "coverage_counts": coverage.to_dict()["counts"],
        "data_gaps": list(dict.fromkeys(gaps)),
    }


def _render_report(
    report_id: str,
    version: int,
    generated_at: str,
    window: ReportWindow,
    timeline: str,
    messages: list[TimelineMessage],
    task_events: list[TimelineTaskEvent],
    coverage: CoverageReport,
    summary: dict[str, Any],
    project_ids: tuple[str, ...],
) -> str:
    timeline_label = "事件时间" if timeline == "event" else "消息时间"
    lines = [
        f"# 时间线报告：{_escape(window.label)}",
        "",
        "> 本页由 Continuum 根据生成时可用的证据和任务事件自动生成，历史版本保存在报告库中。",
        "",
        f"- report_id：{_escape(report_id)}",
        f"- report_version：{version}",
        f"- 生成时间：{generated_at}",
        f"- 时间轴：{timeline_label}（{timeline}）",
        f"- 日期范围：{window.start}（含）至 {window.end}（不含）",
        f"- 项目范围：{', '.join(_escape(item) for item in project_ids) if project_ids else '全部项目'}",
        "",
        "## 概览",
        "",
        f"- 证据消息：{summary['evidence_count']}",
        f"- 任务事件：{summary['task_event_count']}",
        f"- 涉及任务：{summary['task_count']}",
        f"- 未知时间：{summary['unknown_time_count']}",
        "",
        "## 证据摘要",
        "",
    ]
    if summary["source_counts"]:
        lines.extend(
            f"- 来源 {_escape(source)}：{count} 条"
            for source, count in summary["source_counts"].items()
        )
        lines.extend(
            f"- 角色 {_escape(role)}：{count} 条"
            for role, count in summary["role_counts"].items()
        )
    else:
        lines.append("- 无")

    lines.extend(["", "## 任务变更", ""])
    if not task_events:
        lines.append("- 无")
    else:
        for event in task_events:
            details = [
                f"task_id：{_escape(event.task_id)}",
                f"project_id：{_escape(event.project_id)}",
                f"revision：{event.revision}",
                f"event：{_escape(event.event_type)}",
                f"actor：{_escape(event.actor)}",
            ]
            if event.reason:
                details.append(f"原因：{_escape(event.reason)}")
            if event.verification:
                details.append(f"验证：{_escape(event.verification)}")
            if event.evidence_refs:
                details.append("证据：" + "、".join(_escape(item) for item in event.evidence_refs))
            lines.append(f"- {_escape(event.recorded_at)} · {_escape(event.event_id)} · " + " · ".join(details))

    lines.extend(["", "## 原始证据", ""])
    if not messages:
        lines.append("- 无")
    else:
        for index, message in enumerate(messages, start=1):
            date_text = _time_text(message.selected_time, message.selected_time_raw, message.selected_precision)
            lines.extend(
                [
                    f"### {index}. {_escape(message.source)} · {_escape(message.role)}",
                    "",
                    f"- evidence_id：{_escape(message.evidence_id)}",
                    f"- 时间：{_escape(date_text)}",
                    f"- session_id：{_escape(message.session_id)}",
                    f"- workspace：{_escape(message.workspace) if message.workspace else '未指定'}",
                    f"- version：{message.version}",
                    "- 内容：",
                    *_quote_content(message.content),
                    "",
                ]
            )

    lines.extend(["## 未知时间与数据缺口", ""])
    unknown = [message for message in messages if message.selected_time is None]
    if unknown:
        lines.append("以下证据在所选时间轴上没有可排序的时间，保留在报告中供人工补录：")
        lines.extend(
            f"- evidence_id：{_escape(message.evidence_id)}，原始时间：{_escape(message.selected_time_raw or '未提供')}"
            for message in unknown
        )
    else:
        lines.append("- 未发现未知时间证据")
    if summary["data_gaps"]:
        lines.extend(["", "数据缺口："])
        lines.extend(f"- {_escape(item)}" for item in summary["data_gaps"])

    lines.extend(["", "## 来源覆盖摘要", "", "| 来源 | 状态 | 证据 |", "| --- | --- | --- |"])
    for entry in coverage.entries:
        lines.append(
            f"| {_escape(entry.source)} | {_escape(entry.status.value)} | {_escape(entry.evidence)} |"
        )

    lines.extend(
        [
            "",
            "## 结论分类",
            "",
            "### 证据",
            "",
            f"- 本版本记录了 {summary['evidence_count']} 条证据消息和 {summary['task_event_count']} 条任务事件，详情均保留 evidence ID 或任务事件 ID。",
            "",
            "### 推测",
            "",
            "- 本报告不根据消息内容自动生成未经证据支持的推测。",
            "",
            "### 数据缺口",
            "",
            f"- 未知时间证据 {summary['unknown_time_count']} 条，覆盖状态计数见上方来源覆盖摘要。",
            "",
            f"- [[{REPORT_DIR_NAME}/{TIMELINE_DIR_NAME}/00 索引|返回时间线报告索引]]",
            "",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def _write_index(directory: Path, reports: list[dict[str, Any]]) -> Path:
    lines = [
        "# 时间线报告索引",
        "",
        "> 本页由 Continuum 根据报告库自动生成，重新生成时会覆盖。",
        "",
        "| 报告 | 版本 | 时间轴 | 生成时间 | 状态 |",
        "| --- | ---: | --- | --- | --- |",
    ]
    for report in reports:
        filename = Path(str(report.get("output_path") or f"{report['report_id']}.md")).name
        lines.append(
            f"| [[{filename[:-3]}|{_escape(str(report['report_id']))}]] | "
            f"{report['version']} | {_escape(str(report['timeline']))} | "
            f"{_escape(str(report['generated_at']))} | {_escape(str(report['status']))} |"
        )
    if not reports:
        lines.append("| 无 |  |  |  |  |")
    body = "\n".join(lines).rstrip() + "\n"
    path = directory / "00 索引.md"
    _write_generated(path, _wrap_generated("timeline-index", body), INDEX_MARKER)
    return path


def _write_generated(path: Path, content: str, marker: re.Pattern[bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        previous = path.read_bytes()
        first, separator, body = previous.partition(b"\n")
        match = marker.fullmatch(first) if separator else None
        if match is None or hashlib.sha256(body).hexdigest().encode("ascii") != match.group(1):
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


def _wrap_generated(kind: str, body: str) -> str:
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.endswith("\n"):
        normalized += "\n"
    return f"<!-- continuum:{kind}:v1 sha256={hashlib.sha256(normalized.encode('utf-8')).hexdigest()} -->\n{normalized}"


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


def _time_text(value: str | None, raw: str | None, precision: str | None) -> str:
    if value is None:
        return f"未知（原文：{raw}）" if raw else "未知"
    if precision:
        return f"{raw or value}（精度：{precision}，归一化：{value}）"
    return raw or value


def _quote_content(content: str) -> list[str]:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    return [f"> {_escape(line)}" for line in normalized.split("\n")]


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", " ").replace("\r", " ").replace("|", "\\|")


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
