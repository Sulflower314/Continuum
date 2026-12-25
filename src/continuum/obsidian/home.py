"""从任务接续快照生成确定性的 Obsidian 首页、项目快照和任务页。

本模块只消费任务状态层，不读取原始证据正文。覆盖报告、记忆卡片和审核队列
依赖后续数据层；在对应数据源和审核接口明确前，不生成占位页面或推测内容。
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..memory import MemoryStatus, MemoryStore, SemanticMemory
from ..memory.store import MemoryStoreError
from ..sessions.coverage import CoverageReport, CoverageStatus, default_coverage_report
from ..tasks import Handoff, Task, TaskEvent, TaskStatus, TaskStore, TaskStoreError
from .formatters import (
    detect_generated_kind,
    format_local_clock,
    format_local_iso,
    resolve_display_timezone,
    wrap_v2_markdown,
)
from .views import (
    VIEW_DIR_NAME,
    detect_base_view_kind,
    render_activity_page,
    render_projects_base,
    render_tasks_base,
    render_timeline_base,
)


HOME_FILENAME = "00 首页.md"
_COVERAGE_FILENAME = "覆盖报告.md"
_MEMORY_REVIEW_FILENAME = "记忆审核队列.md"
_LOCK_FILENAME = ".continuum-task-home.lock"
_TASK_DIR_NAME = "任务"
_PROJECT_DIR_NAME = "项目"
_MEMORY_DIR_NAME = "记忆"
_APPLICATION_ID = 0x43544D54
_MEMORY_APPLICATION_ID = 0x43544D4D
_RECENT_EVENT_LIMIT = 20
_EMPTY_SNAPSHOT_TIME = "1970-01-01T00:00:00+00:00"
_UTC_MAX = datetime.max.replace(tzinfo=timezone.utc)
_MARKER_PATTERN = re.compile(
    rb"^<!-- continuum:(task-home|task-page|project-page|coverage-page|memory-card|memory-review):v1 sha256=([0-9a-f]{64}) -->$"
)
_MARKDOWN_ESCAPE_PATTERN = re.compile(r"([\\`*{}\[\]<>#|!~%^])")
_UNDERSCORE_BOUNDARY_PATTERN = re.compile(r"(?<!\w)_|_(?!\w)")
_STATUS_ORDER = tuple(status.value for status in TaskStatus)
_STATUS_LABELS = {
    TaskStatus.TODO.value: "待办",
    TaskStatus.IN_PROGRESS.value: "进行中",
    TaskStatus.BLOCKED.value: "已阻塞",
    TaskStatus.NEEDS_USER.value: "等待用户",
    TaskStatus.COMPLETED.value: "已完成",
    TaskStatus.CANCELLED.value: "已取消",
}
_DISPLAY_STATUS_MAP = {
    TaskStatus.TODO.value: "planned",
    TaskStatus.IN_PROGRESS.value: "active",
    TaskStatus.BLOCKED.value: "active",
    TaskStatus.NEEDS_USER.value: "active",
    TaskStatus.COMPLETED.value: "completed",
    TaskStatus.CANCELLED.value: "cancelled",
}
_MEMORY_STATUS_LABELS = {
    MemoryStatus.PENDING.value: "待审核",
    MemoryStatus.APPROVED.value: "已批准",
    MemoryStatus.DISPUTED.value: "有争议",
    MemoryStatus.REJECTED.value: "已拒绝",
    MemoryStatus.SUPERSEDED.value: "已被替代",
    MemoryStatus.RETRACTED.value: "已撤回",
}
_WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


class TaskHomeError(Exception):
    """任务视图生成错误基类。"""


class UnsafeVaultError(TaskHomeError):
    """生成目录、手写目录或仓库边界配置不安全。"""


class UnsafeTaskPathError(TaskHomeError):
    """任务或项目标识会逃出生成目录或产生不安全的内部链接。"""


class InvalidScopeError(TaskHomeError):
    """导出项目范围配置无效。"""


class ManualFileError(TaskHomeError):
    """目标文件不是未修改的 Continuum 生成视图。"""


@dataclass(frozen=True)
class ExportScope:
    """一次导出允许访问的项目集合。"""

    mode: str = "project_allowlist"
    project_ids: tuple[str, ...] = ()

    def to_dict(self, matched_project_ids: Iterable[str]) -> dict[str, object]:
        matched = tuple(sorted(set(matched_project_ids)))
        visible_projects = matched if self.mode == "all" else self.project_ids
        return {
            "mode": self.mode,
            "project_ids": list(visible_projects),
            "matched_project_ids": list(matched),
        }


@dataclass(frozen=True)
class TaskHomeReport:
    """一次任务视图生成的确定性报告。"""

    database_path: Path
    generated_dir: Path
    handwritten_dir: Path | None
    repository_root: Path | None
    home_path: Path
    project_count: int
    project_snapshot_count: int
    task_count: int
    detail_count: int
    status_counts: dict[str, int]
    event_count: int
    decision_count: int
    generated_at: str
    scope: dict[str, object]
    coverage_entry_count: int
    memory_database: Path | None
    memory_ready: bool
    memory_card_count: int
    review_count: int
    changed: bool
    written_files: int
    removed_files: int
    dry_run: bool

    @property
    def vault_dir(self) -> Path:
        """兼容首版命名，等同于 generated_dir。"""

        return self.generated_dir

    def to_dict(self) -> dict[str, object]:
        return {
            "database_path": str(self.database_path),
            "generated_dir": str(self.generated_dir),
            "vault_dir": str(self.generated_dir),
            "handwritten_dir": str(self.handwritten_dir) if self.handwritten_dir is not None else None,
            "repository_root": str(self.repository_root) if self.repository_root is not None else None,
            "home_path": str(self.home_path),
            "project_count": self.project_count,
            "project_snapshot_count": self.project_snapshot_count,
            "task_count": self.task_count,
            "detail_count": self.detail_count,
            "status_counts": dict(self.status_counts),
            "event_count": self.event_count,
            "decision_count": self.decision_count,
            "generated_at": self.generated_at,
            "scope": dict(self.scope),
            "coverage_entry_count": self.coverage_entry_count,
            "memory_database": str(self.memory_database) if self.memory_database is not None else None,
            "memory_ready": self.memory_ready,
            "memory_card_count": self.memory_card_count,
            "review_count": self.review_count,
            "changed": self.changed,
            "written_files": self.written_files,
            "removed_files": self.removed_files,
            "dry_run": self.dry_run,
        }


class _ReadOnlyTaskStore(TaskStore):
    """复用 TaskStore 的读取逻辑，但不创建、迁移或修改任务库。"""

    def open(self) -> None:
        if self.connection is not None:
            return
        uri = self.database_path.resolve().as_uri() + "?mode=ro"
        try:
            self.connection = sqlite3.connect(uri, uri=True, timeout=5)
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA query_only = ON")
        except sqlite3.Error:
            self.close()
            raise


class _ReadOnlyMemoryStore(MemoryStore):
    """复用 MemoryStore 的读取逻辑，但不创建、迁移或修改记忆库。"""

    def open(self) -> None:
        if self.connection is not None:
            return
        uri = self.database.resolve().as_uri() + "?mode=ro"
        try:
            self.connection = sqlite3.connect(uri, uri=True, timeout=5)
            self.connection.row_factory = sqlite3.Row
            self.connection.execute("PRAGMA query_only = ON")
            application_id = int(self.connection.execute("PRAGMA application_id").fetchone()[0])
            if application_id != _MEMORY_APPLICATION_ID:
                raise MemoryStoreError("数据库不是 Continuum 语义记忆库")
            tables = {
                row[0]
                for row in self.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            if not {"memories", "memory_evidence", "memory_reviews"}.issubset(tables):
                raise MemoryStoreError("语义记忆库缺少必要的数据表")
        except (sqlite3.Error, MemoryStoreError):
            self.close()
            raise


def default_generated_dir() -> Path:
    """返回仓库外的默认生成目录。"""

    configured = os.environ.get("CONTINUUM_OBSIDIAN_GENERATED_DIR")
    if configured:
        return Path(configured)
    configured = os.environ.get("CONTINUUM_OBSIDIAN_DIR")
    if configured:
        return Path(configured)
    data_dir = os.environ.get("CONTINUUM_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "obsidian"
    return Path.home() / ".continuum" / "obsidian"


def default_vault_dir() -> Path:
    """兼容首版命名，等同于 default_generated_dir。"""

    return default_generated_dir()


def render_task_home(
    handoffs: Iterable[Handoff],
    *,
    generated_at: str | datetime | None = None,
    view_links: Iterable[str] = (),
    display_timezone: str | None = None,
) -> str:
    """把任务接续快照渲染为确定性的任务首页 Markdown。"""

    prepared = _prepare_handoffs(handoffs)
    return _render_task_home_prepared(
        prepared,
        generated_at,
        view_links=view_links,
        display_timezone=display_timezone,
    )


def render_project_snapshot(
    project_id: str,
    handoffs: Iterable[Handoff],
    *,
    generated_at: str | datetime | None = None,
    display_timezone: str | None = None,
) -> str:
    """把单个项目的任务接续快照渲染为项目快照 Markdown。"""

    if not isinstance(project_id, str) or not project_id:
        raise UnsafeTaskPathError("project_id 必须是非空字符串")
    _safe_path_component(project_id, "project_id")
    prepared = _prepare_handoffs(handoffs)
    foreign = [handoff.task.task_id for handoff in prepared if handoff.task.project_id != project_id]
    if foreign:
        raise TaskHomeError(f"项目快照 {project_id} 收到了其他项目的任务: {foreign[0]}")
    return _render_project_snapshot_prepared(
        project_id,
        prepared,
        generated_at,
        display_timezone=display_timezone,
    )


def render_coverage_report(report: CoverageReport | None = None) -> str:
    """把来源覆盖报告渲染为确定性的 Obsidian 页面。"""

    report = report or default_coverage_report()
    counts = {status.value: 0 for status in CoverageStatus}
    for entry in report.entries:
        counts[entry.status.value] = counts.get(entry.status.value, 0) + 1
    frontmatter = {
        "cssclasses": ["continuum-linear", "table-100"],
        "continuum_kind": "coverage-page",
        "continuum_schema": 3,
        "continuum_generated": True,
        "source_count": len(report.entries),
        "covered_count": counts.get("covered", 0),
        "partial_count": counts.get("partial", 0),
        "unavailable_count": counts.get("unavailable", 0),
    }
    notes: list[str] = []
    lines = [
        "# 来源覆盖报告",
        "",
        "> [!metrics]",
        "> | 指标 | 数值 | 说明 |",
        "> | --- | ---: | --- |",
        f"> | 来源总数 | {len(report.entries)} | 已盘点客户端与导出 |",
        f"> | 已覆盖 | {counts.get('covered', 0)} | #ct/completed |",
        f"> | 部分覆盖 | {counts.get('partial', 0)} | #ct/active |",
        f"> | 暂不可用 | {counts.get('unavailable', 0)} | #ct/planned |",
        "",
        "## 覆盖矩阵",
        "",
        "| 来源 | 状态 | 账号类型 | 获取方式 | 时间粒度 | 角色与分支 | 增量方式 | 证据 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for entry in report.entries:
        evidence = _escape_inline(entry.evidence)
        if entry.source_url:
            evidence = f"[{evidence}]({entry.source_url})"
        status_val = entry.status.value
        badge = {"covered": "#ct/completed", "partial": "#ct/active", "unavailable": "#ct/planned"}.get(
            status_val, _escape_inline(status_val)
        )
        lines.append(
            "| "
            + " | ".join(
                (
                    _escape_inline(entry.source),
                    f"{badge} `{_escape_inline(status_val)}`",
                    _escape_inline(entry.account_type),
                    _escape_inline(entry.acquisition),
                    _escape_inline(entry.time_granularity),
                    _escape_inline(entry.role_and_branch),
                    _escape_inline(entry.incremental),
                    evidence,
                )
            )
            + " |"
        )
        if entry.notes:
            notes.append(f"- **{_escape_inline(entry.source)}**：{_escape_inline(entry.notes)}")
    if notes:
        lines.extend(["", "> [!info]- 补充说明（折叠）", *[f"> {item}" for item in notes]])
    lines.extend(["", "## 导航", "", f"- [[{HOME_FILENAME[:-3]}|返回任务首页]]", ""])
    return wrap_v2_markdown("coverage-page", frontmatter, "\n".join(lines).rstrip() + "\n")


def render_memory_card(memory: SemanticMemory, reviews: Iterable[Mapping[str, object]] = ()) -> str:
    """把一条语义记忆和审核历史渲染为可回查的记忆卡片。"""

    status = memory.status.value
    frontmatter = {
        "cssclasses": ["continuum-linear"],
        "continuum_kind": "memory-card",
        "continuum_schema": 2,
        "continuum_generated": True,
        "memory_id": memory.memory_id,
        "status": status,
        "revision": memory.revision,
        "scope": memory.scope,
        "sensitivity": memory.sensitivity,
        "confidence": memory.confidence,
        "subject": memory.subject,
        "predicate": memory.predicate,
        "kind": memory.kind,
        "updated_at": memory.updated_at,
        "evidence_ids": list(memory.evidence_ids),
    }
    lines = [
        f"# 记忆：{_escape_inline(memory.memory_id)}",
        "",
        f"> [!focus] 事实内容 · {_escape_inline(_MEMORY_STATUS_LABELS.get(status, status))}",
        f"> {_escape_inline(memory.content)}",
        "",
        f"- **scope**：`{_escape_inline(memory.scope)}` · **confidence**：{memory.confidence} · **revision**：{memory.revision}",
        f"- **三元组**：{_escape_inline(memory.subject)} / {_escape_inline(memory.predicate)} / {_escape_inline(memory.value)}",
        f"- **有效期**：{_escape_inline(memory.valid_from) if memory.valid_from else '未指定'} 至 {_escape_inline(memory.valid_to) if memory.valid_to else '未指定'}",
        "",
    ]
    if memory.review_reason:
        lines.extend(["> [!tip] 最近审核理由", f"> {_escape_inline(memory.review_reason)}", ""])
    review_rows = list(reviews)
    lines.append(f"> [!info]- 审核历史（{len(review_rows)}）")
    if not review_rows:
        lines.append("> - 无")
    else:
        for review in review_rows:
            lines.append(
                f"> - {_escape_inline(str(review.get('created_at', '')))} · "
                f"{_escape_inline(str(review.get('action', '')))} · "
                f"actor {_escape_inline(str(review.get('actor', '')))} · "
                f"revision {review.get('result_revision', '')} · "
                f"{_escape_inline(str(review.get('reason') or '无理由'))}"
            )
    lines.extend(["", f"> [!quote]- 证据引用与技术元数据（{len(memory.evidence_ids)}）"])
    if memory.evidence_ids:
        lines.extend(
            f"> - `{_escape_inline(evidence_id)}`（version {version}）"
            for evidence_id, version in zip(memory.evidence_ids, memory.evidence_versions)
        )
    else:
        lines.append("> - 无")
    lines.append(
        f"> - memory_id：`{_escape_inline(memory.memory_id)}` · sensitivity：`{_escape_inline(memory.sensitivity)}` · "
        f"created_at：`{_escape_inline(memory.created_at)}` · updated_at：`{_escape_inline(memory.updated_at)}` · "
        f"Hindsight：`{_escape_inline(memory.hindsight_ref) if memory.hindsight_ref else '未同步'}`"
    )
    lines.extend(["", "## 导航", "", f"- [[{HOME_FILENAME[:-3]}|返回任务首页]]", ""])
    return wrap_v2_markdown("memory-card", frontmatter, "\n".join(lines).rstrip() + "\n")


def render_memory_review_queue(memories: Iterable[SemanticMemory]) -> str:
    """把待审核和有争议的语义记忆渲染为审核入口。"""

    prepared = sorted(memories, key=lambda memory: (memory.scope, memory.created_at, memory.memory_id))
    frontmatter = {
        "cssclasses": ["continuum-linear"],
        "continuum_kind": "memory-review",
        "continuum_schema": 2,
        "continuum_generated": True,
        "pending_count": len(prepared),
    }
    lines = [
        "# 记忆审核队列",
        "",
        f"> [!focus] 待处理记忆：{len(prepared)} 条",
        "> 审核结果必须通过 `ctm memory review` 或受控审核接口写回记忆库。",
        "",
    ]
    if not prepared:
        lines.append("- 当前没有待审核记忆")
    else:
        for memory in prepared:
            status = memory.status.value
            lines.extend(
                [
                    f"## {_memory_link(memory)}",
                    "",
                    f"- **状态**：{_escape_inline(status)}（{_escape_inline(_MEMORY_STATUS_LABELS.get(status, status))}） · **scope**：`{_escape_inline(memory.scope)}` · **revision**：{memory.revision}",
                    f"- **事实**：{_escape_inline(memory.content)}",
                    f"- **证据**：{', '.join(_escape_inline(item) for item in memory.evidence_ids) or '无'}",
                    "",
                    "```powershell",
                    f'ctm memory review {memory.memory_id} --action approve --expected-revision {memory.revision} --actor YOUR_NAME --reason "审核理由"',
                    "```",
                    "",
                ]
            )
    lines.extend(["", "## 导航", "", f"- [[{HOME_FILENAME[:-3]}|返回任务首页]]", ""])
    return wrap_v2_markdown("memory-review", frontmatter, "\n".join(lines).rstrip() + "\n")


def generate_task_home(
    database_path: Path | str,
    generated_dir: Path | str | None = None,
    *,
    handwritten_dir: Path | str | None = None,
    repository_root: Path | str | None = None,
    project_ids: Iterable[str] | str | None = None,
    scope: ExportScope | Mapping[str, object] | Iterable[str] | str | None = None,
    vault_dir: Path | str | None = None,
    memory_database: Path | str | None = None,
    generated_at: str | datetime | None = None,
    display_timezone: str | None = None,
    dry_run: bool = False,
) -> TaskHomeReport:
    """按显式项目 scope 生成首页、项目快照和任务详情页。

    未提供项目白名单时默认不导出任何项目。传入 ``scope="all"`` 才会显式导出
    任务库中的全部项目。所有文件只写入 ``generated_dir``。
    """

    normalized_scope = _normalize_scope(scope=scope, project_ids=project_ids)
    generated = _select_generated_dir(generated_dir, vault_dir)
    generated, handwritten, repository = _prepare_directories(
        generated,
        handwritten_dir=handwritten_dir,
        repository_root=repository_root,
    )

    database = Path(database_path).expanduser()
    if not database.exists():
        raise TaskHomeError(f"任务数据库不存在: {database}")
    database = database.resolve()
    if not database.is_file():
        raise TaskHomeError(f"任务数据库路径不是文件: {database}")

    prepared = _prepare_handoffs(_load_handoffs(database, normalized_scope))
    timestamp = _canonical_generated_at(generated_at, prepared)
    counts = _status_counts(prepared)
    grouped = _group_by_project(prepared)
    matched_projects = tuple(grouped)
    scope_report = normalized_scope.to_dict(matched_projects)

    coverage = default_coverage_report()
    memory_path = _resolve_optional_memory_database(memory_database)
    memories: list[SemanticMemory] = []
    memory_reviews: dict[str, list[dict[str, object]]] = {}
    memory_ready = False
    if memory_path is not None and memory_path.exists():
        memories, memory_reviews = _load_visible_memory_views(memory_path, normalized_scope)
        memory_ready = True

    tz, tz_label = resolve_display_timezone(display_timezone)

    planned: list[tuple[Path, bytes, str]] = []
    seen_targets: dict[str, Path] = {}
    for handoff in prepared:
        target = _task_target(generated, handoff.task)
        _register_target(generated, handwritten, target, seen_targets)
        page = _render_task_page(handoff, timestamp, tz=tz, tz_label=tz_label)
        planned.append((target, page.encode("utf-8"), "task-page"))

    for project_id, group in grouped.items():
        target = _project_target(generated, project_id)
        _register_target(generated, handwritten, target, seen_targets)
        page = _render_project_snapshot_prepared(project_id, group, timestamp, display_timezone=display_timezone)
        planned.append((target, page.encode("utf-8"), "project-page"))

    coverage_target = generated / _COVERAGE_FILENAME
    _register_target(generated, handwritten, coverage_target, seen_targets)
    coverage_page = render_coverage_report(coverage)
    planned.append((coverage_target, coverage_page.encode("utf-8"), "coverage-page"))

    # 自动初始化 Obsidian 原生 Bases 动态视图（任务 / 项目 / 时间线）
    # Obsidian 打开 .base 时会自动剥离注释并保存列宽/排序等视图偏好，因此仅在缺失时生成，已存在时尊重当前配置。
    for base_filename, base_content in (
        ("任务.base", render_tasks_base()),
        ("项目.base", render_projects_base()),
        ("时间线.base", render_timeline_base()),
    ):
        base_target = generated / VIEW_DIR_NAME / base_filename
        if not base_target.exists():
            _register_target(generated, handwritten, base_target, seen_targets)
            planned.append((base_target, base_content.encode("utf-8"), "base-view"))

    # 活跃度页面：若尚未由 timeline report 填充，则提供初始框架
    activity_target = generated / VIEW_DIR_NAME / "活跃度.md"
    existing_activity = _read_existing_bytes(activity_target) if activity_target.exists() else None
    if existing_activity is None:
        _register_target(generated, handwritten, activity_target, seen_targets)
        activity_page = render_activity_page(
            generated_at=format_local_iso(timestamp, tz) or timestamp,
            display_timezone=tz_label,
        )
        planned.append((activity_target, activity_page.encode("utf-8"), "activity-view"))

    review_memories = [
        memory
        for memory in memories
        if memory.status.value in {MemoryStatus.PENDING.value, MemoryStatus.DISPUTED.value}
    ]
    for memory in memories:
        target = _memory_target(generated, memory.memory_id)
        _register_target(generated, handwritten, target, seen_targets)
        page = render_memory_card(memory, memory_reviews.get(memory.memory_id, ()))
        planned.append((target, page.encode("utf-8"), "memory-card"))

    if memory_ready:
        review_target = generated / _MEMORY_REVIEW_FILENAME
        _register_target(generated, handwritten, review_target, seen_targets)
        review_page = render_memory_review_queue(review_memories)
        planned.append((review_target, review_page.encode("utf-8"), "memory-review"))

    home_path = generated / HOME_FILENAME
    _register_target(generated, handwritten, home_path, seen_targets)
    view_links = [
        f"[[{VIEW_DIR_NAME}/任务.base|任务动态表（Bases）]]",
        f"[[{VIEW_DIR_NAME}/项目.base|项目总表（Bases）]]",
        f"[[{VIEW_DIR_NAME}/时间线.base|时间线表（Bases）]]",
        f"[[{VIEW_DIR_NAME}/活跃度|活跃度与热力图]]",
        f"[[{_COVERAGE_FILENAME[:-3]}|来源覆盖报告]]",
    ]
    timeline_index = generated / "报告" / "时间线" / "00 索引.md"
    if timeline_index.is_file():
        view_links.insert(0, "[[报告/时间线/00 索引|时间线报告索引]]")
    control_panel = generated / VIEW_DIR_NAME / "控制面板.md"
    if control_panel.is_file():
        view_links.insert(0, f"[[{VIEW_DIR_NAME}/控制面板|🎛️ 同步控制面板]]")
    if memory_ready:
        view_links.append(f"[[{_MEMORY_REVIEW_FILENAME[:-3]}|记忆审核队列]]")
    home_text = _render_task_home_prepared(
        prepared,
        timestamp,
        view_links=view_links,
        display_timezone=display_timezone,
    )
    planned.append((home_path, home_text.encode("utf-8"), "task-home"))

    with nullcontext() if dry_run else _lock_generated_directory(generated):
        changed, written_files, removed_files = _sync_generated_views(
            generated, handwritten, planned, dry_run=dry_run
        )

    return TaskHomeReport(
        database_path=database,
        generated_dir=generated,
        handwritten_dir=handwritten,
        repository_root=repository,
        home_path=home_path,
        project_count=len(grouped),
        project_snapshot_count=len(grouped),
        task_count=len(prepared),
        detail_count=len(prepared),
        status_counts=counts,
        event_count=sum(len(handoff.events) for handoff in prepared),
        decision_count=sum(len(handoff.decisions) for handoff in prepared),
        generated_at=timestamp,
        scope=scope_report,
        coverage_entry_count=len(coverage.entries),
        memory_database=memory_path,
        memory_ready=memory_ready,
        memory_card_count=len(memories),
        review_count=len(review_memories),
        changed=changed,
        written_files=written_files,
        removed_files=removed_files,
        dry_run=dry_run,
    )


def _load_handoffs(database_path: Path, scope: ExportScope) -> list[Handoff]:
    store = _ReadOnlyTaskStore(database_path)
    try:
        store.open()
        db = store.connection
        if db is None:
            raise TaskHomeError("只读任务库连接未打开")
        application_id = int(db.execute("PRAGMA application_id").fetchone()[0])
        if application_id not in (0, _APPLICATION_ID):
            raise TaskHomeError("数据库不是 Continuum 任务库")
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        if not {"tasks", "task_events"}.issubset(tables):
            raise TaskHomeError("数据库缺少 tasks 或 task_events 表")
        task_columns = {row[1] for row in db.execute("PRAGMA table_info(tasks)").fetchall()}
        required_task_columns = {
            "task_id",
            "project_id",
            "goal",
            "status",
            "next_action",
            "blocker",
            "owner",
            "revision",
            "created_at",
            "updated_at",
        }
        if not required_task_columns.issubset(task_columns):
            raise TaskHomeError("任务库 tasks 表结构不兼容")
        event_columns = {
            row[1] for row in db.execute("PRAGMA table_info(task_events)").fetchall()
        }
        if not {"verification", "user_confirmed"}.issubset(event_columns):
            raise TaskHomeError("任务数据库版本较旧，请先使用 TaskStore 打开以完成迁移")

        rows: list[sqlite3.Row] = []
        if scope.mode == "all":
            rows = db.execute(
                "SELECT task_id FROM tasks ORDER BY updated_at DESC, task_id"
            ).fetchall()
        else:
            for project_id in scope.project_ids:
                rows.extend(
                    db.execute(
                        "SELECT task_id FROM tasks WHERE project_id = ? ORDER BY updated_at DESC, task_id",
                        (project_id,),
                    ).fetchall()
                )
        return [
            store.get_handoff(row["task_id"], recent_limit=_RECENT_EVENT_LIMIT)
            for row in rows
        ]
    except TaskHomeError:
        raise
    except (sqlite3.Error, TaskStoreError) as error:
        raise TaskHomeError(f"无法读取任务数据库 {database_path}: {error}") from error
    finally:
        store.close()


def _resolve_optional_memory_database(value: Path | str | None) -> Path | None:
    if value is None:
        return None
    path = Path(value).expanduser().resolve(strict=False)
    if path.exists() and not path.is_file():
        raise TaskHomeError(f"语义记忆数据库路径不是文件: {path}")
    return path


def _load_visible_memory_views(
    database_path: Path,
    scope: ExportScope,
) -> tuple[list[SemanticMemory], dict[str, list[dict[str, object]]]]:
    try:
        with _ReadOnlyMemoryStore(database_path) as store:
            memories = store.list_memories()
            if scope.mode == "all":
                visible = memories
            else:
                allowed_scopes = {f"project:{project_id}" for project_id in scope.project_ids}
                visible = [memory for memory in memories if memory.scope in allowed_scopes]
            reviews = {memory.memory_id: store.reviews(memory.memory_id) for memory in visible}
    except (MemoryStoreError, OSError, sqlite3.Error) as error:
        raise TaskHomeError(f"无法读取语义记忆数据库 {database_path}: {error}") from error
    return visible, reviews


def _prepare_handoffs(handoffs: Iterable[Handoff]) -> list[Handoff]:
    prepared: list[Handoff] = []
    seen_ids: set[str] = set()
    for handoff in handoffs:
        if not isinstance(handoff, Handoff):
            raise TaskHomeError("handoffs 必须由 Handoff 对象组成")
        task = handoff.task
        if not isinstance(task, Task):
            raise TaskHomeError("Handoff.task 必须是 Task 对象")
        _validate_task(task)
        for event in (*handoff.events, *handoff.decisions):
            _validate_event(event, task.task_id)
        if task.task_id in seen_ids:
            raise TaskHomeError(f"handoffs 包含重复的 task_id: {task.task_id}")
        seen_ids.add(task.task_id)
        prepared.append(handoff)
    return sorted(prepared, key=_handoff_sort_key)


def _validate_task(task: Task) -> None:
    for field in ("task_id", "project_id", "goal", "status", "created_at", "updated_at"):
        if not isinstance(getattr(task, field), str):
            raise TaskHomeError(f"Task.{field} 必须是字符串")
    if not isinstance(task.revision, int) or isinstance(task.revision, bool) or task.revision < 0:
        raise TaskHomeError("Task.revision 必须是非负整数")
    for field in ("next_action", "blocker", "owner"):
        value = getattr(task, field)
        if value is not None and not isinstance(value, str):
            raise TaskHomeError(f"Task.{field} 必须是字符串或 None")
    if not task.task_id:
        raise UnsafeTaskPathError("task_id 不能为空")
    if not task.project_id:
        raise UnsafeTaskPathError("project_id 不能为空")
    _safe_path_component(task.project_id, "project_id")
    _safe_path_component(task.task_id, "task_id")


def _validate_event(event: TaskEvent, task_id: str) -> None:
    if not isinstance(event, TaskEvent):
        raise TaskHomeError("Handoff 事件必须是 TaskEvent 对象")
    if not isinstance(event.task_id, str):
        raise TaskHomeError(f"任务 {task_id} 的事件 task_id 必须是字符串")
    if not isinstance(event.evidence_refs, (tuple, list)):
        raise TaskHomeError("TaskEvent.evidence_refs 必须是字符串序列")
    for reference in event.evidence_refs:
        if not isinstance(reference, str) or not reference or "\n" in reference or "\r" in reference:
            raise TaskHomeError("evidence_ref 必须是非空单行字符串")


def _display_status(status: str) -> str:
    return _DISPLAY_STATUS_MAP.get(status, status or "planned")


def _status_badge(status: str) -> str:
    if status == TaskStatus.BLOCKED.value:
        return "#ct/blocked"
    if status == TaskStatus.NEEDS_USER.value:
        return "#ct/needs_user"
    return f"#ct/{_display_status(status)}"


def _render_task_home_prepared(
    prepared: list[Handoff],
    generated_at: str | datetime | None,
    *,
    view_links: Iterable[str] = (),
    display_timezone: str | None = None,
) -> str:
    tz, tz_label = resolve_display_timezone(display_timezone)
    timestamp = _canonical_generated_at(generated_at, prepared)
    local_generated = format_local_iso(timestamp, tz) or timestamp
    counts = _status_counts(prepared)
    event_count = sum(len(handoff.events) for handoff in prepared)
    decision_count = sum(len(handoff.decisions) for handoff in prepared)
    latest_update = _latest_updated_at(prepared)
    local_latest = format_local_clock(latest_update, latest_update, tz) if latest_update else "无"
    grouped = _group_by_project(prepared)
    blocked = [handoff for handoff in prepared if _is_blocked(handoff)]
    active_count = (
        counts.get(TaskStatus.IN_PROGRESS.value, 0)
        + counts.get(TaskStatus.BLOCKED.value, 0)
        + counts.get(TaskStatus.NEEDS_USER.value, 0)
    )
    completed_count = counts.get(TaskStatus.COMPLETED.value, 0)

    frontmatter = {
        "cssclasses": ["continuum-linear", "table-100"],
        "continuum_kind": "task-home",
        "continuum_schema": 3,
        "continuum_generated": True,
        "generated_at": timestamp,
        "local_generated_at": local_generated,
        "display_timezone": tz_label,
        "task_count": len(prepared),
        "project_count": len(grouped),
        "active_count": active_count,
        "blocked_count": len(blocked),
        "completed_count": completed_count,
    }

    lines = [
        "# Continuum 指挥中心",
        "",
        "> [!metrics]",
        "> | 指标 | 数值 | 说明 |",
        "> | --- | ---: | --- |",
        f"> | 🚀 活跃任务 | {active_count} | #ct/active |",
        f"> | 🚧 已阻塞 | {len(blocked)} | #ct/blocked |",
        f"> | ✅ 已完成 | {completed_count} | #ct/completed |",
        f"> | 🗂️ 项目总数 | {len(grouped)} | 最近更新 {local_latest} |",
        "",
    ]

    # 今日焦点与快速工作台：有导航链接时使用社区标准多列并排卡片（> [!multi-column]）
    focus_items = [
        h
        for h in prepared
        if _status_value(h.task.status) in {
            TaskStatus.BLOCKED.value,
            TaskStatus.NEEDS_USER.value,
            TaskStatus.IN_PROGRESS.value,
            TaskStatus.TODO.value,
        }
        and (_is_blocked(h) or _has_text(h.task.next_action))
    ]
    links = tuple(view_links)
    if links:
        lines.append("> [!multi-column]")
        lines.append(">")
        lines.append(f">> [!focus] 📌 今日焦点（{len(focus_items)}）")
        if not focus_items:
            lines.append(">> 当前没有阻塞或待推进的活跃任务。")
        else:
            for handoff in focus_items:
                task = handoff.task
                status_val = _status_value(task.status)
                badge = _status_badge(status_val)
                detail = (
                    f"阻塞：{_escape_inline(task.blocker)}"
                    if _is_blocked(handoff) and _has_text(task.blocker)
                    else f"下一步：{_escape_inline(task.next_action or task.goal)}"
                )
                lines.append(
                    f">> - {_task_link(task)} {badge} · `{_escape_inline(task.project_id)}` — {detail}"
                )
        lines.append(">")
        lines.append(">> [!panel] ⚡ 快速工作台")
        for link in links:
            lines.append(f">> - {link}")
        lines.append("")
    else:
        lines.append(f"> [!focus] 📌 今日焦点（{len(focus_items)}）")
        if not focus_items:
            lines.append("> 当前没有阻塞或待推进的活跃任务。")
        else:
            for handoff in focus_items:
                task = handoff.task
                status_val = _status_value(task.status)
                badge = _status_badge(status_val)
                detail = (
                    f"阻塞：{_escape_inline(task.blocker)}"
                    if _is_blocked(handoff) and _has_text(task.blocker)
                    else f"下一步：{_escape_inline(task.next_action or task.goal)}"
                )
                lines.append(
                    f"> - {_task_link(task)} {badge} · `{_escape_inline(task.project_id)}` — {detail}"
                )
        lines.append("")

    lines.extend(["## 项目指挥台", ""])
    if not grouped:
        lines.append("- 无")
    else:
        lines.extend(
            [
                "| 项目 | 状态 | 活跃 | 阻塞 | 完成 / 总计 | 最新下一步 |",
                "| --- | --- | ---: | ---: | ---: | --- |",
            ]
        )
        for project_id, group in grouped.items():
            project_counts = _status_counts(group)
            proj_blocked = sum(1 for h in group if _is_blocked(h))
            proj_active = (
                project_counts.get(TaskStatus.IN_PROGRESS.value, 0)
                + project_counts.get(TaskStatus.BLOCKED.value, 0)
                + project_counts.get(TaskStatus.NEEDS_USER.value, 0)
            )
            proj_done = project_counts.get(TaskStatus.COMPLETED.value, 0)
            if proj_blocked > 0:
                proj_badge = "#ct/blocked"
            elif proj_active > 0:
                proj_badge = "#ct/active"
            elif proj_done == len(group) and group:
                proj_badge = "#ct/completed"
            else:
                proj_badge = "#ct/planned"
            latest_next = next((h.task.next_action for h in group if _has_text(h.task.next_action)), "—") or "—"
            lines.append(
                f"| {_table_link(_project_link(project_id))} | {proj_badge} | {proj_active} | {proj_blocked} | "
                f"{proj_done} / {len(group)} | {_escape_inline(latest_next[:80])} |"
            )

    # 阻塞信息与下一步行动（保持清晰、支持折叠展开全部状态分组）
    lines.extend(["", "> [!info]- 全部状态分组与任务明细（点击展开）"])
    for status, count in counts.items():
        group = [handoff for handoff in prepared if _status_value(handoff.task.status) == status]
        lines.append(f"> ### {_escape_inline(_status_label(status))}（{_escape_inline(status)}，{count}）")
        if not group:
            lines.append("> - 无")
            continue
        for handoff in group:
            task = handoff.task
            local_upd = format_local_clock(task.updated_at, task.updated_at, tz)
            lines.append(
                f"> - {_task_link(task)} {_status_badge(status)} · `{_escape_inline(task.project_id)}` · "
                f"{_escape_inline(task.goal)}（更新：{local_upd}，{_task_evidence_link(task)}）"
            )
            if _has_text(task.next_action):
                lines.append(f">   - 下一步：{_escape_inline(task.next_action or '')}")
            if _has_text(task.blocker):
                lines.append(f">   - 阻塞：{_escape_inline(task.blocker or '')}")

    lines.extend(
        [
            "",
            "> [!info]- 技术元数据（折叠）",
            f"> - 生成时间：`{local_generated}`（UTC：`{timestamp}`，时区：`{tz_label}`）",
            f"> - 任务总数：{len(prepared)} · 项目总数：{len(grouped)} · 近期事件：{event_count} · 决策记录：{decision_count}",
            "",
        ]
    )

    return wrap_v2_markdown("task-home", frontmatter, "\n".join(lines).rstrip() + "\n")


def _render_project_snapshot_prepared(
    project_id: str,
    prepared: list[Handoff],
    generated_at: str | datetime | None,
    *,
    display_timezone: str | None = None,
) -> str:
    tz, tz_label = resolve_display_timezone(display_timezone)
    timestamp = _canonical_generated_at(generated_at, prepared)
    local_generated = format_local_iso(timestamp, tz) or timestamp
    counts = _status_counts(prepared)
    latest_update = _latest_updated_at(prepared)
    local_latest = format_local_clock(latest_update, latest_update, tz) if latest_update else "无"
    in_progress = [
        handoff
        for handoff in prepared
        if _status_value(handoff.task.status) == TaskStatus.IN_PROGRESS.value
    ]
    blocked = [handoff for handoff in prepared if _is_blocked(handoff)]
    actionable = [handoff for handoff in prepared if _has_text(handoff.task.next_action)]
    active_count = (
        counts.get(TaskStatus.IN_PROGRESS.value, 0)
        + counts.get(TaskStatus.BLOCKED.value, 0)
        + counts.get(TaskStatus.NEEDS_USER.value, 0)
    )
    completed_count = counts.get(TaskStatus.COMPLETED.value, 0)
    if blocked:
        proj_status = "active"
    elif active_count > 0:
        proj_status = "active"
    elif completed_count == len(prepared) and prepared:
        proj_status = "completed"
    else:
        proj_status = "planned"

    frontmatter = {
        "cssclasses": ["continuum-linear", "table-100"],
        "continuum_kind": "project-page",
        "continuum_schema": 3,
        "continuum_generated": True,
        "project_id": project_id,
        "status_display": proj_status,
        "task_count": len(prepared),
        "active_count": active_count,
        "blocked_count": len(blocked),
        "completed_count": completed_count,
        "generated_at": timestamp,
        "local_updated_at": local_latest,
        "display_timezone": tz_label,
    }

    lines = [
        f"# 项目：{_escape_inline(project_id)}",
        "",
        "> [!metrics]",
        "> | 指标 | 数值 | 说明 |",
        "> | --- | ---: | --- |",
        f"> | 任务总数 | {len(prepared)} | 最近更新 {local_latest} |",
        f"> | 活跃中 | {active_count} | #ct/active |",
        f"> | 已阻塞 | {len(blocked)} | #ct/blocked |",
        f"> | 已完成 | {completed_count} | #ct/completed |",
        "",
    ]

    focus_list = [h for h in prepared if h in blocked or h in in_progress]
    lines.append(f"> [!focus] 当前推进与阻塞（{len(focus_list)}）")
    if not focus_list:
        lines.append("> 当前无阻塞或进行中任务。")
    else:
        for handoff in focus_list:
            task = handoff.task
            status_val = _status_value(task.status)
            note = (
                f"阻塞：{_escape_inline(task.blocker)}"
                if _is_blocked(handoff) and _has_text(task.blocker)
                else f"下一步：{_escape_inline(task.next_action or '未指定')}"
            )
            lines.append(f"> - {_task_link(task)} {_status_badge(status_val)} — {_escape_inline(task.goal)}（{note}）")

    lines.extend(["", "## 全部任务", ""])
    if not prepared:
        lines.append("- 无")
    else:
        lines.extend(
            [
                "| 任务 | 状态 | 目标 | 下一步 | 最近更新 |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for handoff in prepared:
            task = handoff.task
            status_val = _status_value(task.status)
            local_upd = format_local_clock(task.updated_at, task.updated_at, tz)
            lines.append(
                f"| {_table_link(_task_link(task))} | {_status_badge(status_val)} | {_escape_inline(task.goal)} | "
                f"{_escape_inline(task.next_action or '—')} | {local_upd} |"
            )

    lines.extend(["", "> [!quote]- 证据引用（仅不透明 ID，不复制证据正文）"])
    has_evidence = False
    for handoff in prepared:
        entries = _evidence_entries(handoff)
        if not entries:
            continue
        has_evidence = True
        task = handoff.task
        lines.append(f"> - {_task_evidence_link(task)}：")
        for reference, event in entries:
            lines.append(
                f">   - `{reference}`（revision {event.revision}，事件 {_escape_inline(event.event_type)}）"
            )
    if not has_evidence:
        lines.append("> - 无")

    lines.extend(
        [
            "",
            "> [!info]- 技术元数据（折叠）",
            f"> - project_id：`{_escape_inline(project_id)}` · 有下一步：{len(actionable)} · generated_at：`{local_generated}`",
            "",
            "## 导航",
            "",
            f"- [[{HOME_FILENAME[:-3]}|返回指挥中心]] · [[{VIEW_DIR_NAME}/项目.base|项目动态表]]",
            "",
        ]
    )
    return wrap_v2_markdown("project-page", frontmatter, "\n".join(lines).rstrip() + "\n")


def _append_task_block(lines: list[str], handoff: Handoff) -> None:
    task = handoff.task
    lines.extend([f"#### {_task_link(task)}", ""])
    lines.extend(
        [
            f"- goal：{_escape_inline(task.goal)}",
            f"- task_id：{_escape_inline(task.task_id)}",
            f"- project_id：{_escape_inline(task.project_id)}",
            f"- status：{_escape_inline(_status_value(task.status))}（{_escape_inline(_status_label(_status_value(task.status)))}）",
            f"- revision：{task.revision}",
            f"- updated_at：{_escape_inline(task.updated_at)}",
            f"- owner：{_escape_inline(task.owner) if _has_text(task.owner) else '未指定'}",
            f"- next_action：{_escape_inline(task.next_action) if _has_text(task.next_action) else '未指定'}",
            f"- blocker：{_escape_inline(task.blocker) if _has_text(task.blocker) else '未指定'}",
            "- 近期事件：",
        ]
    )
    events = _sorted_events(handoff.events)
    if events:
        lines.extend(f"  - {_format_event(event)}" for event in events)
        if handoff.has_more_events:
            lines.append("  - 说明：仅展示已载入的最近事件，更多记录请在任务库中查看。")
    else:
        lines.append("  - 无")
    lines.append("- 决策记录：")
    decisions = _sorted_events(handoff.decisions)
    if decisions:
        lines.extend(f"  - {_format_event(event)}" for event in decisions)
    else:
        lines.append("  - 无")
    lines.append(f"- 证据回查：{_task_evidence_link(task)}")
    lines.append("")


def _render_task_page(
    handoff: Handoff,
    generated_at: str,
    *,
    tz: Any = None,
    tz_label: str = "UTC",
) -> str:
    if tz is None:
        tz, tz_label = resolve_display_timezone(None)
    task = handoff.task
    events = _sorted_events(handoff.events)
    decisions = _sorted_events(handoff.decisions)
    entries = _evidence_entries(handoff)
    status_val = _status_value(task.status)
    status_disp = _display_status(status_val)
    local_updated = format_local_clock(task.updated_at, task.updated_at, tz)
    local_generated = format_local_iso(generated_at, tz) or generated_at
    badge = _status_badge(status_val)
    evidence_id_list = [ref for ref, _ in entries]

    frontmatter = {
        "cssclasses": ["continuum-linear"],
        "continuum_kind": "task-page",
        "continuum_schema": 2,
        "continuum_generated": True,
        "task_id": task.task_id,
        "project_id": task.project_id,
        "goal": task.goal,
        "status_raw": status_val,
        "status_display": status_disp,
        "display_name": task.display_name or "",
        "revision": task.revision,
        "owner": task.owner or "",
        "next_action": task.next_action or "",
        "blocker": task.blocker or "",
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "local_updated_at": local_updated,
        "display_timezone": tz_label,
        "evidence_ids": evidence_id_list,
    }

    callout_type = "blocked" if _is_blocked(handoff) else status_disp
    lines = [
        f"# {_escape_inline(task.task_id)}",
        "",
        f"> [!{callout_type}] {badge} · {_escape_inline(_status_label(status_val))}（{status_val}）",
        f"> **目标**：{_escape_inline(task.goal)}",
        f"> **下一步**：{_escape_inline(task.next_action) if _has_text(task.next_action) else '未指定'}",
    ]
    if _has_text(task.blocker):
        lines.append(f"> **当前阻塞**：{_escape_inline(task.blocker or '')}")
    lines.extend(
        [
            "",
            f"- **项目**：{_project_link(task.project_id)} · **负责人**：{_escape_inline(task.owner) if _has_text(task.owner) else '未指定'} · **最近更新**：{local_updated}",
        ]
    )
    if task.display_name:
        lines.append(f"- **标准编号**：`{_escape_inline(task.display_name)}`（revision {task.revision}）")

    lines.extend(["", f"## 决策记录（{len(decisions)}）", ""])
    if decisions:
        for event in decisions:
            event_time = format_local_clock(event.recorded_at, event.recorded_at, tz)
            reason = _escape_inline(event.reason) if _has_text(event.reason) else _escape_inline(event.event_type)
            ver = f" · 验证：{_escape_inline(event.verification)}" if _has_text(event.verification) else ""
            lines.append(f"- **{event_time}** · `{_escape_inline(event.actor)}`（v{event.revision}）：{reason}{ver}")
    else:
        lines.append("- 无")

    lines.extend(["", f"> [!info]- 近期事件日志（{len(events)}，折叠）"])
    if events:
        lines.extend(f"> - {_format_event(event)}" for event in events)
        if handoff.has_more_events:
            lines.append("> - 仅展示已载入的最近事件，更多记录请在任务库中查看。")
    else:
        lines.append("> - 无")

    lines.extend(["", "## 证据引用", ""])
    lines.append(f"> [!quote]- 原始证据 ID（{len(entries)}，不复制证据正文）")
    if entries:
        for reference, event in entries:
            lines.append(
                f"> - `{reference}`（revision {event.revision}，"
                f"事件 {_escape_inline(event.event_type)}，"
                f"记录时间 {_escape_inline(event.recorded_at)}）"
            )
    else:
        lines.append("> - 无")

    lines.extend(
        [
            "",
            "> [!info]- 技术元数据（折叠）",
            f"> - task_id：`{_escape_inline(task.task_id)}` · project_id：`{_escape_inline(task.project_id)}` · revision：{task.revision} · generated_at：`{local_generated}`",
            "",
            "## 导航",
            "",
            f"- [[{HOME_FILENAME[:-3]}|返回指挥中心]] · {_project_backlink(task.project_id)} · [[{VIEW_DIR_NAME}/任务.base|任务动态表]]",
            "",
        ]
    )
    return wrap_v2_markdown("task-page", frontmatter, "\n".join(lines).rstrip() + "\n")


def _format_event(event: TaskEvent) -> str:
    parts = [
        _escape_inline(event.recorded_at),
        f"revision {event.revision}",
        _escape_inline(event.event_type),
        f"actor {_escape_inline(event.actor)}",
    ]
    if _has_text(event.reason):
        parts.append(f"原因：{_escape_inline(event.reason)}")
    if _has_text(event.verification):
        parts.append(f"验证：{_escape_inline(event.verification)}")
    if event.user_confirmed is None:
        confirmation = "未知"
    else:
        confirmation = "是" if event.user_confirmed else "否"
    parts.append(f"用户确认：{confirmation}")
    if event.evidence_refs:
        parts.append("证据引用：" + "、".join(event.evidence_refs))
    return " · ".join(parts)


def _evidence_entries(handoff: Handoff) -> list[tuple[str, TaskEvent]]:
    entries: list[tuple[str, TaskEvent]] = []
    seen: set[tuple[str, str]] = set()
    for event in [*_sorted_events(handoff.events), *_sorted_events(handoff.decisions)]:
        for reference in event.evidence_refs:
            key = (event.event_id, reference)
            if key in seen:
                continue
            seen.add(key)
            entries.append((reference, event))
    return entries


def _status_counts(handoffs: Iterable[Handoff]) -> dict[str, int]:
    counts = {status: 0 for status in _STATUS_ORDER}
    for handoff in handoffs:
        status = _status_value(handoff.task.status)
        counts[status] = counts.get(status, 0) + 1
    ordered = {status: counts[status] for status in _STATUS_ORDER}
    for status in sorted(key for key in counts if key not in _STATUS_ORDER):
        ordered[status] = counts[status]
    return ordered


def _group_by_project(handoffs: Iterable[Handoff]) -> dict[str, list[Handoff]]:
    grouped: dict[str, list[Handoff]] = {}
    for handoff in handoffs:
        grouped.setdefault(handoff.task.project_id, []).append(handoff)
    return {project_id: grouped[project_id] for project_id in sorted(grouped)}


def _is_blocked(handoff: Handoff) -> bool:
    return (
        _status_value(handoff.task.status) == TaskStatus.BLOCKED.value
        or _has_text(handoff.task.blocker)
    )


def _status_value(value: str | TaskStatus) -> str:
    if isinstance(value, TaskStatus):
        return value.value
    return value.strip() if isinstance(value, str) else ""


def _status_label(status: str) -> str:
    return _STATUS_LABELS.get(status, status)


def _handoff_sort_key(handoff: Handoff) -> tuple[object, ...]:
    task = handoff.task
    return (*_descending_time_key(task.updated_at), task.task_id, task.project_id)


def _sorted_events(events: Iterable[TaskEvent]) -> list[TaskEvent]:
    return sorted(
        events,
        key=lambda event: (
            *_descending_time_key(event.recorded_at),
            -event.revision,
            event.event_id,
            event.event_type,
        ),
    )


def _descending_time_key(value: str) -> tuple[int, timedelta]:
    timestamp = _parse_utc(value)
    if timestamp is None:
        return (1, timedelta.max)
    return (0, _UTC_MAX - timestamp)


def _parse_utc(value: str) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _latest_updated_at(handoffs: Iterable[Handoff]) -> str | None:
    latest: str | None = None
    latest_timestamp: datetime | None = None
    for handoff in handoffs:
        raw = handoff.task.updated_at
        timestamp = _parse_utc(raw)
        if timestamp is not None and (latest_timestamp is None or timestamp > latest_timestamp):
            latest = raw
            latest_timestamp = timestamp
    return latest


def _canonical_generated_at(
    value: str | datetime | None,
    handoffs: Iterable[Handoff] = (),
) -> str:
    if value is None:
        latest = _latest_updated_at(handoffs)
        if latest is not None:
            parsed = _parse_utc(latest)
            if parsed is not None:
                try:
                    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
                except OverflowError:
                    pass
        return _EMPTY_SNAPSHOT_TIME
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("generated_at 不能为空")
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as error:
            raise ValueError("generated_at 必须是有效的 ISO 8601 时间") from error
    else:
        raise ValueError("generated_at 必须是 ISO 8601 字符串或 datetime")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
    except OverflowError as error:
        raise ValueError("generated_at 超出可表示范围") from error


def _normalize_scope(
    *,
    scope: ExportScope | Mapping[str, object] | Iterable[str] | str | None,
    project_ids: Iterable[str] | str | None,
) -> ExportScope:
    parsed: list[ExportScope] = []
    if project_ids is not None:
        parsed.append(_parse_scope_value(project_ids, "project_ids"))
    if scope is not None:
        parsed.append(_parse_scope_value(scope, "scope"))
    if not parsed:
        return ExportScope("project_allowlist", ())

    result = parsed[0]
    for item in parsed[1:]:
        if result.mode == "all" or item.mode == "all":
            other = item if result.mode == "all" else result
            if other.project_ids:
                raise InvalidScopeError("scope=all 不能与项目白名单同时使用")
            result = ExportScope("all", ())
        else:
            result = ExportScope(
                "project_allowlist",
                tuple(sorted(set(result.project_ids) | set(item.project_ids))),
            )
    return result


def _parse_scope_value(value: Any, field: str) -> ExportScope:
    if isinstance(value, ExportScope):
        mode = value.mode
        raw_ids: Any = value.project_ids
    elif isinstance(value, Mapping):
        unknown = set(value) - {"mode", "project_ids", "projects"}
        if unknown:
            raise InvalidScopeError(f"{field} 包含未知字段: {sorted(str(key) for key in unknown)[0]}")
        if "project_ids" in value and "projects" in value:
            raise InvalidScopeError(f"{field} 不能同时设置 project_ids 与 projects")
        mode = value.get("mode", "project_allowlist")
        raw_ids = value.get("project_ids", value.get("projects", ()))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise InvalidScopeError(f"{field} 不能为空")
        if text.casefold() in {"all", "*"}:
            return ExportScope("all", ())
        if text.casefold().startswith("project:"):
            text = text[len("project:") :]
        return ExportScope("project_allowlist", _canonical_project_ids([text]))
    else:
        mode = "project_allowlist"
        raw_ids = value

    if not isinstance(mode, str):
        raise InvalidScopeError(f"{field}.mode 必须是字符串")
    normalized_mode = mode.strip().casefold()
    if normalized_mode in {"all", "*"}:
        ids = _canonical_project_ids(raw_ids)
        if ids:
            raise InvalidScopeError("scope=all 不能同时提供项目白名单")
        return ExportScope("all", ())
    if normalized_mode not in {"project_allowlist", "allowlist", "projects", "project_ids"}:
        raise InvalidScopeError(f"不支持的 scope mode: {mode}")
    return ExportScope("project_allowlist", _canonical_project_ids(raw_ids))


def _canonical_project_ids(values: Any) -> tuple[str, ...]:
    if values is None:
        raw_values: list[Any] = []
    elif isinstance(values, str):
        raw_values = [values]
    elif isinstance(values, (bytes, bytearray)):
        raise InvalidScopeError("项目白名单必须是字符串集合")
    else:
        try:
            raw_values = list(values)
        except TypeError as error:
            raise InvalidScopeError("项目白名单必须是字符串集合") from error

    result: set[str] = set()
    for item in raw_values:
        if not isinstance(item, str) or not item:
            raise InvalidScopeError("项目白名单中的 project_id 必须是非空字符串")
        if any(ord(character) < 32 for character in item):
            raise InvalidScopeError("project_id 不能包含控制字符")
        if "/" in item or "\\" in item or item in {".", ".."}:
            raise UnsafeTaskPathError(f"project_id 不能用于路径越界: {item!r}")
        _safe_path_component(item, "project_id")
        result.add(item)
    return tuple(sorted(result))


def _select_generated_dir(
    generated_dir: Path | str | None,
    vault_dir: Path | str | None,
) -> Path:
    if generated_dir is None and vault_dir is None:
        raise TaskHomeError("必须提供 generated_dir")
    first = Path(generated_dir).expanduser() if generated_dir is not None else None
    second = Path(vault_dir).expanduser() if vault_dir is not None else None
    if first is not None and second is not None:
        if first.resolve(strict=False) != second.resolve(strict=False):
            raise TaskHomeError("generated_dir 与兼容参数 vault_dir 指向不同目录")
        return first
    if first is not None:
        return first
    if second is not None:
        return second
    raise TaskHomeError("必须提供 generated_dir")


def _prepare_directories(
    generated_dir: Path,
    *,
    handwritten_dir: Path | str | None,
    repository_root: Path | str | None,
) -> tuple[Path, Path | None, Path | None]:
    generated = _resolve_directory(generated_dir, "generated_dir")
    if generated == Path(generated.anchor):
        raise UnsafeVaultError("generated_dir 不能是文件系统根目录")
    if generated == Path.home().resolve():
        raise UnsafeVaultError("generated_dir 不能直接使用用户主目录")

    configured_repository: Path | None = None
    if repository_root is not None:
        configured_path = Path(repository_root).expanduser()
        if configured_path.exists() and not configured_path.is_dir():
            raise UnsafeVaultError(f"repository_root 必须是目录: {repository_root}")
        configured_repository = _resolve_directory(repository_root, "repository_root")

    protected_repositories = (
        configured_repository,
        _source_repository_root(Path(__file__).resolve().parent),
        _source_repository_root(Path.cwd().resolve()),
        _source_repository_root(generated),
    )

    for repository in protected_repositories:
        if repository is None:
            continue
        if generated == repository or generated.is_relative_to(repository) or repository.is_relative_to(generated):
            raise UnsafeVaultError(
                f"generated_dir 必须与源码仓库分开配置: {generated} 与 {repository}"
            )

    _validate_existing_ancestors(generated, "generated_dir")

    handwritten: Path | None = None
    if handwritten_dir is not None:
        handwritten = _resolve_directory(handwritten_dir, "handwritten_dir")
        if (
            handwritten == generated
            or handwritten.is_relative_to(generated)
            or generated.is_relative_to(handwritten)
        ):
            raise UnsafeVaultError("generated_dir 与 handwritten_dir 必须互不包含")
        _validate_existing_ancestors(handwritten, "handwritten_dir")

    reported_repository = next((root for root in protected_repositories if root is not None), None)
    return generated, handwritten, reported_repository


def _resolve_directory(value: Path | str, field: str) -> Path:
    try:
        return Path(value).expanduser().resolve(strict=False)
    except (OSError, RuntimeError) as error:
        raise UnsafeVaultError(f"{field} 路径无法解析: {value}") from error


def _validate_existing_ancestors(path: Path, field: str) -> None:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    if probe.exists() and not probe.is_dir():
        raise UnsafeVaultError(f"{field} 路径包含非目录组件: {probe}")
    if path.exists() and not path.is_dir():
        raise UnsafeVaultError(f"{field} 路径不是目录: {path}")


def _source_repository_root(path: Path) -> Path | None:
    for candidate in (path, *path.parents):
        if (candidate / "pyproject.toml").is_file() and (candidate / "src" / "continuum").is_dir():
            return candidate
    return None


@contextmanager
def _lock_generated_directory(generated: Path) -> Iterator[None]:
    lock_path = generated / _LOCK_FILENAME
    _assert_within_vault(generated, lock_path)
    if lock_path.is_symlink():
        raise UnsafeVaultError(f"同步锁文件不能是符号链接: {lock_path}")
    try:
        generated.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open("a+b")
    except OSError as error:
        raise TaskHomeError(f"无法打开生成目录的同步锁 {lock_path}: {error}") from error

    # 保留锁文件，所有进程锁定同一个文件。关闭句柄时系统自动释放锁。
    with lock_file:
        try:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise TaskHomeError(f"无法锁定生成目录 {generated}，请在其他同步结束后重试: {error}") from error
        yield


def _sync_generated_views(
    generated: Path,
    handwritten: Path | None,
    planned: list[tuple[Path, bytes, str]],
    *,
    dry_run: bool,
) -> tuple[bool, int, int]:
    changes: list[tuple[Path, bytes, bytes | None]] = []
    home_change: tuple[Path, bytes, bytes | None] | None = None
    planned_keys: set[str] = set()
    for target, content, kind in planned:
        _assert_within_vault(generated, target)
        _assert_outside_handwritten(handwritten, target)
        _validate_target_ancestors(generated, target)
        planned_keys.add(_target_key(target))
        if target.is_dir():
            raise UnsafeVaultError(f"生成目标被目录占用: {target}")
        previous = _read_existing_bytes(target)
        if previous is not None and _generated_kind(previous) != kind:
            raise ManualFileError(f"拒绝覆盖非 Continuum 生成或已被手工修改的文件: {target}")
        if previous != content:
            change = (target, content, previous)
            if kind == "task-home":
                home_change = change
            else:
                changes.append(change)

    stale_files = _find_stale_generated_files(generated, planned_keys)
    changed = bool(changes or home_change or stale_files)
    if dry_run:
        return changed, 0, 0

    for change in changes:
        _write_planned_target(generated, handwritten, *change)

    removed_files = 0
    for stale, previous in stale_files:
        _assert_within_vault(generated, stale)
        _assert_outside_handwritten(handwritten, stale)
        current = _read_existing_bytes(stale)
        if current is None:
            continue
        if current != previous:
            raise ManualFileError(f"同步期间文件已被修改，未移除: {stale}")
        try:
            stale.unlink()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise TaskHomeError(f"无法移除过期生成视图 {stale}: {error}") from error
        removed_files += 1

    # 首页最后写入，作为一次同步完成的入口。
    if home_change is not None:
        _write_planned_target(generated, handwritten, *home_change)
    return changed, len(changes) + int(home_change is not None), removed_files


def _register_target(
    generated: Path,
    handwritten: Path | None,
    target: Path,
    seen: dict[str, Path],
) -> None:
    _assert_within_vault(generated, target)
    _assert_outside_handwritten(handwritten, target)
    key = _target_key(target)
    if key in seen:
        raise UnsafeTaskPathError(f"标识生成的文件路径冲突: {target}")
    seen[key] = target


def _validate_target_ancestors(generated: Path, target: Path) -> None:
    probe = target.parent
    while not probe.exists() and probe != generated and probe.parent != probe:
        probe = probe.parent
    if probe.exists() and not probe.is_dir():
        raise UnsafeVaultError(f"生成目标父路径不是目录: {probe}")


def _write_planned_target(
    generated: Path,
    handwritten: Path | None,
    target: Path,
    content: bytes,
    previous: bytes | None,
) -> None:
    _assert_within_vault(generated, target)
    _assert_outside_handwritten(handwritten, target)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise TaskHomeError(f"无法创建输出目录 {target.parent}: {error}") from error
    _assert_within_vault(generated, target)
    _assert_outside_handwritten(handwritten, target)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        _assert_within_vault(generated, target)
        _assert_outside_handwritten(handwritten, target)
        if _read_existing_bytes(target) != previous:
            raise ManualFileError(f"同步期间文件已被修改，未覆盖: {target}")
        os.replace(temporary_path, target)
    except Exception:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _find_stale_generated_files(generated: Path, planned_keys: set[str]) -> list[tuple[Path, bytes]]:
    if not generated.exists():
        return []
    if not generated.is_dir():
        raise UnsafeVaultError(f"generated_dir 路径不是目录: {generated}")
    stale: list[tuple[Path, bytes]] = []
    for directory_name, expected_kind in (
        (_TASK_DIR_NAME, "task-page"),
        (_PROJECT_DIR_NAME, "project-page"),
        (_MEMORY_DIR_NAME, "memory-card"),
    ):
        base = generated / directory_name
        if not base.exists():
            continue
        _assert_within_vault(generated, base)
        if not base.is_dir():
            raise UnsafeVaultError(f"生成目录结构冲突，应为目录: {base}")
        for current, directories, filenames in os.walk(base, followlinks=False):
            directories.sort()
            filenames.sort()
            current_path = Path(current)
            for filename in filenames:
                if not filename.endswith(".md"):
                    continue
                candidate = current_path / filename
                resolved = _assert_within_vault(generated, candidate)
                if candidate.is_symlink() or _target_key(resolved) in planned_keys:
                    continue
                previous = _read_existing_bytes(candidate)
                if previous is not None and _generated_kind(previous) == expected_kind:
                    stale.append((candidate, previous))
    for filename, expected_kind in (
        (_COVERAGE_FILENAME, "coverage-page"),
        (_MEMORY_REVIEW_FILENAME, "memory-review"),
    ):
        candidate = generated / filename
        if _target_key(candidate) in planned_keys or not candidate.exists():
            continue
        previous = _read_existing_bytes(candidate)
        if previous is not None and _generated_kind(previous) == expected_kind:
            stale.append((candidate, previous))
    return sorted(stale, key=lambda entry: _target_key(entry[0]))


def _generated_kind(content: bytes) -> str | None:
    detected = detect_generated_kind(content)
    if detected is not None:
        return detected
    return detect_base_view_kind(content)


def _target_key(path: Path) -> str:
    return path.resolve(strict=False).as_posix().casefold()


def _task_target(generated: Path, task: Task) -> Path:
    project_component = _safe_path_component(task.project_id, "project_id")
    task_component = _safe_path_component(task.task_id, "task_id")
    return generated / _TASK_DIR_NAME / project_component / f"{task_component}.md"


def _project_target(generated: Path, project_id: str) -> Path:
    project_component = _safe_path_component(project_id, "project_id")
    return generated / _PROJECT_DIR_NAME / f"{project_component}.md"


def _memory_target(generated: Path, memory_id: str) -> Path:
    memory_component = _safe_path_component(memory_id, "memory_id")
    return generated / _MEMORY_DIR_NAME / f"{memory_component}.md"


def _assert_within_vault(vault: Path, target: Path) -> Path:
    resolved_vault = vault.resolve(strict=False)
    resolved_target = target.resolve(strict=False)
    if not resolved_target.is_relative_to(resolved_vault):
        raise UnsafeTaskPathError(f"生成路径逃出 generated_dir: {target}")
    return resolved_target


def _assert_outside_handwritten(handwritten: Path | None, target: Path) -> None:
    if handwritten is None:
        return
    resolved_target = target.resolve(strict=False)
    if resolved_target == handwritten or resolved_target.is_relative_to(handwritten):
        raise UnsafeVaultError(f"拒绝写入 handwritten_dir: {target}")


def _project_link(project_id: str) -> str:
    component = _safe_path_component(project_id, "project_id")
    return f"[[{_PROJECT_DIR_NAME}/{component}|{_link_alias(project_id, component)}]]"


def _project_backlink(project_id: str) -> str:
    component = _safe_path_component(project_id, "project_id")
    return f"[[{_PROJECT_DIR_NAME}/{component}|返回项目快照]]"


def _memory_link(memory: SemanticMemory) -> str:
    component = _safe_path_component(memory.memory_id, "memory_id")
    return f"[[{_MEMORY_DIR_NAME}/{component}|{_link_alias(memory.memory_id, component)}]]"


def _task_link(task: Task) -> str:
    project_component = _safe_path_component(task.project_id, "project_id")
    task_component = _safe_path_component(task.task_id, "task_id")
    target = f"{_TASK_DIR_NAME}/{project_component}/{task_component}"
    return f"[[{target}|{_link_alias(task.task_id, task_component)}]]"


def _task_evidence_link(task: Task) -> str:
    project_component = _safe_path_component(task.project_id, "project_id")
    task_component = _safe_path_component(task.task_id, "task_id")
    target = f"{_TASK_DIR_NAME}/{project_component}/{task_component}#证据引用"
    return f"[[{target}|{_link_alias(task.task_id, task_component)}的证据引用]]"


def _table_link(wikilink: str) -> str:
    """在 Markdown 表格单元格内转义 wikilink 的管道符，避免破坏列对齐。"""

    return wikilink.replace("|", "\\|")


def _link_alias(value: str, encoded: str) -> str:
    normalized = _single_line(value)
    if normalized and all(character.isalnum() or character in " ._-" for character in normalized):
        return normalized
    return encoded


def _safe_path_component(value: str, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise UnsafeTaskPathError(f"{field} 必须是非空字符串")
    if value in {".", ".."}:
        raise UnsafeTaskPathError(f"{field} 不能使用相对目录名: {value!r}")
    if "/" in value or "\\" in value:
        raise UnsafeTaskPathError(f"{field} 不能包含路径分隔符: {value!r}")
    if any(ord(character) < 32 for character in value):
        raise UnsafeTaskPathError(f"{field} 不能包含控制字符")
    if len(value) >= 2 and value[1] == ":" and value[0].isalpha():
        raise UnsafeTaskPathError(f"{field} 不能包含盘符: {value!r}")

    tokens: list[str] = []
    for character in value:
        if character.isalnum() or character in "-_":
            tokens.append(character)
        else:
            tokens.extend(f"%{byte:02X}" for byte in character.encode("utf-8"))
    encoded = "".join(tokens)
    if encoded.upper().strip("_-") in _WINDOWS_RESERVED_NAMES:
        first = value[0].encode("utf-8")
        encoded = "".join(f"%{byte:02X}" for byte in first) + encoded[len(value[0]):]
    if len(encoded) > 120:
        prefix_tokens: list[str] = []
        prefix_length = 0
        for token in tokens:
            if prefix_length + len(token) > 96:
                break
            prefix_tokens.append(token)
            prefix_length += len(token)
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        encoded = "".join(prefix_tokens) + "-" + digest
    return encoded


def _wrap_generated(kind: str, body: str) -> str:
    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.endswith("\n"):
        normalized += "\n"
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"<!-- continuum:{kind}:v1 sha256={digest} -->\n{normalized}"


def _read_existing_bytes(path: Path) -> bytes | None:
    if path.is_symlink():
        raise ManualFileError(f"拒绝变更符号链接: {path}")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ManualFileError(f"无法读取文件并确认其内容: {path}") from error


def _escape_inline(value: str) -> str:
    normalized = _single_line(value)
    escaped = _MARKDOWN_ESCAPE_PATTERN.sub(r"\\\1", normalized)
    return _UNDERSCORE_BOUNDARY_PATTERN.sub(r"\\_", escaped)


def _single_line(value: str) -> str:
    return value.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


def _has_text(value: str | None) -> bool:
    return isinstance(value, str) and bool(value.strip())
