from math import ceil, inf, nextafter
from pathlib import Path
from typing import Any

from transcription.backends.base import TranscriptionBackend
from transcription.config import TranscriptionConfig
from transcription.types import (
    TranscriptResult,
    TranscriptSegment,
    TranscriptWord,
)

FASTER_WHISPER_AVAILABLE = False
WhisperModel = None
BatchedInferencePipeline = None

try:
    from faster_whisper import BatchedInferencePipeline as _BatchedInferencePipeline
    from faster_whisper import WhisperModel as _WhisperModel

    FASTER_WHISPER_AVAILABLE = True
    WhisperModel = _WhisperModel
    BatchedInferencePipeline = _BatchedInferencePipeline
except ImportError:
    pass


def cuda_available() -> bool:
    try:
        from ctranslate2 import get_cuda_device_count

        return bool(get_cuda_device_count())
    except (ImportError, RuntimeError, OSError):
        return False


class FasterWhisperBackend(TranscriptionBackend):
    name = "faster-whisper"

    def __init__(self, config: TranscriptionConfig | None = None):
        self.config = config or TranscriptionConfig()
        self._model: Any = None

    @property
    def model(self) -> Any:
        if not FASTER_WHISPER_AVAILABLE:
            raise RuntimeError(
                "faster-whisper not installed. Install with: uv sync --extra transcribe"
            )
        if self._model is None:
            self._model = self._load_model()
        return self._model

    def _load_model(self) -> Any:
        model_size = self._resolve_model_size(self.config.model)
        if WhisperModel is None or BatchedInferencePipeline is None:
            raise RuntimeError("faster-whisper not installed")
        model = WhisperModel(
            model_size,
            device=self.config.device,
            compute_type=self.config.compute_type,
            download_root=self.config.cache_dir,
        )
        return BatchedInferencePipeline(model=model)

    def _resolve_model_size(self, model_id: str) -> str:
        """Map model IDs to faster-whisper model names."""
        normalized = model_id.strip()
        lower = normalized.lower()
        model_map = {
            "openai/whisper-large-v3-turbo": "turbo",
            "openai/whisper-large-v3": "large-v3",
            "openai/whisper-large-v2": "large-v2",
            "openai/whisper-medium": "medium",
            "openai/whisper-small": "small",
            "openai/whisper-base": "base",
            "openai/whisper-tiny": "tiny",
            "distil-whisper/distil-large-v3": "distil-large-v3",
            "distil-whisper/distil-medium.en": "distil-medium.en",
            "distil-whisper/distil-small.en": "distil-small.en",
            "systran/faster-distil-whisper-large-v3": "distil-large-v3",
        }
        if lower in model_map:
            return model_map[lower]
        for key, value in model_map.items():
            if lower.endswith(key):
                return value
        return normalized or "base"

    def transcribe(
        self,
        audio_path: Path,
        language: str | None = None,
        word_timestamps: bool = False,
        **kwargs: Any,
    ) -> TranscriptResult:
        if not FASTER_WHISPER_AVAILABLE:
            raise RuntimeError(
                "faster-whisper not installed. Install with: uv sync --extra transcribe"
            )

        language = language or self.config.language
        word_timestamps = word_timestamps or self.config.word_timestamps

        vad_filter = self.config.vad if "vad_filter" not in kwargs else kwargs["vad_filter"]

        # The batched encoder trims features to a 30-second window.
        chunk_length = min(self.config.chunk_seconds or 30, 30)
        pipeline = self.model
        audio = str(audio_path)
        clip_options = {}
        if not vad_filter:
            from faster_whisper import decode_audio

            sampling_rate = pipeline.model.feature_extractor.sampling_rate
            audio = decode_audio(audio, sampling_rate=sampling_rate)
            duration = len(audio) / sampling_rate
            if duration >= chunk_length:
                # The pipeline requires explicit clips at this boundary without VAD.
                # Round the final endpoint up before Faster Whisper converts it to samples.
                end = nextafter(duration, inf)
                clip_options["clip_timestamps"] = [
                    {"start": start, "end": min(start + chunk_length, end)}
                    for start in range(0, ceil(duration), chunk_length)
                ]

        segments, info = pipeline.transcribe(
            audio,
            language=language if language != "auto" else None,
            word_timestamps=word_timestamps,
            vad_filter=vad_filter,
            chunk_length=chunk_length,
            batch_size=self.config.batch_size,
            **clip_options,
        )

        segments_list = []
        all_words = []
        full_text_parts = []

        for idx, segment in enumerate(segments):
            seg_dict = segment._asdict() if hasattr(segment, "_asdict") else {}
            seg_words = None
            if word_timestamps and hasattr(segment, "words") and segment.words:
                seg_words = [
                    TranscriptWord(
                        word=w.word,
                        start=w.start,
                        end=w.end,
                        probability=w.probability,
                    )
                    for w in segment.words
                ]
                all_words.extend(seg_words)

            segments_list.append(
                TranscriptSegment(
                    id=idx,
                    seek=int(seg_dict.get("seek", 0)),
                    start=segment.start,
                    end=segment.end,
                    text=segment.text,
                    tokens=seg_dict.get("tokens", []),
                    temperature=seg_dict.get("temperature", 0.0),
                    avg_logprob=seg_dict.get("avg_logprob", 0.0),
                    compression_ratio=seg_dict.get("compression_ratio", 0.0),
                    no_speech_prob=seg_dict.get("no_speech_prob", 0.0),
                    words=seg_words,
                )
            )
            full_text_parts.append(segment.text)

        result_text = " ".join(full_text_parts).strip()
        warnings = []
        if info.language_probability < 0.5:
            warnings.append(f"Low language detection confidence: {info.language_probability:.2f}")

        return TranscriptResult(
            text=result_text,
            language=info.language or "unknown",
            language_probability=info.language_probability,
            duration=info.duration,
            segments=segments_list if segments_list else None,
            words=all_words if all_words else None,
            backend=self.name,
            model=self.config.model,
            device=self.config.device,
            warnings=warnings,
        )

    def is_available(self) -> bool:
        return FASTER_WHISPER_AVAILABLE

    def health_check(self) -> dict[str, Any]:
        return {
            "available": self.is_available(),
            "model": self.config.model,
            "device": self.config.device,
            "compute_type": self.config.compute_type,
            "cuda_available": cuda_available(),
        }


def get_faster_whisper_backend(config: TranscriptionConfig | None = None) -> FasterWhisperBackend:
    return FasterWhisperBackend(config)
