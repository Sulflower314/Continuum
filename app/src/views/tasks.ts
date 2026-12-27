import * as api from "../api";
import { copyText, esc, formatTime } from "../dom";
import { errorMessage, toast } from "../toast";
import type { TaskItem } from "../types";

const STATUS_META: Record<string, { label: string; order: number }> = {
  in_progress: { label: "进行中", order: 0 },
  blocked: { label: "阻塞", order: 1 },
  needs_user: { label: "待你确认", order: 2 },
  todo: { label: "待办", order: 3 },
  completed: { label: "已完成", order: 4 },
};

const FILTERS: { key: string | null; label: string }[] = [
  { key: null, label: "全部" },
  { key: "in_progress", label: "进行中" },
  { key: "blocked", label: "阻塞" },
  { key: "needs_user", label: "待你确认" },
  { key: "todo", label: "待办" },
  { key: "completed", label: "已完成" },
];

export function mountTasks(root: HTMLElement): () => void {
  const state = {
    status: null as string | null,
    tasks: [] as TaskItem[],
    loading: true,
    copying: null as string | null,
  };

  async function load(): Promise<void> {
    state.loading = true;
    render();
    try {
      state.tasks = await api.listTasks(state.status);
    } catch (error) {
      state.tasks = [];
      toast("读取任务失败", "error", errorMessage(error));
    } finally {
      state.loading = false;
      render();
    }
  }

  async function copyHandoff(taskId: string): Promise<void> {
    if (state.copying) return;
    state.copying = taskId;
    render();
    try {
      const handoff = await api.getTaskHandoff(taskId);
      if (!handoff) {
        toast("未找到该任务的交接摘要", "warn");
        return;
      }
      const ok = await copyText(handoff.summary_markdown);
      toast(ok ? "交接摘要已复制" : "复制失败", ok ? "ok" : "error", handoff.summary_markdown);
    } catch (error) {
      toast("获取交接摘要失败", "error", errorMessage(error));
    } finally {
      state.copying = null;
      render();
    }
  }

  function taskHtml(task: TaskItem): string {
    const meta = STATUS_META[task.status] ?? { label: task.status, order: 9 };
    return `
    <article class="task task-${esc(task.status)}">
      <header class="task-head">
        <span class="badge badge-${esc(task.status)}">${esc(meta.label)}</span>
        <span class="task-id">${esc(task.task_id)}</span>
        <span class="chip chip-mini">${esc(task.project_id)}</span>
        <span class="task-time">${esc(formatTime(task.updated_at))} · v${task.revision}</span>
      </header>
      <h3 class="task-goal">${esc(task.goal)}</h3>
      <dl class="task-meta">
        <div><dt>下一步</dt><dd>${task.next_action ? esc(task.next_action) : '<span class="muted">—</span>'}</dd></div>
        <div><dt>阻塞项</dt><dd>${task.blocker ? `<span class="blocker">${esc(task.blocker)}</span>` : '<span class="muted">无</span>'}</dd></div>
      </dl>
      <footer class="task-foot">
        <button class="btn btn-ghost btn-sm" data-copy="${esc(task.task_id)}"${state.copying === task.task_id ? " disabled" : ""}>
          ${state.copying === task.task_id ? "生成中…" : "复制交接摘要"}
        </button>
      </footer>
    </article>`;
  }

  function render(): void {
    const filters = FILTERS.map(
      (filter) => `
      <button class="seg${filter.key === state.status ? " on" : ""}" data-status="${filter.key ?? ""}">${filter.label}</button>`,
    ).join("");

    const list = state.loading
      ? `<div class="empty"><div class="spinner"></div><p>加载中…</p></div>`
      : state.tasks.length === 0
        ? `<div class="empty"><p class="empty-title">没有任务</p></div>`
        : `<div class="task-grid">${state.tasks.map(taskHtml).join("")}</div>`;

    root.innerHTML = `
    <section class="view tasks">
      <div class="view-top">
        <div class="segmented">${filters}</div>
        <button class="btn btn-ghost btn-sm" data-action="reload">刷新</button>
      </div>
      ${list}
    </section>`;
  }

  root.addEventListener("click", (event) => {
    const target = (event.target as HTMLElement).closest<HTMLElement>(
      "[data-status],[data-copy],[data-action]",
    );
    if (!target) return;
    if (target.dataset.copy) {
      void copyHandoff(target.dataset.copy);
      return;
    }
    if (target.dataset.action === "reload") {
      void load();
      return;
    }
    if (target.dataset.status !== undefined) {
      const value = target.dataset.status || null;
      if (value !== state.status) {
        state.status = value;
        void load();
      }
    }
  });

  void load();

  return () => {};
}
