import os
from pathlib import Path
from typing import Literal

BackendType = Literal["faster-whisper", "parakeet"]

ComputeType = Literal["float32", "float16", "int8", "int8_float16"]

DeviceType = Literal["cuda", "cpu"]


class TranscriptionConfig:
    def __init__(
        self,
        backend: BackendType | None = None,
        model: str | None = None,
        device: DeviceType | None = None,
        compute_type: ComputeType | None = None,
        language: str | None = None,
        word_timestamps: bool = False,
        vad: bool = True,
        chunk_seconds: int = 30,
        batch_size: int = 8,
        cache_dir: str | None = None,
    ):
        self.backend = backend or "faster-whisper"
        configured_device = device or os.getenv("ALFRED_TRANSCRIBE_DEVICE", "cpu")
        if configured_device not in ("cpu", "cuda"):
            msg = "ALFRED_TRANSCRIBE_DEVICE must be cpu or cuda"
            raise ValueError(msg)
        self.device = configured_device
        default_model = "openai/whisper-large-v3-turbo" if self.device == "cuda" else "base"
        configured_model = model or (os.getenv("ALFRED_TRANSCRIBE_MODEL") or "").strip()
        self.model = configured_model or default_model
        self.compute_type = compute_type or ("float16" if self.device == "cuda" else "int8")
        self.language = language or "auto"
        self.word_timestamps = word_timestamps
        self.vad = vad
        self.chunk_seconds = chunk_seconds
        self.batch_size = batch_size
        if cache_dir:
            self.cache_dir = cache_dir
        elif runtime_root := (os.getenv("ALFRED_RUNTIME_ROOT") or "").strip():
            self.cache_dir = str(Path(runtime_root).expanduser() / "models" / "transcription")
        else:
            alfred_home = (os.getenv("ALFRED_HOME") or "").strip()
            base = Path(alfred_home).expanduser() if alfred_home else Path.home() / ".alfred"
            self.cache_dir = str(base / "models" / "transcription")
