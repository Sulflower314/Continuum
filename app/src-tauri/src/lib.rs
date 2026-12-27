use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use chrono::Utc;
use ctm_core::{
    ContinuumPaths, ControlPanelConfig, GraphSnapshot, MemoryCard, MemoryStats, MemoryStore,
    ReviewAction, TaskItem, TaskStore,
};
use serde::{Deserialize, Serialize};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Debug, Serialize)]
pub struct OverviewPayload {
    pub version: &'static str,
    pub paths: ContinuumPaths,
    pub memory_stats: MemoryStats,
    pub tasks_count: usize,
    pub blocked_tasks_count: usize,
    pub control_config: ControlPanelConfig,
    pub hindsight_running: bool,
}

#[derive(Debug, Deserialize)]
pub struct ReviewRequest {
    pub memory_id: String,
    pub action: String,
    pub expected_revision: i64,
    pub reason: Option<String>,
    pub edited_content: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct ActionResult {
    pub ok: bool,
    pub message: String,
    pub detail: Option<String>,
}

fn new_hidden_command(program: &str) -> Command {
    let mut cmd = Command::new(program);
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    cmd
}

fn find_python_ctm() -> Option<(PathBuf, Vec<String>)> {
    let candidates = [
        PathBuf::from(r"D:\Continuum\.venv\Scripts\python.exe"),
        PathBuf::from(".venv/Scripts/python.exe"),
    ];
    for py in candidates {
        if py.exists() {
            return Some((py, vec!["-m".into(), "continuum.cli".into()]));
        }
    }
    None
}

fn check_hindsight_health(url: &str) -> bool {
    let health_url = format!("{}/health", url.trim_end_matches('/'));
    ureq::get(&health_url)
        .timeout(Duration::from_millis(800))
        .call()
        .is_ok()
}

fn spawn_hindsight_temp(config: &ControlPanelConfig) -> Result<Option<Child>, String> {
    if check_hindsight_health(&config.hindsight_url) {
        return Ok(None);
    }
    let local_app_data = std::env::var("LOCALAPPDATA")
        .map_err(|_| "未找到 LOCALAPPDATA 环境变量，无法定位本地 Hindsight".to_string())?;
    let exe = PathBuf::from(local_app_data)
        .join("Continuum")
        .join("hindsight-venv")
        .join("Scripts")
        .join("hindsight-api.exe");
    if !exe.exists() {
        return Err(format!(
            "未找到本机 Hindsight 可执行文件: {}（请先完成安装）",
            exe.display()
        ));
    }
    let mut cmd = new_hidden_command(exe.to_string_lossy().as_ref());
    cmd.env("HINDSIGHT_API_LLM_PROVIDER", &config.hindsight_llm_provider)
        .env("HINDSIGHT_API_EMBEDDINGS_PROVIDER", "onnx")
        .env("HINDSIGHT_API_RERANKER_PROVIDER", "rrf")
        .env("HINDSIGHT_API_HOST", "127.0.0.1")
        .env("HINDSIGHT_API_PORT", "8888")
        .stdout(Stdio::null())
        .stderr(Stdio::null());

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("临时启动 Hindsight 失败: {e}"))?;

    let deadline = Instant::now() + Duration::from_secs(45);
    while Instant::now() < deadline {
        if check_hindsight_health(&config.hindsight_url) {
            return Ok(Some(child));
        }
        if let Ok(Some(status)) = child.try_wait() {
            return Err(format!("Hindsight 启动过程中提前退出: {status}"));
        }
        std::thread::sleep(Duration::from_millis(500));
    }
    let _ = child.kill();
    Err("等待 Hindsight 就绪超时（45s）".to_string())
}

#[tauri::command]
fn get_overview() -> Result<OverviewPayload, String> {
    let paths = ContinuumPaths::discover();
    let mem_store = MemoryStore::new(&paths.memory_db, Some(paths.evidence_db.clone()));
    let task_store = TaskStore::new(&paths.tasks_db);
    let config = ControlPanelConfig::load_or_default(&paths.control_config)
        .map_err(|e| e.to_string())?;
    let tasks = task_store.list_tasks(None, 200).map_err(|e| e.to_string())?;
    let blocked_tasks_count = tasks.iter().filter(|t| t.status == "blocked").count();
    let memory_stats = mem_store.stats().map_err(|e| e.to_string())?;
    let hindsight_running = check_hindsight_health(&config.hindsight_url);

    Ok(OverviewPayload {
        version: env!("CARGO_PKG_VERSION"),
        paths,
        memory_stats,
        tasks_count: tasks.len(),
        blocked_tasks_count,
        control_config: config,
        hindsight_running,
    })
}

#[tauri::command]
fn list_memory_cards(
    status: Option<String>,
    scope: Option<String>,
    limit: Option<usize>,
) -> Result<Vec<MemoryCard>, String> {
    let paths = ContinuumPaths::discover();
    let store = MemoryStore::new(&paths.memory_db, Some(paths.evidence_db));
    store
        .list_cards(status.as_deref(), scope.as_deref(), limit.unwrap_or(200))
        .map_err(|e| e.to_string())
}

#[tauri::command]
fn review_memory_card(req: ReviewRequest) -> Result<MemoryCard, String> {
    let action = match req.action.as_str() {
        "approve" => ReviewAction::Approve,
        "reject" => ReviewAction::Reject,
        "retract" => ReviewAction::Retract,
        other => return Err(format!("不支持的审核操作: {other}")),
    };
    let paths = ContinuumPaths::discover();
    let store = MemoryStore::new(&paths.memory_db, Some(paths.evidence_db));
    store
        .review_memory(
            &req.memory_id,
            action,
            req.expected_revision,
            "user",
            req.reason.as_deref().unwrap_or("桌面应用卡片审核"),
            req.edited_content.as_deref(),
        )
        .map_err(|e| e.to_string())
}

#[tauri::command]
fn list_tasks(status: Option<String>) -> Result<Vec<TaskItem>, String> {
    let paths = ContinuumPaths::discover();
    let store = TaskStore::new(&paths.tasks_db);
    store
        .list_tasks(status.as_deref(), 200)
        .map_err(|e| e.to_string())
}

#[tauri::command]
fn get_task_handoff(task_id: String) -> Result<Option<ctm_core::tasks::TaskHandoff>, String> {
    let paths = ContinuumPaths::discover();
    let store = TaskStore::new(&paths.tasks_db);
    store.get_handoff(&task_id).map_err(|e| e.to_string())
}

#[tauri::command]
fn get_control_config() -> Result<ControlPanelConfig, String> {
    let paths = ContinuumPaths::discover();
    ControlPanelConfig::load_or_default(&paths.control_config).map_err(|e| e.to_string())
}

#[tauri::command]
fn save_control_config(config: ControlPanelConfig) -> Result<ControlPanelConfig, String> {
    let paths = ContinuumPaths::discover();
    config
        .save(&paths.control_config)
        .map_err(|e| e.to_string())?;
    Ok(config)
}

#[tauri::command]
fn run_sync_now(with_ai: bool) -> Result<ActionResult, String> {
    let Some((py, mut base_args)) = find_python_ctm() else {
        return Err("第 1 期过渡同步需要本机 Python ctm 环境，暂未找到 .venv".to_string());
    };
    base_args.push("sync".into());
    if !with_ai {
        base_args.push("--no-ai".into());
    }
    let output = new_hidden_command(py.to_string_lossy().as_ref())
        .args(&base_args)
        .output()
        .map_err(|e| format!("执行同步失败: {e}"))?;
    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
    if !output.status.success() {
        return Err(if stderr.is_empty() { stdout } else { stderr });
    }
    Ok(ActionResult {
        ok: true,
        message: if with_ai {
            "已完成同步与 AI 复盘".into()
        } else {
            "已完成轻量小同步（离线）".into()
        },
        detail: Some(stdout),
    })
}

#[tauri::command]
fn run_extract_now(limit: Option<usize>) -> Result<ActionResult, String> {
    let Some((py, mut base_args)) = find_python_ctm() else {
        return Err("未找到本机 ctm 环境，无法执行候选提取".to_string());
    };
    let paths = ContinuumPaths::discover();
    base_args.extend([
        "memory".into(),
        "--db".into(),
        paths.memory_db.to_string_lossy().into_owned(),
        "extract".into(),
        "--evidence-db".into(),
        paths.evidence_db.to_string_lossy().into_owned(),
        "--mode".into(),
        "llm".into(),
        "--limit".into(),
        limit.unwrap_or(25).to_string(),
    ]);
    let output = new_hidden_command(py.to_string_lossy().as_ref())
        .args(&base_args)
        .output()
        .map_err(|e| format!("执行候选提取失败: {e}"))?;
    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
    if !output.status.success() {
        return Err(if stderr.is_empty() { stdout } else { stderr });
    }
    Ok(ActionResult {
        ok: true,
        message: "已提炼最新候选卡片进入待审核队列".into(),
        detail: Some(stdout),
    })
}

/// 手动触发一次 Hindsight (A) 深度图谱整理：
/// 按需临时拉起 A -> 同步已批准记忆并拉取实体快照写回 memory.db -> 若配置自动关闭则立即释放内存。
#[tauri::command]
fn run_graph_now() -> Result<ActionResult, String> {
    let paths = ContinuumPaths::discover();
    let mut config = ControlPanelConfig::load_or_default(&paths.control_config)
        .map_err(|e| e.to_string())?;
    let mut spawned = spawn_hindsight_temp(&config)?;

    let run_result: Result<String, String> = (|| {
        // 1. 触发已批准记忆同步与撤回清理
        let mut sync_note = String::new();
        if let Some((py, mut base_args)) = find_python_ctm() {
            base_args.extend([
                "memory".into(),
                "--db".into(),
                paths.memory_db.to_string_lossy().into_owned(),
                "work".into(),
                "--hindsight-url".into(),
                config.hindsight_url.clone(),
            ]);
            let output = new_hidden_command(py.to_string_lossy().as_ref())
                .args(&base_args)
                .output()
                .map_err(|e| format!("同步记忆到 Hindsight 失败: {e}"))?;
            if !output.status.success() {
                let err = String::from_utf8_lossy(&output.stderr).trim().to_string();
                return Err(format!("同步记忆到 Hindsight 失败: {err}"));
            }
            sync_note = String::from_utf8_lossy(&output.stdout).trim().to_string();
        }

        // 2. 拉取已批准记忆的实体图谱快照并写入本地 memory.db（A 关闭后仍可查看）
        let store = MemoryStore::new(&paths.memory_db, Some(paths.evidence_db.clone()));
        let approved = store
            .list_cards(Some("approved"), None, 50)
            .map_err(|e| e.to_string())?;
        let mut snapshotted = 0usize;
        for card in &approved {
            let bank_id = format!(
                "continuum-{}",
                card.scope.replace(':', "-").replace('/', "-")
            );
            let recall_url = format!(
                "{}/v1/default/banks/{}/memories/recall",
                config.hindsight_url.trim_end_matches('/'),
                bank_id
            );
            let body = serde_json::json!({
                "query": card.content,
                "types": ["world", "experience"],
                "budget": "low",
                "max_tokens": 600,
                "include": {"entities": {"max_tokens": 300}, "chunks": null}
            });
            if let Ok(resp) = ureq::post(&recall_url)
                .timeout(Duration::from_secs(20))
                .send_json(body)
            {
                if let Ok(json) = resp.into_json::<serde_json::Value>() {
                    let mut entities: Vec<String> = Vec::new();
                    let mut related: Vec<String> = Vec::new();
                    if let Some(results) = json.get("results").and_then(|v| v.as_array()) {
                        for item in results {
                            if let Some(doc_id) = item.get("document_id").and_then(|v| v.as_str()) {
                                if doc_id == card.memory_id {
                                    if let Some(ents) = item.get("entities").and_then(|v| v.as_array()) {
                                        for e in ents {
                                            if let Some(s) = e.as_str() {
                                                if !entities.contains(&s.to_string()) {
                                                    entities.push(s.to_string());
                                                }
                                            }
                                        }
                                    }
                                } else if !related.contains(&doc_id.to_string()) {
                                    related.push(doc_id.to_string());
                                }
                            }
                        }
                    }
                    let snap = GraphSnapshot {
                        memory_id: card.memory_id.clone(),
                        entities,
                        related_memory_ids: related,
                        insight: None,
                        updated_at: Utc::now().to_rfc3339(),
                    };
                    if store.upsert_graph_snapshot(&snap).is_ok() {
                        snapshotted += 1;
                    }
                }
            }
        }
        Ok(format!(
            "已整理图谱并保存 {} 条离线快照（A 关闭后仍可直接查看）。{}",
            snapshotted, sync_note
        ))
    })();

    // 3. 若本次临时拉起且勾选自动关闭，立即关停 Hindsight 释放内存
    if let Some(ref mut child) = spawned {
        if config.hindsight_auto_shutdown {
            let _ = child.kill();
            let _ = child.wait();
        }
    }

    let summary = run_result?;
    config.last_graph_run_at = Some(Utc::now().to_rfc3339());
    config.last_graph_run_summary = Some(summary.clone());
    let _ = config.save(&paths.control_config);

    Ok(ActionResult {
        ok: true,
        message: "Hindsight 深度图谱整理完成，已自动关闭释放内存".into(),
        detail: Some(summary),
    })
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![
            get_overview,
            list_memory_cards,
            review_memory_card,
            list_tasks,
            get_task_handoff,
            get_control_config,
            save_control_config,
            run_sync_now,
            run_extract_now,
            run_graph_now,
        ])
        .run(tauri::generate_context!())
        .expect("启动 Continuum 桌面应用失败");
}
