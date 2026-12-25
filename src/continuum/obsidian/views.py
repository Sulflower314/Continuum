"""Obsidian 原生 Bases (.base) 动态视图与活跃度（热力图 + Chart.js 交互趋势图）生成器。"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Mapping, Sequence

from .formatters import escape_markdown_text, wrap_v2_markdown

VIEW_DIR_NAME = "视图"
BASE_MARKER_RE = re.compile(rb"^# continuum:([a-z0-9-]+):v1 sha256=([0-9a-f]{64})$")


def wrap_base_view(kind: str, yaml_body: str) -> str:
    """为 Obsidian 原生 .base YAML 文件添加首行 SHA-256 防覆盖注释。"""

    normalized = yaml_body.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.endswith("\n"):
        normalized += "\n"
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"# continuum:{kind}:v1 sha256={digest}\n{normalized}"


def detect_base_view_kind(content: bytes) -> str | None:
    first_line, sep, body = content.partition(b"\n")
    if not sep:
        return None
    match = BASE_MARKER_RE.fullmatch(first_line)
    if match is not None and hashlib.sha256(body).hexdigest().encode("ascii") == match.group(2):
        return match.group(1).decode("ascii")
    return None


def render_tasks_base() -> str:
    """生成任务动态看板/表格（Obsidian 原生 Bases）。"""

    body = """\
filters:
  and:
    - continuum_kind == "task-page"
properties:
  status_display:
    displayName: 状态
  status_raw:
    displayName: 细状态
  project_id:
    displayName: 项目
  goal:
    displayName: 目标
  next_action:
    displayName: 下一步
  blocker:
    displayName: 阻塞
  local_updated_at:
    displayName: 最近更新
  display_name:
    displayName: 编号
views:
  - type: table
    name: 活跃任务
    filters:
      and:
        - status_display == "active"
    order:
      - file.name
      - status_raw
      - project_id
      - next_action
      - blocker
      - local_updated_at
  - type: table
    name: 全部任务
    order:
      - file.name
      - status_display
      - project_id
      - goal
      - local_updated_at
      - display_name
  - type: table
    name: 已完成
    filters:
      and:
        - status_display == "completed"
    order:
      - file.name
      - project_id
      - goal
      - local_updated_at
"""
    return wrap_base_view("base-view", body)


def render_projects_base() -> str:
    """生成项目动态总表（Obsidian 原生 Bases）。"""

    body = """\
filters:
  and:
    - continuum_kind == "project-page"
properties:
  project_id:
    displayName: 项目
  status_display:
    displayName: 状态
  task_count:
    displayName: 任务总数
  active_count:
    displayName: 活跃
  blocked_count:
    displayName: 阻塞
  completed_count:
    displayName: 已完成
  local_updated_at:
    displayName: 最近更新
views:
  - type: table
    name: 全部项目
    order:
      - file.name
      - status_display
      - active_count
      - blocked_count
      - completed_count
      - task_count
      - local_updated_at
"""
    return wrap_base_view("base-view", body)


def render_timeline_base() -> str:
    """生成时间线月报与按日明细动态视图（Obsidian 原生 Bases）。"""

    body = """\
filters:
  or:
    - continuum_kind == "timeline-report"
    - continuum_kind == "timeline-day"
properties:
  period:
    displayName: 周期
  local_date:
    displayName: 日期
  message_count:
    displayName: 有效消息
  session_count:
    displayName: 会话数
  active_days:
    displayName: 活跃天数
  ai_summary_mode:
    displayName: 摘要模式
  generated_at:
    displayName: 生成时间
views:
  - type: table
    name: 月度与年度报告
    filters:
      and:
        - continuum_kind == "timeline-report"
    order:
      - file.name
      - period
      - message_count
      - session_count
      - active_days
      - ai_summary_mode
      - generated_at
  - type: table
    name: 按日活跃明细
    filters:
      and:
        - continuum_kind == "timeline-day"
    order:
      - local_date
      - file.name
      - message_count
      - session_count
"""
    return wrap_base_view("base-view", body)


def render_activity_page(
    *,
    generated_at: str,
    display_timezone: str,
    daily_rows: Sequence[Mapping[str, object]] = (),
    latest_report_id: str | None = None,
) -> str:
    """生成活跃度页面：等高 KPI 指标卡 + 热力日历 + Chart.js 交互趋势图 + 零插件保底表格。"""

    total_messages = sum(int(row.get("message_count", 0)) for row in daily_rows)
    total_sessions = sum(int(row.get("session_count", 0)) for row in daily_rows)
    active_days = len(daily_rows)
    peak_row = max(daily_rows, key=lambda r: int(r.get("message_count", 0)), default=None)
    peak_date = str(peak_row["local_date"])[5:] if peak_row else "—"
    peak_sub = f"单日 {int(peak_row['message_count']):,} 条" if peak_row else "暂无记录"

    frontmatter = {
        "cssclasses": ["continuum-linear", "table-100"],
        "continuum_kind": "activity-view",
        "continuum_schema": 3,
        "continuum_generated": True,
        "generated_at": generated_at,
        "display_timezone": display_timezone,
        "active_days": active_days,
        "total_messages": total_messages,
        "latest_report_id": latest_report_id or "",
    }

    lines = [
        "# 🔥 活跃度总览",
        "",
        "> [!metrics]",
        "> | 指标 | 数值 | 说明 |",
        "> | --- | ---: | --- |",
        f"> | 📅 活跃天数 | {active_days} | 有记录的本地日期 |",
        f"> | 💬 有效消息 | {total_messages:,} | 去重后总计 |",
        f"> | 🧵 累计会话 | {total_sessions} | 按日会话计数 |",
        f"> | ⚡ 最高峰值 | {escape_markdown_text(peak_date)} | {escape_markdown_text(peak_sub)} |",
        "",
    ]

    if latest_report_id:
        lines.extend(
            [
                "> [!nav]",
                f"> [[00 首页|🧭 指挥中心]] [[报告/时间线/{latest_report_id}|🗓️ 最新月报]] [[视图/时间线.base|📚 时间线表]] [[视图/任务.base|📋 任务看板]]",
                "",
            ]
        )
    else:
        lines.extend(
            [
                "> [!nav]",
                "> [[00 首页|🧭 指挥中心]] [[视图/任务.base|📋 任务看板]] [[视图/时间线.base|📚 时间线表]]",
                "",
            ]
        )

    year_value = str(daily_rows[-1].get("local_date", ""))[:4] if daily_rows else "2026"
    static_entries_payload = [
        {
            "date": str(row.get("local_date", ""))[:10],
            "count": int(row.get("message_count", 0)),
        }
        for row in daily_rows
        if len(str(row.get("local_date", ""))) >= 10
    ]
    static_entries_json = json.dumps(static_entries_payload, ensure_ascii=False)
    lines.extend(
        [
            "## 🟩 年度热力日历",
            "",
            "```dataviewjs",
            "const fmtDate = (val) => {",
            "  if (!val) return '';",
            "  if (typeof val.toFormat === 'function') return val.toFormat('yyyy-MM-dd');",
            "  const s = String(val).trim();",
            "  return /^\\d{4}-\\d{2}-\\d{2}/.test(s) ? s.slice(0, 10) : '';",
            "};",
            "const toLevel = (cnt) => cnt >= 400 ? 5 : cnt >= 180 ? 4 : cnt >= 60 ? 3 : cnt >= 20 ? 2 : 1;",
            f"const staticRows = {static_entries_json};",
            "const byDate = new Map();",
            "for (const row of staticRows) {",
            "  if (row.date) byDate.set(row.date, { count: Number(row.count || 0), ts: '' });",
            "}",
            "try {",
            "  for (const p of dv.pages()) {",
            "    const fm = p.file?.frontmatter || {};",
            "    const kind = fm.continuum_kind || p.continuum_kind || p['continuum-kind'];",
            "    if (kind !== 'timeline-day') continue;",
            "    const d = fmtDate(fm.local_date ?? p.local_date ?? p['local-date']);",
            "    if (!d) continue;",
            "    const cnt = Number(fm.message_count ?? p.message_count ?? p['message-count'] ?? 0);",
            "    const ts = String(fm.generated_at ?? p.generated_at ?? '');",
            "    const prev = byDate.get(d);",
            "    if (!prev || ts >= prev.ts) byDate.set(d, { count: cnt, ts });",
            "  }",
            "} catch (e) {}",
            "const entries = Array.from(byDate.entries()).map(([d, info]) => ({",
            "  date: d,",
            "  intensity: toLevel(info.count),",
            "  color: 'linear',",
            "  content: ''",
            "}));",
            "const calendarData = {",
            f"  year: {year_value if year_value.isdigit() else 2026},",
            "  colors: { linear: ['#1e3a5f', '#2563eb', '#6366f1', '#8b5cf6', '#c084fc'] },",
            "  showCurrentDayBorder: true,",
            "  defaultEntryIntensity: 1,",
            "  intensityScaleStart: 1,",
            "  intensityScaleEnd: 5,",
            "  entries",
            "};",
            "if (typeof renderHeatmapCalendar === 'function') {",
            "  renderHeatmapCalendar(this.container, calendarData);",
            "} else {",
            "  dv.paragraph('请先启用 Dataview 与 Heatmap Calendar 插件；也可直接查看下方图表与统计表。');",
            "}",
            "```",
            "",
        ]
    )

    # Obsidian Charts (Chart.js) 交互式每日趋势面积折线图
    if daily_rows:
        chart_labels = ", ".join(f'"{str(r.get("local_date", ""))[5:]}"' for r in daily_rows)
        chart_msgs = ", ".join(str(int(r.get("message_count", 0))) for r in daily_rows)
        chart_sess = ", ".join(str(int(r.get("session_count", 0))) for r in daily_rows)
        lines.extend(
            [
                "## 📈 每日交互趋势",
                "",
                "```chart",
                "type: line",
                f"labels: [{chart_labels}]",
                "series:",
                "  - title: 有效消息数",
                f"    data: [{chart_msgs}]",
                "  - title: 会话数",
                f"    data: [{chart_sess}]",
                "tension: 0.35",
                "width: 100%",
                "labelColors: false",
                "fill: true",
                "beginAtZero: true",
                "legendPosition: top",
                "```",
                "",
            ]
        )

    lines.extend(["## 📋 每日活跃统计", ""])
    if not daily_rows:
        lines.append("- 尚未生成时间线报告；运行 `ctm timeline report` 后此处将自动填充每日活跃度。")
    else:
        lines.extend(
            [
                "| 日期（本地） | 有效消息 | 会话数 | 活跃条 | 主要来源 | 明细 |",
                "| --- | ---: | ---: | --- | --- | --- |",
            ]
        )
        max_count = max((int(r.get("message_count", 0)) for r in daily_rows), default=1) or 1
        for row in daily_rows:
            date_str = str(row.get("local_date", ""))
            msg_count = int(row.get("message_count", 0))
            sess_count = int(row.get("session_count", 0))
            sources = escape_markdown_text(str(row.get("top_sources", "")))
            link = str(row.get("day_link", "")).replace("|", "\\|")
            bar_len = max(1, round((msg_count / max_count) * 10))
            bar = "█" * bar_len
            lines.append(f"| {date_str} | {msg_count} | {sess_count} | `{bar}` | {sources} | {link} |")

    return wrap_v2_markdown("activity-view", frontmatter, "\n".join(lines))
