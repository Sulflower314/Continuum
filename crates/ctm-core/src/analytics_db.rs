//! 本地 `analytics.db` 增量预聚合数据仓。
//!
//! 只存轻量统计事实与关键词倒排（绝不复制证据正文），毫秒级服务看板筛选与词云反查；
//! 正文仅在用户点击关键词反查时按 evidence_id 回 `evidence.db` 只读拉取。

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::time::Duration;

use anyhow::{Context, Result};
use chrono::{Datelike, Duration as ChronoDuration, Local, Timelike, Utc};
use rusqlite::types::Value;
use rusqlite::{params, params_from_iter, Connection, OpenFlags};
use serde::{Deserialize, Serialize};

use crate::analytics::{
    estimate_tokens, extract_keywords_into, heat_level, is_auto_noise, parse_to_local,
    pretty_source_label, DailyActivity, HourBucket, KeywordItem, SourceUsage, WeekdayBucket,
};
use crate::cc_switch::load_cc_switch_usage;
use crate::contracts::{
    AnalyticsEnvelope, DailyUsagePoint, DashboardFilter, DashboardPayload, KeywordEvidenceHit,
    ProjectSummary, RhythmInsight, UsageBreakdown,
};
use crate::paths::ContinuumPaths;
use crate::reports::ReportDetail;

const SOURCE_KEY_EVIDENCE: &str = "evidence_messages";
const FOCUS_GAP_SECONDS: i64 = 15 * 60;
const MAX_KEYWORDS_PER_DOC: usize = 40;

const SCHEMA_SQL: &str = r#"
CREATE TABLE IF NOT EXISTS source_state(
    source_key TEXT PRIMARY KEY,
    watermark TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS message_facts(
    evidence_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    source TEXT NOT NULL,
    project_id TEXT NOT NULL,
    project_label TEXT NOT NULL,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    local_date TEXT,
    local_hour INTEGER,
    local_weekday INTEGER,
    ts_epoch INTEGER,
    est_tokens INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_facts_project_date ON message_facts(project_id, local_date);
CREATE INDEX IF NOT EXISTS idx_facts_local_date ON message_facts(local_date);
CREATE INDEX IF NOT EXISTS idx_facts_role_ts ON message_facts(role, ts_epoch);
CREATE TABLE IF NOT EXISTS keyword_postings(
    keyword TEXT NOT NULL,
    evidence_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    local_date TEXT,
    PRIMARY KEY(keyword, evidence_id)
);
CREATE INDEX IF NOT EXISTS idx_kw_lookup ON keyword_postings(keyword, project_id, local_date);
CREATE INDEX IF NOT EXISTS idx_kw_evidence ON keyword_postings(evidence_id);
"#;

/// 增量刷新统计结果。
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct RefreshStats {
    pub upserted: usize,
    pub removed: usize,
    pub skipped: bool,
    pub total_rows: usize,
}

/// 统一项目身份归一化：合并 Windows 盘符大小写与正反斜杠差异。
pub fn normalize_project_id(workspace: &str) -> (String, String) {
    let trimmed = workspace.trim();
    if trimmed.is_empty() {
        return ("personal".to_string(), "个人对话".to_string());
    }
    let replaced = trimmed.replace('\\', "/");
    let stripped = replaced.trim_end_matches('/');
    if stripped.is_empty() {
        return (replaced.clone(), replaced);
    }
    let mut project_id = stripped.to_string();
    let bytes = project_id.as_bytes();
    if bytes.len() >= 2 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' {
        let lower_drive = (bytes[0] as char).to_ascii_lowercase().to_string();
        project_id.replace_range(0..1, &lower_drive);
    }
    let label = project_id
        .rsplit('/')
        .find(|seg| !seg.is_empty())
        .unwrap_or(project_id.as_str())
        .to_string();
    (project_id, label)
}

pub(crate) fn range_cutoff_date(range: &str) -> Option<String> {
    let now = Local::now();
    match range {
        "7d" => Some((now - ChronoDuration::days(7)).format("%Y-%m-%d").to_string()),
        "30d" => Some((now - ChronoDuration::days(30)).format("%Y-%m-%d").to_string()),
        "90d" => Some((now - ChronoDuration::days(90)).format("%Y-%m-%d").to_string()),
        "year" => Some(format!("{}-01-01", now.year())),
        _ => None,
    }
}

fn normalize_range(range: &str) -> String {
    match range {
        "7d" | "30d" | "90d" | "year" => range.to_string(),
        _ => "all".to_string(),
    }
}

pub struct AnalyticsDb {
    pub analytics_db: PathBuf,
    pub evidence_db: PathBuf,
    pub timeline_db: PathBuf,
    pub cc_switch_db: Option<PathBuf>,
}

impl AnalyticsDb {
    pub fn new(paths: &ContinuumPaths) -> Self {
        Self {
            analytics_db: paths.analytics_db.clone(),
            evidence_db: paths.evidence_db.clone(),
            timeline_db: paths.timeline_db.clone(),
            cc_switch_db: paths.cc_switch_db.clone(),
        }
    }

    pub fn with_paths(
        analytics_db: impl Into<PathBuf>,
        evidence_db: impl Into<PathBuf>,
        timeline_db: impl Into<PathBuf>,
        cc_switch_db: Option<PathBuf>,
    ) -> Self {
        Self {
            analytics_db: analytics_db.into(),
            evidence_db: evidence_db.into(),
            timeline_db: timeline_db.into(),
            cc_switch_db,
        }
    }

    fn open_analytics_rw(&self) -> Result<Connection> {
        if let Some(parent) = self.analytics_db.parent() {
            std::fs::create_dir_all(parent)
                .with_context(|| format!("创建 analytics 目录失败: {}", parent.display()))?;
        }
        let conn = Connection::open_with_flags(
            &self.analytics_db,
            OpenFlags::SQLITE_OPEN_READ_WRITE
                | OpenFlags::SQLITE_OPEN_CREATE
                | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )
        .with_context(|| format!("打开统计仓失败: {}", self.analytics_db.display()))?;
        conn.busy_timeout(Duration::from_secs(10))?;
        let has_facts: bool = conn.query_row(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'message_facts' LIMIT 1",
            [],
            |_| Ok(()),
        ).is_ok();
        if !has_facts {
            conn.pragma_update(None, "journal_mode", "WAL")?;
            conn.pragma_update(None, "synchronous", "NORMAL")?;
            conn.execute_batch(SCHEMA_SQL)?;
        } else {
            // 确保后补索引存在（例如 idx_kw_evidence）
            conn.execute_batch(
                "CREATE INDEX IF NOT EXISTS idx_kw_evidence ON keyword_postings(evidence_id);",
            )?;
        }
        Ok(conn)
    }

    fn open_analytics_ro(&self) -> Result<Connection> {
        let conn = Connection::open_with_flags(
            &self.analytics_db,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )
        .with_context(|| format!("只读打开统计仓失败: {}", self.analytics_db.display()))?;
        conn.busy_timeout(Duration::from_secs(5))?;
        Ok(conn)
    }

    fn open_evidence_ro(&self) -> Result<Option<Connection>> {
        if !self.evidence_db.exists() {
            return Ok(None);
        }
        let conn = Connection::open_with_flags(
            &self.evidence_db,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )
        .with_context(|| format!("只读打开证据库失败: {}", self.evidence_db.display()))?;
        conn.busy_timeout(Duration::from_secs(5))?;
        Ok(Some(conn))
    }

    /// 增量刷新：仅处理新增或版本变化的 evidence_id，在单个事务内提交；
    /// 若 evidence.db 消息数与最大 imported_at 均未变化则毫秒级跳过。
    pub fn refresh(&self) -> Result<RefreshStats> {
        let mut conn = self.open_analytics_rw()?;
        let Some(ev_conn) = self.open_evidence_ro()? else {
            return Ok(RefreshStats::default());
        };
        let has_messages: bool = ev_conn.query_row(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'messages' LIMIT 1",
            [],
            |_| Ok(()),
        ).is_ok();
        if !has_messages {
            return Ok(RefreshStats::default());
        }

        let (db_count, max_imported): (i64, String) = ev_conn.query_row(
            "SELECT COUNT(*), COALESCE(MAX(imported_at), '') FROM messages",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?;

        let prev_state: Option<(String, i64)> = conn
            .query_row(
                "SELECT watermark, row_count FROM source_state WHERE source_key = ?1",
                [SOURCE_KEY_EVIDENCE],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .ok();
        if let Some((wm, rc)) = &prev_state {
            if wm == &max_imported && *rc == db_count {
                let facts_count: i64 = conn
                    .query_row("SELECT COUNT(*) FROM message_facts", [], |r| r.get(0))
                    .unwrap_or(-1);
                if facts_count == db_count {
                    return Ok(RefreshStats {
                        upserted: 0,
                        removed: 0,
                        skipped: true,
                        total_rows: db_count.max(0) as usize,
                    });
                }
            }
        }

        let tx = conn.transaction()?;
        let mut existing_versions: HashMap<String, i64> = HashMap::new();
        {
            let mut stmt = tx.prepare("SELECT evidence_id, version FROM message_facts")?;
            let mut rows = stmt.query([])?;
            while let Some(row) = rows.next()? {
                existing_versions.insert(row.get(0)?, row.get(1)?);
            }
        }

        let mut current_ids: HashSet<String> = HashSet::new();
        let mut to_update: HashSet<String> = HashSet::new();
        {
            let mut stmt = ev_conn.prepare("SELECT evidence_id, current_version FROM messages")?;
            let mut rows = stmt.query([])?;
            while let Some(row) = rows.next()? {
                let id: String = row.get(0)?;
                let ver: i64 = row.get(1)?;
                if existing_versions.get(&id) != Some(&ver) {
                    to_update.insert(id.clone());
                }
                current_ids.insert(id);
            }
        }

        let stale_ids: Vec<String> = existing_versions
            .keys()
            .filter(|id| !current_ids.contains(*id))
            .cloned()
            .collect();

        let detail_sql = "SELECT m.evidence_id, m.current_version, m.source, COALESCE(m.workspace, ''),
                m.session_id, m.role, COALESCE(m.event_time, m.message_time, m.imported_at), mv.content
         FROM messages m
         JOIN message_versions mv ON mv.evidence_id = m.evidence_id AND mv.version = m.current_version";

        let mut changed_rows: Vec<(String, i64, String, String, String, String, Option<String>, String)> = Vec::new();
        if to_update.len() > 64 {
            let mut stmt = ev_conn.prepare(detail_sql)?;
            let mut rows = stmt.query([])?;
            while let Some(row) = rows.next()? {
                let id: String = row.get(0)?;
                if to_update.contains(&id) {
                    changed_rows.push((
                        id,
                        row.get(1)?,
                        row.get(2)?,
                        row.get(3)?,
                        row.get(4)?,
                        row.get(5)?,
                        row.get(6)?,
                        row.get::<_, Option<String>>(7)?.unwrap_or_default(),
                    ));
                }
            }
        } else if !to_update.is_empty() {
            let point_sql = format!("{detail_sql} WHERE m.evidence_id = ?1");
            let mut stmt = ev_conn.prepare(&point_sql)?;
            for id in &to_update {
                let mut rows = stmt.query([id])?;
                if let Some(row) = rows.next()? {
                    changed_rows.push((
                        row.get(0)?,
                        row.get(1)?,
                        row.get(2)?,
                        row.get(3)?,
                        row.get(4)?,
                        row.get(5)?,
                        row.get(6)?,
                        row.get::<_, Option<String>>(7)?.unwrap_or_default(),
                    ));
                }
            }
        }
        drop(ev_conn);

        let upserted = changed_rows.len();
        {
            let mut ins_fact = tx.prepare(
                "INSERT OR REPLACE INTO message_facts
                 (evidence_id, version, source, project_id, project_label, session_id, role, local_date, local_hour, local_weekday, ts_epoch, est_tokens)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)",
            )?;
            let mut del_kw = tx.prepare("DELETE FROM keyword_postings WHERE evidence_id = ?1")?;
            let mut ins_kw = tx.prepare(
                "INSERT OR IGNORE INTO keyword_postings (keyword, evidence_id, project_id, local_date)
                 VALUES (?1, ?2, ?3, ?4)",
            )?;

            for (id, ver, source, workspace, session_id, role, ts_raw, content) in changed_rows {
                let (project_id, project_label) = normalize_project_id(&workspace);
                let local_dt = ts_raw.as_deref().and_then(parse_to_local);
                let local_date = local_dt.as_ref().map(|d| d.format("%Y-%m-%d").to_string());
                let local_hour = local_dt.as_ref().map(|d| d.hour() as i64);
                let local_weekday = local_dt
                    .as_ref()
                    .map(|d| d.weekday().num_days_from_monday() as i64);
                let ts_epoch = local_dt.as_ref().map(|d| d.timestamp());
                let est_tokens = estimate_tokens(&content) as i64;

                ins_fact.execute(params![
                    id,
                    ver,
                    source,
                    project_id,
                    project_label,
                    session_id,
                    role,
                    local_date,
                    local_hour,
                    local_weekday,
                    ts_epoch,
                    est_tokens,
                ])?;

                del_kw.execute(params![id])?;
                // 词云与倒排仅索引用户主动发言（与 analytics.rs 口径一致），避免助手长回复产生海量碎片
                if role == "user" {
                    let trimmed = content.trim();
                    if !trimmed.is_empty() && !is_auto_noise(trimmed) {
                        let mut counts: HashMap<String, usize> = HashMap::new();
                        extract_keywords_into(trimmed, &mut counts);
                        let mut words: Vec<(String, usize)> = counts.into_iter().collect();
                        words.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
                        for (word, _) in words.into_iter().take(MAX_KEYWORDS_PER_DOC) {
                            ins_kw.execute(params![word, id, project_id, local_date])?;
                        }
                    }
                }
            }

            for id in &stale_ids {
                tx.execute("DELETE FROM keyword_postings WHERE evidence_id = ?1", [id])?;
                tx.execute("DELETE FROM message_facts WHERE evidence_id = ?1", [id])?;
            }

            tx.execute(
                "INSERT OR REPLACE INTO source_state (source_key, watermark, row_count, updated_at)
                 VALUES (?1, ?2, ?3, ?4)",
                params![
                    SOURCE_KEY_EVIDENCE,
                    max_imported,
                    db_count,
                    Utc::now().to_rfc3339()
                ],
            )?;
        }

        tx.commit()?;
        Ok(RefreshStats {
            upserted,
            removed: stale_ids.len(),
            skipped: false,
            total_rows: db_count.max(0) as usize,
        })
    }

    /// 项目列表（按消息数降序，已合并路径大小写/斜杠碎片）。
    pub fn list_projects(&self) -> Result<Vec<ProjectSummary>> {
        self.refresh()?;
        if !self.analytics_db.exists() {
            return Ok(Vec::new());
        }
        let conn = self.open_analytics_ro()?;
        let mut stmt = conn.prepare(
            "SELECT project_id, MAX(project_label), COUNT(*),
                    COUNT(DISTINCT source || char(31) || session_id), MAX(local_date)
             FROM message_facts
             GROUP BY project_id
             ORDER BY COUNT(*) DESC, project_id ASC",
        )?;
        let rows = stmt.query_map([], |r| {
            Ok(ProjectSummary {
                project_id: r.get(0)?,
                label: r.get(1)?,
                messages: r.get::<_, i64>(2)? as usize,
                sessions: r.get::<_, i64>(3)? as usize,
                last_active: r.get(4)?,
            })
        })?;
        Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
    }

    /// 基于 analytics.db 的高速看板快照查询，合并 CC Switch 精确用量与未代理平台估算。
    pub fn query_dashboard(&self, filter: &DashboardFilter) -> Result<AnalyticsEnvelope<DashboardPayload>> {
        self.refresh()?;
        let range = normalize_range(filter.range.as_deref().unwrap_or("30d"));
        let conn = self.open_analytics_ro()?;

        let (where_sql, params_vec) = build_fact_where(filter, &range, "f");
        let full_where = format!("WHERE {where_sql}");

        // 总览指标
        let (total_messages, user_messages, assistant_messages, total_sessions, active_days): (
            usize, usize, usize, usize, usize,
        ) = conn.query_row(
            &format!(
                "SELECT COUNT(*),
                        COALESCE(SUM(CASE WHEN f.role = 'user' THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN f.role != 'user' THEN 1 ELSE 0 END), 0),
                        COUNT(DISTINCT f.source || char(31) || f.session_id),
                        COUNT(DISTINCT f.local_date)
                 FROM message_facts f {full_where}"
            ),
            params_from_iter(params_vec.iter()),
            |r| {
                Ok((
                    r.get::<_, i64>(0)? as usize,
                    r.get::<_, i64>(1)? as usize,
                    r.get::<_, i64>(2)? as usize,
                    r.get::<_, i64>(3)? as usize,
                    r.get::<_, i64>(4)? as usize,
                ))
            },
        )?;

        // 每日热力图
        let mut daily: Vec<DailyActivity> = {
            let mut stmt = conn.prepare(&format!(
                "SELECT f.local_date, COUNT(*),
                        COALESCE(SUM(CASE WHEN f.role = 'user' THEN 1 ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN f.role != 'user' THEN 1 ELSE 0 END), 0),
                        COUNT(DISTINCT f.source || char(31) || f.session_id),
                        COALESCE(SUM(CASE WHEN f.role = 'user' THEN f.est_tokens ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN f.role != 'user' THEN f.est_tokens ELSE 0 END), 0)
                 FROM message_facts f {full_where} AND f.local_date IS NOT NULL
                 GROUP BY f.local_date ORDER BY f.local_date ASC"
            ))?;
            let rows = stmt.query_map(params_from_iter(params_vec.iter()), |r| {
                Ok(DailyActivity {
                    date: r.get(0)?,
                    messages: r.get::<_, i64>(1)? as usize,
                    user_messages: r.get::<_, i64>(2)? as usize,
                    assistant_messages: r.get::<_, i64>(3)? as usize,
                    sessions: r.get::<_, i64>(4)? as usize,
                    input_tokens: r.get::<_, i64>(5)? as u64,
                    output_tokens: r.get::<_, i64>(6)? as u64,
                    level: 0,
                })
            })?;
            rows.collect::<rusqlite::Result<Vec<_>>>()?
        };
        let max_day_msgs = daily.iter().map(|d| d.messages).max().unwrap_or(0);
        for d in &mut daily {
            d.level = heat_level(d.messages, max_day_msgs);
        }

        // 来源分布
        let mut sources: Vec<SourceUsage> = {
            let mut stmt = conn.prepare(&format!(
                "SELECT f.source, COUNT(*),
                        COALESCE(SUM(CASE WHEN f.role = 'user' THEN 1 ELSE 0 END), 0),
                        COUNT(DISTINCT f.session_id),
                        COALESCE(SUM(CASE WHEN f.role = 'user' THEN f.est_tokens ELSE 0 END), 0),
                        COALESCE(SUM(CASE WHEN f.role != 'user' THEN f.est_tokens ELSE 0 END), 0)
                 FROM message_facts f {full_where}
                 GROUP BY f.source"
            ))?;
            let rows = stmt.query_map(params_from_iter(params_vec.iter()), |r| {
                let source: String = r.get(0)?;
                Ok(SourceUsage {
                    label: pretty_source_label(&source).to_string(),
                    source,
                    messages: r.get::<_, i64>(1)? as usize,
                    user_messages: r.get::<_, i64>(2)? as usize,
                    sessions: r.get::<_, i64>(3)? as usize,
                    input_tokens: r.get::<_, i64>(4)? as u64,
                    output_tokens: r.get::<_, i64>(5)? as u64,
                    share_percent: 0.0,
                })
            })?;
            rows.collect::<rusqlite::Result<Vec<_>>>()?
        };
        for s in &mut sources {
            let share = if total_messages > 0 {
                (s.messages as f64 / total_messages as f64) * 100.0
            } else {
                0.0
            };
            s.share_percent = (share * 10.0).round() / 10.0;
        }
        sources.sort_by(|a, b| b.messages.cmp(&a.messages).then_with(|| a.source.cmp(&b.source)));
        let top_source = sources.first().map(|s| s.label.clone());

        // 小时分布
        let mut hourly: Vec<HourBucket> = (0u8..24)
            .map(|h| HourBucket {
                hour: h,
                messages: 0,
                user_messages: 0,
            })
            .collect();
        {
            let mut stmt = conn.prepare(&format!(
                "SELECT f.local_hour, COUNT(*), COALESCE(SUM(CASE WHEN f.role = 'user' THEN 1 ELSE 0 END), 0)
                 FROM message_facts f {full_where} AND f.local_hour IS NOT NULL
                 GROUP BY f.local_hour"
            ))?;
            let mut rows = stmt.query(params_from_iter(params_vec.iter()))?;
            while let Some(row) = rows.next()? {
                let h = row.get::<_, i64>(0)?;
                if (0..24).contains(&h) {
                    hourly[h as usize].messages = row.get::<_, i64>(1)? as usize;
                    hourly[h as usize].user_messages = row.get::<_, i64>(2)? as usize;
                }
            }
        }

        // 星期分布（0=周一 .. 6=周日）
        let weekday_labels = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
        let mut weekdays: Vec<WeekdayBucket> = weekday_labels
            .iter()
            .enumerate()
            .map(|(i, label)| WeekdayBucket {
                weekday: i as u8,
                label: (*label).to_string(),
                messages: 0,
                user_messages: 0,
            })
            .collect();
        {
            let mut stmt = conn.prepare(&format!(
                "SELECT f.local_weekday, COUNT(*), COALESCE(SUM(CASE WHEN f.role = 'user' THEN 1 ELSE 0 END), 0)
                 FROM message_facts f {full_where} AND f.local_weekday IS NOT NULL
                 GROUP BY f.local_weekday"
            ))?;
            let mut rows = stmt.query(params_from_iter(params_vec.iter()))?;
            while let Some(row) = rows.next()? {
                let wd = row.get::<_, i64>(0)?;
                if (0..7).contains(&wd) {
                    weekdays[wd as usize].messages = row.get::<_, i64>(1)? as usize;
                    weekdays[wd as usize].user_messages = row.get::<_, i64>(2)? as usize;
                }
            }
        }

        // 关键词 Top 55：倒排只存用户发言，可直接走 idx_kw_lookup 覆盖索引按词分组，无需回表 JOIN
        let keywords: Vec<KeywordItem> = {
            let mut kw_conds = vec!["1 = 1".to_string()];
            let mut kw_params: Vec<Value> = Vec::new();
            if let Some(pid) = filter
                .project_id
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                kw_conds.push("kp.project_id = ?".to_string());
                kw_params.push(Value::Text(normalize_filter_project(pid)));
            }
            if let Some(cutoff) = range_cutoff_date(&range) {
                kw_conds.push("kp.local_date >= ?".to_string());
                kw_params.push(Value::Text(cutoff));
            }
            let kw_where = kw_conds.join(" AND ");
            let (sql, query_params) = if filter.sources.is_empty() {
                (
                    format!(
                        "SELECT kp.keyword, COUNT(*) AS cnt
                         FROM keyword_postings kp
                         WHERE {kw_where}
                         GROUP BY kp.keyword
                         ORDER BY cnt DESC, kp.keyword ASC
                         LIMIT 55"
                    ),
                    kw_params,
                )
            } else {
                let (fw, fparams) = build_fact_where(filter, &range, "f");
                let mut all_params = kw_params;
                all_params.extend(fparams);
                (
                    format!(
                        "SELECT kp.keyword, COUNT(*) AS cnt
                         FROM keyword_postings kp
                         JOIN message_facts f ON f.evidence_id = kp.evidence_id
                         WHERE {kw_where} AND {fw}
                         GROUP BY kp.keyword
                         ORDER BY cnt DESC, kp.keyword ASC
                         LIMIT 55"
                    ),
                    all_params,
                )
            };
            let mut stmt = conn.prepare(&sql)?;
            let raw: Vec<(String, usize)> = stmt
                .query_map(params_from_iter(query_params.iter()), |r| {
                    Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)? as usize))
                })?
                .collect::<rusqlite::Result<Vec<_>>>()?;
            let max_kw = raw.first().map(|(_, c)| *c).unwrap_or(1).max(1) as f64;
            raw.into_iter()
                .map(|(word, count)| KeywordItem {
                    word,
                    count,
                    weight: ((count as f64 / max_kw) * 100.0).round() / 100.0,
                })
                .collect()
        };

        let mut usage = load_cc_switch_usage(self.cc_switch_db.as_deref(), &range);
        merge_estimated_usage(&conn, &full_where, &params_vec, &mut usage)?;
        if !usage.cc_switch_available {
            usage.estimation_note =
                "未检测到可用的 CC Switch 数据库，当前 estimated 为未代理平台文本估算，供参考".into();
        }

        let rhythm = compute_rhythm(&conn, filter)?;

        let project_norm = filter
            .project_id
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(normalize_filter_project);
        let latest_daily_report = query_latest_report(&conn, self, "daily", project_norm.as_deref())?;
        let latest_monthly_report =
            query_latest_report(&conn, self, "monthly", project_norm.as_deref())?;

        let evidence_exists = self.evidence_db.exists();
        Ok(AnalyticsEnvelope {
            data: DashboardPayload {
                range: range.clone(),
                project_id: filter.project_id.clone(),
                total_messages,
                user_messages,
                assistant_messages,
                total_sessions,
                active_days,
                top_source,
                daily,
                sources,
                hourly,
                weekdays,
                keywords,
                usage,
                rhythm,
                latest_daily_report,
                latest_monthly_report,
            },
            generated_at: Utc::now().to_rfc3339(),
            coverage: if evidence_exists { "complete".into() } else { "unknown".into() },
            stale: false,
            warnings: Vec::new(),
        })
    }

    /// 关键词反查：先查 analytics.db 倒排索引，再回 evidence.db 只读拉取原话与片段。
    pub fn search_keyword_evidence(
        &self,
        keyword: &str,
        filter: &DashboardFilter,
        limit: usize,
    ) -> Result<Vec<KeywordEvidenceHit>> {
        let kw = keyword.trim();
        if kw.is_empty() || limit == 0 {
            return Ok(Vec::new());
        }
        self.refresh()?;
        let range = normalize_range(filter.range.as_deref().unwrap_or("30d"));
        let analytics_conn = self.open_analytics_ro()?;
        let (where_sql, mut params_vec) = build_fact_where(filter, &range, "f");
        let mut sql_params: Vec<Value> = vec![Value::Text(kw.to_string())];
        sql_params.append(&mut params_vec);
        sql_params.push(Value::Integer(limit as i64));

        struct PostingHit {
            evidence_id: String,
            project_id: String,
        }
        let posting_hits: Vec<PostingHit> = {
            let sql = format!(
                "SELECT f.evidence_id, f.project_id
                 FROM keyword_postings kp
                 JOIN message_facts f ON f.evidence_id = kp.evidence_id
                 WHERE kp.keyword = ? COLLATE NOCASE AND {where_sql}
                 GROUP BY f.evidence_id
                 ORDER BY MAX(COALESCE(f.ts_epoch, 0)) DESC
                 LIMIT ?"
            );
            let mut stmt = analytics_conn.prepare(&sql)?;
            let rows = stmt.query_map(params_from_iter(sql_params.iter()), |r| {
                Ok(PostingHit {
                    evidence_id: r.get(0)?,
                    project_id: r.get(1)?,
                })
            })?;
            rows.collect::<rusqlite::Result<Vec<_>>>()?
        };

        if posting_hits.is_empty() {
            return Ok(Vec::new());
        }
        let Some(ev_conn) = self.open_evidence_ro()? else {
            return Ok(Vec::new());
        };

        let mut stmt = ev_conn.prepare(
            "SELECT m.source, m.role, COALESCE(m.event_time, m.message_time, m.imported_at), mv.content
             FROM messages m
             JOIN message_versions mv ON mv.evidence_id = m.evidence_id AND mv.version = m.current_version
             WHERE m.evidence_id = ?1",
        )?;

        let mut out = Vec::with_capacity(posting_hits.len());
        for ph in posting_hits {
            let found = stmt.query_row(params![ph.evidence_id], |r| {
                let source: String = r.get(0)?;
                let role: String = r.get(1)?;
                let event_time: Option<String> = r.get(2)?;
                let content: String = r.get(3)?;
                Ok((source, role, event_time, content))
            });
            let Ok((source, role, event_time, content)) = found else {
                continue;
            };
            let snippet = build_snippet(&content, kw);
            let source_label = pretty_source_label(&source).to_string();
            out.push(KeywordEvidenceHit {
                evidence_id: ph.evidence_id,
                source,
                source_label,
                project_id: ph.project_id,
                event_time,
                role,
                snippet,
                full_content: content,
            });
        }
        Ok(out)
    }
}

fn normalize_filter_project(raw: &str) -> String {
    if raw.contains('\\') || raw.as_bytes().get(1) == Some(&b':') {
        normalize_project_id(raw).0
    } else {
        raw.to_string()
    }
}

/// 构造 message_facts（别名 f）的筛选 SQL 片段（不含前导 WHERE）与对应参数。
fn build_fact_where(filter: &DashboardFilter, range: &str, alias: &str) -> (String, Vec<Value>) {
    let mut conds = vec!["1 = 1".to_string()];
    let mut values: Vec<Value> = Vec::new();

    if let Some(pid) = filter
        .project_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        conds.push(format!("{alias}.project_id = ?"));
        values.push(Value::Text(normalize_filter_project(pid)));
    }
    if let Some(cutoff) = range_cutoff_date(range) {
        conds.push(format!("{alias}.local_date >= ?"));
        values.push(Value::Text(cutoff));
    }
    if !filter.sources.is_empty() {
        let placeholders = filter.sources.iter().map(|_| "?").collect::<Vec<_>>().join(", ");
        conds.push(format!("{alias}.source IN ({placeholders})"));
        for s in &filter.sources {
            values.push(Value::Text(s.clone()));
        }
    }
    if filter.activity_role.as_deref() == Some("user") {
        conds.push(format!("{alias}.role = 'user'"));
    }
    (conds.join(" AND "), values)
}

/// 未走代理 / 未纳入 CC Switch 的平台（例如 ChatGPT 网页导出）做文本估算并分开展示。
fn is_proxy_untracked_source(source: &str) -> bool {
    !matches!(
        source,
        "codex" | "claude-code" | "antigravity" | "antigravity-cli" | "codebuddy" | "workbuddy"
    )
}

fn merge_estimated_usage(
    conn: &Connection,
    full_where: &str,
    params_vec: &[Value],
    usage: &mut UsageBreakdown,
) -> Result<()> {
    // 只把未被 CC Switch 代理/会话覆盖的平台计入 estimated 汇总，避免同一流量两套口径相加
    let mut untracked_daily: HashMap<String, (u64, u64)> = HashMap::new();
    let mut stmt = conn.prepare(&format!(
        "SELECT f.local_date, f.source,
                COALESCE(SUM(CASE WHEN f.role = 'user' THEN f.est_tokens ELSE 0 END), 0),
                COALESCE(SUM(CASE WHEN f.role != 'user' THEN f.est_tokens ELSE 0 END), 0)
         FROM message_facts f
         {full_where} AND f.local_date IS NOT NULL
         GROUP BY f.local_date, f.source"
    ))?;
    let rows = stmt.query_map(params_from_iter(params_vec.iter()), |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, i64>(2)? as u64,
            r.get::<_, i64>(3)? as u64,
        ))
    })?;
    for row in rows {
        let (date, source, inp, outp) = row?;
        if is_proxy_untracked_source(&source) {
            let entry = untracked_daily.entry(date).or_insert((0, 0));
            entry.0 += inp;
            entry.1 += outp;
        }
    }

    let mut total_est_in = 0u64;
    let mut total_est_out = 0u64;
    for (date, (inp, outp)) in &untracked_daily {
        total_est_in += inp;
        total_est_out += outp;
        if let Some(point) = usage.daily_usage.iter_mut().find(|p| &p.date == date) {
            point.estimated_tokens = inp + outp;
        } else {
            usage.daily_usage.push(DailyUsagePoint {
                date: date.clone(),
                exact_tokens: 0,
                exact_cost_usd: 0.0,
                exact_requests: 0,
                estimated_tokens: inp + outp,
            });
        }
    }
    usage.daily_usage.sort_by(|a, b| a.date.cmp(&b.date));
    usage.estimated_input_tokens = total_est_in;
    usage.estimated_output_tokens = total_est_out;
    usage.estimated_total_tokens = total_est_in + total_est_out;
    if !usage.cc_switch_available {
        // 无 CC Switch 时仍展示未代理平台的估算（不与精确口径相加，exact_* 全为 0）
        usage.estimation_note = "CC Switch 精确用量不可用；estimated 为未代理平台文本估算".into();
    }
    Ok(())
}

fn compute_rhythm(conn: &Connection, filter: &DashboardFilter) -> Result<RhythmInsight> {
    let range = normalize_range(filter.range.as_deref().unwrap_or("30d"));
    let (where_sql, params_vec) = build_fact_where(filter, &range, "f");
    let mut stmt = conn.prepare(&format!(
        "SELECT f.ts_epoch, f.local_hour, f.local_date
         FROM message_facts f
         WHERE {where_sql} AND f.role = 'user' AND f.ts_epoch IS NOT NULL
         ORDER BY f.ts_epoch ASC"
    ))?;
    let mut rows = stmt.query(params_from_iter(params_vec.iter()))?;
    let mut points: Vec<(i64, u8, Option<String>)> = Vec::new();
    while let Some(row) = rows.next()? {
        points.push((
            row.get::<_, i64>(0)?,
            row.get::<_, i64>(1)? as u8,
            row.get::<_, Option<String>>(2)?,
        ));
    }
    drop(rows);
    drop(stmt);
    points.sort_by_key(|p| p.0);

    let total_user = points.len();
    let late_night_messages = points
        .iter()
        .filter(|(_, h, _)| *h >= 23 || *h < 5)
        .count();
    let late_night_ratio = if total_user > 0 {
        ((late_night_messages as f64 / total_user as f64) * 10000.0).round() / 10000.0
    } else {
        0.0
    };

    let mut hour_counts = [0usize; 24];
    for (_, h, _) in &points {
        if (*h as usize) < 24 {
            hour_counts[*h as usize] += 1;
        }
    }
    let peak_hour = hour_counts
        .iter()
        .enumerate()
        .max_by_key(|(_, c)| **c)
        .filter(|(_, c)| **c > 0)
        .map(|(h, _)| h as u8);

    let active_days = points
        .iter()
        .filter_map(|(_, _, d)| d.clone())
        .collect::<HashSet<_>>()
        .len();

    // 按 15 分钟间隔阈值合并连续互动区间
    let mut durations_min: Vec<f64> = Vec::new();
    if !points.is_empty() {
        let mut start = points[0].0;
        let mut prev = points[0].0;
        for (ts, _, _) in &points[1..] {
            if ts - prev <= FOCUS_GAP_SECONDS {
                prev = *ts;
            } else {
                durations_min.push((prev - start) as f64 / 60.0);
                start = *ts;
                prev = *ts;
            }
        }
        durations_min.push((prev - start) as f64 / 60.0);
    }
    let focus_sessions_count = durations_min.len();
    let avg_focus_minutes = if durations_min.is_empty() {
        0.0
    } else {
        let avg = durations_min.iter().sum::<f64>() / durations_min.len() as f64;
        (avg * 10.0).round() / 10.0
    };

    let baseline_ready = active_days >= 7;
    let insight_text = if baseline_ready {
        let peak_str = peak_hour
            .map(|h| format!("{h:02}:00 前后"))
            .unwrap_or_else(|| "时段尚不固定".to_string());
        format!(
            "近期已有 {active_days} 天的互动记录，互动相对集中的时段在 {peak_str}，单次连续互动平均约 {avg_focus_minutes:.0} 分钟，深夜（23:00–05:00）互动占比约 {:.1}%。这些只是你与 AI 互动节奏的温和参考，不必刻意追赶或焦虑。",
            late_night_ratio * 100.0
        )
    } else {
        format!(
            "作息与专注样本积累中（当前活跃用户发言覆盖 {active_days} 天，累计满 7 天活跃日后给出节奏参考），先顺其自然记录即可。"
        )
    };

    Ok(RhythmInsight {
        peak_hour,
        late_night_messages,
        late_night_ratio,
        focus_sessions_count,
        avg_focus_minutes,
        baseline_ready,
        insight_text,
    })
}

fn query_latest_report(
    conn: &Connection,
    db: &AnalyticsDb,
    period: &str,
    project_id: Option<&str>,
) -> Result<Option<ReportDetail>> {
    let proj_cond = match project_id {
        Some(_) => "AND project_id = ?1",
        None => "",
    };
    let key_sql = match period {
        "daily" => format!(
            "SELECT MAX(local_date) FROM message_facts WHERE local_date IS NOT NULL {proj_cond}"
        ),
        _ => format!(
            "SELECT MAX(substr(local_date, 1, 7)) FROM message_facts WHERE local_date IS NOT NULL {proj_cond}"
        ),
    };
    let key: Option<String> = match project_id {
        Some(pid) => conn.query_row(&key_sql, [pid], |r| r.get(0))?,
        None => conn.query_row(&key_sql, [], |r| r.get(0))?,
    };
    let Some(key) = key.filter(|s| !s.is_empty()) else {
        return Ok(None);
    };

    let key_cond = match period {
        "daily" => "AND local_date = ?",
        _ => "AND substr(local_date, 1, 7) = ?",
    };
    let proj_cond2 = match project_id {
        Some(_) => "AND project_id = ?",
        None => "",
    };
    let base_where = format!("WHERE 1 = 1 {proj_cond2} {key_cond}");
    let make_params = || -> Vec<Value> {
        let mut v = Vec::new();
        if let Some(pid) = project_id {
            v.push(Value::Text(pid.to_string()));
        }
        v.push(Value::Text(key.clone()));
        v
    };

    let (messages, user_messages, assistant_messages, sessions, input_tokens, output_tokens): (
        usize, usize, usize, usize, u64, u64,
    ) = conn.query_row(
        &format!(
            "SELECT COUNT(*),
                    COALESCE(SUM(CASE WHEN role = 'user' THEN 1 ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN role != 'user' THEN 1 ELSE 0 END), 0),
                    COUNT(DISTINCT source || char(31) || session_id),
                    COALESCE(SUM(CASE WHEN role = 'user' THEN est_tokens ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN role != 'user' THEN est_tokens ELSE 0 END), 0)
             FROM message_facts {base_where}"
        ),
        params_from_iter(make_params()),
        |r| {
            Ok((
                r.get::<_, i64>(0)? as usize,
                r.get::<_, i64>(1)? as usize,
                r.get::<_, i64>(2)? as usize,
                r.get::<_, i64>(3)? as usize,
                r.get::<_, i64>(4)? as u64,
                r.get::<_, i64>(5)? as u64,
            ))
        },
    )?;
    if messages == 0 {
        return Ok(None);
    }

    let sources: Vec<(String, usize)> = {
        let mut stmt = conn.prepare(&format!(
            "SELECT source, COUNT(*) FROM message_facts {base_where} GROUP BY source ORDER BY COUNT(*) DESC LIMIT 8"
        ))?;
        let rows = stmt.query_map(params_from_iter(make_params()), |r| {
            let s: String = r.get(0)?;
            Ok((pretty_source_label(&s).to_string(), r.get::<_, i64>(1)? as usize))
        })?;
        rows.collect::<rusqlite::Result<Vec<_>>>()?
    };
    let workspaces: Vec<(String, usize)> = {
        let mut stmt = conn.prepare(&format!(
            "SELECT project_label, COUNT(*) FROM message_facts {base_where} GROUP BY project_id ORDER BY COUNT(*) DESC LIMIT 10"
        ))?;
        let rows = stmt.query_map(params_from_iter(make_params()), |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)? as usize))
        })?;
        rows.collect::<rusqlite::Result<Vec<_>>>()?
    };

    let (saved_version, saved_generated_at, saved_markdown) = read_saved_report_meta(db, period, &key);
    let label = match period {
        "daily" => format!("{key} 日报"),
        _ => format!("{key} 月报"),
    };
    Ok(Some(ReportDetail {
        period: period.to_string(),
        key,
        label,
        messages,
        user_messages,
        assistant_messages,
        sessions,
        input_tokens,
        output_tokens,
        total_tokens: input_tokens + output_tokens,
        sources,
        workspaces,
        highlights: Vec::new(),
        saved_version,
        saved_generated_at,
        saved_markdown,
    }))
}

fn read_saved_report_meta(
    db: &AnalyticsDb,
    period: &str,
    key: &str,
) -> (Option<i64>, Option<String>, Option<String>) {
    if !db.timeline_db.exists() {
        return (None, None, None);
    }
    let Ok(conn) = Connection::open_with_flags(
        &db.timeline_db,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    ) else {
        return (None, None, None);
    };
    let like_prefix = format!("{key}%");
    let row = conn.query_row(
        "SELECT version, generated_at, content FROM timeline_reports
         WHERE period = ?1 AND start_time LIKE ?2
         ORDER BY version DESC LIMIT 1",
        params![period, like_prefix],
        |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
            ))
        },
    );
    match row {
        Ok((v, g, c)) => {
            let md = if c.trim().is_empty() { None } else { Some(c) };
            (Some(v), Some(g), md)
        }
        Err(_) => (None, None, None),
    }
}

fn build_snippet(content: &str, keyword: &str) -> String {
    let cleaned: String = content
        .trim()
        .chars()
        .map(|c| if c == '\n' || c == '\r' || c == '\t' { ' ' } else { c })
        .collect();
    let chars: Vec<char> = cleaned.chars().collect();
    if chars.is_empty() {
        return String::new();
    }
    // 用 ASCII 小写定位字节偏移（不改变非 ASCII 字符字节宽度）
    let byte_pos = cleaned
        .to_ascii_lowercase()
        .find(&keyword.to_ascii_lowercase());
    let center_char = match byte_pos {
        Some(mut b) => {
            while b > 0 && !cleaned.is_char_boundary(b) {
                b -= 1;
            }
            cleaned[..b].chars().count()
        }
        None => 0,
    };
    let start = center_char.saturating_sub(36);
    let end = (center_char + keyword.chars().count() + 64).min(chars.len());
    let body: String = chars[start..end].iter().collect();
    let prefix = if start > 0 { "…" } else { "" };
    let suffix = if end < chars.len() { "…" } else { "" };
    format!("{prefix}{body}{suffix}")
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::{DateTime, Local};

    struct Fixture {
        _dir: tempfile::TempDir,
        db: AnalyticsDb,
        ev_conn: Connection,
    }

    fn make_fixture() -> Fixture {
        let dir = tempfile::tempdir().unwrap();
        let data = dir.path().join("data");
        std::fs::create_dir_all(&data).unwrap();
        let ev_path = data.join("evidence.db");
        let ev_conn = Connection::open(&ev_path).unwrap();
        ev_conn
            .execute_batch(
                "CREATE TABLE messages (
                    evidence_id TEXT PRIMARY KEY, source TEXT NOT NULL, workspace TEXT NOT NULL,
                    session_id TEXT NOT NULL, role TEXT NOT NULL, current_version INTEGER NOT NULL,
                    event_time TEXT, message_time TEXT, imported_at TEXT NOT NULL
                 );
                 CREATE TABLE message_versions (
                    evidence_id TEXT NOT NULL, version INTEGER NOT NULL, content TEXT NOT NULL,
                    PRIMARY KEY (evidence_id, version)
                 );",
            )
            .unwrap();
        drop(ev_conn);

        let db = AnalyticsDb::with_paths(
            data.join("analytics.db"),
            &ev_path,
            data.join("timeline.db"),
            None,
        );
        let ev_conn = Connection::open(&ev_path).unwrap();
        Fixture {
            _dir: dir,
            db,
            ev_conn,
        }
    }

    fn insert_msg(
        fx: &Fixture,
        id: &str,
        source: &str,
        workspace: &str,
        session_id: &str,
        role: &str,
        local_dt: DateTime<Local>,
        content: &str,
        imported_at: &str,
    ) {
        let iso = local_dt.to_rfc3339();
        fx.ev_conn
            .execute(
                "INSERT INTO messages (evidence_id, source, workspace, session_id, role, current_version, event_time, message_time, imported_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, 1, ?6, NULL, ?7)",
                params![id, source, workspace, session_id, role, iso, imported_at],
            )
            .unwrap();
        fx.ev_conn
            .execute(
                "INSERT INTO message_versions (evidence_id, version, content) VALUES (?1, 1, ?2)",
                params![id, content],
            )
            .unwrap();
    }

    #[test]
    fn normalize_project_id_merges_windows_path_variants() {
        let a = normalize_project_id(r"D:\Continuum");
        let b = normalize_project_id(r"d:\Continuum\");
        let c = normalize_project_id("d:/Continuum");
        assert_eq!(a, b);
        assert_eq!(b, c);
        assert_eq!(a.0, "d:/Continuum");
        assert_eq!(a.1, "Continuum");

        assert_eq!(
            normalize_project_id("   "),
            ("personal".to_string(), "个人对话".to_string())
        );
        assert_eq!(
            normalize_project_id(""),
            ("personal".to_string(), "个人对话".to_string())
        );
        // 非 Windows 路径的工作空间保留原始可读身份，label 取末段
        let ws = normalize_project_id("Antigravity/Agent Cast");
        assert_eq!(ws.0, "Antigravity/Agent Cast");
        assert_eq!(ws.1, "Agent Cast");
    }

    #[test]
    fn refresh_build_skip_incremental_and_project_filter_and_keyword_lookup() {
        let fx = make_fixture();
        let now = Local::now();

        // 首次构建前插入不同路径写法的同一项目消息 + 个人对话 + 旧项目
        insert_msg(&fx, "m1", "chatgpt", r"D:\Continuum", "s1", "user", now, "讨论 SQLite 增量预聚合架构", "2026-12-20T10:00:00+00:00");
        insert_msg(&fx, "m2", "chatgpt", "d:/Continuum/", "s1", "assistant", now + ChronoDuration::minutes(3), "建议建立 keyword_postings 倒排索引", "2026-12-20T10:00:01+00:00");
        insert_msg(&fx, "m3", "chatgpt", r"d:\Continuum", "s2", "user", now + ChronoDuration::hours(1), "再聊 SQLite 性能优化", "2026-12-20T10:00:02+00:00");
        insert_msg(&fx, "m4", "chatgpt", "", "s3", "user", now, "个人闲聊话题 personal", "2026-12-20T10:00:03+00:00");

        let st1 = fx.db.refresh().unwrap();
        assert!(!st1.skipped);
        assert_eq!(st1.upserted, 4);

        let projects = fx.db.list_projects().unwrap();
        let cont = projects.iter().find(|p| p.project_id == "d:/Continuum").unwrap();
        assert_eq!(cont.messages, 3); // 3 条路径碎片合并为 1 个项目
        assert_eq!(cont.label, "Continuum");
        assert_eq!(cont.sessions, 2);
        let personal = projects.iter().find(|p| p.project_id == "personal").unwrap();
        assert_eq!(personal.label, "个人对话");
        assert_eq!(personal.messages, 1);
        assert_eq!(projects[0].project_id, "d:/Continuum"); // 按消息数降序

        // 第二次刷新：evidence.db 未变化，毫秒级跳过
        let st2 = fx.db.refresh().unwrap();
        assert!(st2.skipped);
        assert_eq!(st2.upserted, 0);

        // 按 project_id 筛选看板
        let filter = DashboardFilter {
            project_id: Some("d:/Continuum".into()),
            range: Some("all".into()),
            sources: vec![],
            activity_role: None,
        };
        let snap = fx.db.query_dashboard(&filter).unwrap();
        assert_eq!(snap.data.total_messages, 3);
        assert_eq!(snap.data.user_messages, 2);
        assert_eq!(snap.data.assistant_messages, 1);
        assert_eq!(snap.data.total_sessions, 2);
        assert!(snap.data.keywords.iter().any(|k| k.word == "SQLite"));
        assert!(snap.data.latest_daily_report.is_some());
        assert!(snap.data.latest_monthly_report.is_some());

        // 词云反查原话：keyword_postings 命中后回 evidence.db 拉正文
        let hits = fx
            .db
            .search_keyword_evidence("SQLite", &filter, 10)
            .unwrap();
        assert_eq!(hits.len(), 2);
        assert!(hits.iter().all(|h| h.project_id == "d:/Continuum"));
        assert!(hits.iter().any(|h| h.full_content.contains("增量预聚合架构")));
        assert!(hits.iter().all(|h| h.snippet.contains("SQLite")));

        // 增量插入新版本消息：只 upsert 新行，且 facts 中版本号更新
        insert_msg(&fx, "m5", "chatgpt", r"D:\Continuum", "s4", "user", now, "新增消息 SQLite", "2026-12-27T10:00:05+00:00");
        let st3 = fx.db.refresh().unwrap();
        assert!(!st3.skipped);
        assert_eq!(st3.upserted, 1);
        assert_eq!(st3.total_rows, 5);
        let hits2 = fx.db.search_keyword_evidence("sqlite", &filter, 10).unwrap();
        assert_eq!(hits2.len(), 3); // 大小写不敏感匹配

        // 验证 analytics.db 中没有正文列（不重复存证据正文）
        let conn = Connection::open(&fx.db.analytics_db).unwrap();
        let cols: Vec<String> = conn
            .prepare("PRAGMA table_info(message_facts)")
            .unwrap()
            .query_map([], |r| r.get::<_, String>(1))
            .unwrap()
            .map(|r| r.unwrap())
            .collect();
        assert!(!cols.contains(&"content".to_string()));
    }

    #[test]
    fn rhythm_focus_sessions_and_baseline_and_activity_role() {
        let fx = make_fixture();
        // 构造跨 8 个活跃日的用户消息，每天两段连续互动（10:00-10:10 与 20:00-20:20），外加 1 条深夜 02:00 发言
        let base_day = (Local::now() - ChronoDuration::days(12))
            .with_hour(10)
            .unwrap()
            .with_minute(0)
            .unwrap()
            .with_second(0)
            .unwrap();
        for d in 0..8 {
            let day = base_day + ChronoDuration::days(d);
            insert_msg(&fx, &format!("u{d}a1"), "chatgpt", "D:\\P", "sa", "user", day, "上午讨论 Rust", "2026-12-01T10:00:00+00:00");
            insert_msg(&fx, &format!("u{d}a2"), "chatgpt", "D:\\P", "sa", "user", day + ChronoDuration::minutes(10), "继续讨论 Rust", "2026-12-01T10:00:01+00:00");
            insert_msg(&fx, &format!("u{d}b1"), "chatgpt", "D:\\P", "sb", "user", day + ChronoDuration::hours(10), "晚间复盘", "2026-12-01T20:00:00+00:00");
        }
        let night = base_day.with_hour(2).unwrap().with_minute(30).unwrap() + ChronoDuration::days(1);
        insert_msg(&fx, "night1", "chatgpt", "D:\\P", "sn", "user", night, "深夜灵感", "2026-12-01T02:30:00+00:00");
        // 插入一条 assistant 消息（不影响 user-only 作息统计）
        insert_msg(&fx, "asst1", "chatgpt", "D:\\P", "sa", "assistant", night, "AI 回复内容", "2026-12-01T02:31:00+00:00");

        let filter = DashboardFilter {
            project_id: None,
            range: Some("all".into()),
            sources: vec![],
            activity_role: None,
        };
        let snap = fx.db.query_dashboard(&filter).unwrap();
        let r = &snap.data.rhythm;
        assert!(r.baseline_ready);
        // 8 天上午段（各 10 分钟）+ 8 天晚间单点段 + 1 个深夜单点段 = 17 段，相邻间隔均大于 15 分钟
        assert_eq!(r.focus_sessions_count, 17);
        assert_eq!(r.late_night_messages, 1);
        assert!(r.avg_focus_minutes > 4.6 && r.avg_focus_minutes < 4.8); // 80 / 17 ≈ 4.7
        assert!(r.insight_text.contains("互动"));
        assert_eq!(r.peak_hour, Some(10)); // 10 点共 16 条，20 点共 8 条

        // activity_role='user' 过滤后 assistant_messages 为 0
        let uf = DashboardFilter {
            project_id: None,
            range: Some("all".into()),
            sources: vec![],
            activity_role: Some("user".into()),
        };
        let usnap = fx.db.query_dashboard(&uf).unwrap();
        assert_eq!(usnap.data.assistant_messages, 0);
        assert_eq!(usnap.data.total_messages, 25); // 8*3 + 1 条用户消息

        // 样本不足 7 天 -> baseline_ready = false 且提示样本积累中
        let fx2 = make_fixture();
        let n = Local::now();
        insert_msg(&fx2, "one", "chatgpt", "", "s", "user", n, "第一条", "2026-12-27T01:00:00+00:00");
        let s2 = fx2.db.query_dashboard(&DashboardFilter { range: Some("all".into()), ..Default::default() }).unwrap();
        assert!(!s2.data.rhythm.baseline_ready);
        assert!(s2.data.rhythm.insight_text.contains("样本积累中"));
    }

    #[test]
    fn usage_breakdown_separates_exact_and_estimated() {
        let fx = make_fixture();
        let now = Local::now();
        insert_msg(&fx, "c1", "chatgpt", "D:\\Web", "w1", "user", now, "ChatGPT 网页提问估算 token", "2026-12-27T10:00:00+00:00");
        insert_msg(&fx, "c2", "chatgpt", "D:\\Web", "w1", "assistant", now, "ChatGPT 网页回复内容估算 token", "2026-12-27T10:00:01+00:00");

        // 造一个最小 cc-switch.db 供聚合合并
        let cs_path = fx.db.evidence_db.parent().unwrap().join("cc-switch.db");
        {
            let c = Connection::open(&cs_path).unwrap();
            c.execute_batch(
                "CREATE TABLE proxy_request_logs (
                    request_id TEXT PRIMARY KEY, provider_id TEXT, app_type TEXT, model TEXT,
                    input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
                    cache_creation_tokens INTEGER, total_cost_usd TEXT, latency_ms INTEGER, created_at INTEGER
                 );",
            )
            .unwrap();
            c.execute(
                "INSERT INTO proxy_request_logs (request_id, provider_id, app_type, model, input_tokens, output_tokens, total_cost_usd, latency_ms, created_at)
                 VALUES ('r1', 'p1', 'codex', 'gpt-test', 500, 200, '0.01', 120, ?1)",
                params![now.timestamp()],
            )
            .unwrap();
        }
        let mut paths = ContinuumPaths::from_data_dir(cs_path.parent().unwrap());
        paths.cc_switch_db = Some(cs_path);
        let db = AnalyticsDb::new(&paths);

        let snap = db.query_dashboard(&DashboardFilter { range: Some("all".into()), ..Default::default() }).unwrap();
        assert_eq!(snap.data.total_messages, 2);
        let u: &UsageBreakdown = &snap.data.usage;
        assert!(u.cc_switch_available);
        assert_eq!(u.exact_requests, 1);
        assert_eq!(u.exact_input_tokens, 500);
        assert_eq!(u.exact_output_tokens, 200);
        // chatgpt 的估算被单独放在 estimated_*，未混进 exact_*
        assert!(u.estimated_total_tokens > 0);
        assert_eq!(u.exact_total_tokens, 700);
        assert!(u.daily_usage.iter().any(|p| p.estimated_tokens > 0));
    }
}
