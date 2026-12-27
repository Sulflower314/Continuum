use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use rusqlite::{params, Connection, OpenFlags};
use serde::{Deserialize, Serialize};

use crate::analytics::{estimate_tokens, parse_to_local, pretty_source_label};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReportListItem {
    pub period: String, // "daily" | "monthly" | "annual"
    pub key: String,    // "2026-12-27" | "2026-12" | "2026"
    pub label: String,
    pub messages: usize,
    pub sessions: usize,
    pub total_tokens: u64,
    pub has_saved_report: bool,
    pub latest_version: Option<i64>,
    pub generated_at: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReportHighlight {
    pub title: String,
    pub summary: String,
    pub source: String,
    pub workspace: String,
    pub time: Option<String>,
    pub message_count: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReportDetail {
    pub period: String,
    pub key: String,
    pub label: String,
    pub messages: usize,
    pub user_messages: usize,
    pub assistant_messages: usize,
    pub sessions: usize,
    pub input_tokens: u64,
    pub output_tokens: u64,
    pub total_tokens: u64,
    pub sources: Vec<(String, usize)>,
    pub workspaces: Vec<(String, usize)>,
    pub highlights: Vec<ReportHighlight>,
    pub saved_version: Option<i64>,
    pub saved_generated_at: Option<String>,
    pub saved_markdown: Option<String>,
}

pub struct ReportReader {
    evidence_db: PathBuf,
    timeline_db: PathBuf,
}

impl ReportReader {
    pub fn new(evidence_db: impl AsRef<Path>, timeline_db: impl AsRef<Path>) -> Self {
        Self {
            evidence_db: evidence_db.as_ref().to_path_buf(),
            timeline_db: timeline_db.as_ref().to_path_buf(),
        }
    }

    pub fn list_reports(&self, period: &str, limit: usize) -> Result<Vec<ReportListItem>> {
        // 1. 先读取 timeline.db 中已保存的月报/年报版本元数据
        let mut saved_meta: HashMap<String, (i64, String)> = HashMap::new();
        if self.timeline_db.exists() && (period == "monthly" || period == "annual") {
            if let Ok(conn) = Connection::open_with_flags(
                &self.timeline_db,
                OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
            ) {
                if let Ok(mut stmt) = conn.prepare(
                    "SELECT start_time, MAX(version), MAX(generated_at)
                     FROM timeline_reports WHERE period = ?1 GROUP BY start_time",
                ) {
                    if let Ok(rows) = stmt.query_map(params![period], |r| {
                        Ok((
                            r.get::<_, String>(0)?,
                            r.get::<_, i64>(1)?,
                            r.get::<_, String>(2)?,
                        ))
                    }) {
                        for row in rows.flatten() {
                            let key = if period == "monthly" {
                                row.0.chars().take(7).collect()
                            } else {
                                row.0.chars().take(4).collect()
                            };
                            saved_meta.insert(key, (row.1, row.2));
                        }
                    }
                }
            }
        }

        if !self.evidence_db.exists() {
            return Ok(Vec::new());
        }

        let conn = Connection::open_with_flags(
            &self.evidence_db,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )
        .with_context(|| format!("打开证据库失败: {}", self.evidence_db.display()))?;
        conn.busy_timeout(std::time::Duration::from_secs(5))?;

        let mut stmt = conn.prepare(
            "SELECT m.source, m.session_id, COALESCE(m.event_time, m.message_time, m.imported_at), mv.content
             FROM messages m
             JOIN message_versions mv ON mv.evidence_id = m.evidence_id AND mv.version = m.current_version",
        )?;

        struct Bucket {
            messages: usize,
            sessions: HashSet<(String, String)>,
            tokens: u64,
        }
        let mut buckets: HashMap<String, Bucket> = HashMap::new();
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            let source: String = row.get(0)?;
            let session_id: String = row.get(1)?;
            let ts_raw: Option<String> = row.get(2)?;
            let content: String = row.get::<_, Option<String>>(3)?.unwrap_or_default();
            let Some(local_dt) = ts_raw.as_deref().and_then(parse_to_local) else {
                continue;
            };
            let key = match period {
                "daily" => local_dt.format("%Y-%m-%d").to_string(),
                "annual" => local_dt.format("%Y").to_string(),
                _ => local_dt.format("%Y-%m").to_string(),
            };
            let entry = buckets.entry(key).or_insert_with(|| Bucket {
                messages: 0,
                sessions: HashSet::new(),
                tokens: 0,
            });
            entry.messages += 1;
            entry.sessions.insert((source, session_id));
            entry.tokens += estimate_tokens(&content);
        }

        let mut items: Vec<ReportListItem> = buckets
            .into_iter()
            .map(|(key, b)| {
                let saved = saved_meta.get(&key);
                ReportListItem {
                    period: period.to_string(),
                    label: format_period_label(period, &key),
                    messages: b.messages,
                    sessions: b.sessions.len(),
                    total_tokens: b.tokens,
                    has_saved_report: saved.is_some(),
                    latest_version: saved.map(|(v, _)| *v),
                    generated_at: saved.map(|(_, g)| g.clone()),
                    key,
                }
            })
            .collect();
        items.sort_by(|a, b| b.key.cmp(&a.key));
        items.truncate(limit);
        Ok(items)
    }

    pub fn get_report_detail(&self, period: &str, key: &str) -> Result<ReportDetail> {
        let mut saved_version = None;
        let mut saved_generated_at = None;
        let mut saved_markdown = None;

        if self.timeline_db.exists() && (period == "monthly" || period == "annual") {
            if let Ok(conn) = Connection::open_with_flags(
                &self.timeline_db,
                OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
            ) {
                let like_prefix = format!("{key}%");
                if let Ok((ver, gen_at, content)) = conn.query_row(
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
                ) {
                    saved_version = Some(ver);
                    saved_generated_at = Some(gen_at);
                    if !content.trim().is_empty() {
                        saved_markdown = Some(content);
                    }
                }
            }
        }

        let mut messages = 0usize;
        let mut user_messages = 0usize;
        let mut assistant_messages = 0usize;
        let mut input_tokens = 0u64;
        let mut output_tokens = 0u64;
        let mut src_counts: HashMap<String, usize> = HashMap::new();
        let mut ws_counts: HashMap<String, usize> = HashMap::new();

        struct SessAcc {
            source: String,
            workspace: String,
            first_time: Option<String>,
            first_user: Option<String>,
            count: usize,
        }
        let mut sess_map: HashMap<(String, String), SessAcc> = HashMap::new();

        if self.evidence_db.exists() {
            let conn = Connection::open_with_flags(
                &self.evidence_db,
                OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
            )
            .with_context(|| format!("打开证据库失败: {}", self.evidence_db.display()))?;
            conn.busy_timeout(std::time::Duration::from_secs(5))?;
            let mut stmt = conn.prepare(
                "SELECT m.source, m.workspace, m.session_id, m.role,
                        COALESCE(m.event_time, m.message_time, m.imported_at), mv.content
                 FROM messages m
                 JOIN message_versions mv ON mv.evidence_id = m.evidence_id AND mv.version = m.current_version
                 ORDER BY COALESCE(m.event_time, m.message_time, m.imported_at) ASC",
            )?;
            let mut rows = stmt.query([])?;
            while let Some(row) = rows.next()? {
                let source: String = row.get(0)?;
                let workspace: String = row.get::<_, Option<String>>(1)?.unwrap_or_default();
                let session_id: String = row.get(2)?;
                let role: String = row.get(3)?;
                let ts_raw: Option<String> = row.get(4)?;
                let content: String = row.get::<_, Option<String>>(5)?.unwrap_or_default();

                let Some(local_dt) = ts_raw.as_deref().and_then(parse_to_local) else {
                    continue;
                };
                let matched_key = match period {
                    "daily" => local_dt.format("%Y-%m-%d").to_string(),
                    "annual" => local_dt.format("%Y").to_string(),
                    _ => local_dt.format("%Y-%m").to_string(),
                };
                if matched_key != key {
                    continue;
                }

                messages += 1;
                let est = estimate_tokens(&content);
                if role == "user" {
                    user_messages += 1;
                    input_tokens += est;
                } else {
                    assistant_messages += 1;
                    output_tokens += est;
                }
                *src_counts
                    .entry(pretty_source_label(&source).to_string())
                    .or_insert(0) += 1;
                let ws_label = if workspace.trim().is_empty() {
                    "个人对话".to_string()
                } else {
                    workspace.clone()
                };
                *ws_counts.entry(ws_label.clone()).or_insert(0) += 1;

                let entry = sess_map
                    .entry((source.clone(), session_id))
                    .or_insert_with(|| SessAcc {
                        source: pretty_source_label(&source).to_string(),
                        workspace: ws_label,
                        first_time: Some(local_dt.format("%Y-%m-%d %H:%M").to_string()),
                        first_user: None,
                        count: 0,
                    });
                entry.count += 1;
                if role == "user" && entry.first_user.is_none() {
                    let clean: String = content
                        .trim()
                        .lines()
                        .find(|l| !l.trim().is_empty())
                        .unwrap_or("")
                        .chars()
                        .take(90)
                        .collect();
                    if !clean.is_empty() && !clean.starts_with('<') {
                        entry.first_user = Some(clean);
                    }
                }
            }
        }

        let mut sources: Vec<(String, usize)> = src_counts.into_iter().collect();
        sources.sort_by(|a, b| b.1.cmp(&a.1));

        let mut workspaces: Vec<(String, usize)> = ws_counts.into_iter().collect();
        workspaces.sort_by(|a, b| b.1.cmp(&a.1));
        workspaces.truncate(10);

        let sessions = sess_map.len();
        let mut highlights: Vec<ReportHighlight> = sess_map
            .into_values()
            .map(|s| ReportHighlight {
                title: s.first_user.clone().unwrap_or_else(|| format!("{} 会话", s.workspace)),
                summary: format!("{} · {} 条消息", s.source, s.count),
                source: s.source,
                workspace: s.workspace,
                time: s.first_time,
                message_count: s.count,
            })
            .collect();
        highlights.sort_by(|a, b| b.message_count.cmp(&a.message_count));
        highlights.truncate(12);

        Ok(ReportDetail {
            period: period.to_string(),
            key: key.to_string(),
            label: format_period_label(period, key),
            messages,
            user_messages,
            assistant_messages,
            sessions,
            input_tokens,
            output_tokens,
            total_tokens: input_tokens + output_tokens,
            sources,
            workspaces,
            highlights,
            saved_version,
            saved_generated_at,
            saved_markdown,
        })
    }
}

fn format_period_label(period: &str, key: &str) -> String {
    match period {
        "daily" => format!("{key} 日报"),
        "annual" => format!("{key} 年报"),
        _ => format!("{key} 月报"),
    }
}
