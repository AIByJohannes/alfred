//! Shared offline conversation operations. Model transcripts stay authoritative.
use anyhow::{bail, Context, Result};
use cersei::memory::Memory;
use cersei_memory::JsonlMemory;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

pub fn sessions_dir() -> PathBuf {
    if let Ok(root) = std::env::var("ALFRED_SESSIONS_ROOT") {
        return PathBuf::from(root);
    }
    PathBuf::from(std::env::var("HOME").unwrap_or_else(|_| ".".into()))
        .join(".config/alfred/sessions")
}

pub fn validate(id: &str) -> Result<()> {
    if !crate::memory::valid_id(id) {
        bail!("Invalid conversation identity");
    }
    Ok(())
}

#[derive(Serialize, Deserialize)]
struct Metadata {
    #[serde(default = "general")]
    workspace_id: String,
    title: Option<String>,
    forked_from: Option<String>,
    #[serde(default)]
    deleted: bool,
}

impl Default for Metadata {
    fn default() -> Self {
        Self {
            workspace_id: general(),
            title: None,
            forked_from: None,
            deleted: false,
        }
    }
}

fn metadata_path(root: &Path, id: &str) -> PathBuf {
    root.join(format!("{id}.meta.json"))
}

fn metadata(root: &Path, id: &str) -> Result<Metadata> {
    let path = metadata_path(root, id);
    if !path.exists() {
        return Ok(Metadata::default());
    }
    Ok(serde_json::from_slice(&std::fs::read(path)?)?)
}

fn save_metadata(root: &Path, id: &str, data: &Metadata) -> Result<()> {
    let target = metadata_path(root, id);
    let temporary = root.join(format!("{id}.{}.tmp", uuid::Uuid::new_v4()));
    std::fs::write(&temporary, serde_json::to_vec(data)?)?;
    std::fs::rename(temporary, target)?;
    Ok(())
}

pub async fn command(root: &Path, args: &[String]) -> Result<Value> {
    std::fs::create_dir_all(root)?;
    let store = JsonlMemory::new(root.to_path_buf());
    let operation = args.first().map(String::as_str).unwrap_or("list");
    if operation == "list" {
        let mut sessions = Vec::new();
        for session in store.sessions().await? {
            if !crate::memory::valid_id(&session.id) {
                continue;
            }
            let meta = metadata(root, &session.id)?;
            if let Some(index) = args.iter().position(|arg| arg == "--workspace") {
                let workspace = args.get(index + 1).context("Workspace identity required")?;
                if &meta.workspace_id != workspace {
                    continue;
                }
            }
            if meta.deleted && !args.iter().any(|arg| arg == "--all") {
                continue;
            }
            let messages = store.load(&session.id).await?;
            let title = meta.title.unwrap_or_else(|| {
                messages
                    .iter()
                    .find(|m| matches!(m.role, cersei::types::Role::User))
                    .map(|m| m.get_all_text().chars().take(80).collect())
                    .unwrap_or_else(|| "Empty conversation".into())
            });
            sessions.push(json!({"id": session.id, "prompt": title,
                "timestamp": session.created_at.to_rfc3339(), "forked_from": meta.forked_from, "deleted": meta.deleted, "workspace_id": meta.workspace_id}));
        }
        sessions.sort_by(|a, b| b["timestamp"].as_str().cmp(&a["timestamp"].as_str()));
        return Ok(Value::Array(sessions));
    }
    let id = args.get(1).context("A conversation ID is required")?;
    validate(id)?;
    let _mutation_lock = if operation != "show" {
        Some(lock(root, id)?)
    } else {
        None
    };
    if !root.join(format!("{id}.jsonl")).is_file() {
        bail!("Conversation does not exist");
    }
    let mut meta = metadata(root, id)?;
    if let Some(index) = args.iter().position(|arg| arg == "--workspace") {
        let workspace = args.get(index + 1).context("Workspace identity required")?;
        if &meta.workspace_id != workspace {
            bail!("Conversation belongs to another workspace");
        }
    }
    match operation {
        "show" => {
            if meta.deleted {
                bail!("Conversation is deleted; restore it first");
            }
            let messages = store.load(id).await?;
            let events_path = root.join(format!("{id}.events.ndjson"));
            let events: Vec<Value> = if events_path.exists() {
                std::fs::read_to_string(events_path)?
                    .lines()
                    .filter(|line| !line.trim().is_empty())
                    .map(serde_json::from_str)
                    .collect::<std::result::Result<_, _>>()?
            } else {
                Vec::new()
            };
            Ok(
                json!({"id": id, "messages": messages, "events": events, "forked_from": meta.forked_from, "workspace_id": meta.workspace_id}),
            )
        }
        "fork" => {
            if meta.deleted {
                bail!("Cannot fork a deleted conversation");
            }
            let target = args
                .get(2)
                .filter(|arg| !arg.starts_with("--"))
                .cloned()
                .unwrap_or_else(|| uuid::Uuid::new_v4().to_string());
            validate(&target)?;
            // Reserve the identity before copying; never overwrite an existing chat.
            let path = root.join(format!("{target}.jsonl"));
            let reservation = std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&path)?;
            drop(reservation);
            let messages = store.load(id).await?;
            if let Err(error) = store.store(&target, &messages).await {
                let _ = std::fs::remove_file(path);
                return Err(error.into());
            }
            let source_events = root.join(format!("{id}.events.ndjson"));
            if source_events.exists() {
                std::fs::copy(source_events, root.join(format!("{target}.events.ndjson")))?;
            }
            save_metadata(
                root,
                &target,
                &Metadata {
                    title: meta.title.map(|title| format!("Fork: {title}")),
                    forked_from: Some(id.clone()),
                    deleted: false,
                    workspace_id: meta.workspace_id.clone(),
                },
            )?;
            Ok(json!({"id": target, "forked_from": id}))
        }
        "rename" => {
            let title = args.get(2).context("A title is required")?.trim();
            if title.is_empty() || title.chars().count() > 200 {
                bail!("Title must contain 1–200 characters");
            }
            meta.title = Some(title.into());
            save_metadata(root, id, &meta)?;
            Ok(json!({"id": id, "title": title}))
        }
        "delete" | "restore" => {
            meta.deleted = operation == "delete";
            save_metadata(root, id, &meta)?;
            Ok(json!({"id": id, "deleted": meta.deleted}))
        }
        _ => bail!("Unknown session operation: {operation}"),
    }
}

#[cfg(not(test))]
pub fn record_event(id: &str, event: Value) -> Result<()> {
    use std::io::Write;
    validate(id)?;
    let root = sessions_dir();
    std::fs::create_dir_all(&root)?;
    let mut file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(root.join(format!("{id}.events.ndjson")))?;
    writeln!(file, "{}", serde_json::to_string(&event)?)?;
    Ok(())
}

fn general() -> String {
    "general".into()
}

pub fn workspace_for(root: &Path, id: &str) -> Result<String> {
    validate(id)?;
    Ok(metadata(root, id)?.workspace_id)
}

pub fn bind(root: &Path, id: &str, workspace: &str) -> Result<()> {
    validate(id)?;
    validate(workspace)?;
    let catalog = workspace_catalog(root)?;
    if catalog.get(workspace).is_none() {
        bail!("Workspace does not exist");
    }
    let exists = metadata_path(root, id).exists() || root.join(format!("{id}.jsonl")).exists();
    let mut meta = metadata(root, id)?;
    if exists && meta.workspace_id != workspace {
        bail!("Conversation belongs to another workspace");
    }
    if meta.deleted {
        bail!("Conversation is deleted; restore it first");
    }
    if exists {
        return Ok(());
    }
    meta.workspace_id = workspace.into();
    std::fs::create_dir_all(root)?;
    save_metadata(root, id, &meta)
}

pub fn workspace_catalog(root: &Path) -> Result<Value> {
    let path = root.join("workspaces.json");
    if path.exists() {
        let catalog: Value = serde_json::from_slice(&std::fs::read(path)?)?;
        if !catalog.is_object() || catalog.get("general").is_none() {
            bail!("Invalid workspace catalog");
        }
        return Ok(catalog);
    }
    Ok(json!({"general": {"name": "General", "sessions": []}}))
}

pub fn workspace_command(root: &Path, args: &[String]) -> Result<Value> {
    std::fs::create_dir_all(root)?;
    let operation = args.first().map(String::as_str).unwrap_or("list");
    let _lock = if operation != "list" {
        Some(lock(root, "workspace-catalog")?)
    } else {
        None
    };
    let mut catalog = workspace_catalog(root)?;
    if operation == "list" {
        return Ok(catalog);
    }
    let id = args.get(1).context("Workspace ID required")?;
    if operation != "import" {
        validate(id)?;
    }
    match operation {
        "import" => {
            let marker = root.join("legacy-workspaces-imported");
            if marker.exists() {
                return Ok(catalog);
            }
            let legacy: Value = serde_json::from_slice(&std::fs::read(id)?)?;
            let entries = legacy
                .as_object()
                .context("Invalid legacy workspace catalog")?;
            // Validate the whole import before publishing any metadata.
            for (wid, data) in entries {
                validate(wid)?;
                if data["name"]
                    .as_str()
                    .is_none_or(|name| name.trim().is_empty())
                {
                    bail!("Invalid workspace name");
                }
                if let Some(ids) = data["sessions"].as_array() {
                    for sid in ids {
                        validate(sid.as_str().context("Invalid conversation ID")?)?;
                    }
                }
            }
            for (wid, data) in entries {
                if catalog.get(wid).is_none() {
                    catalog[wid] = json!({"name": data["name"], "sessions": []});
                }
                if let Some(ids) = data["sessions"].as_array() {
                    for sid in ids {
                        let sid = sid.as_str().unwrap();
                        if !metadata_path(root, sid).exists() {
                            let meta = Metadata {
                                workspace_id: wid.clone(),
                                ..Metadata::default()
                            };
                            save_metadata(root, sid, &meta)?;
                        }
                    }
                }
            }
            let temporary = root.join(format!("workspaces.{}.tmp", uuid::Uuid::new_v4()));
            std::fs::write(&temporary, serde_json::to_vec(&catalog)?)?;
            std::fs::rename(temporary, root.join("workspaces.json"))?;
            std::fs::write(marker, b"Imported legacy UI workspace membership")?;
            return Ok(catalog);
        }
        "create" | "rename" => {
            let name = args.get(2).context("Workspace name required")?.trim();
            if name.is_empty() || name.chars().count() > 80 {
                bail!("Name must contain 1–80 characters");
            }
            if operation == "create" {
                if catalog.get(id).is_some() {
                    bail!("Workspace already exists");
                }
                catalog[id] = json!({"name": name, "sessions": []});
            } else {
                if catalog.get(id).is_none() {
                    bail!("Workspace does not exist");
                }
                catalog[id]["name"] = name.into();
            }
        }
        "delete" => {
            if id == "general" {
                bail!("General workspace cannot be deleted");
            }
            if catalog.get(id).is_none() {
                bail!("Workspace does not exist");
            }
            // Never silently reassign memories or conversations to another workspace.
            for entry in std::fs::read_dir(root)? {
                let path = entry?.path();
                if path.extension().and_then(|x| x.to_str()) == Some("jsonl") {
                    let sid = path.file_stem().unwrap().to_string_lossy();
                    if valid_session_stem(&sid) && workspace_for(root, &sid)? == *id {
                        bail!("Workspace contains conversations; keep it or delete/restore chats explicitly");
                    }
                }
            }
            catalog.as_object_mut().unwrap().remove(id);
        }
        _ => bail!("Unknown workspace operation"),
    }
    let temporary = root.join(format!("workspaces.{}.tmp", uuid::Uuid::new_v4()));
    std::fs::write(&temporary, serde_json::to_vec(&catalog)?)?;
    std::fs::rename(temporary, root.join("workspaces.json"))?;
    Ok(catalog)
}

fn valid_session_stem(id: &str) -> bool {
    crate::memory::valid_id(id)
}

pub fn lock(root: &Path, id: &str) -> Result<std::fs::File> {
    validate(id)?;
    std::fs::create_dir_all(root)?;
    let file = std::fs::OpenOptions::new()
        .create(true)
        .read(true)
        .write(true)
        .truncate(false)
        .open(root.join(format!("{id}.lock")))?;
    file.try_lock().map_err(|_| {
        anyhow::anyhow!("Conversation or catalog is busy in another Alfred instance")
    })?;
    Ok(file)
}

pub async fn search(root: &Path, workspace: &str, query: &str, limit: usize) -> Result<Value> {
    validate(workspace)?;
    let query = query.trim().to_lowercase();
    if query.is_empty() {
        bail!("Search query cannot be empty");
    }
    let store = JsonlMemory::new(root.to_path_buf());
    let mut matches = Vec::new();
    for session in store.sessions().await? {
        if workspace_for(root, &session.id)? != workspace || metadata(root, &session.id)?.deleted {
            continue;
        }
        for message in store.load(&session.id).await? {
            let text = message.get_all_text();
            if text.to_lowercase().contains(&query) {
                matches.push(json!({"session_id":session.id, "text":text.chars().take(2000).collect::<String>()}));
                if matches.len() >= limit.clamp(1, 20) {
                    return Ok(json!(matches));
                }
            }
        }
    }
    Ok(json!(matches))
}

pub struct KnowledgeSearch {
    pub workspace: String,
    pub root: PathBuf,
}

#[async_trait::async_trait]
impl cersei::tools::Tool for KnowledgeSearch {
    fn name(&self) -> &str {
        "knowledge_search"
    }
    fn description(&self) -> &str {
        "Search prior conversation text in the current workspace. Returns source conversation IDs."
    }
    fn input_schema(&self) -> Value {
        json!({"type":"object", "properties": {
        "query":{"type":"string"}, "limit":{"type":"integer","minimum":1,"maximum":20}}, "required":["query"]})
    }
    fn permission_level(&self) -> cersei::tools::PermissionLevel {
        cersei::tools::PermissionLevel::ReadOnly
    }
    fn category(&self) -> cersei::tools::ToolCategory {
        cersei::tools::ToolCategory::Memory
    }
    async fn execute(
        &self,
        input: Value,
        _: &cersei::tools::ToolContext,
    ) -> cersei::tools::ToolResult {
        let query = input["query"].as_str().unwrap_or("");
        match search(
            &self.root,
            &self.workspace,
            query,
            input["limit"].as_u64().unwrap_or(5) as usize,
        )
        .await
        {
            Ok(value) => cersei::tools::ToolResult::success(value.to_string()),
            Err(error) => cersei::tools::ToolResult::error(error.to_string()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn fork_copies_exact_model_context_and_preserves_source() {
        let root = std::env::temp_dir().join(format!("alfred-history-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let store = JsonlMemory::new(root.clone());
        let messages = vec![
            cersei::types::Message::user("Remember violet"),
            cersei::types::Message::assistant("Remembered"),
        ];
        store.store("source", &messages).await.unwrap();
        let original = std::fs::read(root.join("source.jsonl")).unwrap();
        let args = vec!["fork".into(), "source".into(), "target".into()];
        assert_eq!(
            command(&root, &args).await.unwrap()["forked_from"],
            "source"
        );
        assert_eq!(std::fs::read(root.join("target.jsonl")).unwrap(), original);
        assert!(command(&root, &args).await.is_err());
        store
            .store("target", &[cersei::types::Message::user("Different")])
            .await
            .unwrap();
        assert_eq!(std::fs::read(root.join("source.jsonl")).unwrap(), original);
        command(&root, &["delete".into(), "source".into()])
            .await
            .unwrap();
        assert!(command(&root, &["show".into(), "source".into()])
            .await
            .is_err());
        command(&root, &["restore".into(), "source".into()])
            .await
            .unwrap();
        assert!(command(&root, &["show".into(), "source".into()])
            .await
            .is_ok());
        std::fs::remove_dir_all(root).unwrap();
    }
    #[tokio::test]
    async fn workspace_search_cannot_read_another_workspaces_chat() {
        let root = std::env::temp_dir().join(format!("alfred-isolation-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        workspace_command(
            &root,
            &["create".into(), "private".into(), "Private".into()],
        )
        .unwrap();
        bind(&root, "private-chat", "private").unwrap();
        bind(&root, "general-chat", "general").unwrap();
        let store = JsonlMemory::new(root.clone());
        store
            .store(
                "private-chat",
                &[cersei::types::Message::user("violet private fact")],
            )
            .await
            .unwrap();
        store
            .store(
                "general-chat",
                &[cersei::types::Message::user("violet general fact")],
            )
            .await
            .unwrap();
        let hits = search(&root, "general", "violet", 5).await.unwrap();
        assert_eq!(hits.as_array().unwrap().len(), 1);
        assert_eq!(hits[0]["session_id"], "general-chat");
        assert!(bind(&root, "private-chat", "general").is_err());
        assert!(command(
            &root,
            &[
                "show".into(),
                "private-chat".into(),
                "--workspace".into(),
                "general".into()
            ]
        )
        .await
        .is_err());
        let list = command(
            &root,
            &["list".into(), "--workspace".into(), "private".into()],
        )
        .await
        .unwrap();
        assert_eq!(list.as_array().unwrap().len(), 1);
        let mut args = vec!["rename".into(), "private".into(), "Renamed".into()];
        workspace_command(&root, &args).unwrap();
        assert_eq!(workspace_for(&root, "private-chat").unwrap(), "private");
        args[0] = "delete".into();
        assert!(workspace_command(&root, &args).is_err());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn full_trace_survives_fork_and_does_not_become_a_chat() {
        let root = std::env::temp_dir().join(format!("alfred-trace-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let store = JsonlMemory::new(root.clone());
        let output = "λ\n```\n".repeat(2000);
        store
            .store("source", &[cersei::types::Message::user("Question")])
            .await
            .unwrap();
        let event = json!({"type":"tool_result","name":"example","output":output,"is_error":false});
        std::fs::write(root.join("source.events.ndjson"), format!("{event}\n")).unwrap();
        let list = command(&root, &["list".into()]).await.unwrap();
        assert_eq!(list.as_array().unwrap().len(), 1);
        command(&root, &["fork".into(), "source".into(), "copy".into()])
            .await
            .unwrap();
        let reopened = command(&root, &["show".into(), "copy".into()])
            .await
            .unwrap();
        assert_eq!(reopened["events"][0]["output"], output);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn run_lock_rejects_a_second_writer_and_releases_on_drop() {
        let root = std::env::temp_dir().join(format!("alfred-lock-{}", uuid::Uuid::new_v4()));
        let first = lock(&root, "same-chat").unwrap();
        assert!(lock(&root, "same-chat").is_err());
        drop(first);
        assert!(lock(&root, "same-chat").is_ok());
        assert!(lock(&root, "../outside").is_err());
        std::fs::remove_dir_all(root).unwrap();
    }
}
