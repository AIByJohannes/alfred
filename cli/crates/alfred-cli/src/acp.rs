use std::io::{self, Write};
use std::path::PathBuf;
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio_util::sync::CancellationToken;

use alfred_tools::config::Config;
use anyhow::Result;
use cersei::memory::Memory as _;
use serde::{Deserialize, Serialize};

const ACP_VERSION: &str = "1";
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
        #[serde(default)]
        model: Option<String>,
    },
    #[serde(rename = "prompt.send")]
    PromptSend {
        prompt: String,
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
    },
    Delta {
        content: String,
    },
    ToolRequest {
        name: String,
        arguments: serde_json::Value,
    },
    ToolResult {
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

// Limit same-UID tool access to the ACP process via ptrace and procfs.
#[cfg(target_os = "linux")]
fn protect_provider_process() -> io::Result<()> {
    // SAFETY: PR_SET_DUMPABLE takes an integer and no pointers.
    if unsafe { libc::prctl(libc::PR_SET_DUMPABLE, 0usize, 0usize, 0usize, 0usize) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

// Read exactly one private JSON string before ordinary ACP frames. Never log the input.
async fn read_provider_key(reader: &mut (impl tokio::io::AsyncBufRead + Unpin)) -> Result<String> {
    let mut line = String::new();
    reader.read_line(&mut line).await?;
    let key: String =
        serde_json::from_str(&line).map_err(|_| anyhow::anyhow!("Invalid provider key frame"))?;
    anyhow::ensure!(!key.trim().is_empty(), "Missing provider key");
    Ok(key)
}

pub async fn run_acp(cwd: Option<PathBuf>) -> Result<()> {
    if let Some(ref dir) = cwd {
        std::env::set_current_dir(dir)?;
    }

    let mut reader = BufReader::new(tokio::io::stdin());
    if std::env::var_os("ALFRED_ACP_KEY_STDIN").is_some() {
        #[cfg(target_os = "linux")]
        protect_provider_process()?;
        let key = read_provider_key(&mut reader).await?;
        return serve(reader, key).await;
    }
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

    serve(reader, api_key).await
}

// Read control messages concurrently with the agent. Never start a second agent
// until the previous worker has yielded, including a tool still cancelling.
async fn serve(reader: impl tokio::io::AsyncBufRead + Unpin, api_key: String) -> Result<()> {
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
                let (token, _, _) = running.take().unwrap();
                let result = match outcome {
                    Ok(RunOutcome::Failed) => "failed",
                    Ok(_) if token.is_cancelled() => "cancelled",
                    Ok(RunOutcome::Completed) => "completed",
                    Ok(RunOutcome::Cancelled) => "cancelled",
                    Err(error) => {
                        AcpServerEvent::Error {
                            message: format!("Agent worker failed: {error}"), exit_code: None,
                        }.emit();
                        "failed"
                    }
                };
                AcpServerEvent::Done { result: result.into() }.emit();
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
                    AcpClientMessage::SessionStart { session_id, cwd, workspace_id, model } => {
                        if !crate::memory::valid_id(&session_id) {
                            AcpServerEvent::Error {
                                message: "Invalid session identity".into(), exit_code: None,
                            }.emit();
                            continue;
                        }
                        let resolved_cwd = cwd.map(PathBuf::from)
                            .unwrap_or(std::env::current_dir()?);
                        if !resolved_cwd.is_dir() {
                            AcpServerEvent::Error {
                                message: "Working directory does not exist".into(), exit_code: None,
                            }.emit();
                            continue;
                        }
                        if let Err(error) = crate::history::bind(&crate::history::sessions_dir(), &session_id, &workspace_id) {
                            AcpServerEvent::Error { message: error.to_string(), exit_code: None }.emit();
                            continue;
                        }
                        AcpServerEvent::Meta {
                            session_id: session_id.clone(), cwd: resolved_cwd.display().to_string(),
                            backend: "alfred-cli".into(), transport: "acp".into(),
                            version: ACP_VERSION.into(),
                        }.emit();
                        session = Some(ActiveSession {
                            session_id,
                            cwd: resolved_cwd,
                            api_key: api_key.clone(),
                            workspace_id,
                            model,
                        });
                    }
                    AcpClientMessage::PromptSend { prompt, images } => {
                        if let Some(session) = session.clone() {
                            let token = CancellationToken::new();
                            let worker_token = token.clone();
                            let questions = crate::clarification::Clarifications::new(|question| {
                                AcpServerEvent::Question { question_id: question.question_id,
                                    question: question.question, choices: question.choices }.emit();
                            });
                            let worker_questions = questions.clone();
                            let worker = tokio::spawn(async move {
                                run_agent_loop(&session, &prompt, &images, worker_token, worker_questions).await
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
        }
        .emit();
    }
    Ok(())
}

#[derive(Debug, PartialEq)]
enum RunOutcome {
    Completed,
    Cancelled,
    Failed,
}

#[derive(Clone)]

struct ActiveSession {
    session_id: String,
    cwd: PathBuf,
    api_key: String,
    workspace_id: String,
    model: Option<String>,
}

async fn run_agent_loop(
    session: &ActiveSession,
    prompt: &str,
    images: &[AcpImage],
    token: CancellationToken,
    questions: std::sync::Arc<crate::clarification::Clarifications>,
) -> RunOutcome {
    let _run_lock = match crate::history::lock(&crate::history::sessions_dir(), &session.session_id)
    {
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

    let config = Config::load().await.unwrap_or_default();

    let system_prompt = alfred_tools::config::load_system_prompt()
        .await
        .unwrap_or_else(|| DEFAULT_SYSTEM_PROMPT.to_string());

    let model_plan = crate::models::resolve_runtime_model_plan(session.model.as_deref(), &config);
    // Cersei reads the key synchronously during construction. Tools must never inherit it.
    std::env::set_var("OPENROUTER_API_KEY", &session.api_key);
    let provider_result = crate::models::build_provider(&model_plan);
    std::env::remove_var("OPENROUTER_API_KEY");
    let (provider, resolved_model) = match provider_result {
        Ok(provider) => provider,
        Err(e) => {
            AcpServerEvent::Error {
                message: format!("Failed to initialize provider: {e}"),
                exit_code: None,
            }
            .emit();
            return RunOutcome::Failed;
        }
    };

    let (db_path, sessions_dir) = memory_paths();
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

    let initial_messages = if images.is_empty() {
        None
    } else {
        let mut history = memory.load(&session.session_id).await.unwrap_or_default();
        let blocks = images
            .iter()
            .map(|image| {
                cersei::types::ContentBlock::image_base64(
                    image.media_type.clone(),
                    image.data.clone(),
                )
            })
            .collect();
        history.push(cersei::types::Message::user_blocks(blocks));
        Some(history)
    };

    let mut tools = cersei::tools::coding();
    tools.push(Box::new(crate::clarification::AskUser {
        control: questions,
        token: token.clone(),
    }));
    tools.push(Box::new(crate::history::KnowledgeSearch {
        root: crate::history::sessions_dir(),
        workspace: session.workspace_id.clone(),
    }));
    tools.push(Box::new(
        cersei::tools::skill_tool::SkillTool::new()
            .with_project_root(&session.cwd)
            .with_extra_path(session.cwd.join("skills")),
    ));
    if let Some(mcp_tool) = crate::mcp_bridge::connect_tool(&config.mcp_servers).await {
        tools.push(mcp_tool);
    }

    let mut agent_builder = cersei::Agent::builder()
        .provider_boxed(provider)
        .model(resolved_model)
        .tools(tools)
        .system_prompt(system_prompt)
        .working_dir(&session.cwd)
        .session_id(&session.session_id)
        .memory(memory)
        .cancel_token(token.clone());

    if let Some(messages) = initial_messages {
        agent_builder = agent_builder.with_messages(messages);
    }

    let agent = match agent_builder.build() {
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
                Some(cersei::AgentEvent::ToolStart { name, input, .. }) => {
                    let _ = crate::history::record_event_in(
                        &sessions_dir,
                        &session.session_id,
                        serde_json::json!({
                            "type": "tool_request",
                            "name": name,
                            "arguments": input,
                        }),
                    );
                    AcpServerEvent::ToolRequest { name, arguments: input }.emit();
                }
                Some(cersei::AgentEvent::ToolEnd { name, result, is_error, .. }) => {
                    let _ = crate::history::record_event_in(
                        &sessions_dir,
                        &session.session_id,
                        serde_json::json!({
                            "type": "tool_result",
                            "name": name,
                            "output": result,
                            "is_error": is_error,
                        }),
                    );
                    AcpServerEvent::ToolResult { name, output: result, is_error }.emit();
                }
                Some(cersei::AgentEvent::Error(message)) => {
                    if token.is_cancelled() { return RunOutcome::Cancelled; }
                    AcpServerEvent::Error { message, exit_code: None }.emit();
                    return RunOutcome::Failed;
                }
                Some(cersei::AgentEvent::Complete(_)) => {
                    return if token.is_cancelled() { RunOutcome::Cancelled } else { RunOutcome::Completed };
                }
                None => {
                    if token.is_cancelled() { return RunOutcome::Cancelled; }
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

fn memory_paths() -> (PathBuf, PathBuf) {
    let alfred_dir =
        alfred_tools::config::alfred_home_dir().unwrap_or_else(|_| PathBuf::from(".alfred"));
    (alfred_dir.join("graph.db"), crate::history::sessions_dir())
}

fn default_workspace() -> String {
    "general".into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(target_os = "linux")]
    #[test]
    fn sandbox_disables_provider_process_dumps() {
        protect_provider_process().unwrap();
        // SAFETY: PR_GET_DUMPABLE has no output pointer.
        assert_eq!(unsafe { libc::prctl(libc::PR_GET_DUMPABLE) }, 0);
    }

    #[tokio::test]
    async fn private_frame_preserves_following_acp_input() {
        let mut input = &b"\"test\"\nnext\n"[..];
        assert_eq!(read_provider_key(&mut input).await.unwrap(), "test");
        assert_eq!(input, b"next\n");
        assert!(read_provider_key(&mut input).await.is_err());
    }

    #[test]
    fn prompt_send_accepts_images_and_defaults_to_empty() {
        let without_images: AcpClientMessage =
            serde_json::from_str(r#"{"type":"prompt.send","prompt":"hello"}"#).unwrap();
        match without_images {
            AcpClientMessage::PromptSend { prompt, images } => {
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

    #[test]
    fn session_start_accepts_optional_model() {
        let without_model: AcpClientMessage =
            serde_json::from_str(r#"{"type":"session.start","session_id":"s1"}"#).unwrap();
        match without_model {
            AcpClientMessage::SessionStart { model, .. } => assert!(model.is_none()),
            _ => panic!("expected session.start"),
        }

        let with_model: AcpClientMessage = serde_json::from_str(
            r#"{"type":"session.start","session_id":"s2","model":"openai/gpt-6-luna"}"#,
        )
        .unwrap();
        match with_model {
            AcpClientMessage::SessionStart { model, .. } => {
                assert_eq!(model.as_deref(), Some("openai/gpt-6-luna"));
            }
            _ => panic!("expected session.start"),
        }
    }
}
