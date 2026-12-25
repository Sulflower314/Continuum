"""Continuum 同步运行状态账本（供无变化跳过、每日首次 AI 去重与控制面板展示）。"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import default_data_dir


STATE_FILENAME = "sync-state.json"
MAX_RECENT_RUNS = 10


def state_file_path(data_dir: Path | str | None = None) -> Path:
    root = Path(data_dir).expanduser() if data_dir is not None else default_data_dir()
    return root / STATE_FILENAME


@dataclass
class SyncState:
    last_sync_at: str | None = None
    last_sync_status: str = "never"  # "ok" | "partial_error" | "error" | "skipped_locked" | "never"
    last_sync_trigger: str | None = None
    last_duration_ms: int = 0
    last_new_messages: int = 0
    last_ai_summary_date: str | None = None
    last_ai_summary_at: str | None = None
    last_ai_summary_mode: str | None = None
    last_ai_summary_model: str | None = None
    last_ai_fallback_reason: str | None = None
    last_backup_date: str | None = None
    last_backup_dir: str | None = None
    last_report_id: str | None = None
    last_report_month: str | None = None
    last_evidence_signature: str | None = None
    last_task_signature: str | None = None
    last_sources: dict[str, dict[str, Any]] = field(default_factory=dict)
    recent_runs: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "last_sync_at": self.last_sync_at,
            "last_sync_status": self.last_sync_status,
            "last_sync_trigger": self.last_sync_trigger,
            "last_duration_ms": self.last_duration_ms,
            "last_new_messages": self.last_new_messages,
            "last_ai_summary_date": self.last_ai_summary_date,
            "last_ai_summary_at": self.last_ai_summary_at,
            "last_ai_summary_mode": self.last_ai_summary_mode,
            "last_ai_summary_model": self.last_ai_summary_model,
            "last_ai_fallback_reason": self.last_ai_fallback_reason,
            "last_backup_date": self.last_backup_date,
            "last_backup_dir": self.last_backup_dir,
            "last_report_id": self.last_report_id,
            "last_report_month": self.last_report_month,
            "last_evidence_signature": self.last_evidence_signature,
            "last_task_signature": self.last_task_signature,
            "last_sources": self.last_sources,
            "recent_runs": self.recent_runs[:MAX_RECENT_RUNS],
        }


def load_sync_state(data_dir: Path | str | None = None) -> SyncState:
    path = state_file_path(data_dir)
    if not path.is_file():
        return SyncState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return SyncState()
    if not isinstance(raw, dict):
        return SyncState()
    return SyncState(
        last_sync_at=raw.get("last_sync_at"),
        last_sync_status=str(raw.get("last_sync_status") or "never"),
        last_sync_trigger=raw.get("last_sync_trigger"),
        last_duration_ms=int(raw.get("last_duration_ms") or 0),
        last_new_messages=int(raw.get("last_new_messages") or 0),
        last_ai_summary_date=raw.get("last_ai_summary_date"),
        last_ai_summary_at=raw.get("last_ai_summary_at"),
        last_ai_summary_mode=raw.get("last_ai_summary_mode"),
        last_ai_summary_model=raw.get("last_ai_summary_model"),
        last_ai_fallback_reason=raw.get("last_ai_fallback_reason"),
        last_backup_date=raw.get("last_backup_date"),
        last_backup_dir=raw.get("last_backup_dir"),
        last_report_id=raw.get("last_report_id"),
        last_report_month=raw.get("last_report_month"),
        last_evidence_signature=raw.get("last_evidence_signature"),
        last_task_signature=raw.get("last_task_signature"),
        last_sources=dict(raw.get("last_sources") or {}) if isinstance(raw.get("last_sources"), dict) else {},
        recent_runs=list(raw.get("recent_runs") or [])[:MAX_RECENT_RUNS] if isinstance(raw.get("recent_runs"), list) else [],
    )


def save_sync_state(state: SyncState, data_dir: Path | str | None = None) -> Path:
    path = state_file_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state.to_dict(), ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".sync-state-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass
        raise
    return path
