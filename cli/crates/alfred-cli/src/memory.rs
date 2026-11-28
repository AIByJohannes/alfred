use std::path::Path;
use std::sync::Arc;

use async_trait::async_trait;
use cersei::provider::Provider;
use cersei::types::{
    ContentBlock, MemoryEntry, Message, MessageContent, Result, Role, SessionInfo, StopReason,
    StreamEvent, ToolResultContent,
};
use cersei_agent::compact;
use cersei_memory::graph::GraphMemory;
use cersei_memory::Memory;
use serde::{Deserialize, Serialize};
use tokio_util::sync::CancellationToken;

pub fn valid_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-' || byte == b'_')
}

pub struct ModelContext {
    pub model: String,
    pub system_prompt: String,
    pub endpoint: Option<String>,
}

/// Persists conversation transcripts and indexes recent turns into the graph store.
pub struct AlfredMemory {
    graph: Arc<GraphMemory>,
    sessions_dir: std::path::PathBuf,
    workspace_id: String,
    resume_state: Option<(usize, usize, String)>,
    attempt: Option<uuid::Uuid>,
}

#[derive(Default, Serialize, Deserialize)]
struct ContextCheckpoint {
    covered_messages: usize,
    summary: String,
    prefix_digest: Option<String>,
}

async fn publish(path: &Path, contents: impl AsRef<[u8]>) -> Result<()> {
    let temporary = path.with_extension(format!("{}.tmp", uuid::Uuid::new_v4()));
    crate::store_file::create(&temporary, contents.as_ref())?;
    if let Err(error) = crate::store_file::rename(&temporary, path) {
        let _ = crate::store_file::remove(&temporary);
        return Err(error.into());
    }
    Ok(())
}

impl AlfredMemory {
    pub fn open(db_path: &Path, sessions_dir: &Path) -> Result<Self> {
        Self::open_scoped(db_path, sessions_dir, "general")
    }

    pub fn open_scoped(db_path: &Path, sessions_dir: &Path, workspace: &str) -> Result<Self> {
        crate::history::validate(workspace)?;
        // Leave the legacy global graph untouched. Importing its mixed facts
        // automatically would disclose other workspaces' context.
        let scoped = db_path
            .parent()
            .unwrap_or(Path::new("."))
            .join("workspace-memory")
            .join(workspace)
            .join("graph.db");
        let db_path = scoped.as_path();
        if let Some(parent) = db_path.parent() {
            crate::store_file::create_dir_all(parent)?;
        }
        crate::store_file::create_dir_all(sessions_dir)?;

        let graph = Arc::new(GraphMemory::open(db_path)?);

        Ok(Self {
            graph,
            sessions_dir: sessions_dir.to_path_buf(),
            workspace_id: workspace.into(),
            resume_state: None,
            attempt: None,
        })
    }

    pub fn with_attempt(mut self, attempt: uuid::Uuid) -> Self {
        self.attempt = Some(attempt);
        self
    }

    /// Compact only a committed prefix, between runs. Cersei's in-run
    /// compaction and aggregate tool budget both mutate its transcript buffer.
    pub async fn prepare_agent(
        mut self,
        builder: cersei::AgentBuilder,
        session_id: &str,
        provider: Box<dyn Provider>,
        model_context: ModelContext,
        images: Vec<ContentBlock>,
        cancel: &CancellationToken,
    ) -> Result<cersei::AgentBuilder> {
        let ModelContext {
            model,
            system_prompt,
            endpoint,
        } = model_context;
        ensure_supported_provider(provider.as_ref())?;
        let provider = TerminalProvider(provider);
        let full = self.load(session_id).await?;
        let checkpoint_path = self.sessions_dir.join(format!("{session_id}.context.json"));
        let mut checkpoint: ContextCheckpoint = match crate::store_file::read(&checkpoint_path) {
            Ok(bytes) => serde_json::from_slice(&bytes)?,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Default::default(),
            Err(error) => return Err(error.into()),
        };
        if checkpoint.covered_messages > full.len() {
            return Err(
                anyhow::anyhow!("Conversation context checkpoint exceeds transcript").into(),
            );
        }
        crate::history::verify_model_context(
            &self.sessions_dir,
            session_id,
            (provider.name(), endpoint.as_deref()),
            &model,
            &system_prompt,
            checkpoint.covered_messages != 0 || !checkpoint.summary.is_empty(),
        )?;
        if checkpoint.covered_messages != 0 || !checkpoint.summary.is_empty() {
            let actual = crate::history::messages_digest(&full[..checkpoint.covered_messages])?;
            if checkpoint.prefix_digest.as_deref() != Some(&actual) {
                return Err(
                    anyhow::anyhow!("Saved summary does not match its transcript prefix").into(),
                );
            }
        }
        let mut context = Self::context_messages(&full, &checkpoint);
        let context_limit =
            compact::context_window_for_model(&model).min(provider.context_window(&model));
        let summary_input: Vec<_> = context.iter().map(message_for_summary).collect();
        if compact::should_compact(
            compact::estimate_messages_tokens(&summary_input),
            context_limit,
        ) {
            let recent_start = context.len().saturating_sub(compact::KEEP_RECENT_MESSAGES);
            // Move the split to a completed assistant reply so no tool result
            // is separated from its call in the context sent to the model.
            let split = context[..recent_start]
                .iter()
                .rposition(|message| message.role == Role::Assistant && !message.has_tool_use())
                .map(|index| index + 1);
            if let Some(split) = split {
                let keep = context.len() - split;
                let result = tokio::select! {
                    _ = cancel.cancelled() => return Err(cersei::types::CerseiError::Cancelled),
                    result = complete_summary(&provider, &summary_input[..split], &model) => result,
                };
                if let Ok(Some(summary)) = result {
                    checkpoint.covered_messages = full.len() - keep;
                    checkpoint.summary = summary;
                    checkpoint.prefix_digest = Some(crate::history::messages_digest(
                        &full[..checkpoint.covered_messages],
                    )?);
                    publish(&checkpoint_path, serde_json::to_vec(&checkpoint)?).await?;
                    context = Self::context_messages(&full, &checkpoint);
                }
            }
        }
        self.resume_state = Some((
            full.len(),
            context.len(),
            crate::history::revision(&self.sessions_dir, session_id)?,
        ));
        if !images.is_empty() {
            context.push(Message::user_blocks(images));
        }
        Ok(builder
            .provider_boxed(Box::new(provider))
            .model(model)
            .system_prompt(system_prompt)
            .session_id(session_id)
            .with_messages(context)
            .memory(self)
            .auto_compact(false)
            .tool_result_budget(usize::MAX))
    }

    fn context_messages(full: &[Message], checkpoint: &ContextCheckpoint) -> Vec<Message> {
        let mut context = Vec::new();
        if checkpoint.covered_messages != 0 {
            context.push(Message::user(&checkpoint.summary));
        }
        context.extend_from_slice(&full[checkpoint.covered_messages..]);
        context
    }
}

pub fn ensure_supported_provider(provider: &dyn Provider) -> Result<()> {
    if provider.name() == "openai" {
        // The pinned adapter synthesizes EndTurn on [DONE] even if the raw
        // finish_reason was length. The normalized events cannot recover it.
        return Err(cersei::types::CerseiError::Provider(
            "Shared history requires a provider that preserves raw finish reasons. The pinned OpenAI adapter cannot guarantee this.".into(),
        ));
    }
    Ok(())
}

struct TerminalProvider(Box<dyn Provider>);

#[async_trait]
impl Provider for TerminalProvider {
    fn name(&self) -> &str {
        self.0.name()
    }

    fn context_window(&self, model: &str) -> u64 {
        self.0.context_window(model)
    }

    fn capabilities(&self, model: &str) -> cersei::provider::ProviderCapabilities {
        self.0.capabilities(model)
    }

    async fn complete(
        &self,
        request: cersei::provider::CompletionRequest,
    ) -> Result<cersei::provider::CompletionStream> {
        let mut upstream = self.0.complete(request).await?.into_receiver();
        let (sender, receiver) = tokio::sync::mpsc::channel(32);
        tokio::spawn(async move {
            let mut finish = false;
            let mut stopped = false;
            let message = loop {
                let event = tokio::select! {
                    _ = sender.closed() => return,
                    event = upstream.recv() => event,
                };
                match &event {
                    None if stopped => return,
                    None => break "Provider stream ended before a valid terminal event",
                    Some(StreamEvent::Ping) => continue,
                    Some(_) if stopped => break "Provider sent events after the terminal event",
                    Some(StreamEvent::MessageStop) if finish => stopped = true,
                    Some(StreamEvent::MessageStop) => break "Provider omitted the finish reason",
                    Some(StreamEvent::MessageDelta {
                        stop_reason: Some(reason),
                        ..
                    }) => {
                        if !matches!(
                            reason,
                            StopReason::EndTurn | StopReason::StopSequence | StopReason::ToolUse
                        ) {
                            break "Provider did not finish the response successfully";
                        }
                        finish = true;
                    }
                    _ => {}
                }
                if sender.send(event.unwrap()).await.is_err() {
                    return;
                }
            };
            let _ = sender
                .send(StreamEvent::Error {
                    message: message.into(),
                })
                .await;
        });
        Ok(cersei::provider::CompletionStream::new(receiver))
    }
}

/// Only publish a summary after a clean provider stream and a normal stop.
async fn complete_summary(
    provider: &dyn Provider,
    messages: &[Message],
    model: &str,
) -> Result<Option<String>> {
    use cersei::provider::{CompletionRequest, ProviderOptions, StreamAccumulator};
    let transcript = messages
        .iter()
        .map(|message| format!("{:?}: {}", message.role, message.get_all_text()))
        .collect::<Vec<_>>()
        .join("\n\n");
    let instructions = compact::get_compact_prompt(None);
    let stream = provider.complete(CompletionRequest {
        model: model.into(),
        messages: vec![Message::user(format!(
            "Here is the conversation history to summarize:\n\n{transcript}\n\n{instructions}"
        ))],
        system: Some("You are a conversation summarizer. Be concise and preserve all actionable information.".into()),
        tools: vec![],
        max_tokens: 4096,
        temperature: Some(0.0),
        stop_sequences: vec![],
        options: ProviderOptions::default(),
    }).await?;
    let mut receiver = stream.into_receiver();
    let mut accumulator = StreamAccumulator::new();
    let mut stopped = false;
    let mut normal_finish = false;
    while let Some(event) = receiver.recv().await {
        match &event {
            StreamEvent::Ping => continue,
            _ if stopped => return Ok(None),
            StreamEvent::Error { .. } => return Ok(None),
            StreamEvent::MessageStop => stopped = true,
            StreamEvent::MessageDelta {
                stop_reason: Some(reason),
                ..
            } => {
                if !matches!(reason, StopReason::EndTurn | StopReason::StopSequence) {
                    return Ok(None);
                }
                normal_finish = true;
            }
            _ => {}
        }
        accumulator.process_event(event);
    }
    if !stopped || !normal_finish {
        return Ok(None);
    }
    let summary = accumulator.into_response()?.message.get_all_text();
    Ok((!summary.trim().is_empty()).then(|| compact::format_compact_summary(&summary)))
}

// The SDK summarizer reads text blocks only. Give it the same tool calls and
// outcomes that were visible in the original context, without binary payloads.
fn message_for_summary(message: &Message) -> Message {
    fn block_text(block: &ContentBlock) -> Option<String> {
        match block {
            ContentBlock::Text { text } => Some(text.clone()),
            ContentBlock::ToolUse { id, name, input } => {
                Some(format!("Tool call {id} ({name}): {input}"))
            }
            ContentBlock::ToolResult {
                tool_use_id,
                content,
                is_error,
            } => {
                let output = match content {
                    ToolResultContent::Text(text) => text.clone(),
                    ToolResultContent::Blocks(blocks) => blocks
                        .iter()
                        .filter_map(block_text)
                        .collect::<Vec<_>>()
                        .join("\n"),
                };
                let status = if *is_error == Some(true) {
                    "error"
                } else {
                    "result"
                };
                Some(format!("Tool {status} {tool_use_id}: {output}"))
            }
            ContentBlock::Image { .. } => Some("[image attachment]".into()),
            ContentBlock::Document { title, .. } => Some(format!(
                "[document attachment: {}]",
                title.as_deref().unwrap_or("untitled")
            )),
            _ => None,
        }
    }
    let text = match &message.content {
        MessageContent::Text(text) => text.clone(),
        MessageContent::Blocks(blocks) => blocks
            .iter()
            .filter_map(block_text)
            .collect::<Vec<_>>()
            .join("\n"),
    };
    match message.role {
        Role::User => Message::user(text),
        Role::Assistant => Message::assistant(text),
        Role::System => Message::system(text),
    }
}

#[async_trait]
impl cersei_memory::Memory for AlfredMemory {
    async fn store(&self, session_id: &str, messages: &[Message]) -> Result<()> {
        crate::history::bind(&self.sessions_dir, session_id, &self.workspace_id)?;
        let mut content = String::new();
        let new_messages = if let Some((full_len, context_len, revision)) = &self.resume_state {
            if crate::history::revision(&self.sessions_dir, session_id)? != *revision
                || messages.len() < *context_len
            {
                return Err(
                    anyhow::anyhow!("Conversation changed while preparing the turn").into(),
                );
            }
            if *full_len != 0 {
                content = String::from_utf8(crate::store_file::read(
                    self.sessions_dir.join(format!("{session_id}.jsonl")),
                )?)
                .map_err(anyhow::Error::from)?;
                if !content.ends_with('\n') {
                    content.push('\n');
                }
            }
            &messages[*context_len..]
        } else {
            messages
        };
        for message in new_messages {
            content.push_str(&serde_json::to_string(message)?);
            content.push('\n');
        }
        // Publish a complete snapshot, so interrupted writes cannot truncate the last good transcript.
        crate::history::commit_transcript(
            &self.sessions_dir,
            session_id,
            content.as_bytes(),
            self.attempt,
        )?;

        if let Some(last_msg) = messages.last() {
            let content = last_msg.get_all_text();
            if !content.trim().is_empty() {
                let mem_type = match last_msg.role {
                    Role::User => cersei_memory::memdir::MemoryType::User,
                    _ => cersei_memory::memdir::MemoryType::Project,
                };
                let confidence = match last_msg.role {
                    Role::User => 0.9,
                    _ => 0.6,
                };
                let _ = self.graph.store_memory(&content, mem_type, confidence);
            }
        }

        Ok(())
    }

    async fn load(&self, session_id: &str) -> Result<Vec<Message>> {
        crate::history::bind(&self.sessions_dir, session_id, &self.workspace_id)?;
        Ok(crate::history::load_messages(
            &self.sessions_dir,
            session_id,
        )?)
    }

    async fn search(&self, query: &str, limit: usize) -> Result<Vec<MemoryEntry>> {
        let hits = self.graph.recall_top_k(query, limit);
        let mut entries = Vec::new();
        for (content, relevance) in hits {
            entries.push(MemoryEntry {
                content,
                relevance,
                source: "graph-db".to_string(),
            });
        }
        Ok(entries)
    }

    async fn sessions(&self) -> Result<Vec<SessionInfo>> {
        let mut sessions = Vec::new();
        let ids: std::collections::BTreeSet<_> =
            crate::history::conversation_ids(&self.sessions_dir).collect();
        for id in ids {
            if !crate::history::workspace_for(&self.sessions_dir, &id)
                .is_ok_and(|workspace| workspace == self.workspace_id)
            {
                continue;
            }
            let path = self.sessions_dir.join(format!("{id}.jsonl"));
            let Ok(file) = crate::store_file::open(&path, rustix::fs::OFlags::RDONLY) else {
                continue;
            };
            let Ok(messages) = crate::history::load_messages(&self.sessions_dir, &id) else {
                continue;
            };
            sessions.push(SessionInfo {
                id,
                created_at: file.metadata()?.modified()?.into(),
                message_count: messages.len(),
                model: None,
            });
        }
        Ok(sessions)
    }

    async fn delete(&self, session_id: &str) -> Result<()> {
        crate::history::bind(&self.sessions_dir, session_id, &self.workspace_id)?;
        for extension in ["jsonl", "context.json"] {
            match crate::store_file::remove(
                &self.sessions_dir.join(format!("{session_id}.{extension}")),
            ) {
                Err(error) if error.kind() != std::io::ErrorKind::NotFound => {
                    return Err(error.into())
                }
                _ => {}
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pinned_openai_adapter_is_rejected_before_a_request() {
        let provider = cersei::provider::OpenAi::builder()
            .api_key("synthetic-adapter-fixture")
            .model("fixture")
            .build()
            .unwrap();
        let error = ensure_supported_provider(&provider).unwrap_err();
        assert!(error.to_string().contains("preserves raw finish reasons"));
    }

    #[tokio::test]
    async fn workspace_graphs_and_transcripts_remain_separate() {
        let root = std::env::temp_dir().join(format!("alfred-memory-{}", uuid::Uuid::new_v4()));
        let sessions = root.join("sessions");
        std::fs::create_dir_all(&sessions).unwrap();
        crate::history::workspace_command(
            &sessions,
            &["create".into(), "private".into(), "Private".into()],
        )
        .unwrap();
        let general =
            AlfredMemory::open_scoped(&root.join("graph.db"), &sessions, "general").unwrap();
        let private =
            AlfredMemory::open_scoped(&root.join("graph.db"), &sessions, "private").unwrap();
        general
            .store("general-chat", &[Message::user("general violet fact")])
            .await
            .unwrap();
        private
            .store("private-chat", &[Message::user("private amber fact")])
            .await
            .unwrap();
        assert!(general.load("private-chat").await.is_err());
        assert!(private.load("general-chat").await.is_err());
        assert_eq!(
            general.load("general-chat").await.unwrap()[0].get_all_text(),
            "general violet fact"
        );
        assert_eq!(general.sessions().await.unwrap().len(), 1);
        assert!(root.join("workspace-memory/general/graph.db").exists());
        assert!(root.join("workspace-memory/private/graph.db").exists());
        assert!(!root.join("graph.db").exists());
        drop(general);
        drop(private);
        std::fs::remove_dir_all(root).unwrap();
    }
}
