import * as api from "../api";
import { esc, formatTime } from "../dom";
import { errorMessage, toast } from "../toast";
import type { ReportDetail, ReportListItem, ReportPeriod } from "../types";

export interface ReportsInitial {
  period?: ReportPeriod;
  key?: string | null;
}

const PERIODS: { key: ReportPeriod; label: string }[] = [
  { key: "daily", label: "日报" },
  { key: "monthly", label: "月报" },
  { key: "annual", label: "年报" },
];

function fmtNum(n: number): string {
  if (n >= 1_000_000_000) return `${(n / 1_000_000_000).toFixed(2)}B`;
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}K`;
  return n.toLocaleString("zh-CN");
}

export function mountReports(root: HTMLElement, initial?: ReportsInitial): () => void {
  let listToken = 0;
  let detailToken = 0;
  let unmounted = false;

  const state: {
    period: ReportPeriod;
    items: ReportListItem[];
    selectedKey: string | null;
    detail: ReportDetail | null;
    loadingList: boolean;
    loadingDetail: boolean;
    generating: boolean;
  } = {
    period: initial?.period ?? "daily",
    items: [],
    selectedKey: initial?.key ?? null,
    detail: null,
    loadingList: true,
    loadingDetail: false,
    generating: false,
  };

  async function loadList(preserveKey?: string | null): Promise<void> {
    const token = ++listToken;
    state.loadingList = true;
    render();
    try {
      const items = await api.listReports(state.period, 90);
      if (unmounted || token !== listToken) return;
      state.items = items;
      const targetKey =
        preserveKey && items.some((i) => i.key === preserveKey)
          ? preserveKey
          : items[0]?.key ?? null;
      state.selectedKey = targetKey;
      state.loadingList = false;
      render();
      if (targetKey) {
        await loadDetail(targetKey);
      } else {
        state.detail = null;
        render();
      }
    } catch (err) {
      if (unmounted || token !== listToken) return;
      state.loadingList = false;
      toast("加载报告列表失败", "error", errorMessage(err));
      render();
    }
  }

  async function loadDetail(key: string): Promise<void> {
    const token = ++detailToken;
    state.selectedKey = key;
    state.loadingDetail = true;
    render();
    try {
      const detail = await api.getReportDetail(state.period, key);
      if (unmounted || token !== detailToken) return;
      state.detail = detail;
    } catch (err) {
      if (unmounted || token !== detailToken) return;
      toast("读取报告详情失败", "error", errorMessage(err));
    } finally {
      if (!unmounted && token === detailToken) {
        state.loadingDetail = false;
        render();
      }
    }
  }

  async function generateFormal(withAi: boolean): Promise<void> {
    if (!state.selectedKey || state.generating || state.period === "daily") return;
    const parts = state.selectedKey.split("-");
    const year = Number(parts[0]);
    const month = state.period === "monthly" ? Number(parts[1]) : null;
    if (!Number.isFinite(year)) return;

    state.generating = true;
    render();
    try {
      const res = await api.generateReportNow(state.period, year, month, withAi);
      toast(res.message, res.ok ? "ok" : "warn");
      await loadList(state.selectedKey);
    } catch (err) {
      toast("生成正式报告失败", "error", errorMessage(err));
    } finally {
      if (!unmounted) {
        state.generating = false;
        render();
      }
    }
  }

  function render(): void {
    const periodBtns = PERIODS.map(
      (p) =>
        `<button class="seg-btn${state.period === p.key ? " on" : ""}" data-period="${p.key}">${p.label}</button>`,
    ).join("");

    const listHtml = state.loadingList
      ? '<div class="dash-empty">正在扫描报告周期…</div>'
      : state.items.length === 0
        ? '<div class="dash-empty">暂无该周期的对话记录</div>'
        : state.items
            .map(
              (item) => `
          <button class="report-row${item.key === state.selectedKey ? " on" : ""}" data-key="${esc(item.key)}">
            <div class="report-row-top">
              <span class="report-key tnum">${esc(item.key)}</span>
              ${
                item.has_saved_report
                  ? `<span class="chip chip-mini">v${item.latest_version ?? 1}</span>`
                  : '<span class="muted mini-sub">实时</span>'
              }
            </div>
            <div class="report-row-meta tnum">${item.messages} 条 · ${item.sessions} 会话 · 约 ${fmtNum(item.total_tokens)}</div>
          </button>`,
            )
            .join("");

    let detailHtml = '<div class="dash-empty">从左侧选择一个日期或月份查看报告</div>';
    if (state.loadingDetail) {
      detailHtml = '<div class="dash-empty">正在聚合报告详情…</div>';
    } else if (state.detail) {
      const d = state.detail;
      const canGenerate = state.period === "monthly" || state.period === "annual";
      detailHtml = `
        <div class="report-detail-head">
          <div>
            <h2>${esc(d.label)}</h2>
            <p class="muted tnum">
              ${d.messages} 条消息（你发 ${d.user_messages} · AI 回 ${d.assistant_messages}）· ${d.sessions} 会话 · 估算 ${fmtNum(d.total_tokens)} tokens
              ${d.saved_version ? ` · 已存档版本 v${d.saved_version}（${esc(formatTime(d.saved_generated_at))}）` : ""}
            </p>
          </div>
          ${
            canGenerate
              ? `<div class="report-actions">
                  <button class="btn btn-ghost" data-action="gen-offline" ${state.generating ? "disabled" : ""}>${state.generating ? "生成中…" : "生成离线存档"}</button>
                  <button class="btn btn-primary" data-action="gen-ai" ${state.generating ? "disabled" : ""}>${state.generating ? "生成中…" : "生成 + AI 复盘"}</button>
                </div>`
              : ""
          }
        </div>

        <div class="report-split-meta">
          <div class="sub-box">
            <h4>活跃 AI 助手</h4>
            <div class="chip-wrap">
              ${d.sources.map(([name, cnt]) => `<span class="chip">${esc(name)} <b class="tnum">${cnt}</b></span>`).join("") || '<span class="muted">无</span>'}
            </div>
          </div>
          <div class="sub-box">
            <h4>主要工作区 / 项目</h4>
            <div class="chip-wrap">
              ${d.workspaces.map(([ws, cnt]) => `<span class="chip">${esc(ws)} <b class="tnum">${cnt}</b></span>`).join("") || '<span class="muted">无</span>'}
            </div>
          </div>
        </div>

        <div class="sub-box">
          <h4>代表性会话亮点</h4>
          ${
            d.highlights.length === 0
              ? '<p class="muted">暂无会话亮点</p>'
              : `<div class="highlight-list">${d.highlights
                  .map(
                    (h) => `
                <div class="highlight-item">
                  <div class="highlight-title">${esc(h.title)}</div>
                  <div class="highlight-meta muted">
                    <span>${esc(h.source)}</span> · <span>${esc(h.workspace)}</span> · <span class="tnum">${h.message_count} 条</span>${h.time ? ` · <span class="tnum">${esc(h.time)}</span>` : ""}
                  </div>
                </div>`,
                  )
                  .join("")}</div>`
          }
        </div>

        ${
          d.saved_markdown
            ? `<div class="sub-box">
                <h4>已存档正式报告正文（v${d.saved_version ?? 1}）</h4>
                <pre class="report-markdown">${esc(d.saved_markdown)}</pre>
              </div>`
            : ""
        }
      `;
    }

    root.innerHTML = `
      <div class="reports-page">
        <div class="dash-toolbar">
          <div class="seg-group" role="group" aria-label="报告周期">${periodBtns}</div>
          <span class="muted mini-sub">日报实时聚合 · 月报/年报支持版本化存档与 AI 复盘</span>
        </div>
        <div class="reports-layout">
          <aside class="panel reports-sidebar">${listHtml}</aside>
          <section class="panel reports-content">${detailHtml}</section>
        </div>
      </div>
    `;
  }

  function onClick(event: MouseEvent): void {
    const target = (event.target as HTMLElement).closest<HTMLElement>("[data-period],[data-key],[data-action]");
    if (!target) return;
    if (target.dataset.period) {
      const next = target.dataset.period as ReportPeriod;
      if (next !== state.period) {
        state.period = next;
        state.selectedKey = null;
        state.detail = null;
        void loadList(null);
      }
      return;
    }
    if (target.dataset.key) {
      if (target.dataset.key !== state.selectedKey) {
        void loadDetail(target.dataset.key);
      }
      return;
    }
    if (target.dataset.action === "gen-offline") {
      void generateFormal(false);
    } else if (target.dataset.action === "gen-ai") {
      void generateFormal(true);
    }
  }

  root.addEventListener("click", onClick);
  render();
  void loadList(state.selectedKey);

  return () => {
    unmounted = true;
    listToken += 1;
    detailToken += 1;
    root.removeEventListener("click", onClick);
  };
}
