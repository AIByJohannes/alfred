set shell := ["bash", "-eu", "-o", "pipefail", "-c"]

default: run

alias dev := run

# ── Environment install ────────────────────────────────

# Install Python and the project dependencies with uv
install:
    uv sync --locked --python 3.12 --extra transcribe

# ── Application ────────────────────────────────────────

# Launch the Gradio workbench with file watching / live reload
run:
    env_file="${ALFRED_HOME:-$HOME/.alfred}/.env"; [ -f "$env_file" ] || env_file=".env"; uv run --locked --python 3.12 --extra transcribe --env-file "$env_file" gradio app/app.py --watch-dirs app

# Launch the Gradio workbench directly (honors ALFRED_WEB_HOST, ALFRED_WEB_PORT, ALFRED_WEB_AUTH)
serve:
    env_file="${ALFRED_HOME:-$HOME/.alfred}/.env"; [ -f "$env_file" ] || env_file=".env"; uv run --locked --python 3.12 --extra transcribe --env-file "$env_file" python app/app.py

# ── Python checks ──────────────────────────────────────

# Run the test suite
test:
    uv run --locked --python 3.12 --extra transcribe pytest -q

# Run tests with verbose output
test-verbose:
    uv run --locked --python 3.12 --extra transcribe pytest -v

# Lint with Ruff
lint:
    uv run --locked --python 3.12 --extra transcribe ruff check .

# Format Python code with Ruff
format:
    uv run --locked --python 3.12 --extra transcribe ruff format .

# Check Python formatting
format-check:
    uv run --locked --python 3.12 --extra transcribe ruff format --check .

# Check Python source file length limits
length-check:
    uv run --locked --python 3.12 --extra transcribe python scripts/check_lengths.py

# Type-check with ty
typecheck:
    uv run --locked --python 3.12 --extra transcribe ty check

# Run lint, formatting, length checks, type checking, and tests
check: lint format-check length-check typecheck test

# ── Cleanup ────────────────────────────────────────────

# Remove runtime session data
clean:
    rm -rf .alfred-runtime

# ── Rust CLI ───────────────────────────────────────────

# Clean CLI build artifacts
cli-clean:
    cargo clean --manifest-path cli/Cargo.toml

# Build the CLI in debug mode
cli-build:
    cargo build --manifest-path cli/Cargo.toml --workspace

# Build the CLI in release mode
cli-build-release:
    cargo build --manifest-path cli/Cargo.toml --workspace --release

# Run CLI tests
cli-test:
    cargo test --manifest-path cli/Cargo.toml --workspace

# Run the CLI crate directly
cli-run:
    cargo run --manifest-path cli/Cargo.toml -p alfred-cli

# Lint CLI with clippy (deny warnings)
cli-check:
    cargo clippy --manifest-path cli/Cargo.toml --workspace --all-targets -- -D warnings

# Install the CLI binary
cli-install:
    cargo install --path cli/crates/alfred-cli --locked

# ── Prompt sync ────────────────────────────────────────

# Download the latest SOUL.md prompt from the main branch
cli-update-prompts:
    mkdir -p cli/prompts
    curl -o cli/prompts/SOUL.md https://raw.githubusercontent.com/AIByJohannes/alfred/refs/heads/main/core/prompts/SOUL.md
