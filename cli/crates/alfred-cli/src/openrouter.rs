//! OpenRouter Chat Completions adapter. Request encoding derives from Cersei
//! 2c13628's OpenAI adapter (MIT). Terminal validation uses the raw SSE frames.
use cersei::provider::{
    CompletionRequest, CompletionStream, Provider, ProviderCapabilities, ProviderOptions,
};
use cersei::types::*;
use futures_util::StreamExt;
use serde_json::Value;
use std::collections::BTreeMap;
use tokio::sync::mpsc;

const CONNECT_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(10);
const IDLE_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(60);
const REQUEST_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(300);
const MAX_FRAME_BYTES: usize = 16 * 1024 * 1024;
const MAX_RESPONSE_BYTES: usize = 32 * 1024 * 1024;
const MAX_TOOLS: u64 = 128;

pub struct OpenRouter {
    key: String,
    endpoint: String,
    model: String,
    client: reqwest::Client,
    idle_timeout: std::time::Duration,
}

impl OpenRouter {
    pub fn new(key: &str, endpoint: &str, model: &str) -> Result<Self> {
        let url = url::Url::parse(endpoint).map_err(|_| failure("Invalid OpenRouter endpoint"))?;
        let loopback = match url.host() {
            Some(url::Host::Ipv4(address)) => address.is_loopback(),
            Some(url::Host::Ipv6(address)) => address.is_loopback(),
            _ => false,
        };
        let fixture_http =
            cfg!(test) && url.scheme() == "http" && loopback && key == "synthetic-loopback-fixture";
        if url.scheme() != "https" && !fixture_http {
            return Err(failure(
                "OpenRouter requires HTTPS outside loopback test fixtures",
            ));
        }
        let mut client = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .connect_timeout(CONNECT_TIMEOUT)
            .timeout(REQUEST_TIMEOUT);
        if loopback {
            client = client.no_proxy();
        }
        Ok(Self {
            key: key.into(),
            idle_timeout: IDLE_TIMEOUT,
            endpoint: format!("{}/chat/completions", endpoint.trim_end_matches('/')),
            model: model.into(),
            client: client
                .build()
                .map_err(|_| failure("Failed to initialize OpenRouter HTTP client"))?,
        })
    }
}

#[async_trait::async_trait]
impl Provider for OpenRouter {
    fn name(&self) -> &str {
        "openrouter"
    }

    fn context_window(&self, model: &str) -> u64 {
        cersei_agent::compact::context_window_for_model(model)
    }

    fn capabilities(&self, _: &str) -> ProviderCapabilities {
        ProviderCapabilities {
            streaming: true,
            tool_use: true,
            vision: true,
            thinking: false,
            system_prompt: true,
            caching: false,
        }
    }

    async fn complete(&self, request: CompletionRequest) -> Result<CompletionStream> {
        let model = if request.model.is_empty() {
            self.model.clone()
        } else {
            request.model.clone()
        };

        // Build OpenAI-format messages
        let mut api_messages: Vec<serde_json::Value> = Vec::new();

        if let Some(system) = &request.system {
            api_messages.push(serde_json::json!({
                "role": "system",
                "content": system,
            }));
        }

        for msg in &request.messages {
            match msg.role {
                Role::User => {
                    // Check if this is a tool result message
                    if let MessageContent::Blocks(blocks) = &msg.content {
                        for block in blocks {
                            if let ContentBlock::ToolResult {
                                tool_use_id,
                                content,
                                ..
                            } = block
                            {
                                api_messages.push(serde_json::json!({
                                    "role": "tool",
                                    "tool_call_id": tool_use_id,
                                    "content": content,
                                }));
                            }
                        }
                        // Collect text + multimodal (image/PDF) parts into a
                        // single user message. OpenAI takes content as an array
                        // of typed parts when any non-text media is present.
                        let mut parts: Vec<serde_json::Value> = Vec::new();
                        for block in blocks {
                            match block {
                                ContentBlock::Text { text } => {
                                    parts.push(serde_json::json!({
                                        "type": "text",
                                        "text": text,
                                    }));
                                }
                                ContentBlock::Image { source } => {
                                    if let Some(url) = openai_image_url(source) {
                                        parts.push(serde_json::json!({
                                            "type": "image_url",
                                            "image_url": { "url": url },
                                        }));
                                    }
                                }
                                ContentBlock::Document { source, .. } => {
                                    if let Some(part) = openai_file_part(source) {
                                        parts.push(part);
                                    }
                                }
                                _ => {}
                            }
                        }
                        match parts.as_slice() {
                            [] => {}
                            // A single text part collapses to a plain string for
                            // backward compatibility with text-only callers.
                            [only] if only["type"] == "text" => {
                                api_messages.push(serde_json::json!({
                                    "role": "user",
                                    "content": only["text"].clone(),
                                }));
                            }
                            _ => {
                                api_messages.push(serde_json::json!({
                                    "role": "user",
                                    "content": parts,
                                }));
                            }
                        }
                    } else {
                        api_messages.push(serde_json::json!({
                            "role": "user",
                            "content": msg.get_all_text(),
                        }));
                    }
                }
                Role::Assistant => {
                    // Check for tool_use blocks — serialize as tool_calls
                    if let MessageContent::Blocks(blocks) = &msg.content {
                        let tool_uses: Vec<&ContentBlock> = blocks
                            .iter()
                            .filter(|b| matches!(b, ContentBlock::ToolUse { .. }))
                            .collect();
                        if !tool_uses.is_empty() {
                            let tool_calls: Vec<serde_json::Value> = tool_uses
                                .iter()
                                .map(|b| {
                                    if let ContentBlock::ToolUse { id, name, input } = b {
                                        serde_json::json!({
                                            "id": id,
                                            "type": "function",
                                            "function": {
                                                "name": name,
                                                "arguments": input.to_string(),
                                            }
                                        })
                                    } else {
                                        serde_json::json!({})
                                    }
                                })
                                .collect();

                            let text_content: String = blocks
                                .iter()
                                .filter_map(|b| {
                                    if let ContentBlock::Text { text } = b {
                                        Some(text.as_str())
                                    } else {
                                        None
                                    }
                                })
                                .collect::<Vec<_>>()
                                .join("");

                            let mut asst_msg = serde_json::json!({
                                "role": "assistant",
                                "tool_calls": tool_calls,
                            });
                            if !text_content.is_empty() {
                                asst_msg["content"] = serde_json::json!(text_content);
                            }
                            api_messages.push(asst_msg);
                        } else {
                            api_messages.push(serde_json::json!({
                                "role": "assistant",
                                "content": msg.get_all_text(),
                            }));
                        }
                    } else {
                        api_messages.push(serde_json::json!({
                            "role": "assistant",
                            "content": msg.get_all_text(),
                        }));
                    }
                }
                Role::System => {
                    api_messages.push(serde_json::json!({
                        "role": "system",
                        "content": msg.get_all_text(),
                    }));
                }
            }
        }

        // GPT-5+ and o-series use max_completion_tokens; older models use max_tokens
        let use_new_param =
            model.starts_with("gpt-5") || model.starts_with("o1") || model.starts_with("o3");

        let mut body = if use_new_param {
            serde_json::json!({
                "model": model,
                "messages": api_messages,
                "max_completion_tokens": request.max_tokens,
                "stream": true,
                "stream_options": { "include_usage": true },
            })
        } else {
            serde_json::json!({
                "model": model,
                "messages": api_messages,
                "max_tokens": request.max_tokens,
                "stream": true,
                "stream_options": { "include_usage": true },
            })
        };

        if let Some(temp) = request.temperature {
            body["temperature"] = serde_json::json!(temp);
        }

        // Reasoning effort: provider-agnostic `reasoning_effort` option
        // ("minimal"/"low"/"medium"/"high"), mapped onto the OpenAI request body.
        // Only the o-series / gpt-5 reasoning models accept it.
        if let Some(effort) = reasoning_effort_for(&model, &request.options) {
            body["reasoning_effort"] = serde_json::json!(effort);
        }

        if !request.tools.is_empty() {
            let tools: Vec<serde_json::Value> = request
                .tools
                .iter()
                .map(|t| {
                    serde_json::json!({
                        "type": "function",
                        "function": {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.input_schema,
                        }
                    })
                })
                .collect();
            body["tools"] = serde_json::Value::Array(tools);
        }

        let request = self
            .client
            .post(&self.endpoint)
            .bearer_auth(&self.key)
            .json(&body);
        let (sender, receiver) = mpsc::channel(32);
        let idle_timeout = self.idle_timeout;
        tokio::spawn(async move {
            let response = tokio::select! {
                _ = sender.closed() => return,
                response = tokio::time::timeout(idle_timeout, request.send()) => response,
            };
            let result = match response {
                Ok(Ok(response)) if response.status().is_success() => {
                    decode(response.bytes_stream(), &sender, idle_timeout)
                        .await
                        .map_err(str::to_owned)
                }
                Ok(Ok(response)) => Err(format!("OpenRouter HTTP {}", response.status())),
                Ok(Err(error)) if error.is_timeout() => Err("OpenRouter request timed out".into()),
                Ok(Err(_)) => Err("OpenRouter request failed".into()),
                Err(_) => Err("OpenRouter timed out waiting for response headers".into()),
            };
            if let Err(message) = result {
                let _ = sender.send(StreamEvent::Error { message }).await;
            }
        });
        Ok(CompletionStream::new(receiver))
    }
}

fn failure(message: &str) -> CerseiError {
    CerseiError::Provider(message.into())
}

async fn emit(
    sender: &mpsc::Sender<StreamEvent>,
    event: StreamEvent,
) -> std::result::Result<(), &'static str> {
    sender
        .send(event)
        .await
        .map_err(|_| "OpenRouter stream closed")
}

#[derive(Default)]
struct Decoder {
    finish: Option<StopReason>,
    text_started: bool,
    tools: BTreeMap<u64, (String, String, String)>,
    usage: Option<Usage>,
    tool_bytes: usize,
}

impl Decoder {
    async fn frame(
        &mut self,
        data: &str,
        sender: &mpsc::Sender<StreamEvent>,
    ) -> std::result::Result<bool, &'static str> {
        if data == "[DONE]" {
            let reason = self
                .finish
                .take()
                .ok_or("OpenRouter omitted finish_reason")?;
            if matches!(reason, StopReason::EndTurn | StopReason::ToolUse) {
                if matches!(reason, StopReason::ToolUse) == self.tools.is_empty() {
                    return Err("OpenRouter finish_reason disagrees with tool calls");
                }
                let mut ids = std::collections::HashSet::new();
                for (id, name, args) in self.tools.values() {
                    if id.is_empty()
                        || !ids.insert(id)
                        || name.is_empty()
                        || !serde_json::from_str::<Value>(args).is_ok_and(|value| value.is_object())
                    {
                        return Err("OpenRouter returned an invalid or incomplete tool call");
                    }
                }
                for (offset, (id, name, args)) in
                    std::mem::take(&mut self.tools).into_values().enumerate()
                {
                    let index = offset + 1;
                    emit(
                        sender,
                        StreamEvent::ContentBlockStart {
                            index,
                            block_type: "tool_use".into(),
                            id: Some(id),
                            name: Some(name),
                        },
                    )
                    .await?;
                    emit(
                        sender,
                        StreamEvent::InputJsonDelta {
                            index,
                            partial_json: args,
                        },
                    )
                    .await?;
                    emit(sender, StreamEvent::ContentBlockStop { index }).await?;
                }
            }
            if self.text_started {
                emit(sender, StreamEvent::ContentBlockStop { index: 0 }).await?;
            }
            emit(
                sender,
                StreamEvent::MessageDelta {
                    stop_reason: Some(reason),
                    usage: self.usage.take(),
                },
            )
            .await?;
            emit(sender, StreamEvent::MessageStop).await?;
            return Ok(true);
        }
        let frame: Value =
            serde_json::from_str(data).map_err(|_| "Malformed OpenRouter SSE JSON")?;
        if !frame["error"].is_null() {
            return Err("OpenRouter reported an error during streaming");
        }
        let choices = frame["choices"]
            .as_array()
            .ok_or("Missing OpenRouter choices")?;
        if let Some(usage) = frame["usage"].as_object() {
            self.usage = Some(Usage {
                input_tokens: usage
                    .get("prompt_tokens")
                    .and_then(Value::as_u64)
                    .unwrap_or(0),
                output_tokens: usage
                    .get("completion_tokens")
                    .and_then(Value::as_u64)
                    .unwrap_or(0),
                ..Default::default()
            });
        }
        let choice = match choices.as_slice() {
            [] => return Ok(false),
            [choice]
                if choice.is_object()
                    && choice
                        .get("index")
                        .is_none_or(|index| index.as_u64() == Some(0)) =>
            {
                choice
            }
            _ => return Err("Unexpected OpenRouter choice index"),
        };
        if self.finish.is_some() {
            return Err("OpenRouter sent a choice after finish_reason");
        }
        let delta = &choice["delta"];
        if (!delta.is_object() && !(delta.is_null() && choice["finish_reason"].is_string()))
            || (!delta["content"].is_null() && !delta["content"].is_string())
            || (!delta["tool_calls"].is_null() && !delta["tool_calls"].is_array())
            || !delta["function_call"].is_null()
            || (!delta["role"].is_null() && delta["role"].as_str() != Some("assistant"))
        {
            return Err("Malformed OpenRouter delta");
        }
        if let Some(text) = delta["content"].as_str().filter(|text| !text.is_empty()) {
            if !self.text_started {
                emit(
                    sender,
                    StreamEvent::ContentBlockStart {
                        index: 0,
                        block_type: "text".into(),
                        id: None,
                        name: None,
                    },
                )
                .await?;
                self.text_started = true;
            }
            emit(
                sender,
                StreamEvent::TextDelta {
                    index: 0,
                    text: text.into(),
                },
            )
            .await?;
        }
        if let Some(calls) = delta["tool_calls"].as_array() {
            for call in calls {
                let index = call["index"]
                    .as_u64()
                    .ok_or("Missing OpenRouter tool index")?;
                if index >= MAX_TOOLS {
                    return Err("OpenRouter tool count exceeds limit");
                }
                let function = &call["function"];
                if (!function.is_null() && !function.is_object())
                    || call
                        .get("type")
                        .is_some_and(|kind| kind.as_str() != Some("function"))
                {
                    return Err("Malformed OpenRouter tool call");
                }
                let (id, name, args) = self.tools.entry(index).or_default();
                for (field, target) in [
                    (&call["id"], id),
                    (&function["name"], name),
                    (&function["arguments"], args),
                ] {
                    if field.is_null() {
                        continue;
                    }
                    let part = field.as_str().ok_or("Malformed OpenRouter tool field")?;
                    self.tool_bytes += part.len();
                    if self.tool_bytes > MAX_FRAME_BYTES {
                        return Err("OpenRouter tool data exceeds size limit");
                    }
                    target.push_str(part);
                }
            }
        }
        self.finish = match choice["finish_reason"].as_str() {
            None if choice["finish_reason"].is_null() => None,
            Some("stop") => Some(StopReason::EndTurn),
            Some("tool_calls") => Some(StopReason::ToolUse),
            Some("length") => Some(StopReason::MaxTokens),
            Some("content_filter") => Some(StopReason::ContentFilter),
            _ => return Err("OpenRouter returned an unsupported finish_reason"),
        };
        Ok(false)
    }
}

async fn decode<B: AsRef<[u8]>, E>(
    stream: impl futures_util::Stream<Item = std::result::Result<B, E>>,
    sender: &mpsc::Sender<StreamEvent>,
    idle_timeout: std::time::Duration,
) -> std::result::Result<(), &'static str> {
    emit(
        sender,
        StreamEvent::MessageStart {
            id: String::new(),
            model: String::new(),
        },
    )
    .await?;
    let mut stream = std::pin::pin!(stream);
    let mut line = Vec::new();
    let mut data = Vec::new();
    let mut decoder = Decoder::default();
    let mut received = 0;
    loop {
        let chunk = tokio::select! {
            _ = sender.closed() => return Ok(()),
            chunk = tokio::time::timeout(idle_timeout, stream.next()) => chunk,
        };
        let chunk = chunk
            .map_err(|_| "OpenRouter stream timed out waiting for data")?
            .ok_or("OpenRouter stream ended before [DONE]")?
            .map_err(|_| "OpenRouter stream read failed")?;
        for part in chunk.as_ref().split_inclusive(|byte| *byte == b'\n') {
            received += part.len();
            if received > MAX_RESPONSE_BYTES {
                return Err("OpenRouter SSE response exceeds size limit");
            }
            if line.len() + data.len() + part.len() > MAX_FRAME_BYTES {
                return Err("OpenRouter SSE frame exceeds size limit");
            }
            line.extend_from_slice(part);
            if !line.ends_with(b"\n") {
                continue;
            }
            line.pop();
            if line.ends_with(b"\r") {
                line.pop();
            }
            if line.is_empty() && !data.is_empty() {
                data.pop();
                let frame =
                    std::str::from_utf8(&data).map_err(|_| "Invalid OpenRouter SSE UTF-8")?;
                if decoder.frame(frame, sender).await? {
                    return Ok(());
                }
                data.clear();
            } else if let Some(value) = line.strip_prefix(b"data:") {
                data.extend_from_slice(value.strip_prefix(b" ").unwrap_or(value));
                data.push(b'\n');
            }
            line.clear();
        }
    }
}

/// Convert an [`ImageSource`] to the `image_url.url` string OpenAI expects.
/// Base64 sources become `data:` URLs; remote URL sources pass through. Returns
/// `None` for non-image media (e.g. video), which the Chat Completions API can't
/// accept, so it's dropped rather than rejected by the server.
fn openai_image_url(source: &ImageSource) -> Option<String> {
    if let Some(mt) = &source.media_type {
        if !mt.starts_with("image/") {
            return None;
        }
    }
    if let Some(url) = &source.url {
        return Some(url.clone());
    }
    let data = source.data.as_ref()?;
    let mt = source.media_type.as_deref().unwrap_or("image/png");
    Some(format!("data:{mt};base64,{data}"))
}

/// Convert a [`DocumentSource`] to an OpenAI `file` content part. Only base64
/// data is supported (sent as a `file_data` data URL); URL-only documents are
/// dropped since Chat Completions has no remote-file fetch.
fn openai_file_part(source: &DocumentSource) -> Option<serde_json::Value> {
    let data = source.data.as_ref()?;
    let mt = source.media_type.as_deref().unwrap_or("application/pdf");
    Some(serde_json::json!({
        "type": "file",
        "file": { "file_data": format!("data:{mt};base64,{data}") },
    }))
}

/// Resolve the OpenAI `reasoning_effort` request field from the provider-agnostic
/// `reasoning_effort` option, gated to models that accept it (o-series / gpt-5).
/// Returns `None` (omit the field) for non-reasoning models or when unset.
fn reasoning_effort_for(model: &str, options: &ProviderOptions) -> Option<String> {
    let reasoning_model =
        model.starts_with("gpt-5") || model.starts_with("o1") || model.starts_with("o3");
    if !reasoning_model {
        return None;
    }
    options.get::<String>("reasoning_effort")
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpListener;

    const TEXT: &str = "data: {\"choices\":[{\"delta\":{\"content\":\"héllo\"}}]}\r\n\r\n";
    const STOP: &str = "data: {\"choices\":[{\"finish_reason\":\"stop\"}]}\n\n";
    const LENGTH: &str = "data: {\"choices\":[{\"finish_reason\":\"length\"}]}\n\n";
    const DONE: &str = "data: [DONE]\n\n";

    #[tokio::test]
    async fn raw_finish_reason_is_independent_of_usage() {
        let (tx, mut rx) = mpsc::channel(16);
        let mut decoder = Decoder::default();
        assert!(!decoder
            .frame(r#"{"choices":[{"finish_reason":"length"}]}"#, &tx)
            .await
            .unwrap());
        assert!(decoder.frame("[DONE]", &tx).await.unwrap());
        assert!(matches!(
            rx.recv().await,
            Some(StreamEvent::MessageDelta {
                stop_reason: Some(StopReason::MaxTokens),
                usage: None
            })
        ));
        assert!(matches!(rx.recv().await, Some(StreamEvent::MessageStop)));
        assert!(Decoder::default().frame("[DONE]", &tx).await.is_err());
    }

    struct RawFixture(String);

    #[async_trait::async_trait]
    impl Provider for RawFixture {
        fn name(&self) -> &str {
            "raw-sse-fixture"
        }

        fn context_window(&self, _: &str) -> u64 {
            128_000
        }

        fn capabilities(&self, _: &str) -> ProviderCapabilities {
            ProviderCapabilities {
                streaming: true,
                ..Default::default()
            }
        }

        async fn complete(&self, _: CompletionRequest) -> Result<CompletionStream> {
            let (sender, receiver) = mpsc::channel(32);
            let chunks: Vec<_> = self.0.bytes().map(|byte| Ok::<_, ()>([byte])).collect();
            tokio::spawn(async move {
                if let Err(message) =
                    decode(futures_util::stream::iter(chunks), &sender, IDLE_TIMEOUT).await
                {
                    let _ = sender
                        .send(StreamEvent::Error {
                            message: message.into(),
                        })
                        .await;
                }
            });
            Ok(CompletionStream::new(receiver))
        }
    }

    #[tokio::test]
    async fn shared_turn_guard_keeps_last_commit_after_raw_truncation_or_eof() {
        let root = std::env::temp_dir().join(format!("alfred-raw-turn-{}", uuid::Uuid::new_v4()));
        let sessions = root.join("sessions");
        let session = "fixture";
        for (frames, should_commit) in [
            (format!("{TEXT}{STOP}{DONE}"), true),
            (format!("{TEXT}{LENGTH}{DONE}"), false),
            (format!("{TEXT}{STOP}"), false),
        ] {
            let memory =
                crate::memory::AlfredMemory::open(&root.join("graph.db"), &sessions).unwrap();
            let _lease = crate::history::lock(&sessions, session).unwrap();
            let before = crate::history::revision(&sessions, session).unwrap();
            let agent = memory
                .prepare_agent(
                    cersei::Agent::builder(),
                    session,
                    Box::new(RawFixture(frames)),
                    crate::memory::ModelContext {
                        model: "fixture".into(),
                        system_prompt: "fixture".into(),
                        endpoint: None,
                    },
                    vec![],
                    &tokio_util::sync::CancellationToken::new(),
                )
                .await
                .unwrap()
                .build()
                .unwrap();
            let mut stream = std::sync::Arc::new(agent).run_stream("fixture prompt");
            let mut committed = false;
            let mut failed = false;
            while let Some(event) = stream.next().await {
                committed |= matches!(event, cersei::AgentEvent::Complete(_));
                failed |= matches!(event, cersei::AgentEvent::Error(_));
            }
            let after = crate::history::revision(&sessions, session).unwrap();
            assert_eq!(committed, should_commit);
            assert_eq!(failed, !should_commit);
            assert_eq!(before != after, should_commit);
            assert_eq!(
                crate::history::load_messages(&sessions, session)
                    .unwrap()
                    .len(),
                2
            );
        }
        std::fs::remove_dir_all(root).unwrap();
    }

    async fn loopback_events(frames: &str) -> Vec<StreamEvent> {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("OpenRouter fixture requires loopback TCP bind");
        let key = "synthetic-loopback-fixture";
        let address = listener.local_addr().unwrap();
        let (provider, _) = crate::openrouter_at(
            key,
            "fixture system".into(),
            "fixture",
            &format!("http://{address}/api/v1"),
        )
        .unwrap();
        crate::memory::ensure_supported_provider(provider.as_ref()).unwrap();
        let frames = frames.as_bytes().to_vec();
        let server = tokio::spawn(async move {
            let (mut socket, _) = listener.accept().await.unwrap();
            let mut request = Vec::new();
            let mut byte = [0];
            while !request.ends_with(b"\r\n\r\n") {
                socket.read_exact(&mut byte).await.unwrap();
                request.push(byte[0]);
            }
            let headers = String::from_utf8(request).unwrap().to_ascii_lowercase();
            assert!(headers.starts_with("post /api/v1/chat/completions "));
            assert!(headers.contains(&format!("authorization: bearer {key}")));
            let length = headers
                .lines()
                .find_map(|line| line.strip_prefix("content-length: "))
                .unwrap()
                .parse::<usize>()
                .unwrap();
            let mut body = vec![0; length];
            socket.read_exact(&mut body).await.unwrap();
            let body: Value = serde_json::from_slice(&body).unwrap();
            assert_eq!(body["stream"], true);
            assert_eq!(body["messages"][0]["content"], "fixture system");
            socket.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n").await.unwrap();
            // Split even UTF-8 codepoints and line endings across HTTP chunks.
            for byte in frames {
                socket
                    .write_all(&[b'1', b'\r', b'\n', byte, b'\r', b'\n'])
                    .await
                    .unwrap();
            }
            let _ = socket.write_all(b"0\r\n\r\n").await;
        });
        let mut request = CompletionRequest::new("fixture");
        request.system = Some("fixture system".into());
        let mut events = provider.complete(request).await.unwrap().into_receiver();
        let mut result = Vec::new();
        while let Some(event) = events.recv().await {
            result.push(event);
        }
        server.await.unwrap();
        result
    }

    async fn fixture_events(frames: &str, loopback: bool) -> Vec<StreamEvent> {
        if loopback {
            return loopback_events(frames).await;
        }
        let (tx, mut rx) = mpsc::channel(32);
        let chunks: Vec<_> = frames.bytes().map(|byte| Ok::<_, ()>([byte])).collect();
        if let Err(message) = decode(futures_util::stream::iter(chunks), &tx, IDLE_TIMEOUT).await {
            tx.send(StreamEvent::Error {
                message: message.into(),
            })
            .await
            .unwrap();
        }
        drop(tx);
        let mut events = Vec::new();
        while let Some(event) = rx.recv().await {
            events.push(event);
        }
        events
    }

    #[tokio::test]
    async fn fragmented_raw_sse_terminal_and_tool_frames() {
        assert_sse_fixtures(false).await;
    }

    #[tokio::test]
    async fn production_openrouter_loopback_sse() {
        assert_sse_fixtures(true).await;
    }

    async fn assert_sse_fixtures(loopback: bool) {
        tokio::time::timeout(std::time::Duration::from_secs(15), async {
            let normal = fixture_events(&format!("{TEXT}{STOP}{DONE}"), loopback).await;
            assert!(normal.iter().any(|event| matches!(event, StreamEvent::TextDelta { text, .. } if text == "héllo")));
            assert!(normal.iter().any(|event| matches!(event, StreamEvent::MessageDelta { stop_reason: Some(StopReason::EndTurn), .. })));
            assert!(matches!(normal.last(), Some(StreamEvent::MessageStop)));

            let tools = concat!(
                "data: {\"choices\":[{\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"call_fixture\",\"function\":{\"name\":\"fixture_tool\",\"arguments\":\"{\"}}]}}]}\n\n",
                "data: {\"choices\":[{\"delta\":{\"tool_calls\":[{\"index\":0,\"function\":{\"arguments\":\"}\"}}]},\"finish_reason\":\"tool_calls\"}]}\n\n",
            );
            let events = fixture_events(&format!("{tools}{DONE}"), loopback).await;
            assert!(events.iter().any(|event| matches!(event, StreamEvent::ContentBlockStart { id: Some(id), name: Some(name), .. } if id == "call_fixture" && name == "fixture_tool")));
            assert!(events.iter().any(|event| matches!(event, StreamEvent::InputJsonDelta { partial_json, .. } if partial_json == "{}")));
            assert!(events.iter().any(|event| matches!(event, StreamEvent::MessageDelta { stop_reason: Some(StopReason::ToolUse), .. })));
            assert!(matches!(events.last(), Some(StreamEvent::MessageStop)));

            let truncated = fixture_events(&format!("{TEXT}{LENGTH}{DONE}"), loopback).await;
            assert!(truncated.iter().any(|event| matches!(event, StreamEvent::MessageDelta { stop_reason: Some(StopReason::MaxTokens), .. })));
            assert!(!truncated.iter().any(|event| matches!(event, StreamEvent::MessageDelta { stop_reason: Some(StopReason::EndTurn), .. })));

            for incomplete in [format!("{TEXT}{STOP}"), format!("{TEXT}{DONE}"), format!("{TEXT}{STOP}data: [DONE]\n")] {
                let events = fixture_events(&incomplete, loopback).await;
                assert!(matches!(events.last(), Some(StreamEvent::Error { .. })));
                assert!(!events.iter().any(|event| matches!(event, StreamEvent::MessageStop)));
            }
        }).await.unwrap();
    }
}
