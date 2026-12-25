"""Continuum 统一一键同步与自动调度核心引擎。"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None  # type: ignore[assignment]

from ..maintenance import create_backup
from ..obsidian.formatters import resolve_display_timezone
from ..obsidian.home import generate_task_home
from ..sessions.discovery import import_session_files
from ..timeline.report import generate_timeline_report, resolve_report_window
from .config import SyncConfig, load_sync_config, save_sync_config
from .panel import control_panel_path, read_panel_overrides, write_control_panel
from .scheduler import get_schedule_status, install_schedule, uninstall_schedule
from .state import MAX_RECENT_RUNS, SyncState, load_sync_state, save_sync_state


LOCK_FILENAME = ".continuum-sync.lock"
MAX_LOG_BYTES = 1_000_000


@dataclass(frozen=True)
class SyncReport:
    status: str
    trigger: str
    started_at: str
    duration_ms: int
    panel_overrides_applied: dict[str, Any]
    panel_warnings: tuple[str, ...]
    schedule_synced: str | None
    sources: dict[str, dict[str, Any]]
    total_new_messages: int
    obsidian_changed: bool | None
    timeline_refreshed: bool
    timeline_report_id: str | None
    ai_requested: bool
    ai_mode: str
    ai_model: str | None
    ai_daily_first_completed_today: bool
    backup_dir: str | None
    control_panel_path: str
    dry_run: bool
    errors: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "trigger": self.trigger,
            "started_at": self.started_at,
            "duration_ms": self.duration_ms,
            "panel_overrides_applied": dict(self.panel_overrides_applied),
            "panel_warnings": list(self.panel_warnings),
            "schedule_synced": self.schedule_synced,
            "sources": dict(self.sources),
            "total_new_messages": self.total_new_messages,
            "obsidian_changed": self.obsidian_changed,
            "timeline_refreshed": self.timeline_refreshed,
            "timeline_report_id": self.timeline_report_id,
            "ai_requested": self.ai_requested,
            "ai_mode": self.ai_mode,
            "ai_model": self.ai_model,
            "ai_daily_first_completed_today": self.ai_daily_first_completed_today,
            "backup_dir": self.backup_dir,
            "control_panel_path": self.control_panel_path,
            "dry_run": self.dry_run,
            "errors": list(self.errors),
        }


@contextlib.contextmanager
def _try_sync_lock(data_dir: Path) -> Iterator[bool]:
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / LOCK_FILENAME
    handle = open(lock_path, "a+b")
    acquired = False
    try:
        if fcntl is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                acquired = False
        elif msvcrt is not None:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b" ")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            acquired = True
        yield acquired
    finally:
        if acquired:
            if fcntl is not None:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            elif msvcrt is not None:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        handle.close()


def _db_signature(db_path: Path, query: str) -> str | None:
    if not db_path.is_file():
        return None
    try:
        con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute(query).fetchone()
            raw = "|".join("" if cell is None else str(cell) for cell in (row or ()))
            return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        finally:
            con.close()
    except sqlite3.Error:
        stat = db_path.stat()
        return f"stat:{stat.st_size}:{stat.st_mtime_ns}"


def _append_log(log_path: Path, line: str) -> None:
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if log_path.is_file() and log_path.stat().st_size >= MAX_LOG_BYTES:
            rotated = log_path.with_suffix(".log.1")
            if rotated.exists():
                rotated.unlink(missing_ok=True)
            log_path.replace(rotated)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(line.rstrip("\n") + "\n")
    except OSError:
        pass


def _diff_config_changes(before: SyncConfig, after: SyncConfig) -> dict[str, Any]:
    b_dict = before.to_dict()
    a_dict = after.to_dict()
    changes: dict[str, Any] = {}
    for key in (
        "sync_enabled",
        "schedule_interval_minutes",
        "schedule_on_logon",
        "ai_daily_first",
        "ai_base_url",
        "ai_model",
        "ai_command",
        "auto_backup_daily",
        "sources",
        "chatgpt_inbox_dir",
        "timeline_axis",
        "display_timezone",
    ):
        if b_dict.get(key) != a_dict.get(key):
            changes[key] = a_dict.get(key)
    return changes


def apply_panel_settings(
    config: SyncConfig,
    *,
    sync_scheduler: bool = True,
    dry_run: bool = False,
) -> tuple[SyncConfig, dict[str, Any], tuple[str, ...], str | None]:
    """读取 Obsidian 控制面板里的调整，写回 sync-config.json，并按需同步更新系统定时任务。"""

    panel_file = control_panel_path(config.generated_dir)
    overrides, warnings = read_panel_overrides(panel_file)
    if not overrides:
        return config, {}, tuple(warnings), None

    updated = load_sync_config(config.data_dir, overrides={**config.to_dict(), **overrides})
    changes = _diff_config_changes(config, updated)
    if not changes:
        return config, {}, tuple(warnings), None

    schedule_synced: str | None = None
    if not dry_run:
        save_sync_config(updated)
        schedule_keys = {"sync_enabled", "schedule_interval_minutes", "schedule_on_logon"}
        if sync_scheduler and schedule_keys.intersection(changes):
            try:
                current_sched = get_schedule_status(updated)
                if not updated.sync_enabled and current_sched.installed:
                    uninstall_schedule(updated)
                    schedule_synced = "uninstalled_by_panel"
                elif updated.sync_enabled and current_sched.installed:
                    install_schedule(
                        updated,
                        interval_minutes=updated.schedule_interval_minutes,
                        on_logon=updated.schedule_on_logon,
                    )
                    schedule_synced = "updated_by_panel"
            except Exception as error:
                warnings.append(f"同步更新系统计划任务失败: {error}")

    return updated, changes, tuple(warnings), schedule_synced


def refresh_control_panel(
    data_dir: Path | str | None = None,
    *,
    overrides: dict[str, Any] | None = None,
    apply_panel: bool = True,
    sync_scheduler: bool = True,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """仅吸收控制面板修改并刷新控制面板页面（不执行会话导入与报告生成）。"""

    config = load_sync_config(data_dir, overrides=overrides)
    applied: dict[str, Any] = {}
    warnings: tuple[str, ...] = ()
    schedule_synced: str | None = None
    if apply_panel:
        config, applied, warnings, schedule_synced = apply_panel_settings(
            config,
            sync_scheduler=sync_scheduler,
            dry_run=dry_run,
        )
    state = load_sync_state(config.data_dir)
    sched = get_schedule_status(config).to_dict()
    panel_target = write_control_panel(config, state, schedule_info=sched, now=now, dry_run=dry_run)
    return {
        "control_panel_path": str(panel_target),
        "panel_overrides_applied": applied,
        "panel_warnings": list(warnings),
        "schedule_synced": schedule_synced,
        "config": config.to_dict(),
        "dry_run": dry_run,
    }


def run_sync(
    data_dir: Path | str | None = None,
    *,
    overrides: dict[str, Any] | None = None,
    trigger: str = "manual",
    ai_mode: str = "auto",  # "auto" | "force" | "off"
    force_report: bool = False,
    apply_panel: bool = True,
    sync_scheduler: bool = True,
    dry_run: bool = False,
    now: datetime | None = None,
) -> SyncReport:
    """执行一次完整的增量同步流水线。"""

    if ai_mode not in {"auto", "force", "off"}:
        raise ValueError("ai_mode 必须是 auto、force 或 off")

    started_wall = time.perf_counter()
    current_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    started_iso = current_utc.isoformat(timespec="seconds")

    base_config = load_sync_config(data_dir, overrides=overrides)
    tz, _ = resolve_display_timezone(base_config.display_timezone)
    local_now = current_utc.astimezone(tz)
    today_local = local_now.strftime("%Y-%m-%d")
    current_month_label = local_now.strftime("%Y-%m")

    with _try_sync_lock(base_config.data_dir) as locked:
        if not locked:
            duration_ms = int((time.perf_counter() - started_wall) * 1000)
            return SyncReport(
                status="skipped_locked",
                trigger=trigger,
                started_at=started_iso,
                duration_ms=duration_ms,
                panel_overrides_applied={},
                panel_warnings=(),
                schedule_synced=None,
                sources={},
                total_new_messages=0,
                obsidian_changed=None,
                timeline_refreshed=False,
                timeline_report_id=None,
                ai_requested=False,
                ai_mode="skipped",
                ai_model=None,
                ai_daily_first_completed_today=False,
                backup_dir=None,
                control_panel_path=str(control_panel_path(base_config.generated_dir)),
                dry_run=dry_run,
            )

        config = base_config
        panel_applied: dict[str, Any] = {}
        panel_warnings: tuple[str, ...] = ()
        schedule_synced: str | None = None
        if apply_panel:
            config, panel_applied, panel_warnings, schedule_synced = apply_panel_settings(
                config,
                sync_scheduler=sync_scheduler,
                dry_run=dry_run,
            )
            # 命令行显式覆盖始终高于面板值
            if overrides:
                config = load_sync_config(config.data_dir, overrides={**config.to_dict(), **overrides})

        state = load_sync_state(config.data_dir)

        # 若控制面板暂停了自动同步，仅跳过后台定时触发，仍允许用户手动 `ctm sync`
        if not config.sync_enabled and trigger in {"schedule", "logon"}:
            duration_ms = int((time.perf_counter() - started_wall) * 1000)
            state.last_sync_at = started_iso
            state.last_sync_status = "skipped_disabled"
            state.last_sync_trigger = trigger
            state.last_duration_ms = duration_ms
            if not dry_run:
                save_sync_state(state, config.data_dir)
                sched = get_schedule_status(config).to_dict()
                write_control_panel(config, state, schedule_info=sched, now=current_utc)
            return SyncReport(
                status="skipped_disabled",
                trigger=trigger,
                started_at=started_iso,
                duration_ms=duration_ms,
                panel_overrides_applied=panel_applied,
                panel_warnings=panel_warnings,
                schedule_synced=schedule_synced,
                sources={},
                total_new_messages=0,
                obsidian_changed=None,
                timeline_refreshed=False,
                timeline_report_id=state.last_report_id,
                ai_requested=False,
                ai_mode="skipped",
                ai_model=state.last_ai_summary_model,
                ai_daily_first_completed_today=(state.last_ai_summary_date == today_local),
                backup_dir=None,
                control_panel_path=str(control_panel_path(config.generated_dir)),
                dry_run=dry_run,
            )

        errors: list[str] = []
        source_reports: dict[str, dict[str, Any]] = {}
        total_new_messages = 0

        # 1. 增量导入全部已启用的本地客户端来源
        for source in config.sources:
            try:
                rep = import_session_files(
                    source,
                    config.archive_dir,
                    config.evidence_db,
                    account=config.account,
                    dry_run=dry_run,
                )
                source_reports[source] = asdict(rep)
                total_new_messages += rep.messages_imported
            except Exception as error:
                errors.append(f"导入 {source} 失败: {error}")

        # 1b. 可选 ChatGPT 导出收件箱目录自动导入
        if config.chatgpt_inbox_dir and config.chatgpt_inbox_dir.exists():
            try:
                rep = import_session_files(
                    "chatgpt",
                    config.archive_dir,
                    config.evidence_db,
                    roots=[config.chatgpt_inbox_dir],
                    account=config.account,
                    dry_run=dry_run,
                )
                source_reports["chatgpt"] = asdict(rep)
                total_new_messages += rep.messages_imported
            except Exception as error:
                errors.append(f"导入 chatgpt 收件箱失败: {error}")

        # 2. 检测数据签名变化
        ev_sig = _db_signature(config.evidence_db, "SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM messages")
        task_sig = _db_signature(config.task_db, "SELECT COUNT(*), COALESCE(MAX(revision), 0), COALESCE(MAX(updated_at), '') FROM tasks")
        data_changed = (
            total_new_messages > 0
            or (ev_sig is not None and ev_sig != state.last_evidence_signature)
            or (task_sig is not None and task_sig != state.last_task_signature)
        )

        # 3. 决定本轮是否执行 AI 摘要（每天首次开机/联网自动触发一次）
        if ai_mode == "force":
            run_ai = True
        elif ai_mode == "off":
            run_ai = False
        else:
            run_ai = (
                config.ai_daily_first
                and state.last_ai_summary_date != today_local
                and config.has_ai_backend()
            )

        # 4. 刷新 Obsidian 任务首页与项目快照（存在任务库时执行，自带字节幂等）
        obsidian_changed: bool | None = None
        if config.task_db.is_file():
            try:
                home_rep = generate_task_home(
                    config.task_db,
                    config.generated_dir,
                    handwritten_dir=config.handwritten_dir,
                    repository_root=config.repository_root,
                    project_ids=(config.project_ids or None) if config.scope != "all" else None,
                    scope="all" if config.scope == "all" else None,
                    memory_database=config.memory_db if config.memory_db.is_file() else None,
                    display_timezone=config.display_timezone,
                    dry_run=dry_run,
                )
                obsidian_changed = home_rep.changed
            except Exception as error:
                errors.append(f"刷新 Obsidian 任务视图失败: {error}")

        # 5. 刷新当月时间线报告与活跃度页面（仅在有变化、触发 AI、当月未生成或强制时生成，避免每 15 分钟刷重复版本号）
        timeline_refreshed = False
        report_id = state.last_report_id
        effective_ai_mode = "offline_skipped"
        effective_ai_model: str | None = None
        need_report = (
            config.evidence_db.is_file()
            and config.task_db.is_file()
            and (
                force_report
                or run_ai
                or data_changed
                or state.last_report_month != current_month_label
                or not state.last_report_id
            )
        )
        if need_report and not dry_run:
            try:
                window = resolve_report_window("monthly", year=local_now.year, month=local_now.month)
                tl_rep = generate_timeline_report(
                    config.evidence_db,
                    config.task_db,
                    config.timeline_db,
                    config.generated_dir,
                    window=window,
                    timeline=config.timeline_axis,
                    project_ids=config.project_ids if config.scope != "all" else (),
                    generated_at=started_iso,
                    display_timezone=config.display_timezone,
                    ai_summary=run_ai,
                    ai_base_url=config.resolved_ai_base_url(),
                    ai_model=config.resolved_ai_model(),
                    ai_command=config.resolved_ai_command(),
                )
                timeline_refreshed = True
                report_id = tl_rep.report_id
                effective_ai_mode = str(tl_rep.summary.get("ai_summary_mode") or "offline_deterministic")
                effective_ai_model = str(tl_rep.summary.get("ai_summary_model") or "") or None
                state.last_report_id = report_id
                state.last_report_month = current_month_label
                if run_ai and effective_ai_mode in {"ai_generated", "ai_cached"}:
                    state.last_ai_summary_date = today_local
                    state.last_ai_summary_at = started_iso
                    state.last_ai_summary_mode = effective_ai_mode
                    state.last_ai_summary_model = effective_ai_model
                    state.last_ai_fallback_reason = None
                elif run_ai:
                    # 当天开机若断网降级，不锁定 last_ai_summary_date，留待下次 15 分钟连网自动补跑
                    state.last_ai_summary_mode = effective_ai_mode
                    state.last_ai_fallback_reason = "AI 调用未成功或已降级，将在下次联网同步重试"
            except Exception as error:
                errors.append(f"生成时间线月报失败: {error}")

        # 6. 可选：每日首次自动备份
        backup_dir_str: str | None = None
        if config.auto_backup_daily and state.last_backup_date != today_local and not dry_run:
            try:
                bk = create_backup(
                    config.data_dir,
                    config.backup_root,
                    generated_dir=config.generated_dir if config.generated_dir.is_dir() else None,
                    keep=config.backup_keep,
                    retention_days=config.backup_retention_days,
                )
                backup_dir_str = str(bk.backup_dir)
                state.last_backup_date = today_local
                state.last_backup_dir = backup_dir_str
            except Exception as error:
                errors.append(f"每日自动备份失败: {error}")

        duration_ms = int((time.perf_counter() - started_wall) * 1000)
        final_status = "ok" if not errors else ("partial_error" if source_reports or timeline_refreshed else "error")

        # 7. 更新状态账本与 Obsidian 控制面板
        note_parts: list[str] = []
        if panel_applied:
            note_parts.append(f"吸收面板配置({','.join(sorted(panel_applied))})")
        if timeline_refreshed:
            note_parts.append(f"刷新月报 {report_id}")
        else:
            note_parts.append("无变化跳过月报")
        if backup_dir_str:
            note_parts.append("已每日备份")
        if errors:
            note_parts.append(f"{len(errors)}项告警")

        state.last_sync_at = started_iso
        state.last_sync_status = final_status
        state.last_sync_trigger = trigger
        state.last_duration_ms = duration_ms
        state.last_new_messages = total_new_messages
        if ev_sig is not None:
            state.last_evidence_signature = ev_sig
        if task_sig is not None:
            state.last_task_signature = task_sig
        state.last_sources = source_reports
        run_entry = {
            "at": started_iso,
            "trigger": trigger,
            "status": final_status,
            "new_messages": total_new_messages,
            "ai_mode": effective_ai_mode,
            "duration_ms": duration_ms,
            "note": "；".join(note_parts),
        }
        state.recent_runs = [run_entry, *state.recent_runs][:MAX_RECENT_RUNS]

        sched_dict = get_schedule_status(config).to_dict()
        panel_target = write_control_panel(config, state, schedule_info=sched_dict, now=current_utc, dry_run=dry_run)
        if not dry_run:
            save_sync_state(state, config.data_dir)
            _append_log(
                config.log_path,
                f"[{started_iso}] trigger={trigger} status={final_status} new={total_new_messages} "
                f"ai={effective_ai_mode} report={timeline_refreshed} dur={duration_ms}ms note={run_entry['note']}",
            )
            # 若控制面板刚刚首次创建且任务库存在，刷新一次首页以在导航栏挂出控制面板链接
            if config.task_db.is_file() and obsidian_changed is False:
                try:
                    generate_task_home(
                        config.task_db,
                        config.generated_dir,
                        handwritten_dir=config.handwritten_dir,
                        repository_root=config.repository_root,
                        project_ids=(config.project_ids or None) if config.scope != "all" else None,
                        scope="all" if config.scope == "all" else None,
                        memory_database=config.memory_db if config.memory_db.is_file() else None,
                        display_timezone=config.display_timezone,
                        dry_run=False,
                    )
                except Exception:
                    pass

        return SyncReport(
            status=final_status,
            trigger=trigger,
            started_at=started_iso,
            duration_ms=duration_ms,
            panel_overrides_applied=panel_applied,
            panel_warnings=panel_warnings,
            schedule_synced=schedule_synced,
            sources=source_reports,
            total_new_messages=total_new_messages,
            obsidian_changed=obsidian_changed,
            timeline_refreshed=timeline_refreshed,
            timeline_report_id=report_id,
            ai_requested=run_ai,
            ai_mode=effective_ai_mode,
            ai_model=effective_ai_model,
            ai_daily_first_completed_today=(state.last_ai_summary_date == today_local),
            backup_dir=backup_dir_str,
            control_panel_path=str(panel_target),
            dry_run=dry_run,
            errors=tuple(errors),
        )
