import "./styles.css";
import * as api from "./api";
import { esc } from "./dom";
import { ICON_MOON, ICON_SUN, currentTheme, initTheme, toggleTheme } from "./theme";
import { errorMessage, toast } from "./toast";
import type { OverviewPayload, ReportPeriod } from "./types";
import { mountControl } from "./views/control";
import { mountDashboard } from "./views/dashboard";
import { mountReports } from "./views/reports";
import { mountReview } from "./views/review";
import { mountTasks } from "./views/tasks";

type Tab = "dashboard" | "reports" | "review" | "tasks" | "control";

const TABS: { key: Tab; label: string }[] = [
  { key: "dashboard", label: "数据看板" },
  { key: "reports", label: "报告中心" },
  { key: "review", label: "卡片审核" },
  { key: "tasks", label: "任务看板" },
  { key: "control", label: "控制面板" },
];

const app = document.getElementById("app");
if (!app) throw new Error("缺少 #app 挂载点");

let activeTab: Tab = "dashboard";
let unmount: (() => void) | null = null;
let overview: OverviewPayload | null = null;

app.innerHTML = `
<div class="app">
  <header class="topbar">
    <div class="brand">
      <span class="logo" aria-hidden="true"></span>
      <span class="brand-name">Continuum</span>
      <span class="brand-version" data-role="version"></span>
      ${api.native ? "" : '<span class="chip chip-mini chip-preview" title="未检测到 Tauri 环境，使用内置示例数据">预览 · 示例数据</span>'}
    </div>
    <nav class="nav" aria-label="主导航"></nav>
    <div class="top-right">
      <div class="stats" data-role="stats"></div>
      <button class="icon-btn" data-action="theme" aria-label="切换深色/浅色模式"></button>
    </div>
  </header>
  <main class="view-host" data-role="view"></main>
</div>`;

const navEl = app.querySelector<HTMLElement>(".nav")!;
const viewHost = app.querySelector<HTMLElement>("[data-role='view']")!;
const statsEl = app.querySelector<HTMLElement>("[data-role='stats']")!;
const versionEl = app.querySelector<HTMLElement>("[data-role='version']")!;
const themeBtn = app.querySelector<HTMLButtonElement>("[data-action='theme']")!;

function renderNav(): void {
  navEl.innerHTML = TABS.map(
    (tab) =>
      `<button class="nav-tab${tab.key === activeTab ? " on" : ""}" data-tab="${tab.key}">${tab.label}</button>`,
  ).join("");
}

function renderThemeButton(): void {
  const dark = currentTheme() === "dark";
  themeBtn.innerHTML = dark ? ICON_SUN : ICON_MOON;
  themeBtn.title = dark ? "切换到浅色" : "切换到深色";
}

function renderStats(): void {
  if (!overview) {
    statsEl.innerHTML = "";
    return;
  }
  const s = overview.memory_stats;
  const queue = s.pending + s.disputed;
  statsEl.innerHTML = `
    <span class="stat"><b>${queue}</b>待审</span>
    <span class="stat"><b>${s.approved}</b>已通过</span>
    <span class="stat"><b>${overview.tasks_count}</b>任务</span>
    <span class="stat${overview.blocked_tasks_count > 0 ? " stat-warn" : ""}"><b>${overview.blocked_tasks_count}</b>阻塞</span>`;
  versionEl.textContent = `v${esc(overview.version)}`;
}

async function refreshOverview(): Promise<void> {
  try {
    overview = await api.getOverview();
    renderStats();
  } catch (error) {
    toast("读取概览失败", "error", errorMessage(error));
  }
}

function switchTab(tab: Tab, reportTarget?: { period: ReportPeriod; key: string }): void {
  activeTab = tab;
  renderNav();
  if (unmount) {
    unmount();
    unmount = null;
  }
  viewHost.innerHTML = "";
  const container = document.createElement("div");
  container.className = "view-container";
  viewHost.appendChild(container);
  unmount =
    tab === "dashboard"
      ? mountDashboard(container, {
          openReport: (period, key) => switchTab("reports", { period, key }),
        })
      : tab === "reports"
        ? mountReports(container, reportTarget)
        : tab === "review"
          ? mountReview(container, { refreshOverview: () => void refreshOverview() })
          : tab === "tasks"
            ? mountTasks(container)
            : mountControl(container);
}

app.addEventListener("click", (event) => {
  const target = (event.target as HTMLElement).closest<HTMLElement>("[data-tab],[data-action]");
  if (!target) return;
  if (target.dataset.tab) {
    const tab = target.dataset.tab as Tab;
    if (tab !== activeTab) switchTab(tab);
    return;
  }
  if (target.dataset.action === "theme") {
    toggleTheme();
    renderThemeButton();
  }
});

initTheme();
renderThemeButton();
renderNav();
switchTab("dashboard");
void refreshOverview();
