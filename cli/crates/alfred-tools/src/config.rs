use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use std::path::PathBuf;
use tokio::fs;

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct Config {
    pub openrouter_api_key: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub openrouter_model: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub openrouter_fallback_models: Option<Vec<String>>,
    #[serde(default)]
    pub mcp_servers: Vec<cersei::mcp::McpServerConfig>,
}

impl Config {
    pub async fn load() -> Result<Self> {
        let config_path = get_config_path()?;
        if !config_path.exists() {
            return Ok(Self::default());
        }

        let content = fs::read_to_string(&config_path)
            .await
            .context("Failed to read config file")?;

        let config: Config = toml::from_str(&content).context("Failed to parse config file")?;

        Ok(config)
    }

    pub async fn save(&self) -> Result<()> {
        let config_path = get_config_path()?;
        if let Some(parent) = config_path.parent() {
            fs::create_dir_all(parent)
                .await
                .context("Failed to create config directory")?;
        }

        let content = toml::to_string(self).context("Failed to serialize config")?;

        fs::write(&config_path, content)
            .await
            .context("Failed to write config file")?;

        Ok(())
    }
}

fn get_config_path() -> Result<PathBuf> {
    let home = dirs::home_dir().context("Could not determine home directory")?;
    Ok(home.join(".config").join("alfred").join("config.toml"))
}

pub fn get_prompts_dir() -> Result<PathBuf> {
    let home = dirs::home_dir().context("Could not determine home directory")?;
    Ok(home.join(".config").join("alfred").join("prompts"))
}

pub async fn load_system_prompt() -> Option<String> {
    if let Ok(prompts_dir) = get_prompts_dir() {
        let soul_path = prompts_dir.join("SOUL.md");
        if soul_path.exists() {
            return fs::read_to_string(soul_path).await.ok();
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn legacy_config_without_model_fields_deserializes_with_defaults() {
        let raw = r#"openrouter_api_key = "test-key""#;
        let config: Config = toml::from_str(raw).unwrap();
        assert_eq!(config.openrouter_api_key.as_deref(), Some("test-key"));
        assert!(config.openrouter_model.is_none());
        assert!(config.openrouter_fallback_models.is_none());
    }

    #[test]
    fn model_preferences_round_trip_without_overwriting() {
        let config = Config {
            openrouter_api_key: Some("test-key".to_string()),
            openrouter_model: Some("openai/gpt-6-luna".to_string()),
            openrouter_fallback_models: Some(vec![
                "z-ai/glm-5.3-flash".to_string(),
                "deepseek/deepseek-v4.1-flash".to_string(),
            ]),
            mcp_servers: Vec::new(),
        };
        let encoded = toml::to_string(&config).unwrap();
        let decoded: Config = toml::from_str(&encoded).unwrap();
        assert_eq!(
            decoded.openrouter_model.as_deref(),
            Some("openai/gpt-6-luna")
        );
        assert_eq!(
            decoded.openrouter_fallback_models,
            Some(vec![
                "z-ai/glm-5.3-flash".to_string(),
                "deepseek/deepseek-v4.1-flash".to_string(),
            ])
        );
    }
}
