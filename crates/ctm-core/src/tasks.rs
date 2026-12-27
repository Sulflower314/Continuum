use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use rusqlite::{params, Connection, OpenFlags};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TaskItem {
    pub task_id: String,
    pub project_id: String,
    pub goal: String,
    pub status: String,
    pub next_action: Option<String>,
    pub blocker: Option<String>,
    pub owner: Option<String>,
    pub revision: i64,
    pub created_at: String,
    pub updated_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TaskHandoff {
    pub task: TaskItem,
    pub summary_markdown: String,
}

pub struct TaskStore {
    path: PathBuf,
}

impl TaskStore {
    pub fn new(path: impl AsRef<Path>) -> Self {
        Self {
            path: path.as_ref().to_path_buf(),
        }
    }

    fn open_ro(&self) -> Result<Option<Connection>> {
        if !self.path.exists() {
            return Ok(None);
        }
        let conn = Connection::open_with_flags(
            &self.path,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )
        .with_context(|| format!("打开任务库失败: {}", self.path.display()))?;
        conn.busy_timeout(std::time::Duration::from_secs(5))?;
        Ok(Some(conn))
    }

    pub fn list_tasks(&self, status_filter: Option<&str>, limit: usize) -> Result<Vec<TaskItem>> {
        let Some(conn) = self.open_ro()? else {
            return Ok(Vec::new());
        };
        let mut items = Vec::new();
        if let Some(status) = status_filter {
            let mut stmt = conn.prepare(
                "SELECT task_id, project_id, goal, status, next_action, blocker, owner, revision, created_at, updated_at
                 FROM tasks WHERE status = ?1 ORDER BY updated_at DESC, task_id ASC LIMIT ?2",
            )?;
            let rows = stmt.query_map(params![status, limit as i64], map_task_row)?;
            for row in rows {
                items.push(row?);
            }
        } else {
            let mut stmt = conn.prepare(
                "SELECT task_id, project_id, goal, status, next_action, blocker, owner, revision, created_at, updated_at
                 FROM tasks ORDER BY CASE status WHEN 'in_progress' THEN 0 WHEN 'blocked' THEN 1 WHEN 'needs_user' THEN 2 WHEN 'todo' THEN 3 ELSE 4 END, updated_at DESC LIMIT ?1",
            )?;
            let rows = stmt.query_map(params![limit as i64], map_task_row)?;
            for row in rows {
                items.push(row?);
            }
        }
        Ok(items)
    }

    pub fn get_handoff(&self, task_id: &str) -> Result<Option<TaskHandoff>> {
        let Some(conn) = self.open_ro()? else {
            return Ok(None);
        };
        let mut stmt = conn.prepare(
            "SELECT task_id, project_id, goal, status, next_action, blocker, owner, revision, created_at, updated_at
             FROM tasks WHERE task_id = ?1",
        )?;
        let mut rows = stmt.query_map(params![task_id], map_task_row)?;
        let Some(task) = rows.next().transpose()? else {
            return Ok(None);
        };
        let mut md = format!(
            "接手 Continuum 任务 `{}`（项目 `{}`，状态 `{}`，版本 v{}）\n\n- 目标：{}\n",
            task.task_id, task.project_id, task.status, task.revision, task.goal
        );
        if let Some(next) = &task.next_action {
            md.push_str(&format!("- 下一步：{}\n", next));
        }
        if let Some(blocker) = &task.blocker {
            md.push_str(&format!("- 阻塞项：{}\n", blocker));
        }
        Ok(Some(TaskHandoff {
            task,
            summary_markdown: md,
        }))
    }
}

fn map_task_row(row: &rusqlite::Row<'_>) -> rusqlite::Result<TaskItem> {
    Ok(TaskItem {
        task_id: row.get(0)?,
        project_id: row.get(1)?,
        goal: row.get(2)?,
        status: row.get(3)?,
        next_action: row.get(4)?,
        blocker: row.get(5)?,
        owner: row.get(6)?,
        revision: row.get(7)?,
        created_at: row.get(8)?,
        updated_at: row.get(9)?,
    })
}
