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
