/** 与 crates/ctm-core 及 app/src-tauri/src/lib.rs 的序列化字段一一对应（struct 内部保持 Rust snake_case）。 */

export interface EvidenceSnippet {
  evidence_id: string;
  version: number;
  source: string | null;
  event_time: string | null;
  content: string | null;
}

export interface GraphSnapshot {
  memory_id: string;
  entities: string[];
  related_memory_ids: string[];
  insight: string | null;
  updated_at: string;
}

export interface MemoryCard {
  memory_id: string;
  content: string;
  subject: string;
  predicate: string;
  value: string;
  kind: string;
  scope: string;
  sensitivity: string;
  confidence: number;
  valid_from: string | null;
  valid_to: string | null;
  status: string;
  revision: number;
  hindsight_ref: string | null;
  created_at: string;
  updated_at: string;
  evidence: EvidenceSnippet[];
  graph_snapshot: GraphSnapshot | null;
}

export interface MemoryStats {
  pending: number;
  disputed: number;
  approved: number;
  rejected: number;
  retracted: number;
  superseded: number;
  total: number;
}

export interface ContinuumPaths {
  data_dir: string;
  evidence_db: string;
  tasks_db: string;
  memory_db: string;
  timeline_db: string;
  analytics_db?: string;
  cc_switch_db?: string | null;
  sync_config: string;
  control_config: string;
}

export type SearchEngineMode = "builtin_local" | "hindsight_external";
export type GraphSchedule = "manual_only" | "daily_first_summary" | "weekly";

export interface ControlPanelConfig {
  sync_enabled: boolean;
  sync_interval_minutes: number;
  sync_on_logon: boolean;
  ai_daily_summary: boolean;
  default_search_engine: SearchEngineMode;
  hindsight_enabled: boolean;
  hindsight_url: string;
  hindsight_llm_provider: string;
  hindsight_schedule: GraphSchedule;
  hindsight_auto_shutdown: boolean;
  last_graph_run_at: string | null;
  last_graph_run_summary: string | null;
  obsidian_generated_dir: string | null;
}

export interface OverviewPayload {
  version: string;
  paths: ContinuumPaths;
  memory_stats: MemoryStats;
  tasks_count: number;
  blocked_tasks_count: number;
  control_config: ControlPanelConfig;
  hindsight_running: boolean;
}

export interface TaskItem {
  task_id: string;
  project_id: string;
  goal: string;
  status: string;
  next_action: string | null;
  blocker: string | null;
  owner: string | null;
  revision: number;
  created_at: string;
  updated_at: string;
}

export interface TaskHandoff {
  task: TaskItem;
  summary_markdown: string;
}

export interface ActionResult {
  ok: boolean;
  message: string;
  detail: string | null;
}

/** review_memory_card 的 req 参数：内部字段保持 Rust snake_case。 */
export interface ReviewRequest {
  memory_id: string;
  action: "approve" | "reject" | "retract";
  expected_revision: number;
  reason: string | null;
  edited_content: string | null;
}

export type CardFilterStatus = "review_queue" | "approved" | "rejected";

export type DateRangeKey = "7d" | "30d" | "90d" | "year" | "all";
export type ReportPeriod = "daily" | "monthly" | "annual";

export interface DashboardFilter {
  project_id: string | null;
  range: DateRangeKey;
  sources: string[];
  activity_role: "user" | "all";
}

export interface ProjectSummary {
  project_id: string;
  label: string;
  messages: number;
  sessions: number;
  last_active: string | null;
}

export interface DailyActivity {
  date: string;
  messages: number;
  user_messages: number;
  assistant_messages: number;
  sessions: number;
  input_tokens: number;
  output_tokens: number;
  level: number;
}

export interface SourceUsage {
  source: string;
  label: string;
  messages: number;
  user_messages: number;
  sessions: number;
  input_tokens: number;
  output_tokens: number;
  share_percent: number;
}

export interface HourBucket {
  hour: number;
  messages: number;
  user_messages: number;
}

export interface WeekdayBucket {
  weekday: number;
  label: string;
  messages: number;
  user_messages: number;
}

export interface KeywordItem {
  word: string;
  count: number;
  weight: number;
}

export interface ModelUsageItem {
  model: string;
  provider_id: string;
  app_type: string;
  requests: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_creation_tokens: number;
  cost_usd: number;
  avg_latency_ms: number;
}

export interface DailyUsagePoint {
  date: string;
  exact_tokens: number;
  exact_cost_usd: number;
  exact_requests: number;
  estimated_tokens: number;
}

export interface UsageBreakdown {
  cc_switch_available: boolean;
  exact_requests: number;
  exact_input_tokens: number;
  exact_output_tokens: number;
  exact_cache_read_tokens: number;
  exact_cache_creation_tokens: number;
  exact_total_tokens: number;
  exact_cost_usd: number;
  estimated_input_tokens: number;
  estimated_output_tokens: number;
  estimated_total_tokens: number;
  estimation_note: string;
  dedup_warnings: string[];
  by_model: ModelUsageItem[];
  daily_usage: DailyUsagePoint[];
}

export interface RhythmInsight {
  peak_hour: number | null;
  late_night_messages: number;
  late_night_ratio: number;
  focus_sessions_count: number;
  avg_focus_minutes: number;
  baseline_ready: boolean;
  insight_text: string;
}

export interface KeywordEvidenceHit {
  evidence_id: string;
  source: string;
  source_label: string;
  project_id: string;
  event_time: string | null;
  role: string;
  snippet: string;
  full_content: string;
}

export interface ReportListItem {
  period: ReportPeriod;
  key: string;
  label: string;
  messages: number;
  sessions: number;
  total_tokens: number;
  has_saved_report: boolean;
  latest_version: number | null;
  generated_at: string | null;
}

export interface ReportHighlight {
  title: string;
  summary: string;
  source: string;
  workspace: string;
  time: string | null;
  message_count: number;
}

export interface ReportDetail {
  period: ReportPeriod;
  key: string;
  label: string;
  messages: number;
  user_messages: number;
  assistant_messages: number;
  sessions: number;
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  sources: [string, number][];
  workspaces: [string, number][];
  highlights: ReportHighlight[];
  saved_version: number | null;
  saved_generated_at: string | null;
  saved_markdown: string | null;
}

export interface DashboardPayload {
  range: string;
  project_id: string | null;
  total_messages: number;
  user_messages: number;
  assistant_messages: number;
  total_sessions: number;
  active_days: number;
  top_source: string | null;
  daily: DailyActivity[];
  sources: SourceUsage[];
  hourly: HourBucket[];
  weekdays: WeekdayBucket[];
  keywords: KeywordItem[];
  usage: UsageBreakdown;
  rhythm: RhythmInsight;
  latest_daily_report: ReportDetail | null;
  latest_monthly_report: ReportDetail | null;
}

export interface AnalyticsEnvelope<T> {
  data: T;
  generated_at: string;
  coverage: "complete" | "partial" | "unknown";
  stale: boolean;
  warnings: string[];
}
