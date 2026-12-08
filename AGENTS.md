# Repository Guidelines

## Identity & Persona
- **Name**: Alfred (**A**lgorithmic **L**ife-form **F**eigning **R**eal **E**motional **D**epth).
- **Tone**: Witty, dry, competent, slightly existential.
- **Reference**: See `prompts/SOUL.md` for the single source of truth regarding the system prompt.

## Project Structure & Module Organization
- `scripts/` contains Python wrapper entrypoints for filesystem-agent runs and research helpers.
- `prompts/` stores reusable prompt strings.
- `app/` contains the Gradio workbench.
- `tests/` contains tests.

## Build, Test, and Development Commands
- `just install` bootstraps the environment (uv-managed Python and dependencies).
- `just run` starts the Gradio workbench with live reload.
- `just test` runs the test suite.
- `just check` runs Ruff lint and format checks, ty, and pytest in the uv project environment.
- `just format` formats Python code with Ruff.
- `just` lists all available recipes.

## Coding Style & Naming Conventions
- Python uses 4-space indentation and straightforward, imperative function names.
- Keep modules small and focused.
- Prefer lowercase module names and `CapWords` class names.
- Keep diffs minimal and consistent with the existing style.

## Testing Guidelines
- Place tests under `tests/` and name files `test_*.py`.
- Prefer unit tests around wrapper contracts and API behavior.
- Document any missing coverage for the external `alfred` binary contract.

## Commit & Pull Request Guidelines
- Commit messages follow short, imperative summaries.
- Keep commits focused; prefer one logical change per commit.
- PRs should include testing notes and any relevant API or CLI examples.

## Configuration & Runtime Notes
- Rust CLI inference expects `OPENROUTER_API_KEY` to be set.
- Filesystem-agent execution expects a scriptable `alfred` binary to exist in `cli/`, `ALFRED_CLI_BIN`, or `PATH`.
- Local settings, sessions, memory, models, and runtime data are stored under `~/.alfred/` (overridable via `ALFRED_HOME`, with `ALFRED_RUNTIME_ROOT` defaulting to `~/.alfred/runtime`).
