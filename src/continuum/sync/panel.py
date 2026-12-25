"""Obsidian 原生 Properties 双向可编辑同步控制面板（零插件可用）。"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ..obsidian.formatters import (
    escape_markdown_text,
    format_local_clock,
    format_local_iso,
    render_yaml_frontmatter,
    resolve_display_timezone,
)
from ..obsidian.views import VIEW_DIR_NAME
from ..sessions.discovery import default_session_roots, normalize_source
from .config import DEFAULT_LOCAL_SOURCES, SyncConfig
from .state import SyncState


CONTROL_PANEL_FILENAME = "控制面板.md"
CONTROL_PANEL_KIND = "control-panel"
_EDITABLE_KEYS = (
    "sync_enabled",
    "sync_interval_minutes",
    "sync_on_logon",
    "ai_daily_first",
    "ai_base_url",
    "ai_model",
    "ai_command",
    "auto_backup_daily",
    "sources",
    "chatgpt_inbox_dir",
    "timeline_axis",
    "display_timezone",
)
_CUSTOM_NOTES_HEADER = "## 个人备注（手写保留区）"
_CUSTOM_NOTES_DEFAULT = (
    "<!-- 可在此标题下方自由记录你的个人同步备注，每次自动刷新控制面板时会完整保留本节内容。 -->\n"
)


def control_panel_path(generated_dir: Path | str) -> Path:
    return Path(generated_dir).expanduser() / VIEW_DIR_NAME / CONTROL_PANEL_FILENAME


def _parse_yaml_scalar(raw: str) -> Any:
    text = raw.strip()
    if text == "" or text.lower() in {"null", "~"}:
        return None
    if text.lower() == "true":
        return True
    if text.lower() == "false":
        return False
    if (text.startswith('"') and text.endswith('"')) or (text.startswith("'") and text.endswith("'")):
        if text.startswith('"'):
            try:
                return json.loads(text)
            except ValueError:
                return text[1:-1]
        return text[1:-1].replace("''", "'")
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_scalar(part) for part in inner.split(",") if part.strip()]
    return text


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """轻量零依赖 YAML Frontmatter 解析（兼容 Obsidian Properties 常见格式）。"""

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---\n"):
        return {}, normalized
    end = normalized.find("\n---\n", 4)
    if end == -1:
        if normalized.endswith("\n---"):
            end = len(normalized) - 4
            body = ""
        else:
            return {}, normalized
    else:
        body = normalized[end + 5 :]
    yaml_lines = normalized[4:end].split("\n")
    data: dict[str, Any] = {}
    current_list_key: str | None = None
    for line in yaml_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if current_list_key is not None and re.match(r"^\s*-\s+", line):
            item_raw = re.sub(r"^\s*-\s+", "", line, count=1)
            value = _parse_yaml_scalar(item_raw)
            if value is not None and str(value).strip() != "":
                data[current_list_key].append(value)
            continue
        current_list_key = None
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        key_name = key.strip()
        if not key_name:
            continue
        val_raw = rest.strip()
        if val_raw == "":
            data[key_name] = []
            current_list_key = key_name
        else:
            data[key_name] = _parse_yaml_scalar(val_raw)
    return data, body


def _extract_custom_notes(body: str) -> str:
    idx = body.find(_CUSTOM_NOTES_HEADER)
    if idx == -1:
        return _CUSTOM_NOTES_DEFAULT
    after = body[idx + len(_CUSTOM_NOTES_HEADER) :].lstrip("\n")
    return after if after.strip() else _CUSTOM_NOTES_DEFAULT


def read_panel_overrides(panel_file: Path | str) -> tuple[dict[str, Any], list[str]]:
    """读取用户在 Obsidian 控制面板顶部 Properties 中调整的配置项。

    返回 (合法配置覆盖字典, 校验警告列表)。如果目标不是 Continuum 控制面板或不存在，返回 ({}, [])。
    """

    path = Path(panel_file)
    if not path.is_file():
        return {}, []
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError:
        return {}, []
    frontmatter, _ = parse_frontmatter(raw_text)
    if str(frontmatter.get("continuum_kind") or "").strip() != CONTROL_PANEL_KIND:
        return {}, []

    overrides: dict[str, Any] = {}
    warnings: list[str] = []

    def _to_bool(key: str, val: Any) -> bool | None:
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            low = val.strip().casefold()
            if low in {"true", "yes", "on", "1"}:
                return True
            if low in {"false", "no", "off", "0"}:
                return False
        warnings.append(f"控制面板字段 {key} 不是有效布尔值，已忽略")
        return None

    for key, cfg_key in (
        ("sync_enabled", "sync_enabled"),
        ("sync_on_logon", "schedule_on_logon"),
        ("ai_daily_first", "ai_daily_first"),
        ("auto_backup_daily", "auto_backup_daily"),
    ):
        if key in frontmatter and frontmatter[key] is not None:
            parsed = _to_bool(key, frontmatter[key])
            if parsed is not None:
                overrides[cfg_key] = parsed

    if "sync_interval_minutes" in frontmatter and frontmatter["sync_interval_minutes"] is not None:
        try:
            minutes = int(frontmatter["sync_interval_minutes"])
            if 1 <= minutes <= 1440:
                overrides["schedule_interval_minutes"] = minutes
            else:
                warnings.append("控制面板 sync_interval_minutes 需在 1 到 1440 之间，已忽略")
        except (TypeError, ValueError):
            warnings.append("控制面板 sync_interval_minutes 不是整数，已忽略")

    if "sources" in frontmatter and isinstance(frontmatter["sources"], list):
        cleaned_sources: list[str] = []
        for item in frontmatter["sources"]:
            text = str(item or "").strip()
            if not text:
                continue
            try:
                norm = normalize_source(text)
                if norm not in cleaned_sources:
                    cleaned_sources.append(norm)
            except ValueError:
                warnings.append(f"控制面板包含未知来源 `{text}`，已忽略")
        if cleaned_sources:
            overrides["sources"] = cleaned_sources

    if "timeline_axis" in frontmatter and frontmatter["timeline_axis"] is not None:
        axis = str(frontmatter["timeline_axis"]).strip().casefold()
        if axis in {"event", "message"}:
            overrides["timeline_axis"] = axis
        else:
            warnings.append("控制面板 timeline_axis 只能是 event 或 message，已忽略")

    for key in ("ai_base_url", "ai_model", "ai_command", "chatgpt_inbox_dir", "display_timezone"):
        if key in frontmatter:
            val = frontmatter[key]
            if val is None or val == [] or str(val).strip() == "":
                overrides[key] = ""
            else:
                overrides[key] = str(val).strip()

    return overrides, warnings


def _probe_local_source_exists(source: str) -> bool:
    try:
        roots = default_session_roots(source)
    except ValueError:
        return False
    return any(root.exists() for root in roots)


def render_control_panel(
    config: SyncConfig,
    state: SyncState,
    *,
    schedule_info: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    existing_custom_notes: str | None = None,
) -> str:
    """渲染 Linear 极简风格的 Obsidian 同步控制面板 Markdown。"""

    tz, tz_label = resolve_display_timezone(config.display_timezone)
    current = (now or datetime.now(timezone.utc)).astimezone(tz)
    today_str = current.strftime("%Y-%m-%d")
    now_iso = current.isoformat(timespec="seconds")

    sched_installed = bool((schedule_info or {}).get("installed"))
    sched_label = (
        f"每 {config.schedule_interval_minutes} 分钟"
        + (" + 开机触发" if config.schedule_on_logon else "")
    )
    if not config.sync_enabled:
        sched_state_text = "已在面板暂停"
    elif sched_installed:
        sched_state_text = "系统计划任务运行中"
    else:
        sched_state_text = "未安装系统定时任务"

    if state.last_ai_summary_date == today_str:
        ai_badge = "今日已完成"
        ai_sub = f"{state.last_ai_summary_model or 'AI'} · {today_str}"
    elif not config.ai_daily_first:
        ai_badge = "已关闭自动触发"
        ai_sub = "可改顶部 ai_daily_first 开启"
    elif not config.has_ai_backend():
        ai_badge = "离线模式（未配模型）"
        ai_sub = "填写 ai_base_url + ai_model 或 ai_command"
    else:
        ai_badge = "待首次同步触发"
        ai_sub = "今天首次联网同步将自动运行"

    status_map = {
        "ok": "正常",
        "partial_error": "部分告警",
        "error": "失败",
        "skipped_locked": "并发跳过",
        "skipped_disabled": "已暂停",
        "never": "尚未同步",
    }
    sync_status_cn = status_map.get(state.last_sync_status, state.last_sync_status)
    last_sync_clock = format_local_clock(state.last_sync_at, state.last_sync_at, tz) if state.last_sync_at else "尚未执行"

    frontmatter = {
        "cssclasses": ["continuum-linear", "table-100"],
        "sync_enabled": config.sync_enabled,
        "sync_interval_minutes": config.schedule_interval_minutes,
        "sync_on_logon": config.schedule_on_logon,
        "ai_daily_first": config.ai_daily_first,
        "ai_base_url": config.ai_base_url or "",
        "ai_model": config.ai_model or "",
        "ai_command": config.ai_command or "",
        "auto_backup_daily": config.auto_backup_daily,
        "sources": list(config.sources),
        "chatgpt_inbox_dir": str(config.chatgpt_inbox_dir) if config.chatgpt_inbox_dir else "",
        "timeline_axis": config.timeline_axis,
        "display_timezone": config.display_timezone or tz_label,
        "continuum_kind": CONTROL_PANEL_KIND,
        "continuum_schema": 3,
        "continuum_generated": True,
        "last_sync_at": format_local_iso(state.last_sync_at, tz) if state.last_sync_at else "",
        "last_sync_status": state.last_sync_status,
        "last_ai_summary_date": state.last_ai_summary_date or "",
        "panel_updated_at": now_iso,
    }

    yaml_header = render_yaml_frontmatter(frontmatter)

    lines = [
        "# 🎛️ Continuum 同步控制面板",
        "",
        "> [!metrics]",
        "> | 指标 | 数值 | 说明 |",
        "> | --- | ---: | --- |",
        f"> | 🔄 同步状态 | {escape_markdown_text(sync_status_cn)} | 上次：{escape_markdown_text(last_sync_clock)} |",
        f"> | ⏱️ 自动计划 | {escape_markdown_text(sched_label)} | {escape_markdown_text(sched_state_text)} |",
        f"> | 🤖 今日 AI 复盘 | {escape_markdown_text(ai_badge)} | {escape_markdown_text(ai_sub)} |",
        f"> | 📥 最近新增 | +{state.last_new_messages} 条 | 耗时 {state.last_duration_ms} ms · 已启用 {len(config.sources)} 个源 |",
        "",
        "> [!nav]",
        "> [[00 首页|🧭 指挥中心]] [[视图/活跃度|🔥 活跃度]] [[视图/时间线.base|📚 时间线表]] [[视图/任务.base|📋 任务看板]] [[覆盖报告|📡 覆盖报告]]",
        "",
        "> [!focus] 直接在本文顶部的 **Obsidian Properties（属性栏）** 即可调整所有同步参数",
        "> 1. 修改顶部开关/数字/列表（例如 `sync_enabled`、`sync_interval_minutes`、`ai_daily_first`、`sources`、`ai_model` 等），无需任何插件。",
        "> 2. 改完后，下次自动同步会自动吸收并更新计划任务；也可以执行下方 `ctm sync apply` 立即生效。",
        "> 3. **安全边界**：API Key 绝不写入笔记或配置文件，请通过系统环境变量 `CONTINUUM_AI_API_KEY` 提供。",
        "",
        "## ⚙️ 控制项说明（顶部属性栏可改）",
        "",
        "| 属性名 | 当前值 | 作用说明 |",
        "| --- | --- | --- |",
        f"| `sync_enabled` | `{'true' if config.sync_enabled else 'false'}` | 自动定时同步总开关；改为 `false` 暂停后台定时同步 |",
        f"| `sync_interval_minutes` | `{config.schedule_interval_minutes}` | 平常自动同步间隔（分钟，默认 15 分钟） |",
        f"| `sync_on_logon` | `{'true' if config.schedule_on_logon else 'false'}` | 开机登录电脑后是否延迟 60 秒自动同步一次 |",
        f"| `ai_daily_first` | `{'true' if config.ai_daily_first else 'false'}` | **每天首次开启电脑/首次联网同步**时自动触发一次 AI 月报复盘；当天后续 15 分钟同步纯离线 |",
        f"| `ai_base_url` | `{escape_markdown_text(config.ai_base_url or '（未填，可由环境变量提供）')}` | 任意 OpenAI 兼容接口地址（如 Ollama / OpenAI / DeepSeek 等） |",
        f"| `ai_model` | `{escape_markdown_text(config.ai_model or '（未填）')}` | AI 摘要使用的模型名 |",
        f"| `ai_command` | `{escape_markdown_text(config.ai_command or '（未填）')}` | 自定义外部 AI 命令（优先于 HTTP 接口，支持 stdin 或 `{{prompt_file}}`） |",
        f"| `auto_backup_daily` | `{'true' if config.auto_backup_daily else 'false'}` | 是否在每天首次同步时顺带执行一次在线 SQLite 备份 |",
        f"| `sources` | `{escape_markdown_text(', '.join(config.sources))}` | 参与一键/自动同步的本地 AI 客户端列表 |",
        f"| `chatgpt_inbox_dir` | `{escape_markdown_text(str(config.chatgpt_inbox_dir) if config.chatgpt_inbox_dir else '（未配置）')}` | 可选导出收件箱目录：放入新的 ChatGPT 官方导出 ZIP 后自动增量导入 |",
        f"| `timeline_axis` | `{escape_markdown_text(config.timeline_axis)}` | 时间线报告时间轴（`event` 或 `message`） |",
        f"| `display_timezone` | `{escape_markdown_text(config.display_timezone or tz_label)}` | 展示与按日分组时区（如 `Asia/Shanghai`、`+08:00`、`UTC`） |",
        "",
        "## ⚡ 一键操作命令",
        "",
        "```powershell",
        "# 1. 立即执行一次全量增量同步（自动吸收本面板改动）",
        "ctm sync",
        "",
        "# 2. 仅应用本面板修改并同步更新系统定时任务",
        "ctm sync apply",
        "",
        "# 3. 立即强制跑一次 AI 月报复盘（不受今日已跑限制）",
        "ctm sync --ai-summary",
        "",
        "# 4. 安装/更新后台定时任务（默认开机触发 + 每 15 分钟静默同步）",
        f"ctm sync schedule install --every {config.schedule_interval_minutes}",
        "",
        "# 5. 查看或卸载定时任务",
        "ctm sync schedule status",
        "ctm sync schedule uninstall",
        "```",
        "",
        "> [!info]- 可选：在 Obsidian 里做成“点一下就同步”的按钮（配合 Shell Commands 插件）",
        "> 如已安装 Obsidian 社区插件 **Shell Commands**，新增两条命令 `ctm sync` 与 `ctm sync apply` 后，可直接绑定到侧边栏、命令面板或在此下方放入 URI 按钮；不装任何插件也可完全正常使用。",
        "",
        "## 📡 来源同步健康度",
        "",
        "| 来源 | 启用 | 本机探测 | 最近文件数 | 最近新增 | 最近重复 | 异常 |",
        "| --- | :---: | :---: | ---: | ---: | ---: | ---: |",
    ]

    all_known_sources = list(DEFAULT_LOCAL_SOURCES)
    for extra in config.sources:
        if extra not in all_known_sources:
            all_known_sources.append(extra)
    for src in all_known_sources:
        enabled = "✅" if src in config.sources else "⏸️"
        detected = "已发现" if _probe_local_source_exists(src) else "未发现目录"
        stat = state.last_sources.get(src) or {}
        files_seen = int(stat.get("files_seen", 0))
        imported = int(stat.get("messages_imported", 0))
        dups = int(stat.get("duplicates", 0))
        failed = int(stat.get("failed_count", 0)) + int(stat.get("unreadable_files", 0))
        lines.append(f"| `{src}` | {enabled} | {detected} | {files_seen} | +{imported} | {dups} | {failed} |")

    if config.chatgpt_inbox_dir:
        cg_stat = state.last_sources.get("chatgpt") or {}
        cg_detected = "已发现" if config.chatgpt_inbox_dir.exists() else "目录不存在"
        lines.append(
            f"| `chatgpt` (收件箱) | ✅ | {cg_detected} | {int(cg_stat.get('files_seen', 0))} | "
            f"+{int(cg_stat.get('messages_imported', 0))} | {int(cg_stat.get('duplicates', 0))} | "
            f"{int(cg_stat.get('failed_count', 0))} |"
        )

    lines.extend(
        [
            "",
            "## 🕒 最近同步记录",
            "",
        ]
    )
    if not state.recent_runs:
        lines.append("- 尚未运行过 `ctm sync`。")
    else:
        lines.extend(
            [
                "| 时间（本地） | 触发方式 | 状态 | 新增消息 | AI 摘要 | 耗时 | 说明 |",
                "| --- | --- | --- | ---: | --- | ---: | --- |",
            ]
        )
        for run in state.recent_runs[:10]:
            at_str = format_local_clock(run.get("at"), run.get("at"), tz) if run.get("at") else "—"
            trigger = escape_markdown_text(str(run.get("trigger") or "manual"))
            st = escape_markdown_text(status_map.get(str(run.get("status") or ""), str(run.get("status") or "")))
            new_cnt = int(run.get("new_messages") or 0)
            ai_mode = escape_markdown_text(str(run.get("ai_mode") or "offline"))
            dur = int(run.get("duration_ms") or 0)
            note = escape_markdown_text(str(run.get("note") or "—"))
            lines.append(f"| {at_str} | `{trigger}` | {st} | +{new_cnt} | `{ai_mode}` | {dur} ms | {note} |")

    notes_body = (existing_custom_notes if existing_custom_notes is not None else _CUSTOM_NOTES_DEFAULT).rstrip("\n")
    lines.extend(
        [
            "",
            _CUSTOM_NOTES_HEADER,
            "",
            notes_body,
            "",
        ]
    )

    return f"{yaml_header}\n" + "\n".join(lines)


def write_control_panel(
    config: SyncConfig,
    state: SyncState,
    *,
    schedule_info: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
) -> Path:
    """安全写入/更新控制面板：允许用户改 Properties 和个人备注区，但拒绝覆盖非控制面板的手写文件。"""

    target = control_panel_path(config.generated_dir)
    custom_notes: str | None = None
    if target.exists():
        existing = target.read_text(encoding="utf-8")
        fm, body = parse_frontmatter(existing)
        if str(fm.get("continuum_kind") or "").strip() != CONTROL_PANEL_KIND:
            raise ValueError(f"目标控制面板文件不是 Continuum 控制面板，拒绝覆盖: {target}")
        custom_notes = _extract_custom_notes(body)

    rendered = render_control_panel(
        config,
        state,
        schedule_info=schedule_info,
        now=now,
        existing_custom_notes=custom_notes,
    )
    if dry_run:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".control-panel-", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass
        raise
    return target
