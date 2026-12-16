"""Decode and stage Gradio composer attachments for the filesystem agent."""

import asyncio
import base64
import mimetypes
import os
import re
import shutil
from pathlib import Path
from typing import Any

from scripts.sandbox import is_allowed_attachment_source


def parse_prompt_payload(payload: Any) -> tuple[str, list]:
    """Accept a plain string (legacy Textbox) or a MultimodalTextbox dict."""
    if payload is None:
        return "", []
    if isinstance(payload, str):
        return payload, []
    if isinstance(payload, dict):
        text = payload.get("text") or ""
        files = payload.get("files") or payload.get("data") or []
        if not isinstance(files, list):
            files = [files]
        return (text if isinstance(text, str) else str(text)), files
    return str(payload), []


IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


def is_image_attachment(entry: Any) -> bool:
    if isinstance(entry, dict):
        mime = str(entry.get("mime_type") or "").lower()
        if mime.startswith("image/"):
            return True
    path = attachment_path(entry)
    return path is not None and path.suffix.lower() in IMAGE_MIME_TYPES


def _attachment_display_name(entry: Any, fallback: str = "attachment") -> str:
    raw_name: Any = None
    if isinstance(entry, dict):
        raw_name = entry.get("orig_name") or entry.get("name")
    path = attachment_path(entry)
    candidate = str(raw_name or (path.name if path is not None else "") or fallback)
    cleaned = Path(candidate).name.strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", cleaned).strip("._")
    return cleaned or fallback


def _attachment_mime_type(entry: Any, path: Path) -> str:
    if isinstance(entry, dict):
        mime = str(entry.get("mime_type") or "").strip().lower()
        if mime:
            return mime
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def stage_workspace_file(entry: Any, workspace_cwd: Path, batch_id: str) -> dict[str, Any] | None:
    """Copy a non-image/non-audio attachment into the agent's workspace attachments dir."""
    source = attachment_path(entry)
    if source is None or not source.is_file() or not is_allowed_attachment_source(source):
        return None
    name = _attachment_display_name(entry, fallback=source.name or "attachment.txt")
    mime_type = _attachment_mime_type(entry, source)
    attachments_root = workspace_cwd / "alfred-attachments"
    batch_dir = attachments_root / batch_id
    try:
        attachments_root.mkdir(parents=True, exist_ok=True)
        batch_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(batch_dir, 0o700)
        resolved_batch = batch_dir.resolve()
        dest = batch_dir / name
        counter = 1
        stem = dest.stem
        suffix = dest.suffix
        while dest.exists():
            dest = batch_dir / f"{stem}_{counter}{suffix}"
            counter += 1
        if not dest.resolve(strict=False).is_relative_to(resolved_batch):
            return None
        shutil.copy2(source, dest)
        if os.name == "posix":
            os.chmod(dest, 0o600)
        size = dest.stat().st_size
    except OSError:
        return None
    return {
        "name": name,
        "path": str(dest),
        "mime_type": mime_type,
        "size": size,
    }


def file_to_image(entry: Any) -> dict[str, str] | None:
    """Read an uploaded image into the ACP attachment shape."""
    path = attachment_path(entry)
    if path is None or not is_allowed_attachment_source(path):
        return None
    media_type = IMAGE_MIME_TYPES.get(path.suffix.lower())
    if media_type is None:
        return None
    try:
        data = base64.b64encode(path.read_bytes()).decode("utf-8")
    except (OSError, ValueError):
        return None
    if not data:
        return None
    return {"media_type": media_type, "data": data}


_AUDIO_EXTENSIONS = {
    ".wav",
    ".webm",
    ".mp3",
    ".m4a",
    ".ogg",
    ".oga",
    ".opus",
    ".flac",
    ".aac",
    ".mp4",
}


def attachment_path(entry: Any) -> Path | None:
    raw = entry.get("path") or entry.get("url") if isinstance(entry, dict) else entry
    if not raw:
        return None
    return Path(str(raw))


def _is_audio_attachment(entry: Any) -> bool:
    if isinstance(entry, dict):
        mime = str(entry.get("mime_type") or "").lower()
        if mime.startswith("audio/"):
            return True
    path = attachment_path(entry)
    return path is not None and path.suffix.lower() in _AUDIO_EXTENSIONS


def split_attachments(files: list[Any]) -> tuple[list[Any], list[Any]]:
    audio_files: list[Any] = []
    other_files: list[Any] = []
    for entry in files:
        if _is_audio_attachment(entry):
            audio_files.append(entry)
        else:
            other_files.append(entry)
    return audio_files, other_files


async def transcribe_audio_entries(entries: list[Any]) -> tuple[str, str | None]:
    parts: list[str] = []
    try:
        from transcription.service import get_transcription_service

        service = get_transcription_service()
        loop = asyncio.get_running_loop()
        for entry in entries:
            path = attachment_path(entry)
            if path is None or not path.exists() or not is_allowed_attachment_source(path):
                return "", "Recorded audio file could not be read."
            audio_bytes = path.read_bytes()
            filename = path.name or "speech.webm"
            result = await loop.run_in_executor(
                None,
                lambda b=audio_bytes, f=filename: service.transcribe_file(audio_data=b, filename=f),
            )
            text = (result.text or "").strip()
            if text:
                parts.append(text)
    except Exception as e:
        return "", str(e)
    return " ".join(parts).strip(), None


def decode_voice_audio_data(payload: dict) -> tuple[bytes, str]:
    mime = payload.get("mimeType", "audio/webm")
    ext = mime.split("/")[-1].split(";")[0]
    data_b64 = payload.get("data", "")
    audio_bytes = base64.b64decode(data_b64)
    filename = f"voice.{ext}"
    return audio_bytes, filename
