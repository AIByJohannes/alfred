"""Fixtures for deterministic Gradio conversation scenarios."""

import json
from pathlib import Path


def _write_session(root: Path, name: str, prompt: str) -> Path:
    session_dir = root / "sessions" / name
    session_dir.mkdir(parents=True)
    (session_dir / "request.json").write_text(json.dumps({"prompt": prompt}))
    return session_dir
