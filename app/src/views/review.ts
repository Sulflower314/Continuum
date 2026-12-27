import * as api from "../api";
import { esc, formatTime } from "../dom";
import { errorMessage, toast } from "../toast";
import type { CardFilterStatus, MemoryCard } from "../types";

const STATUS_TABS: { key: CardFilterStatus; label: string }[] = [
  { key: "review_queue", label: "待审核" },
  { key: "approved", label: "已通过" },
  { key: "rejected", label: "已拒绝" },
];

const KIND_LABEL: Record<string, string> = {
  preference: "偏好",
  decision: "决策",
  fact: "事实",
  plan: "计划",
  episode: "经历",
  skill: "技能",
};

const CARD_STATUS_LABEL: Record<string, string> = {
  pending: "待审核",
  disputed: "有争议",
  approved: "已通过",
  rejected: "已拒绝",
};

export interface ReviewHost {
  /** 审核/提炼动作完成后让顶栏概览数字刷新。 */
  refreshOverview: () => void;
}

export function mountReview(root: HTMLElement, host: ReviewHost): () => void {
  const state = {
    status: "review_queue" as CardFilterStatus,
    scope: null as string | null,
    scopes: [] as string[],
    cards: [] as MemoryCard[],
    index: 0,
    done: 0,
    loading: true,
    busy: false,
    extracting: false,
    editing: false,
    draft: "",
  };

  let loadToken = 0;

  const isQueue = () => state.status === "review_queue";
  const current = (): MemoryCard | null => state.cards[state.index] ?? null;

  async function loadScopes(): Promise<void> {
    try {
      const all = await api.listMemoryCards(null, null, 500);
      state.scopes = Array.from(new Set(all.map((c) => c.scope))).sort();
    } catch {
      state.scopes = [];
    }
  }

  async function loadCards(): Promise<void> {
    const token = ++loadToken;
    const status = state.status;
    const scope = state.scope;
    state.loading = true;
    state.editing = false;
    state.index = 0;
    state.done = 0;
    render();
    try {
      const cards = await api.listMemoryCards(status, scope, 200);
      if (token !== loadToken) return;
      state.cards = cards;
    } catch (error) {
      if (token !== loadToken) return;
      state.cards = [];
      toast("读取卡片失败", "error", errorMessage(error));
    } finally {
      if (token === loadToken) {
        state.loading = false;
        render();
      }
    }
  }

  async function extract(): Promise<void> {
    if (state.extracting) return;
    state.extracting = true;
    render();
    try {
      const result = await api.runExtractNow(25);
      toast(result.message, "ok", result.detail ?? undefined);
      await loadScopes();
      await loadCards();
      host.refreshOverview();
    } catch (error) {
      toast("提炼候选失败", "error", errorMessage(error));
    } finally {
      state.extracting = false;
      render();
    }
  }

  async function review(action: "approve" | "reject", edited: string | null): Promise<void> {
    const card = current();
    if (!card || state.busy || state.loading) return;
    const memoryId = card.memory_id;
    state.busy = true;
    render();
    try {
      await api.reviewMemoryCard({
        memory_id: memoryId,
        action,
        expected_revision: card.revision,
        reason: action === "approve" ? "桌面应用卡片审核通过" : "桌面应用卡片审核拒绝",
        edited_content: edited,
      });
      const idx = state.cards.findIndex((c) => c.memory_id === memoryId);
      if (idx !== -1) {
        state.cards.splice(idx, 1);
        if (idx < state.index && state.index > 0) state.index -= 1;
        if (state.index >= state.cards.length) state.index = Math.max(0, state.cards.length - 1);
      }
      state.done += 1;
      state.editing = false;
      toast(
        action === "approve"
          ? edited
            ? "已改字并通过"
            : "已通过"
          : "已拒绝",
        action === "approve" ? "ok" : "warn",
      );
      host.refreshOverview();
    } catch (error) {
      toast(action === "approve" ? "通过失败" : "拒绝失败", "error", errorMessage(error));
    } finally {
      state.busy = false;
      render();
    }
  }

  function skip(): void {
    if (state.cards.length === 0) return;
    state.editing = false;
    state.index = (state.index + 1) % state.cards.length;
    render();
  }

  function startEdit(): void {
    const card = current();
    if (!card || state.busy) return;
    state.editing = true;
    state.draft = card.content;
    render();
    const area = root.querySelector<HTMLTextAreaElement>("#edit-content");
    area?.focus();
    area?.setSelectionRange(area.value.length, area.value.length);
  }

  function cancelEdit(): void {
    state.editing = false;
    render();
  }

  function saveEdit(): void {
    const text = state.draft.trim();
    if (!text) {
      toast("内容不能为空", "warn");
      return;
    }
    void review("approve", text);
  }

  function onKey(event: KeyboardEvent): void {
    const target = event.target as HTMLElement | null;
    if (
      target &&
      (target.tagName === "INPUT" ||
        target.tagName === "TEXTAREA" ||
        target.tagName === "SELECT" ||
        target.tagName === "BUTTON" ||
        target.tagName === "SUMMARY" ||
        target.tagName === "A" ||
        target.isContentEditable)
    ) {
      return;
    }
    if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
    if (state.loading || state.busy || state.extracting) return;

    if (state.cards.length > 1) {
      if (event.key === "ArrowRight") {
        event.preventDefault();
        skip();
        return;
      }
      if (event.key === "ArrowLeft") {
        event.preventDefault();
        state.editing = false;
        state.index = (state.index - 1 + state.cards.length) % state.cards.length;
        render();
        return;
      }
    }

    if (!isQueue()) return;
    const key = event.key.toLowerCase();
    if (key === "a") {
      event.preventDefault();
      void review("approve", null);
    } else if (key === "r") {
      event.preventDefault();
      void review("reject", null);
    } else if (key === "e") {
      event.preventDefault();
      startEdit();
    } else if (event.key === " ") {
      event.preventDefault();
      skip();
    }
  }

  function cardHtml(card: MemoryCard): string {
    const conf = Math.max(0, Math.min(100, Math.round(card.confidence * 100)));
    const snap = card.graph_snapshot;
    const kindLabel = KIND_LABEL[card.kind] ?? card.kind;
    const statusLabel = CARD_STATUS_LABEL[card.status] ?? card.status;

    const entities = snap
      ? snap.entities.length
        ? snap.entities.map((e) => `<span class="chip chip-graph">${esc(e)}</span>`).join("")
        : `<span class="muted">快照已保存，暂无实体</span>`
      : `<span class="muted">暂无快照 · 跑一次深度图谱后离线可看</span>`;

    const evidence = card.evidence.length
      ? card.evidence
          .map(
            (ev) => `
          <li class="evidence-item">
            <div class="evidence-meta">
              <span class="chip chip-mini">${esc(ev.source ?? "未知来源")}</span>
              <span>${esc(formatTime(ev.event_time))}</span>
              <span class="muted">v${ev.version}</span>
            </div>
            <div class="evidence-text">${esc(ev.content ?? "（证据正文缺失）")}</div>
          </li>`,
          )
          .join("")
      : `<li class="evidence-item muted">没有关联证据</li>`;

    const body = state.editing
      ? `
      <div class="editor">
        <textarea id="edit-content" class="editor-area" spellcheck="false">${esc(state.draft)}</textarea>
        <div class="editor-actions">
          <button class="btn btn-primary" data-action="save-edit"${state.busy || state.loading ? " disabled" : ""}>保存并通过</button>
          <button class="btn btn-ghost" data-action="cancel-edit"${state.busy ? " disabled" : ""}>取消</button>
          <span class="hint">Ctrl + Enter 保存 · Esc 取消</span>
        </div>
      </div>`
      : `<p class="card-content">${esc(card.content)}</p>`;

    return `
    <article class="card" data-card="${esc(card.memory_id)}">
      <header class="card-head">
        <span class="chip chip-kind">${esc(kindLabel)}</span>
        <span class="chip chip-scope">${esc(card.scope)}</span>
        <span class="chip chip-status chip-status-${esc(card.status)}">${esc(statusLabel)}</span>
        <span class="card-id">${esc(card.memory_id)} · v${card.revision}</span>
      </header>

      ${body}

      <dl class="meta">
        <div><dt>主体</dt><dd>${esc(card.subject)}</dd></div>
        <div><dt>关系</dt><dd>${esc(card.predicate)} → ${esc(card.value)}</dd></div>
        <div><dt>更新</dt><dd>${esc(formatTime(card.updated_at))}</dd></div>
        <div class="meta-conf">
          <dt>置信度</dt>
          <dd>
            <span class="conf"><i style="width:${conf}%"></i></span>
            <b>${conf}%</b>
          </dd>
        </div>
      </dl>

      <section class="graph">
        <h3>本地图谱快照${snap ? `<span class="muted"> · ${esc(formatTime(snap.updated_at))}</span>` : ""}</h3>
        <div class="chips">${entities}</div>
        ${
          snap && snap.insight
            ? `<p class="insight">${esc(snap.insight)}</p>`
            : ""
        }
        ${
          snap && snap.related_memory_ids.length
            ? `<p class="muted related">关联记忆 ${snap.related_memory_ids.length} 条</p>`
            : ""
        }
      </section>

      <details class="evidence">
        <summary>原始聊天证据 <span class="count">${card.evidence.length}</span></summary>
        <ul>${evidence}</ul>
      </details>
    </article>`;
  }

  function render(): void {
    const total = state.done + state.cards.length;
    const percent = total === 0 ? 0 : Math.round((state.done / total) * 100);
    const card = current();

    const tabs = STATUS_TABS.map(
      (tab) => `
      <button class="seg${tab.key === state.status ? " on" : ""}" data-status="${tab.key}">${tab.label}</button>`,
    ).join("");

    const scopeOptions = [
      `<option value="">全部项目</option>`,
      ...state.scopes.map(
        (scope) =>
          `<option value="${esc(scope)}"${scope === state.scope ? " selected" : ""}>${esc(scope)}</option>`,
      ),
    ].join("");

    let stage = "";
    if (state.loading) {
      stage = `<div class="empty"><div class="spinner"></div><p>加载中…</p></div>`;
    } else if (!card) {
      stage = `
      <div class="empty">
        <p class="empty-title">${isQueue() ? "待审队列已清空" : "这里还没有卡片"}</p>
        <button class="btn btn-ghost" data-action="extract"${state.extracting ? " disabled" : ""}>提炼新候选</button>
      </div>`;
    } else {
      stage = cardHtml(card);
    }

    const actions = isQueue()
      ? `
      <footer class="actions">
        <button class="btn btn-approve" data-action="approve"${state.busy || state.loading || !card || state.editing ? " disabled" : ""}>通过<kbd>A</kbd></button>
        <button class="btn btn-reject" data-action="reject"${state.busy || state.loading || !card || state.editing ? " disabled" : ""}>拒绝<kbd>R</kbd></button>
        <button class="btn btn-edit" data-action="edit"${state.busy || state.loading || !card || state.editing ? " disabled" : ""}>改字再通过<kbd>E</kbd></button>
        <button class="btn btn-skip" data-action="skip"${state.busy || !card || state.editing || state.cards.length < 2 ? " disabled" : ""}>跳过<kbd>Space</kbd></button>
      </footer>`
      : card
        ? `
      <footer class="actions actions-nav">
        <button class="btn btn-ghost" data-action="prev"${state.cards.length < 2 ? " disabled" : ""}>上一张</button>
        <span class="pager">${state.index + 1} / ${state.cards.length}</span>
        <button class="btn btn-ghost" data-action="next"${state.cards.length < 2 ? " disabled" : ""}>下一张</button>
      </footer>`
        : "";

    root.innerHTML = `
    <section class="view review">
      <div class="review-top">
        <div class="progress">
          <div class="progress-bar"><i style="width:${percent}%"></i></div>
          <span class="progress-text">${
            isQueue()
              ? `待审 ${state.cards.length} 张 · 本次已处理 ${state.done}`
              : `共 ${state.cards.length} 张`
          }</span>
        </div>
        <div class="review-tools">
          <div class="segmented">${tabs}</div>
          <select class="select" data-role="scope" aria-label="按项目筛选">${scopeOptions}</select>
          <button class="btn btn-primary btn-sm" data-action="extract"${state.extracting ? " disabled" : ""}>
            ${state.extracting ? "提炼中…" : "提炼新候选"}
          </button>
        </div>
      </div>
      <div class="stage">${stage}</div>
      ${actions}
    </section>`;
  }

  root.addEventListener("click", (event) => {
    const target = (event.target as HTMLElement).closest<HTMLElement>("[data-action],[data-status]");
    if (!target) return;
    const status = target.dataset.status as CardFilterStatus | undefined;
    if (status) {
      if (status !== state.status) {
        state.status = status;
        void loadCards();
      }
      return;
    }
    switch (target.dataset.action) {
      case "approve":
        void review("approve", null);
        break;
      case "reject":
        void review("reject", null);
        break;
      case "edit":
        startEdit();
        break;
      case "skip":
        skip();
        break;
      case "save-edit":
        saveEdit();
        break;
      case "cancel-edit":
        cancelEdit();
        break;
      case "extract":
        void extract();
        break;
      case "prev":
        state.editing = false;
        state.index = (state.index - 1 + state.cards.length) % state.cards.length;
        render();
        break;
      case "next":
        skip();
        break;
    }
  });

  root.addEventListener("change", (event) => {
    const target = event.target as HTMLElement;
    if (target.dataset.role === "scope") {
      state.scope = (target as HTMLSelectElement).value || null;
      void loadCards();
    }
  });

  root.addEventListener("input", (event) => {
    const target = event.target as HTMLElement;
    if (target.id === "edit-content") {
      state.draft = (target as HTMLTextAreaElement).value;
    }
  });

  root.addEventListener("keydown", (event) => {
    const target = event.target as HTMLElement;
    if (target.id !== "edit-content") return;
    if (event.key === "Escape") {
      event.preventDefault();
      cancelEdit();
    } else if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      saveEdit();
    }
  });

  window.addEventListener("keydown", onKey);

  void (async () => {
    await loadScopes();
    await loadCards();
  })();

  return () => {
    loadToken += 1;
    window.removeEventListener("keydown", onKey);
  };
}
