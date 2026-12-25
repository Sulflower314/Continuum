"""Obsidian Craft / Notion / Arc 现代圆润卡片暗夜风格 CSS Snippet 受控生成器。

风格定位：
- 深色暗夜为主：温和的深靛蓝画布层次（告别死灰黑），14px 圆润卡片 + 柔和弥散阴影 + 极细高光描边；
- 宽屏舒展（max-width: 1180px）：充分展开表格、Chart.js 交互图表与热力日历；
- 顶部 YAML 属性栏默认收起/隐藏，打开页面直入主题；
- 彩色四色微光 KPI 卡片、饱满圆角导航胶囊、生动 Emoji / 图标点缀、精致状态胶囊。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

_CSS_MARKER_RE = re.compile(rb"^/\* continuum:css-snippet:v1 sha256=([0-9a-f]{64}) \*/$")

CONTINUUM_LINEAR_CSS_BODY = """\
/* Continuum Craft / Arc 现代圆润卡片暗夜视觉系统 — 由 ctm obsidian css 自动生成 */

/* ── 1. 全局暗夜色彩层次与宽屏氛围（作用于整个 Vault） ────────────────── */
body {
  --ct-radius-sm: 8px;
  --ct-radius: 14px;
  --ct-radius-pill: 999px;
  --ct-blue: #60a5fa;
  --ct-indigo: #818cf8;
  --ct-violet: #c084fc;
  --ct-emerald: #34d399;
  --ct-amber: #fbbf24;
  --ct-coral: #fb923c;
  --ct-cyan: #38bdf8;
  --ct-slate: #94a3b8;
  --file-line-width: 1180px;
  font-family: var(--font-interface), -apple-system, BlinkMacSystemFont, "SF Pro Display", "PingFang SC", "Microsoft YaHei", sans-serif;
  -webkit-font-smoothing: antialiased;
}

body.theme-dark {
  --background-primary: #151822;
  --background-primary-alt: #191d2a;
  --background-secondary: #11141d;
  --background-secondary-alt: #0e1118;
  --ct-card-bg: #1c2130;
  --ct-card-bg-elevated: #22283a;
  --ct-card-hover: #262e42;
  --ct-border: rgba(148, 163, 184, 0.14);
  --ct-border-strong: rgba(148, 163, 184, 0.24);
  --ct-shadow: 0 8px 24px rgba(5, 8, 18, 0.34);
  --ct-shadow-hover: 0 12px 30px rgba(5, 8, 18, 0.48);
  --ct-empty-box: #262e42;
  --ct-empty-box-border: rgba(148, 163, 184, 0.14);
}

body.theme-light {
  --background-primary: #f8fafc;
  --background-secondary: #f1f5f9;
  --ct-card-bg: #ffffff;
  --ct-card-bg-elevated: #ffffff;
  --ct-card-hover: #f8fafc;
  --ct-border: rgba(15, 23, 42, 0.09);
  --ct-border-strong: rgba(15, 23, 42, 0.16);
  --ct-shadow: 0 6px 20px rgba(15, 23, 42, 0.06);
  --ct-shadow-hover: 0 10px 28px rgba(15, 23, 42, 0.10);
  --ct-empty-box: #e2e8f0;
  --ct-empty-box-border: rgba(15, 23, 42, 0.08);
}

/* 左侧文件树：Craft/Arc 圆润悬浮质感 */
.nav-file-title,
.nav-folder-title {
  border-radius: 9px !important;
  padding: 5px 8px !important;
  margin-bottom: 2px;
  transition: background 0.16s ease, color 0.16s ease, transform 0.14s ease;
}

.nav-file-title:hover,
.nav-folder-title:hover {
  background: rgba(129, 140, 248, 0.10) !important;
}

.nav-file-title.is-active {
  background: linear-gradient(90deg, rgba(96, 165, 250, 0.20), rgba(192, 132, 252, 0.12)) !important;
  color: #e2ecff !important;
  font-weight: 600;
  box-shadow: inset 3px 0 0 var(--ct-blue);
}

/* 顶部标签页更圆润精致 */
.workspace-tab-header.is-active {
  border-radius: 10px 10px 0 0;
}

/* ── 2. 宽屏舒展画布 + 默认隐藏顶部 YAML 属性栏 ───────────────────────── */
.continuum-linear {
  --ct-gap: 14px;
  --table-edge-cell-padding-first: 20px;
  --table-edge-cell-padding-last: 20px;
  --table-cell-padding: 11px 16px;
  --table-column-first-border-width: 0;
  --table-column-last-border-width: 0;
  line-height: 1.7;
}

.continuum-linear .metadata-container {
  display: none !important;
}

.continuum-linear .markdown-preview-sizer,
.continuum-linear .cm-sizer {
  max-width: 1180px !important;
  padding-left: 28px !important;
  padding-right: 28px !important;
}

/* 清晰高对比纯色 H1（不使用 background-clip: text，确保彩色 Emoji 正常显示） */
.continuum-linear h1,
.continuum-linear .HyperMD-header-1 {
  font-size: 1.88em !important;
  font-weight: 740 !important;
  letter-spacing: -0.025em;
  line-height: 1.3;
  margin-top: 0.15em !important;
  margin-bottom: 0.65em !important;
  background: none !important;
  -webkit-background-clip: border-box !important;
  background-clip: border-box !important;
  color: #f1f5f9 !important;
}

body.theme-light .continuum-linear h1,
body.theme-light .continuum-linear .HyperMD-header-1 {
  background: none !important;
  color: #0f172a !important;
}

/* 悬浮预览框（Page Preview）圆润留白与字号优化 */
.popover.hover-popover {
  border-radius: var(--ct-radius) !important;
  border: 1px solid var(--ct-border-strong) !important;
  box-shadow: 0 18px 44px rgba(3, 6, 16, 0.55) !important;
}

.popover.hover-popover .continuum-linear .markdown-preview-sizer {
  padding: 18px 22px !important;
}

.popover.hover-popover .continuum-linear h1 {
  font-size: 1.38em !important;
}

.continuum-linear h2,
.continuum-linear .HyperMD-header-2 {
  font-size: 1.12em !important;
  font-weight: 660 !important;
  letter-spacing: -0.01em;
  color: var(--text-normal);
  margin-top: 2em !important;
  margin-bottom: 0.85em !important;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--ct-border);
}

.continuum-linear h3,
.continuum-linear .HyperMD-header-3 {
  font-size: 1.0em !important;
  font-weight: 630 !important;
  margin-top: 1.35em !important;
  margin-bottom: 0.55em !important;
}

.continuum-linear code,
.continuum-linear td,
.continuum-linear th {
  font-variant-numeric: tabular-nums;
}

/* ── 3. 圆润彩色状态胶囊 ──────────────────────────────────────────────── */
.continuum-linear a.tag[href^="#ct/"] {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 10px 2px 8px;
  border-radius: var(--ct-radius-pill);
  font-size: 0.76em;
  font-weight: 600;
  line-height: 1.5;
  border: 1px solid var(--ct-border);
  background: var(--ct-card-bg-elevated);
  color: var(--text-muted);
  text-decoration: none;
  vertical-align: middle;
}

.continuum-linear a.tag[href^="#ct/"]::before {
  content: "";
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}

.continuum-linear a.tag[href="#ct/active"] {
  color: var(--ct-blue);
  border-color: rgba(96, 165, 250, 0.36);
  background: rgba(96, 165, 250, 0.14);
}

.continuum-linear a.tag[href="#ct/completed"] {
  color: var(--ct-emerald);
  border-color: rgba(52, 211, 153, 0.36);
  background: rgba(52, 211, 153, 0.14);
}

.continuum-linear a.tag[href="#ct/planned"] {
  color: var(--ct-slate);
  border-color: rgba(148, 163, 184, 0.32);
  background: rgba(148, 163, 184, 0.12);
}

.continuum-linear a.tag[href="#ct/blocked"] {
  color: var(--ct-coral);
  border-color: rgba(251, 146, 60, 0.42);
  background: rgba(251, 146, 60, 0.15);
}

.continuum-linear a.tag[href="#ct/needs_user"] {
  color: var(--ct-amber);
  border-color: rgba(251, 191, 36, 0.42);
  background: rgba(251, 191, 36, 0.15);
}

.continuum-linear a.tag[href="#ct/user"] {
  color: var(--ct-cyan);
  border-color: rgba(56, 189, 248, 0.36);
  background: rgba(56, 189, 248, 0.13);
}

.continuum-linear a.tag[href="#ct/ai"] {
  color: var(--ct-violet);
  border-color: rgba(192, 132, 252, 0.36);
  background: rgba(192, 132, 252, 0.13);
}

/* ── 4. 饱满圆角胶囊导航栏（> [!nav]） ──────────────────────────────────── */
.continuum-linear .callout[data-callout="nav"] {
  border: none !important;
  background: transparent !important;
  padding: 0 !important;
  margin: 4px 0 20px !important;
  box-shadow: none !important;
}

.continuum-linear .callout[data-callout="nav"] > .callout-title {
  display: none !important;
}

.continuum-linear .callout[data-callout="nav"] > .callout-content {
  padding: 0 !important;
}

.continuum-linear .callout[data-callout="nav"] p {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 9px;
  margin: 0;
  color: transparent;
  font-size: 0.87em;
}

.continuum-linear .callout[data-callout="nav"] a.internal-link {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 6px 15px;
  border-radius: var(--ct-radius-pill);
  border: 1px solid var(--ct-border);
  background: var(--ct-card-bg);
  color: var(--text-normal);
  font-weight: 560;
  text-decoration: none;
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.18);
  transition: all 0.16s ease;
}

.continuum-linear .callout[data-callout="nav"] a.internal-link:hover {
  border-color: rgba(96, 165, 250, 0.55);
  background: linear-gradient(135deg, rgba(96, 165, 250, 0.22), rgba(192, 132, 252, 0.16));
  color: #ffffff;
  transform: translateY(-1px);
  box-shadow: 0 6px 18px rgba(96, 165, 250, 0.18);
}

/* ── 5. 四色微光圆润 KPI 指标卡片（Craft / Arc 现代卡片质感） ──────────── */
.continuum-linear .callout[data-callout="metrics"] {
  border: none !important;
  background: transparent !important;
  padding: 0 !important;
  margin: 8px 0 22px !important;
  box-shadow: none !important;
}

.continuum-linear .callout[data-callout="metrics"] > .callout-title {
  display: none !important;
}

.continuum-linear .callout[data-callout="metrics"] > .callout-content {
  padding: 0 !important;
}

.continuum-linear .callout[data-callout="metrics"] table {
  width: 100%;
  border-collapse: separate;
  border-spacing: 0;
  margin: 0 !important;
}

.continuum-linear .callout[data-callout="metrics"] thead {
  display: none;
}

.continuum-linear .callout[data-callout="metrics"] tbody {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--ct-gap);
  align-items: stretch;
}

.continuum-linear .callout[data-callout="metrics"] tr {
  position: relative;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  min-height: 102px;
  padding: 15px 18px;
  border-radius: var(--ct-radius);
  border: 1px solid var(--ct-border);
  background: linear-gradient(160deg, var(--ct-card-bg-elevated), var(--ct-card-bg));
  box-shadow: var(--ct-shadow), inset 0 1px 0 rgba(255, 255, 255, 0.06);
  overflow: hidden;
  transition: transform 0.18s ease, box-shadow 0.18s ease, border-color 0.18s ease;
}

.continuum-linear .callout[data-callout="metrics"] tr::before {
  content: "";
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  height: 3px;
  background: linear-gradient(90deg, var(--ct-blue), var(--ct-indigo));
  opacity: 0.85;
}

.continuum-linear .callout[data-callout="metrics"] tr:nth-child(2)::before {
  background: linear-gradient(90deg, var(--ct-coral), var(--ct-amber));
}

.continuum-linear .callout[data-callout="metrics"] tr:nth-child(3)::before {
  background: linear-gradient(90deg, var(--ct-emerald), var(--ct-cyan));
}

.continuum-linear .callout[data-callout="metrics"] tr:nth-child(4)::before {
  background: linear-gradient(90deg, var(--ct-violet), var(--ct-blue));
}

.continuum-linear .callout[data-callout="metrics"] tr:hover {
  transform: translateY(-2px);
  border-color: var(--ct-border-strong);
  box-shadow: var(--ct-shadow-hover);
}

.continuum-linear .callout[data-callout="metrics"] td {
  border: none !important;
  padding: 0 !important;
  text-align: left !important;
  background: transparent !important;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.continuum-linear .callout[data-callout="metrics"] td:nth-child(1) {
  color: var(--text-muted);
  font-size: 0.78em;
  font-weight: 600;
}

.continuum-linear .callout[data-callout="metrics"] td:nth-child(2) {
  font-size: 1.8em;
  font-weight: 760;
  letter-spacing: -0.03em;
  line-height: 1.2;
  margin: 4px 0;
}

.continuum-linear .callout[data-callout="metrics"] td:nth-child(3) {
  color: var(--text-faint);
  font-size: 0.76em;
}

/* ── 6. 现代圆润 Callout 卡片（焦点卡、AI 复盘卡、会话折叠卡） ────────── */
.continuum-linear .callout {
  border-radius: var(--ct-radius);
  border: 1px solid var(--ct-border);
  margin: 14px 0;
  padding: 14px 18px;
  background: var(--ct-card-bg);
  box-shadow: var(--ct-shadow);
}

.continuum-linear .callout > .callout-title {
  font-weight: 650;
  font-size: 0.94em;
  gap: 6px;
}

/* 自定义标题已带 Emoji / 徽章的 Callout 隐藏默认铅笔图标，消除双重图标 */
.continuum-linear .callout[data-callout="ai"] > .callout-title > .callout-icon,
.continuum-linear .callout[data-callout="focus"] > .callout-title > .callout-icon,
.continuum-linear .callout[data-callout="active"] > .callout-title > .callout-icon,
.continuum-linear .callout[data-callout="blocked"] > .callout-title > .callout-icon,
.continuum-linear .callout[data-callout="completed"] > .callout-title > .callout-icon,
.continuum-linear .callout[data-callout="panel"] > .callout-title > .callout-icon {
  display: none !important;
}

/* 社区标准 Modular CSS Layout：多列并排卡片（> [!multi-column]） */
.continuum-linear .callout[data-callout="multi-column"] {
  border: none !important;
  background: transparent !important;
  box-shadow: none !important;
  padding: 0 !important;
  margin: 12px 0 18px !important;
}

.continuum-linear .callout[data-callout="multi-column"] > .callout-title {
  display: none !important;
}

.continuum-linear .callout[data-callout="multi-column"] > .callout-content {
  display: flex;
  flex-wrap: nowrap;
  gap: 16px;
  align-items: stretch;
  padding: 0 !important;
  overflow: visible;
}

.continuum-linear .callout[data-callout="multi-column"] > .callout-content > .callout {
  flex: 1 1 0;
  min-width: 0;
  margin: 0 !important;
}

.continuum-linear .callout[data-callout="multi-column"] > .callout-content > .callout[data-callout="focus"] {
  flex: 1.45 1 0;
}

.continuum-linear .callout[data-callout="panel"] {
  --callout-color: 129, 140, 248;
  border-left: 3.5px solid var(--ct-indigo);
  background: linear-gradient(155deg, rgba(129, 140, 248, 0.10), var(--ct-card-bg) 65%);
}

.continuum-linear .callout[data-callout="panel"] ul {
  margin: 6px 0 0 !important;
  padding-left: 0 !important;
  list-style: none !important;
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.continuum-linear .callout[data-callout="panel"] li {
  margin: 0 !important;
}

.continuum-linear .callout[data-callout="panel"] a.internal-link {
  display: flex;
  align-items: center;
  padding: 7px 12px;
  border-radius: 9px;
  border: 1px solid var(--ct-border);
  background: rgba(148, 163, 184, 0.06);
  color: var(--text-normal);
  font-weight: 540;
  text-decoration: none;
  transition: all 0.15s ease;
}

.continuum-linear .callout[data-callout="panel"] a.internal-link:hover {
  border-color: rgba(96, 165, 250, 0.50);
  background: rgba(96, 165, 250, 0.14);
  color: #ffffff;
  transform: translateX(2px);
}

.continuum-linear .callout[data-callout="focus"] {
  --callout-color: 96, 165, 250;
  border-left: 3.5px solid var(--ct-blue);
  background: linear-gradient(135deg, rgba(96, 165, 250, 0.13), var(--ct-card-bg) 62%);
}

.continuum-linear .callout[data-callout="ai"] {
  --callout-color: 192, 132, 252;
  border-left: 3.5px solid var(--ct-violet);
  background: linear-gradient(135deg, rgba(192, 132, 252, 0.14), rgba(96, 165, 250, 0.06) 45%, var(--ct-card-bg) 82%);
}

.continuum-linear .callout[data-callout="active"] {
  --callout-color: 96, 165, 250;
  background: var(--ct-card-bg);
  box-shadow: 0 4px 14px rgba(5, 8, 18, 0.22);
  transition: border-color 0.16s ease, background 0.16s ease;
}

.continuum-linear .callout[data-callout="active"]:hover {
  border-color: rgba(96, 165, 250, 0.35);
  background: var(--ct-card-hover);
}

.continuum-linear .callout[data-callout="blocked"] {
  --callout-color: 251, 146, 60;
  border-left: 3.5px solid var(--ct-coral);
  background: linear-gradient(135deg, rgba(251, 146, 60, 0.13), var(--ct-card-bg) 68%);
}

.continuum-linear .callout[data-callout="completed"] {
  --callout-color: 52, 211, 153;
  border-left: 3.5px solid var(--ct-emerald);
  background: linear-gradient(135deg, rgba(52, 211, 153, 0.11), var(--ct-card-bg) 68%);
}

.continuum-linear .callout[data-callout="info"],
.continuum-linear .callout[data-callout="quote"] {
  --callout-color: 148, 163, 184;
  background: rgba(28, 33, 48, 0.55);
  box-shadow: none;
  padding: 10px 15px;
  font-size: 0.89em;
}

/* ── 7. 卡片化表格（彻底覆盖 Minimal 负边距与首列零内边距，杜绝左列截断） ─ */
.continuum-linear .table-wrapper,
.continuum-linear .el-table {
  overflow-x: auto;
  margin: 12px 0 20px;
}

.continuum-linear table:not(.heatmap-calendar-graph table):not(.callout[data-callout="metrics"] table),
.continuum-linear .markdown-preview-view table:not(.heatmap-calendar-graph table):not(.callout[data-callout="metrics"] table),
.continuum-linear .markdown-rendered table:not(.heatmap-calendar-graph table):not(.callout[data-callout="metrics"] table),
.continuum-linear .dataview.table-view-table {
  width: 100% !important;
  max-width: 100% !important;
  margin: 0 !important;
  margin-left: 0 !important;
  margin-right: 0 !important;
  box-sizing: border-box !important;
  border-collapse: separate !important;
  border-spacing: 0 !important;
  font-size: 0.91em;
  border: 1px solid var(--ct-border) !important;
  border-radius: var(--ct-radius) !important;
  overflow: visible !important;
  background: var(--ct-card-bg) !important;
  box-shadow: var(--ct-shadow);
}

.continuum-linear table:not(.callout[data-callout="metrics"] table) th,
.continuum-linear .dataview.table-view-table thead > tr > th {
  color: var(--text-muted);
  font-weight: 620;
  font-size: 0.81em;
  padding: 12px 16px !important;
  border: none !important;
  border-bottom: 1px solid var(--ct-border-strong) !important;
  background: var(--ct-card-bg-elevated) !important;
  white-space: nowrap;
}

.continuum-linear table:not(.callout[data-callout="metrics"] table) td,
.continuum-linear .dataview.table-view-table tbody > tr > td {
  padding: 11px 16px !important;
  border: none !important;
  border-bottom: 1px solid var(--ct-border) !important;
  vertical-align: top;
}

/* 强制首列与末列留足安全内边距，彻底覆盖 Minimal 的 padding-inline-start: 0 与 .table-cell-wrapper */
.continuum-linear table:not(.callout[data-callout="metrics"] table) th:first-child,
.continuum-linear table:not(.callout[data-callout="metrics"] table) td:first-child,
.continuum-linear .markdown-preview-view table:not(.callout[data-callout="metrics"] table) th:first-child,
.continuum-linear .markdown-preview-view table:not(.callout[data-callout="metrics"] table) td:first-child,
.continuum-linear .markdown-source-view.mod-cm6 table:not(.callout[data-callout="metrics"] table) th:first-child,
.continuum-linear .markdown-source-view.mod-cm6 table:not(.callout[data-callout="metrics"] table) td:first-child,
.continuum-linear .dataview.table-view-table th:first-child,
.continuum-linear .dataview.table-view-table td:first-child {
  padding-left: 20px !important;
  padding-inline-start: 20px !important;
}

.continuum-linear table:not(.callout[data-callout="metrics"] table) th:last-child,
.continuum-linear table:not(.callout[data-callout="metrics"] table) td:last-child,
.continuum-linear .markdown-preview-view table:not(.callout[data-callout="metrics"] table) th:last-child,
.continuum-linear .markdown-preview-view table:not(.callout[data-callout="metrics"] table) td:last-child,
.continuum-linear .markdown-source-view.mod-cm6 table:not(.callout[data-callout="metrics"] table) th:last-child,
.continuum-linear .markdown-source-view.mod-cm6 table:not(.callout[data-callout="metrics"] table) td:last-child,
.continuum-linear .dataview.table-view-table th:last-child,
.continuum-linear .dataview.table-view-table td:last-child {
  padding-right: 20px !important;
  padding-inline-end: 20px !important;
}

.continuum-linear td:first-child .table-cell-wrapper,
.continuum-linear th:first-child .table-cell-wrapper {
  padding-inline-start: 0 !important;
}

.continuum-linear td:last-child .table-cell-wrapper,
.continuum-linear th:last-child .table-cell-wrapper {
  padding-inline-end: 0 !important;
}

/* 仅对四角单元格做圆角裁切，避免 table overflow:hidden 误伤内容 */
.continuum-linear table:not(.callout[data-callout="metrics"] table) thead tr:first-child th:first-child {
  border-top-left-radius: calc(var(--ct-radius) - 1px);
}

.continuum-linear table:not(.callout[data-callout="metrics"] table) thead tr:first-child th:last-child {
  border-top-right-radius: calc(var(--ct-radius) - 1px);
}

.continuum-linear table:not(.callout[data-callout="metrics"] table) tbody tr:last-child td:first-child {
  border-bottom-left-radius: calc(var(--ct-radius) - 1px);
}

.continuum-linear table:not(.callout[data-callout="metrics"] table) tbody tr:last-child td:last-child {
  border-bottom-right-radius: calc(var(--ct-radius) - 1px);
}

.continuum-linear table tbody tr:last-child td {
  border-bottom: none !important;
}

.continuum-linear table:not(.callout[data-callout="metrics"] table) tbody tr:hover td,
.continuum-linear .dataview.table-view-table tbody > tr:hover > td {
  background: rgba(96, 165, 250, 0.08) !important;
}

/* 恢复 metrics 卡片内部表格无外框、无阴影 */
.continuum-linear .callout[data-callout="metrics"] table {
  border: none !important;
  border-radius: 0 !important;
  background: transparent !important;
  box-shadow: none !important;
  overflow: visible !important;
}

.continuum-linear .heatmap-calendar-graph {
  padding: 18px 22px !important;
  border-radius: var(--ct-radius);
  border: 1px solid var(--ct-border);
  background: linear-gradient(160deg, var(--ct-card-bg-elevated), var(--ct-card-bg));
  box-shadow: var(--ct-shadow);
  margin: 12px 0 18px;
  overflow-x: auto;
}

.continuum-linear .heatmap-calendar-boxes li {
  border-radius: 4px !important;
  transition: transform 0.14s ease, box-shadow 0.14s ease;
}

.continuum-linear .heatmap-calendar-boxes li.isEmpty {
  background-color: var(--ct-empty-box) !important;
  box-shadow: inset 0 0 0 1px var(--ct-empty-box-border);
}

.continuum-linear .heatmap-calendar-boxes li.hasData {
  box-shadow: 0 0 10px rgba(96, 165, 250, 0.36);
}

.continuum-linear .heatmap-calendar-boxes li.hasData:hover {
  transform: scale(1.28);
  z-index: 3;
  box-shadow: 0 0 14px rgba(192, 132, 252, 0.65);
}

.continuum-linear .block-language-chart {
  padding: 18px 22px;
  border-radius: var(--ct-radius);
  border: 1px solid var(--ct-border);
  background: linear-gradient(160deg, var(--ct-card-bg-elevated), var(--ct-card-bg));
  box-shadow: var(--ct-shadow);
  margin: 12px 0 22px;
}

/* ── 8. 按日对话流：圆润对话卡片时间轴 ────────────────────────────────── */
.continuum-day .markdown-preview-view ul,
.continuum-day .markdown-reading-view ul {
  list-style: none;
  padding-left: 18px;
  border-left: 2px solid rgba(96, 165, 250, 0.28);
  margin-left: 6px;
}

.continuum-day .markdown-preview-view ul > li,
.continuum-day .markdown-reading-view ul > li {
  position: relative;
  padding: 10px 14px;
  margin-bottom: 10px;
  border-radius: 11px;
  border: 1px solid var(--ct-border);
  background: var(--ct-card-bg);
}

.continuum-day .markdown-preview-view ul > li::before {
  content: "";
  position: absolute;
  left: -24px;
  top: 16px;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--ct-blue);
  box-shadow: 0 0 0 3px var(--background-primary);
}

.continuum-day ul ul {
  border-left: none !important;
  padding-left: 0 !important;
  margin: 5px 0 0 !important;
}

.continuum-day ul ul > li {
  border: none !important;
  background: transparent !important;
  padding: 0 !important;
  margin: 0 !important;
  opacity: 0.42;
  font-size: 0.8em;
  transition: opacity 0.16s ease;
}

.continuum-day ul ul > li::before {
  display: none !important;
}

.continuum-day ul > li:hover ul > li {
  opacity: 0.96;
}

@media (max-width: 820px) {
  .continuum-linear .callout[data-callout="metrics"] tbody {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .continuum-linear .callout[data-callout="multi-column"] > .callout-content {
    flex-wrap: wrap;
  }
  .continuum-linear .callout[data-callout="multi-column"] > .callout-content > .callout {
    flex: 1 1 100% !important;
  }
}
"""


def render_css_snippet() -> str:
    normalized = CONTINUUM_LINEAR_CSS_BODY.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.endswith("\n"):
        normalized += "\n"
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return f"/* continuum:css-snippet:v1 sha256={digest} */\n{normalized}"


def _is_generated_css(content: bytes) -> bool:
    first_line, sep, body = content.partition(b"\n")
    if not sep:
        return False
    match = _CSS_MARKER_RE.fullmatch(first_line)
    return match is not None and hashlib.sha256(body).hexdigest().encode("ascii") == match.group(1)


def _source_repo_root(path: Path) -> Path | None:
    for candidate in (path, *path.parents):
        if (candidate / "pyproject.toml").is_file() and (candidate / "src" / "continuum").is_dir():
            return candidate
    return None


def write_css_snippet(
    snippet_path: Path | str,
    *,
    repository_root: Path | None = None,
    enable: bool = False,
    dry_run: bool = False,
) -> dict[str, object]:
    """受控生成 Continuum Craft / Arc 现代卡片 CSS Snippet，可选自动在 Obsidian 中启用。"""

    target = Path(snippet_path).expanduser().resolve(strict=False)
    if target.suffix.casefold() != ".css":
        raise ValueError(f"CSS Snippet 路径必须以 .css 结尾: {target}")

    protected_roots = [
        _source_repo_root(Path(__file__).resolve().parent),
        _source_repo_root(Path.cwd().resolve()),
        Path(repository_root).expanduser().resolve(strict=False) if repository_root else None,
    ]
    for repo in protected_roots:
        if repo is not None and (target == repo or target.is_relative_to(repo)):
            raise ValueError(f"拒绝把 CSS Snippet 写入源码仓库: {target}")

    if target.is_symlink():
        raise ValueError(f"拒绝写入符号链接: {target}")
    if target.exists() and target.is_dir():
        raise ValueError(f"目标路径是目录: {target}")

    rendered = render_css_snippet().encode("utf-8")
    previous = target.read_bytes() if target.exists() else None
    if previous is not None and not _is_generated_css(previous):
        raise ValueError(f"拒绝覆盖非 Continuum 生成或已被手工修改的 CSS 文件: {target}")

    changed = previous != rendered
    enabled_in_appearance = False
    appearance_path: Path | None = None

    if not dry_run:
        if changed:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
            temp_path = Path(temp_name)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(rendered)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_path, target)
            except Exception:
                temp_path.unlink(missing_ok=True)
                raise

        if enable and target.parent.name == "snippets" and target.parent.parent.name == ".obsidian":
            appearance_path = target.parent.parent / "appearance.json"
            enabled_in_appearance = _enable_snippet_in_appearance(appearance_path, target.stem)

    return {
        "snippet_path": str(target),
        "snippet_name": target.stem,
        "changed": changed,
        "dry_run": dry_run,
        "enabled": enabled_in_appearance,
        "appearance_path": str(appearance_path) if appearance_path else None,
    }


def _enable_snippet_in_appearance(appearance_path: Path, snippet_name: str) -> bool:
    data: dict[str, object] = {}
    if appearance_path.is_file():
        try:
            loaded = json.loads(appearance_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            return False
    raw_list = data.get("enabledCssSnippets")
    snippets = [str(x) for x in raw_list] if isinstance(raw_list, list) else []
    if snippet_name not in snippets:
        snippets.append(snippet_name)
        data["enabledCssSnippets"] = snippets
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        fd, temp_name = tempfile.mkstemp(prefix=".appearance.json.", suffix=".tmp", dir=appearance_path.parent)
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, appearance_path)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
    return True
