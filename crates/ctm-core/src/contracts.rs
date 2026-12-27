use serde::{Deserialize, Serialize};

use crate::analytics::{DailyActivity, HourBucket, KeywordItem, SourceUsage, WeekdayBucket};
use crate::reports::ReportDetail;

/// 看板与报告统一筛选对象。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct DashboardFilter {
    /// None 表示全局；Some(project_id) 表示按单个归一化项目筛选
    pub project_id: Option<String>,
    /// "7d" | "30d" | "90d" | "year" | "all"
    pub range: Option<String>,
    /// 空表示全部来源
    #[serde(default)]
    pub sources: Vec<String>,
    /// "user" | "all"
    pub activity_role: Option<String>,
}

/// 统一的项目身份摘要（合并 Windows 路径大小写/斜杠差异）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ProjectSummary {
    pub project_id: String,
    pub label: String,
    pub messages: usize,
    pub sessions: usize,
    pub last_active: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelUsageItem {
    pub model: String,
    pub provider_id: String,
    pub app_type: String,
    pub requests: usize,
    pub input_tokens: u64,
    pub output_tokens: u64,
    pub cache_read_tokens: u64,
    pub cache_creation_tokens: u64,
    pub cost_usd: f64,
    pub avg_latency_ms: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DailyUsagePoint {
    pub date: String,
    pub exact_tokens: u64,
    pub exact_cost_usd: f64,
    pub exact_requests: usize,
    pub estimated_tokens: u64,
}

/// FinOps 多口径对账结果：CC Switch 精确记录与未覆盖平台文本估算默认分开展示。
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct UsageBreakdown {
    pub cc_switch_available: bool,
    pub exact_requests: usize,
    pub exact_input_tokens: u64,
    pub exact_output_tokens: u64,
    pub exact_cache_read_tokens: u64,
    pub exact_cache_creation_tokens: u64,
    pub exact_total_tokens: u64,
    pub exact_cost_usd: f64,
    pub estimated_input_tokens: u64,
    pub estimated_output_tokens: u64,
    pub estimated_total_tokens: u64,
    pub estimation_note: String,
    pub dedup_warnings: Vec<String>,
    pub by_model: Vec<ModelUsageItem>,
    pub daily_usage: Vec<DailyUsagePoint>,
}

/// 作息与专注度洞察（严格仅基于用户主动 AI 互动时间，不采集电脑前台窗口）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RhythmInsight {
    pub peak_hour: Option<u8>,
    pub late_night_messages: usize,
    pub late_night_ratio: f64,
    pub focus_sessions_count: usize,
    pub avg_focus_minutes: f64,
    pub baseline_ready: bool,
    pub insight_text: String,
}

/// 点击关键词词云后反查出的原始对话命中记录。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct KeywordEvidenceHit {
    pub evidence_id: String,
    pub source: String,
    pub source_label: String,
    pub project_id: String,
    pub event_time: Option<String>,
    pub role: String,
    pub snippet: String,
    pub full_content: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DashboardPayload {
    pub range: String,
    pub project_id: Option<String>,
    pub total_messages: usize,
    pub user_messages: usize,
    pub assistant_messages: usize,
    pub total_sessions: usize,
    pub active_days: usize,
    pub top_source: Option<String>,
    pub daily: Vec<DailyActivity>,
    pub sources: Vec<SourceUsage>,
    pub hourly: Vec<HourBucket>,
    pub weekdays: Vec<WeekdayBucket>,
    pub keywords: Vec<KeywordItem>,
    pub usage: UsageBreakdown,
    pub rhythm: RhythmInsight,
    pub latest_daily_report: Option<ReportDetail>,
    pub latest_monthly_report: Option<ReportDetail>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AnalyticsEnvelope<T> {
    pub data: T,
    pub generated_at: String,
    /// "complete" | "partial" | "unknown"
    pub coverage: String,
    pub stale: bool,
    pub warnings: Vec<String>,
}
