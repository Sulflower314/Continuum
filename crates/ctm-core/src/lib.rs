//! Continuum v2 Rust 核心层：无缝兼容现有 Python 版 SQLite 数据库（tasks / memory / evidence），
//! 并为 Tauri 桌面应用与原生 CLI 提供统一的数据读写、记忆卡片审核、图谱快照与控制面板配置能力。

pub mod control;
pub mod memory;
pub mod paths;
pub mod tasks;

pub use control::{ControlPanelConfig, GraphSchedule, SearchEngineMode};
pub use memory::{GraphSnapshot, MemoryCard, MemoryStats, MemoryStatus, MemoryStore, ReviewAction};
pub use paths::ContinuumPaths;
pub use tasks::{TaskItem, TaskStore};
