//! Continuum v2 Rust 核心层：无缝兼容现有 Python 版 SQLite 数据库（tasks / memory / evidence），
//! 并为 Tauri 桌面应用与原生 CLI 提供统一的数据读写、记忆卡片审核、图谱快照与控制面板配置能力。

pub mod analytics;
pub mod analytics_db;
pub mod cc_switch;
pub mod contracts;
pub mod control;
pub mod memory;
pub mod paths;
pub mod reports;
pub mod tasks;

pub use analytics::{AnalyticsEngine, DashboardAnalytics};
pub use analytics_db::{normalize_project_id, AnalyticsDb, RefreshStats};
pub use cc_switch::{load_cc_switch_usage, CcSwitchAdapter};
pub use contracts::{
    AnalyticsEnvelope, DailyUsagePoint, DashboardFilter, DashboardPayload, KeywordEvidenceHit,
    ModelUsageItem, ProjectSummary, RhythmInsight, UsageBreakdown,
};
pub use control::{ControlPanelConfig, GraphSchedule, SearchEngineMode};
pub use memory::{GraphSnapshot, MemoryCard, MemoryStats, MemoryStatus, MemoryStore, ReviewAction};
pub use paths::ContinuumPaths;
pub use reports::{ReportDetail, ReportListItem, ReportReader};
pub use tasks::{TaskItem, TaskStore};
