export type ToastTone = "ok" | "warn" | "error" | "info";

let container: HTMLElement | null = null;

function ensureContainer(): HTMLElement {
  if (!container) {
    container = document.createElement("div");
    container.className = "toasts";
    container.setAttribute("role", "status");
    container.setAttribute("aria-live", "polite");
    document.body.appendChild(container);
  }
  return container;
}

export function toast(message: string, tone: ToastTone = "info", detail?: string): void {
  const host = ensureContainer();
  const item = document.createElement("div");
  item.className = `toast toast-${tone}`;
  const title = document.createElement("div");
  title.className = "toast-title";
  title.textContent = message;
  item.appendChild(title);
  if (detail) {
    const sub = document.createElement("div");
    sub.className = "toast-detail";
    sub.textContent = detail.length > 160 ? `${detail.slice(0, 160)}…` : detail;
    item.appendChild(sub);
  }
  host.appendChild(item);
  requestAnimationFrame(() => item.classList.add("in"));
  window.setTimeout(() => {
    item.classList.remove("in");
    window.setTimeout(() => item.remove(), 220);
  }, 2400);
}

export function errorMessage(error: unknown): string {
  if (typeof error === "string") return error;
  if (error instanceof Error) return error.message;
  return String(error);
}
