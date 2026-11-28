//! Shared offline conversation operations. Model transcripts stay authoritative.
use crate::store_file;
use anyhow::{bail, Context, Result};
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
    working_dir: Option<PathBuf>,
    #[serde(default)]
    deleted: bool,
    #[serde(default)]
    shared: bool,
    context_fingerprint: Option<String>,
    #[serde(default)]
    tracks_transcript: bool,
}

impl Default for Metadata {
    fn default() -> Self {
        Self {
            workspace_id: general(),
            title: None,
            forked_from: None,
            working_dir: None,
            deleted: false,
            shared: false,
            context_fingerprint: None,
            tracks_transcript: false,
        }
    }
}

fn metadata_path(root: &Path, id: &str) -> PathBuf {
    root.join(format!("{id}.meta.json"))
}

fn metadata(root: &Path, id: &str) -> Result<Metadata> {
    let path = metadata_path(root, id);
    match store_file::read(path) {
        Ok(bytes) => Ok(serde_json::from_slice(&bytes)?),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(Metadata::default()),
        Err(error) => Err(error.into()),
    }
}

fn save_metadata(root: &Path, id: &str, data: &Metadata) -> Result<()> {
    let target = metadata_path(root, id);
    let temporary = root.join(format!("{id}.{}.tmp", uuid::Uuid::new_v4()));
    store_file::create(&temporary, &serde_json::to_vec(data)?)?;
    store_file::rename(&temporary, &target)?;
    Ok(())
}

pub fn runtime_sessions_dir() -> PathBuf {
    let repository = Path::new(env!("CARGO_MANIFEST_DIR"))
        .ancestors()
        .nth(3)
        .unwrap();
    let root = std::env::var_os("ALFRED_RUNTIME_ROOT")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(".alfred-runtime"));
    repository.join(root).join("sessions")
}

fn reserve(root: &Path, runtime: &Path, id: &str) -> std::io::Result<()> {
    for path in [
        root.join(format!("{id}.jsonl")),
        metadata_path(root, id),
        root.join(format!("{id}.events.ndjson")),
        root.join(format!("{id}.context.json")),
        root.join(format!("{id}.commit.json")),
        runtime.join(id),
    ] {
        match std::fs::symlink_metadata(path) {
            Ok(_) => return Err(std::io::ErrorKind::AlreadyExists.into()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
    }
    store_file::create(&root.join(format!("{id}.reserved")), b"")?;
    Ok(())
}

pub fn unique_session_id(root: &Path) -> Result<String> {
    store_file::create_dir_all(root)?;
    loop {
        let candidate = format!("chat-{}", uuid::Uuid::new_v4());
        match reserve(root, &runtime_sessions_dir(), &candidate) {
            Ok(()) => return Ok(candidate),
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error.into()),
        }
    }
}

/// Resolve tool scope while holding the conversation lock. Older transcripts
/// require a deliberate directory choice before they can execute tools again.
pub fn prepare_turn(
    root: &Path,
    runtime: &Path,
    id: &str,
    workspace: &str,
    requested: Option<&Path>,
    default: &Path,
) -> Result<PathBuf> {
    validate(id)?;
    let transcript = root.join(format!("{id}.jsonl"));
    if is_legacy(root, runtime, id) {
        bail!("Legacy Gradio conversation is read-only because its model context is unavailable. Start a new conversation.");
    }
    let (saved, generation) = transcript_state(root, id)?;
    let mut meta = metadata(root, id)?;
    let canonical_directory = |path: &Path| -> Result<PathBuf> {
        let resolved = dunce::canonicalize(path)
            .with_context(|| format!("Working directory is unavailable: {}", path.display()))?;
        if !resolved.is_dir() {
            bail!("Working directory is not a directory: {}", path.display());
        }
        Ok(resolved)
    };
    let directory = match meta.working_dir.as_deref() {
        Some(saved) => {
            if !saved.is_absolute() || canonical_directory(saved)? != saved {
                bail!("Saved working directory has changed: {}", saved.display());
            }
            if let Some(requested) = requested {
                if canonical_directory(requested)? != saved {
                    bail!(
                        "This conversation uses {}. Clear the directory override to resume there.",
                        saved.display()
                    );
                }
            }
            saved.to_path_buf()
        }
        None => {
            if plain_file(&transcript) && requested.is_none() {
                bail!("This conversation has no saved tool directory. Select a working directory explicitly before continuing.");
            }
            canonical_directory(requested.unwrap_or(default))?
        }
    };
    bind(root, id, workspace)?;
    let mut changed = meta.working_dir.is_none();
    if changed {
        meta.workspace_id = workspace.into();
        meta.working_dir = Some(directory.clone());
        meta.shared = true;
    }
    // Adopt intact pre-journal transcripts on their first authorized resume.
    if saved.is_some() && !meta.tracks_transcript {
        if optional_read(&journal_path(root, id))?.is_none() {
            store_file::open(&transcript, rustix::fs::OFlags::RDONLY)?.sync_all()?;
            write_commit(
                root,
                id,
                &Commit {
                    stage: uuid::Uuid::new_v4(),
                    previous: Generation::default(),
                    next: generation,
                },
            )?;
        }
        meta.tracks_transcript = true;
        changed = true;
    }
    if changed {
        save_metadata(root, id, &meta)?;
    }
    Ok(directory)
}

/// Pin the known model context without storing prompt text or credentials.
pub fn verify_model_context(
    root: &Path,
    id: &str,
    provider: (&str, Option<&str>),
    model: &str,
    system_prompt: &str,
    has_checkpoint: bool,
) -> Result<()> {
    use sha2::{Digest, Sha256};
    let provider = if provider.0 == "openrouter" {
        ("openai", provider.1)
    } else {
        provider
    };
    let fingerprint = format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(&(provider, model, system_prompt))?)
    );
    let mut meta = metadata(root, id)?;
    match meta.context_fingerprint.as_deref() {
        Some(saved) if saved == fingerprint => Ok(()),
        Some(_) => {
            bail!("Provider, model, or system prompt differs from the saved conversation context")
        }
        None if has_checkpoint => bail!("The saved summary has no verifiable model context"),
        None => {
            meta.context_fingerprint = Some(fingerprint);
            save_metadata(root, id, &meta)
        }
    }
}

fn is_legacy(root: &Path, runtime: &Path, id: &str) -> bool {
    legacy_exists(runtime, id)
        && !plain_file(&root.join(format!("{id}.reserved")))
        && std::fs::symlink_metadata(journal_path(root, id))
            .is_err_and(|error| error.kind() == std::io::ErrorKind::NotFound)
        && !metadata(root, id).is_ok_and(|meta| meta.shared)
        && !std::fs::symlink_metadata(root.join(format!("{id}.jsonl")))
            .is_ok_and(|meta| meta.is_file() && meta.len() > 0)
}

fn legacy_exists(runtime: &Path, id: &str) -> bool {
    let directory = runtime.join(id);
    ["request.json", "messages.ndjson", "events.ndjson"]
        .iter()
        .any(|name| directory.join(name).is_file())
}

// Earlier Gradio runs wrote UI sidecars even when the native runner never
// committed a transcript. Treat those records as an attempt, never as context.
fn previous_attempt(runtime: &Path, id: &str, meta: &Metadata, events: &[Value]) -> Option<Value> {
    if !meta.shared || events.iter().any(|event| event["type"] == "turn_start") {
        return None;
    }
    let directory = runtime.join(id);
    let request: Value =
        serde_json::from_slice(&store_file::read(directory.join("request.json")).ok()?).ok()?;
    let prompt = request["prompt"]
        .as_str()
        .filter(|prompt| !prompt.trim().is_empty())?;
    let (display_events, _) = read_events(&directory.join("events.ndjson"));
    let status = match display_events
        .iter()
        .rev()
        .find(|event| matches!(event["type"].as_str(), Some("done" | "error")))
    {
        Some(event) if event["result"] == "cancelled" => "cancelled",
        Some(event) if event["type"] == "error" || event["result"] == "failed" => "failed",
        _ => "interrupted",
    };
    let tools: Vec<_> = if events.is_empty() {
        &display_events
    } else {
        events
    }
    .iter()
    .filter(|event| matches!(event["type"].as_str(), Some("tool_request" | "tool_result")))
    .cloned()
    .collect();
    Some(
        json!({"id": format!("previous-{id}"), "prompt": prompt, "status": status, "events": tools}),
    )
}

fn read_events(path: &Path) -> (Vec<Value>, Option<String>) {
    let bytes = match store_file::read(path) {
        Ok(bytes) => bytes,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return (vec![], None),
        Err(error) => return (vec![], Some(error.to_string())),
    };
    let mut events = Vec::new();
    let mut warning = None;
    for (index, line) in bytes.split(|byte| *byte == b'\n').enumerate() {
        if line.iter().all(u8::is_ascii_whitespace) {
            continue;
        }
        match serde_json::from_slice::<Value>(line) {
            Ok(event) if event.is_object() => events.push(event),
            _ => {
                warning
                    .get_or_insert_with(|| format!("Malformed tool event on line {}", index + 1));
            }
        }
    }
    (events, warning)
}

fn plain_file(path: &Path) -> bool {
    std::fs::symlink_metadata(path).is_ok_and(|meta| meta.is_file())
}

fn legacy_view(root: &Path, runtime: &Path, id: &str) -> Result<Value> {
    let directory = runtime.join(id);
    if !std::fs::symlink_metadata(&directory).is_ok_and(|meta| meta.is_dir())
        || !legacy_exists(runtime, id)
    {
        bail!("Conversation does not exist");
    }
    if !is_legacy(root, runtime, id) {
        bail!("Conversation does not exist");
    }
    let mut meta = metadata(root, id)?;
    let request_path = directory.join("request.json");
    let request: Value = if plain_file(&request_path) {
        serde_json::from_slice(&store_file::read(&request_path)?)?
    } else {
        Value::Null
    };
    let catalog = runtime.with_file_name("workspaces.json");
    let mut memberships = Vec::new();
    if let Some(bytes) = optional_read(&catalog)? {
        let catalog: Value = serde_json::from_slice(&bytes)?;
        for (workspace, entry) in catalog
            .as_object()
            .context("Invalid legacy workspace catalog")?
        {
            if entry["sessions"]
                .as_array()
                .is_some_and(|ids| ids.iter().any(|item| item.as_str() == Some(id)))
            {
                memberships.push(workspace.clone());
            }
        }
    }
    meta.workspace_id = match memberships.as_slice() {
        _ if metadata_path(root, id).exists() => meta.workspace_id,
        [workspace] => workspace.clone(),
        [] => request["workspace_id"].as_str().unwrap_or("general").into(),
        _ => bail!("Legacy conversation has ambiguous workspace membership"),
    };
    validate(&meta.workspace_id)?;
    use cersei::types::Message;
    let messages_path = directory.join("messages.ndjson");
    let events_path = directory.join("events.ndjson");
    let (events, warning) = read_events(&events_path);
    let mut messages = Vec::new();
    if plain_file(&messages_path) {
        for line in String::from_utf8(store_file::read(messages_path)?)?
            .lines()
            .filter(|line| !line.trim().is_empty())
        {
            let record: Value = serde_json::from_str(line)?;
            if let Some(content) = record["content"].as_str() {
                match record["role"].as_str() {
                    Some("user") => messages.push(Message::user(content)),
                    Some("assistant") => messages.push(Message::assistant(content)),
                    _ => {}
                }
            }
        }
    } else if let Some(prompt) = request["prompt"].as_str() {
        messages.push(Message::user(prompt));
        let reply: String = events
            .iter()
            .filter(|event| event["type"] == "delta")
            .filter_map(|event| event["content"].as_str())
            .collect();
        if !reply.is_empty() {
            messages.push(Message::assistant(reply));
        }
    }
    let timestamp = std::fs::metadata(&directory)?
        .modified()
        .ok()
        .and_then(format_system_time_rfc3339);
    let title = derive_title(&meta, &messages);
    Ok(json!({
        "id": id, "title": title, "prompt": title, "timestamp": timestamp,
        "workspace_id": meta.workspace_id, "deleted": meta.deleted, "legacy": true,
        "message_count": messages.len(), "messages": messages, "events": events,
        "events_warning": warning
    }))
}

fn format_system_time_rfc3339(time: std::time::SystemTime) -> Option<String> {
    let duration = time.duration_since(std::time::UNIX_EPOCH).ok()?;
    let total_secs = duration.as_secs();
    let nanos = duration.subsec_nanos();
    let days = (total_secs / 86_400) as i64;
    let rem = total_secs % 86_400;
    let hour = rem / 3_600;
    let minute = (rem % 3_600) / 60;
    let second = rem % 60;

    // Howard Hinnant's civil-from-days algorithm (UTC, proleptic Gregorian).
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1_460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = y + if month <= 2 { 1 } else { 0 };

    Some(format!(
        "{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}.{nanos:09}Z"
    ))
}

pub fn digest(bytes: &[u8]) -> String {
    use sha2::{Digest, Sha256};
    format!("{:x}", Sha256::digest(bytes))
}

pub fn messages_digest(messages: &[cersei::types::Message]) -> Result<String> {
    Ok(digest(&serde_json::to_vec(messages)?))
}

fn optional_read(path: &Path) -> Result<Option<Vec<u8>>> {
    match store_file::read(path) {
        Ok(bytes) => Ok(Some(bytes)),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error.into()),
    }
}

#[derive(Clone, Default, Serialize, Deserialize)]
struct Generation {
    digest: Option<String>,
    attempts: Vec<uuid::Uuid>,
}

#[derive(Serialize, Deserialize)]
struct Commit {
    stage: uuid::Uuid,
    previous: Generation,
    next: Generation,
}

fn journal_path(root: &Path, id: &str) -> PathBuf {
    root.join(format!("{id}.commit.json"))
}

fn stage_path(root: &Path, id: &str, stage: uuid::Uuid) -> PathBuf {
    root.join(format!("{id}.{stage}.transcript-stage"))
}

fn backup_path(stage: &Path) -> PathBuf {
    stage.with_extension("transcript-backup")
}

// The stage and previous snapshot are durable before the journal is published.
// The stage disappears when it replaces the transcript. Keep the previous
// snapshot until that rename has been synced to the directory.
fn transcript_state(root: &Path, id: &str) -> Result<(Option<Vec<u8>>, Generation)> {
    validate(id)?;
    transcript_snapshot(root, id, || {})
}

fn transcript_snapshot(
    root: &Path,
    id: &str,
    mut after_read: impl FnMut(),
) -> Result<(Option<Vec<u8>>, Generation)> {
    let path = root.join(format!("{id}.jsonl"));
    let journal_path = journal_path(root, id);
    for _ in 0..8 {
        let journal = optional_read(&journal_path)?;
        let commit = journal
            .as_deref()
            .map(serde_json::from_slice::<Commit>)
            .transpose()?;
        let bytes = optional_read(&path)?;
        after_read();
        let actual = bytes.as_deref().map(digest);
        let staged = match &commit {
            Some(commit) => match store_file::open(
                &stage_path(root, id, commit.stage),
                rustix::fs::OFlags::RDONLY,
            ) {
                Ok(_) => true,
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => false,
                Err(error) => return Err(error.into()),
            },
            None => false,
        };
        let generation = if let Some(commit) = commit {
            let expected = if staged {
                &commit.previous
            } else {
                &commit.next
            };
            if expected.digest != actual
                && (bytes.is_none() || actual == commit.previous.digest)
                && commit.previous.digest.is_some()
            {
                let backup = optional_read(&backup_path(&stage_path(root, id, commit.stage)))?;
                if backup.as_deref().map(digest) == commit.previous.digest
                    && optional_read(&journal_path)? == journal
                    && optional_read(&path)? == bytes
                {
                    return Ok((backup, commit.previous));
                }
            }
            if staged {
                commit.previous
            } else {
                commit.next
            }
        } else {
            let meta = metadata(root, id)?;
            if optional_read(&journal_path)? != journal {
                continue;
            }
            if meta.tracks_transcript {
                bail!("Conversation transcript commit journal is missing");
            }
            if bytes.is_none() {
                let (events, warning) = read_events(&root.join(format!("{id}.events.ndjson")));
                if meta.forked_from.is_some()
                    || optional_read(&root.join(format!("{id}.context.json")))?.is_some()
                    || warning.is_some()
                    || events
                        .iter()
                        .any(|event| event["type"] == "turn_end" && event["status"] == "completed")
                {
                    if optional_read(&journal_path)? != journal {
                        continue;
                    }
                    bail!("Committed conversation transcript is missing or unverifiable");
                }
            }
            Generation {
                digest: actual.clone(),
                attempts: vec![],
            }
        };
        if optional_read(&journal_path)? == journal && generation.digest == actual {
            return Ok((bytes, generation));
        }
    }
    bail!("Committed conversation transcript is missing, changing, or does not match its digest")
}

fn generation_revision(generation: &Generation) -> Result<String> {
    Ok(digest(&serde_json::to_vec(generation)?))
}

pub fn revision(root: &Path, id: &str) -> Result<String> {
    let (_, generation) = transcript_state(root, id)?;
    generation_revision(&generation)
}

pub fn empty_revision() -> Result<String> {
    generation_revision(&Generation::default())
}

pub fn check_revision(root: &Path, id: &str, selected: &str) -> Result<()> {
    anyhow::ensure!(
        revision(root, id)? == selected,
        "Conversation changed after selection. Reload it before sending."
    );
    Ok(())
}

fn prepare_commit(
    root: &Path,
    id: &str,
    bytes: &[u8],
    (previous_bytes, previous): (Option<Vec<u8>>, Generation),
    attempts: Vec<uuid::Uuid>,
) -> Result<PathBuf> {
    let commit = Commit {
        stage: uuid::Uuid::new_v4(),
        previous,
        next: Generation {
            digest: Some(digest(bytes)),
            attempts,
        },
    };
    let stage = stage_path(root, id, commit.stage);
    if let Some(previous_bytes) = previous_bytes {
        store_file::create(&backup_path(&stage), &previous_bytes)?;
    }
    store_file::create(&stage, bytes)?;
    // Keep the stage even if journal publication reports a directory sync
    // failure: the new journal may already be visible and reference it.
    write_commit(root, id, &commit)?;
    Ok(stage)
}

fn write_commit(root: &Path, id: &str, commit: &Commit) -> Result<()> {
    let journal = journal_path(root, id);
    let temporary = journal.with_extension(format!("{}.tmp", commit.stage));
    let encoded = serde_json::to_vec(commit)?;
    if let Err(error) = store_file::create(&temporary, &encoded)
        .and_then(|()| store_file::rename(&temporary, &journal))
    {
        let _ = store_file::remove(&temporary);
        return Err(error.into());
    }
    Ok(())
}

fn publish_transcript(stage: &Path, transcript: &Path) -> Result<()> {
    store_file::rename(stage, transcript)?;
    // Publication already succeeded. A leftover backup is harmless.
    let _ = store_file::remove(&backup_path(stage));
    Ok(())
}

pub fn commit_transcript(
    root: &Path,
    id: &str,
    bytes: &[u8],
    attempt: Option<uuid::Uuid>,
) -> Result<()> {
    let previous = transcript_state(root, id)?;
    let mut attempts = previous.1.attempts.clone();
    attempts.extend(attempt);
    let stage = prepare_commit(root, id, bytes, previous, attempts)?;
    let mut meta = metadata(root, id)?;
    if !meta.tracks_transcript {
        meta.tracks_transcript = true;
        save_metadata(root, id, &meta)?;
    }
    publish_transcript(&stage, &root.join(format!("{id}.jsonl")))?;
    Ok(())
}

pub fn load_messages(root: &Path, id: &str) -> Result<Vec<cersei::types::Message>> {
    let (bytes, _) = transcript_state(root, id)?;
    decode_messages(bytes)
}

fn decode_messages(bytes: Option<Vec<u8>>) -> Result<Vec<cersei::types::Message>> {
    String::from_utf8(bytes.unwrap_or_default())?
        .lines()
        .filter(|line| !line.trim().is_empty())
        .map(|line| Ok(serde_json::from_str(line)?))
        .collect()
}

pub fn conversation_ids(root: &Path) -> impl Iterator<Item = String> {
    store_file::entries(root)
        .into_iter()
        .flatten()
        .filter_map(|name| {
            let id = name
                .strip_suffix(".jsonl")
                .or_else(|| name.strip_suffix(".events.ndjson"))
                .or_else(|| name.strip_suffix(".commit.json"))?;
            valid_session_stem(id).then(|| id.to_owned())
        })
}

fn session_timestamp(path: &Path) -> Option<String> {
    store_file::open(path, rustix::fs::OFlags::RDONLY)
        .ok()?
        .metadata()
        .ok()?
        .modified()
        .ok()
        .and_then(format_system_time_rfc3339)
}

fn derive_title(meta: &Metadata, messages: &[cersei::types::Message]) -> String {
    if let Some(title) = meta
        .title
        .as_deref()
        .map(str::trim)
        .filter(|title| !title.is_empty())
    {
        return title.to_string();
    }
    if let Some(text) = messages
        .iter()
        .filter(|m| matches!(m.role, cersei::types::Role::User))
        .find_map(|m| {
            let collapsed = m
                .get_all_text()
                .split_whitespace()
                .collect::<Vec<_>>()
                .join(" ");
            (!collapsed.is_empty()).then_some(collapsed)
        })
    {
        return text.chars().take(80).collect();
    }
    let has_user_image = messages.iter().any(|m| {
        matches!(m.role, cersei::types::Role::User)
            && m.content_blocks()
                .iter()
                .any(|block| matches!(block, cersei::types::ContentBlock::Image { .. }))
    });
    if has_user_image {
        "Image conversation".into()
    } else {
        "Empty conversation".into()
    }
}

pub async fn command(root: &Path, args: &[String]) -> Result<Value> {
    import_runtime_catalog(root)?;
    command_with_runtime(root, &runtime_sessions_dir(), args).await
}

async fn command_with_runtime(root: &Path, runtime: &Path, args: &[String]) -> Result<Value> {
    store_file::create_dir_all(root)?;
    let operation = args.first().map(String::as_str).unwrap_or("list");
    if operation == "list" {
        let workspace_filter = if let Some(index) = args.iter().position(|arg| arg == "--workspace")
        {
            let workspace = args.get(index + 1).context("Workspace identity required")?;
            validate(workspace)?;
            Some(workspace.as_str())
        } else {
            None
        };
        let include_all = args.iter().any(|arg| arg == "--all");
        let deleted_only = args.iter().any(|arg| arg == "--deleted");
        let mut sessions = Vec::new();
        let runtime_ids = store_file::entries(runtime).unwrap_or_default();
        let ids: std::collections::BTreeSet<_> = conversation_ids(root)
            .chain(runtime_ids.iter().cloned())
            .collect();
        for id in ids {
            if !crate::memory::valid_id(&id) || is_legacy(root, runtime, &id) {
                continue;
            }
            let Ok(meta) = metadata(root, &id) else {
                continue;
            };
            if let Some(workspace) = workspace_filter {
                if meta.workspace_id != workspace {
                    continue;
                }
            }
            if deleted_only {
                if !meta.deleted {
                    continue;
                }
            } else if meta.deleted && !include_all {
                continue;
            }
            let Ok(messages) = load_messages(root, &id) else {
                continue;
            };
            let (events, _) = read_events(&root.join(format!("{id}.events.ndjson")));
            let historical = if messages.is_empty() {
                previous_attempt(runtime, &id, &meta, &events)
            } else {
                None
            };
            if messages.is_empty()
                && historical.is_none()
                && !events.iter().any(|event| event["type"] == "turn_start")
            {
                continue;
            }
            let title = display_title(&meta, &messages, &events, historical.as_ref());
            let timestamp = session_timestamp(&root.join(format!("{id}.jsonl")))
                .or_else(|| session_timestamp(&root.join(format!("{id}.events.ndjson"))))
                .or_else(|| {
                    historical
                        .as_ref()
                        .and_then(|_| session_timestamp(&runtime.join(&id).join("request.json")))
                });
            sessions.push(json!({
                "id": id,
                "prompt": title,
                "title": title,
                "timestamp": timestamp,
                "forked_from": meta.forked_from,
                "deleted": meta.deleted,
                "workspace_id": meta.workspace_id,
                "message_count": messages.len(),
            }));
        }
        for entry in runtime_ids {
            let id = entry.as_str();
            if !valid_session_stem(id) {
                continue;
            }
            if !is_legacy(root, runtime, id) {
                continue;
            }
            if let Ok(mut view) = legacy_view(root, runtime, id) {
                if workspace_filter.is_some_and(|workspace| view["workspace_id"] != workspace)
                    || (deleted_only && view["deleted"] != true)
                    || (!deleted_only && !include_all && view["deleted"] == true)
                {
                    continue;
                }
                let fields = view.as_object_mut().unwrap();
                fields.remove("messages");
                fields.remove("events");
                sessions.push(view);
            }
        }
        sessions.sort_by(|a, b| {
            b["timestamp"]
                .as_str()
                .cmp(&a["timestamp"].as_str())
                .then_with(|| a["id"].as_str().cmp(&b["id"].as_str()))
        });
        return Ok(Value::Array(sessions));
    }
    let id = args.get(1).context("A conversation ID is required")?;
    validate(id)?;
    let _mutation_lock = if operation != "show" {
        Some(lock(root, id)?)
    } else {
        None
    };
    let legacy = if is_legacy(root, runtime, id) {
        Some(legacy_view(root, runtime, id)?)
    } else {
        None
    };
    let mut meta = metadata(root, id)?;
    let events_path = root.join(format!("{id}.events.ndjson"));
    let (events, events_warning) = read_events(&events_path);
    let transcript_path = root.join(format!("{id}.jsonl"));
    let historical = if !plain_file(&transcript_path) {
        previous_attempt(runtime, id, &meta, &events)
    } else {
        None
    };
    if legacy.is_none()
        && historical.is_none()
        && !plain_file(&transcript_path)
        && !plain_file(&events_path)
        && !meta.tracks_transcript
        && std::fs::symlink_metadata(journal_path(root, id))
            .is_err_and(|error| error.kind() == std::io::ErrorKind::NotFound)
    {
        bail!("Conversation does not exist");
    }
    if let Some(view) = &legacy {
        meta.workspace_id = view["workspace_id"]
            .as_str()
            .context("Missing workspace")?
            .into();
    }
    if let Some(index) = args.iter().position(|arg| arg == "--workspace") {
        let workspace = args.get(index + 1).context("Workspace identity required")?;
        validate(workspace)?;
        if &meta.workspace_id != workspace {
            bail!("Conversation belongs to another workspace");
        }
    }
    match operation {
        "show" => {
            if meta.deleted {
                bail!("Conversation is deleted; restore it first");
            }
            if let Some(view) = legacy {
                return Ok(view);
            }
            let (bytes, generation) = transcript_state(root, id)?;
            let messages = decode_messages(bytes)?;
            let title = display_title(&meta, &messages, &events, historical.as_ref());
            let mut display_attempts = attempts(&events);
            for entry in &mut display_attempts {
                if entry["id"]
                    .as_str()
                    .and_then(|id| uuid::Uuid::parse_str(id).ok())
                    .is_some_and(|id| generation.attempts.contains(&id))
                {
                    entry["status"] = json!("completed");
                }
            }
            display_attempts.extend(historical);
            Ok(json!({
                "id": id,
                "title": title,
                "deleted": meta.deleted,
                "messages": messages,
                "revision": generation_revision(&generation)?,
                "events": events,
                "attempts": display_attempts,
                "events_warning": events_warning,
                "working_dir": meta.working_dir,
                "forked_from": meta.forked_from,
                "workspace_id": meta.workspace_id,
            }))
        }
        "fork" => {
            if let Some(index) = args.iter().position(|arg| arg == "--revision") {
                check_revision(root, id, args.get(index + 1).context("Revision required")?)?;
            }
            if legacy.is_some() {
                bail!("Original model context is unavailable for this archived conversation");
            }
            if meta.deleted {
                bail!("Cannot fork a deleted conversation");
            }
            let target = args
                .get(2)
                .filter(|arg| !arg.starts_with("--"))
                .cloned()
                .unwrap_or_else(|| uuid::Uuid::new_v4().to_string());
            validate(&target)?;
            let _target_lock = lock(root, &target)?;
            reserve(root, runtime, &target)?;
            // Publish the transcript last so browse never sees a partially prepared fork.
            let (transcript, generation) = transcript_state(root, id)?;
            let copied = (|| -> Result<()> {
                for extension in ["events.ndjson", "context.json"] {
                    let source = root.join(format!("{id}.{extension}"));
                    if source.exists() {
                        store_file::create(
                            &root.join(format!("{target}.{extension}")),
                            &store_file::read(source)?,
                        )?;
                    }
                }
                if let Some(historical) = &historical {
                    persist_previous_attempt(root, &target, historical)?;
                }
                save_metadata(
                    root,
                    &target,
                    &Metadata {
                        title: meta.title.map(|title| format!("Fork: {title}")),
                        forked_from: Some(id.clone()),
                        deleted: false,
                        workspace_id: meta.workspace_id.clone(),
                        working_dir: meta.working_dir.clone(),
                        shared: meta.shared,
                        context_fingerprint: meta.context_fingerprint.clone(),
                        tracks_transcript: true,
                    },
                )?;
                let stage = prepare_commit(
                    root,
                    &target,
                    transcript.as_deref().unwrap_or_default(),
                    (None, Generation::default()),
                    generation.attempts,
                )?;
                publish_transcript(&stage, &root.join(format!("{target}.jsonl")))?;
                Ok(())
            })();
            if copied.is_err() {
                for extension in [
                    "events.ndjson",
                    "context.json",
                    "meta.json",
                    "commit.json",
                    "reserved",
                ] {
                    let _ = store_file::remove(&root.join(format!("{target}.{extension}")));
                }
            }
            copied?;
            Ok(json!({"id": target, "forked_from": id}))
        }
        "rename" => {
            if meta.deleted {
                bail!("Conversation is deleted; restore it first");
            }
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

fn attempts(events: &[Value]) -> Vec<Value> {
    let mut attempts: Vec<Value> = Vec::new();
    let mut indices = std::collections::HashMap::new();
    for event in events {
        let Some(id) = event["turn_id"].as_str() else {
            continue;
        };
        match event["type"].as_str() {
            Some("turn_start") => {
                indices.insert(id, attempts.len());
                attempts.push(json!({
                    "id": id, "prompt": event["prompt"], "status": "interrupted", "events": []
                }));
            }
            Some(kind) => {
                if let Some(&index) = indices.get(id) {
                    if kind == "turn_end" {
                        attempts[index]["status"] = event["status"].clone();
                    } else if let Some(tool_events) = attempts[index]["events"].as_array_mut() {
                        tool_events.push(event.clone());
                    }
                }
            }
            None => {}
        }
    }
    attempts
}

fn display_title(
    meta: &Metadata,
    messages: &[cersei::types::Message],
    events: &[Value],
    historical: Option<&Value>,
) -> String {
    if messages.is_empty() && meta.title.is_none() {
        let prompt = events
            .iter()
            .find_map(|event| {
                (event["type"] == "turn_start")
                    .then(|| event["prompt"].as_str())
                    .flatten()
            })
            .or_else(|| historical.and_then(|event| event["prompt"].as_str()));
        if let Some(prompt) = prompt {
            return derive_title(meta, &[cersei::types::Message::user(prompt)]);
        }
    }
    derive_title(meta, messages)
}

fn persist_previous_attempt(root: &Path, id: &str, attempt: &Value) -> Result<()> {
    let turn_id = &attempt["id"];
    record_event_in(
        root,
        id,
        json!({
            "type": "turn_start", "turn_id": turn_id, "prompt": attempt["prompt"]
        }),
    )?;
    for event in attempt["events"].as_array().into_iter().flatten() {
        let mut event = event.clone();
        event["turn_id"] = turn_id.clone();
        record_event_in(root, id, event)?;
    }
    record_event_in(
        root,
        id,
        json!({
            "type": "turn_end", "turn_id": turn_id, "status": attempt["status"]
        }),
    )
}

pub struct Attempt<'a> {
    root: &'a Path,
    session: &'a str,
    id: uuid::Uuid,
    finished: bool,
}

impl<'a> Attempt<'a> {
    pub fn start(root: &'a Path, session: &'a str, prompt: &str, id: uuid::Uuid) -> Result<Self> {
        validate(session)?;
        if !plain_file(&root.join(format!("{session}.jsonl"))) {
            let meta = metadata(root, session)?;
            let (events, _) = read_events(&root.join(format!("{session}.events.ndjson")));
            if let Some(previous) =
                previous_attempt(&runtime_sessions_dir(), session, &meta, &events)
            {
                persist_previous_attempt(root, session, &previous)?;
            }
        }
        let attempt = Self {
            root,
            session,
            id,
            finished: false,
        };
        attempt.record(json!({"type": "turn_start", "prompt": prompt, "status": "running"}))?;
        Ok(attempt)
    }

    pub fn id(&self) -> String {
        self.id.to_string()
    }

    pub fn record(&self, mut event: Value) -> Result<()> {
        event["turn_id"] = json!(self.id());
        record_event_in(self.root, self.session, event)
    }

    pub fn record_completion(&mut self) {
        // The transcript journal already records this attempt as committed.
        self.finished = true;
        if let Err(error) = self.finish("completed") {
            tracing::warn!(%error, "Could not append the completed turn event");
        }
    }

    pub fn finish(&mut self, status: &str) -> Result<()> {
        self.record(json!({"type": "turn_end", "status": status}))?;
        self.finished = true;
        Ok(())
    }
}

impl Drop for Attempt<'_> {
    fn drop(&mut self) {
        if !self.finished {
            let _ = self.finish("failed");
        }
    }
}

pub fn record_event_in(root: &Path, id: &str, event: Value) -> Result<()> {
    use std::io::{Read, Seek, SeekFrom, Write};
    validate(id)?;
    store_file::create_dir_all(root)?;
    use rustix::fs::OFlags;
    let mut file = store_file::open(
        &root.join(format!("{id}.events.ndjson")),
        OFlags::CREATE | OFlags::APPEND | OFlags::RDWR,
    )?;
    if file.metadata()?.len() > 0 {
        let mut last = [0];
        file.seek(SeekFrom::End(-1))?;
        file.read_exact(&mut last)?;
        if last[0] != b'\n' {
            file.write_all(b"\n")?;
        }
    }
    let mut line = serde_json::to_vec(&event)?;
    line.push(b'\n');
    file.write_all(&line)?;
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
    // Existing metadata already protects the workspace from deletion. Avoid
    // contending with unrelated catalog edits while committing an active turn.
    let _catalog_lock = if metadata_path(root, id).exists() {
        None
    } else {
        Some(catalog_lock(root)?)
    };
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
    store_file::create_dir_all(root)?;
    save_metadata(root, id, &meta)
}

pub fn workspace_catalog(root: &Path) -> Result<Value> {
    let path = root.join("workspaces.json");
    if let Some(bytes) = optional_read(&path)? {
        let catalog: Value = serde_json::from_slice(&bytes)?;
        if !catalog.is_object() || catalog.get("general").is_none() {
            bail!("Invalid workspace catalog");
        }
        return Ok(catalog);
    }
    Ok(json!({"general": {"name": "General", "sessions": []}}))
}

pub fn import_runtime_catalog(root: &Path) -> Result<()> {
    let catalog = runtime_sessions_dir().with_file_name("workspaces.json");
    if optional_read(&catalog)?.is_some() && !root.join("legacy-workspaces-imported").exists() {
        workspace_command(
            root,
            &["import".into(), catalog.to_string_lossy().into_owned()],
        )?;
    }
    Ok(())
}

pub fn workspace_command(root: &Path, args: &[String]) -> Result<Value> {
    store_file::create_dir_all(root)?;
    let operation = args.first().map(String::as_str).unwrap_or("list");
    let _lock = if operation != "list" {
        Some(catalog_lock(root)?)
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
            let source = runtime_sessions_dir().with_file_name("workspaces.json");
            if Path::new(id) != source {
                bail!("Legacy workspace import requires the configured runtime catalog");
            }
            let legacy: Value = serde_json::from_slice(&store_file::read(source)?)?;
            let entries = legacy
                .as_object()
                .context("Invalid legacy workspace catalog")?;
            // Validate the whole import before publishing any metadata.
            let mut memberships = std::collections::HashMap::new();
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
                        let sid = sid.as_str().context("Invalid conversation ID")?;
                        validate(sid)?;
                        if memberships
                            .insert(sid, wid)
                            .is_some_and(|previous| previous != wid)
                        {
                            bail!("Legacy conversation has ambiguous workspace membership");
                        }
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
            store_file::create(&temporary, &serde_json::to_vec(&catalog)?)?;
            store_file::rename(&temporary, &root.join("workspaces.json"))?;
            store_file::create(&marker, b"Imported legacy UI workspace membership")?;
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
            // The catalog lock excludes a concurrent first binding. Metadata
            // protects reserved, active, deleted, and imported conversations.
            for filename in store_file::entries(root)? {
                if let Some(sid) = filename.strip_suffix(".meta.json") {
                    if valid_session_stem(sid) && workspace_for(root, sid)? == *id {
                        bail!("Workspace contains conversations");
                    }
                }
            }
            let runtime = runtime_sessions_dir();
            match store_file::entries(&runtime) {
                Ok(entries) => {
                    for filename in entries {
                        if valid_session_stem(&filename) {
                            let sid = filename.as_str();
                            if is_legacy(root, &runtime, sid)
                                && legacy_view(root, &runtime, sid)?["workspace_id"] == *id
                            {
                                bail!("Workspace contains legacy conversations");
                            }
                        }
                    }
                }
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
                Err(error) => return Err(error.into()),
            }
            catalog.as_object_mut().unwrap().remove(id);
        }
        _ => bail!("Unknown workspace operation"),
    }
    let temporary = root.join(format!("workspaces.{}.tmp", uuid::Uuid::new_v4()));
    store_file::create(&temporary, &serde_json::to_vec(&catalog)?)?;
    store_file::rename(&temporary, &root.join("workspaces.json"))?;
    Ok(catalog)
}

fn valid_session_stem(id: &str) -> bool {
    crate::memory::valid_id(id)
}

pub fn lock(root: &Path, id: &str) -> Result<std::fs::File> {
    validate(id)?;
    store_file::create_dir_all(root)?;
    lock_file(&root.join(format!("{id}.lock")))
}

fn catalog_lock(root: &Path) -> Result<std::fs::File> {
    store_file::create_dir_all(root)?;
    lock_file(&root.join(".workspace-catalog.lock"))
}

fn lock_file(path: &Path) -> Result<std::fs::File> {
    use rustix::fs::OFlags;
    let file = store_file::open(path, OFlags::CREATE | OFlags::RDWR)?;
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
    let mut matches = Vec::new();
    for id in conversation_ids(root).collect::<std::collections::BTreeSet<_>>() {
        if workspace_for(root, &id)? != workspace || metadata(root, &id)?.deleted {
            continue;
        }
        for message in load_messages(root, &id)? {
            let text = message.get_all_text();
            if text.to_lowercase().contains(&query) {
                matches.push(
                    json!({"session_id":id, "text":text.chars().take(2000).collect::<String>()}),
                );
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
    use cersei::memory::Memory;
    use cersei_memory::JsonlMemory;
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
        record_event_in(&root, "source", event).unwrap();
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

    #[tokio::test]
    async fn list_survives_corrupt_session_and_supports_deleted_filter_and_derived_titles() {
        let root = std::env::temp_dir().join(format!("alfred-list-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let store = JsonlMemory::new(root.clone());

        // Legacy session without .meta.json, including tool_use + tool_result + metadata
        let tool_messages = vec![
            cersei::types::Message::user("Inspect Cargo.toml"),
            cersei::types::Message {
                role: cersei::types::Role::Assistant,
                content: cersei::types::MessageContent::Blocks(vec![
                    cersei::types::ContentBlock::Text {
                        text: "Checking.".into(),
                    },
                    cersei::types::ContentBlock::ToolUse {
                        id: "call_1".into(),
                        name: "Read".into(),
                        input: json!({"path": "Cargo.toml"}),
                    },
                ]),
                id: Some("msg_1".into()),
                metadata: Some(cersei::types::MessageMetadata {
                    model: Some("test-model".into()),
                    usage: None,
                    stop_reason: Some(cersei::types::StopReason::ToolUse),
                    provider_data: Value::Null,
                }),
            },
            cersei::types::Message::user_blocks(vec![cersei::types::ContentBlock::ToolResult {
                tool_use_id: "call_1".into(),
                content: cersei::types::ToolResultContent::Text("[package]".into()),
                is_error: Some(false),
            }]),
            cersei::types::Message::assistant("Done inspecting."),
        ];
        store.store("good-chat", &tool_messages).await.unwrap();
        // Corrupt session should not break listing, but show must fail explicitly.
        std::fs::write(root.join("corrupt-chat.jsonl"), "{not valid json\n").unwrap();

        let active = command(&root, &["list".into()]).await.unwrap();
        let items = active.as_array().unwrap();
        assert_eq!(items.len(), 1);
        assert_eq!(items[0]["id"], "good-chat");
        assert_eq!(items[0]["title"], "Inspect Cargo.toml");
        assert_eq!(items[0]["prompt"], "Inspect Cargo.toml");
        assert_eq!(items[0]["message_count"], 4);
        assert!(command(&root, &["show".into(), "corrupt-chat".into()])
            .await
            .is_err());

        // Rename preserves original .jsonl and updates title.
        let original_bytes = std::fs::read(root.join("good-chat.jsonl")).unwrap();
        command(
            &root,
            &["rename".into(), "good-chat".into(), "Cargo Audit".into()],
        )
        .await
        .unwrap();
        assert_eq!(
            std::fs::read(root.join("good-chat.jsonl")).unwrap(),
            original_bytes
        );
        let shown = command(&root, &["show".into(), "good-chat".into()])
            .await
            .unwrap();
        assert_eq!(shown["title"], "Cargo Audit");
        assert_eq!(shown["messages"][1]["metadata"]["model"], "test-model");

        // Recoverable delete hides from active list, surfaces in --deleted, blocks rename/show, and restores cleanly.
        command(&root, &["delete".into(), "good-chat".into()])
            .await
            .unwrap();
        assert!(command(&root, &["list".into()])
            .await
            .unwrap()
            .as_array()
            .unwrap()
            .is_empty());
        let deleted = command(&root, &["list".into(), "--deleted".into()])
            .await
            .unwrap();
        assert_eq!(deleted.as_array().unwrap().len(), 1);
        assert_eq!(deleted[0]["id"], "good-chat");
        assert!(
            command(&root, &["rename".into(), "good-chat".into(), "Nope".into()])
                .await
                .is_err()
        );
        command(&root, &["restore".into(), "good-chat".into()])
            .await
            .unwrap();
        assert_eq!(
            command(&root, &["show".into(), "good-chat".into()])
                .await
                .unwrap()["title"],
            "Cargo Audit"
        );
        assert_eq!(
            std::fs::read(root.join("good-chat.jsonl")).unwrap(),
            original_bytes
        );
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn legacy_view_checks_workspace_and_leaves_structured_events_intact() {
        let root = std::env::temp_dir().join(format!("alfred-legacy-{}", uuid::Uuid::new_v4()));
        let model = root.join("model");
        let runtime = root.join("sessions");
        let legacy = runtime.join("legacy");
        std::fs::create_dir_all(&legacy).unwrap();
        std::fs::write(
            root.join("workspaces.json"),
            r#"{"private":{"sessions":["legacy"]}}"#,
        )
        .unwrap();
        std::fs::write(
            legacy.join("request.json"),
            r#"{"prompt":"Saved legacy prompt"}"#,
        )
        .unwrap();
        let raw = b"{\"type\":\"tool_request\",\"name\":\"Read\",\"arguments\":{\"file_path\":\"notes.txt\"}}\n";
        std::fs::write(legacy.join("events.ndjson"), raw).unwrap();

        let call = |args: &[&str]| {
            args.iter()
                .map(|arg| (*arg).into())
                .collect::<Vec<String>>()
        };
        let items =
            command_with_runtime(&model, &runtime, &call(&["list", "--workspace", "general"]))
                .await
                .unwrap();
        assert_eq!(items, json!([]));
        let items =
            command_with_runtime(&model, &runtime, &call(&["list", "--workspace", "private"]))
                .await
                .unwrap();
        assert_eq!(items[0]["legacy"], true);
        let shown = command_with_runtime(
            &model,
            &runtime,
            &call(&["show", "legacy", "--workspace", "private"]),
        )
        .await
        .unwrap();
        assert_eq!(shown["messages"][0]["content"], "Saved legacy prompt");
        assert_eq!(shown["events"][0]["arguments"]["file_path"], "notes.txt");
        assert!(command_with_runtime(
            &model,
            &runtime,
            &call(&["show", "legacy", "--workspace", "general"])
        )
        .await
        .is_err());
        assert!(
            prepare_turn(&model, &runtime, "legacy", "private", Some(&root), &root)
                .unwrap_err()
                .to_string()
                .contains("read-only")
        );
        assert!(!metadata_path(&model, "legacy").exists());
        assert!(!model.join("legacy.jsonl").exists());
        assert_eq!(std::fs::read(legacy.join("events.ndjson")).unwrap(), raw);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn corrupt_event_sidecar_keeps_transcript_and_valid_events_readable() {
        let root = std::env::temp_dir().join(format!("alfred-events-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let transcript = b"{\"role\":\"user\",\"content\":\"Keep me\"}\n";
        let raw = b"{\"type\":\"tool_request\"}\n\xff";
        std::fs::write(root.join("chat.jsonl"), transcript).unwrap();
        std::fs::write(root.join("chat.events.ndjson"), raw).unwrap();
        let args = ["show".into(), "chat".into()];
        let shown = command_with_runtime(&root, &root.join("runtime"), &args)
            .await
            .unwrap();
        assert_eq!(shown["messages"][0]["content"], "Keep me");
        assert_eq!(shown["events"][0]["type"], "tool_request");
        assert_eq!(shown["events_warning"], "Malformed tool event on line 2");
        assert_eq!(std::fs::read(root.join("chat.events.ndjson")).unwrap(), raw);
        record_event_in(&root, "chat", json!({"type": "tool_result"})).unwrap();
        let shown = command_with_runtime(&root, &root.join("runtime"), &args)
            .await
            .unwrap();
        assert_eq!(shown["events"][1]["type"], "tool_result");
        assert!(std::fs::read(root.join("chat.events.ndjson"))
            .unwrap()
            .starts_with(raw));
        assert_eq!(std::fs::read(root.join("chat.jsonl")).unwrap(), transcript);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn native_history_refuses_symlinked_transcript_and_event_targets() {
        use std::os::unix::fs::symlink;
        let root = std::env::temp_dir().join(format!("alfred-unsafe-{}", uuid::Uuid::new_v4()));
        let sessions = root.join("sessions");
        std::fs::create_dir_all(&sessions).unwrap();
        let outside = root.join("outside");
        let content = "{\"role\":\"user\",\"content\":\"synthetic\",\"timestamp\":null}\n";
        std::fs::write(&outside, content).unwrap();
        symlink(&outside, sessions.join("unsafe.jsonl")).unwrap();
        symlink(&outside, sessions.join("unsafe.events.ndjson")).unwrap();
        assert!(load_messages(&sessions, "unsafe").is_err());
        assert_eq!(
            command_with_runtime(&sessions, &root.join("runtime"), &["list".into()])
                .await
                .unwrap(),
            json!([])
        );
        assert!(record_event_in(&sessions, "unsafe", json!({"type":"tool_result"})).is_err());
        assert_eq!(std::fs::read_to_string(outside).unwrap(), content);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn unique_session_id_is_valid_and_distinct() {
        let root = std::env::temp_dir().join(format!("alfred-uid-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&root).unwrap();
        let a = unique_session_id(&root).unwrap();
        let b = unique_session_id(&root).unwrap();
        assert_ne!(a, b);
        assert!(validate(&a).is_ok());
        assert!(validate(&b).is_ok());
        std::fs::remove_dir_all(root).unwrap();
    }
}

#[cfg(test)]
mod transcript_commit_tests {
    use super::*;
    use cersei::types::Message;

    #[tokio::test]
    async fn reader_crossing_publish_gets_messages_and_revision_from_one_generation() {
        let root = std::env::temp_dir().join(format!("alfred-publish-{}", uuid::Uuid::new_v4()));
        let id = "fixture";
        let lease = lock(&root, id).unwrap();
        let first = serde_json::to_vec(&Message::user("before")).unwrap();
        let second = serde_json::to_vec(&Message::user("after")).unwrap();
        commit_transcript(&root, id, &first, None).unwrap();
        let show = ["show".into(), id.into()];
        let runtime = root.join("runtime");
        let displayed = command_with_runtime(&root, &runtime, &show).await.unwrap();
        let previous = transcript_state(&root, id).unwrap();
        let stage = prepare_commit(&root, id, &second, previous, vec![]).unwrap();
        let mut pending = Some(stage);
        let (bytes, generation) = transcript_snapshot(&root, id, || {
            if let Some(stage) = pending.take() {
                store_file::rename(&stage, &root.join("fixture.jsonl")).unwrap();
            }
        })
        .unwrap();
        assert_eq!(bytes.unwrap(), second);
        let after = command_with_runtime(&root, &runtime, &show).await.unwrap();
        assert_eq!(after["revision"], generation_revision(&generation).unwrap());
        assert_ne!(after["revision"], displayed["revision"]);
        assert!(check_revision(&root, id, displayed["revision"].as_str().unwrap()).is_err());
        drop(lease);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn failed_publish_preserves_previous_revision_and_allows_retry() {
        let root =
            std::env::temp_dir().join(format!("alfred-publish-failure-{}", uuid::Uuid::new_v4()));
        let id = "fixture";
        let _lease = lock(&root, id).unwrap();
        let first = serde_json::to_vec(&Message::user("first")).unwrap();
        let second = serde_json::to_vec(&Message::user("second")).unwrap();
        let transcript = root.join("fixture.jsonl");
        commit_transcript(&root, id, &first, None).unwrap();
        let previous = transcript_state(&root, id).unwrap();
        let before = generation_revision(&previous.1).unwrap();
        let stage = prepare_commit(&root, id, &second, previous, vec![]).unwrap();
        // Force rename to fail after the pending journal is already durable.
        let directory = root.join("blocked");
        std::fs::create_dir(&directory).unwrap();
        assert!(store_file::rename(&stage, &directory).is_err());
        assert_eq!(revision(&root, id).unwrap(), before);
        assert_eq!(store_file::read(&transcript).unwrap(), first);
        // Exercise recovery when the primary name was lost during publication.
        std::fs::remove_file(&transcript).unwrap();
        assert_eq!(transcript_state(&root, id).unwrap().0.unwrap(), first);
        assert_eq!(revision(&root, id).unwrap(), before);
        commit_transcript(&root, id, &second, None).unwrap();
        assert_eq!(store_file::read(&transcript).unwrap(), second);
        assert_ne!(revision(&root, id).unwrap(), before);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn staged_and_committed_attempts_recover_without_turn_end() {
        let root = std::env::temp_dir().join(format!("alfred-commit-{}", uuid::Uuid::new_v4()));
        store_file::create_dir_all(&root).unwrap();
        let id = "fixture";
        let turn = uuid::Uuid::new_v4();
        record_event_in(
            &root,
            id,
            json!({"type":"turn_start", "turn_id":turn, "prompt":"fixture"}),
        )
        .unwrap();
        let bytes = serde_json::to_vec(&Message::user("fixture")).unwrap();
        let empty_revision = revision(&root, id).unwrap();
        let stage =
            prepare_commit(&root, id, &bytes, (None, Generation::default()), vec![turn]).unwrap();
        let show = ["show".into(), id.into()];
        let runtime = root.join("runtime");
        let before = command_with_runtime(&root, &runtime, &show).await.unwrap();
        assert_eq!(before["attempts"][0]["status"], "interrupted");
        assert_eq!(revision(&root, id).unwrap(), empty_revision);

        let transcript = root.join("fixture.jsonl");
        store_file::rename(&stage, &transcript).unwrap();
        let after = command_with_runtime(&root, &runtime, &show).await.unwrap();
        assert_eq!(after["attempts"][0]["status"], "completed");
        assert_eq!(after["messages"].as_array().unwrap().len(), 1);
        assert_ne!(revision(&root, id).unwrap(), empty_revision);

        let replacement = serde_json::to_vec(&Message::user("another")).unwrap();
        assert_eq!(bytes.len(), replacement.len());
        std::fs::write(&transcript, replacement).unwrap();
        assert!(load_messages(&root, id)
            .unwrap_err()
            .to_string()
            .contains("digest"));
        std::fs::remove_file(&transcript).unwrap();
        assert!(load_messages(&root, id)
            .unwrap_err()
            .to_string()
            .contains("missing"));
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn legacy_committed_events_cannot_resume_without_transcript() {
        let root = std::env::temp_dir().join(format!("alfred-missing-{}", uuid::Uuid::new_v4()));
        record_event_in(
            &root,
            "legacy",
            json!({"type":"turn_end", "status":"completed"}),
        )
        .unwrap();
        assert!(load_messages(&root, "legacy")
            .unwrap_err()
            .to_string()
            .contains("missing"));
        std::fs::remove_dir_all(root).unwrap();
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn symlinked_catalog_hides_private_legacy_history() {
        let root = std::env::temp_dir().join(format!("alfred-catalog-{}", uuid::Uuid::new_v4()));
        let runtime = root.join("sessions");
        let chat = runtime.join("archive");
        let model = root.join("model");
        store_file::create_dir_all(&chat).unwrap();
        store_file::create_dir_all(&model).unwrap();
        store_file::create(
            &chat.join("request.json"),
            br#"{"prompt":"private fixture"}"#,
        )
        .unwrap();
        let catalog = root.join("workspaces.json");
        store_file::create(&catalog, br#"{"private":{"sessions":["archive"]}}"#).unwrap();
        assert_eq!(
            legacy_view(&model, &runtime, "archive").unwrap()["workspace_id"],
            "private"
        );
        let target = root.join("private-catalog.json");
        std::fs::rename(&catalog, &target).unwrap();
        std::os::unix::fs::symlink(&target, &catalog).unwrap();
        assert!(legacy_view(&model, &runtime, "archive").is_err());
        let general = ["list", "--workspace", "general"].map(str::to_owned);
        assert_eq!(
            command_with_runtime(&model, &runtime, &general)
                .await
                .unwrap(),
            json!([])
        );
        std::fs::remove_dir_all(root).unwrap();
    }
}
