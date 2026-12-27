//! CC Switch 只读适配器与 FinOps 对账层。
//!
//! 只读打开可选的 `cc-switch.db`，容错探测 `proxy_request_logs` 与 `usage_daily_rollups`，
//! 明细覆盖的日期绝不与 rollup 双算；文件缺失、损坏或结构异常时安静降级，绝不 panic。

use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::time::Duration;

use chrono::{DateTime, Local};
use rusqlite::types::Value;
use rusqlite::{Connection, OpenFlags};

use crate::contracts::{DailyUsagePoint, ModelUsageItem, UsageBreakdown};

/// 便捷适配器封装。
pub struct CcSwitchAdapter {
    pub db_path: Option<PathBuf>,
}

impl CcSwitchAdapter {
    pub fn new(db_path: Option<PathBuf>) -> Self {
        Self { db_path }
    }

    pub fn usage_breakdown(&self, range: &str) -> UsageBreakdown {
        load_cc_switch_usage(self.db_path.as_deref(), range)
    }
}

/// 加载 CC Switch 精确用量；任何异常都降级为 `cc_switch_available = false`。
pub fn load_cc_switch_usage(db_path: Option<&Path>, range: &str) -> UsageBreakdown {
    match read_cc_switch_usage(db_path, range) {
        Ok(u) => u,
        Err(_) => unavailable_breakdown(),
    }
}

fn unavailable_breakdown() -> UsageBreakdown {
    UsageBreakdown {
        cc_switch_available: false,
        estimation_note: "未检测到可用的 CC Switch 数据库，精确用量不可用，仅展示文本估算（estimated）".into(),
        ..UsageBreakdown::default()
    }
}

fn read_cc_switch_usage(db_path: Option<&Path>, range: &str) -> anyhow::Result<UsageBreakdown> {
    let Some(path) = db_path.filter(|p| p.exists()) else {
        return Ok(unavailable_breakdown());
    };
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    conn.busy_timeout(Duration::from_secs(5))?;
    // 主动触发一次 schema 读取，确保非 SQLite / 损坏文件在此报错并走降级分支
    let _: i64 = conn.query_row("SELECT COUNT(*) FROM sqlite_master", [], |r| r.get(0))?;

    let has_logs = table_exists(&conn, "proxy_request_logs");
    let has_rollups = table_exists(&conn, "usage_daily_rollups");
    let cutoff_date = crate::analytics_db::range_cutoff_date(range);

    #[derive(Default)]
    struct Acc {
        requests: usize,
        input: u64,
        output: u64,
        cache_read: u64,
        cache_creation: u64,
        cost: f64,
        latency_sum: f64,
        latency_weight: f64,
    }

    impl Acc {
        fn add(
            &mut self,
            requests: usize,
            input: u64,
            output: u64,
            cr: u64,
            cc: u64,
            cost: f64,
            avg_lat: f64,
        ) {
            self.requests += requests;
            self.input += input;
            self.output += output;
            self.cache_read += cr;
            self.cache_creation += cc;
            self.cost += cost;
            if requests > 0 {
                self.latency_sum += avg_lat * requests as f64;
                self.latency_weight += requests as f64;
            }
        }

        fn avg_latency(&self) -> u64 {
            if self.latency_weight > 0.0 {
                (self.latency_sum / self.latency_weight).round().max(0.0) as u64
            } else {
                0
            }
        }
    }

    struct DetailRecord {
        ts_sec: i64,
        date: String,
        model: String,
        provider_id: String,
        app_type: String,
        input: u64,
        output: u64,
        cr: u64,
        cc: u64,
        cost: f64,
        latency: f64,
        session_id: String,
        is_session: bool,
    }

    let mut by_model_map: HashMap<(String, String, String), Acc> = HashMap::new();
    let mut by_date_map: BTreeMap<String, Acc> = BTreeMap::new();
    let mut detail_dates: HashSet<String> = HashSet::new();
    let mut details: Vec<DetailRecord> = Vec::new();

    if has_logs {
        let cols = table_columns(&conn, "proxy_request_logs");
        if cols.contains("created_at") && cols.contains("model") {
            let exprs = [
                "created_at".to_string(),
                "model".to_string(),
                col_expr(&cols, "provider_id", "''"),
                col_expr(&cols, "app_type", "''"),
                col_expr(&cols, "input_tokens", "0"),
                col_expr(&cols, "output_tokens", "0"),
                col_expr(&cols, "cache_read_tokens", "0"),
                col_expr(&cols, "cache_creation_tokens", "0"),
                col_expr(&cols, "total_cost_usd", "'0'"),
                col_expr(&cols, "latency_ms", "0"),
                col_expr(&cols, "data_source", "'proxy'"),
                col_expr(&cols, "session_id", "''"),
            ];
            let sql = format!("SELECT {} FROM proxy_request_logs", exprs.join(", "));
            let mut stmt = conn.prepare(&sql)?;
            let mut rows = stmt.query([])?;
            while let Some(row) = rows.next()? {
                let vals: Vec<Value> = (0..12).map(|i| row.get(i)).collect::<rusqlite::Result<_>>()?;
                let raw_ts = val_i64(&vals[0]);
                let ts_sec = epoch_to_seconds(raw_ts);
                let Some(date) = epoch_to_local_date(ts_sec) else {
                    continue;
                };
                if !in_range(&date, cutoff_date.as_deref()) {
                    continue;
                }
                let data_source = val_str(&vals[10]).to_ascii_lowercase();
                let is_session = data_source.contains("session");
                let rec = DetailRecord {
                    ts_sec,
                    date,
                    model: val_str(&vals[1]),
                    provider_id: val_str(&vals[2]),
                    app_type: val_str(&vals[3]),
                    input: val_i64(&vals[4]).max(0) as u64,
                    output: val_i64(&vals[5]).max(0) as u64,
                    cr: val_i64(&vals[6]).max(0) as u64,
                    cc: val_i64(&vals[7]).max(0) as u64,
                    cost: val_f64(&vals[8]).max(0.0),
                    latency: val_f64(&vals[9]).max(0.0),
                    session_id: val_str(&vals[11]),
                    is_session,
                };
                details.push(rec);
            }
        }
    }

    for r in &details {
        detail_dates.insert(r.date.clone());
        let lat_avg = if r.latency > 0.0 { r.latency } else { 0.0 };
        by_model_map
            .entry((r.model.clone(), r.provider_id.clone(), r.app_type.clone()))
            .or_default()
            .add(1, r.input, r.output, r.cr, r.cc, r.cost, lat_avg);
        by_date_map
            .entry(r.date.clone())
            .or_default()
            .add(1, r.input, r.output, r.cr, r.cc, r.cost, lat_avg);
    }

    // 检测同一时间窗内 proxy 直连与 session 导入的重复候选，仅在 dedup_warnings 中透明提示
    let mut proxy_buckets: HashSet<(String, String, i64)> = HashSet::new();
    let mut proxy_session_ids: HashSet<String> = HashSet::new();
    for r in &details {
        if !r.is_session {
            proxy_buckets.insert((r.date.clone(), r.model.clone(), r.ts_sec / 120));
            if !r.session_id.is_empty() {
                proxy_session_ids.insert(r.session_id.clone());
            }
        }
    }
    let mut overlap_count = 0usize;
    for r in &details {
        if !r.is_session {
            continue;
        }
        let b = r.ts_sec / 120;
        let near_proxy = (-1..=1).any(|d| {
            proxy_buckets.contains(&(r.date.clone(), r.model.clone(), b + d))
        });
        let same_session = !r.session_id.is_empty() && proxy_session_ids.contains(&r.session_id);
        if near_proxy || same_session {
            overlap_count += 1;
        }
    }

    // 仅对明细未覆盖的日期补充 usage_daily_rollups，避免重复统计
    if has_rollups {
        let cols = table_columns(&conn, "usage_daily_rollups");
        if cols.contains("date") {
            let exprs = [
                "date".to_string(),
                col_expr(&cols, "model", "''"),
                col_expr(&cols, "provider_id", "''"),
                col_expr(&cols, "app_type", "''"),
                col_expr(&cols, "request_count", "0"),
                col_expr(&cols, "input_tokens", "0"),
                col_expr(&cols, "output_tokens", "0"),
                col_expr(&cols, "cache_read_tokens", "0"),
                col_expr(&cols, "cache_creation_tokens", "0"),
                col_expr(&cols, "total_cost_usd", "'0'"),
                col_expr(&cols, "avg_latency_ms", "0"),
            ];
            let sql = format!("SELECT {} FROM usage_daily_rollups", exprs.join(", "));
            let mut stmt = conn.prepare(&sql)?;
            let mut rows = stmt.query([])?;
            while let Some(row) = rows.next()? {
                let vals: Vec<Value> = (0..11).map(|i| row.get(i)).collect::<rusqlite::Result<_>>()?;
                let date = val_str(&vals[0]).trim().to_string();
                if date.is_empty() || detail_dates.contains(&date) || !in_range(&date, cutoff_date.as_deref()) {
                    continue;
                }
                let req = val_i64(&vals[4]).max(0) as usize;
                let avg_lat = val_f64(&vals[10]).max(0.0);
                let model = val_str(&vals[1]);
                let provider = val_str(&vals[2]);
                let app_type = val_str(&vals[3]);
                let (inp, outp, cr, cc, cost) = (
                    val_i64(&vals[5]).max(0) as u64,
                    val_i64(&vals[6]).max(0) as u64,
                    val_i64(&vals[7]).max(0) as u64,
                    val_i64(&vals[8]).max(0) as u64,
                    val_f64(&vals[9]).max(0.0),
                );
                by_model_map
                    .entry((model, provider, app_type))
                    .or_default()
                    .add(req, inp, outp, cr, cc, cost, avg_lat);
                by_date_map
                    .entry(date)
                    .or_default()
                    .add(req, inp, outp, cr, cc, cost, avg_lat);
            }
        }
    }

    let mut by_model: Vec<ModelUsageItem> = by_model_map
        .into_iter()
        .map(|((model, provider_id, app_type), acc)| ModelUsageItem {
            model,
            provider_id,
            app_type,
            requests: acc.requests,
            input_tokens: acc.input,
            output_tokens: acc.output,
            cache_read_tokens: acc.cache_read,
            cache_creation_tokens: acc.cache_creation,
            cost_usd: acc.cost,
            avg_latency_ms: acc.avg_latency(),
        })
        .collect();
    by_model.sort_by(|a, b| {
        b.requests
            .cmp(&a.requests)
            .then_with(|| a.model.cmp(&b.model))
            .then_with(|| a.provider_id.cmp(&b.provider_id))
    });

    let mut daily_usage: Vec<DailyUsagePoint> = Vec::with_capacity(by_date_map.len());
    let mut total = Acc::default();
    for (date, acc) in by_date_map {
        let exact_tokens = acc.input + acc.output + acc.cache_read + acc.cache_creation;
        total.requests += acc.requests;
        total.input += acc.input;
        total.output += acc.output;
        total.cache_read += acc.cache_read;
        total.cache_creation += acc.cache_creation;
        total.cost += acc.cost;
        daily_usage.push(DailyUsagePoint {
            date,
            exact_tokens,
            exact_cost_usd: acc.cost,
            exact_requests: acc.requests,
            estimated_tokens: 0,
        });
    }

    let mut dedup_warnings = Vec::new();
    if overlap_count > 0 {
        dedup_warnings.push(format!(
            "检测到 {overlap_count} 条疑似代理与会话重叠记录（同一时间窗内 proxy 与 session 来源重叠候选），请核对口径差异"
        ));
    }

    Ok(UsageBreakdown {
        cc_switch_available: true,
        exact_requests: total.requests,
        exact_input_tokens: total.input,
        exact_output_tokens: total.output,
        exact_cache_read_tokens: total.cache_read,
        exact_cache_creation_tokens: total.cache_creation,
        exact_total_tokens: total.input + total.output + total.cache_read + total.cache_creation,
        exact_cost_usd: total.cost,
        estimated_input_tokens: 0,
        estimated_output_tokens: 0,
        estimated_total_tokens: 0,
        estimation_note: "exact 来自 CC Switch 精确计费日志，与 estimated 文本估算分开口径展示".into(),
        dedup_warnings,
        by_model,
        daily_usage,
    })
}

pub(crate) fn epoch_to_seconds(ts: i64) -> i64 {
    // 阈值 1e11：秒级对应约公元 5138 年，毫秒级则远大于此
    if ts.abs() >= 100_000_000_000 {
        ts / 1000
    } else {
        ts
    }
}

fn epoch_to_local_date(ts_sec: i64) -> Option<String> {
    DateTime::from_timestamp(ts_sec, 0)
        .map(|dt| dt.with_timezone(&Local).format("%Y-%m-%d").to_string())
}

pub(crate) fn in_range(date: &str, cutoff_date: Option<&str>) -> bool {
    match cutoff_date {
        Some(cutoff) => date >= cutoff,
        None => true,
    }
}

fn table_exists(conn: &Connection, name: &str) -> bool {
    conn.query_row(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?1 LIMIT 1",
        [name],
        |_| Ok(()),
    )
    .is_ok()
}

fn table_columns(conn: &Connection, table: &str) -> HashSet<String> {
    let mut out = HashSet::new();
    if let Ok(mut stmt) = conn.prepare(&format!("PRAGMA table_info(\"{table}\")")) {
        if let Ok(rows) = stmt.query_map([], |r| r.get::<_, String>(1)) {
            for c in rows.flatten() {
                out.insert(c);
            }
        }
    }
    out
}

fn col_expr(cols: &HashSet<String>, name: &str, default_sql: &str) -> String {
    if cols.contains(name) {
        name.to_string()
    } else {
        format!("{default_sql} AS {name}")
    }
}

fn val_i64(v: &Value) -> i64 {
    match v {
        Value::Integer(i) => *i,
        Value::Real(f) => *f as i64,
        Value::Text(s) => s.trim().parse().unwrap_or(0),
        _ => 0,
    }
}

fn val_f64(v: &Value) -> f64 {
    match v {
        Value::Real(f) => *f,
        Value::Integer(i) => *i as f64,
        Value::Text(s) => s.trim().parse().unwrap_or(0.0),
        _ => 0.0,
    }
}

fn val_str(v: &Value) -> String {
    match v {
        Value::Text(s) => s.clone(),
        Value::Integer(i) => i.to_string(),
        Value::Real(f) => f.to_string(),
        _ => String::new(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::Duration;
    use rusqlite::params;

    #[test]
    fn missing_or_corrupt_db_degrades_without_error() {
        let dir = tempfile::tempdir().unwrap();
        let missing = dir.path().join("nope.db");
        let u = load_cc_switch_usage(Some(&missing), "all");
        assert!(!u.cc_switch_available);
        assert_eq!(u.exact_requests, 0);
        assert!(u.by_model.is_empty());

        let u_none = load_cc_switch_usage(None, "all");
        assert!(!u_none.cc_switch_available);

        let corrupt = dir.path().join("corrupt.db");
        std::fs::write(&corrupt, b"this is definitely not a sqlite database at all......").unwrap();
        let u_corrupt = load_cc_switch_usage(Some(&corrupt), "all");
        assert!(!u_corrupt.cc_switch_available);
    }

    #[test]
    fn aggregates_logs_and_rollups_without_double_counting() {
        let dir = tempfile::tempdir().unwrap();
        let db = dir.path().join("cc-switch.db");
        {
            let conn = Connection::open(&db).unwrap();
            conn.execute_batch(
                "CREATE TABLE proxy_request_logs (
                    request_id TEXT PRIMARY KEY, provider_id TEXT NOT NULL, app_type TEXT NOT NULL,
                    model TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_creation_tokens INTEGER NOT NULL DEFAULT 0, total_cost_usd TEXT NOT NULL DEFAULT '0',
                    latency_ms INTEGER NOT NULL DEFAULT 0, session_id TEXT, data_source TEXT NOT NULL DEFAULT 'proxy',
                    created_at INTEGER NOT NULL
                 );
                 CREATE TABLE usage_daily_rollups (
                    date TEXT NOT NULL, app_type TEXT NOT NULL, provider_id TEXT NOT NULL, model TEXT NOT NULL,
                    request_count INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0, cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_creation_tokens INTEGER NOT NULL DEFAULT 0, total_cost_usd TEXT NOT NULL DEFAULT '0',
                    avg_latency_ms REAL NOT NULL DEFAULT 0
                 );",
            )
            .unwrap();

            let now = Local::now();
            let today_ts = now.timestamp();
            let old_date = (now - Duration::days(20)).format("%Y-%m-%d").to_string();

            // 今天两条 proxy 明细（一条秒级、一条毫秒级），加一条相近时间的 session 记录用于重叠检测
            conn.execute(
                "INSERT INTO proxy_request_logs (request_id, provider_id, app_type, model, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, total_cost_usd, latency_ms, session_id, data_source, created_at)
                 VALUES ('p1', 'prov-a', 'claude', 'model-x', 100, 50, 20, 10, '0.25', 200, 's1', 'proxy', ?1),
                        ('p2', 'prov-a', 'claude', 'model-x', 200, 100, 0, 0, '0.5', 400, 's2', 'proxy', ?2),
                        ('s-log-1', '_session', 'claude', 'model-x', 999, 999, 0, 0, '9.9', 100, 's1', 'session_log', ?3)",
                params![today_ts, today_ts * 1000, today_ts + 30],
            )
            .unwrap();

            // 同一旧日期同时存在于 rollup 与较早明细？先放一个被明细覆盖日期的 rollup（不应双算）+ 一个纯 rollup 早期日期
            let today_str = now.format("%Y-%m-%d").to_string();
            conn.execute(
                "INSERT INTO usage_daily_rollups (date, app_type, provider_id, model, request_count, input_tokens, output_tokens, total_cost_usd, avg_latency_ms)
                 VALUES (?1, 'claude', 'prov-a', 'model-x', 99, 9999, 9999, '99.0', 1),
                        (?2, 'claude', 'prov-old', 'model-old', 10, 1000, 500, '1.5', 300)",
                params![today_str, old_date],
            )
            .unwrap();

            let all = load_cc_switch_usage(Some(&db), "all");
            assert!(all.cc_switch_available);
            // model-x: 3 条今日明细（100+50+20+10=180；200+100=300；session 行 999+999），model-old: 10 条 rollup
            // 检查 model-x 的 provider='prov-a' 聚合只含 2 条 proxy（300 输入、150 输出）
            let proxied = all
                .by_model
                .iter()
                .find(|m| m.provider_id == "prov-a" && m.model == "model-x")
                .expect("proxied model present");
            assert_eq!(proxied.requests, 2);
            assert_eq!(proxied.input_tokens, 300);
            assert_eq!(proxied.output_tokens, 150);
            assert_eq!(proxied.cache_read_tokens, 20);
            assert_eq!(proxied.cache_creation_tokens, 10);
            assert!((proxied.cost_usd - 0.75).abs() < 1e-9);
            assert_eq!(proxied.avg_latency_ms, 300);

            // 今日 rollup 的 99 条被忽略，但 old_date 的 10 条 rollup 被补充
            let old_m = all.by_model.iter().find(|m| m.model == "model-old").unwrap();
            assert_eq!(old_m.requests, 10);
            assert_eq!(old_m.input_tokens, 1000);
            assert_eq!(old_m.avg_latency_ms, 300);

            let today_point = all.daily_usage.iter().find(|d| d.date == today_str).unwrap();
            assert_eq!(today_point.exact_requests, 3); // 2 proxy + 1 session 明细，无 rollup 99 条
            assert!(!all.dedup_warnings.is_empty());
            assert!(all.dedup_warnings[0].contains("疑似代理与会话重叠记录"));

            // 7d 过滤掉 20 天前的 rollup，只保留今日
            let r7 = load_cc_switch_usage(Some(&db), "7d");
            assert!(r7.daily_usage.iter().all(|d| d.date >= (now - Duration::days(7)).format("%Y-%m-%d").to_string()));
            assert!(r7.by_model.iter().all(|m| m.model != "model-old"));

            let r_all = load_cc_switch_usage(Some(&db), "all");
            assert!(r_all.by_model.iter().any(|m| m.model == "model-old"));
        }
    }
}
