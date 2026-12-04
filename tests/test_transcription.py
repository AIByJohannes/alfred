import wave
from logging import getLogger
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec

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


@pytest.mark.parametrize(
    ("chunk_seconds", "sample_count", "vad", "vad_override"),
    [
        (20, 320_000, False, {}),
        (16, 256_001, True, {"vad_filter": False}),
        (31, 488_000, False, {}),
        (31, 488_000, True, {}),
    ],
    ids=["no-vad-at-boundary", "no-vad-over-boundary", "oversized-no-vad", "oversized-vad"],
)
def test_faster_whisper_preserves_audio_at_chunk_boundaries(
    monkeypatch, tmp_path, chunk_seconds, sample_count, vad, vad_override
):
    faster_whisper = pytest.importorskip("faster_whisper")
    whisper_transcribe = pytest.importorskip("faster_whisper.transcribe")
    whisper_vad = pytest.importorskip("faster_whisper.vad")
    numpy = pytest.importorskip("numpy")

    sampling_rate = 16_000
    audio_path = tmp_path / "audio.wav"
    with wave.open(str(audio_path), "wb") as audio_file:
        audio_file.setparams((1, 2, sampling_rate, 0, "NONE", "not compressed"))
        audio_file.writeframes(b"\x01\x00" * sample_count)

    monkeypatch.setattr(whisper_transcribe, "Tokenizer", Mock())
    monkeypatch.setattr(whisper_transcribe, "get_suppressed_tokens", Mock(return_value=()))
    pad_or_trim = Mock(wraps=whisper_transcribe.pad_or_trim)
    monkeypatch.setattr(whisper_transcribe, "pad_or_trim", pad_or_trim)
    # Treat all samples as speech while exercising the real VAD splitting logic.
    speech_model = Mock(side_effect=lambda samples: numpy.ones(len(samples) // 512))
    monkeypatch.setattr(whisper_vad, "get_vad_model", Mock(return_value=speech_model))
    extractor = whisper_transcribe.FeatureExtractor(sampling_rate=sampling_rate)
    pipeline = faster_whisper.BatchedInferencePipeline(
        model=SimpleNamespace(
            feature_extractor=extractor,
            logger=getLogger(__name__),
            model=SimpleNamespace(is_multilingual=False),
            hf_tokenizer=None,
        )
    )
    generate = Mock(return_value=iter(()))
    monkeypatch.setattr(pipeline, "_batched_segments_generator", generate)
    backend = FasterWhisperBackend(
        TranscriptionConfig(device="cpu", vad=vad, chunk_seconds=chunk_seconds, batch_size=4)
    )
    backend._model = pipeline

    result = backend.transcribe(audio_path, **vad_override)

    _, _, chunks, batch_size, _, _ = generate.call_args.args
    assert batch_size == 4
    assert speech_model.called is (vad and not vad_override)
    assert all(call.args[0].shape[-1] <= 3000 for call in pad_or_trim.call_args_list)
    assert all(0 < chunk["duration"] <= min(chunk_seconds, 30) for chunk in chunks)
    covered = 0.0
    for chunk in chunks:
        assert chunk["offset"] == pytest.approx(covered)
        covered += chunk["duration"]
    assert covered == pytest.approx(sample_count / sampling_rate, abs=1e-9, rel=0)
    assert result.duration == sample_count / sampling_rate


def test_cuda_transcription_is_opt_in(monkeypatch):
    monkeypatch.delenv("ALFRED_TRANSCRIBE_MODEL", raising=False)
    monkeypatch.setenv("ALFRED_TRANSCRIBE_DEVICE", "cuda")

    config = TranscriptionConfig()

    assert config.device == "cuda"
    assert config.compute_type == "float16"
    assert config.model == "openai/whisper-large-v3-turbo"


def test_cpu_transcription_defaults_to_base_and_honors_model_env(monkeypatch):
    monkeypatch.delenv("ALFRED_TRANSCRIBE_DEVICE", raising=False)
    monkeypatch.delenv("ALFRED_TRANSCRIBE_MODEL", raising=False)

    assert TranscriptionConfig().model == "base"

    monkeypatch.setenv("ALFRED_TRANSCRIBE_MODEL", "small")
    assert TranscriptionConfig().model == "small"


def test_faster_whisper_model_resolution_uses_turbo_and_short_names():
    backend = FasterWhisperBackend(TranscriptionConfig(device="cpu"))

    assert backend._resolve_model_size("openai/whisper-large-v3-turbo") == "turbo"
    assert backend._resolve_model_size("openai/whisper-large-v3") == "large-v3"
    assert backend._resolve_model_size("base") == "base"
    assert backend._resolve_model_size("small") == "small"
    assert backend._resolve_model_size("turbo") == "turbo"
