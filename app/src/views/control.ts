import * as api from "../api";
import { esc, formatTime } from "../dom";
import { errorMessage, toast } from "../toast";
import type { ControlPanelConfig, GraphSchedule, SearchEngineMode } from "../types";

const ENGINES: { key: SearchEngineMode; name: string; note: string }[] = [
  { key: "builtin_local", name: "内置轻量 B", note: "默认 · 低内存" },
  { key: "hindsight_external", name: "外部 Hindsight A", note: "深度图谱 · 需常驻进程" },
];

const SCHEDULES: { key: GraphSchedule; label: string }[] = [
  { key: "manual_only", label: "仅手动" },
  { key: "daily_first_summary", label: "每天大总结" },
  { key: "weekly", label: "每周" },
];

export function mountControl(root: HTMLElement): () => void {
  let config: ControlPanelConfig | null = null;
  const state = {
    loading: true,
    saving: false,
    syncing: null as null | "light" | "ai",
    graphing: false,
    dirty: false,
    hindsightRunning: false,
  };

  async function load(): Promise<void> {
    state.loading = true;
    render();
    try {
      const [cfg, overview] = await Promise.all([
        api.getControlConfig(),
        api.getOverview(),
      ]);
      config = cfg;
      state.hindsightRunning = overview.hindsight_running;
      state.dirty = false;
    } catch (error) {
      toast("读取配置失败", "error", errorMessage(error));
    } finally {
      state.loading = false;
      render();
    }
  }

  async function save(): Promise<void> {
    if (!config || state.saving) return;
    state.saving = true;
    render();
    try {
      config = await api.saveControlConfig(config);
      state.dirty = false;
      toast("配置已保存", "ok");
    } catch (error) {
      toast("保存失败", "error", errorMessage(error));
    } finally {
      state.saving = false;
      render();
    }
  }

  async function sync(withAi: boolean): Promise<void> {
    if (state.syncing) return;
    state.syncing = withAi ? "ai" : "light";
    render();
    try {
      const result = await api.runSyncNow(withAi);
      toast(result.message, result.ok ? "ok" : "warn", result.detail ?? undefined);
    } catch (error) {
      toast(withAi ? "同步 + AI 复盘失败" : "小同步失败", "error", errorMessage(error));
    } finally {
      state.syncing = null;
      render();
    }
  }

  async function runGraph(): Promise<void> {
    if (state.graphing) return;
    state.graphing = true;
    render();
    try {
      const result = await api.runGraphNow();
      toast(result.message, result.ok ? "ok" : "warn", result.detail ?? undefined);
      await load();
    } catch (error) {
      toast("深度图谱运行失败", "error", errorMessage(error));
    } finally {
      state.graphing = false;
      render();
    }
  }

  function markDirty(): void {
    if (!state.dirty) {
      state.dirty = true;
      const flag = root.querySelector<HTMLElement>("[data-role='dirty']");
      if (flag) flag.hidden = false;
    }
  }

  function render(): void {
    if (state.loading || !config) {
      root.innerHTML = `<section class="view control"><div class="empty"><div class="spinner"></div><p>加载中…</p></div></section>`;
      return;
    }
    const cfg = config;

    const engineCards = ENGINES.map(
      (engine) => `
      <label class="option${cfg.default_search_engine === engine.key ? " on" : ""}">
        <input type="radio" name="engine" value="${engine.key}" data-field="default_search_engine"${
          cfg.default_search_engine === engine.key ? " checked" : ""
        } />
        <span class="option-name">${engine.name}</span>
        <span class="option-note">${engine.note}</span>
      </label>`,
    ).join("");

    const scheduleOptions = SCHEDULES.map(
      (item) =>
        `<option value="${item.key}"${cfg.hindsight_schedule === item.key ? " selected" : ""}>${item.label}</option>`,
    ).join("");

    root.innerHTML = `
    <section class="view control">
      <div class="view-top">
        <div class="sync-buttons">
          <button class="btn btn-ghost" data-action="sync-light"${state.syncing ? " disabled" : ""}>
            ${state.syncing === "light" ? "同步中…" : "立即小同步"}
          </button>
          <button class="btn btn-primary" data-action="sync-ai"${state.syncing ? " disabled" : ""}>
            ${state.syncing === "ai" ? "复盘中…" : "同步 + AI 复盘"}
          </button>
        </div>
        <div class="save-box">
          <span class="dirty" data-role="dirty"${state.dirty ? "" : " hidden"}>未保存</span>
          <button class="btn btn-primary" data-action="save"${state.saving ? " disabled" : ""}>${
            state.saving ? "保存中…" : "保存配置"
          }</button>
        </div>
      </div>

      <div class="panel-grid">
        <section class="panel">
          <h2>自动同步</h2>
          <label class="row">
            <span class="row-main">
              <b>每 ${cfg.sync_interval_minutes} 分钟轻量小同步</b>
              <small>纯本地，不开 Hindsight、不调 AI</small>
            </span>
            <span class="row-side">
              <input class="num" type="number" min="1" max="720" value="${cfg.sync_interval_minutes}" data-field="sync_interval_minutes" aria-label="同步间隔分钟" />
              <input type="checkbox" class="switch" data-field="sync_enabled"${cfg.sync_enabled ? " checked" : ""} />
            </span>
          </label>
          <label class="row">
            <span class="row-main">
              <b>登录时同步一次</b>
              <small>开机后立刻补齐离线期间的记录</small>
            </span>
            <input type="checkbox" class="switch" data-field="sync_on_logon"${cfg.sync_on_logon ? " checked" : ""} />
          </label>
          <label class="row">
            <span class="row-main">
              <b>每天首次大总结</b>
              <small>提炼候选 + AI 复盘</small>
            </span>
            <input type="checkbox" class="switch" data-field="ai_daily_summary"${cfg.ai_daily_summary ? " checked" : ""} />
          </label>
        </section>

        <section class="panel">
          <h2>默认语义检索引擎</h2>
          <div class="options">${engineCards}</div>
        </section>

        <section class="panel panel-wide">
          <h2>
            Hindsight (A) 深度图谱
            <span class="status ${state.hindsightRunning ? "on" : "off"}">
              ${state.hindsightRunning ? "运行中" : "未运行 · 0 MB"}
            </span>
          </h2>
          <label class="row">
            <span class="row-main">
              <b>启用深度图谱模块</b>
              <small>关闭后不再拉起 A，只保留已保存的离线快照</small>
            </span>
            <input type="checkbox" class="switch" data-field="hindsight_enabled"${cfg.hindsight_enabled ? " checked" : ""} />
          </label>
          <label class="row">
            <span class="row-main">
              <b>定时策略</b>
              <small>平时不常驻，按需临时拉起</small>
            </span>
            <select class="select" data-field="hindsight_schedule" aria-label="定时策略">${scheduleOptions}</select>
          </label>
          <label class="row">
            <span class="row-main">
              <b>跑完自动关闭</b>
              <small>立即释放内存</small>
            </span>
            <input type="checkbox" class="switch" data-field="hindsight_auto_shutdown"${cfg.hindsight_auto_shutdown ? " checked" : ""} />
          </label>
          <div class="row row-run">
            <span class="row-main">
              <b>手动跑一次</b>
              <small>${cfg.last_graph_run_at ? `上次 ${esc(formatTime(cfg.last_graph_run_at))}` : "还没跑过"}</small>
            </span>
            <button class="btn btn-primary" data-action="graph"${state.graphing ? " disabled" : ""}>
              ${state.graphing ? "整理中…" : "立即跑一次深度图谱"}
            </button>
          </div>
          ${
            cfg.last_graph_run_summary
              ? `<p class="summary">${esc(cfg.last_graph_run_summary)}</p>`
              : ""
          }
          <details class="advanced">
            <summary>高级</summary>
            <label class="field">
              <span>Hindsight 地址</span>
              <input class="input" type="text" value="${esc(cfg.hindsight_url)}" data-field="hindsight_url" />
            </label>
            <label class="field">
              <span>LLM Provider</span>
              <input class="input" type="text" value="${esc(cfg.hindsight_llm_provider)}" data-field="hindsight_llm_provider" />
            </label>
            <label class="field">
              <span>Obsidian 生成目录</span>
              <input class="input" type="text" placeholder="可选" value="${esc(cfg.obsidian_generated_dir ?? "")}" data-field="obsidian_generated_dir" />
            </label>
          </details>
        </section>
      </div>
    </section>`;
  }

  function applyField(target: HTMLElement): void {
    if (!config) return;
    const field = target.dataset.field;
    if (!field) return;
    if (target instanceof HTMLInputElement && target.type === "checkbox") {
      (config as unknown as Record<string, unknown>)[field] = target.checked;
    } else if (target instanceof HTMLInputElement && target.type === "number") {
      const value = Number(target.value);
      (config as unknown as Record<string, unknown>)[field] = Number.isFinite(value)
        ? Math.max(1, Math.min(720, Math.round(value)))
        : 15;
    } else if (target instanceof HTMLSelectElement) {
      (config as unknown as Record<string, unknown>)[field] = target.value;
    } else if (target instanceof HTMLInputElement) {
      const value = target.value.trim();
      (config as unknown as Record<string, unknown>)[field] =
        field === "obsidian_generated_dir" ? (value === "" ? null : value) : value;
    }
    markDirty();
  }

  root.addEventListener("change", (event) => {
    const target = event.target as HTMLElement;
    if (!target.dataset.field) return;
    applyField(target);
    if (target instanceof HTMLInputElement && target.type === "radio") {
      const field = target.dataset.field;
      root.querySelectorAll<HTMLElement>(".option").forEach((option) => {
        const input = option.querySelector<HTMLInputElement>("input");
        option.classList.toggle("on", !!input && input.dataset.field === field && input.checked);
      });
      return;
    }
    if (target instanceof HTMLInputElement && target.type === "number") {
      render();
    }
  });

  root.addEventListener("input", (event) => {
    const target = event.target as HTMLElement;
    if (target.dataset.field) applyField(target);
  });

  root.addEventListener("click", (event) => {
    const target = (event.target as HTMLElement).closest<HTMLElement>("[data-action]");
    if (!target) return;
    switch (target.dataset.action) {
      case "save":
        void save();
        break;
      case "sync-light":
        void sync(false);
        break;
      case "sync-ai":
        void sync(true);
        break;
      case "graph":
        void runGraph();
        break;
    }
  });

  void load();

  return () => {};
}
