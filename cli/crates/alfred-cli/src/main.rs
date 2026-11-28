use std::cell::Cell;
use std::collections::HashMap;
use std::env;
use std::io::{self, Stdout};
use std::path::{Path, PathBuf};
use std::time::Duration;

use alfred_core::{Message, Role};
use alfred_tools::config::Config;
use anyhow::Result;
use base64::Engine as _;
use crossterm::event::{
    self, DisableBracketedPaste, EnableBracketedPaste, Event, KeyCode, KeyEventKind, KeyModifiers,
};
use crossterm::terminal::{
    disable_raw_mode, enable_raw_mode, EnterAlternateScreen, LeaveAlternateScreen,
};
use crossterm::{execute, terminal};
use ratatui::backend::CrosstermBackend;
use ratatui::layout::{Constraint, Direction, Layout};
use ratatui::style::Style;
use ratatui::text::{Line, Span, Text};
use ratatui::widgets::{Block, Borders, Paragraph, Wrap};
use ratatui::Terminal;
use tokio::sync::mpsc;
use tokio::time;
use tokio_util::sync::CancellationToken;

mod acp;
mod clarification;
mod history;
mod markdown;
mod mcp_bridge;
mod memory;
mod openrouter;
mod store_file;
mod tui;

use tui::{ONEDARK_BG, ONEDARK_BLUE, ONEDARK_FG, ONEDARK_GREEN, ONEDARK_RED};

const DEFAULT_SYSTEM_PROMPT: &str = include_str!("../../../prompts/SOUL.md");
const MAX_TOOL_DISPLAY_CHARS: usize = 1_200;

#[derive(Debug)]
enum AppEvent {
    Input(Event),
    Question {
        run_id: u64,
        question: clarification::Question,
    },
    Tick,
    AgentChunk {
        run_id: u64,
        content: String,
    },
    ToolStart {
        run_id: u64,
        name: String,
        input: serde_json::Value,
    },
    ToolEnd {
        run_id: u64,
        name: String,
        result: String,
        is_error: bool,
    },
    AgentError {
        run_id: u64,
        message: String,
    },
    AgentDone {
        run_id: u64,
        revision: Option<String>,
    },
}

enum AppMode {
    Setup,
    Chat,
}

struct ActiveRun {
    id: u64,
    token: CancellationToken,
    cancelling: bool,
}

struct App {
    messages: Vec<Message>,
    input: String,
    streaming_idx: Option<usize>,
    scroll: u16,
    max_scroll: Cell<u16>,
    follow: bool,
    mode: AppMode,
    config: Config,
    active_run: Option<ActiveRun>,
    next_run_id: u64,
    session_id: String,
    selected_revision: Option<String>,
    session_title: Option<String>,
    workspace_id: String,
    skills: Vec<cersei::tools::skills::SkillMeta>,
    project_root: PathBuf,
    history: Vec<String>,
    history_pos: Option<usize>,
    draft: String,
    images: Vec<acp::AcpImage>,
    questions: Option<std::sync::Arc<clarification::Clarifications>>,
    pending_question: Option<clarification::Question>,
}

impl App {
    async fn new() -> Result<Self> {
        let config = Config::load().await.unwrap_or_default();
        // Check both config and environment variable
        let mode = if config.openrouter_api_key.is_some() || env::var("OPENROUTER_API_KEY").is_ok()
        {
            AppMode::Chat
        } else {
            AppMode::Setup
        };

        let system_prompt = alfred_tools::config::load_system_prompt()
            .await
            .unwrap_or_else(|| DEFAULT_SYSTEM_PROMPT.to_string());

        let mut messages = Vec::new();
        if matches!(mode, AppMode::Chat) {
            messages.push(Message::new(Role::System, system_prompt));
        }

        let project_root = env::current_dir().unwrap_or_default();
        let skills = discover_skills(&project_root);

        Ok(Self {
            messages,
            input: String::new(),
            streaming_idx: None,
            scroll: 0,
            max_scroll: Cell::new(0),
            follow: true,
            mode,
            config,
            active_run: None,
            next_run_id: 1,
            session_id: history::unique_session_id(&history::sessions_dir())?,
            selected_revision: None,
            session_title: None,
            workspace_id: "general".into(),
            skills,
            project_root,
            history: Vec::new(),
            history_pos: None,
            draft: String::new(),
            images: Vec::new(),
            questions: None,
            pending_question: None,
        })
    }

    fn is_running(&self) -> bool {
        self.active_run.is_some()
    }

    fn mode_is_chat(&self) -> bool {
        matches!(&self.mode, AppMode::Chat)
    }

    fn start_run(&mut self) -> (u64, CancellationToken) {
        let id = self.next_run_id;
        self.next_run_id += 1;
        let token = CancellationToken::new();
        self.active_run = Some(ActiveRun {
            id,
            token: token.clone(),
            cancelling: false,
        });
        (id, token)
    }

    /// Request cancellation but keep the run active until the agent has actually
    /// yielded. Cersei checks the token between turns, not inside a running tool.
    fn request_cancel(&mut self) -> bool {
        match self.active_run.as_mut() {
            Some(run) => {
                if !run.cancelling {
                    run.cancelling = true;
                    run.token.cancel();
                }
                true
            }
            None => false,
        }
    }

    fn is_cancelling(&self) -> bool {
        self.active_run.as_ref().is_some_and(|run| run.cancelling)
    }

    fn run_status(&self) -> tui::RunStatus {
        match self.active_run.as_ref() {
            Some(run) if run.cancelling => tui::RunStatus::Cancelling,
            Some(_) => tui::RunStatus::Running,
            None => tui::RunStatus::Idle,
        }
    }

    fn event_is_current(&self, run_id: u64) -> bool {
        self.active_run.as_ref().is_some_and(|run| run.id == run_id)
    }

    fn finish_run(&mut self, run_id: u64) {
        if self.event_is_current(run_id) {
            let cancelled = self.active_run.as_ref().is_some_and(|run| run.cancelling);
            self.active_run = None;
            self.questions = None;
            self.pending_question = None;
            self.streaming_idx = None;
            if cancelled {
                self.push_notice("Run cancelled.");
            }
        }
    }

    fn push_user(&mut self, content: String) {
        self.history.push(content.clone());
        self.history_pos = None;
        self.draft.clear();
        self.follow = true;
        self.messages.push(Message::new(Role::User, content));
    }

    fn push_notice(&mut self, content: impl Into<String>) {
        self.follow = true;
        self.messages
            .push(Message::new(Role::Assistant, content.into()));
    }

    fn push_history_tools(&mut self, events: &serde_json::Value) {
        for event in events.as_array().into_iter().flatten() {
            let name = event["name"].as_str().unwrap_or("Tool");
            match event["type"].as_str() {
                Some("tool_request") => self.push_tool_start(name, &event["arguments"]),
                Some("tool_result") => self.push_tool_end(
                    name,
                    event["output"].as_str().unwrap_or(""),
                    event["is_error"] == true,
                ),
                _ => {}
            }
        }
    }

    fn push_tool_start(&mut self, name: &str, input: &serde_json::Value) {
        self.streaming_idx = None;
        self.follow = true;
        let args = serde_json::to_string_pretty(input).unwrap_or_else(|_| input.to_string());
        self.messages.push(Message::new(
            Role::Tool,
            format!(
                "🔧 {name}\n{}",
                truncate_chars(&args, MAX_TOOL_DISPLAY_CHARS)
            ),
        ));
    }

    fn push_tool_end(&mut self, name: &str, result: &str, is_error: bool) {
        self.streaming_idx = None;
        self.follow = true;
        let marker = if is_error { "❌" } else { "✅" };
        self.messages.push(Message::new(
            Role::Tool,
            format!(
                "{marker} {name}\n{}",
                truncate_chars(result, MAX_TOOL_DISPLAY_CHARS)
            ),
        ));
    }

    fn append_assistant_chunk(&mut self, chunk: String) {
        self.follow = true;
        let idx = match self.streaming_idx {
            Some(idx) => idx,
            None => {
                self.messages
                    .push(Message::new(Role::Assistant, String::new()));
                let idx = self.messages.len() - 1;
                self.streaming_idx = Some(idx);
                idx
            }
        };

        if let Some(message) = self.messages.get_mut(idx) {
            message.content.push_str(&chunk);
        }
    }

    fn slash_suggestions(&self) -> Vec<String> {
        slash_suggestions(&self.input, &self.skills)
    }

    fn clear_conversation(&mut self) -> bool {
        self.clear_conversation_in(&history::sessions_dir())
    }

    fn reset_conversation(&mut self) {
        self.images.clear();
        self.messages
            .retain(|message| matches!(message.role, Role::System));
        self.streaming_idx = None;
        self.scroll = 0;
        self.follow = true;
        self.history.clear();
        self.history_pos = None;
        self.draft.clear();
        self.pending_question = None;
        self.session_title = None;
        self.selected_revision = None;
    }

    fn clear_conversation_in(&mut self, root: &Path) -> bool {
        match history::unique_session_id(root) {
            Ok(id) => {
                self.reset_conversation();
                self.session_id = id;
                true
            }
            Err(error) => {
                self.push_notice(format!("Could not reserve a new conversation: {error}"));
                false
            }
        }
    }

    fn recall_previous(&mut self) {
        if self.history.is_empty() {
            return;
        }
        let index = match self.history_pos {
            Some(index) => index.saturating_sub(1),
            None => {
                self.draft = self.input.clone();
                self.history.len() - 1
            }
        };
        self.history_pos = Some(index);
        self.input = self.history[index].clone();
    }

    fn recall_next(&mut self) {
        let Some(index) = self.history_pos else {
            return;
        };
        if index + 1 < self.history.len() {
            self.history_pos = Some(index + 1);
            self.input = self.history[index + 1].clone();
        } else {
            self.history_pos = None;
            self.input = self.draft.clone();
        }
    }

    fn delete_word(&mut self) {
        while self.input.ends_with(' ') {
            self.input.pop();
        }
        while let Some(ch) = self.input.chars().last() {
            if ch.is_whitespace() {
                break;
            }
            self.input.pop();
        }
    }
}

fn tool_result_text(content: &cersei::types::ToolResultContent) -> String {
    match content {
        cersei::types::ToolResultContent::Text(text) => text.clone(),
        cersei::types::ToolResultContent::Blocks(blocks) => blocks
            .iter()
            .filter_map(|block| match block {
                cersei::types::ContentBlock::Text { text } => Some(text.clone()),
                cersei::types::ContentBlock::Image { .. } => Some("[image]".to_string()),
                _ => None,
            })
            .collect::<Vec<_>>()
            .join("\n"),
    }
}

fn display_messages_from_transcript(
    messages: &[cersei::types::Message],
) -> (Vec<Message>, Vec<String>) {
    let mut display = Vec::new();
    let mut user_history = Vec::new();
    let mut tool_names: HashMap<String, String> = HashMap::new();

    for message in messages {
        if matches!(message.role, cersei::types::Role::System) {
            continue;
        }
        let base_role = match message.role {
            cersei::types::Role::User => Role::User,
            cersei::types::Role::Assistant => Role::Assistant,
            cersei::types::Role::System => continue,
        };
        let mut user_text_parts = Vec::new();
        let mut user_image_count = 0usize;

        for block in message.content_blocks() {
            match block {
                cersei::types::ContentBlock::Text { text } => {
                    if text.is_empty() {
                        continue;
                    }
                    if matches!(base_role, Role::User) {
                        user_text_parts.push(text);
                    } else {
                        display.push(Message::new(Role::Assistant, text));
                    }
                }
                cersei::types::ContentBlock::Image { .. } => {
                    if matches!(base_role, Role::User) {
                        user_image_count += 1;
                    } else {
                        display.push(Message::new(Role::Assistant, "[image]".to_string()));
                    }
                }
                cersei::types::ContentBlock::ToolUse { id, name, input } => {
                    tool_names.insert(id, name.clone());
                    let args =
                        serde_json::to_string_pretty(&input).unwrap_or_else(|_| input.to_string());
                    display.push(Message::new(
                        Role::Tool,
                        format!(
                            "🔧 {name}\n{}",
                            truncate_chars(&args, MAX_TOOL_DISPLAY_CHARS)
                        ),
                    ));
                }
                cersei::types::ContentBlock::ToolResult {
                    tool_use_id,
                    content,
                    is_error,
                } => {
                    let name = tool_names
                        .get(&tool_use_id)
                        .map(String::as_str)
                        .unwrap_or("tool");
                    let output = tool_result_text(&content);
                    let marker = if is_error.unwrap_or(false) {
                        "❌"
                    } else {
                        "✅"
                    };
                    display.push(Message::new(
                        Role::Tool,
                        format!(
                            "{marker} {name}\n{}",
                            truncate_chars(&output, MAX_TOOL_DISPLAY_CHARS)
                        ),
                    ));
                }
                cersei::types::ContentBlock::Thinking { thinking, .. } => {
                    if !thinking.trim().is_empty() {
                        display.push(Message::new(
                            Role::Assistant,
                            format!(
                                "💭 Thinking\n{}",
                                truncate_chars(&thinking, MAX_TOOL_DISPLAY_CHARS)
                            ),
                        ));
                    }
                }
                cersei::types::ContentBlock::RedactedThinking { .. }
                | cersei::types::ContentBlock::Document { .. }
                | cersei::types::ContentBlock::Opaque => {}
            }
        }

        if matches!(base_role, Role::User) && (!user_text_parts.is_empty() || user_image_count > 0)
        {
            let joined = user_text_parts.join("\n");
            if !joined.trim().is_empty() {
                user_history.push(joined.clone());
            }
            let visible = match (joined.is_empty(), user_image_count) {
                (false, 0) => joined,
                (false, count) => format!("{joined}\n[{count} image attachment(s)]"),
                (true, count) => format!("[{count} image attachment(s)]"),
            };
            display.push(Message::new(Role::User, visible));
        }
    }

    (display, user_history)
}

fn truncate_chars(value: &str, limit: usize) -> String {
    if value.chars().count() <= limit {
        return value.to_string();
    }
    let suffix = "\n… (truncated)";
    let keep = limit.saturating_sub(suffix.chars().count());
    let mut truncated: String = value.chars().take(keep).collect();
    truncated.push_str(suffix);
    truncated
}

fn skill_extra_paths(root: &Path) -> Vec<PathBuf> {
    vec![root.join("skills")]
}

fn discover_skills(root: &Path) -> Vec<cersei::tools::skills::SkillMeta> {
    cersei::tools::skills::discovery::discover_all(Some(root), &skill_extra_paths(root))
}

const BUILTIN_COMMANDS: &[(&str, &str)] = &[
    ("attach", "Attach an image: /attach <local-path>"),
    ("detach", "Remove pending image attachments"),
    ("workspaces", "List shared workspaces"),
    ("workspace", "Switch workspace: /workspace <id>"),
    ("workspace-new", "Create: /workspace-new <name>"),
    ("workspace-rename", "Rename the selected workspace"),
    ("workspace-delete", "Delete an empty workspace"),
    ("chats", "Browse saved conversations"),
    ("resume", "Resume a saved conversation by ID"),
    ("fork", "Fork the current model context"),
    ("rename", "Rename this conversation"),
    ("delete", "Hide this conversation (recoverable)"),
    ("restore", "Restore a deleted conversation by ID"),
    ("trace", "Inspect exact model/tool payloads"),
    ("skills", "List available skills"),
    ("help", "Show commands and keyboard shortcuts"),
    ("new", "Start a fresh conversation"),
    ("quit", "Exit Alfred"),
];

fn builtin_description(name: &str) -> Option<&'static str> {
    BUILTIN_COMMANDS
        .iter()
        .find(|(command, _)| *command == name)
        .map(|(_, description)| *description)
}

fn find_skill<'a>(
    name: &str,
    skills: &'a [cersei::tools::skills::SkillMeta],
) -> Option<&'a cersei::tools::skills::SkillMeta> {
    let lower = name.to_lowercase();
    skills.iter().find(|skill| {
        skill.name.to_lowercase() == lower
            || skill
                .aliases
                .iter()
                .any(|alias| alias.to_lowercase() == lower)
    })
}

fn slash_suggestions(input: &str, skills: &[cersei::tools::skills::SkillMeta]) -> Vec<String> {
    if !input.starts_with('/') || input.contains(char::is_whitespace) {
        return Vec::new();
    }

    let prefix = input.trim_start_matches('/').to_lowercase();
    let mut suggestions = Vec::new();

    for (name, description) in BUILTIN_COMMANDS {
        if name.starts_with(&prefix) {
            suggestions.push(format!("/{name} — {description}"));
        }
    }
    for skill in skills {
        if skill.name.to_lowercase().starts_with(&prefix) {
            suggestions.push(format!("/{} — {}", skill.name, skill.description));
        }
    }

    suggestions
}

fn complete_slash_input(
    input: &str,
    skills: &[cersei::tools::skills::SkillMeta],
) -> Option<String> {
    if !input.starts_with('/') || input.contains(char::is_whitespace) {
        return None;
    }

    let prefix = input.trim_start_matches('/').to_lowercase();
    let mut names: Vec<String> = BUILTIN_COMMANDS
        .iter()
        .filter(|(name, _)| name.starts_with(&prefix))
        .map(|(name, _)| name.to_string())
        .collect();
    names.extend(
        skills
            .iter()
            .filter(|skill| skill.name.to_lowercase().starts_with(&prefix))
            .map(|skill| skill.name.clone()),
    );

    if names.is_empty() {
        return None;
    }

    let replacement = if names.len() == 1 {
        format!("/{} ", names[0])
    } else {
        let common = longest_common_prefix(&names);
        if common.len() <= prefix.len() {
            return None;
        }
        format!("/{common}")
    };

    (replacement != input).then_some(replacement)
}

fn longest_common_prefix(values: &[String]) -> String {
    let Some(first) = values.first() else {
        return String::new();
    };
    let mut prefix = first.clone();
    for value in &values[1..] {
        while !value.starts_with(&prefix) {
            if prefix.pop().is_none() {
                return prefix;
            }
        }
    }
    prefix
}

fn skill_command_prompt(name: &str, args: &str, root: &Path) -> Option<String> {
    let loaded =
        cersei::tools::skills::discovery::load_skill(name, Some(root), &skill_extra_paths(root))?;
    Some(loaded.expand(Some(args).filter(|value| !value.is_empty())))
}

fn help_text() -> String {
    let lines = vec![
        "Commands".to_string(),
        "  /skills              list available skills".to_string(),
        "  /<skill> [args]      run a skill by name (Tab completes)".to_string(),
        "  /chats [deleted|--all] browse saved (or deleted) conversations".to_string(),
        "  /resume <id> [--cwd <dir>]  reopen a saved conversation".to_string(),
        "  /fork                inherit exact model context in a new chat".to_string(),
        "  /rename <title>      rename the current conversation".to_string(),
        "  /delete [id]         hide this (or another) chat; /restore <id> recovers it".to_string(),
        "  /trace [id]          inspect full model/tool payloads".to_string(),
        "  /new                 start a fresh conversation".to_string(),
        "  /help                show this help".to_string(),
        "  /quit                exit Alfred".to_string(),
        String::new(),
        "Keys".to_string(),
        "  Enter                send".to_string(),
        "  Alt+Enter            insert a newline (Shift+Enter on supported terminals)".to_string(),
        "  Paste                preserves multiline text without submitting".to_string(),
        "  Tab                  complete a slash command".to_string(),
        "  Up / Down            recall previous prompts".to_string(),
        "  PgUp / PgDn          scroll the transcript".to_string(),
        "  Esc                  cancel the current run".to_string(),
        "  Ctrl+C               clear input, cancel, or exit".to_string(),
        "  Ctrl+U               clear the input line".to_string(),
    ];
    lines.join("\n")
}

fn list_skills(skills: &[cersei::tools::skills::SkillMeta]) -> String {
    let discovered = cersei::tools::skills::discovery::format_skill_list(skills);
    format!("{discovered}\n\nRun one with /<skill> [args]. Bundled skills are always available.")
}

fn send_prompt(app: &mut App, visible: String, prompt: String, tx: &mpsc::Sender<AppEvent>) {
    let api_key = env::var("OPENROUTER_API_KEY")
        .ok()
        .or(app.config.openrouter_api_key.clone());

    let Some(key) = api_key else {
        app.input.clear();
        app.push_notice(
            "No OpenRouter API key found. Set OPENROUTER_API_KEY or restart Alfred to configure it.",
        );
        return;
    };

    let system_prompt = app
        .messages
        .iter()
        .find(|message| matches!(message.role, Role::System))
        .map(|message| message.content.clone())
        .unwrap_or_else(|| DEFAULT_SYSTEM_PROMPT.to_string());

    let root = history::sessions_dir();
    let prepared = history::lock(&root, &app.session_id).and_then(|lock| {
        let selected = match &app.selected_revision {
            Some(selected) => selected.clone(),
            None => history::empty_revision()?,
        };
        history::check_revision(&root, &app.session_id, &selected)?;
        let directory = history::prepare_turn(
            &root, &history::runtime_sessions_dir(), &app.session_id, &app.workspace_id,
            None, &app.project_root,
        )?;
        if dunce::canonicalize(std::env::current_dir()?)? != directory {
            anyhow::bail!("This conversation uses {}. Relaunch the terminal interface from that directory to continue.", directory.display());
        }
        Ok((lock, directory, selected))
    });
    let (run_lock, working_dir, selected_revision) = match prepared {
        Ok(prepared) => prepared,
        Err(error) => {
            app.push_notice(format!("Could not continue conversation: {error}"));
            return;
        }
    };
    app.selected_revision = Some(selected_revision);
    app.input.clear();
    let images = std::mem::take(&mut app.images);
    let visible = if images.is_empty() {
        visible
    } else {
        format!("{visible}\n[{} image attachment(s)]", images.len())
    };
    app.push_user(visible);

    let (run_id, token) = app.start_run();
    let sender = tx.clone();
    let questions = clarification::Clarifications::new(move |question| {
        let _ = sender.try_send(AppEvent::Question { run_id, question });
    });
    app.questions = Some(questions.clone());
    spawn_agent(AgentRun {
        run_lock,
        working_dir,
        system_prompt,
        session_id: app.session_id.clone(),
        workspace_id: app.workspace_id.clone(),
        images,
        questions,
        prompt,
        tx: tx.clone(),
        api_key: key,
        run_id,
        cancel_token: token,
    });
}

/// Handle Enter in chat mode. Returns `Some(quit)` when the input was consumed,
/// or `None` when the input should be handled as a normal prompt.
fn handle_chat_submit(app: &mut App, content: &str, tx: &mpsc::Sender<AppEvent>) -> Option<bool> {
    app.skills = discover_skills(&app.project_root);
    if !content.starts_with('/') {
        send_prompt(app, content.to_string(), content.to_string(), tx);
        return Some(false);
    }

    let command = content.trim_start_matches('/');
    let (name, args) = command
        .split_once(char::is_whitespace)
        .unwrap_or((command, ""));
    let args = args.trim();

    match name.to_lowercase().as_str() {
        "attach" => {
            match load_image(Path::new(args.trim_matches('"'))) {
                Ok(image) => {
                    app.images.push(image);
                    app.push_notice(format!("Image attached ({} pending).", app.images.len()));
                }
                Err(error) => app.push_notice(format!("Attachment failed: {error}")),
            }
            app.input.clear();
            Some(false)
        }
        "detach" => {
            app.images.clear();
            app.input.clear();
            app.push_notice("Attachments cleared.");
            Some(false)
        }
        "" => {
            app.push_notice(format!("{}\n\n{}", list_skills(&app.skills), help_text()));
            app.input.clear();
            Some(false)
        }
        "skills" => {
            app.push_notice(list_skills(&app.skills));
            app.input.clear();
            Some(false)
        }
        "help" => {
            app.push_notice(help_text());
            app.input.clear();
            Some(false)
        }
        "new" => {
            if app.clear_conversation() {
                app.push_notice("New conversation.");
            }
            app.input.clear();
            Some(false)
        }
        "quit" | "exit" => Some(true),
        _ => {
            if let Some(description) = builtin_description(name) {
                app.push_notice(format!("/{name} — {description}"));
                app.input.clear();
                return Some(false);
            }

            let Some(skill) = find_skill(name, &app.skills) else {
                app.push_notice(format!(
                    "Unknown command /{name}. Run /skills to browse available skills."
                ));
                app.input.clear();
                return Some(false);
            };

            let skill_name = skill.name.clone();
            if let Some(prompt) = skill_command_prompt(&skill_name, args, &app.project_root) {
                send_prompt(app, content.to_string(), prompt, tx);
            } else {
                app.push_notice(format!("Could not load skill /{skill_name}."));
                app.input.clear();
            }
            Some(false)
        }
    }
}

fn load_image(path: &Path) -> Result<acp::AcpImage> {
    let media_type = match path
        .extension()
        .and_then(|ext| ext.to_str())
        .unwrap_or("")
        .to_lowercase()
        .as_str()
    {
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "webp" => "image/webp",
        "gif" => "image/gif",
        _ => anyhow::bail!("Use PNG, JPEG, WebP, or GIF"),
    };
    let metadata = std::fs::metadata(path)?;
    if !metadata.is_file() || metadata.len() == 0 || metadata.len() > 20 * 1024 * 1024 {
        anyhow::bail!("Image must be a non-empty file of at most 20 MiB");
    }
    let data = std::fs::read(path)?;
    let valid = match media_type {
        "image/png" => data.starts_with(b"\x89PNG\r\n\x1a\n"),
        "image/jpeg" => data.starts_with(&[0xff, 0xd8, 0xff]),
        "image/gif" => data.starts_with(b"GIF87a") || data.starts_with(b"GIF89a"),
        "image/webp" => data.starts_with(b"RIFF") && data.get(8..12) == Some(b"WEBP"),
        _ => false,
    };
    if !valid {
        anyhow::bail!("Image content does not match its file extension");
    }
    Ok(acp::AcpImage {
        media_type: media_type.into(),
        data: base64::engine::general_purpose::STANDARD.encode(data),
    })
}

async fn handle_history_submit(app: &mut App, content: &str) -> bool {
    handle_history_submit_in(app, content, &history::sessions_dir()).await
}

async fn handle_history_submit_in(app: &mut App, content: &str, root: &Path) -> bool {
    let (name, args) = content
        .split_once(char::is_whitespace)
        .unwrap_or((content, ""));
    let name = name.trim_start_matches('/');
    let trimmed_args = args.trim();
    if content.starts_with('/')
        && matches!(
            name,
            "workspaces" | "workspace" | "workspace-new" | "workspace-rename" | "workspace-delete"
        )
    {
        let result = history::import_runtime_catalog(root).and_then(|()| match name {
            "workspace-new" => history::workspace_command(
                root,
                &[
                    "create".into(),
                    uuid::Uuid::new_v4().to_string(),
                    trimmed_args.into(),
                ],
            ),
            "workspace-rename" => history::workspace_command(
                root,
                &[
                    "rename".into(),
                    app.workspace_id.clone(),
                    trimmed_args.into(),
                ],
            ),
            "workspace-delete" => {
                history::workspace_command(root, &["delete".into(), app.workspace_id.clone()])
            }
            _ => history::workspace_command(root, &["list".into()]),
        });
        match result {
            Ok(catalog) => {
                if name == "workspace" {
                    if trimmed_args.is_empty() || catalog.get(trimmed_args).is_none() {
                        app.push_notice("Workspace not found; selection preserved.");
                    } else if app.clear_conversation_in(root) {
                        app.workspace_id = trimmed_args.into();
                        let ws_name = catalog[trimmed_args]["name"]
                            .as_str()
                            .unwrap_or(trimmed_args);
                        app.push_notice(format!("Workspace: {ws_name}"));
                    }
                } else {
                    if name == "workspace-delete" {
                        app.clear_conversation_in(root);
                        app.workspace_id = "general".into();
                    }
                    app.push_notice(format!(
                        "Workspaces\n{}",
                        serde_json::to_string_pretty(&catalog).unwrap()
                    ));
                }
            }
            Err(error) => app.push_notice(format!("Workspace operation failed: {error}")),
        }
        app.input.clear();
        return true;
    }
    if !content.starts_with('/')
        || !matches!(
            name,
            "chats" | "resume" | "fork" | "rename" | "delete" | "restore" | "trace"
        )
    {
        return false;
    }
    if name == "resume" && trimmed_args.is_empty() {
        app.push_notice(
            "Usage: /resume <id> [--cwd <dir>] (use /chats to list saved conversations). Previous selection preserved.",
        );
        app.input.clear();
        return true;
    }
    if name == "restore" && trimmed_args.is_empty() {
        app.push_notice(
            "Usage: /restore <id> (use /chats deleted to list hidden conversations). Previous selection preserved.",
        );
        app.input.clear();
        return true;
    }
    let delete_target = if name == "delete" && !trimmed_args.is_empty() {
        trimmed_args.to_string()
    } else {
        app.session_id.clone()
    };
    let (resume_id, resume_directory) = if name == "resume" {
        trimmed_args
            .split_once(" --cwd ")
            .map_or((trimmed_args, None), |(id, directory)| {
                (id.trim(), Some(Path::new(directory.trim())))
            })
    } else {
        (trimmed_args, None)
    };
    let mut arguments = match name {
        "chats" => {
            let mut list_args = vec!["list".into()];
            match trimmed_args {
                "--all" | "all" => list_args.push("--all".into()),
                "--deleted" | "deleted" => list_args.push("--deleted".into()),
                _ => {}
            }
            list_args
        }
        "resume" | "trace" => vec!["show".into(), resume_id.to_string()],
        "restore" => vec!["restore".into(), trimmed_args.to_string()],
        "rename" => vec![
            "rename".into(),
            app.session_id.clone(),
            trimmed_args.to_string(),
        ],
        "delete" => vec!["delete".into(), delete_target.clone()],
        _ => vec![name.into(), app.session_id.clone()],
    };
    if name == "trace" && trimmed_args.is_empty() {
        arguments[1] = app.session_id.clone();
    }
    arguments.extend(["--workspace".into(), app.workspace_id.clone()]);
    if name == "fork" {
        if let Some(revision) = &app.selected_revision {
            arguments.extend(["--revision".into(), revision.clone()]);
        }
    }
    let result = history::command(root, &arguments).await;
    match result {
        Ok(value) => {
            if name == "resume" || name == "fork" {
                let id = value["id"].as_str().unwrap_or("").to_string();
                let loaded = if name == "resume" {
                    Ok(value)
                } else {
                    history::command(
                        root,
                        &[
                            "show".into(),
                            id.clone(),
                            "--workspace".into(),
                            app.workspace_id.clone(),
                        ],
                    )
                    .await
                };
                match loaded.and_then(|data| {
                    let title = data["title"].as_str().map(str::to_string);
                    let messages = serde_json::from_value::<Vec<cersei::types::Message>>(
                        data["messages"].clone(),
                    )?;
                    let saved = data["working_dir"].as_str().map(Path::new);
                    let unavailable = saved.is_some_and(|path| {
                        !dunce::canonicalize(path).is_ok_and(|actual| actual == path && actual.is_dir())
                    });
                    if name == "resume" && data["legacy"] != true && !unavailable {
                        let launch_dir = dunce::canonicalize(&app.project_root)?;
                        let explicit = resume_directory
                            .map(|path| {
                                if path.as_os_str().is_empty() {
                                    anyhow::bail!("Specify a directory after --cwd");
                                }
                                dunce::canonicalize(launch_dir.join(path)).map_err(Into::into)
                            })
                            .transpose()?;
                        if explicit.as_ref().is_some_and(|path| path != &launch_dir) {
                            anyhow::bail!("Relaunch Alfred from the selected directory before resuming");
                        }
                        if let Some(saved) = saved {
                            if saved != launch_dir {
                                anyhow::bail!("Relaunch Alfred from {} before resuming", saved.display());
                            }
                        } else if explicit.is_none() {
                            anyhow::bail!("This chat has no saved tool directory. Use /resume {id} --cwd . to bind the current directory");
                        }
                        let _lock = history::lock(root, &id)?;
                        history::prepare_turn(
                            root, &history::runtime_sessions_dir(), &id, &app.workspace_id,
                            explicit.as_deref(), &launch_dir,
                        )?;
                    }
                    let warning = if unavailable {
                        Some("Saved working directory is unavailable. Conversation opened read-only.".into())
                    } else {
                        data["events_warning"].as_str().map(str::to_string)
                    };
                    let revision = data["revision"].as_str().map(str::to_string);
                    Ok((title, messages, data["legacy"] == true, warning, data["attempts"].clone(), data["events"].clone(), revision))
                }) {
                    Ok((title, messages, legacy, warning, attempts, events, revision)) => {
                        let (display, user_history) = display_messages_from_transcript(&messages);
                        app.reset_conversation();
                        app.messages.extend(display);
                        for attempt in attempts.as_array().into_iter().flatten() {
                            if attempt["status"] == "completed" {
                                continue;
                            }
                            if let Some(prompt) = attempt["prompt"].as_str() {
                                app.messages.push(Message::new(Role::User, prompt.into()));
                            }
                            app.push_history_tools(&attempt["events"]);
                            app.push_notice(format!("Turn {}.", attempt["status"].as_str().unwrap_or("interrupted")));
                        }
                        app.session_id = id.clone();
                        app.session_title = title;
                        app.selected_revision = revision;
                        app.history = user_history;
                        if let Some(warning) = warning {
                            app.push_notice(warning);
                        }
                        if legacy {
                            app.push_history_tools(&events);
                            app.push_notice("Legacy Gradio conversation opened read-only. Original model context is unavailable.");
                        } else if !tui::conversation_started(&app.messages) {
                            app.push_notice(format!("Resumed empty conversation {id}."));
                        }
                    }
                    Err(error) => app.push_notice(format!(
                        "Could not load chat (previous selection preserved): {error}"
                    )),
                }
            } else if name == "chats" {
                let items = value.as_array().map(Vec::as_slice).unwrap_or(&[]);
                if items.is_empty() {
                    let kind = if matches!(trimmed_args, "--deleted" | "deleted") {
                        "deleted conversations"
                    } else {
                        "saved conversations"
                    };
                    app.push_notice(format!("No {kind} in workspace '{}'.", app.workspace_id));
                } else {
                    let lines: Vec<String> = items
                        .iter()
                        .map(|item| {
                            let id = item["id"].as_str().unwrap_or("");
                            let title = item["title"]
                                .as_str()
                                .or_else(|| item["prompt"].as_str())
                                .unwrap_or("");
                            let deleted_tag = if item["deleted"].as_bool().unwrap_or(false) {
                                " [deleted]"
                            } else {
                                ""
                            };
                            let legacy_tag = if item["legacy"] == true {
                                " [read-only]"
                            } else {
                                ""
                            };
                            format!("{id}{deleted_tag}{legacy_tag}  {title}")
                        })
                        .collect();
                    let hint = if matches!(trimmed_args, "--deleted" | "deleted") {
                        "Use /restore <id> to recover a conversation."
                    } else {
                        "Use /resume <id> to reopen, or /chats deleted to browse hidden chats."
                    };
                    app.push_notice(format!("Saved conversations\n{}\n{hint}", lines.join("\n")));
                }
            } else if name == "trace" {
                let path = root.join(format!("{}.trace.json", arguments[1]));
                let payload = serde_json::to_string_pretty(&value).unwrap();
                match std::fs::write(&path, &payload) {
                    Ok(()) => app.push_notice(format!(
                        "Full trace: {}\n\n```json\n{payload}\n```",
                        path.display()
                    )),
                    Err(error) => app.push_notice(format!("Could not export trace: {error}")),
                }
            } else if name == "rename" {
                let title = value["title"].as_str().unwrap_or(trimmed_args).to_string();
                app.session_title = Some(title.clone());
                app.push_notice(format!("Renamed conversation to: {title}"));
            } else if name == "delete" {
                let deleted_id = value["id"].as_str().unwrap_or(&delete_target).to_string();
                if deleted_id == app.session_id {
                    app.clear_conversation_in(root);
                }
                app.push_notice(format!(
                    "Conversation hidden. Restore with /restore {deleted_id}"
                ));
            } else if name == "restore" {
                let restored_id = value["id"].as_str().unwrap_or(trimmed_args);
                app.push_notice(format!(
                    "Conversation restored: {restored_id}. Use /resume {restored_id} to reopen it."
                ));
            } else {
                app.push_notice(format!("{name}: {value}"));
            }
        }
        Err(error) => {
            app.push_notice(format!("{name} failed (selection preserved): {error}"));
        }
    }
    app.input.clear();
    true
}

struct TerminalGuard;

impl Drop for TerminalGuard {
    fn drop(&mut self) {
        let _ = disable_raw_mode();
        let mut stdout = io::stdout();
        let _ = execute!(stdout, DisableBracketedPaste, LeaveAlternateScreen);
        let _ = terminal::disable_raw_mode();
    }
}

fn init_terminal() -> Result<Terminal<CrosstermBackend<Stdout>>> {
    enable_raw_mode()?;
    let mut stdout = io::stdout();
    execute!(stdout, EnterAlternateScreen, EnableBracketedPaste)?;
    let backend = CrosstermBackend::new(stdout);
    let terminal = Terminal::new(backend)?;
    Ok(terminal)
}

fn install_panic_hook() {
    let default_hook = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        let _ = disable_raw_mode();
        let mut stdout = io::stdout();
        let _ = execute!(stdout, DisableBracketedPaste, LeaveAlternateScreen);
        default_hook(info);
    }));
}

fn print_json_event(event_type: &str, fields: &[(&str, &str)]) {
    let mut map = serde_json::Map::new();
    map.insert(
        "type".to_string(),
        serde_json::Value::String(event_type.to_string()),
    );
    for (key, value) in fields {
        map.insert(
            key.to_string(),
            serde_json::Value::String(value.to_string()),
        );
    }
    println!("{}", serde_json::Value::Object(map));
}

fn openrouter_provider(
    api_key: &str,
    system_prompt: String,
) -> Result<(Box<dyn cersei::provider::Provider>, memory::ModelContext)> {
    let configured_model = env::var("OPENROUTER_MODEL")
        .ok()
        .filter(|model| !model.trim().is_empty())
        .unwrap_or_else(|| "google/gemini-3.5-flash".into());
    let model = configured_model
        .strip_prefix("openrouter/")
        .unwrap_or(&configured_model);
    let entry = cersei::provider::router::all_providers()
        .iter()
        .find(|entry| entry.id == "openrouter")
        .ok_or_else(|| anyhow::anyhow!("OpenRouter is unavailable in this provider build"))?;
    let endpoint = entry.resolved_api_base();
    openrouter_at(api_key, system_prompt, model, &endpoint)
}

fn openrouter_at(
    api_key: &str,
    system_prompt: String,
    model: &str,
    endpoint: &str,
) -> Result<(Box<dyn cersei::provider::Provider>, memory::ModelContext)> {
    let url =
        url::Url::parse(endpoint).map_err(|_| anyhow::anyhow!("Invalid OpenRouter endpoint"))?;
    if !matches!(url.scheme(), "http" | "https")
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        anyhow::bail!("OpenRouter endpoint must be an HTTP(S) base URL without embedded credentials, a query, or a fragment");
    }
    let provider = openrouter::OpenRouter::new(api_key.trim(), endpoint, model)?;
    Ok((
        Box::new(provider),
        memory::ModelContext {
            model: model.into(),
            system_prompt,
            endpoint: Some(endpoint.into()),
        },
    ))
}

fn memory_paths() -> (PathBuf, PathBuf) {
    let home = std::env::var("HOME").unwrap_or_else(|_| ".".to_string());
    let alfred_config_dir = PathBuf::from(home).join(".config").join("alfred");
    (
        alfred_config_dir.join("graph.db"),
        crate::history::sessions_dir(),
    )
}

async fn run_json_mode(
    prompt: &str,
    cwd: Option<PathBuf>,
    session_id: Option<String>,
) -> Result<()> {
    let config = Config::load().await.unwrap_or_default();
    let api_key = match env::var("OPENROUTER_API_KEY")
        .ok()
        .or(config.openrouter_api_key.clone())
    {
        Some(key) if !key.is_empty() => key,
        _ => {
            eprintln!("{{\"type\":\"error\",\"message\":\"No OpenRouter API key found. Set OPENROUTER_API_KEY or configure it.\"}}");
            std::process::exit(1);
        }
    };

    let system_prompt = alfred_tools::config::load_system_prompt()
        .await
        .unwrap_or_else(|| DEFAULT_SYSTEM_PROMPT.to_string());

    let (provider, model_context) = match openrouter_provider(&api_key, system_prompt) {
        Ok(provider) => provider,
        Err(e) => {
            eprintln!(
                "{}",
                serde_json::json!({
                    "type": "error",
                    "message": format!("Failed to initialize provider: {e}"),
                })
            );
            std::process::exit(1);
        }
    };

    memory::ensure_supported_provider(provider.as_ref())?;
    let (db_path, sessions_dir) = memory_paths();
    let db_path = std::path::absolute(db_path)?;
    let sessions_dir = std::path::absolute(sessions_dir)?;
    let memory = match memory::AlfredMemory::open(&db_path, &sessions_dir) {
        Ok(memory) => memory,
        Err(e) => {
            eprintln!(
                "{}",
                serde_json::json!({
                    "type": "error",
                    "message": format!("Failed to open AlfredMemory: {e}"),
                })
            );
            std::process::exit(1);
        }
    };

    let sid = match session_id {
        Some(id) => id,
        None => history::unique_session_id(&sessions_dir)?,
    };
    let _run_lock = history::lock(&sessions_dir, &sid)?;
    let working_dir = history::prepare_turn(
        &sessions_dir,
        &history::runtime_sessions_dir(),
        &sid,
        "general",
        cwd.as_deref(),
        &std::env::current_dir()?,
    )?;
    std::env::set_current_dir(&working_dir)?;
    let mut tools = acp::coding_tools();
    tools.push(Box::new(
        cersei::tools::skill_tool::SkillTool::new()
            .with_project_root(&working_dir)
            .with_extra_path(working_dir.join("skills")),
    ));
    if let Some(mcp_tool) = mcp_bridge::connect_tool(&config.mcp_servers).await {
        tools.push(mcp_tool);
    }

    let builder = cersei::Agent::builder()
        .tools(tools)
        .working_dir(&working_dir);
    let attempt_id = uuid::Uuid::new_v4();
    let agent_builder = memory
        .with_attempt(attempt_id)
        .prepare_agent(
            builder,
            &sid,
            provider,
            model_context,
            vec![],
            &CancellationToken::new(),
        )
        .await?;

    let agent = match agent_builder.build() {
        Ok(agent) => agent,
        Err(e) => {
            eprintln!(
                "{}",
                serde_json::json!({
                    "type": "error",
                    "message": format!("Failed to build agent: {e}"),
                })
            );
            std::process::exit(1);
        }
    };

    let mut attempt = history::Attempt::start(&sessions_dir, &sid, prompt, attempt_id)?;
    let agent = std::sync::Arc::new(agent);
    let mut stream = agent.run_stream(prompt);

    let mut completed = false;
    while let Some(event) = stream.next().await {
        match event {
            cersei::AgentEvent::TextDelta(content) => {
                print_json_event("delta", &[("content", &content)]);
            }
            cersei::AgentEvent::ToolStart { name, input, id } => {
                attempt.record(serde_json::json!({
                    "type": "tool_request", "name": name, "arguments": input, "tool_use_id": id
                }))?;
                let args_str = input.to_string();
                print_json_event("tool_request", &[("name", &name), ("arguments", &args_str)]);
            }
            cersei::AgentEvent::ToolEnd {
                name,
                result,
                is_error,
                id,
                ..
            } => {
                attempt.record(serde_json::json!({
                    "type": "tool_result", "name": name, "output": result, "is_error": is_error, "tool_use_id": id
                }))?;
                print_json_event(
                    "tool_result",
                    &[
                        ("name", &name),
                        ("output", &result),
                        ("is_error", &is_error.to_string()),
                    ],
                );
            }
            cersei::AgentEvent::Error(message) => {
                print_json_event("error", &[("message", &message)]);
                print_json_event("done", &[("result", "failed")]);
                return Ok(());
            }
            cersei::AgentEvent::Complete(_) => {
                completed = true;
            }
            _ => {}
        }
    }

    if completed {
        attempt.record_completion();
        print_json_event("done", &[("result", "completed")]);
    } else {
        print_json_event(
            "error",
            &[("message", "Agent stream ended without completion")],
        );
        print_json_event("done", &[("result", "failed")]);
    }

    Ok(())
}

fn parse_acp_args() -> Option<Option<PathBuf>> {
    let args: Vec<String> = env::args().collect();
    if args.len() < 2 || args[1] != "acp" {
        return None;
    }

    let mut cwd: Option<PathBuf> = None;
    let mut i = 2;
    while i < args.len() {
        if args[i] == "--cwd" && i + 1 < args.len() {
            cwd = Some(PathBuf::from(&args[i + 1]));
            i += 2;
        } else {
            i += 1;
        }
    }

    Some(cwd)
}

#[tokio::main]
async fn main() -> Result<()> {
    let arguments: Vec<String> = env::args().collect();
    if arguments
        .get(1)
        .is_some_and(|arg| arg == "session" || arg == "workspace")
    {
        let result = if arguments[1] == "workspace" {
            history::workspace_command(&history::sessions_dir(), &arguments[2..])
        } else {
            history::command(&history::sessions_dir(), &arguments[2..]).await
        };
        match result {
            Ok(value) => {
                println!("{value}");
                return Ok(());
            }
            Err(error) => {
                println!("{}", serde_json::json!({"error": error.to_string()}));
                std::process::exit(1);
            }
        }
    }
    if let Some(cwd) = parse_acp_args() {
        return acp::run_acp(cwd).await;
    }

    let args: Vec<String> = env::args().collect();
    if args.len() >= 3 && args[1] == "run" {
        let mut prompt: Option<String> = None;
        let mut cwd: Option<PathBuf> = None;
        let mut session_id: Option<String> = None;
        let mut i = 2;
        while i < args.len() {
            match args[i].as_str() {
                "--jsonl" => {}
                "--prompt" if i + 1 < args.len() => {
                    prompt = Some(args[i + 1].clone());
                    i += 1;
                }
                "--cwd" if i + 1 < args.len() => {
                    cwd = Some(PathBuf::from(&args[i + 1]));
                    i += 1;
                }
                "--session-id" if i + 1 < args.len() => {
                    session_id = Some(args[i + 1].clone());
                    i += 1;
                }
                _ => {}
            }
            i += 1;
        }
        if let Some(p) = prompt {
            return run_json_mode(&p, cwd, session_id).await;
        }
    }

    let log_filter = env::var("RUST_LOG").unwrap_or_else(|_| "error".to_string());
    tracing_subscriber::fmt().with_env_filter(log_filter).init();

    install_panic_hook();
    let _terminal_guard = TerminalGuard;
    let mut terminal = init_terminal()?;

    let (tx, mut rx) = mpsc::channel::<AppEvent>(256);

    spawn_input_reader(tx.clone());
    spawn_tick(tx.clone());

    let mut app = App::new().await?;

    loop {
        let suggestions = app.slash_suggestions();
        terminal.draw(|frame| {
            // Set background for the whole area?
            // Ratatui widgets draw over what's there.
            // We'll apply the style to the widgets.

            match app.mode {
                AppMode::Setup => {
                    let chunks = Layout::default()
                        .direction(Direction::Vertical)
                        .constraints([Constraint::Min(1), Constraint::Length(3)])
                        .split(frame.size());

                    let info = Paragraph::new(Text::from(vec![
                        Line::from("Welcome to Alfred CLI!"),
                        Line::from(""),
                        Line::from("Please enter your OpenRouter API Key to get started."),
                        Line::from(vec![
                            Span::raw("("),
                            Span::styled("Press ESC to quit", Style::default().fg(ONEDARK_RED)),
                            Span::raw(")"),
                        ]),
                    ]))
                    .block(
                        Block::default()
                            .borders(Borders::ALL)
                            .title("Setup")
                            .border_style(Style::default().fg(ONEDARK_BLUE)),
                    )
                    .style(Style::default().fg(ONEDARK_FG).bg(ONEDARK_BG))
                    .wrap(Wrap { trim: false });
                    frame.render_widget(info, chunks[0]);

                    let input = Paragraph::new(format!("> {}", app.input))
                        .block(
                            Block::default()
                                .borders(Borders::ALL)
                                .title("API Key")
                                .border_style(Style::default().fg(ONEDARK_BLUE)),
                        )
                        .style(Style::default().fg(ONEDARK_GREEN).bg(ONEDARK_BG));
                    frame.render_widget(input, chunks[1]);
                }
                AppMode::Chat => {
                    if tui::conversation_started(&app.messages) {
                        let messages = tui::render_transcript(&app.messages);
                        let max_scroll = tui::draw_conversation_titled(
                            frame,
                            app.session_title.as_deref(),
                            &messages,
                            &app.input,
                            app.scroll,
                            &suggestions,
                            app.run_status(),
                            app.follow,
                        );
                        app.max_scroll.set(max_scroll);
                    } else {
                        tui::draw_welcome(frame, &app.input, &suggestions);
                    }
                }
            }
        })?;

        let event = match rx.recv().await {
            Some(event) => event,
            None => break,
        };

        match event {
            AppEvent::Input(Event::Key(key)) if key.kind == KeyEventKind::Press => match key.code {
                KeyCode::Char('c') if key.modifiers.contains(KeyModifiers::CONTROL) => {
                    if !app.mode_is_chat() {
                        break;
                    }
                    if app.is_running() {
                        if app.is_cancelling() {
                            break;
                        }
                        app.request_cancel();
                    } else if app.input.is_empty() {
                        break;
                    } else {
                        app.input.clear();
                    }
                }
                KeyCode::Char('d') if key.modifiers.contains(KeyModifiers::CONTROL) => {
                    if app.input.is_empty() {
                        break;
                    }
                    app.input.pop();
                }
                KeyCode::Char('u') if key.modifiers.contains(KeyModifiers::CONTROL) => {
                    app.input.clear();
                }
                KeyCode::Char('w') if key.modifiers.contains(KeyModifiers::CONTROL) => {
                    app.delete_word();
                }
                KeyCode::Esc => {
                    if !app.mode_is_chat() {
                        break;
                    }
                    if !app.request_cancel() {
                        if app.input.is_empty() {
                            break;
                        }
                        app.input.clear();
                    }
                }
                KeyCode::Tab => {
                    if let Some(completed) = complete_slash_input(&app.input, &app.skills) {
                        app.input = completed;
                    }
                }
                KeyCode::Enter
                    if key
                        .modifiers
                        .intersects(KeyModifiers::SHIFT | KeyModifiers::ALT) =>
                {
                    app.input.push('\n');
                }
                KeyCode::Enter => {
                    if let Some(question) = &app.pending_question {
                        let typed = app.input.clone();
                        let answer = if typed.trim() == "/cancel-question" {
                            None
                        } else {
                            let selected = typed
                                .trim()
                                .parse::<usize>()
                                .ok()
                                .and_then(|index| index.checked_sub(1))
                                .and_then(|index| question.choices.get(index))
                                .cloned();
                            Some(selected.unwrap_or(typed))
                        };
                        let result = app
                            .questions
                            .as_ref()
                            .unwrap()
                            .answer(&question.question_id, answer);
                        match result {
                            Ok(()) => {
                                app.pending_question = None;
                                app.input.clear();
                            }
                            Err(error) => app.push_notice(error),
                        }
                        continue;
                    }
                    let content = app.input.trim().to_string();
                    if content.is_empty() || app.is_running() {
                        continue;
                    }
                    match app.mode {
                        AppMode::Setup => {
                            app.config.openrouter_api_key = Some(content);
                            if let Err(e) = app.config.save().await {
                                eprintln!("Failed to save config: {}", e);
                            }

                            let system_prompt = alfred_tools::config::load_system_prompt()
                                .await
                                .unwrap_or_else(|| DEFAULT_SYSTEM_PROMPT.to_string());
                            app.messages.push(Message::new(Role::System, system_prompt));

                            app.mode = AppMode::Chat;
                            app.input.clear();
                        }
                        AppMode::Chat => {
                            if handle_history_submit(&mut app, &content).await {
                                continue;
                            }
                            if let Some(quit) = handle_chat_submit(&mut app, &content, &tx) {
                                if quit {
                                    break;
                                }
                            } else {
                                continue;
                            }
                        }
                    }
                }
                KeyCode::Backspace => {
                    app.input.pop();
                }
                KeyCode::Up => {
                    if app.mode_is_chat() && !app.history.is_empty() {
                        app.recall_previous();
                    } else if app.mode_is_chat() {
                        let max = app.max_scroll.get();
                        if app.follow {
                            app.scroll = max;
                            app.follow = false;
                        }
                        app.scroll = app.scroll.saturating_sub(1);
                    }
                }
                KeyCode::Down => {
                    if app.mode_is_chat() && app.history_pos.is_some() {
                        app.recall_next();
                    } else if app.mode_is_chat() {
                        let max = app.max_scroll.get();
                        app.follow = false;
                        app.scroll = app.scroll.saturating_add(1).min(max);
                        if app.scroll >= max {
                            app.follow = true;
                        }
                    }
                }
                KeyCode::PageUp => {
                    if app.mode_is_chat() {
                        let max = app.max_scroll.get();
                        if app.follow {
                            app.scroll = max;
                            app.follow = false;
                        }
                        app.scroll = app.scroll.saturating_sub(10);
                    }
                }
                KeyCode::PageDown => {
                    if app.mode_is_chat() {
                        let max = app.max_scroll.get();
                        app.follow = false;
                        app.scroll = app.scroll.saturating_add(10).min(max);
                        if app.scroll >= max {
                            app.follow = true;
                        }
                    }
                }
                KeyCode::Char(ch) => {
                    app.input.push(ch);
                }
                _ => {}
            },
            AppEvent::Input(Event::Paste(text)) => {
                app.input
                    .push_str(&text.replace("\r\n", "\n").replace('\r', "\n"));
            }
            AppEvent::Input(Event::Resize(_, _)) => {}
            AppEvent::Question { run_id, question } => {
                if app.event_is_current(run_id) {
                    let choices: Vec<String> = question
                        .choices
                        .iter()
                        .enumerate()
                        .map(|(i, text)| format!("{}. {text}", i + 1))
                        .collect();
                    app.push_notice(format!("{}\n{}\nEnter a choice number or custom answer. /cancel-question supplies no answer; Ctrl+C stops the run.", question.question, choices.join("\n")));
                    app.pending_question = Some(question);
                }
            }
            AppEvent::AgentChunk { run_id, content } => {
                if app.event_is_current(run_id) {
                    app.append_assistant_chunk(content);
                }
            }
            AppEvent::ToolStart {
                run_id,
                name,
                input,
            } => {
                if app.event_is_current(run_id) {
                    app.push_tool_start(&name, &input);
                }
            }
            AppEvent::ToolEnd {
                run_id,
                name,
                result,
                is_error,
            } => {
                if app.event_is_current(run_id) {
                    app.push_tool_end(&name, &result, is_error);
                }
            }
            AppEvent::AgentError { run_id, message } => {
                if app.event_is_current(run_id) {
                    app.push_notice(format!("Error: {message}"));
                    app.finish_run(run_id);
                }
            }
            AppEvent::AgentDone { run_id, revision } => {
                if app.event_is_current(run_id) {
                    if let Some(revision) = revision {
                        app.selected_revision = Some(revision);
                    }
                    app.finish_run(run_id);
                }
            }
            AppEvent::Tick => {}
            _ => {}
        }
    }

    Ok(())
}

fn spawn_input_reader(tx: mpsc::Sender<AppEvent>) {
    tokio::spawn(async move {
        loop {
            let event_ready =
                tokio::task::spawn_blocking(|| event::poll(Duration::from_millis(250)))
                    .await
                    .ok()
                    .and_then(|res| res.ok())
                    .unwrap_or(false);
            if event_ready {
                if let Ok(ev) = event::read() {
                    if tx.send(AppEvent::Input(ev)).await.is_err() {
                        break;
                    }
                }
            }
        }
    });
}

fn spawn_tick(tx: mpsc::Sender<AppEvent>) {
    tokio::spawn(async move {
        let mut interval = time::interval(Duration::from_millis(250));
        loop {
            interval.tick().await;
            if tx.send(AppEvent::Tick).await.is_err() {
                break;
            }
        }
    });
}

struct AgentRun {
    run_lock: std::fs::File,
    working_dir: PathBuf,
    system_prompt: String,
    session_id: String,
    workspace_id: String,
    images: Vec<acp::AcpImage>,
    questions: std::sync::Arc<clarification::Clarifications>,
    prompt: String,
    tx: mpsc::Sender<AppEvent>,
    api_key: String,
    run_id: u64,
    cancel_token: CancellationToken,
}

fn spawn_agent(run: AgentRun) {
    let AgentRun {
        run_lock,
        working_dir,
        system_prompt,
        session_id,
        workspace_id,
        images,
        questions,
        prompt,
        tx,
        api_key,
        run_id,
        cancel_token,
    } = run;
    tokio::spawn(async move {
        let _run_lock = run_lock;
        let config = Config::load().await.unwrap_or_default();

        let (provider, model_context) = match openrouter_provider(&api_key, system_prompt) {
            Ok(provider) => provider,
            Err(e) => {
                let _ = tx
                    .send(AppEvent::AgentError {
                        run_id,
                        message: e.to_string(),
                    })
                    .await;
                return;
            }
        };

        if let Err(error) = memory::ensure_supported_provider(provider.as_ref()) {
            let _ = tx
                .send(AppEvent::AgentError {
                    run_id,
                    message: error.to_string(),
                })
                .await;
            return;
        }

        let (db_path, sessions_dir) = memory_paths();
        let memory = match memory::AlfredMemory::open_scoped(&db_path, &sessions_dir, &workspace_id)
        {
            Ok(memory) => memory,
            Err(e) => {
                let _ = tx
                    .send(AppEvent::AgentError {
                        run_id,
                        message: format!("Error opening AlfredMemory: {e}"),
                    })
                    .await;
                return;
            }
        };

        let images = images
            .into_iter()
            .map(|image| cersei::types::ContentBlock::image_base64(image.media_type, image.data))
            .collect();
        let builder = cersei::Agent::builder()
            .working_dir(&working_dir)
            .cancel_token(cancel_token.clone());
        let attempt_id = uuid::Uuid::new_v4();
        let builder = match memory
            .with_attempt(attempt_id)
            .prepare_agent(
                builder,
                &session_id,
                provider,
                model_context,
                images,
                &cancel_token,
            )
            .await
        {
            Ok(builder) => builder,
            Err(error) => {
                let _ = tx
                    .send(AppEvent::AgentError {
                        run_id,
                        message: error.to_string(),
                    })
                    .await;
                return;
            }
        };
        let tools = acp::conversation_tools(
            &config,
            &sessions_dir,
            &workspace_id,
            &working_dir,
            questions,
            &cancel_token,
        )
        .await;

        let agent = match builder.tools(tools).build() {
            Ok(agent) => agent,
            Err(e) => {
                let _ = tx
                    .send(AppEvent::AgentError {
                        run_id,
                        message: format!("Error building agent: {e}"),
                    })
                    .await;
                return;
            }
        };

        let mut attempt =
            match history::Attempt::start(&sessions_dir, &session_id, &prompt, attempt_id) {
                Ok(attempt) => attempt,
                Err(error) => {
                    let _ = tx
                        .send(AppEvent::AgentError {
                            run_id,
                            message: error.to_string(),
                        })
                        .await;
                    return;
                }
            };
        let agent = std::sync::Arc::new(agent);
        let mut stream = agent.run_stream(&prompt);

        let mut cancel_sent = false;
        loop {
            tokio::select! {
                _ = cancel_token.cancelled(), if !cancel_sent => {
                    stream.cancel();
                    cancel_sent = true;
                }
                event = stream.next() => {
                    match event {
                        Some(cersei::AgentEvent::TextDelta(content)) => {
                            if tx
                                .send(AppEvent::AgentChunk { run_id, content })
                                .await
                                .is_err()
                            {
                                cancel_token.cancel();
                            }
                        }
                        Some(cersei::AgentEvent::ToolStart { name, input, id }) => {
                            if let Err(error) = attempt.record(serde_json::json!({
                                "type": "tool_request", "name": name, "arguments": input, "tool_use_id": id
                            })) {
                                acp::cancel_and_drain(&cancel_token, &mut stream).await;
                                let _ = tx.send(AppEvent::AgentError { run_id, message: error.to_string() }).await;
                                return;
                            }
                            if tx
                                .send(AppEvent::ToolStart { run_id, name, input })
                                .await
                                .is_err()
                            {
                                cancel_token.cancel();
                            }
                        }
                        Some(cersei::AgentEvent::ToolEnd {
                            name,
                            result,
                            is_error,
                            id,
                            ..
                        }) => {
                            if let Err(error) = attempt.record(serde_json::json!({
                                "type": "tool_result", "name": name, "output": result, "is_error": is_error, "tool_use_id": id
                            })) {
                                acp::cancel_and_drain(&cancel_token, &mut stream).await;
                                let _ = tx.send(AppEvent::AgentError { run_id, message: error.to_string() }).await;
                                return;
                            }
                            if tx
                                .send(AppEvent::ToolEnd {
                                    run_id,
                                    name,
                                    result,
                                    is_error,
                                })
                                .await
                                .is_err()
                            {
                                cancel_token.cancel();
                            }
                        }
                        Some(cersei::AgentEvent::Error(message)) => {
                            if cancel_token.is_cancelled() {
                                let _ = attempt.finish("cancelled");
                                let _ = tx.send(AppEvent::AgentDone { run_id, revision: None }).await;
                            } else {
                                let _ = tx.send(AppEvent::AgentError { run_id, message }).await;
                            }
                            return;
                        }
                        Some(cersei::AgentEvent::Complete(_)) => {
                            attempt.record_completion();
                            let event = match history::revision(&sessions_dir, &session_id) {
                                Ok(revision) => AppEvent::AgentDone { run_id, revision: Some(revision) },
                                Err(error) => AppEvent::AgentError { run_id, message: error.to_string() },
                            };
                            let _ = tx.send(event).await;
                            return;
                        }
                        None => {
                            let event = if cancel_token.is_cancelled() {
                                let _ = attempt.finish("cancelled");
                                AppEvent::AgentDone { run_id, revision: None }
                            } else {
                                AppEvent::AgentError { run_id, message: "Agent stream ended without completion".into() }
                            };
                            let _ = tx.send(event).await;
                            return;
                        }
                        Some(_) => {}
                    }
                }
            }
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;
    use cersei::tools::skills::SkillMeta;

    fn skill(name: &str, description: &str) -> SkillMeta {
        SkillMeta {
            name: name.to_string(),
            description: description.to_string(),
            path: None,
            bundled: true,
            aliases: Vec::new(),
            allowed_tools: None,
            argument_hint: None,
            format: cersei::tools::skills::SkillFormat::Bundled,
        }
    }

    fn test_app(skills: Vec<SkillMeta>) -> App {
        App {
            messages: vec![Message::new(Role::System, "system".to_string())],
            input: String::new(),
            streaming_idx: None,
            scroll: 0,
            max_scroll: Cell::new(0),
            follow: true,
            mode: AppMode::Chat,
            config: Config::default(),
            active_run: None,
            next_run_id: 1,
            session_id: "test-session".to_string(),
            selected_revision: None,
            session_title: None,
            workspace_id: "general".into(),
            skills,
            project_root: PathBuf::from("."),
            history: Vec::new(),
            history_pos: None,
            draft: String::new(),
            images: Vec::new(),
            questions: None,
            pending_question: None,
        }
    }

    fn fake_model_context(
        model: &str,
        system: &str,
        endpoint: Option<&str>,
    ) -> memory::ModelContext {
        memory::ModelContext {
            model: model.into(),
            system_prompt: system.into(),
            endpoint: endpoint.map(str::to_string),
        }
    }

    struct FakeProvider {
        requests: std::sync::Arc<std::sync::Mutex<Vec<cersei::provider::CompletionRequest>>>,
        responses: std::sync::Mutex<std::collections::VecDeque<FakeReply>>,
        limit: u64,
    }

    enum FakeReply {
        Text(&'static str),
        FinalAfterTool(&'static str),
        InterruptedSummary(bool),
        Read(PathBuf),
    }

    impl FakeProvider {
        fn scripted(
            limit: u64,
            replies: Vec<FakeReply>,
        ) -> (
            Box<Self>,
            std::sync::Arc<std::sync::Mutex<Vec<cersei::provider::CompletionRequest>>>,
        ) {
            let requests = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
            (
                Box::new(Self {
                    requests: requests.clone(),
                    responses: std::sync::Mutex::new(replies.into()),
                    limit,
                }),
                requests,
            )
        }
    }

    #[async_trait::async_trait]
    impl cersei::provider::Provider for FakeProvider {
        fn name(&self) -> &str {
            "fake"
        }

        fn context_window(&self, _: &str) -> u64 {
            self.limit
        }

        fn capabilities(&self, _: &str) -> cersei::provider::ProviderCapabilities {
            cersei::provider::ProviderCapabilities {
                streaming: true,
                tool_use: true,
                ..Default::default()
            }
        }

        async fn complete(
            &self,
            request: cersei::provider::CompletionRequest,
        ) -> cersei::types::Result<cersei::provider::CompletionStream> {
            use cersei::types::{StopReason, StreamEvent::*};
            self.requests.lock().unwrap().push(request);
            let reply = self
                .responses
                .lock()
                .unwrap()
                .pop_front()
                .expect("unexpected completion");
            let (sender, receiver) = mpsc::channel(8);
            if let FakeReply::InterruptedSummary(error) = reply {
                sender
                    .try_send(ContentBlockStart {
                        index: 0,
                        block_type: "text".into(),
                        id: None,
                        name: None,
                    })
                    .unwrap();
                sender
                    .try_send(TextDelta {
                        index: 0,
                        text: "partial summary".into(),
                    })
                    .unwrap();
                if error {
                    sender
                        .try_send(Error {
                            message: "synthetic stream failure".into(),
                        })
                        .unwrap();
                }
                return Ok(cersei::provider::CompletionStream::new(receiver));
            }
            let (block_type, id, name, delta, stop_reason) = match reply {
                FakeReply::InterruptedSummary(_) => unreachable!(),
                FakeReply::Text(text) | FakeReply::FinalAfterTool(text) => (
                    "text",
                    None,
                    None,
                    TextDelta {
                        index: 0,
                        text: text.into(),
                    },
                    if matches!(reply, FakeReply::FinalAfterTool(_)) {
                        StopReason::StopSequence
                    } else {
                        StopReason::EndTurn
                    },
                ),
                FakeReply::Read(path) => (
                    "tool_use",
                    Some("read-1".into()),
                    Some("Read".into()),
                    InputJsonDelta {
                        index: 0,
                        partial_json: serde_json::json!({"file_path": path}).to_string(),
                    },
                    StopReason::ToolUse,
                ),
            };
            for event in [
                MessageStart {
                    id: "fake-response".into(),
                    model: "test-model".into(),
                },
                ContentBlockStart {
                    index: 0,
                    block_type: block_type.into(),
                    id,
                    name,
                },
                delta,
                ContentBlockStop { index: 0 },
                MessageDelta {
                    stop_reason: Some(stop_reason),
                    usage: None,
                },
                MessageStop,
            ] {
                sender.try_send(event).unwrap();
            }
            Ok(cersei::provider::CompletionStream::new(receiver))
        }
    }

    #[tokio::test]
    async fn fake_acp_tui_restart_preserves_context_when_compacting_and_keeps_tool_records() {
        use cersei::memory::Memory as _;
        use cersei::types::Message;
        let root = std::env::temp_dir().join(format!("alfred-restart-{}", uuid::Uuid::new_v4()));
        let sessions = root.join("sessions");
        let runtime = root.join("runtime");
        let cwd = root.join("tools");
        let other_cwd = root.join("other");
        std::fs::create_dir_all(&cwd).unwrap();
        std::fs::create_dir_all(&other_cwd).unwrap();
        let note = cwd.join("fixture.txt");
        std::fs::write(&note, "tool output from a synthetic file").unwrap();

        let id = history::unique_session_id(&sessions).unwrap();
        let resolved =
            history::prepare_turn(&sessions, &runtime, &id, "general", Some(&cwd), &other_cwd)
                .unwrap();
        let (provider, acp_requests) = FakeProvider::scripted(
            10_000,
            vec![
                FakeReply::Read(PathBuf::from("fixture.txt")),
                FakeReply::FinalAfterTool("first ACP answer"),
            ],
        );
        assert!(matches!(
            acp::run_fake_acp_turn(
                &root,
                resolved.clone(),
                &id,
                "first ACP prompt",
                &[],
                provider
            )
            .await,
            acp::RunOutcome::Completed(_)
        ));
        assert_eq!(acp_requests.lock().unwrap().len(), 2);

        let graph = root.join("graph.db");
        let memory = memory::AlfredMemory::open(&graph, &sessions).unwrap();
        let mut full = memory.load(&id).await.unwrap();
        let structured = serde_json::to_value(&full).unwrap();
        assert_eq!(structured[1]["content"][0]["id"], "read-1");
        assert_eq!(structured[1]["metadata"]["stop_reason"], "tool_use");
        assert_eq!(structured[2]["content"][0]["tool_use_id"], "read-1");
        assert!(structured[2]["content"][0]["content"]
            .as_str()
            .unwrap()
            .contains("synthetic file"));

        let mut app = test_app(Vec::new());
        let previous = app.session_id.clone();
        app.project_root = other_cwd.clone();
        assert!(handle_history_submit_in(&mut app, &format!("/resume {id}"), &sessions).await);
        assert_eq!(app.session_id, previous);
        app.project_root = cwd.clone();
        assert!(handle_history_submit_in(&mut app, &format!("/resume {id}"), &sessions).await);
        assert_eq!(app.session_id, id);
        assert!(app
            .messages
            .iter()
            .any(|message| message.content.contains("synthetic file")));
        let resumed_cwd = history::prepare_turn(
            &sessions,
            &runtime,
            &app.session_id,
            "general",
            None,
            &other_cwd,
        )
        .unwrap();
        assert_eq!(resumed_cwd, resolved);
        let (provider, tui_requests) =
            FakeProvider::scripted(10_000, vec![FakeReply::Text("TUI answer")]);
        let agent = memory
            .prepare_agent(
                cersei::Agent::builder().working_dir(&resumed_cwd),
                &app.session_id,
                provider,
                fake_model_context("test-model", "test system prompt", None),
                vec![],
                &CancellationToken::new(),
            )
            .await
            .unwrap()
            .build()
            .unwrap();
        let mut stream = std::sync::Arc::new(agent).run_stream("TUI follow-up");
        while let Some(event) = stream.next().await {
            if let cersei::AgentEvent::Error(message) = event {
                panic!("{message}");
            }
        }
        let tui_context = serde_json::to_value(&tui_requests.lock().unwrap()[0].messages).unwrap();
        assert_eq!(tui_context[1], structured[1]);
        assert_eq!(tui_context[2], structured[2]);
        assert_eq!(tui_context[4]["content"], "TUI follow-up");

        // Add committed older and recent exchanges to force the next provider to compact.
        let memory = memory::AlfredMemory::open(&graph, &sessions).unwrap();
        full = memory.load(&id).await.unwrap();
        full.extend([
            Message::user("older detail ".repeat(150)),
            Message::assistant("older reply"),
        ]);
        for index in 0..6 {
            full.extend([
                Message::user(format!("recent prompt {index}")),
                Message::assistant(format!("recent reply {index}")),
            ]);
        }
        memory.store(&id, &full).await.unwrap();
        drop(memory);
        let history_path = sessions.join(format!("{id}.jsonl"));
        let original = std::fs::read(&history_path).unwrap();

        for error in [true, false] {
            let interrupted = history::command(&sessions, &["fork".into(), id.clone()])
                .await
                .unwrap();
            let interrupted_id = interrupted["id"].as_str().unwrap();
            let (provider, requests) = FakeProvider::scripted(
                200,
                vec![
                    FakeReply::InterruptedSummary(error),
                    FakeReply::Text("full-context reply"),
                ],
            );
            acp::run_fake_acp_turn(
                &root,
                resolved.clone(),
                interrupted_id,
                "after failed summary",
                &[],
                provider,
            )
            .await;
            let requests = requests.lock().unwrap();
            assert_eq!(requests.len(), 2);
            assert_eq!(
                serde_json::to_value(&requests[1].messages[..full.len()]).unwrap(),
                serde_json::to_value(&full).unwrap()
            );
            assert!(!sessions
                .join(format!("{interrupted_id}.context.json"))
                .exists());
            assert!(
                std::fs::read(sessions.join(format!("{interrupted_id}.jsonl")))
                    .unwrap()
                    .starts_with(&original)
            );
        }

        let (provider, compact_requests) = FakeProvider::scripted(
            200,
            vec![
                FakeReply::Text("summary of the older exchanges"),
                FakeReply::Text("resumed ACP answer"),
            ],
        );
        acp::run_fake_acp_turn(
            &root,
            resolved.clone(),
            &id,
            "ACP after compaction",
            &[],
            provider,
        )
        .await;
        {
            let requests = compact_requests.lock().unwrap();
            assert_eq!(requests.len(), 2);
            assert!(requests[0].messages[0]
                .get_all_text()
                .contains("first ACP prompt"));
            assert!(requests[0].messages[0]
                .get_all_text()
                .contains("tool output from a synthetic file"));
            let resumed = &requests[1].messages;
            assert!(resumed[0]
                .get_all_text()
                .contains("summary of the older exchanges"));
            assert!(resumed
                .iter()
                .any(|message| message.get_all_text() == "recent reply 5"));
            assert_eq!(
                resumed.last().unwrap().get_all_text(),
                "ACP after compaction"
            );
        }
        assert!(std::fs::read(&history_path).unwrap().starts_with(&original));
        assert!(sessions.join(format!("{id}.context.json")).exists());

        // A fresh ACP turn must read the same checkpoint and the intervening turn.
        let fork = history::command(&sessions, &["fork".into(), id.clone()])
            .await
            .unwrap();
        let fork_id = fork["id"].as_str().unwrap();
        for (model, system, endpoint) in [
            ("other-model", "test system prompt", None),
            ("test-model", "other prompt", None),
            (
                "test-model",
                "test system prompt",
                Some("https://example.invalid"),
            ),
        ] {
            let (provider, requests) = FakeProvider::scripted(10_000, vec![]);
            let result = memory::AlfredMemory::open(&graph, &sessions)
                .unwrap()
                .prepare_agent(
                    cersei::Agent::builder(),
                    fork_id,
                    provider,
                    fake_model_context(model, system, endpoint),
                    vec![],
                    &CancellationToken::new(),
                )
                .await;
            assert!(result.err().unwrap().to_string().contains("differs"));
            assert!(requests.lock().unwrap().is_empty());
        }
        let (provider, tui_restart_requests) =
            FakeProvider::scripted(10_000, vec![FakeReply::Text("last reply")]);
        let token = CancellationToken::new();
        let tools = acp::conversation_tools(
            &Config::default(),
            &sessions,
            "general",
            &resolved,
            clarification::Clarifications::new(|_| {}),
            &token,
        )
        .await;
        let image = acp::AcpImage {
            media_type: "image/png".into(),
            data: "aW1hZ2U=".into(),
        };
        let tui_agent = memory::AlfredMemory::open(&graph, &sessions)
            .unwrap()
            .prepare_agent(
                cersei::Agent::builder()
                    .tools(tools)
                    .working_dir(&resolved)
                    .cancel_token(token.clone()),
                fork_id,
                provider,
                fake_model_context("test-model", "test system prompt", None),
                vec![cersei::types::ContentBlock::image_base64(
                    image.media_type.clone(),
                    image.data.clone(),
                )],
                &token,
            )
            .await
            .unwrap()
            .build()
            .unwrap();
        let mut stream = std::sync::Arc::new(tui_agent).run_stream("last prompt");
        while let Some(event) = stream.next().await {
            if let cersei::AgentEvent::Error(message) = event {
                panic!("{message}");
            }
        }
        let (provider, restart_requests) =
            FakeProvider::scripted(10_000, vec![FakeReply::Text("last reply")]);
        assert!(matches!(
            acp::run_fake_acp_turn(&root, resolved, &id, "last prompt", &[image], provider).await,
            acp::RunOutcome::Completed(_)
        ));
        {
            let requests = restart_requests.lock().unwrap();
            let tui = tui_restart_requests.lock().unwrap();
            let (acp, tui) = (&requests[0], &tui[0]);
            assert_eq!(acp.model, tui.model);
            assert_eq!(acp.system, tui.system);
            assert_eq!(acp.system.as_deref(), Some("test system prompt"));
            assert_eq!(acp.max_tokens, tui.max_tokens);
            assert_eq!(acp.temperature, tui.temperature);
            assert_eq!(acp.stop_sequences, tui.stop_sequences);
            assert_eq!(format!("{:?}", acp.options), format!("{:?}", tui.options));
            assert_eq!(
                serde_json::to_value(&acp.messages).unwrap(),
                serde_json::to_value(&tui.messages).unwrap()
            );
            let tool_schemas = |request: &cersei::provider::CompletionRequest| {
                request
                    .tools
                    .iter()
                    .map(|tool| serde_json::json!([tool.name, tool.description, tool.input_schema]))
                    .collect::<Vec<_>>()
            };
            assert!(!acp.tools.is_empty());
            assert_eq!(tool_schemas(acp), tool_schemas(tui));
            let resumed = &requests[0].messages;
            assert!(resumed[0]
                .get_all_text()
                .contains("summary of the older exchanges"));
            assert!(resumed
                .iter()
                .any(|message| message.get_all_text() == "resumed ACP answer"));
            assert_eq!(resumed.last().unwrap().get_all_text(), "last prompt");
            assert_eq!(
                serde_json::to_value(&resumed[resumed.len() - 2]).unwrap()["content"][0]["source"]
                    ["data"],
                "aW1hZ2U="
            );
        }
        let shown = history::command(&sessions, &["show".into(), id.clone()])
            .await
            .unwrap();
        assert_eq!(shown["messages"][1], structured[1]);
        assert_eq!(shown["messages"][2], structured[2]);
        let tools: Vec<_> = shown["events"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|event| event["tool_use_id"] == "read-1")
            .collect();
        assert_eq!(tools.len(), 2);
        assert_eq!(tools[0]["turn_id"], tools[1]["turn_id"]);
        assert!(std::fs::read(&history_path).unwrap().starts_with(&original));
        assert_eq!(
            shown["messages"].as_array().unwrap().last().unwrap()["content"][0]["text"],
            "last reply"
        );
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn retry_first_failed_acp_turn_without_replaying_display_history() {
        let root = std::env::temp_dir().join(format!("alfred-retry-{}", uuid::Uuid::new_v4()));
        let sessions = root.join("sessions");
        let runtime = root.join("runtime");
        let cwd = root.join("tools");
        std::fs::create_dir_all(&cwd).unwrap();
        let id = history::unique_session_id(&sessions).unwrap();
        let resolved =
            history::prepare_turn(&sessions, &runtime, &id, "general", None, &cwd).unwrap();
        std::fs::write(cwd.join("fixture.txt"), "synthetic retained tool result").unwrap();
        let (provider, failed_requests) = FakeProvider::scripted(
            10_000,
            vec![
                FakeReply::Read(PathBuf::from("fixture.txt")),
                FakeReply::InterruptedSummary(false),
            ],
        );
        assert_eq!(
            acp::run_fake_acp_turn(&root, resolved.clone(), &id, "first attempt", &[], provider)
                .await,
            acp::RunOutcome::Failed,
        );
        assert_eq!(failed_requests.lock().unwrap().len(), 2);
        assert!(!sessions.join(format!("{id}.jsonl")).exists());
        let listed = history::command(&sessions, &["list".into()]).await.unwrap();
        assert_eq!(listed[0]["id"], id);
        let shown = history::command(&sessions, &["show".into(), id.clone()])
            .await
            .unwrap();
        assert_eq!(shown["messages"], serde_json::json!([]));
        assert_eq!(shown["attempts"][0]["status"], "failed");
        assert_eq!(shown["attempts"][0]["events"][0]["tool_use_id"], "read-1");
        assert_eq!(shown["attempts"][0]["events"][1]["tool_use_id"], "read-1");
        assert!(shown["attempts"][0]["events"][1]["output"]
            .as_str()
            .unwrap()
            .contains("synthetic retained tool result"));
        let sidecars = runtime.join(&id);
        std::fs::create_dir_all(&sidecars).unwrap();
        let raw = "{\"role\":\"user\",\"content\":\"first attempt\"}\n";
        std::fs::write(sidecars.join("messages.ndjson"), raw).unwrap();
        assert_eq!(
            history::prepare_turn(&sessions, &runtime, &id, "general", None, &cwd).unwrap(),
            resolved
        );
        let (provider, requests) =
            FakeProvider::scripted(10_000, vec![FakeReply::Text("recovered")]);
        assert!(matches!(
            acp::run_fake_acp_turn(&root, resolved, &id, "retry prompt", &[], provider).await,
            acp::RunOutcome::Completed(_)
        ));
        {
            let requests = requests.lock().unwrap();
            assert_eq!(requests[0].messages.len(), 1);
            assert_eq!(requests[0].messages[0].get_all_text(), "retry prompt");
        }
        assert_eq!(
            std::fs::read_to_string(sidecars.join("messages.ndjson")).unwrap(),
            raw
        );
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn legacy_tool_events_are_rendered_in_order() {
        let mut app = test_app(vec![]);
        app.messages.clear();
        app.push_history_tools(&serde_json::json!([
            {"type": "tool_request", "name": "Read", "arguments": {"file_path": "fixture"}},
            {"type": "delta", "content": "already in transcript"},
            {"type": "tool_result", "name": "Read", "output": "fixture result"}
        ]));
        assert_eq!(app.messages.len(), 2);
        assert!(matches!(app.messages[0].role, Role::Tool));
        assert!(app.messages[0].content.contains("fixture"));
        assert!(matches!(app.messages[1].role, Role::Tool));
        assert!(app.messages[1].content.contains("fixture result"));
    }

    #[tokio::test]
    async fn checkpoint_rejects_replaced_prefix_at_same_message_count() {
        use cersei::memory::Memory as _;
        let root = std::env::temp_dir().join(format!("alfred-prefix-{}", uuid::Uuid::new_v4()));
        let sessions = root.join("sessions");
        let graph = root.join("graph.db");
        let memory = memory::AlfredMemory::open(&graph, &sessions).unwrap();
        let original = [cersei::types::Message::user("original")];
        memory.store("chat", &original).await.unwrap();
        history::verify_model_context(
            &sessions,
            "chat",
            ("fake", None),
            "test-model",
            "test system prompt",
            false,
        )
        .unwrap();
        std::fs::write(
            sessions.join("chat.context.json"),
            serde_json::to_vec(&serde_json::json!({
                "covered_messages": 1,
                "summary": "fixture summary",
                "prefix_digest": history::messages_digest(&original).unwrap(),
            }))
            .unwrap(),
        )
        .unwrap();
        // Establish a valid new journal digest, isolating the checkpoint check.
        memory
            .store("chat", &[cersei::types::Message::user("modified")])
            .await
            .unwrap();
        let (provider, requests) = FakeProvider::scripted(10_000, vec![]);
        let error = memory
            .prepare_agent(
                cersei::Agent::builder(),
                "chat",
                provider,
                fake_model_context("test-model", "test system prompt", None),
                vec![],
                &CancellationToken::new(),
            )
            .await
            .err()
            .unwrap();
        assert!(error.to_string().contains("transcript prefix"), "{error}");
        assert!(requests.lock().unwrap().is_empty());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn pre_upgrade_checkpoint_with_unknown_provenance_fails_closed() {
        use cersei::memory::Memory as _;
        let root = std::env::temp_dir().join(format!("alfred-checkpoint-{}", uuid::Uuid::new_v4()));
        let sessions = root.join("sessions");
        let graph = root.join("graph.db");
        let memory = memory::AlfredMemory::open(&graph, &sessions).unwrap();
        memory
            .store("old", &[cersei::types::Message::user("original")])
            .await
            .unwrap();
        let checkpoint = sessions.join("old.context.json");
        let raw = r#"{"covered_messages":1,"summary":"unverifiable old summary"}"#;
        std::fs::write(&checkpoint, raw).unwrap();
        let transcript = std::fs::read(sessions.join("old.jsonl")).unwrap();
        let (provider, requests) = FakeProvider::scripted(10_000, vec![]);
        let result = memory
            .prepare_agent(
                cersei::Agent::builder(),
                "old",
                provider,
                fake_model_context("test-model", "test system prompt", None),
                vec![],
                &CancellationToken::new(),
            )
            .await;
        assert!(result
            .err()
            .unwrap()
            .to_string()
            .contains("no verifiable model context"));
        assert!(requests.lock().unwrap().is_empty());
        assert_eq!(std::fs::read_to_string(checkpoint).unwrap(), raw);
        assert_eq!(
            std::fs::read(sessions.join("old.jsonl")).unwrap(),
            transcript
        );
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn image_attachments_validate_files_and_preserve_bytes() {
        let root = std::env::temp_dir().join(format!("alfred-image-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let path = root.join("example.png");
        let bytes = base64::engine::general_purpose::STANDARD.decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aF9sAAAAASUVORK5CYII=").unwrap();
        std::fs::write(&path, &bytes).unwrap();
        let image = load_image(&path).unwrap();
        assert_eq!(image.media_type, "image/png");
        assert_eq!(
            base64::engine::general_purpose::STANDARD
                .decode(image.data)
                .unwrap(),
            bytes
        );
        std::fs::write(&path, b"not an image").unwrap();
        assert!(load_image(&path).is_err());
        assert!(load_image(&root.join("missing.png")).is_err());
        assert!(load_image(&root.join("script.txt")).is_err());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn slash_suggestions_include_builtins_and_skills() {
        let skills = vec![skill("debug", "Debug a failure")];
        let suggestions = slash_suggestions("/", &skills);
        assert!(suggestions.iter().any(|item| item.starts_with("/skills")));
        assert!(suggestions.iter().any(|item| item.starts_with("/debug")));

        let filtered = slash_suggestions("/de", &skills);
        assert!(filtered.iter().any(|item| item.starts_with("/debug")));
        assert!(filtered.iter().any(|item| item.starts_with("/delete")));
    }

    #[test]
    fn tab_completion_extends_unique_and_shared_prefixes() {
        let skills = vec![skill("debug", "Debug"), skill("deploy", "Deploy")];
        assert_eq!(
            complete_slash_input("/deb", &skills).as_deref(),
            Some("/debug ")
        );
        assert_eq!(complete_slash_input("/d", &skills).as_deref(), Some("/de"));
    }

    #[test]
    fn truncation_marks_long_tool_output() {
        let output = "x".repeat(MAX_TOOL_DISPLAY_CHARS + 10);
        let truncated = truncate_chars(&output, MAX_TOOL_DISPLAY_CHARS);
        assert!(truncated.ends_with("(truncated)"));
        assert!(truncated.len() < output.len());
    }

    #[test]
    fn tool_activity_breaks_the_assistant_stream() {
        let mut app = test_app(Vec::new());
        app.append_assistant_chunk("before".to_string());
        app.push_tool_start("Bash", &serde_json::json!({"command": "ls"}));
        app.append_assistant_chunk("after".to_string());

        assert_eq!(app.messages.len(), 4);
        assert_eq!(app.messages[1].content, "before");
        assert!(matches!(app.messages[2].role, Role::Tool));
        assert_eq!(app.messages[3].content, "after");
    }

    #[test]
    fn history_recall_restores_the_draft() {
        let mut app = test_app(Vec::new());
        app.push_user("first".to_string());
        app.push_user("second".to_string());
        app.input = "draft".to_string();

        app.recall_previous();
        assert_eq!(app.input, "second");
        app.recall_previous();
        assert_eq!(app.input, "first");
        app.recall_next();
        assert_eq!(app.input, "second");
        app.recall_next();
        assert_eq!(app.input, "draft");
    }

    #[test]
    fn cancellation_stays_active_until_the_agent_finishes() {
        let mut app = test_app(Vec::new());
        let (run_id, _token) = app.start_run();

        assert!(app.request_cancel());
        assert!(app.is_running());
        assert!(app.is_cancelling());

        app.finish_run(run_id);
        assert!(!app.is_running());
        assert!(!app.is_cancelling());
        assert!(app.messages.last().unwrap().content.contains("cancelled"));
    }

    #[test]
    fn new_conversation_preserves_previous_selection_if_reservation_fails() {
        let mut app = test_app(vec![skill("debug", "Debug")]);
        app.push_user("previous message".into());
        let previous = app.session_id.clone();
        let root = std::env::temp_dir().join(format!("alfred-new-{}", uuid::Uuid::new_v4()));
        std::fs::write(&root, "").unwrap();
        app.clear_conversation_in(&root);
        assert_eq!(app.session_id, previous);
        assert!(app
            .messages
            .iter()
            .any(|message| message.content == "previous message"));
        std::fs::remove_file(&root).unwrap();
        app.clear_conversation_in(&root);
        assert_ne!(app.session_id, previous);
        assert_eq!(app.messages.len(), 1);
        assert!(matches!(app.messages[0].role, Role::System));
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn unknown_commands_are_reported_without_starting_a_run() {
        let mut app = test_app(vec![skill("debug", "Debug")]);
        let (tx, _rx) = mpsc::channel(4);

        let handled = handle_chat_submit(&mut app, "/nope", &tx);
        assert_eq!(handled, Some(false));
        assert!(app.active_run.is_none());
        assert!(app.messages[1].content.contains("Unknown command"));
    }

    #[tokio::test]
    async fn tui_resume_preserves_tool_metadata_rename_delete_restore_and_restart_context() {
        use cersei::memory::Memory as _;
        let root = std::env::temp_dir().join(format!("alfred-tui-hist-{}", uuid::Uuid::new_v4()));
        let sessions = root.join("sessions");
        std::fs::create_dir_all(&sessions).unwrap();

        let original_messages = vec![
            cersei::types::Message::user("Read README.md"),
            cersei::types::Message::assistant_blocks(vec![
                cersei::types::ContentBlock::Text {
                    text: "Reading file.".into(),
                },
                cersei::types::ContentBlock::ToolUse {
                    id: "tu_42".into(),
                    name: "Read".into(),
                    input: serde_json::json!({"path": "README.md"}),
                },
            ]),
            cersei::types::Message::user_blocks(vec![cersei::types::ContentBlock::ToolResult {
                tool_use_id: "tu_42".into(),
                content: cersei::types::ToolResultContent::Text("# Alfred".into()),
                is_error: Some(false),
            }]),
            cersei::types::Message::assistant("README describes Alfred."),
        ];
        let memory =
            memory::AlfredMemory::open_scoped(&root.join("graph.db"), &sessions, "general")
                .unwrap();
        memory
            .store("shared-conv-1", &original_messages)
            .await
            .unwrap();
        let saved_bytes = std::fs::read(sessions.join("shared-conv-1.jsonl")).unwrap();

        // Simulate fresh TUI restart: browse, resume, verify tool metadata & prompt recall.
        let mut app = test_app(Vec::new());
        assert!(handle_history_submit_in(&mut app, "/chats", &sessions).await);
        assert!(app
            .messages
            .last()
            .unwrap()
            .content
            .contains("shared-conv-1"));

        let previous = app.session_id.clone();
        app.project_root = root.clone();
        assert!(handle_history_submit_in(&mut app, "/resume shared-conv-1", &sessions).await);
        assert_eq!(app.session_id, previous);
        assert!(
            handle_history_submit_in(&mut app, "/resume shared-conv-1 --cwd .", &sessions).await
        );
        assert_eq!(app.session_id, "shared-conv-1");
        assert_eq!(app.session_title.as_deref(), Some("Read README.md"));
        assert_eq!(app.history, vec!["Read README.md".to_string()]);
        assert!(app
            .messages
            .iter()
            .any(|m| matches!(m.role, Role::Tool) && m.content.contains("🔧 Read")));
        assert!(app
            .messages
            .iter()
            .any(|m| matches!(m.role, Role::Tool) && m.content.contains("✅ Read")));
        assert!(app
            .messages
            .iter()
            .any(|m| matches!(m.role, Role::Assistant) && m.content == "README describes Alfred."));

        // Rename updates both in-memory title and backend metadata without altering .jsonl.
        assert!(handle_history_submit_in(&mut app, "/rename README Walkthrough", &sessions).await);
        assert_eq!(app.session_title.as_deref(), Some("README Walkthrough"));
        assert_eq!(
            std::fs::read(sessions.join("shared-conv-1.jsonl")).unwrap(),
            saved_bytes
        );

        // Failed navigations preserve prior selection, title, workspace, and history!
        std::fs::write(sessions.join("broken.jsonl"), "{corrupt\n").unwrap();
        for bad_cmd in [
            "/resume",
            "/resume does-not-exist",
            "/resume ../escape",
            "/resume broken",
            "/workspace nonexistent",
        ] {
            assert!(handle_history_submit_in(&mut app, bad_cmd, &sessions).await);
            assert_eq!(app.session_id, "shared-conv-1");
            assert_eq!(app.session_title.as_deref(), Some("README Walkthrough"));
            assert_eq!(app.workspace_id, "general");
            assert_eq!(app.history, vec!["Read README.md".to_string()]);
        }

        // New Chat allocates a fresh identity and never overwrites saved history.
        let prev_id = app.session_id.clone();
        app.clear_conversation_in(&sessions);
        assert_ne!(app.session_id, prev_id);
        assert!(app.session_title.is_none());
        assert!(app.history.is_empty());
        assert_eq!(
            std::fs::read(sessions.join("shared-conv-1.jsonl")).unwrap(),
            saved_bytes
        );

        // Recoverable deletion by ID, browse deleted, block resume while deleted, then restore and resume.
        assert!(handle_history_submit_in(&mut app, "/delete shared-conv-1", &sessions).await);
        let delete_notice = app.messages.last().unwrap().content.clone();
        assert!(delete_notice.contains("/restore shared-conv-1"));
        assert!(!delete_notice.contains("\"shared-conv-1\""));

        assert!(handle_history_submit_in(&mut app, "/chats deleted", &sessions).await);
        assert!(app
            .messages
            .last()
            .unwrap()
            .content
            .contains("shared-conv-1 [deleted]"));

        let pre_failed_id = app.session_id.clone();
        assert!(handle_history_submit_in(&mut app, "/resume shared-conv-1", &sessions).await);
        assert_eq!(app.session_id, pre_failed_id);

        assert!(handle_history_submit_in(&mut app, "/restore shared-conv-1", &sessions).await);
        assert!(handle_history_submit_in(&mut app, "/resume shared-conv-1", &sessions).await);
        assert_eq!(app.session_id, "shared-conv-1");
        assert_eq!(app.session_title.as_deref(), Some("README Walkthrough"));

        // Fresh AlfredMemory (after restart) loads the exact same model context.
        let restarted_memory =
            memory::AlfredMemory::open_scoped(&root.join("graph.db"), &sessions, "general")
                .unwrap();
        let reloaded = restarted_memory.load("shared-conv-1").await.unwrap();
        assert_eq!(
            serde_json::to_value(&reloaded).unwrap(),
            serde_json::to_value(&original_messages).unwrap()
        );

        drop(memory);
        drop(restarted_memory);
        std::fs::remove_dir_all(root).unwrap();
    }
}
