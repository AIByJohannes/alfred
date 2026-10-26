use std::path::Path;
use std::sync::Arc;

use async_trait::async_trait;
use cersei::types::{MemoryEntry, Message, Result, Role, SessionInfo};
use cersei_memory::graph::GraphMemory;
use cersei_memory::JsonlMemory;

pub fn valid_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-' || byte == b'_')
}

/// Persists conversation transcripts and indexes recent turns into the graph store.
pub struct AlfredMemory {
    jsonl: JsonlMemory,
    graph: Arc<GraphMemory>,
    sessions_dir: std::path::PathBuf,
    workspace_id: String,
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
            let _ = std::fs::create_dir_all(parent);
        }
        let _ = std::fs::create_dir_all(sessions_dir);

        let graph = Arc::new(GraphMemory::open(db_path)?);
        let jsonl = JsonlMemory::new(sessions_dir.to_path_buf());

        Ok(Self {
            jsonl,
            graph,
            sessions_dir: sessions_dir.to_path_buf(),
            workspace_id: workspace.into(),
        })
    }
}

#[async_trait]
impl cersei_memory::Memory for AlfredMemory {
    async fn store(&self, session_id: &str, messages: &[Message]) -> Result<()> {
        crate::history::bind(&self.sessions_dir, session_id, &self.workspace_id)?;
        // Publish a complete snapshot, so interrupted writes cannot truncate the last good transcript.
        let temporary = self
            .sessions_dir
            .join(format!("{session_id}.{}.tmp", uuid::Uuid::new_v4()));
        let mut content = String::new();
        for message in messages {
            content.push_str(&serde_json::to_string(message)?);
            content.push('\n');
        }
        tokio::fs::write(&temporary, content).await?;
        tokio::fs::rename(
            &temporary,
            self.sessions_dir.join(format!("{session_id}.jsonl")),
        )
        .await?;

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
        self.jsonl.load(session_id).await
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
        let mut sessions = self.jsonl.sessions().await?;
        sessions.retain(|session| {
            crate::history::workspace_for(&self.sessions_dir, &session.id)
                .is_ok_and(|workspace| workspace == self.workspace_id)
        });
        Ok(sessions)
    }

    async fn delete(&self, session_id: &str) -> Result<()> {
        crate::history::bind(&self.sessions_dir, session_id, &self.workspace_id)?;
        self.jsonl.delete(session_id).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cersei_memory::Memory as _;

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
