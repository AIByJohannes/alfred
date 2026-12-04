//! OpenRouter chat model catalog, configuration resolution, and fallback provider.

use std::collections::HashSet;
use std::sync::Arc;

use alfred_tools::config::Config;
use async_trait::async_trait;
use cersei::provider::{
    CompletionRequest, CompletionStream, Provider, ProviderCapabilities,
};
use cersei::types::{CerseiError, Message, Result as CerseiResult, StreamEvent};
use tokio::sync::mpsc;

pub const DEFAULT_MODEL: &str = "z-ai/glm-5.3-flash";
pub const GPT_6_LUNA_MODEL: &str = "openai/gpt-6-luna";
pub const DEEPSEEK_V4_1_FLASH_MODEL: &str = "deepseek/deepseek-v4.1-flash";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SupportedModel {
    pub id: &'static str,
    pub label: &'static str,
    pub aliases: &'static [&'static str],
    pub is_default: bool,
}

pub const SUPPORTED_MODELS: &[SupportedModel] = &[
    SupportedModel {
        id: DEFAULT_MODEL,
        label: "GLM 5.3 Flash",
        aliases: &["glm", "glm-5.3-flash", "glm5.3", "default"],
        is_default: true,
    },
    SupportedModel {
        id: GPT_6_LUNA_MODEL,
        label: "GPT-6 Luna",
        aliases: &["luna", "gpt-6-luna", "gpt6", "gpt"],
        is_default: false,
    },
    SupportedModel {
        id: DEEPSEEK_V4_1_FLASH_MODEL,
        label: "DeepSeek V4.1 Flash",
        aliases: &["deepseek", "deepseek-v4.1-flash", "v4.1"],
        is_default: false,
    },
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ModelPlan {
    pub primary: String,
    pub fallbacks: Vec<String>,
}

impl ModelPlan {
    pub fn candidates(&self) -> Vec<String> {
        let mut all = Vec::with_capacity(1 + self.fallbacks.len());
        all.push(self.primary.clone());
        all.extend(self.fallbacks.iter().cloned());
        all
    }
}

/// Normalize a raw OpenRouter model identifier while preserving custom model IDs.
pub fn normalize_model_id(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    let stripped = trimmed
        .strip_prefix("openrouter/")
        .unwrap_or(trimmed)
        .trim();
    if stripped.is_empty() {
        return None;
    }
    Some(stripped.to_string())
}

/// Resolve an interactive or CLI model input, matching built-in aliases or preserving custom IDs.
pub fn resolve_model_input(raw: &str) -> Option<String> {
    let normalized = normalize_model_id(raw)?;
    let lower = normalized.to_lowercase();
    for entry in SUPPORTED_MODELS {
        if entry.id.eq_ignore_ascii_case(&lower)
            || entry.label.eq_ignore_ascii_case(&lower)
            || entry
                .aliases
                .iter()
                .any(|alias| alias.eq_ignore_ascii_case(&lower))
        {
            return Some(entry.id.to_string());
        }
    }
    Some(normalized)
}

/// Look up a friendly display label for a known OpenRouter model ID.
pub fn model_label(model_id: &str) -> Option<&'static str> {
    let normalized = normalize_model_id(model_id)?;
    SUPPORTED_MODELS
        .iter()
        .find(|entry| entry.id.eq_ignore_ascii_case(&normalized))
        .map(|entry| entry.label)
}

/// Convert a canonical OpenRouter model ID into a Cersei router model string.
pub fn to_router_model_string(model_id: &str) -> String {
    let trimmed = model_id.trim();
    if trimmed.starts_with("openrouter/") {
        trimmed.to_string()
    } else {
        format!("openrouter/{trimmed}")
    }
}

/// Resolve primary and fallback models from explicit override, environment, config, and defaults.
///
/// Precedence for primary model:
/// 1. Explicit override (e.g. `--model` or ACP `session.start.model`)
/// 2. `OPENROUTER_MODEL` environment variable
/// 3. Saved `config.openrouter_model`
/// 4. Default (`z-ai/glm-5.3-flash`)
///
/// Precedence for fallback models:
/// 1. `OPENROUTER_FALLBACK_MODELS` environment variable (comma-separated; empty or `none`/`off` disables)
/// 2. Saved `config.openrouter_fallback_models` (empty list disables)
/// 3. Remaining supported models in canonical order
pub fn resolve_model_plan(
    explicit_model: Option<&str>,
    env_model: Option<&str>,
    env_fallbacks: Option<&str>,
    config: &Config,
) -> ModelPlan {
    let primary = explicit_model
        .and_then(resolve_model_input)
        .or_else(|| env_model.and_then(normalize_model_id))
        .or_else(|| {
            config
                .openrouter_model
                .as_deref()
                .and_then(normalize_model_id)
        })
        .unwrap_or_else(|| DEFAULT_MODEL.to_string());

    let raw_fallbacks: Vec<String> = if let Some(env_list) = env_fallbacks {
        parse_fallback_list(env_list)
    } else if let Some(config_list) = config.openrouter_fallback_models.as_ref() {
        config_list
            .iter()
            .filter_map(|item| resolve_model_input(item))
            .collect()
    } else {
        SUPPORTED_MODELS
            .iter()
            .map(|entry| entry.id.to_string())
            .collect()
    };

    let mut seen = HashSet::new();
    seen.insert(primary.to_lowercase());
    let mut fallbacks = Vec::new();
    for candidate in raw_fallbacks {
        let key = candidate.to_lowercase();
        if seen.insert(key) {
            fallbacks.push(candidate);
        }
    }

    ModelPlan { primary, fallbacks }
}

/// Resolve the active model plan using process environment variables and the loaded config.
pub fn resolve_runtime_model_plan(explicit_model: Option<&str>, config: &Config) -> ModelPlan {
    let env_model = std::env::var("OPENROUTER_MODEL").ok();
    let env_fallbacks = std::env::var("OPENROUTER_FALLBACK_MODELS").ok();
    resolve_model_plan(
        explicit_model,
        env_model.as_deref(),
        env_fallbacks.as_deref(),
        config,
    )
}

fn parse_fallback_list(raw: &str) -> Vec<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty()
        || trimmed.eq_ignore_ascii_case("none")
        || trimmed.eq_ignore_ascii_case("off")
    {
        return Vec::new();
    }
    trimmed
        .split(',')
        .filter_map(resolve_model_input)
        .collect()
}

/// Format a human-readable summary of the current model plan and supported choices for the TUI.
pub fn format_model_summary(plan: &ModelPlan, env_override: Option<&str>) -> String {
    let mut lines = Vec::new();
    let primary_display = match model_label(&plan.primary) {
        Some(label) => format!("{label} ({})", plan.primary),
        None => plan.primary.clone(),
    };
    lines.push(format!("Active model: {primary_display}"));

    if let Some(env_id) = env_override.and_then(normalize_model_id) {
        lines.push(format!(
            "Note: OPENROUTER_MODEL={env_id} is set in the environment and overrides saved config."
        ));
    }

    if plan.fallbacks.is_empty() {
        lines.push("Fallbacks: disabled".to_string());
    } else {
        let formatted: Vec<String> = plan
            .fallbacks
            .iter()
            .map(|id| match model_label(id) {
                Some(label) => format!("{label} ({id})"),
                None => id.clone(),
            })
            .collect();
        lines.push(format!("Fallbacks: {}", formatted.join(" -> ")));
    }

    lines.push(String::new());
    lines.push("Supported models:".to_string());
    for entry in SUPPORTED_MODELS {
        let marker = if entry.id.eq_ignore_ascii_case(&plan.primary) {
            "*"
        } else {
            " "
        };
        let suffix = if entry.is_default { " [default]" } else { "" };
        lines.push(format!(
            " {marker} {} — {}{suffix} (aliases: {})",
            entry.label,
            entry.id,
            entry.aliases.join(", ")
        ));
    }
    lines.push(String::new());
    lines.push("Usage: /model <id|alias> | /model reset".to_string());
    lines.join("\n")
}

/// Build a Cersei provider (with automatic fallback when configured) for a resolved model plan.
pub fn build_provider(plan: &ModelPlan) -> CerseiResult<(Box<dyn Provider>, String)> {
    let mut candidates: Vec<(Arc<dyn Provider>, String)> = Vec::new();
    for model_id in plan.candidates() {
        let router_str = to_router_model_string(&model_id);
        let (provider, resolved_model) = cersei::provider::router::from_model_string(&router_str)?;
        candidates.push((Arc::from(provider), resolved_model));
    }

    let primary_model = candidates
        .first()
        .map(|(_, model)| model.clone())
        .ok_or_else(|| CerseiError::Config("No OpenRouter models configured".to_string()))?;

    if candidates.len() == 1 {
        let router_str = to_router_model_string(&plan.primary);
        return cersei::provider::router::from_model_string(&router_str);
    }

    Ok((Box::new(FallbackProvider::new(candidates)), primary_model))
}

/// Provider wrapper that tries fallback models when a candidate fails before streaming output.
pub struct FallbackProvider {
    candidates: Vec<(Arc<dyn Provider>, String)>,
}

impl FallbackProvider {
    pub fn new(candidates: Vec<(Arc<dyn Provider>, String)>) -> Self {
        Self { candidates }
    }

    fn primary(&self) -> Option<&(Arc<dyn Provider>, String)> {
        self.candidates.first()
    }
}

#[async_trait]
impl Provider for FallbackProvider {
    fn name(&self) -> &str {
        self.primary()
            .map(|(provider, _)| provider.name())
            .unwrap_or("openrouter")
    }

    fn context_window(&self, model: &str) -> u64 {
        self.primary()
            .map(|(provider, primary_model)| {
                let target = if model.is_empty() {
                    primary_model.as_str()
                } else {
                    model
                };
                provider.context_window(target)
            })
            .unwrap_or(128_000)
    }

    fn capabilities(&self, model: &str) -> ProviderCapabilities {
        self.primary()
            .map(|(provider, primary_model)| {
                let target = if model.is_empty() {
                    primary_model.as_str()
                } else {
                    model
                };
                provider.capabilities(target)
            })
            .unwrap_or_default()
    }

    async fn complete(&self, request: CompletionRequest) -> CerseiResult<CompletionStream> {
        if self.candidates.is_empty() {
            return Err(CerseiError::Config(
                "No candidate models configured".to_string(),
            ));
        }

        let mut failures: Vec<String> = Vec::new();
        let total = self.candidates.len();

        for (index, (provider, model_id)) in self.candidates.iter().enumerate() {
            let mut candidate_request = request.clone();
            candidate_request.model = model_id.clone();

            let stream = match provider.complete(candidate_request).await {
                Ok(stream) => stream,
                Err(error) => {
                    tracing::warn!(
                        model = %model_id,
                        attempt = index + 1,
                        total,
                        error = %error,
                        "Model request failed to start; trying fallback if available"
                    );
                    failures.push(format!("{model_id}: {error}"));
                    continue;
                }
            };

            let mut rx = stream.into_receiver();
            match rx.recv().await {
                Some(StreamEvent::Error { message }) => {
                    tracing::warn!(
                        model = %model_id,
                        attempt = index + 1,
                        total,
                        error = %message,
                        "Model returned initial stream error; trying fallback if available"
                    );
                    failures.push(format!("{model_id}: {message}"));
                }
                None => {
                    tracing::warn!(
                        model = %model_id,
                        attempt = index + 1,
                        total,
                        "Model stream closed before producing events; trying fallback if available"
                    );
                    failures.push(format!("{model_id}: stream closed before response started"));
                }
                Some(first_event) => {
                    if index > 0 {
                        tracing::info!(model = %model_id, "Succeeded with fallback model");
                    }
                    let (tx, out_rx) = mpsc::channel(128);
                    tokio::spawn(async move {
                        if tx.send(first_event).await.is_err() {
                            return;
                        }
                        while let Some(event) = rx.recv().await {
                            if tx.send(event).await.is_err() {
                                break;
                            }
                        }
                    });
                    return Ok(CompletionStream::new(out_rx));
                }
            }
        }

        let combined = format!("All configured models failed: {}", failures.join(" | "));
        let (tx, out_rx) = mpsc::channel(1);
        let _ = tx.send(StreamEvent::Error { message: combined }).await;
        Ok(CompletionStream::new(out_rx))
    }

    async fn count_tokens(&self, messages: &[Message], model: &str) -> CerseiResult<u64> {
        match self.primary() {
            Some((provider, primary_model)) => {
                let target = if model.is_empty() {
                    primary_model.as_str()
                } else {
                    model
                };
                provider.count_tokens(messages, target).await
            }
            None => Ok(0),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use cersei::types::{StopReason, Usage};
    use std::sync::atomic::{AtomicUsize, Ordering};

    #[test]
    fn default_plan_uses_glm_5_3_flash_with_ordered_fallbacks() {
        let plan = resolve_model_plan(None, None, None, &Config::default());
        assert_eq!(plan.primary, "z-ai/glm-5.3-flash");
        assert_eq!(
            plan.fallbacks,
            vec![
                "openai/gpt-6-luna".to_string(),
                "deepseek/deepseek-v4.1-flash".to_string(),
            ]
        );
    }

    #[test]
    fn existing_config_preference_is_preserved() {
        let config = Config {
            openrouter_model: Some("anthropic/claude-sonnet-4-6".to_string()),
            ..Config::default()
        };
        let plan = resolve_model_plan(None, None, None, &config);
        assert_eq!(plan.primary, "anthropic/claude-sonnet-4-6");
        assert_eq!(
            plan.fallbacks,
            vec![
                "z-ai/glm-5.3-flash".to_string(),
                "openai/gpt-6-luna".to_string(),
                "deepseek/deepseek-v4.1-flash".to_string(),
            ]
        );
    }

    #[test]
    fn precedence_prefers_explicit_then_env_then_config() {
        let config = Config {
            openrouter_model: Some("deepseek/deepseek-v4.1-flash".to_string()),
            ..Config::default()
        };
        let from_env = resolve_model_plan(None, Some("openai/gpt-6-luna"), None, &config);
        assert_eq!(from_env.primary, "openai/gpt-6-luna");
        assert_eq!(
            from_env.fallbacks,
            vec![
                "z-ai/glm-5.3-flash".to_string(),
                "deepseek/deepseek-v4.1-flash".to_string(),
            ]
        );

        let from_explicit =
            resolve_model_plan(Some("deepseek"), Some("openai/gpt-6-luna"), None, &config);
        assert_eq!(from_explicit.primary, "deepseek/deepseek-v4.1-flash");
    }

    #[test]
    fn strips_openrouter_prefix_and_deduplicates_fallbacks() {
        let plan = resolve_model_plan(
            None,
            Some("openrouter/openai/gpt-6-luna"),
            Some("openai/gpt-6-luna, deepseek, deepseek/deepseek-v4.1-flash, glm"),
            &Config::default(),
        );
        assert_eq!(plan.primary, "openai/gpt-6-luna");
        assert_eq!(
            plan.fallbacks,
            vec![
                "deepseek/deepseek-v4.1-flash".to_string(),
                "z-ai/glm-5.3-flash".to_string(),
            ]
        );
        assert_eq!(
            to_router_model_string(&plan.primary),
            "openrouter/openai/gpt-6-luna"
        );
    }

    #[test]
    fn explicit_empty_or_none_fallbacks_disable_failover() {
        let env_none = resolve_model_plan(None, None, Some("none"), &Config::default());
        assert!(env_none.fallbacks.is_empty());

        let env_empty = resolve_model_plan(None, None, Some("   "), &Config::default());
        assert!(env_empty.fallbacks.is_empty());

        let config_empty = Config {
            openrouter_fallback_models: Some(Vec::new()),
            ..Config::default()
        };
        let plan = resolve_model_plan(None, None, None, &config_empty);
        assert!(plan.fallbacks.is_empty());
    }

    #[test]
    fn aliases_resolve_to_supported_ids_and_custom_ids_pass_through() {
        assert_eq!(
            resolve_model_input("glm").as_deref(),
            Some("z-ai/glm-5.3-flash")
        );
        assert_eq!(
            resolve_model_input("luna").as_deref(),
            Some("openai/gpt-6-luna")
        );
        assert_eq!(
            resolve_model_input("deepseek").as_deref(),
            Some("deepseek/deepseek-v4.1-flash")
        );
        assert_eq!(
            resolve_model_input("openrouter/custom/model-x").as_deref(),
            Some("custom/model-x")
        );
    }

    enum MockBehavior {
        ImmediateErr(&'static str),
        StreamErr(&'static str),
        Succeed(&'static str),
    }

    struct MockProvider {
        behavior: MockBehavior,
        calls: Arc<AtomicUsize>,
        seen_models: Arc<std::sync::Mutex<Vec<String>>>,
    }

    #[async_trait]
    impl Provider for MockProvider {
        fn name(&self) -> &str {
            "mock"
        }

        fn context_window(&self, _model: &str) -> u64 {
            1_000_000
        }

        fn capabilities(&self, _model: &str) -> ProviderCapabilities {
            ProviderCapabilities {
                streaming: true,
                tool_use: true,
                ..ProviderCapabilities::default()
            }
        }

        async fn complete(&self, request: CompletionRequest) -> CerseiResult<CompletionStream> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            self.seen_models.lock().unwrap().push(request.model.clone());
            match self.behavior {
                MockBehavior::ImmediateErr(msg) => Err(CerseiError::Provider(msg.to_string())),
                MockBehavior::StreamErr(msg) => {
                    let (tx, rx) = mpsc::channel(4);
                    let _ = tx
                        .send(StreamEvent::Error {
                            message: msg.to_string(),
                        })
                        .await;
                    Ok(CompletionStream::new(rx))
                }
                MockBehavior::Succeed(text) => {
                    let (tx, rx) = mpsc::channel(8);
                    let _ = tx
                        .send(StreamEvent::MessageStart {
                            id: "msg_1".to_string(),
                            model: request.model,
                        })
                        .await;
                    let _ = tx
                        .send(StreamEvent::ContentBlockStart {
                            index: 0,
                            block_type: "text".into(),
                            id: None,
                            name: None,
                        })
                        .await;
                    let _ = tx
                        .send(StreamEvent::TextDelta {
                            index: 0,
                            text: text.to_string(),
                        })
                        .await;
                    let _ = tx.send(StreamEvent::ContentBlockStop { index: 0 }).await;
                    let _ = tx
                        .send(StreamEvent::MessageDelta {
                            stop_reason: Some(StopReason::EndTurn),
                            usage: Some(Usage::default()),
                        })
                        .await;
                    let _ = tx.send(StreamEvent::MessageStop).await;
                    Ok(CompletionStream::new(rx))
                }
            }
        }
    }

    #[tokio::test]
    async fn fallback_provider_recovers_from_stream_and_immediate_errors() {
        let calls_1 = Arc::new(AtomicUsize::new(0));
        let calls_2 = Arc::new(AtomicUsize::new(0));
        let calls_3 = Arc::new(AtomicUsize::new(0));
        let seen = Arc::new(std::sync::Mutex::new(Vec::new()));

        let provider = FallbackProvider::new(vec![
            (
                Arc::new(MockProvider {
                    behavior: MockBehavior::StreamErr("HTTP 503: upstream unavailable"),
                    calls: calls_1.clone(),
                    seen_models: seen.clone(),
                }),
                DEFAULT_MODEL.to_string(),
            ),
            (
                Arc::new(MockProvider {
                    behavior: MockBehavior::ImmediateErr("connection reset"),
                    calls: calls_2.clone(),
                    seen_models: seen.clone(),
                }),
                GPT_6_LUNA_MODEL.to_string(),
            ),
            (
                Arc::new(MockProvider {
                    behavior: MockBehavior::Succeed("fallback ok"),
                    calls: calls_3.clone(),
                    seen_models: seen.clone(),
                }),
                DEEPSEEK_V4_1_FLASH_MODEL.to_string(),
            ),
        ]);

        let response = provider
            .complete(CompletionRequest::new(DEFAULT_MODEL))
            .await
            .unwrap()
            .collect()
            .await
            .unwrap();

        assert_eq!(response.message.get_all_text(), "fallback ok");
        assert_eq!(calls_1.load(Ordering::SeqCst), 1);
        assert_eq!(calls_2.load(Ordering::SeqCst), 1);
        assert_eq!(calls_3.load(Ordering::SeqCst), 1);
        assert_eq!(
            *seen.lock().unwrap(),
            vec![
                DEFAULT_MODEL.to_string(),
                GPT_6_LUNA_MODEL.to_string(),
                DEEPSEEK_V4_1_FLASH_MODEL.to_string(),
            ]
        );
    }

    #[tokio::test]
    async fn fallback_provider_reports_combined_error_when_all_candidates_fail() {
        let seen = Arc::new(std::sync::Mutex::new(Vec::new()));
        let provider = FallbackProvider::new(vec![
            (
                Arc::new(MockProvider {
                    behavior: MockBehavior::StreamErr("HTTP 429: rate limit"),
                    calls: Arc::new(AtomicUsize::new(0)),
                    seen_models: seen.clone(),
                }),
                DEFAULT_MODEL.to_string(),
            ),
            (
                Arc::new(MockProvider {
                    behavior: MockBehavior::StreamErr("HTTP 502: bad gateway"),
                    calls: Arc::new(AtomicUsize::new(0)),
                    seen_models: seen.clone(),
                }),
                GPT_6_LUNA_MODEL.to_string(),
            ),
        ]);

        let err = provider
            .complete(CompletionRequest::new(DEFAULT_MODEL))
            .await
            .unwrap()
            .collect()
            .await
            .unwrap_err();
        let message = err.to_string();
        assert!(message.contains("z-ai/glm-5.3-flash"));
        assert!(message.contains("openai/gpt-6-luna"));
        assert!(message.contains("HTTP 429"));
        assert!(message.contains("HTTP 502"));
    }
}
