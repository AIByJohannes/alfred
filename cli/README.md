# A.L.F.R.E.D. CLI

![Rust](https://img.shields.io/badge/-Rust-000000?style=flat&logo=rust&logoColor=white)

**A.L.F.R.E.D.** (**A**gentic **L**ocal **F**ramework for **R**epository **E**nhancement and **D**evelopment) is a cross-platform, open-source terminal agent designed to assist with software engineering tasks directly from your shell.

## Overview

Alfred CLI provides a modern, interactive terminal user interface (TUI) built with Rust ([ratatui](https://github.com/ratatui/ratatui) + crossterm). It features a pluggable agent core that connects to various LLM providers to perform tasks such as:

*   **Interactive Chat:** coding assistance, debugging, and general inquiries.
*   **File Editing:** Reading, writing, and patching files within your local repository.
*   **Tool Execution:** Running shell commands, git operations, and custom tools safely.
*   **Code Search:** ripgrep-compatible, `.gitignore`-aware search without a separate index.
*   **Skills:** project-local `SKILL.md` packages, including standard Agent Skills layouts.
*   **MCP:** configured stdio servers are discovered and exposed through a native `mcp_call` tool.

## Architecture

The project is structured as a Rust workspace with the following crates:

*   **`alfred-cli`**: The TUI entry point, command router, and UI components.
*   **`alfred-core`**: The agent runtime, handling conversation state, planning, and orchestration.
*   **`alfred-tools`**: A collection of tools for filesystem access, shell execution, and git operations.
*   **Cersei coding tools**: filesystem editing, shell execution, and ripgrep-compatible code search.
*   **`alfred-node-bridge`**: Optional native bridge for npm-based distribution or Node integrations.

## Getting Started

### Prerequisites

*   Rust toolchain (stable)
*   [just](https://github.com/casey/just) command runner — all CLI recipes are run from the repo root via `just <recipe>` (e.g., `just cli-build`).

### Building and Running

Tasks are defined in the repo root `Justfile`. From the repo root:

```bash
# Build workspace
just cli-build

# Run CLI in TUI mode
just cli-run

# Run tests
just cli-test

# Clean build artifacts
just cli-clean

# Install to Cargo bin
just cli-install

# Run Rust linter
just cli-check
```

You can also run `cargo` commands directly inside `cli/` for local development.

To run locally:

```bash
cargo run -p alfred-cli
```

Alternatively, build from the parent repo:

```bash
just cli-build
just cli-run
```

### Models & Configuration

Alfred CLI uses OpenRouter chat models with automatic fallback when a model fails before streaming starts:

*   **Default:** GLM 5.3 Flash (`z-ai/glm-5.3-flash`)
*   **Alternatives / Fallbacks:** GPT-6 Luna (`openai/gpt-6-luna`), DeepSeek V4.1 Flash (`deepseek/deepseek-v4.1-flash`)

Model precedence: explicit `--model` flag (or ACP `session.start.model`) → `OPENROUTER_MODEL` environment variable → `~/.config/alfred/config.toml` (`openrouter_model`) → `z-ai/glm-5.3-flash`. Use `/model` in the TUI to inspect or switch models, and `OPENROUTER_FALLBACK_MODELS` (or `openrouter_fallback_models` in `config.toml`) to customize or disable (`none`) failover.

### Running Tests

```bash
cargo test
```
