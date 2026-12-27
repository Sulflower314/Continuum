use std::env;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

/// Continuum 本地数据目录与核心文件路径解析（与 Python 版完全一致）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ContinuumPaths {
    pub data_dir: PathBuf,
    pub evidence_db: PathBuf,
    pub tasks_db: PathBuf,
    pub memory_db: PathBuf,
    pub timeline_db: PathBuf,
    pub analytics_db: PathBuf,
    pub cc_switch_db: Option<PathBuf>,
    pub sync_config: PathBuf,
    pub control_config: PathBuf,
}

impl ContinuumPaths {
    pub fn discover() -> Self {
        let home = env::var_os("USERPROFILE")
            .or_else(|| env::var_os("HOME"))
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("."));

        let data_dir = env::var_os("CONTINUUM_DATA_DIR")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| home.join(".continuum"));

        let tasks_db = env::var_os("CONTINUUM_TASK_DB")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| data_dir.join("tasks.db"));

        let memory_db = env::var_os("CONTINUUM_MEMORY_DB")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| data_dir.join("memory.db"));

        let evidence_db = env::var_os("CONTINUUM_EVIDENCE_DB")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| data_dir.join("evidence.db"));

        let cc_switch_candidate = env::var_os("CC_SWITCH_DB")
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| home.join(".cc-switch").join("cc-switch.db"));
        let cc_switch_db = cc_switch_candidate.exists().then_some(cc_switch_candidate);

        Self {
            timeline_db: data_dir.join("timeline.db"),
            analytics_db: data_dir.join("analytics.db"),
            cc_switch_db,
            sync_config: data_dir.join("sync-config.json"),
            control_config: data_dir.join("control-panel.json"),
            data_dir,
            evidence_db,
            tasks_db,
            memory_db,
        }
    }

    pub fn from_data_dir(dir: impl AsRef<Path>) -> Self {
        let data_dir = dir.as_ref().to_path_buf();
        Self {
            evidence_db: data_dir.join("evidence.db"),
            tasks_db: data_dir.join("tasks.db"),
            memory_db: data_dir.join("memory.db"),
            timeline_db: data_dir.join("timeline.db"),
            analytics_db: data_dir.join("analytics.db"),
            cc_switch_db: None,
            sync_config: data_dir.join("sync-config.json"),
            control_config: data_dir.join("control-panel.json"),
            data_dir,
        }
    }
}
