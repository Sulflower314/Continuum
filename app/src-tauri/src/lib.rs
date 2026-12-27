use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use chrono::Utc;
use ctm_core::{
    AnalyticsDb, AnalyticsEngine, AnalyticsEnvelope, ContinuumPaths, ControlPanelConfig,
    DashboardAnalytics, DashboardFilter, DashboardPayload, GraphSnapshot, KeywordEvidenceHit,
    MemoryCard, MemoryStats, MemoryStore, ProjectSummary, RefreshStats, ReportDetail, ReportListItem,
    ReportReader, ReviewAction, TaskItem, TaskStore,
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
    let (host, port) = parse_host_port(url);
    let addr = format!("{host}:{port}");
    let Ok(mut addrs) = std::net::ToSocketAddrs::to_socket_addrs(&addr) else {
        return false;
    };
    let Some(sock) = addrs.next() else {
        return false;
    };
    if std::net::TcpStream::connect_timeout(&sock, Duration::from_millis(50)).is_err() {
        return false;
    }
    let health_url = format!("{}/health", url.trim_end_matches('/'));
    ureq::get(&health_url)
        .timeout(Duration::from_millis(500))
        .call()
        .is_ok()
}

fn parse_host_port(url: &str) -> (String, String) {
    let stripped = url
        .trim()
        .strip_prefix("http://")
        .or_else(|| url.trim().strip_prefix("https://"))
        .unwrap_or(url.trim());
    let authority = stripped.split('/').next().unwrap_or("127.0.0.1:8888");
    if let Some((host, port)) = authority.rsplit_once(':') {
        if !host.is_empty() && port.chars().all(|c| c.is_ascii_digit()) {
            return (host.to_string(), port.to_string());
        }
    }
    (authority.to_string(), "8888".to_string())
}

fn terminate_process_tree(child: &mut Child) -> bool {
    #[cfg(windows)]
    {
        let pid = child.id().to_string();
        let killed = new_hidden_command("taskkill")
            .args(["/T", "/F", "/PID", &pid])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .map(|s| s.success())
            .unwrap_or(false);
        let _ = child.wait();
        killed
    }
    #[cfg(not(windows))]
    {
        let ok = child.kill().is_ok();
        let _ = child.wait();
        ok
    }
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
    let (host, port) = parse_host_port(&config.hindsight_url);
    let mut cmd = new_hidden_command(exe.to_string_lossy().as_ref());
    cmd.env("HINDSIGHT_API_LLM_PROVIDER", &config.hindsight_llm_provider)
        .env("HINDSIGHT_API_EMBEDDINGS_PROVIDER", "onnx")
        .env("HINDSIGHT_API_RERANKER_PROVIDER", "rrf")
        .env("HINDSIGHT_API_HOST", &host)
        .env("HINDSIGHT_API_PORT", &port)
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
    let _ = terminate_process_tree(&mut child);
    Err("等待 Hindsight 就绪超时（45s）".to_string())
}

#[tauri::command]
async fn get_overview() -> Result<OverviewPayload, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let paths = ContinuumPaths::discover();
        let mem_store = MemoryStore::new(&paths.memory_db, Some(paths.evidence_db.clone()));
        let task_store = TaskStore::new(&paths.tasks_db);
        let config = load_control_config_with_sync_inherit(&paths)?;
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
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

#[tauri::command]
async fn list_memory_scopes() -> Result<Vec<String>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let paths = ContinuumPaths::discover();
        let store = MemoryStore::new(&paths.memory_db, None);
        store.list_scopes().map_err(|e| e.to_string())
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

#[tauri::command]
async fn list_memory_cards(
    status: Option<String>,
    scope: Option<String>,
    limit: Option<usize>,
) -> Result<Vec<MemoryCard>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let paths = ContinuumPaths::discover();
        let store = MemoryStore::new(&paths.memory_db, Some(paths.evidence_db));
        store
            .list_cards(status.as_deref(), scope.as_deref(), limit.unwrap_or(200))
            .map_err(|e| e.to_string())
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

#[tauri::command]
async fn review_memory_card(req: ReviewRequest) -> Result<MemoryCard, String> {
    tauri::async_runtime::spawn_blocking(move || {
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
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

#[tauri::command]
async fn list_tasks(status: Option<String>) -> Result<Vec<TaskItem>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let paths = ContinuumPaths::discover();
        let store = TaskStore::new(&paths.tasks_db);
        store
            .list_tasks(status.as_deref(), 200)
            .map_err(|e| e.to_string())
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

#[tauri::command]
async fn get_task_handoff(task_id: String) -> Result<Option<ctm_core::tasks::TaskHandoff>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let paths = ContinuumPaths::discover();
        let store = TaskStore::new(&paths.tasks_db);
        store.get_handoff(&task_id).map_err(|e| e.to_string())
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

fn load_control_config_with_sync_inherit(
    paths: &ContinuumPaths,
) -> Result<ControlPanelConfig, String> {
    if paths.control_config.exists() || !paths.sync_config.exists() {
        return ControlPanelConfig::load_or_default(&paths.control_config)
            .map_err(|e| e.to_string());
    }
    let raw = std::fs::read_to_string(&paths.sync_config)
        .map_err(|e| format!("读取 sync-config.json 失败: {e}"))?;
    let doc: serde_json::Value =
        serde_json::from_str(&raw).map_err(|e| format!("解析 sync-config.json 失败: {e}"))?;
    let mut config = ControlPanelConfig::default();
    if let Some(obj) = doc.as_object() {
        if let Some(v) = obj.get("sync_enabled").and_then(|v| v.as_bool()) {
            config.sync_enabled = v;
        }
        if let Some(v) = obj
            .get("schedule_interval_minutes")
            .and_then(|v| v.as_u64())
            .filter(|v| *v >= 1)
        {
            if let Ok(minutes) = u32::try_from(v) {
                config.sync_interval_minutes = minutes;
            }
        }
        if let Some(v) = obj.get("schedule_on_logon").and_then(|v| v.as_bool()) {
            config.sync_on_logon = v;
        }
        if let Some(v) = obj.get("ai_daily_first").and_then(|v| v.as_bool()) {
            config.ai_daily_summary = v;
        }
        if let Some(v) = obj.get("generated_dir").and_then(|v| v.as_str()) {
            let trimmed = v.trim();
            if !trimmed.is_empty() {
                config.obsidian_generated_dir = Some(trimmed.to_string());
            }
        }
    }
    Ok(config)
}

#[tauri::command]
fn get_control_config() -> Result<ControlPanelConfig, String> {
    let paths = ContinuumPaths::discover();
    load_control_config_with_sync_inherit(&paths)
}

#[tauri::command]
fn save_control_config(config: ControlPanelConfig) -> Result<ControlPanelConfig, String> {
    let paths = ContinuumPaths::discover();
    config
        .save(&paths.control_config)
        .map_err(|e| e.to_string())?;
    // 若存在既有 sync-config.json，同步更新共享字段，保持与 Python 后台同步引擎一致
    if paths.sync_config.exists() {
        let raw = std::fs::read_to_string(&paths.sync_config)
            .map_err(|e| format!("读取 sync-config.json 失败: {e}"))?;
        let mut doc: serde_json::Value = serde_json::from_str(&raw)
            .map_err(|e| format!("解析 sync-config.json 失败: {e}"))?;
        let obj = doc
            .as_object_mut()
            .ok_or_else(|| "sync-config.json 根节点不是 JSON 对象".to_string())?;
        obj.insert("sync_enabled".into(), serde_json::json!(config.sync_enabled));
        obj.insert(
            "schedule_interval_minutes".into(),
            serde_json::json!(config.sync_interval_minutes),
        );
        obj.insert("schedule_on_logon".into(), serde_json::json!(config.sync_on_logon));
        obj.insert(
            "ai_daily_first".into(),
            serde_json::json!(config.ai_daily_summary),
        );
        match config.obsidian_generated_dir.as_deref().map(str::trim) {
            Some(dir) if !dir.is_empty() => {
                obj.insert("generated_dir".into(), serde_json::json!(dir));
            }
            _ => {
                obj.insert("generated_dir".into(), serde_json::Value::Null);
            }
        }

        let serialized = serde_json::to_string_pretty(&doc)
            .map_err(|e| format!("序列化 sync-config.json 失败: {e}"))?;
        if let Some(parent) = paths.sync_config.parent() {
            std::fs::create_dir_all(parent)
                .map_err(|e| format!("创建配置目录失败: {e}"))?;
        }
        let tmp = paths
            .sync_config
            .with_extension(format!("json.tmp.{}", std::process::id()));
        std::fs::write(&tmp, serialized).map_err(|e| {
            let _ = std::fs::remove_file(&tmp);
            format!("写入 sync-config.json 临时文件失败: {e}")
        })?;
        if let Err(e) = std::fs::rename(&tmp, &paths.sync_config) {
            let _ = std::fs::remove_file(&tmp);
            return Err(format!("原子替换 sync-config.json 失败: {e}"));
        }
    }
    Ok(config)
}

#[tauri::command]
async fn run_sync_now(with_ai: bool) -> Result<ActionResult, String> {
    tauri::async_runtime::spawn_blocking(move || run_sync_now_inner(with_ai))
        .await
        .map_err(|e| format!("同步任务执行异常: {e}"))?
}

fn run_sync_now_inner(with_ai: bool) -> Result<ActionResult, String> {
    let Some((py, mut base_args)) = find_python_ctm() else {
        return Err("第 1 期过渡同步需要本机 Python ctm 环境，暂未找到 .venv".to_string());
    };
    base_args.push("sync".into());
    if with_ai {
        base_args.push("--ai-summary".into());
    } else {
        base_args.push("--no-ai".into());
    }
    base_args.push("--json".into());
    let output = new_hidden_command(py.to_string_lossy().as_ref())
        .args(&base_args)
        .output()
        .map_err(|e| format!("执行同步失败: {e}"))?;
    let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
    if !output.status.success() {
        return Err(if stderr.is_empty() { stdout } else { stderr });
    }
    let val: serde_json::Value = serde_json::from_str(&stdout)
        .map_err(|e| format!("解析同步 JSON 结果失败，无法确认同步是否成功: {e}"))?;
    let status = val
        .get("status")
        .and_then(|v| v.as_str())
        .unwrap_or("unknown");
    let ai_mode = val
        .get("ai_mode")
        .or_else(|| val.get("ai_summary"))
        .and_then(|v| v.as_str())
        .unwrap_or("unknown");
    let ai_succeeded = matches!(ai_mode, "ai_generated" | "ai_cached");

    let (ok, message) = if status == "skipped_locked" {
        (
            false,
            "本次同步未执行：已有其他同步进程正在运行，已自动跳过（status=skipped_locked）"
                .to_string(),
        )
    } else if status == "skipped_disabled" {
        (
            false,
            "本次同步未执行：自动同步当前处于暂停状态（status=skipped_disabled）".to_string(),
        )
    } else if status != "ok" {
        (
            false,
            format!("同步未完全成功（status={status}），请查看详情中的状态说明"),
        )
    } else if with_ai && !ai_succeeded {
        (
            false,
            format!("同步已完成，但 AI 复盘未成功生成，已降级为离线模式（ai_mode={ai_mode}）"),
        )
    } else if with_ai {
        (true, format!("已完成同步与 AI 复盘（ai_mode={ai_mode}）"))
    } else {
        (true, "已完成轻量小同步（离线）".to_string())
    };

    Ok(ActionResult {
        ok,
        message,
        detail: Some(stdout),
    })
}

#[tauri::command]
async fn run_extract_now(limit: Option<usize>) -> Result<ActionResult, String> {
    tauri::async_runtime::spawn_blocking(move || run_extract_now_inner(limit))
        .await
        .map_err(|e| format!("候选提取任务执行异常: {e}"))?
}

fn run_extract_now_inner(limit: Option<usize>) -> Result<ActionResult, String> {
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
async fn run_graph_now() -> Result<ActionResult, String> {
    tauri::async_runtime::spawn_blocking(run_graph_now_inner)
        .await
        .map_err(|e| format!("图谱整理任务执行异常: {e}"))?
}

fn run_graph_now_inner() -> Result<ActionResult, String> {
    let paths = ContinuumPaths::discover();
    let mut config = ControlPanelConfig::load_or_default(&paths.control_config)
        .map_err(|e| e.to_string())?;
    if !config.hindsight_enabled {
        return Err("控制面板中已关闭 Hindsight (A) 深度图谱模块，请先开启后再运行".to_string());
    }
    let mut spawned = spawn_hindsight_temp(&config)?;

    let run_result: Result<String, String> = (|| {
        // 1. 触发已批准记忆同步与撤回清理
        let Some((py, mut base_args)) = find_python_ctm() else {
            return Err("未找到本机 ctm 环境，无法把已批准记忆同步到 Hindsight".to_string());
        };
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
        // 只提取数量拼入摘要，绝不把含记忆正文的原始 stdout 持久化到 control-panel.json
        let count_field = |v: Option<&serde_json::Value>| -> usize {
            match v {
                Some(val) => val
                    .as_u64()
                    .map(|n| n as usize)
                    .or_else(|| val.as_array().map(|arr| arr.len()))
                    .unwrap_or(0),
                None => 0,
            }
        };
        let sync_note = match serde_json::from_slice::<serde_json::Value>(&output.stdout) {
            Ok(val) => format!(
                "队列同步已批准 {} 条、清理撤回 {} 条。",
                count_field(val.get("synced")),
                count_field(val.get("deleted"))
            ),
            Err(_) => "队列同步结果 JSON 解析失败（原文未记录）。".to_string(),
        };

        // 2. 拉取非 restricted 的已批准记忆快照并写入本地 memory.db；restricted 正文绝不发往 Hindsight
        let store = MemoryStore::new(&paths.memory_db, Some(paths.evidence_db.clone()));
        let approved = store
            .list_cards(Some("approved"), None, 10_000)
            .map_err(|e| e.to_string())?;
        let mut allowed_by_scope: HashMap<String, HashSet<String>> = HashMap::new();
        for card in &approved {
            if card.sensitivity != "restricted" {
                allowed_by_scope
                    .entry(card.scope.clone())
                    .or_default()
                    .insert(card.memory_id.clone());
            }
        }
        let skipped_restricted = approved
            .iter()
            .filter(|c| c.sensitivity == "restricted")
            .count();
        let mut snapshotted = 0usize;
        let mut skipped_empty = 0usize;
        for card in approved
            .iter()
            .filter(|c| c.sensitivity != "restricted")
            .take(50)
        {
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
            let Ok(resp) = ureq::post(&recall_url)
                .timeout(Duration::from_secs(20))
                .send_json(body)
            else {
                skipped_empty += 1;
                continue;
            };
            let Ok(json) = resp.into_json::<serde_json::Value>() else {
                skipped_empty += 1;
                continue;
            };
            let mut matched_self = false;
            let mut entities: Vec<String> = Vec::new();
            let mut related: Vec<String> = Vec::new();
            if let Some(results) = json.get("results").and_then(|v| v.as_array()) {
                for item in results {
                    if let Some(doc_id) = item.get("document_id").and_then(|v| v.as_str()) {
                        if doc_id == card.memory_id {
                            matched_self = true;
                            if let Some(ents) = item.get("entities").and_then(|v| v.as_array()) {
                                for e in ents {
                                    if let Some(s) = e.as_str() {
                                        if !entities.contains(&s.to_string()) {
                                            entities.push(s.to_string());
                                        }
                                    }
                                }
                            }
                        } else if allowed_by_scope
                            .get(&card.scope)
                            .map(|ids| ids.contains(doc_id))
                            .unwrap_or(false)
                            && !related.iter().any(|r| r == doc_id)
                        {
                            related.push(doc_id.to_string());
                        }
                    }
                }
            }
            if !matched_self || (entities.is_empty() && related.is_empty() && card.graph_snapshot.is_some()) {
                skipped_empty += 1;
                continue;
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
        Ok(format!(
            "已更新 {} 条离线图谱快照（跳过 {} 条未命中/无变化、{} 条 restricted 敏感记忆）。{}",
            snapshotted, skipped_empty, skipped_restricted, sync_note
        ))
    })();

    // 3. 若本次临时拉起且勾选自动关闭，终止整个进程树（含 pg0 postgres.exe）释放内存
    let mut closed_msg = "（外部 Hindsight 保持运行）";
    if let Some(ref mut child) = spawned {
        if config.hindsight_auto_shutdown {
            if terminate_process_tree(child) {
                closed_msg = "，已自动关闭释放内存";
            } else {
                closed_msg = "（自动关闭进程树未完全确认，请留意后台进程）";
            }
        } else {
            closed_msg = "（按配置保持 Hindsight 运行）";
        }
    }

    let summary = run_result?;
    config.last_graph_run_at = Some(Utc::now().to_rfc3339());
    config.last_graph_run_summary = Some(summary.clone());
    let _ = config.save(&paths.control_config);

    Ok(ActionResult {
        ok: true,
        message: format!("Hindsight 深度图谱整理完成{closed_msg}"),
        detail: Some(summary),
    })
}

#[tauri::command]
async fn list_projects() -> Result<Vec<ProjectSummary>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let paths = ContinuumPaths::discover();
        AnalyticsDb::new(&paths).list_projects().map_err(|e| e.to_string())
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

#[tauri::command]
async fn get_dashboard_snapshot(
    filter: DashboardFilter,
) -> Result<AnalyticsEnvelope<DashboardPayload>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let paths = ContinuumPaths::discover();
        AnalyticsDb::new(&paths)
            .query_dashboard(&filter)
            .map_err(|e| e.to_string())
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

#[tauri::command]
async fn search_keyword_evidence(
    keyword: String,
    filter: DashboardFilter,
    limit: Option<usize>,
) -> Result<Vec<KeywordEvidenceHit>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let paths = ContinuumPaths::discover();
        AnalyticsDb::new(&paths)
            .search_keyword_evidence(&keyword, &filter, limit.unwrap_or(50))
            .map_err(|e| e.to_string())
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

#[tauri::command]
async fn refresh_analytics_now() -> Result<RefreshStats, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let paths = ContinuumPaths::discover();
        AnalyticsDb::new(&paths).refresh().map_err(|e| e.to_string())
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

#[tauri::command]
async fn get_dashboard_analytics(range: Option<String>) -> Result<DashboardAnalytics, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let paths = ContinuumPaths::discover();
        let engine = AnalyticsEngine::new(&paths.evidence_db);
        engine
            .compute(range.as_deref().unwrap_or("30d"))
            .map_err(|e| e.to_string())
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

#[tauri::command]
async fn list_reports(period: String, limit: Option<usize>) -> Result<Vec<ReportListItem>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let paths = ContinuumPaths::discover();
        let reader = ReportReader::new(&paths.evidence_db, &paths.timeline_db);
        reader
            .list_reports(&period, limit.unwrap_or(60))
            .map_err(|e| e.to_string())
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

#[tauri::command]
async fn get_report_detail(period: String, key: String) -> Result<ReportDetail, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let paths = ContinuumPaths::discover();
        let reader = ReportReader::new(&paths.evidence_db, &paths.timeline_db);
        reader
            .get_report_detail(&period, &key)
            .map_err(|e| e.to_string())
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

#[tauri::command]
async fn generate_report_now(
    period: String,
    year: i32,
    month: Option<u32>,
    with_ai: bool,
) -> Result<ActionResult, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let Some((py, mut base_args)) = find_python_ctm() else {
            return Err("未找到本机 ctm 环境，无法生成正式版本化报告".to_string());
        };
        if period != "monthly" && period != "annual" {
            return Err("正式版本化报告仅支持 monthly（月报）或 annual（年报）；日报由 Rust 实时聚合".to_string());
        }
        base_args.extend([
            "timeline".into(),
            "report".into(),
            "--period".into(),
            period.clone(),
            "--year".into(),
            year.to_string(),
        ]);
        if period == "monthly" {
            if let Some(m) = month {
                base_args.extend(["--month".into(), m.to_string()]);
            }
        }
        if with_ai {
            base_args.push("--ai-summary".into());
        }
        base_args.push("--json".into());

        let output = new_hidden_command(py.to_string_lossy().as_ref())
            .args(&base_args)
            .output()
            .map_err(|e| format!("生成时间线报告失败: {e}"))?;
        let stdout = String::from_utf8_lossy(&output.stdout).trim().to_string();
        let stderr = String::from_utf8_lossy(&output.stderr).trim().to_string();
        if !output.status.success() {
            return Err(if stderr.is_empty() { stdout } else { stderr });
        }
        Ok(ActionResult {
            ok: true,
            message: if period == "monthly" {
                format!("已生成 {year}-{:02} 正式月报", month.unwrap_or(1))
            } else {
                format!("已生成 {year} 正式年报")
            },
            detail: Some(stdout),
        })
    })
    .await
    .map_err(|e| format!("后台任务执行异常: {e}"))?
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![
            get_overview,
            get_dashboard_analytics,
            list_projects,
            get_dashboard_snapshot,
            search_keyword_evidence,
            refresh_analytics_now,
            list_reports,
            get_report_detail,
            generate_report_now,
            list_memory_scopes,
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
