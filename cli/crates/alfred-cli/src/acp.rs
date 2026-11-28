use std::io::{self, Write};
use std::path::PathBuf;
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio_util::sync::CancellationToken;

use alfred_tools::config::Config;
use anyhow::Result;
use serde::{Deserialize, Serialize};

const ACP_VERSION: &str = "4";
const DEFAULT_SYSTEM_PROMPT: &str = include_str!("../../../../prompts/SOUL.md");

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "type")]
enum AcpClientMessage {
    #[serde(rename = "session.start")]
    SessionStart {
        session_id: String,
        cwd: Option<String>,
        #[serde(default = "default_workspace")]
        workspace_id: String,
    },
    #[serde(rename = "prompt.send")]
    PromptSend {
        prompt: String,
        revision: Option<String>,
        #[serde(default)]
        images: Vec<AcpImage>,
    },
    #[serde(rename = "question.answer")]
    QuestionAnswer {
        question_id: String,
        answer: Option<String>,
    },
    #[serde(rename = "session.cancel")]
    SessionCancel,
    #[serde(rename = "session.close")]
    SessionClose,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AcpImage {
    pub media_type: String,
    pub data: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
enum AcpServerEvent {
    Meta {
        session_id: String,
        cwd: String,
        backend: String,
        transport: String,
        version: String,
        revision: String,
    },
    TurnAccepted {
        turn_id: String,
    },
    Delta {
        content: String,
    },
    ToolRequest {
        tool_use_id: String,
        name: String,
        arguments: serde_json::Value,
    },
    ToolResult {
        tool_use_id: String,
        name: String,
        output: String,
        is_error: bool,
    },
    Artifact {
        label: String,
        path: Option<String>,
        url: Option<String>,
    },
    Question {
        question_id: String,
        question: String,
        choices: Vec<String>,
    },
    QuestionError {
        message: String,
    },
    State {
        status: String,
    },
    Done {
        result: String,
        #[serde(skip_serializing_if = "Option::is_none")]
        revision: Option<String>,
    },
    Error {
        message: String,
        exit_code: Option<i32>,
    },
}

impl AcpServerEvent {
    fn emit(&self) {
        let line = serde_json::to_string(self).expect("acp event serializes");
        println!("{}", line);
        io::stdout().flush().ok();
    }
}

pub async fn run_acp(cwd: Option<PathBuf>) -> Result<()> {
    let config = Config::load().await.unwrap_or_default();
    let api_key = match std::env::var("OPENROUTER_API_KEY")
        .ok()
        .or(config.openrouter_api_key.clone())
    {
        Some(key) if !key.is_empty() => key,
        _ => {
            AcpServerEvent::Error {
                message: "No OpenRouter API key found. Set OPENROUTER_API_KEY or configure it."
                    .to_string(),
                exit_code: Some(1),
            }
            .emit();
            std::process::exit(1);
        }
    };

    serve(BufReader::new(tokio::io::stdin()), api_key, cwd).await
}

// Read control messages concurrently with the agent. Never start a second agent
// until the previous worker has yielded, including a tool still cancelling.
async fn serve(
    reader: impl tokio::io::AsyncBufRead + Unpin,
    api_key: String,
    cwd_override: Option<PathBuf>,
) -> Result<()> {
    // Relative-path tools consult the process cwd. Resolve storage paths once
    // against the launch directory before changing cwd for a session.
    let launch_dir = std::env::current_dir()?;
    let (db_path, sessions_dir) = memory_paths();
    let db_path = std::path::absolute(db_path)?;
    let sessions_dir = std::path::absolute(sessions_dir)?;
    let runtime = std::path::absolute(crate::history::runtime_sessions_dir())?;
    crate::history::import_runtime_catalog(&sessions_dir)?;
    let mut lines = reader.lines();
    let mut session: Option<ActiveSession> = None;
    let mut running: Option<(
        CancellationToken,
        tokio::task::JoinHandle<RunOutcome>,
        std::sync::Arc<crate::clarification::Clarifications>,
    )> = None;
    loop {
        tokio::select! {
            biased;
            outcome = async { (&mut running.as_mut().unwrap().1).await }, if running.is_some() => {
                running.take();
                let (result, revision) = match outcome {
                    Ok(RunOutcome::Failed) => ("failed", None),
                    Ok(RunOutcome::Completed(revision)) => ("completed", Some(revision)),
                    Ok(RunOutcome::Cancelled) => ("cancelled", None),
                    Err(error) => {
                        AcpServerEvent::Error {
                            message: format!("Agent worker failed: {error}"), exit_code: None,
                        }.emit();
                        ("failed", None)
                    }
                };
                AcpServerEvent::Done { result: result.into(), revision }.emit();
            }
            line = lines.next_line() => {
                let Some(line) = line? else { break };
                if line.trim().is_empty() { continue; }
                let message = match serde_json::from_str::<AcpClientMessage>(&line) {
                    Ok(message) => message,
                    Err(error) => {
                        AcpServerEvent::Error {
                            message: format!("Invalid ACP message: {error}"), exit_code: None,
                        }.emit();
                        continue;
                    }
                };
                match message {
                    AcpClientMessage::QuestionAnswer { question_id, answer } => {
                        let result = running.as_ref().ok_or_else(|| "No active run".to_string())
                            .and_then(|(_, _, questions)| questions.answer(&question_id, answer));
                        if let Err(message) = result { AcpServerEvent::QuestionError { message }.emit(); }
                    }
                    AcpClientMessage::SessionCancel => {
                        if let Some((token, _, _)) = &running {
                            token.cancel();
                            AcpServerEvent::State { status: "cancelling".into() }.emit();
                        }
                    }
                    AcpClientMessage::SessionClose => break,
                    _ if running.is_some() => {
                        AcpServerEvent::State { status: "busy".into() }.emit();
                    }
                    AcpClientMessage::SessionStart { session_id, cwd, workspace_id } => {
                        session = None;
                        if !crate::memory::valid_id(&session_id) {
                            AcpServerEvent::Error {
                                message: "Invalid session identity".into(), exit_code: None,
                            }.emit();
                            continue;
                        }
                        let requested = cwd.map(PathBuf::from).or_else(|| cwd_override.clone())
                            .map(|directory| launch_dir.join(directory));
                        let (resolved_cwd, revision) = match crate::history::lock(&sessions_dir, &session_id)
                            .and_then(|_lock| {
                                let directory = crate::history::prepare_turn(
                                    &sessions_dir, &runtime, &session_id,
                                    &workspace_id, requested.as_deref(), &launch_dir,
                                )?;
                                std::env::set_current_dir(&directory)?;
                                let revision = crate::history::revision(&sessions_dir, &session_id)?;
                                Ok((directory, revision))
                            })
                        {
                            Ok(selection) => selection,
                            Err(error) => {
                                AcpServerEvent::Error { message: error.to_string(), exit_code: None }.emit();
                                continue;
                            }
                        };
                        AcpServerEvent::Meta {
                            session_id: session_id.clone(), cwd: resolved_cwd.display().to_string(),
                            backend: "alfred-cli".into(), transport: "acp".into(),
                            version: ACP_VERSION.into(), revision: revision.clone(),
                        }.emit();
                        session = Some(ActiveSession { session_id, cwd: resolved_cwd, api_key: api_key.clone(), workspace_id, revision: Some(revision) });
                    }
                    AcpClientMessage::PromptSend { prompt, images, revision } => {
                        if let Some(session) = session.take() {
                            if revision != session.revision {
                                AcpServerEvent::Error {
                                    message: "Prompt revision does not match the selected conversation. Reload it before sending.".into(),
                                    exit_code: None,
                                }.emit();
                                continue;
                            }
                            let token = CancellationToken::new();
                            let worker_token = token.clone();
                            let questions = crate::clarification::Clarifications::new(|question| {
                                AcpServerEvent::Question { question_id: question.question_id,
                                    question: question.question, choices: question.choices }.emit();
                            });
                            let worker_questions = questions.clone();
                            let paths = (db_path.clone(), sessions_dir.clone());
                            let worker = tokio::spawn(async move {
                                run_agent_loop(&session, &prompt, &images, worker_token, worker_questions, paths).await
                            });
                            running = Some((token, worker, questions));
                        } else {
                            AcpServerEvent::Error {
                                message: "No active session. Send session.start first.".into(), exit_code: None,
                            }.emit();
                        }
                    }
                }
            }
        }
    }
    if let Some((token, worker, _)) = running {
        token.cancel();
        // Do not detach a tool task when its client disconnects.
        let _ = worker.await;
        AcpServerEvent::Done {
            result: "cancelled".into(),
            revision: None,
        }
        .emit();
    }
    Ok(())
}

#[derive(Debug, PartialEq)]
pub(crate) enum RunOutcome {
    Completed(String),
    Cancelled,
    Failed,
}

#[derive(Clone)]

struct ActiveSession {
    session_id: String,
    cwd: PathBuf,
    api_key: String,
    workspace_id: String,
    revision: Option<String>,
}

async fn run_agent_loop(
    session: &ActiveSession,
    prompt: &str,
    images: &[AcpImage],
    token: CancellationToken,
    questions: std::sync::Arc<crate::clarification::Clarifications>,
    paths: (PathBuf, PathBuf),
) -> RunOutcome {
    let config = Config::load().await.unwrap_or_default();
    let system_prompt = alfred_tools::config::load_system_prompt()
        .await
        .unwrap_or_else(|| DEFAULT_SYSTEM_PROMPT.to_string());
    let (provider, model_context) =
        match crate::openrouter_provider(&session.api_key, system_prompt) {
            Ok(provider) => provider,
            Err(error) => {
                AcpServerEvent::Error {
                    message: format!("Failed to initialize provider: {error}"),
                    exit_code: None,
                }
                .emit();
                return RunOutcome::Failed;
            }
        };
    run_turn(
        session,
        prompt,
        images,
        token,
        questions,
        TurnEnvironment {
            config,
            provider,
            model_context,
            memory_paths: paths,
        },
    )
    .await
}

struct TurnEnvironment {
    config: Config,
    provider: Box<dyn cersei::provider::Provider>,
    model_context: crate::memory::ModelContext,
    memory_paths: (PathBuf, PathBuf),
}

async fn run_turn(
    session: &ActiveSession,
    prompt: &str,
    images: &[AcpImage],
    token: CancellationToken,
    questions: std::sync::Arc<crate::clarification::Clarifications>,
    environment: TurnEnvironment,
) -> RunOutcome {
    let TurnEnvironment {
        config,
        provider,
        model_context,
        memory_paths: (db_path, sessions_dir),
    } = environment;
    let _run_lock = match crate::history::lock(&sessions_dir, &session.session_id) {
        Ok(lock) => lock,
        Err(error) => {
            AcpServerEvent::Error {
                message: error.to_string(),
                exit_code: None,
            }
            .emit();
            return RunOutcome::Failed;
        }
    };
    if let Some(selected) = &session.revision {
        if let Err(error) =
            crate::history::check_revision(&sessions_dir, &session.session_id, selected)
        {
            AcpServerEvent::Error {
                message: error.to_string(),
                exit_code: None,
            }
            .emit();
            return RunOutcome::Failed;
        }
    }
    if !dunce::canonicalize(&session.cwd).is_ok_and(|path| path == session.cwd && path.is_dir()) {
        AcpServerEvent::Error {
            message: format!(
                "Working directory is unavailable: {}",
                session.cwd.display()
            ),
            exit_code: None,
        }
        .emit();
        return RunOutcome::Failed;
    }
    if let Err(error) = crate::memory::ensure_supported_provider(provider.as_ref()) {
        AcpServerEvent::Error {
            message: error.to_string(),
            exit_code: None,
        }
        .emit();
        return RunOutcome::Failed;
    }
    let memory = match crate::memory::AlfredMemory::open_scoped(
        &db_path,
        &sessions_dir,
        &session.workspace_id,
    ) {
        Ok(memory) => memory,
        Err(e) => {
            AcpServerEvent::Error {
                message: format!("Failed to open AlfredMemory: {e}"),
                exit_code: None,
            }
            .emit();
            return RunOutcome::Failed;
        }
    };

    let images = images
        .iter()
        .map(|image| {
            cersei::types::ContentBlock::image_base64(image.media_type.clone(), image.data.clone())
        })
        .collect();
    let builder = cersei::Agent::builder()
        .working_dir(&session.cwd)
        .cancel_token(token.clone());
    let attempt_id = uuid::Uuid::new_v4();
    let agent_builder = match memory
        .with_attempt(attempt_id)
        .prepare_agent(
            builder,
            &session.session_id,
            provider,
            model_context,
            images,
            &token,
        )
        .await
    {
        Ok(builder) => builder,
        Err(cersei::types::CerseiError::Cancelled) => return RunOutcome::Cancelled,
        Err(error) => {
            AcpServerEvent::Error {
                message: error.to_string(),
                exit_code: None,
            }
            .emit();
            return RunOutcome::Failed;
        }
    };

    let tools = conversation_tools(
        &config,
        &sessions_dir,
        &session.workspace_id,
        &session.cwd,
        questions,
        &token,
    )
    .await;
    let agent = match agent_builder.tools(tools).build() {
        Ok(agent) => agent,
        Err(e) => {
            AcpServerEvent::Error {
                message: format!("Failed to build agent: {e}"),
                exit_code: None,
            }
            .emit();
            return RunOutcome::Failed;
        }
    };

    if token.is_cancelled() {
        return RunOutcome::Cancelled;
    }
    let mut attempt = match crate::history::Attempt::start(
        &sessions_dir,
        &session.session_id,
        prompt,
        attempt_id,
    ) {
        Ok(attempt) => attempt,
        Err(error) => {
            AcpServerEvent::Error {
                message: error.to_string(),
                exit_code: None,
            }
            .emit();
            return RunOutcome::Failed;
        }
    };
    AcpServerEvent::TurnAccepted {
        turn_id: attempt.id(),
    }
    .emit();
    let agent = std::sync::Arc::new(agent);
    let mut stream = agent.run_stream(prompt);

    let mut cancel_sent = false;
    loop {
        tokio::select! {
            _ = token.cancelled(), if !cancel_sent => {
                stream.cancel();
                cancel_sent = true;
            }
            event = stream.next() => match event {
                Some(cersei::AgentEvent::TextDelta(content)) => AcpServerEvent::Delta { content }.emit(),
                Some(cersei::AgentEvent::ToolStart { name, input, id }) => {
                    if let Err(error) = attempt.record(
                        serde_json::json!({
                            "type": "tool_request",
                            "name": &name,
                            "tool_use_id": &id,
                            "arguments": &input,
                        }),
                    ) {
                        cancel_and_drain(&token, &mut stream).await;
                        AcpServerEvent::Error { message: error.to_string(), exit_code: None }.emit();
                        return RunOutcome::Failed;
                    }
                    AcpServerEvent::ToolRequest { tool_use_id: id, name, arguments: input }.emit();
                }
                Some(cersei::AgentEvent::ToolEnd { name, result, is_error, id, .. }) => {
                    if let Err(error) = attempt.record(
                        serde_json::json!({
                            "type": "tool_result",
                            "name": &name,
                            "tool_use_id": &id,
                            "output": &result,
                            "is_error": is_error,
                        }),
                    ) {
                        cancel_and_drain(&token, &mut stream).await;
                        AcpServerEvent::Error { message: error.to_string(), exit_code: None }.emit();
                        return RunOutcome::Failed;
                    }
                    AcpServerEvent::ToolResult { tool_use_id: id, name, output: result, is_error }.emit();
                }
                Some(cersei::AgentEvent::Error(message)) => {
                    if token.is_cancelled() {
                        let _ = attempt.finish("cancelled");
                        return RunOutcome::Cancelled;
                    }
                    AcpServerEvent::Error { message, exit_code: None }.emit();
                    return RunOutcome::Failed;
                }
                Some(cersei::AgentEvent::Complete(_)) => {
                    attempt.record_completion();
                    return match crate::history::revision(&sessions_dir, &session.session_id) {
                        Ok(revision) => RunOutcome::Completed(revision),
                        Err(error) => {
                            AcpServerEvent::Error { message: error.to_string(), exit_code: None }.emit();
                            RunOutcome::Failed
                        }
                    };
                }
                None => {
                    if token.is_cancelled() {
                        let _ = attempt.finish("cancelled");
                        return RunOutcome::Cancelled;
                    }
                    AcpServerEvent::Error {
                        message: "Agent stream ended without completion".into(), exit_code: None,
                    }.emit();
                    return RunOutcome::Failed;
                }
                Some(_) => {}
            }
        }
    }
}

pub(crate) async fn cancel_and_drain(token: &CancellationToken, stream: &mut cersei::AgentStream) {
    token.cancel();
    stream.cancel();
    while stream.next().await.is_some() {}
}

struct WorkingDirectoryTool {
    inner: Box<dyn cersei::tools::Tool>,
    fields: &'static [&'static str],
}

#[async_trait::async_trait]
impl cersei::tools::Tool for WorkingDirectoryTool {
    fn name(&self) -> &str {
        self.inner.name()
    }
    fn description(&self) -> &str {
        self.inner.description()
    }
    fn input_schema(&self) -> serde_json::Value {
        self.inner.input_schema()
    }
    fn permission_level(&self) -> cersei::tools::PermissionLevel {
        self.inner.permission_level()
    }
    fn category(&self) -> cersei::tools::ToolCategory {
        self.inner.category()
    }

    async fn execute(
        &self,
        mut input: serde_json::Value,
        ctx: &cersei::tools::ToolContext,
    ) -> cersei::tools::ToolResult {
        for field in self.fields {
            if let Some(value) = input.get_mut(field) {
                if let Some(path) = value.as_str().filter(|path| !path.is_empty()) {
                    if std::path::Path::new(path).is_relative() {
                        let path = ctx.working_dir.join(path);
                        let Some(path) = path.to_str() else {
                            return cersei::tools::ToolResult::error(
                                "Tool path must be valid UTF-8",
                            );
                        };
                        *value = serde_json::json!(path);
                    }
                }
            }
        }
        self.inner.execute(input, ctx).await
    }
}

pub(crate) fn coding_tools() -> Vec<Box<dyn cersei::tools::Tool>> {
    cersei::tools::coding()
        .into_iter()
        .map(|inner| {
            let fields: &'static [&'static str] = match inner.name() {
                "Read" | "Write" | "MultiEdit" => &["file_path"],
                "Edit" => &["file_path", "filePath", "path", "file"],
                "NotebookEdit" => &["notebook_path"],
                "Glob" | "Grep" => &["path"],
                _ => return inner,
            };
            Box::new(WorkingDirectoryTool { inner, fields }) as Box<dyn cersei::tools::Tool>
        })
        .collect()
}

pub(crate) async fn conversation_tools(
    config: &Config,
    sessions_dir: &std::path::Path,
    workspace_id: &str,
    cwd: &std::path::Path,
    questions: std::sync::Arc<crate::clarification::Clarifications>,
    token: &CancellationToken,
) -> Vec<Box<dyn cersei::tools::Tool>> {
    let mut tools = coding_tools();
    tools.push(Box::new(crate::clarification::AskUser {
        control: questions,
        token: token.clone(),
    }));
    tools.push(Box::new(crate::history::KnowledgeSearch {
        root: sessions_dir.to_path_buf(),
        workspace: workspace_id.into(),
    }));
    tools.push(Box::new(
        cersei::tools::skill_tool::SkillTool::new()
            .with_project_root(cwd)
            .with_extra_path(cwd.join("skills")),
    ));
    if let Some(mcp_tool) = crate::mcp_bridge::connect_tool(&config.mcp_servers).await {
        tools.push(mcp_tool);
    }

    tools
}

#[cfg(test)]
pub(crate) async fn run_fake_acp_turn(
    state_root: &std::path::Path,
    cwd: PathBuf,
    id: &str,
    prompt: &str,
    images: &[AcpImage],
    provider: Box<dyn cersei::provider::Provider>,
) -> RunOutcome {
    run_turn(
        &ActiveSession {
            session_id: id.into(),
            cwd,
            api_key: String::new(),
            workspace_id: "general".into(),
            revision: None,
        },
        prompt,
        images,
        CancellationToken::new(),
        crate::clarification::Clarifications::new(|_| {}),
        TurnEnvironment {
            config: Config::default(),
            provider,
            model_context: crate::memory::ModelContext {
                model: "test-model".into(),
                system_prompt: "test system prompt".into(),
                endpoint: None,
            },
            memory_paths: (state_root.join("graph.db"), state_root.join("sessions")),
        },
    )
    .await
}

fn memory_paths() -> (PathBuf, PathBuf) {
    let home = std::env::var("HOME").unwrap_or_else(|_| ".".to_string());
    let alfred_config_dir = PathBuf::from(home).join(".config").join("alfred");
    (
        alfred_config_dir.join("graph.db"),
        crate::history::sessions_dir(),
    )
}

fn default_workspace() -> String {
    "general".into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prompt_send_accepts_images_and_defaults_to_empty() {
        let without_images: AcpClientMessage =
            serde_json::from_str(r#"{"type":"prompt.send","prompt":"hello"}"#).unwrap();
        match without_images {
            AcpClientMessage::PromptSend { prompt, images, .. } => {
                assert_eq!(prompt, "hello");
                assert!(images.is_empty());
            }
            _ => panic!("expected prompt.send"),
        }

        let with_images: AcpClientMessage = serde_json::from_str(
            r#"{"type":"prompt.send","prompt":"look","images":[{"media_type":"image/png","data":"YWJj"}]}"#,
        )
        .unwrap();
        match with_images {
            AcpClientMessage::PromptSend { images, .. } => {
                assert_eq!(images.len(), 1);
                assert_eq!(images[0].media_type, "image/png");
                assert_eq!(images[0].data, "YWJj");
            }
            _ => panic!("expected prompt.send"),
        }
    }
}
