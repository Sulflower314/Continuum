import { invoke, isTauri } from "@tauri-apps/api/core";
import { mockCards, mockConfig, mockOverview, mockTasks } from "./mock";
import type {
  ActionResult,
  ControlPanelConfig,
  MemoryCard,
  OverviewPayload,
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
