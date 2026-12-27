import * as api from "../api";
import { esc, formatTime } from "../dom";
import { errorMessage, toast } from "../toast";
import type {
  AnalyticsEnvelope,
  DailyActivity,
  DailyUsagePoint,
  DashboardFilter,
  DashboardPayload,
  DateRangeKey,
  HourBucket,
  KeywordEvidenceHit,
  ProjectSummary,
  ReportPeriod,
  WeekdayBucket,
} from "../types";

export interface DashboardHost {
  openReport(period: ReportPeriod, key: string): void;
}

const RANGES: { key: DateRangeKey; label: string }[] = [
  { key: "7d", label: "7 天" },
  { key: "30d", label: "30 天" },
  { key: "90d", label: "90 天" },
  { key: "year", label: "今年" },
  { key: "all", label: "全部" },
];

function fmtNum(n: number): string {
  if (n >= 1_000_000_000) return `${(n / 1_000_000_000).toFixed(2)}B`;
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 10_000) return `${(n / 1_000).toFixed(1)}K`;
  return n.toLocaleString("zh-CN");
}

function fmtUsd(v: number): string {
  if (v <= 0) return "$0.00";
  if (v < 0.01) return "<$0.01";
  return `$${v.toFixed(2)}`;
}

export function mountDashboard(root: HTMLElement, host: DashboardHost): () => void {
  let loadToken = 0;
  let kwToken = 0;
  let unmounted = false;

  const state: {
    projects: ProjectSummary[];
    projectId: string | null;
    range: DateRangeKey;
    combinedTokens: boolean;
    loading: boolean;
    refreshing: boolean;
    envelope: AnalyticsEnvelope<DashboardPayload> | null;
    error: string | null;
    drawerKeyword: string | null;
    drawerLoading: boolean;
    drawerHits: KeywordEvidenceHit[];
    expandedHits: Set<string>;
  } = {
    projects: [],
    projectId: null,
    range: "30d",
    combinedTokens: false,
    loading: true,
    refreshing: false,
    envelope: null,
    error: null,
    drawerKeyword: null,
    drawerLoading: false,
    drawerHits: [],
    expandedHits: new Set(),
  };

  function currentFilter(): DashboardFilter {
    return {
      project_id: state.projectId,
      range: state.range,
      sources: [],
      activity_role: "all",
    };
  }

  async function loadProjects(): Promise<void> {
    try {
      const list = await api.listProjects();
      if (unmounted) return;
      state.projects = list;
      render();
    } catch {
      // 忽略项目列表读取失败，保持全局视图可用
    }
  }

  async function loadSnapshot(): Promise<void> {
    const token = ++loadToken;
    state.loading = true;
    state.error = null;
    render();
    try {
      const env = await api.getDashboardSnapshot(currentFilter());
      if (unmounted || token !== loadToken) return;
      state.envelope = env;
    } catch (err) {
      if (unmounted || token !== loadToken) return;
      state.error = errorMessage(err);
      toast("加载数据看板失败", "error", state.error);
    } finally {
      if (!unmounted && token === loadToken) {
        state.loading = false;
        render();
      }
    }
  }

  async function refreshWarehouse(): Promise<void> {
    if (state.refreshing) return;
    state.refreshing = true;
    render();
    try {
      const res = await api.refreshAnalyticsNow();
      toast(res.message, res.ok ? "ok" : "warn", res.detail ?? undefined);
      await loadProjects();
      await loadSnapshot();
    } catch (err) {
      toast("刷新统计仓失败", "error", errorMessage(err));
    } finally {
      if (!unmounted) {
        state.refreshing = false;
        render();
      }
    }
  }

  async function openKeywordDrawer(keyword: string): Promise<void> {
    const token = ++kwToken;
    state.drawerKeyword = keyword;
    state.drawerLoading = true;
    state.drawerHits = [];
    state.expandedHits.clear();
    render();
    try {
      const hits = await api.searchKeywordEvidence(keyword, currentFilter(), 40);
      if (unmounted || token !== kwToken) return;
      state.drawerHits = hits;
    } catch (err) {
      if (unmounted || token !== kwToken) return;
      toast("反查关键词原话失败", "error", errorMessage(err));
    } finally {
      if (!unmounted && token === kwToken) {
        state.drawerLoading = false;
        render();
      }
    }
  }

  function renderHeatmap(daily: DailyActivity[]): string {
    if (daily.length === 0) {
      return '<div class="dash-empty">当前筛选范围内暂无活跃记录</div>';
    }
    const byDate = new Map(daily.map((d) => [d.date, d]));
    const latestStr = daily[daily.length - 1].date;
    const endDate = new Date(`${latestStr}T12:00:00`);
    // 展示最近 26 周（约半年）的真实日历，周一为每周第一行
    const endDow = (endDate.getDay() + 6) % 7; // 0=周一 .. 6=周日
    const totalWeeks = 26;
    const startDate = new Date(endDate);
    startDate.setDate(endDate.getDate() - endDow - (totalWeeks - 1) * 7);

    // 用平方根缩放分档，防止单日极值把其他所有天压成同一种颜色
    const positiveVals = daily.map((d) => d.messages).filter((m) => m > 0);
    const maxSqrt = Math.sqrt(Math.max(1, ...positiveVals));
    const calcLevel = (msgs: number): number => {
      if (msgs <= 0) return 0;
      const ratio = Math.sqrt(msgs) / maxSqrt;
      if (ratio >= 0.8) return 4;
      if (ratio >= 0.56) return 3;
      if (ratio >= 0.34) return 2;
      return 1;
    };

    const monthLabels: string[] = [];
    let lastMonth = -1;
    const colsHtml: string[] = [];

    for (let w = 0; w < totalWeeks; w++) {
      let colCells = "";
      let monthText = "";
      for (let r = 0; r < 7; r++) {
        const cur = new Date(startDate);
        cur.setDate(startDate.getDate() + w * 7 + r);
        const y = cur.getFullYear();
        const m = cur.getMonth() + 1;
        const day = cur.getDate();
        const iso = `${y}-${String(m).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
        if (r === 0 && m !== lastMonth) {
          monthText = `${m}月`;
          lastMonth = m;
        }
        if (cur > endDate) {
          colCells += '<span class="cal-cell cal-future"></span>';
          continue;
        }
        const rec = byDate.get(iso);
        const msgs = rec?.messages ?? 0;
        const lvl = calcLevel(msgs);
        const tip = rec
          ? `${iso} · ${rec.messages} 条消息 · ${rec.sessions} 会话（点击看日报）`
          : `${iso} · 无互动记录`;
        colCells += rec
          ? `<button class="cal-cell lvl-${lvl}" data-open-report="daily" data-report-key="${esc(iso)}" title="${esc(tip)}" aria-label="${esc(tip)}"></button>`
          : `<span class="cal-cell lvl-0" title="${esc(tip)}"></span>`;
      }
      monthLabels.push(`<span class="cal-month">${monthText}</span>`);
      colsHtml.push(`<div class="cal-col">${colCells}</div>`);
    }

    return `
      <div class="cal-wrap">
        <div class="cal-months">
          <span class="cal-dow-spacer"></span>
          <div class="cal-months-row">${monthLabels.join("")}</div>
        </div>
        <div class="cal-body">
          <div class="cal-dows">
            <span>一</span><span></span><span>三</span><span></span><span>五</span><span></span><span>日</span>
          </div>
          <div class="cal-grid">${colsHtml.join("")}</div>
        </div>
      </div>
      <div class="heat-legend">
        <span>近 26 周日历 · 点击有记录的方格直达当日日报</span>
        <div class="heat-scale">
          <span>低</span>
          <i class="heat-swatch lvl-0"></i>
          <i class="heat-swatch lvl-1"></i>
          <i class="heat-swatch lvl-2"></i>
          <i class="heat-swatch lvl-3"></i>
          <i class="heat-swatch lvl-4"></i>
          <span>高</span>
        </div>
      </div>`;
  }

  function renderTokenTrend(points: DailyUsagePoint[]): string {
    if (points.length === 0) {
      return '<div class="dash-empty">暂无每日 Token 趋势数据</div>';
    }
    const byDate = new Map(points.map((p) => [p.date, p]));
    const latestStr = points[points.length - 1].date;
    const endDate = new Date(`${latestStr}T12:00:00`);
    const days = 21;
    const recent: DailyUsagePoint[] = [];
    for (let i = days - 1; i >= 0; i--) {
      const cur = new Date(endDate);
      cur.setDate(endDate.getDate() - i);
      const iso = `${cur.getFullYear()}-${String(cur.getMonth() + 1).padStart(2, "0")}-${String(cur.getDate()).padStart(2, "0")}`;
      recent.push(
        byDate.get(iso) ?? {
          date: iso,
          exact_tokens: 0,
          exact_cost_usd: 0,
          exact_requests: 0,
          estimated_tokens: 0,
        },
      );
    }
    const maxTotal = Math.max(1, ...recent.map((p) => p.exact_tokens + p.estimated_tokens));
    const midTotal = Math.round(maxTotal / 2);

    const bars = recent
      .map((p, idx) => {
        const exactPct = (p.exact_tokens / maxTotal) * 100;
        const estPct = (p.estimated_tokens / maxTotal) * 100;
        const showLabel = idx === 0 || idx === recent.length - 1 || idx % 4 === 0;
        const dayLabel = showLabel ? p.date.slice(5) : "";
        const tip =
          p.exact_tokens + p.estimated_tokens > 0
            ? `${p.date} · 精确 ${fmtNum(p.exact_tokens)} (${fmtUsd(p.exact_cost_usd)}) · 估算 ${fmtNum(p.estimated_tokens)}`
            : `${p.date} · 无消耗记录`;
        return `
          <div class="trend-col" title="${esc(tip)}" data-open-report="daily" data-report-key="${esc(p.date)}">
            <div class="trend-bar-wrap">
              ${p.estimated_tokens > 0 ? `<div class="trend-seg bar-est" style="height:${Math.max(1.5, estPct).toFixed(1)}%"></div>` : ""}
              ${p.exact_tokens > 0 ? `<div class="trend-seg bar-exact" style="height:${Math.max(1.5, exactPct).toFixed(1)}%"></div>` : ""}
            </div>
            <span class="trend-x tnum">${esc(dayLabel)}</span>
          </div>`;
      })
      .join("");

    return `
      <div class="trend-chart-box">
        <div class="trend-y-axis tnum">
          <span>${fmtNum(maxTotal)}</span>
          <span>${fmtNum(midTotal)}</span>
          <span>0</span>
        </div>
        <div class="trend-plot">
          <div class="trend-gridlines" aria-hidden="true"><i></i><i></i><i></i></div>
          <div class="trend-bars">${bars}</div>
        </div>
      </div>
      <div class="chart-legend">
        <span><i class="dot dot-exact"></i>CC Switch 精确统计</span>
        <span><i class="dot dot-est"></i>未代理平台文本估算</span>
      </div>`;
  }

  function renderHourlyChart(hourly: HourBucket[], peakHour: number | null): string {
    const maxVal = Math.max(1, ...hourly.map((h) => h.user_messages || h.messages));
    const bars = hourly
      .map((h) => {
        const val = h.user_messages;
        const pct = Math.round((val / maxVal) * 100);
        const isNight = h.hour >= 23 || h.hour < 5;
        const isPeak = peakHour !== null && h.hour === peakHour;
        const cls = isPeak ? "bar-peak" : isNight ? "bar-night" : "bar-day";
        const tip = `${String(h.hour).padStart(2, "0")}:00 · 用户主动发言 ${h.user_messages} 条（总消息 ${h.messages}）`;
        return `
          <div class="hour-col" title="${esc(tip)}">
            <div class="hour-track"><div class="hour-fill ${cls}" style="height:${pct}%"></div></div>
            <span class="hour-x">${h.hour % 3 === 0 ? String(h.hour).padStart(2, "0") : ""}</span>
          </div>`;
      })
      .join("");
    return `
      <div class="hour-chart">${bars}</div>
      <div class="chart-legend">
        <span><i class="dot dot-day"></i>日间互动</span>
        <span><i class="dot dot-night"></i>深夜 (23:00–05:00)</span>
        <span><i class="dot dot-peak"></i>峰值时段</span>
      </div>`;
  }

  function renderWeekdayChart(weekdays: WeekdayBucket[]): string {
    const maxVal = Math.max(1, ...weekdays.map((w) => w.user_messages || w.messages));
    return `<div class="weekday-list">${weekdays
      .map((w) => {
        const pct = Math.round((w.user_messages / maxVal) * 100);
        return `
          <div class="weekday-row">
            <span class="wd-label">${esc(w.label)}</span>
            <div class="wd-track"><div class="wd-fill" style="width:${pct}%"></div></div>
            <span class="wd-val tnum">${w.user_messages}</span>
          </div>`;
      })
      .join("")}</div>`;
  }

  function renderDrawer(): string {
    if (!state.drawerKeyword) return "";
    const body = state.drawerLoading
      ? '<div class="dash-empty">正在从本地证据库回查原话…</div>'
      : state.drawerHits.length === 0
        ? '<div class="dash-empty">当前筛选下未命中原话记录</div>'
        : state.drawerHits
            .map((h) => {
              const expanded = state.expandedHits.has(h.evidence_id);
              const text = expanded ? h.full_content : h.snippet;
              return `
                <article class="hit-item">
                  <div class="hit-meta">
                    <span class="chip chip-mini">${esc(h.source_label)}</span>
                    <span class="muted">${esc(h.project_id)}</span>
                    <span class="muted tnum">${esc(formatTime(h.event_time))}</span>
                  </div>
                  <p class="hit-text">${esc(text)}</p>
                  ${
                    h.full_content.length > h.snippet.length
                      ? `<button class="link-btn" data-toggle-hit="${esc(h.evidence_id)}">${expanded ? "收起原文" : "展开全文"}</button>`
                      : ""
                  }
                </article>`;
            })
            .join("");

    return `
      <div class="drawer-backdrop" data-action="close-drawer"></div>
      <aside class="drawer" role="dialog" aria-label="关键词原话回查">
        <div class="drawer-head">
          <div>
            <h3>关键词「${esc(state.drawerKeyword)}」原话回查</h3>
            <p class="muted">共命中 ${state.drawerHits.length} 条 · 均来自本地只读证据库</p>
          </div>
          <button class="icon-btn" data-action="close-drawer" aria-label="关闭抽屉">✕</button>
        </div>
        <div class="drawer-body">${body}</div>
      </aside>`;
  }

  function render(): void {
    const env = state.envelope;
    const d = env?.data ?? null;

    const projectOptions = [
      `<option value="">全部项目（全局视图）</option>`,
      ...state.projects.map(
        (p) =>
          `<option value="${esc(p.project_id)}"${state.projectId === p.project_id ? " selected" : ""}>${esc(p.label)}（${p.messages} 条）</option>`,
      ),
    ].join("");

    const rangeButtons = RANGES.map(
      (r) =>
        `<button class="seg-btn${state.range === r.key ? " on" : ""}" data-range="${r.key}">${r.label}</button>`,
    ).join("");

    let contentHtml = "";
    if (state.loading && !d) {
      contentHtml = '<div class="panel dash-loading">正在从本地 SQLite 增量统计仓读取看板数据…</div>';
    } else if (state.error && !d) {
      contentHtml = `<div class="panel dash-empty">加载失败：${esc(state.error)}</div>`;
    } else if (d) {
      const u = d.usage;
      const warnings = [...(env?.warnings ?? []), ...u.dedup_warnings];
      const warnBar =
        warnings.length > 0
          ? `<div class="warn-strip">${warnings.map((w) => `<span>⚠ ${esc(w)}</span>`).join("")}</div>`
          : "";

      const tokenCardBody = state.combinedTokens
        ? `
          <div class="kpi-value tnum">${fmtNum(u.exact_total_tokens + u.estimated_total_tokens)}</div>
          <div class="kpi-sub">综合估算（精确 ${fmtNum(u.exact_total_tokens)} + 估算 ${fmtNum(u.estimated_total_tokens)}）</div>`
        : u.cc_switch_available
          ? `
          <div class="kpi-value tnum">${fmtNum(u.exact_total_tokens)} <span class="kpi-unit">精确</span></div>
          <div class="kpi-sub tnum">估算费用 ${fmtUsd(u.exact_cost_usd)} · 缓存命中 ${fmtNum(u.exact_cache_read_tokens)} · 未代理平台约 ${fmtNum(u.estimated_total_tokens)}</div>`
          : `
          <div class="kpi-value tnum">${fmtNum(u.estimated_total_tokens)} <span class="kpi-unit">估算</span></div>
          <div class="kpi-sub">${esc(u.estimation_note)}</div>`;

      const digestBanner =
        d.latest_daily_report || d.latest_monthly_report
          ? `
        <section class="digest-grid">
          ${
            d.latest_daily_report
              ? `<div class="digest-card" data-open-report="daily" data-report-key="${esc(d.latest_daily_report.key)}">
                  <div class="digest-head">
                    <span class="chip chip-mini">最新日报</span>
                    <span class="muted tnum">${esc(d.latest_daily_report.key)}</span>
                  </div>
                  <div class="digest-title">${esc(d.latest_daily_report.highlights[0]?.title ?? d.latest_daily_report.label)}</div>
                  <div class="digest-meta tnum">${d.latest_daily_report.messages} 条消息 · ${d.latest_daily_report.sessions} 会话 · 点击查看完整日报 →</div>
                </div>`
              : ""
          }
          ${
            d.latest_monthly_report
              ? `<div class="digest-card" data-open-report="monthly" data-report-key="${esc(d.latest_monthly_report.key)}">
                  <div class="digest-head">
                    <span class="chip chip-mini">本月复盘</span>
                    <span class="muted tnum">${esc(d.latest_monthly_report.key)}${d.latest_monthly_report.saved_version ? ` · v${d.latest_monthly_report.saved_version}` : ""}</span>
                  </div>
                  <div class="digest-title">${esc(d.latest_monthly_report.label)}（${d.latest_monthly_report.messages} 条互动）</div>
                  <div class="digest-meta tnum">${d.latest_monthly_report.sessions} 会话 · 约 ${fmtNum(d.latest_monthly_report.total_tokens)} tokens · 点击打开报告中心 →</div>
                </div>`
              : ""
          }
        </section>`
          : "";

      const sourcesHtml =
        d.sources.length === 0
          ? '<div class="dash-empty">暂无来源数据</div>'
          : d.sources
              .map(
                (s) => `
            <div class="source-row">
              <div class="source-top">
                <span class="source-name">${esc(s.label)}</span>
                <span class="muted tnum">${s.messages} 条 · ${s.sessions} 会话 · <b>${s.share_percent}%</b></span>
              </div>
              <div class="source-track"><div class="source-fill" style="width:${Math.max(2, s.share_percent)}%"></div></div>
            </div>`,
              )
              .join("");

      const modelTableHtml =
        u.by_model.length === 0
          ? '<div class="dash-empty">暂无 CC Switch 按模型精确记录</div>'
          : `
        <div class="table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>模型</th>
                <th>请求</th>
                <th>输入 / 输出</th>
                <th>缓存读取</th>
                <th>估算费用</th>
                <th>均延迟</th>
              </tr>
            </thead>
            <tbody>
              ${u.by_model
                .slice(0, 10)
                .map(
                  (m) => `
                <tr>
                  <td><span class="model-name">${esc(m.model)}</span><span class="muted mini-sub">${esc(m.app_type)}</span></td>
                  <td class="tnum">${m.requests}</td>
                  <td class="tnum">${fmtNum(m.input_tokens)} / ${fmtNum(m.output_tokens)}</td>
                  <td class="tnum">${fmtNum(m.cache_read_tokens)}</td>
                  <td class="tnum">${fmtUsd(m.cost_usd)}</td>
                  <td class="tnum">${m.avg_latency_ms} ms</td>
                </tr>`,
                )
                .join("")}
            </tbody>
          </table>
        </div>`;

      const cloudHtml =
        d.keywords.length === 0
          ? '<div class="dash-empty">当前筛选下暂无高频关键词</div>'
          : `<div class="word-cloud">${d.keywords
              .map((kw) => {
                const size = (12 + kw.weight * 14).toFixed(1);
                const alpha = (0.58 + kw.weight * 0.42).toFixed(2);
                return `<button class="word-tag" style="font-size:${size}px;opacity:${alpha}" data-keyword="${esc(kw.word)}" title="出现 ${kw.count} 次，点击反查原话">${esc(kw.word)}<sup class="tnum">${kw.count}</sup></button>`;
              })
              .join("")}</div>`;

      contentHtml = `
        ${warnBar}
        ${digestBanner}
        <section class="kpi-grid">
          <div class="kpi-card">
            <div class="kpi-label">对话总量</div>
            <div class="kpi-value tnum">${fmtNum(d.total_messages)}</div>
            <div class="kpi-sub tnum">${d.total_sessions} 会话 · ${d.active_days} 活跃日（你发 ${fmtNum(d.user_messages)}）</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-head-row">
              <span class="kpi-label">Tokens 消耗</span>
              ${
                u.cc_switch_available
                  ? `<button class="mini-toggle" data-action="toggle-combined">${state.combinedTokens ? "切回分项" : "看综合估算"}</button>`
                  : ""
              }
            </div>
            ${tokenCardBody}
          </div>
          <div class="kpi-card">
            <div class="kpi-label">主力 AI 助手</div>
            <div class="kpi-value">${esc(d.top_source ?? "—")}</div>
            <div class="kpi-sub tnum">${d.sources[0] ? `占比 ${d.sources[0].share_percent}% · ${d.sources.length} 个平台活跃` : "暂无来源记录"}</div>
          </div>
          <div class="kpi-card">
            <div class="kpi-label">专注与作息峰值</div>
            <div class="kpi-value tnum">${d.rhythm.peak_hour !== null ? `${String(d.rhythm.peak_hour).padStart(2, "0")}:00` : "—"}</div>
            <div class="kpi-sub tnum">${d.rhythm.focus_sessions_count} 段专注（均 ${d.rhythm.avg_focus_minutes.toFixed(1)} 分钟）· 深夜 ${d.rhythm.late_night_ratio.toFixed(1)}%</div>
          </div>
        </section>

        <section class="dash-grid-2">
          <div class="panel">
            <div class="panel-head">
              <h3>对话活跃度热力图</h3>
              <span class="muted tnum">${d.active_days} 活跃日</span>
            </div>
            ${renderHeatmap(d.daily)}
          </div>
          <div class="panel">
            <div class="panel-head">
              <h3>每日 Tokens 消耗趋势</h3>
              <span class="muted">最近 21 活跃日</span>
            </div>
            ${renderTokenTrend(u.daily_usage)}
          </div>
        </section>

        <section class="dash-grid-2">
          <div class="panel">
            <div class="panel-head">
              <h3>不同 AI 助手使用频率</h3>
              <span class="muted">按消息数占比</span>
            </div>
            <div class="source-list">${sourcesHtml}</div>
          </div>
          <div class="panel">
            <div class="panel-head">
              <h3>按模型精确消耗（CC Switch）</h3>
              <span class="muted tnum">${u.cc_switch_available ? `${u.exact_requests} 次请求` : "未检测到"}</span>
            </div>
            ${modelTableHtml}
          </div>
        </section>

        <section class="dash-grid-2">
          <div class="panel">
            <div class="panel-head">
              <h3>24 小时互动分布 & 作息洞察</h3>
              <span class="chip chip-mini">${d.rhythm.baseline_ready ? "基线已就绪" : "样本积累中"}</span>
            </div>
            ${renderHourlyChart(d.hourly, d.rhythm.peak_hour)}
            <p class="rhythm-note">${esc(d.rhythm.insight_text)}</p>
          </div>
          <div class="panel">
            <div class="panel-head">
              <h3>星期分布（周一至周日）</h3>
              <span class="muted">仅统计你的主动提问</span>
            </div>
            ${renderWeekdayChart(d.weekdays)}
          </div>
        </section>

        <section class="panel">
          <div class="panel-head">
            <h3>对话高频关键词词云</h3>
            <span class="muted">点击任意关键词直接回查当时聊了什么原话</span>
          </div>
          ${cloudHtml}
        </section>
      `;
    }

    root.innerHTML = `
      <div class="dash-page">
        <div class="dash-toolbar">
          <div class="toolbar-left">
            <select class="select" data-role="project-select" aria-label="按项目筛选看板">${projectOptions}</select>
            <div class="seg-group" role="group" aria-label="时间范围">${rangeButtons}</div>
          </div>
          <div class="toolbar-right">
            ${env ? `<span class="muted mini-sub">覆盖度：${env.coverage === "complete" ? "完整" : "部分"}</span>` : ""}
            <button class="btn btn-ghost" data-action="refresh" ${state.refreshing ? "disabled" : ""}>
              ${state.refreshing ? "刷新中…" : "刷新统计"}
            </button>
          </div>
        </div>
        ${contentHtml}
        ${renderDrawer()}
      </div>
    `;
  }

  function onClick(event: MouseEvent): void {
    const target = (event.target as HTMLElement).closest<HTMLElement>(
      "[data-range],[data-action],[data-keyword],[data-open-report],[data-toggle-hit]",
    );
    if (!target) return;

    if (target.dataset.range) {
      const next = target.dataset.range as DateRangeKey;
      if (next !== state.range) {
        state.range = next;
        void loadSnapshot();
      }
      return;
    }
    if (target.dataset.action === "refresh") {
      void refreshWarehouse();
      return;
    }
    if (target.dataset.action === "toggle-combined") {
      state.combinedTokens = !state.combinedTokens;
      render();
      return;
    }
    if (target.dataset.action === "close-drawer") {
      state.drawerKeyword = null;
      render();
      return;
    }
    if (target.dataset.keyword) {
      void openKeywordDrawer(target.dataset.keyword);
      return;
    }
    if (target.dataset.toggleHit) {
      const id = target.dataset.toggleHit;
      if (state.expandedHits.has(id)) state.expandedHits.delete(id);
      else state.expandedHits.add(id);
      render();
      return;
    }
    if (target.dataset.openReport && target.dataset.reportKey) {
      host.openReport(target.dataset.openReport as ReportPeriod, target.dataset.reportKey);
    }
  }

  function onChange(event: Event): void {
    const target = event.target as HTMLSelectElement;
    if (target.dataset.role === "project-select") {
      state.projectId = target.value || null;
      void loadSnapshot();
    }
  }

  root.addEventListener("click", onClick);
  root.addEventListener("change", onChange);

  render();
  void loadProjects();
  void loadSnapshot();

  return () => {
    unmounted = true;
    loadToken += 1;
    kwToken += 1;
    root.removeEventListener("click", onClick);
    root.removeEventListener("change", onChange);
  };
}
