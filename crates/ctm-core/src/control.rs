use std::fs;
use std::path::Path;

use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};

/// 平时默认检索模式：内置轻量向量 B（低内存）或外部 Hindsight A。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SearchEngineMode {
    BuiltinLocal,
    HindsightExternal,
}

impl Default for SearchEngineMode {
    fn default() -> Self {
        Self::BuiltinLocal
    }
}

/// Hindsight (A) 深度图谱整理调度策略（平时不常驻，按需临时拉起并自动关闭）。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum GraphSchedule {
    ManualOnly,
    DailyFirstSummary,
    Weekly,
}

impl Default for GraphSchedule {
    fn default() -> Self {
        Self::DailyFirstSummary
    }
}

/// Continuum 桌面应用控制面板统一配置。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ControlPanelConfig {
    /// 平时每 N 分钟轻量小同步（仅导入与本地视图/轻量索引 B，不开 A、不调大模型）
    pub sync_enabled: bool,
    pub sync_interval_minutes: u32,
    pub sync_on_logon: bool,
    /// 每天首次开机/大总结时自动触发 AI 提炼与复盘
    pub ai_daily_summary: bool,
    /// 默认语义检索引擎（默认 BuiltinLocal，避免常驻内存）
    pub default_search_engine: SearchEngineMode,
    /// Hindsight (A) 可选深度图谱配置
    pub hindsight_enabled: bool,
    pub hindsight_url: String,
    pub hindsight_llm_provider: String,
    pub hindsight_schedule: GraphSchedule,
    pub hindsight_auto_shutdown: bool,
    /// 最近一次手动或定时整理图谱的时间戳与结果摘要
    pub last_graph_run_at: Option<String>,
    pub last_graph_run_summary: Option<String>,
    /// Obsidian 生成目录（可选）
    pub obsidian_generated_dir: Option<String>,
}

impl Default for ControlPanelConfig {
    fn default() -> Self {
        Self {
            sync_enabled: true,
            sync_interval_minutes: 15,
            sync_on_logon: true,
            ai_daily_summary: true,
            default_search_engine: SearchEngineMode::BuiltinLocal,
            hindsight_enabled: true,
            hindsight_url: "http://127.0.0.1:8888".to_string(),
            hindsight_llm_provider: "openai-codex".to_string(),
            hindsight_schedule: GraphSchedule::DailyFirstSummary,
            hindsight_auto_shutdown: true,
            last_graph_run_at: None,
            last_graph_run_summary: None,
            obsidian_generated_dir: None,
        }
    }
}

impl ControlPanelConfig {
    pub fn load_or_default(path: &Path) -> Result<Self> {
        if !path.exists() {
            return Ok(Self::default());
        }
        let raw = fs::read_to_string(path)
            .with_context(|| format!("读取控制面板配置失败: {}", path.display()))?;
        let parsed: Self = serde_json::from_str(&raw)
            .with_context(|| format!("解析控制面板配置失败: {}", path.display()))?;
        Ok(parsed)
    }

    pub fn save(&self, path: &Path) -> Result<()> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let body = serde_json::to_string_pretty(self)?;
        let tmp = path.with_extension("json.tmp");
        fs::write(&tmp, body)?;
        fs::rename(&tmp, path)?;
        Ok(())
    }
}
