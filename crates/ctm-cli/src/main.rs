use std::env;
use std::time::Instant;

use anyhow::Result;
use ctm_core::{
    AnalyticsDb, ContinuumPaths, ControlPanelConfig, DashboardFilter, MemoryStore, ReportReader,
    TaskStore,
};

fn main() -> Result<()> {
    let args: Vec<String> = env::args().skip(1).collect();
    let paths = ContinuumPaths::discover();

    match args.first().map(String::as_str) {
        Some("status") | None => {
            let mem_store = MemoryStore::new(&paths.memory_db, Some(paths.evidence_db.clone()));
            let task_store = TaskStore::new(&paths.tasks_db);
            let control = ControlPanelConfig::load_or_default(&paths.control_config)?;
            let summary = serde_json::json!({
                "version": env!("CARGO_PKG_VERSION"),
                "paths": paths,
                "memory_stats": mem_store.stats()?,
                "active_tasks": task_store.list_tasks(None, 20)?.len(),
                "control_panel": control,
            });
            println!("{}", serde_json::to_string_pretty(&summary)?);
        }
        Some("tasks") => {
            let task_store = TaskStore::new(&paths.tasks_db);
            let tasks = task_store.list_tasks(None, 50)?;
            println!("{}", serde_json::to_string_pretty(&tasks)?);
        }
        Some("cards") => {
            let status = args.get(1).map(String::as_str).or(Some("review_queue"));
            let mem_store = MemoryStore::new(&paths.memory_db, Some(paths.evidence_db.clone()));
            let cards = mem_store.list_cards(status, None, 100)?;
            println!("{}", serde_json::to_string_pretty(&cards)?);
        }
        Some("doctor") => {
            let db = AnalyticsDb::new(&paths);
            let t0 = Instant::now();
            let refresh = db.refresh()?;
            let refresh_ms = t0.elapsed().as_millis();

            let t1 = Instant::now();
            let projects = db.list_projects()?;
            let projects_ms = t1.elapsed().as_millis();

            let filter = DashboardFilter {
                project_id: None,
                range: Some("30d".into()),
                sources: vec![],
                activity_role: Some("all".into()),
            };
            let t2 = Instant::now();
            let snap = db.query_dashboard(&filter)?;
            let dash_ms = t2.elapsed().as_millis();

            let top_kw = snap.data.keywords.first().map(|k| k.word.clone());
            let (kw_hits, kw_ms) = if let Some(ref w) = top_kw {
                let tk = Instant::now();
                let hits = db.search_keyword_evidence(w, &filter, 10)?;
                (hits.len(), tk.elapsed().as_millis())
            } else {
                (0, 0)
            };

            let reader = ReportReader::new(&paths.evidence_db, &paths.timeline_db);
            let t3 = Instant::now();
            let daily_list = reader.list_reports("daily", 5)?;
            let monthly_list = reader.list_reports("monthly", 5)?;
            let annual_list = reader.list_reports("annual", 5)?;
            let reports_ms = t3.elapsed().as_millis();

            let task_store = TaskStore::new(&paths.tasks_db);
            let tasks = task_store.list_tasks(None, 20)?;
            let first_handoff_ok = if let Some(t) = tasks.first() {
                task_store.get_handoff(&t.task_id)?.is_some()
            } else {
                false
            };

            let mem_store = MemoryStore::new(&paths.memory_db, Some(paths.evidence_db.clone()));
            let mem_stats = mem_store.stats()?;

            let report = serde_json::json!({
                "ok": true,
                "refresh": {
                    "skipped": refresh.skipped,
                    "upserted": refresh.upserted,
                    "removed": refresh.removed,
                    "total_rows": refresh.total_rows,
                    "elapsed_ms": refresh_ms
                },
                "projects": {
                    "count": projects.len(),
                    "top5": projects.iter().take(5).map(|p| (&p.label, p.messages)).collect::<Vec<_>>(),
                    "elapsed_ms": projects_ms
                },
                "dashboard_30d": {
                    "elapsed_ms": dash_ms,
                    "coverage": snap.coverage,
                    "total_messages": snap.data.total_messages,
                    "total_sessions": snap.data.total_sessions,
                    "active_days": snap.data.active_days,
                    "top_source": snap.data.top_source,
                    "cc_switch_available": snap.data.usage.cc_switch_available,
                    "exact_requests": snap.data.usage.exact_requests,
                    "exact_total_tokens": snap.data.usage.exact_total_tokens,
                    "exact_cost_usd": (snap.data.usage.exact_cost_usd * 100.0).round() / 100.0,
                    "estimated_total_tokens": snap.data.usage.estimated_total_tokens,
                    "dedup_warnings": snap.data.usage.dedup_warnings,
                    "peak_hour": snap.data.rhythm.peak_hour,
                    "focus_sessions": snap.data.rhythm.focus_sessions_count,
                    "avg_focus_minutes": snap.data.rhythm.avg_focus_minutes,
                    "top10_keywords": snap.data.keywords.iter().take(10).map(|k| (&k.word, k.count)).collect::<Vec<_>>(),
                },
                "keyword_lookup": {
                    "keyword": top_kw,
                    "hits": kw_hits,
                    "elapsed_ms": kw_ms
                },
                "reports": {
                    "elapsed_ms": reports_ms,
                    "daily_count": daily_list.len(),
                    "latest_daily": daily_list.first().map(|r| &r.key),
                    "monthly_count": monthly_list.len(),
                    "latest_monthly": monthly_list.first().map(|r| (&r.key, r.latest_version)),
                    "annual_count": annual_list.len(),
                    "latest_annual": annual_list.first().map(|r| (&r.key, r.latest_version)),
                },
                "tasks": {
                    "count": tasks.len(),
                    "first_handoff_ok": first_handoff_ok
                },
                "memory_stats": mem_stats
            });
            println!("{}", serde_json::to_string_pretty(&report)?);
        }
        Some(other) => {
            eprintln!("未知子命令: {other}（可用: status | tasks | cards | doctor）");
            std::process::exit(2);
        }
    }
    Ok(())
}
