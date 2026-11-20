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
- Runtime state is stored under `.alfred-runtime/`.
- Database support is optional and not part of the default path.

## Requirements

- Python 3.12+
- `uv`
- A built or installed `alfred` binary from `cli/target/debug/alfred`
- `OPENROUTER_API_KEY` for the Rust CLI's OpenRouter provider
- Conda (for GPU/transcription features)

## Quick Start

```bash
# One-time bootstrap: creates Conda env with CUDA, installs Python deps
just install

# Run the Gradio workbench (calls Python wrappers directly)
just run
```

## Python development checks

Run the checks from the repository root with Python 3.12, the minimum
supported version. uv creates a project environment from `uv.lock`.

```bash
uv sync --locked --python 3.12
just check
just format  # Apply Ruff formatting
```

The individual commands are `uv run --locked ruff check .`,
`uv run --locked ruff format --check .`, `uv run --locked ty check`, and
`uv run --locked pytest -q`.

ty checks the Python source and tests against Python 3.12. It permits unresolved
imports of `faster_whisper` and `torch` because the development environment
can omit transcription dependencies. The native cross-interface pytest case
requires the Rust binary at `cli/target/debug/alfred` and skips when it is absent.

## App

The Gradio workbench imports Python wrappers directly (no API proxy needed):

```bash
just run
# Core workbench without the CUDA environment:
# uv run --locked python app/app.py
```

It runs on `http://localhost:8501` by default.

## CLI Wrapper Scripts

```bash
python -m scripts.fs_agent "Refactor the logging layer" --cwd /path/to/repo
python -m scripts.research "ACP protocol Python examples"
```

## TUI

Run the Rust terminal interface directly:

```bash
just cli-run
# or: cli/target/debug/alfred
```

Type `/skills` to browse available skills, or `/<skill> [args]` to run one.
Tool calls and results appear inline in the transcript, and `Esc` cancels an
active run without exiting. See [docs/tui-shortcuts.md](docs/tui-shortcuts.md)
for the full key map and documented differences from Claude Code.

## Environment

See [`.env.example`](.env.example) for settings. The most important variables are:

- `OPENROUTER_API_KEY`
- `ALFRED_CLI_BIN`
- `ALFRED_RUNTIME_ROOT`

## Transcription (Audio to Text)

Alfred supports local audio transcription using Whisper models via faster-whisper with CUDA acceleration.

### GPU Setup (Recommended for RTX 4080)

Create a Conda environment with CUDA 12.4 and PyTorch:

```bash
conda env create -f environment.cuda.yml
conda activate alfred-cuda
```

Then sync the project with the transcription extra:

```bash
UV_PROJECT_ENVIRONMENT="$CONDA_PREFIX" uv sync --locked --inexact --extra transcribe
```

The inexact sync keeps additional Conda packages, including PyTorch, in the
environment.

Verify GPU access:

```bash
UV_PROJECT_ENVIRONMENT="$CONDA_PREFIX" uv run --locked --extra transcribe python -c "import torch; print('CUDA:', torch.cuda.is_available(), 'Version:', torch.version.cuda)"
```

### Usage

1. Open the Alfred web interface
2. Click the microphone icon in the chat input area
3. Speak — click the microphone icon again to stop
4. The transcript appears in the input box, ready to send or edit

### Configuration

See `.env.example` for transcription settings:

- `ALFRED_TRANSCRIBE_BACKEND` (default: `faster-whisper`)
- `ALFRED_TRANSCRIBE_MODEL` (default: `openai/whisper-large-v3-turbo`)
- `ALFRED_TRANSCRIBE_DEVICE` (default: `cuda`)
- `ALFRED_TRANSCRIBE_COMPUTE_TYPE` (default: `float16`)
- `ALFRED_TRANSCRIBE_LANGUAGE` (default: `auto` - auto-detect, use `de` for German)
- `ALFRED_TRANSCRIBE_WORD_TIMESTAMPS` (default: `false`)
- `ALFRED_TRANSCRIBE_VAD` (default: `true` - voice activity detection)
- `ALFRED_TRANSCRIBE_CHUNK_SECONDS` (default: `30`)
- `ALFRED_TRANSCRIBE_BATCH_SIZE` (default: `8`)
- `ALFRED_TRANSCRIBE_MODEL_CACHE` (default: `.alfred-runtime/models/transcription`)

### Supported Models

- **Default**: `openai/whisper-large-v3-turbo` - fast, good quality
- **Quality fallback**: `openai/whisper-large-v3` - slower, highest quality
- **Alternative**: `nvidia/parakeet-tdt-0.6b-v3` - requires NeMo installation

## Notes

- `prompts/SOUL.md` is the canonical system prompt source.
- `scripts/fs_agent.py` connects to `alfred acp` over stdio.
- The old Spring Boot, Next.js, and Postgres microservice setup has been retired from this repo.
