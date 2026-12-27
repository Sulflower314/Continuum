use std::env;

use anyhow::Result;
use ctm_core::{ContinuumPaths, ControlPanelConfig, MemoryStore, TaskStore};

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
        Some(other) => {
            eprintln!("未知子命令: {other}（可用: status | tasks | cards）");
            std::process::exit(2);
        }
    }
    Ok(())
}
