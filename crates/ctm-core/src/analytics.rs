use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use chrono::{DateTime, Datelike, Duration, Local, Timelike};
use rusqlite::{Connection, OpenFlags};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DailyActivity {
    pub date: String,
    pub messages: usize,
    pub user_messages: usize,
    pub assistant_messages: usize,
    pub sessions: usize,
    pub input_tokens: u64,
    pub output_tokens: u64,
    pub level: u8, // 0..=4 热力等级
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct SourceUsage {
    pub source: String,
    pub label: String,
    pub messages: usize,
    pub user_messages: usize,
    pub sessions: usize,
    pub input_tokens: u64,
    pub output_tokens: u64,
    pub share_percent: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HourBucket {
    pub hour: u8, // 0..=23
    pub messages: usize,
    pub user_messages: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WeekdayBucket {
    pub weekday: u8, // 0=周一 .. 6=周日
    pub label: String,
    pub messages: usize,
    pub user_messages: usize,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct KeywordItem {
    pub word: String,
    pub count: usize,
    pub weight: f64, // 0.0..=1.0
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DashboardAnalytics {
    pub range: String,
    pub total_messages: usize,
    pub user_messages: usize,
    pub assistant_messages: usize,
    pub total_sessions: usize,
    pub active_days: usize,
    pub total_input_tokens: u64,
    pub total_output_tokens: u64,
    pub total_tokens: u64,
    pub token_estimation_note: String,
    pub top_source: Option<String>,
    pub peak_hour: Option<u8>,
    pub daily: Vec<DailyActivity>,
    pub sources: Vec<SourceUsage>,
    pub hourly: Vec<HourBucket>,
    pub weekdays: Vec<WeekdayBucket>,
    pub keywords: Vec<KeywordItem>,
}

pub struct AnalyticsEngine {
    evidence_db: PathBuf,
}

impl AnalyticsEngine {
    pub fn new(evidence_db: impl AsRef<Path>) -> Self {
        Self {
            evidence_db: evidence_db.as_ref().to_path_buf(),
        }
    }

    pub fn compute(&self, range: &str) -> Result<DashboardAnalytics> {
        let mut hourly: Vec<HourBucket> = (0u8..24)
            .map(|h| HourBucket {
                hour: h,
                messages: 0,
                user_messages: 0,
            })
            .collect();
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

        if !self.evidence_db.exists() {
            return Ok(DashboardAnalytics {
                range: range.to_string(),
                total_messages: 0,
                user_messages: 0,
                assistant_messages: 0,
                total_sessions: 0,
                active_days: 0,
                total_input_tokens: 0,
                total_output_tokens: 0,
                total_tokens: 0,
                token_estimation_note: "按文本中英文字符保守估算（本地无模型计费日志时使用）".into(),
                top_source: None,
                peak_hour: None,
                daily: Vec::new(),
                sources: Vec::new(),
                hourly,
                weekdays,
                keywords: Vec::new(),
            });
        }

        let conn = Connection::open_with_flags(
            &self.evidence_db,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )
        .with_context(|| format!("打开证据库失败: {}", self.evidence_db.display()))?;
        conn.busy_timeout(std::time::Duration::from_secs(5))?;

        let now_local = Local::now();
        let cutoff_iso: Option<String> = match range {
            "7d" => Some((now_local - Duration::days(7)).to_rfc3339()),
            "30d" => Some((now_local - Duration::days(30)).to_rfc3339()),
            "90d" => Some((now_local - Duration::days(90)).to_rfc3339()),
            "year" => Some(format!("{}-01-01T00:00:00", now_local.year())),
            _ => None,
        };

        let mut stmt = if cutoff_iso.is_some() {
            conn.prepare(
                "SELECT m.source, m.session_id, m.role, COALESCE(m.event_time, m.message_time, m.imported_at), mv.content
                 FROM messages m
                 JOIN message_versions mv ON mv.evidence_id = m.evidence_id AND mv.version = m.current_version
                 WHERE COALESCE(m.event_time, m.message_time, m.imported_at) >= ?1",
            )?
        } else {
            conn.prepare(
                "SELECT m.source, m.session_id, m.role, COALESCE(m.event_time, m.message_time, m.imported_at), mv.content
                 FROM messages m
                 JOIN message_versions mv ON mv.evidence_id = m.evidence_id AND mv.version = m.current_version",
            )?
        };

        let mut total_messages = 0usize;
        let mut user_messages = 0usize;
        let mut assistant_messages = 0usize;
        let mut all_sessions: HashSet<(String, String)> = HashSet::new();
        let mut total_input_tokens = 0u64;
        let mut total_output_tokens = 0u64;

        // 按天聚合
        struct DayAcc {
            messages: usize,
            user_messages: usize,
            assistant_messages: usize,
            sessions: HashSet<(String, String)>,
            input_tokens: u64,
            output_tokens: u64,
        }
        let mut day_map: HashMap<String, DayAcc> = HashMap::new();

        // 按 AI 来源聚合
        struct SrcAcc {
            messages: usize,
            user_messages: usize,
            sessions: HashSet<String>,
            input_tokens: u64,
            output_tokens: u64,
        }
        let mut src_map: HashMap<String, SrcAcc> = HashMap::new();

        // 关键词计数（仅统计人类 user 发言）
        let mut word_counts: HashMap<String, usize> = HashMap::new();
        let mut keyword_docs_scanned = 0usize;

        let mut process_row = |source: String,
                               session_id: String,
                               role: String,
                               ts_raw: Option<String>,
                               content: String| {
            total_messages += 1;
            let is_user = role == "user";
            if is_user {
                user_messages += 1;
            } else {
                assistant_messages += 1;
            }
            let est_tokens = estimate_tokens(&content);
            if is_user {
                total_input_tokens += est_tokens;
            } else {
                total_output_tokens += est_tokens;
            }
            all_sessions.insert((source.clone(), session_id.clone()));

            let src_acc = src_map.entry(source.clone()).or_insert_with(|| SrcAcc {
                messages: 0,
                user_messages: 0,
                sessions: HashSet::new(),
                input_tokens: 0,
                output_tokens: 0,
            });
            src_acc.messages += 1;
            if is_user {
                src_acc.user_messages += 1;
                src_acc.input_tokens += est_tokens;
            } else {
                src_acc.output_tokens += est_tokens;
            }
            src_acc.sessions.insert(session_id.clone());

            if let Some(local_dt) = ts_raw.as_deref().and_then(parse_to_local) {
                let date_str = local_dt.format("%Y-%m-%d").to_string();
                let day_acc = day_map.entry(date_str).or_insert_with(|| DayAcc {
                    messages: 0,
                    user_messages: 0,
                    assistant_messages: 0,
                    sessions: HashSet::new(),
                    input_tokens: 0,
                    output_tokens: 0,
                });
                day_acc.messages += 1;
                if is_user {
                    day_acc.user_messages += 1;
                    day_acc.input_tokens += est_tokens;
                } else {
                    day_acc.assistant_messages += 1;
                    day_acc.output_tokens += est_tokens;
                }
                day_acc.sessions.insert((source.clone(), session_id.clone()));

                let h = local_dt.hour() as usize;
                if h < 24 {
                    hourly[h].messages += 1;
                    if is_user {
                        hourly[h].user_messages += 1;
                    }
                }
                let wd = local_dt.weekday().num_days_from_monday() as usize;
                if wd < 7 {
                    weekdays[wd].messages += 1;
                    if is_user {
                        weekdays[wd].user_messages += 1;
                    }
                }
            }

            if is_user && keyword_docs_scanned < 8000 {
                let trimmed = content.trim();
                if trimmed.len() >= 6 && !is_auto_noise(trimmed) {
                    keyword_docs_scanned += 1;
                    extract_keywords_into(trimmed, &mut word_counts);
                }
            }
        };

        if let Some(cutoff) = &cutoff_iso {
            let mut rows = stmt.query([cutoff])?;
            while let Some(row) = rows.next()? {
                process_row(
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, Option<String>>(3)?,
                    row.get::<_, Option<String>>(4)?.unwrap_or_default(),
                );
            }
        } else {
            let mut rows = stmt.query([])?;
            while let Some(row) = rows.next()? {
                process_row(
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, Option<String>>(3)?,
                    row.get::<_, Option<String>>(4)?.unwrap_or_default(),
                );
            }
        }

        // 生成有序每日活跃度 + 归一化热力等级 0..=4
        let mut daily_vec: Vec<DailyActivity> = day_map
            .into_iter()
            .map(|(date, acc)| DailyActivity {
                date,
                messages: acc.messages,
                user_messages: acc.user_messages,
                assistant_messages: acc.assistant_messages,
                sessions: acc.sessions.len(),
                input_tokens: acc.input_tokens,
                output_tokens: acc.output_tokens,
                level: 0,
            })
            .collect();
        daily_vec.sort_by(|a, b| a.date.cmp(&b.date));
        let max_day_msgs = daily_vec.iter().map(|d| d.messages).max().unwrap_or(0);
        for d in &mut daily_vec {
            d.level = heat_level(d.messages, max_day_msgs);
        }

        // 来源排行
        let mut sources: Vec<SourceUsage> = src_map
            .into_iter()
            .map(|(source, acc)| {
                let share = if total_messages > 0 {
                    (acc.messages as f64 / total_messages as f64) * 100.0
                } else {
                    0.0
                };
                SourceUsage {
                    label: pretty_source_label(&source).to_string(),
                    source,
                    messages: acc.messages,
                    user_messages: acc.user_messages,
                    sessions: acc.sessions.len(),
                    input_tokens: acc.input_tokens,
                    output_tokens: acc.output_tokens,
                    share_percent: (share * 10.0).round() / 10.0,
                }
            })
            .collect();
        sources.sort_by(|a, b| b.messages.cmp(&a.messages).then_with(|| a.source.cmp(&b.source)));

        let top_source = sources.first().map(|s| s.label.clone());
        let peak_hour = hourly
            .iter()
            .max_by_key(|h| h.messages)
            .filter(|h| h.messages > 0)
            .map(|h| h.hour);

        // 关键词 Top 55
        let mut kw_pairs: Vec<(String, usize)> = word_counts
            .into_iter()
            .filter(|(_, count)| *count >= 2)
            .collect();
        kw_pairs.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| a.0.cmp(&b.0)));
        kw_pairs.truncate(55);
        let max_kw = kw_pairs.first().map(|(_, c)| *c).unwrap_or(1) as f64;
        let keywords: Vec<KeywordItem> = kw_pairs
            .into_iter()
            .map(|(word, count)| KeywordItem {
                word,
                count,
                weight: ((count as f64 / max_kw) * 100.0).round() / 100.0,
            })
            .collect();

        Ok(DashboardAnalytics {
            range: range.to_string(),
            total_messages,
            user_messages,
            assistant_messages,
            total_sessions: all_sessions.len(),
            active_days: daily_vec.len(),
            total_input_tokens,
            total_output_tokens,
            total_tokens: total_input_tokens + total_output_tokens,
            token_estimation_note: "基于消息中英文字符保守估算（输入=用户消息，输出=AI回复）".into(),
            top_source,
            peak_hour,
            daily: daily_vec,
            sources,
            hourly,
            weekdays,
            keywords,
        })
    }
}

pub fn pretty_source_label(source: &str) -> &'static str {
    match source {
        "codex" => "Codex CLI",
        "claude-code" => "Claude Code",
        "antigravity" => "Antigravity",
        "antigravity-cli" => "Antigravity CLI",
        "chatgpt" => "ChatGPT 网页",
        "codebuddy" => "CodeBuddy",
        "workbuddy" => "WorkBuddy",
        "deepseek-harness" => "DeepSeek Harness",
        _ => "其他来源",
    }
}

pub fn estimate_tokens(text: &str) -> u64 {
    if text.is_empty() {
        return 0;
    }
    let mut cjk = 0u64;
    let mut other = 0u64;
    for ch in text.chars() {
        if is_cjk(ch) {
            cjk += 1;
        } else if !ch.is_whitespace() {
            other += 1;
        }
    }
    // 中文约 0.72 token/字，英文/代码非空字符约 0.28 token/字符
    let est = ((cjk as f64) * 0.72 + (other as f64) * 0.28).ceil() as u64;
    est.max(1)
}

fn heat_level(msgs: usize, max_msgs: usize) -> u8 {
    if msgs == 0 || max_msgs == 0 {
        return 0;
    }
    let ratio = msgs as f64 / max_msgs as f64;
    if ratio >= 0.75 {
        4
    } else if ratio >= 0.45 {
        3
    } else if ratio >= 0.20 {
        2
    } else {
        1
    }
}

pub fn parse_to_local(raw: &str) -> Option<DateTime<Local>> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    if let Ok(dt) = DateTime::parse_from_rfc3339(trimmed) {
        return Some(dt.with_timezone(&Local));
    }
    if let Ok(naive) = chrono::NaiveDateTime::parse_from_str(trimmed, "%Y-%m-%d %H:%M:%S") {
        return naive.and_local_timezone(Local).single();
    }
    if let Ok(date) = chrono::NaiveDate::parse_from_str(&trimmed[..trimmed.len().min(10)], "%Y-%m-%d") {
        if let Some(naive) = date.and_hms_opt(12, 0, 0) {
            return naive.and_local_timezone(Local).single();
        }
    }
    None
}

fn is_cjk(ch: char) -> bool {
    ('\u{4E00}'..='\u{9FFF}').contains(&ch)
}

fn is_auto_noise(text: &str) -> bool {
    const PREFIXES: &[&str] = &[
        "<environment_context>",
        "# AGENTS.md",
        "<INSTRUCTIONS>",
        "<permissions instructions>",
        "The following is a <SYSTEM_MESSAGE>",
        "[Message] timestamp=",
        "[cast]",
    ];
    PREFIXES.iter().any(|p| text.starts_with(p))
}

fn extract_keywords_into(text: &str, counts: &mut HashMap<String, usize>) {
    // 截断超长粘贴，避免大段报错日志刷爆词云
    let snippet: String = text.chars().take(400).collect();
    let mut doc_words: HashSet<String> = HashSet::new();

    // 1. 提取英文/技术词（长度 2..=24，至少含字母）
    let mut buf = String::new();
    for ch in snippet.chars() {
        if ch.is_ascii_alphanumeric() || ch == '-' || ch == '_' {
            buf.push(ch);
        } else {
            push_ascii_token(&buf, &mut doc_words);
            buf.clear();
        }
    }
    push_ascii_token(&buf, &mut doc_words);

    // 2. 提取中文连续片段中的 2~3 字词（跳过停用词）
    let mut cjk_run: Vec<char> = Vec::new();
    for ch in snippet.chars() {
        if is_cjk(ch) {
            cjk_run.push(ch);
        } else {
            push_cjk_tokens(&cjk_run, &mut doc_words);
            cjk_run.clear();
        }
    }
    push_cjk_tokens(&cjk_run, &mut doc_words);

    for w in doc_words {
        *counts.entry(w).or_insert(0) += 1;
    }
}

fn push_ascii_token(raw: &str, out: &mut HashSet<String>) {
    let trimmed = raw.trim_matches(|c| c == '-' || c == '_');
    if trimmed.len() < 2 || trimmed.len() > 24 {
        return;
    }
    if !trimmed.chars().any(|c| c.is_ascii_alphabetic()) {
        return;
    }
    let lower = trimmed.to_ascii_lowercase();
    if is_stopword_en(&lower) {
        return;
    }
    // 规范化常见专有名词展示大小写
    let display = match lower.as_str() {
        "rust" => "Rust".to_string(),
        "python" => "Python".to_string(),
        "tauri" => "Tauri".to_string(),
        "sqlite" => "SQLite".to_string(),
        "obsidian" => "Obsidian".to_string(),
        "continuum" => "Continuum".to_string(),
        "hindsight" => "Hindsight".to_string(),
        "codex" => "Codex".to_string(),
        "claude" => "Claude".to_string(),
        "gemini" => "Gemini".to_string(),
        "chatgpt" => "ChatGPT".to_string(),
        "deepseek" => "DeepSeek".to_string(),
        "github" => "GitHub".to_string(),
        "mcp" => "MCP".to_string(),
        "llm" => "LLM".to_string(),
        "ai" => "AI".to_string(),
        "git" => "Git".to_string(),
        "kimi" => "Kimi".to_string(),
        "minimax" => "MiniMax".to_string(),
        "codebuddy" => "CodeBuddy".to_string(),
        "workbuddy" => "WorkBuddy".to_string(),
        "antigravity" => "Antigravity".to_string(),
        "agentcast" => "AgentCast".to_string(),
        "windows" => "Windows".to_string(),
        "docker" => "Docker".to_string(),
        "latex" => "LaTeX".to_string(),
        "markdown" => "Markdown".to_string(),
        "typescript" => "TypeScript".to_string(),
        "json" => "JSON".to_string(),
        _ => lower,
    };
    out.insert(display);
}

fn push_cjk_tokens(run: &[char], out: &mut HashSet<String>) {
    if run.len() < 2 {
        return;
    }
    // 优先抽取 2 字词，避免把长句切出过多重叠碎片
    for win in run.windows(2) {
        let s: String = win.iter().collect();
        if !is_stopword_zh(&s) {
            out.insert(s);
        }
    }
}

fn is_stopword_en(w: &str) -> bool {
    matches!(
        w,
        "the" | "and" | "for" | "that" | "this" | "with" | "from" | "are" | "was" | "were"
            | "have" | "has" | "had" | "not" | "but" | "you" | "your" | "can" | "will" | "just"
            | "use" | "using" | "into" | "out" | "all" | "any" | "one" | "two" | "new" | "now"
            | "get" | "set" | "run" | "add" | "fix" | "src" | "com" | "http" | "https" | "www"
            | "true" | "false" | "null" | "none" | "file" | "path" | "line" | "code" | "test"
            | "user" | "users" | "app" | "data" | "item" | "type" | "name" | "text" | "md"
            | "py" | "ts" | "rs" | "js" | "exe" | "db" | "ctm" | "ok" | "id" | "to" | "in"
            | "of" | "on" | "is" | "it" | "as" | "at" | "be" | "by" | "or" | "an" | "if" | "do"
            | "no" | "so" | "up" | "my" | "me" | "we" | "he" | "she" | "they"
    )
}

fn is_stopword_zh(w: &str) -> bool {
    // 常见中文虚词、口语连接词与高频指令碎片
    matches!(
        w,
        "一个" | "这个" | "那个" | "什么" | "怎么" | "可以" | "没有" | "不是" | "就是" | "还是"
            | "如果" | "因为" | "所以" | "但是" | "然后" | "现在" | "已经" | "需要" | "应该"
            | "或者" | "而且" | "一下" | "一些" | "这样" | "那样" | "这里" | "那里" | "自己"
            | "我们" | "你们" | "他们" | "帮我" | "给我" | "看看" | "知道" | "觉得" | "可能"
            | "比如" | "其实" | "直接" | "先看" | "不要" | "不能" | "不会" | "还有" | "以及"
            | "通过" | "使用" | "进行" | "完成" | "开始" | "继续" | "目前" | "之后" | "之前"
            | "时候" | "问题" | "地方" | "东西" | "的话" | "怎么" | "为什么" | "可以" | "是否"
            | "一样" | "一起" | "一下" | "有点" | "比较" | "非常" | "特别" | "完全" | "全部"
            | "所有" | "每个" | "其他" | "另外" | "不过" | "只要" | "只有" | "只是" | "一直"
            | "里面" | "上面" | "下面" | "这边" | "那边" | "今天" | "明天" | "昨天" | "刚才"
            | "马上" | "立刻" | "顺手" | "一下" | "请问" | "谢谢" | "好的" | "好的" | "可以"
            | "我的" | "你的" | "他的" | "它的" | "是的" | "好的" | "对的" | "错的" | "真的"
            | "确实" | "应该" | "可能" | "大概" | "左右" | "出来" | "进去" | "起来" | "下来"
            | "过来" | "过去" | "回来" | "回去" | "看看" | "试试" | "改下" | "写个" | "做个"
            | "把这" | "要把" | "我想" | "我要" | "我就" | "我在" | "你是" | "你在" | "你先"
            | "给我" | "让我" | "告诉" | "说明" | "显示" | "支持" | "包含" | "提供" | "避免"
    )
}
