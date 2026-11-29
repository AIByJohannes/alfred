from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest

from transcription.backends.faster_whisper_backend import FasterWhisperBackend
from transcription.config import TranscriptionConfig


def test_faster_whisper_uses_batch_pipeline_arguments(monkeypatch, tmp_path):
    faster_whisper = pytest.importorskip("faster_whisper")
    monkeypatch.delenv("ALFRED_TRANSCRIBE_DEVICE", raising=False)

    backend = FasterWhisperBackend(TranscriptionConfig(chunk_seconds=20, batch_size=4))
    pipeline = create_autospec(faster_whisper.BatchedInferencePipeline, instance=True)
    pipeline.transcribe.return_value = (
        [SimpleNamespace(start=0, end=1, text="Hello")],
        SimpleNamespace(language="en", language_probability=1.0, duration=1),
    )
    backend._model = pipeline
    audio_path = tmp_path / "audio.wav"

    result = backend.transcribe(audio_path)

    assert result.text == "Hello"
    assert result.device == "cpu"
    pipeline.transcribe.assert_called_once_with(
        str(audio_path),
        language=None,
        word_timestamps=False,
        vad_filter=True,
        chunk_length=20,
        batch_size=4,
    )


def test_cuda_transcription_is_opt_in(monkeypatch):
    monkeypatch.setenv("ALFRED_TRANSCRIBE_DEVICE", "cuda")

    config = TranscriptionConfig()

    assert config.device == "cuda"
    assert config.compute_type == "float16"
