use std::collections::HashMap;
use std::path::{Path, PathBuf};

use anyhow::{bail, Context, Result};
use chrono::Utc;
use rusqlite::{params, Connection, OpenFlags};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MemoryStatus {
    Pending,
    Approved,
    Rejected,
    Disputed,
    Superseded,
    Retracted,
}

impl MemoryStatus {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Pending => "pending",
            Self::Approved => "approved",
            Self::Rejected => "rejected",
            Self::Disputed => "disputed",
            Self::Superseded => "superseded",
            Self::Retracted => "retracted",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReviewAction {
    Approve,
    Reject,
    Retract,
}

impl ReviewAction {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Approve => "approve",
            Self::Reject => "reject",
            Self::Retract => "retract",
        }
    }

    pub fn target_status(&self) -> MemoryStatus {
        match self {
            Self::Approve => MemoryStatus::Approved,
            Self::Reject => MemoryStatus::Rejected,
            Self::Retract => MemoryStatus::Retracted,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EvidenceSnippet {
    pub evidence_id: String,
    pub version: i64,
    pub source: Option<String>,
    pub event_time: Option<String>,
    pub content: Option<String>,
}

/// 本地持久化保存的 Hindsight (A) 图谱快照，使 A 关闭后仍可直接浏览实体关系与洞察。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GraphSnapshot {
    pub memory_id: String,
    pub entities: Vec<String>,
    pub related_memory_ids: Vec<String>,
    pub insight: Option<String>,
    pub updated_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MemoryCard {
    pub memory_id: String,
    pub content: String,
    pub subject: String,
    pub predicate: String,
    pub value: String,
    pub kind: String,
    pub scope: String,
    pub sensitivity: String,
    pub confidence: f64,
    pub valid_from: Option<String>,
    pub valid_to: Option<String>,
    pub status: String,
    pub revision: i64,
    pub hindsight_ref: Option<String>,
    pub created_at: String,
    pub updated_at: String,
    pub evidence: Vec<EvidenceSnippet>,
    pub graph_snapshot: Option<GraphSnapshot>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct MemoryStats {
    pub pending: usize,
    pub disputed: usize,
    pub approved: usize,
    pub rejected: usize,
    pub retracted: usize,
    pub superseded: usize,
    pub total: usize,
}

pub struct MemoryStore {
    memory_db: PathBuf,
    evidence_db: Option<PathBuf>,
}

impl MemoryStore {
    pub fn new(memory_db: impl AsRef<Path>, evidence_db: Option<PathBuf>) -> Self {
        Self {
            memory_db: memory_db.as_ref().to_path_buf(),
            evidence_db,
        }
    }

    fn open_rw(&self) -> Result<Connection> {
        if let Some(parent) = self.memory_db.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let conn = Connection::open(&self.memory_db)
            .with_context(|| format!("打开记忆库失败: {}", self.memory_db.display()))?;
        conn.busy_timeout(std::time::Duration::from_secs(5))?;
        conn.execute_batch(
            "PRAGMA foreign_keys = ON;
             CREATE TABLE IF NOT EXISTS memories (
                 memory_id TEXT PRIMARY KEY,
                 fingerprint TEXT NOT NULL UNIQUE,
                 content TEXT NOT NULL,
                 subject TEXT NOT NULL,
                 predicate TEXT NOT NULL,
                 value TEXT NOT NULL,
                 kind TEXT NOT NULL,
                 scope TEXT NOT NULL,
                 sensitivity TEXT NOT NULL,
                 confidence REAL NOT NULL,
                 valid_from TEXT,
                 valid_to TEXT,
                 status TEXT NOT NULL,
                 revision INTEGER NOT NULL,
                 hindsight_ref TEXT,
                 supersedes_id TEXT,
                 created_at TEXT NOT NULL,
                 updated_at TEXT NOT NULL,
                 review_reason TEXT
             );
             CREATE TABLE IF NOT EXISTS memory_evidence (
                 memory_id TEXT NOT NULL,
                 evidence_id TEXT NOT NULL,
                 evidence_version INTEGER NOT NULL,
                 PRIMARY KEY(memory_id, evidence_id, evidence_version),
                 FOREIGN KEY(memory_id) REFERENCES memories(memory_id) ON DELETE CASCADE
             );
             CREATE TABLE IF NOT EXISTS memory_reviews (
                 review_id TEXT PRIMARY KEY,
                 memory_id TEXT NOT NULL,
                 action TEXT NOT NULL,
                 actor TEXT NOT NULL,
                 reason TEXT,
                 expected_revision INTEGER NOT NULL,
                 result_revision INTEGER NOT NULL,
                 created_at TEXT NOT NULL,
                 FOREIGN KEY(memory_id) REFERENCES memories(memory_id) ON DELETE CASCADE
             );
             CREATE TABLE IF NOT EXISTS memory_tombstones (
                 target_type TEXT NOT NULL,
                 target_key TEXT NOT NULL,
                 scope TEXT NOT NULL,
                 reason TEXT NOT NULL,
                 created_at TEXT NOT NULL,
                 PRIMARY KEY(target_type, target_key, scope)
             );
             CREATE TABLE IF NOT EXISTS memory_sync_jobs (
                 job_id TEXT PRIMARY KEY,
                 memory_id TEXT NOT NULL,
                 revision INTEGER NOT NULL,
                 action TEXT NOT NULL,
                 status TEXT NOT NULL,
                 backend TEXT NOT NULL,
                 created_at TEXT NOT NULL,
                 FOREIGN KEY(memory_id) REFERENCES memories(memory_id) ON DELETE CASCADE
             );
             CREATE TABLE IF NOT EXISTS graph_snapshots (
                 memory_id TEXT PRIMARY KEY,
                 entities_json TEXT NOT NULL,
                 related_memory_ids_json TEXT NOT NULL,
                 insight TEXT,
                 updated_at TEXT NOT NULL,
                 FOREIGN KEY(memory_id) REFERENCES memories(memory_id) ON DELETE CASCADE
             );",
        )?;
        let has_review_reason = {
            let mut stmt = conn.prepare("PRAGMA table_info(memories)")?;
            let cols = stmt.query_map([], |row| row.get::<_, String>(1))?;
            let mut found = false;
            for col in cols {
                if col? == "review_reason" {
                    found = true;
                    break;
                }
            }
            found
        };
        if !has_review_reason {
            conn.execute("ALTER TABLE memories ADD COLUMN review_reason TEXT", [])?;
        }
        Ok(conn)
    }

    pub fn stats(&self) -> Result<MemoryStats> {
        if !self.memory_db.exists() {
            return Ok(MemoryStats::default());
        }
        let conn = self.open_rw()?;
        let mut stmt = conn.prepare("SELECT status, COUNT(*) FROM memories GROUP BY status")?;
        let mut stats = MemoryStats::default();
        let rows = stmt.query_map([], |row| Ok((row.get::<_, String>(0)?, row.get::<_, usize>(1)?)))?;
        for row in rows {
            let (status, count) = row?;
            stats.total += count;
            match status.as_str() {
                "pending" => stats.pending = count,
                "disputed" => stats.disputed = count,
                "approved" => stats.approved = count,
                "rejected" => stats.rejected = count,
                "retracted" => stats.retracted = count,
                "superseded" => stats.superseded = count,
                _ => {}
            }
        }
        Ok(stats)
    }

    pub fn list_scopes(&self) -> Result<Vec<String>> {
        if !self.memory_db.exists() {
            return Ok(Vec::new());
        }
        let conn = self.open_rw()?;
        let mut stmt = conn.prepare("SELECT DISTINCT scope FROM memories ORDER BY scope ASC")?;
        let mut scopes = Vec::new();
        let rows = stmt.query_map([], |row| row.get::<_, String>(0))?;
        for row in rows {
            scopes.push(row?);
        }
        Ok(scopes)
    }

    pub fn list_cards(&self, status: Option<&str>, scope: Option<&str>, limit: usize) -> Result<Vec<MemoryCard>> {
        if !self.memory_db.exists() {
            return Ok(Vec::new());
        }
        let conn = self.open_rw()?;
        let mut sql = String::from(
            "SELECT memory_id, content, subject, predicate, value, kind, scope, sensitivity,
                    confidence, valid_from, valid_to, status, revision, hindsight_ref,
                    created_at, updated_at
             FROM memories WHERE 1 = 1",
        );
        let mut params_vec: Vec<Box<dyn rusqlite::ToSql>> = Vec::new();
        if let Some(st) = status {
            if st == "review_queue" {
                sql.push_str(" AND status IN ('pending', 'disputed')");
            } else {
                sql.push_str(" AND status = ?");
                params_vec.push(Box::new(st.to_string()));
            }
        }
        if let Some(sc) = scope {
            sql.push_str(" AND scope = ?");
            params_vec.push(Box::new(sc.to_string()));
        }
        sql.push_str(" ORDER BY CASE status WHEN 'disputed' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, updated_at DESC LIMIT ?");
        params_vec.push(Box::new(limit as i64));

        let param_refs: Vec<&dyn rusqlite::ToSql> = params_vec.iter().map(|p| p.as_ref()).collect();
        let mut stmt = conn.prepare(&sql)?;
        let mut cards = Vec::new();
        let rows = stmt.query_map(param_refs.as_slice(), |row| {
            Ok(MemoryCard {
                memory_id: row.get(0)?,
                content: row.get(1)?,
                subject: row.get(2)?,
                predicate: row.get(3)?,
                value: row.get(4)?,
                kind: row.get(5)?,
                scope: row.get(6)?,
                sensitivity: row.get(7)?,
                confidence: row.get(8)?,
                valid_from: row.get(9)?,
                valid_to: row.get(10)?,
                status: row.get(11)?,
                revision: row.get(12)?,
                hindsight_ref: row.get(13)?,
                created_at: row.get(14)?,
                updated_at: row.get(15)?,
                evidence: Vec::new(),
                graph_snapshot: None,
            })
        })?;
        for row in rows {
            cards.push(row?);
        }

        // 加载证据关联与本地图谱快照
        let ev_lookup = self.load_evidence_texts(&cards)?;
        for card in &mut cards {
            let mut ev_stmt = conn.prepare(
                "SELECT evidence_id, evidence_version FROM memory_evidence WHERE memory_id = ?1 ORDER BY evidence_id",
            )?;
            let ev_rows = ev_stmt.query_map(params![card.memory_id], |r| {
                let ev_id: String = r.get(0)?;
                let ver: i64 = r.get(1)?;
                let (source, event_time, content) = ev_lookup
                    .get(&(ev_id.clone(), ver))
                    .cloned()
                    .unwrap_or((None, None, None));
                Ok(EvidenceSnippet {
                    evidence_id: ev_id,
                    version: ver,
                    source,
                    event_time,
                    content,
                })
            })?;
            for ev in ev_rows {
                card.evidence.push(ev?);
            }

            let mut snap_stmt = conn.prepare(
                "SELECT entities_json, related_memory_ids_json, insight, updated_at FROM graph_snapshots WHERE memory_id = ?1",
            )?;
            let mut snap_rows = snap_stmt.query_map(params![card.memory_id], |r| {
                let ent_raw: String = r.get(0)?;
                let rel_raw: String = r.get(1)?;
                Ok(GraphSnapshot {
                    memory_id: card.memory_id.clone(),
                    entities: serde_json::from_str(&ent_raw).unwrap_or_default(),
                    related_memory_ids: serde_json::from_str(&rel_raw).unwrap_or_default(),
                    insight: r.get(2)?,
                    updated_at: r.get(3)?,
                })
            })?;
            card.graph_snapshot = snap_rows.next().transpose()?;
        }

        Ok(cards)
    }

    fn load_evidence_texts(
        &self,
        cards: &[MemoryCard],
    ) -> Result<HashMap<(String, i64), (Option<String>, Option<String>, Option<String>)>> {
        let mut map = HashMap::new();
        let Some(ev_path) = &self.evidence_db else {
            return Ok(map);
        };
        if cards.is_empty() || !ev_path.exists() {
            return Ok(map);
        }
        let Ok(ev_conn) = Connection::open_with_flags(
            ev_path,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        ) else {
            return Ok(map);
        };
        let _ = ev_conn.busy_timeout(std::time::Duration::from_secs(3));
        let mem_conn = self.open_rw()?;
        for card in cards {
            let mut stmt = mem_conn.prepare(
                "SELECT evidence_id, evidence_version FROM memory_evidence WHERE memory_id = ?1",
            )?;
            let pairs = stmt.query_map(params![card.memory_id], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
            })?;
            for pair in pairs {
                let (ev_id, ver) = pair?;
                if map.contains_key(&(ev_id.clone(), ver)) {
                    continue;
                }
                let res: rusqlite::Result<(Option<String>, Option<String>, Option<String>)> = ev_conn.query_row(
                    "SELECT m.source, COALESCE(m.event_time, m.message_time), mv.content
                     FROM messages m
                     JOIN message_versions mv ON mv.evidence_id = m.evidence_id AND mv.version = ?2
                     WHERE m.evidence_id = ?1",
                    params![ev_id, ver],
                    |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
                );
                if let Ok(triple) = res {
                    map.insert((ev_id, ver), triple);
                }
            }
        }
        Ok(map)
    }

    /// 审核一条记忆卡片（支持乐观并发 revision 校验，并在 approve/retract 时排入同步任务）。
    pub fn review_memory(
        &self,
        memory_id: &str,
        action: ReviewAction,
        expected_revision: i64,
        actor: &str,
        reason: &str,
        edited_content: Option<&str>,
    ) -> Result<MemoryCard> {
        let mut conn = self.open_rw()?;
        let tx = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;

        #[allow(clippy::type_complexity)]
        let (
            current_rev,
            scope,
            fingerprint,
            current_content,
            subject,
            predicate,
            value,
            kind,
            sensitivity,
            confidence,
            hindsight_ref,
            created_at,
        ): (
            i64,
            String,
            String,
            String,
            String,
            String,
            String,
            String,
            String,
            f64,
            Option<String>,
            String,
        ) = tx
            .query_row(
                "SELECT revision, scope, fingerprint, content, subject, predicate, value, kind, sensitivity, confidence, hindsight_ref, created_at FROM memories WHERE memory_id = ?1",
                params![memory_id],
                |r| {
                    Ok((
                        r.get(0)?,
                        r.get(1)?,
                        r.get(2)?,
                        r.get(3)?,
                        r.get(4)?,
                        r.get(5)?,
                        r.get(6)?,
                        r.get(7)?,
                        r.get(8)?,
                        r.get(9)?,
                        r.get(10)?,
                        r.get(11)?,
                    ))
                },
            )
            .with_context(|| format!("未找到记忆: {memory_id}"))?;

        if current_rev != expected_revision {
            bail!(
                "版本冲突：记忆 {} 当前版本为 {}，请求期望版本为 {}",
                memory_id,
                current_rev,
                expected_revision
            );
        }

        let next_rev = current_rev + 1;
        let now = Utc::now().to_rfc3339();
        let new_status = action.target_status().as_str();
        let final_content = edited_content
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or(&current_content);

        tx.execute(
            "UPDATE memories SET status = ?1, content = ?2, revision = ?3, updated_at = ?4, review_reason = ?5 WHERE memory_id = ?6",
            params![new_status, final_content, next_rev, now, reason, memory_id],
        )?;

        let review_id = format!("rev-{}", Uuid::new_v4().simple());
        tx.execute(
            "INSERT INTO memory_reviews (review_id, memory_id, action, actor, reason, expected_revision, result_revision, created_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            params![
                review_id,
                memory_id,
                action.as_str(),
                actor,
                reason,
                expected_revision,
                next_rev,
                now
            ],
        )?;

        match action {
            ReviewAction::Approve => {
                let job_id = format!("sync-{}", Uuid::new_v4().simple());
                tx.execute(
                    "INSERT INTO memory_sync_jobs (job_id, memory_id, revision, action, status, backend, created_at)
                     VALUES (?1, ?2, ?3, 'retain', 'queued', 'hindsight', ?4)",
                    params![job_id, memory_id, next_rev, now],
                )?;
            }
            ReviewAction::Retract => {
                tx.execute(
                    "INSERT OR IGNORE INTO memory_tombstones (target_type, target_key, scope, reason, created_at)
                     VALUES ('fingerprint', ?1, ?2, ?3, ?4)",
                    params![fingerprint, scope, reason, now],
                )?;
                let mut ev_ids: Vec<String> = Vec::new();
                {
                    let mut ev_stmt = tx.prepare(
                        "SELECT DISTINCT evidence_id FROM memory_evidence WHERE memory_id = ?1",
                    )?;
                    let rows = ev_stmt.query_map(params![memory_id], |r| r.get::<_, String>(0))?;
                    for row in rows {
                        ev_ids.push(row?);
                    }
                }
                for ev_id in ev_ids {
                    tx.execute(
                        "INSERT OR IGNORE INTO memory_tombstones (target_type, target_key, scope, reason, created_at)
                         VALUES ('evidence', ?1, ?2, ?3, ?4)",
                        params![ev_id, scope, reason, now],
                    )?;
                }
                let job_id = format!("sync-{}", Uuid::new_v4().simple());
                tx.execute(
                    "INSERT INTO memory_sync_jobs (job_id, memory_id, revision, action, status, backend, created_at)
                     VALUES (?1, ?2, ?3, 'delete', 'queued', 'hindsight', ?4)",
                    params![job_id, memory_id, next_rev, now],
                )?;
            }
            ReviewAction::Reject => {}
        }

        tx.commit()?;
        match self.get_card(memory_id) {
            Ok(Some(card)) => Ok(card),
            Ok(None) | Err(_) => Ok(MemoryCard {
                memory_id: memory_id.to_string(),
                content: final_content.to_string(),
                subject,
                predicate,
                value,
                kind,
                scope,
                sensitivity,
                confidence,
                valid_from: None,
                valid_to: None,
                status: new_status.to_string(),
                revision: next_rev,
                hindsight_ref,
                created_at,
                updated_at: now,
                evidence: Vec::new(),
                graph_snapshot: None,
            }),
        }
    }

    pub fn get_card(&self, memory_id: &str) -> Result<Option<MemoryCard>> {
        if !self.memory_db.exists() {
            return Ok(None);
        }
        let conn = self.open_rw()?;
        let mut stmt = conn.prepare(
            "SELECT memory_id, content, subject, predicate, value, kind, scope, sensitivity,
                    confidence, valid_from, valid_to, status, revision, hindsight_ref,
                    created_at, updated_at
             FROM memories WHERE memory_id = ?1",
        )?;
        let mut rows = stmt.query_map(params![memory_id], |row| {
            Ok(MemoryCard {
                memory_id: row.get(0)?,
                content: row.get(1)?,
                subject: row.get(2)?,
                predicate: row.get(3)?,
                value: row.get(4)?,
                kind: row.get(5)?,
                scope: row.get(6)?,
                sensitivity: row.get(7)?,
                confidence: row.get(8)?,
                valid_from: row.get(9)?,
                valid_to: row.get(10)?,
                status: row.get(11)?,
                revision: row.get(12)?,
                hindsight_ref: row.get(13)?,
                created_at: row.get(14)?,
                updated_at: row.get(15)?,
                evidence: Vec::new(),
                graph_snapshot: None,
            })
        })?;
        let Some(mut card) = rows.next().transpose()? else {
            return Ok(None);
        };
        let cards_slice = [card.clone()];
        let ev_lookup = self.load_evidence_texts(&cards_slice)?;
        let mut ev_stmt = conn.prepare(
            "SELECT evidence_id, evidence_version FROM memory_evidence WHERE memory_id = ?1 ORDER BY evidence_id",
        )?;
        let ev_rows = ev_stmt.query_map(params![card.memory_id], |r| {
            let ev_id: String = r.get(0)?;
            let ver: i64 = r.get(1)?;
            let (source, event_time, content) = ev_lookup
                .get(&(ev_id.clone(), ver))
                .cloned()
                .unwrap_or((None, None, None));
            Ok(EvidenceSnippet {
                evidence_id: ev_id,
                version: ver,
                source,
                event_time,
                content,
            })
        })?;
        for ev in ev_rows {
            card.evidence.push(ev?);
        }
        let mut snap_stmt = conn.prepare(
            "SELECT entities_json, related_memory_ids_json, insight, updated_at FROM graph_snapshots WHERE memory_id = ?1",
        )?;
        let mut snap_rows = snap_stmt.query_map(params![card.memory_id], |r| {
            let ent_raw: String = r.get(0)?;
            let rel_raw: String = r.get(1)?;
            Ok(GraphSnapshot {
                memory_id: card.memory_id.clone(),
                entities: serde_json::from_str(&ent_raw).unwrap_or_default(),
                related_memory_ids: serde_json::from_str(&rel_raw).unwrap_or_default(),
                insight: r.get(2)?,
                updated_at: r.get(3)?,
            })
        })?;
        card.graph_snapshot = snap_rows.next().transpose()?;
        Ok(Some(card))
    }

    /// 写入或更新本地图谱快照（Hindsight A 临时运行完成后调用，A 关闭后离线可读）。
    pub fn upsert_graph_snapshot(&self, snapshot: &GraphSnapshot) -> Result<()> {
        let conn = self.open_rw()?;
        conn.execute(
            "INSERT OR REPLACE INTO graph_snapshots (memory_id, entities_json, related_memory_ids_json, insight, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5)",
            params![
                snapshot.memory_id,
                serde_json::to_string(&snapshot.entities)?,
                serde_json::to_string(&snapshot.related_memory_ids)?,
                snapshot.insight,
                snapshot.updated_at,
            ],
        )?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn review_memory_updates_status_revision_and_graph_snapshot() -> Result<()> {
        let dir = tempdir()?;
        let mem_db = dir.path().join("memory.db");
        let store = MemoryStore::new(&mem_db, None);
        let conn = store.open_rw()?;
        let now = Utc::now().to_rfc3339();
        conn.execute(
            "INSERT INTO memories (memory_id, fingerprint, content, subject, predicate, value, kind, scope, sensitivity, confidence, status, revision, created_at, updated_at)
             VALUES ('mem-1', 'fp-1', '用户偏好简单回答', 'user', 'style', 'simple', 'preference', 'personal', 'normal', 0.95, 'pending', 1, ?1, ?1)",
            params![now],
        )?;
        drop(conn);

        let approved = store.review_memory(
            "mem-1",
            ReviewAction::Approve,
            1,
            "user",
            "卡片审核通过",
            Some("用户偏好简单直白的中文回答"),
        )?;
        assert_eq!(approved.status, "approved");
        assert_eq!(approved.revision, 2);
        assert_eq!(approved.content, "用户偏好简单直白的中文回答");

        let conn = store.open_rw()?;
        let review_reason: Option<String> = conn.query_row(
            "SELECT review_reason FROM memories WHERE memory_id = 'mem-1'",
            [],
            |r| r.get(0),
        )?;
        assert_eq!(review_reason.as_deref(), Some("卡片审核通过"));
        drop(conn);

        store.upsert_graph_snapshot(&GraphSnapshot {
            memory_id: "mem-1".to_string(),
            entities: vec!["中文回答".to_string(), "沟通风格".to_string()],
            related_memory_ids: vec![],
            insight: Some("偏好简洁表达".to_string()),
            updated_at: now,
        })?;

        let cards = store.list_cards(Some("approved"), None, 10)?;
        assert_eq!(cards.len(), 1);
        assert_eq!(
            cards[0].graph_snapshot.as_ref().unwrap().entities,
            vec!["中文回答", "沟通风格"]
        );
        Ok(())
    }

    #[test]
    fn review_memory_adds_review_reason_column_and_uses_immediate_tx() -> Result<()> {
        let dir = tempdir()?;
        let mem_db = dir.path().join("legacy-memory.db");
        let conn = Connection::open(&mem_db)?;
        conn.execute_batch(
            "CREATE TABLE memories (
                memory_id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL UNIQUE,
                content TEXT NOT NULL,
                subject TEXT NOT NULL,
                predicate TEXT NOT NULL,
                value TEXT NOT NULL,
                kind TEXT NOT NULL,
                scope TEXT NOT NULL,
                sensitivity TEXT NOT NULL,
                confidence REAL NOT NULL,
                valid_from TEXT,
                valid_to TEXT,
                status TEXT NOT NULL,
                revision INTEGER NOT NULL,
                hindsight_ref TEXT,
                supersedes_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );",
        )?;
        let now = Utc::now().to_rfc3339();
        conn.execute(
            "INSERT INTO memories (memory_id, fingerprint, content, subject, predicate, value, kind, scope, sensitivity, confidence, status, revision, created_at, updated_at)
             VALUES ('mem-legacy', 'fp-legacy', '旧库内容', 'user', 'pref', 'x', 'preference', 'work:demo', 'normal', 0.9, 'pending', 3, ?1, ?1)",
            params![now],
        )?;
        drop(conn);

        let store = MemoryStore::new(&mem_db, None);
        let rejected = store.review_memory(
            "mem-legacy",
            ReviewAction::Reject,
            3,
            "user",
            "不符合当前事实",
            None,
        )?;
        assert_eq!(rejected.status, "rejected");
        assert_eq!(rejected.revision, 4);
        assert_eq!(rejected.content, "旧库内容");

        let conn = store.open_rw()?;
        let review_reason: Option<String> = conn.query_row(
            "SELECT review_reason FROM memories WHERE memory_id = 'mem-legacy'",
            [],
            |r| r.get(0),
        )?;
        assert_eq!(review_reason.as_deref(), Some("不符合当前事实"));
        drop(conn);

        let approved = store.review_memory(
            "mem-legacy",
            ReviewAction::Approve,
            4,
            "user",
            "复核后重新批准",
            None,
        )?;
        assert_eq!(approved.status, "approved");
        assert_eq!(approved.revision, 5);
        Ok(())
    }
}
