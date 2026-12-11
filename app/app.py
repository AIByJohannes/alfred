"""Gradio entry point for Alfred."""

import sys
from pathlib import Path

if not __package__:
    # Keep direct script launches working alongside imports of the app package.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.attachments import decode_voice_audio_data as decode_voice_audio_data  # noqa: E402
from app.conversations import get_sessions as get_sessions  # noqa: E402
from app.server import get_launch_config as get_launch_config  # noqa: E402
from app.server import serve  # noqa: E402
from app.transcript import read_text as read_text  # noqa: E402
from app.workbench import demo as demo  # noqa: E402

app = demo

if __name__ == "__main__":
    serve(demo)
