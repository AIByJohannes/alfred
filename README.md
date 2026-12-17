# A.L.F.R.E.D.

**A**lgorithmic **L**ife-form **F**eigning **R**eal **E**motional **D**epth

![Gradio](https://img.shields.io/badge/-Gradio-FCC624?style=flat&logo=gradio&logoColor=black)
![Python](https://img.shields.io/badge/-Python-3776AB?style=flat&logo=python&logoColor=white)
![Rust](https://img.shields.io/badge/-Rust-000000?style=flat&logo=rust&logoColor=white)

Alfred is a local-first Python orchestration repo. It provides a Gradio workbench and Python wrapper scripts around the Rust `alfred` binary in `cli/`.

## Layout

```text
alfred/
├── app/          # Gradio workbench
├── prompts/      # Canonical system prompts
├── scripts/      # Python wrappers for inference, fs-agent, research
├── tests/        # Tests
├── models.py     # Data models
└── pyproject.toml
```

## Runtime Model

- Python handles local orchestration, web-grounded helper scripts, and filesystem session state.
- The Rust `alfred` binary runs every agent request through its Cersei ACP transport.
- Filesystem-agent calls support `auto` and `alfred-cli`; both require an available Rust CLI binary.
- The Gradio workbench imports Python wrappers directly.
- Local settings, sessions, memory, models, and runtime state are stored under `~/.alfred/` (overridable via `ALFRED_HOME`).
- Database support is optional and not part of the default path.

## Requirements

- `uv` manages Python 3.12, the project environment, and Python dependencies.
- A built or installed `alfred` binary. Building it from source requires Rust and Cargo.
- An OpenRouter API key.

## Quick Start

```bash
cargo build --locked --manifest-path cli/Cargo.toml -p alfred-cli
uv sync --locked --python 3.12 --extra transcribe
(umask 077; test -e .env || cp .env.example .env)
```

Set `OPENROUTER_API_KEY` in the gitignored `.env` file, then launch the Gradio workbench:

```bash
uv run --locked --python 3.12 --extra transcribe --env-file .env python app/app.py
```

If you have `just`, `just install` syncs the same dependencies and `just run` starts the workbench with live reload.

It runs on `http://localhost:8501` by default. For LAN access (for example, from a phone on the same network), set `ALFRED_WEB_HOST=0.0.0.0`, `ALFRED_WEB_AUTH=username:password` (see [LAN policy](app/README.md#configuration)), and optional local TLS (`ALFRED_WEB_SSL_CERTFILE`, `ALFRED_WEB_SSL_KEYFILE`, `ALFRED_WEB_SSL_VERIFY=false` for phone mic access), then launch with `just serve` (or `uv run --no-sync --env-file .env python app/app.py`).

## Python development checks

From the repository root, run `just check` to run Ruff lint and format checks,
ty, and pytest. These recipes use Python 3.12 and the locked dependencies,
including the transcription extra. Run `just format` to apply Ruff formatting.

The native cross-interface pytest case requires the Rust binary at
`cli/target/debug/alfred` and skips when it is absent.

## CLI Wrapper Scripts

```bash
uv run --no-sync --env-file .env python -m scripts.fs_agent "Refactor the logging layer" --cwd /path/to/repo
uv run --no-sync --env-file .env python -m scripts.research "ACP protocol Python examples"
```

## TUI

Run the Rust terminal interface directly:

```bash
uv run --no-sync --env-file .env cli/target/debug/alfred
```

Type `/skills` to browse available skills, or `/<skill> [args]` to run one.
Tool calls and results appear inline in the transcript, and `Esc` cancels an
active run without exiting. See [docs/tui-shortcuts.md](docs/tui-shortcuts.md)
for the full key map and documented differences from Claude Code.

## Environment

See [`.env.example`](.env.example) for settings. The most important variables are:

- `OPENROUTER_API_KEY`
- `OPENROUTER_MODEL` (defaults to `z-ai/glm-5.3-flash`; alternatives: `openai/gpt-6-luna`, `deepseek/deepseek-v4.1-flash`)
- `OPENROUTER_FALLBACK_MODELS` (optional comma-separated failover order; defaults to the remaining supported models, or `none` to disable)
- `ALFRED_HOME` (defaults to `~/.alfred`)
- `ALFRED_CLI_BIN`
- `ALFRED_RUNTIME_ROOT` (defaults to `~/.alfred/runtime`)

Saved model preferences in `~/.alfred/config.toml` (`openrouter_model` / `openrouter_fallback_models`) are preserved and can be switched interactively in the TUI with `/model`.

## Transcription (Audio to Text)

Alfred uses faster-whisper for local audio transcription on CPU or CUDA.

### Optional CUDA setup on Linux x86-64

CPU transcription works with the `transcribe` extra. On an NVIDIA host with a CUDA 12-compatible driver, enable GPU transcription with the following commands. uv installs the CUDA libraries into the project environment.

```bash
uv sync --locked --python 3.12 --extra transcribe --extra cuda
cuda_libs=$(uv run --no-sync python -c 'from pathlib import Path; import sysconfig; root = Path(sysconfig.get_path("purelib")) / "nvidia"; print(":".join(str(root / name / "lib") for name in ("cublas", "cudnn", "cuda_nvrtc")))')
LD_LIBRARY_PATH="$cuda_libs${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" ALFRED_TRANSCRIBE_DEVICE=cuda \
  uv run --no-sync --env-file .env python app/app.py
```

### Usage

1. Open the Alfred web interface
2. Click the microphone icon in the chat input area
3. Speak — click the microphone icon again to stop
4. The transcript appears in the input box, ready to send or edit

### Configuration

Set `ALFRED_TRANSCRIBE_DEVICE=cuda` to select the GPU after installing the CUDA extra and configuring the library path above. The default is CPU (`int8`, `base` model for fast local responses). Override the model size with `ALFRED_TRANSCRIBE_MODEL` (for example `base`, `small`, `medium`, or `turbo`). On CUDA, the default model is `openai/whisper-large-v3-turbo` (`float16`).

### Supported Models

- **CPU default**: `base` - fast (~1s on mini-PC CPUs) and lightweight (~74 MB)
- **Balanced multilingual**: `small` - stronger non-English accuracy (~244 MB)
- **GPU default**: `openai/whisper-large-v3-turbo` (`turbo`) - fast on CUDA, high quality
- **Quality fallback**: `openai/whisper-large-v3` - slowest, highest quality
- **Alternative**: `nvidia/parakeet-tdt-0.6b-v3` - requires NeMo installation

## Notes

- `prompts/SOUL.md` is the canonical system prompt source.
- `scripts/fs_agent.py` connects to `alfred acp` over stdio.
- The old Spring Boot, Next.js, and Postgres microservice setup has been retired from this repo.
