import { invoke, isTauri } from "@tauri-apps/api/core";
import { mockCards, mockConfig, mockOverview, mockTasks } from "./mock";
import type {
  ActionResult,
  AnalyticsEnvelope,
  ControlPanelConfig,
  DashboardFilter,
  DashboardPayload,
  KeywordEvidenceHit,
  MemoryCard,
  OverviewPayload,
  ProjectSummary,
  ReportDetail,
  ReportListItem,
  ReportPeriod,
  ReviewRequest,
  TaskHandoff,
  TaskItem,
} from "./types";

/** 是否运行在真实 Tauri 桌面环境中；否则使用内置示例数据降级预览。 */
export const native = isTauri();

function delay<T>(value: T, ms = 220): Promise<T> {
  return new Promise((resolve) => setTimeout(() => resolve(value), ms));
}

export async function getOverview(): Promise<OverviewPayload> {
  if (native) return invoke<OverviewPayload>("get_overview");
  return delay(mockOverview());
}

export async function listMemoryScopes(): Promise<string[]> {
  if (native) return invoke<string[]>("list_memory_scopes");
  return Array.from(new Set(mockCards.map((c) => c.scope))).sort();
}

export async function listMemoryCards(
  status: string | null,
  scope: string | null,
  limit: number,
): Promise<MemoryCard[]> {
  if (native) {
    return invoke<MemoryCard[]>("list_memory_cards", { status, scope, limit });
  }
  const filtered = mockCards.filter((card) => {
    const statusOk =
      status === null
        ? true
        : status === "review_queue"
          ? card.status === "pending" || card.status === "disputed"
          : card.status === status;
    const scopeOk = scope === null || card.scope === scope;
    return statusOk && scopeOk;
  });
  return delay(filtered.slice(0, limit));
}

export async function reviewMemoryCard(req: ReviewRequest): Promise<MemoryCard> {
  if (native) return invoke<MemoryCard>("review_memory_card", { req });
  const card = mockCards.find((c) => c.memory_id === req.memory_id);
  if (!card) throw new Error(`未找到记忆: ${req.memory_id}`);
  if (card.revision !== req.expected_revision) {
    throw new Error(`版本冲突：当前版本为 ${card.revision}`);
  }
  if (req.edited_content && req.edited_content.trim()) {
    card.content = req.edited_content.trim();
  }
  card.status =
    req.action === "approve"
      ? "approved"
      : req.action === "reject"
        ? "rejected"
        : "retracted";
  card.revision += 1;
  card.updated_at = new Date().toISOString();
  return delay({ ...card });
}

export async function listTasks(status: string | null): Promise<TaskItem[]> {
  if (native) return invoke<TaskItem[]>("list_tasks", { status });
  const items =
    status === null ? [...mockTasks] : mockTasks.filter((t) => t.status === status);
  return delay(items);
}

export async function getTaskHandoff(taskId: string): Promise<TaskHandoff | null> {
  if (native) return invoke<TaskHandoff | null>("get_task_handoff", { taskId });
  const task = mockTasks.find((t) => t.task_id === taskId);
  if (!task) return delay(null);
  let md = `接手 Continuum 任务 \`${task.task_id}\`（项目 \`${task.project_id}\`，状态 \`${task.status}\`，版本 v${task.revision}）\n\n- 目标：${task.goal}\n`;
  if (task.next_action) md += `- 下一步：${task.next_action}\n`;
  if (task.blocker) md += `- 阻塞项：${task.blocker}\n`;
  return delay({ task, summary_markdown: md });
}

export async function getControlConfig(): Promise<ControlPanelConfig> {
  if (native) return invoke<ControlPanelConfig>("get_control_config");
  return delay({ ...mockConfig });
}

export async function saveControlConfig(
  config: ControlPanelConfig,
): Promise<ControlPanelConfig> {
  if (native) return invoke<ControlPanelConfig>("save_control_config", { config });
  Object.assign(mockConfig, config);
  return delay({ ...mockConfig });
}

export async function runSyncNow(withAi: boolean): Promise<ActionResult> {
  if (native) return invoke<ActionResult>("run_sync_now", { withAi });
  return delay({
    ok: true,
    message: withAi ? "已完成同步与 AI 复盘" : "已完成轻量小同步（离线）",
    detail: "预览模式：未执行真实同步。",
  });
}

export async function runExtractNow(limit: number): Promise<ActionResult> {
  if (native) return invoke<ActionResult>("run_extract_now", { limit });
  return delay({
    ok: true,
    message: "已提炼最新候选卡片进入待审核队列",
    detail: "预览模式：未执行真实提炼。",
  });
}

export async function runGraphNow(): Promise<ActionResult> {
  if (native) return invoke<ActionResult>("run_graph_now");
  const summary = "预览模式：未运行 Hindsight，示例快照保持不变。";
  mockConfig.last_graph_run_at = new Date().toISOString();
  mockConfig.last_graph_run_summary = summary;
  return delay({
    ok: true,
    message: "Hindsight 深度图谱整理完成，已自动关闭释放内存",
    detail: summary,
  });
}

export async function listProjects(): Promise<ProjectSummary[]> {
  if (native) return invoke<ProjectSummary[]>("list_projects");
  return delay([
    { project_id: "project:d:/continuum", label: "Continuum", messages: 842, sessions: 48, last_active: "2026-12-27" },
    { project_id: "personal", label: "个人对话", messages: 326, sessions: 35, last_active: "2026-12-27" },
    { project_id: "project:d:/agentcast", label: "agentcast", messages: 210, sessions: 18, last_active: "2026-12-26" },
  ]);
}

export async function getDashboardSnapshot(
  filter: DashboardFilter,
): Promise<AnalyticsEnvelope<DashboardPayload>> {
  if (native) {
    return invoke<AnalyticsEnvelope<DashboardPayload>>("get_dashboard_snapshot", { filter });
  }
  const daily = Array.from({ length: 30 }, (_, i) => {
    const day = String(i + 1).padStart(2, "0");
    const msgs = ((i * 19 + 11) % 64) + (i % 4 === 0 ? 0 : 8);
    return {
      date: `2026-12-${day}`,
      messages: msgs,
      user_messages: Math.round(msgs * 0.48),
      assistant_messages: msgs - Math.round(msgs * 0.48),
      sessions: Math.max(1, Math.round(msgs / 12)),
      input_tokens: msgs * 180,
      output_tokens: msgs * 420,
      level: msgs === 0 ? 0 : msgs < 18 ? 1 : msgs < 36 ? 2 : msgs < 52 ? 3 : 4,
    };
  });
  const hourly = Array.from({ length: 24 }, (_, h) => ({
    hour: h,
    messages: h >= 9 && h <= 23 ? ((h * 13) % 45) + 12 : h <= 2 ? 16 : 2,
    user_messages: h >= 9 && h <= 23 ? ((h * 7) % 20) + 5 : h <= 2 ? 7 : 1,
  }));
  const weekdays = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"].map((label, weekday) => ({
    weekday,
    label,
    messages: 120 + ((weekday * 37) % 110),
    user_messages: 52 + ((weekday * 19) % 45),
  }));
  return delay({
    generated_at: new Date().toISOString(),
    coverage: "complete",
    stale: false,
    warnings: [],
    data: {
      range: filter.range,
      project_id: filter.project_id,
      total_messages: 1378,
      user_messages: 612,
      assistant_messages: 766,
      total_sessions: 101,
      active_days: 24,
      top_source: "Codex CLI",
      daily,
      sources: [
        { source: "codex", label: "Codex CLI", messages: 720, user_messages: 310, sessions: 46, input_tokens: 180000, output_tokens: 410000, share_percent: 52.2 },
        { source: "antigravity", label: "Antigravity", messages: 340, user_messages: 155, sessions: 26, input_tokens: 92000, output_tokens: 215000, share_percent: 24.7 },
        { source: "chatgpt", label: "ChatGPT 网页", messages: 190, user_messages: 92, sessions: 19, input_tokens: 45000, output_tokens: 112000, share_percent: 13.8 },
        { source: "codebuddy", label: "CodeBuddy", messages: 128, user_messages: 55, sessions: 10, input_tokens: 34000, output_tokens: 82000, share_percent: 9.3 },
      ],
      hourly,
      weekdays,
      keywords: [
        { word: "Rust", count: 86, weight: 1.0 },
        { word: "SQLite", count: 72, weight: 0.84 },
        { word: "Tauri", count: 61, weight: 0.71 },
        { word: "Continuum", count: 58, weight: 0.67 },
        { word: "Hindsight", count: 44, weight: 0.51 },
        { word: "Obsidian", count: 39, weight: 0.45 },
        { word: "看板", count: 35, weight: 0.41 },
        { word: "卡片", count: 31, weight: 0.36 },
        { word: "同步", count: 28, weight: 0.33 },
        { word: "Kimi", count: 24, weight: 0.28 },
      ],
      usage: {
        cc_switch_available: true,
        exact_requests: 642,
        exact_input_tokens: 1842000,
        exact_output_tokens: 492000,
        exact_cache_read_tokens: 1260000,
        exact_cache_creation_tokens: 94000,
        exact_total_tokens: 2334000,
        exact_cost_usd: 14.82,
        estimated_input_tokens: 45000,
        estimated_output_tokens: 112000,
        estimated_total_tokens: 157000,
        estimation_note: "未走 CC Switch 代理的平台按文本保守估算",
        dedup_warnings: [],
        by_model: [
          { model: "gpt-6.3-astra", provider_id: "sub2api", app_type: "codex", requests: 280, input_tokens: 920000, output_tokens: 240000, cache_read_tokens: 680000, cache_creation_tokens: 40000, cost_usd: 8.45, avg_latency_ms: 2150 },
          { model: "kimi-k3.2-flash", provider_id: "codebuddy", app_type: "codebuddy", requests: 212, input_tokens: 540000, output_tokens: 142000, cache_read_tokens: 390000, cache_creation_tokens: 22000, cost_usd: 2.15, avg_latency_ms: 1420 },
        ],
        daily_usage: daily.slice(-14).map((d) => ({
          date: d.date,
          exact_tokens: d.input_tokens + d.output_tokens,
          exact_cost_usd: Number(((d.input_tokens + d.output_tokens) * 0.000004).toFixed(2)),
          exact_requests: Math.max(1, Math.round(d.messages / 2)),
          estimated_tokens: Math.round(d.input_tokens * 0.25),
        })),
      },
      rhythm: {
        peak_hour: 21,
        late_night_messages: 46,
        late_night_ratio: 7.5,
        focus_sessions_count: 68,
        avg_focus_minutes: 24.6,
        baseline_ready: true,
        insight_text: "最近 24 个活跃日中，你的高频互动集中在 21:00 左右，平均每段连续专注约 24.6 分钟，深夜（23:00–05:00）占比 7.5%，作息整体平稳。",
      },
      latest_daily_report: {
        period: "daily",
        key: "2026-12-27",
        label: "2026-12-27 日报",
        messages: 56,
        user_messages: 26,
        assistant_messages: 30,
        sessions: 5,
        input_tokens: 12400,
        output_tokens: 28900,
        total_tokens: 41300,
        sources: [["Codex CLI", 30], ["Antigravity", 26]],
        workspaces: [["Continuum", 48], ["个人对话", 8]],
        highlights: [
          { title: "完成 Continuum Rust 增量统计仓与桌面数据看板方案", summary: "Antigravity · 26 条消息", source: "Antigravity", workspace: "Continuum", time: "2026-12-27 15:38", message_count: 26 },
        ],
        saved_version: null,
        saved_generated_at: null,
        saved_markdown: null,
      },
      latest_monthly_report: {
        period: "monthly",
        key: "2026-12",
        label: "2026-12 月报",
        messages: 1378,
        user_messages: 612,
        assistant_messages: 766,
        sessions: 101,
        input_tokens: 351000,
        output_tokens: 819000,
        total_tokens: 1170000,
        sources: [["Codex CLI", 720], ["Antigravity", 340]],
        workspaces: [["Continuum", 842], ["个人对话", 326]],
        highlights: [],
        saved_version: 2,
        saved_generated_at: "2026-12-27T08:00:00Z",
        saved_markdown: null,
      },
    },
  });
}

export async function searchKeywordEvidence(
  keyword: string,
  filter: DashboardFilter,
  limit = 40,
): Promise<KeywordEvidenceHit[]> {
  if (native) {
    return invoke<KeywordEvidenceHit[]>("search_keyword_evidence", { keyword, filter, limit });
  }
  return delay([
    {
      evidence_id: "ev-demo-1",
      source: "antigravity",
      source_label: "Antigravity",
      project_id: "project:d:/continuum",
      event_time: "2026-12-27T07:38:00Z",
      role: "user",
      snippet: `讨论把 ${keyword} 作为 Continuum 桌面端数据看板的核心能力之一。`,
      full_content: `讨论把 ${keyword} 作为 Continuum 桌面端数据看板的核心能力之一，保持低内存、毫秒级响应与可回查原文。`,
    },
  ]);
}

export async function refreshAnalyticsNow(): Promise<ActionResult> {
  if (native) return invoke<ActionResult>("refresh_analytics_now");
  return delay({ ok: true, message: "预览模式：统计仓已是最新", detail: null }, 300);
}

export async function listReports(period: ReportPeriod, limit = 60): Promise<ReportListItem[]> {
  if (native) return invoke<ReportListItem[]>("list_reports", { period, limit });
  if (period === "annual") {
    return delay([{ period: "annual", key: "2026", label: "2026 年报", messages: 16790, sessions: 920, total_tokens: 12450000, has_saved_report: true, latest_version: 1, generated_at: "2026-12-27T01:00:00Z" }]);
  }
  if (period === "monthly") {
    return delay([{ period: "monthly", key: "2026-12", label: "2026-12 月报", messages: 1378, sessions: 101, total_tokens: 1170000, has_saved_report: true, latest_version: 2, generated_at: "2026-12-27T08:00:00Z" }]);
  }
  return delay([{ period: "daily", key: "2026-12-27", label: "2026-12-27 日报", messages: 56, sessions: 5, total_tokens: 41300, has_saved_report: false, latest_version: null, generated_at: null }]);
}

export async function getReportDetail(period: ReportPeriod, key: string): Promise<ReportDetail> {
  if (native) return invoke<ReportDetail>("get_report_detail", { period, key });
  return delay({
    period,
    key,
    label: `${key} ${period === "daily" ? "日报" : period === "annual" ? "年报" : "月报"}`,
    messages: 56,
    user_messages: 26,
    assistant_messages: 30,
    sessions: 5,
    input_tokens: 12400,
    output_tokens: 28900,
    total_tokens: 41300,
    sources: [["Codex CLI", 30], ["Antigravity", 26]],
    workspaces: [["Continuum", 48], ["个人对话", 8]],
    highlights: [
      { title: "升级 Continuum 桌面数据看板", summary: "Antigravity · 26 条消息", source: "Antigravity", workspace: "Continuum", time: "2026-12-27 15:38", message_count: 26 },
    ],
    saved_version: period === "daily" ? null : 1,
    saved_generated_at: period === "daily" ? null : "2026-12-27T08:00:00Z",
    saved_markdown: period === "daily" ? null : "# 2026-12 月报\n\n已完成 Continuum Rust 增量统计仓与桌面端核心升级。",
  });
}

export async function generateReportNow(
  period: ReportPeriod,
  year: number,
  month: number | null,
  withAi: boolean,
): Promise<ActionResult> {
  if (native) {
    return invoke<ActionResult>("generate_report_now", { period, year, month, withAi });
  }
  return delay({ ok: true, message: `预览模式：已生成 ${year}${month ? `-${String(month).padStart(2, "0")}` : ""} 报告`, detail: null }, 400);
}
