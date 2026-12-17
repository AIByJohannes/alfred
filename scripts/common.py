from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
from collections.abc import AsyncGenerator, AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

from models import (
    FS_AGENT_BACKEND_ALFRED,
    FS_AGENT_BACKEND_AUTO,
    FsAgentBackend,
)

DEFAULT_ALFRED_HOME_NAME = ".alfred"

_active_runs: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Event]] = {}


_answers: dict[str, asyncio.Queue[dict[str, Any]]] = {}
_questions: dict[str, dict[str, Any]] = {}


def pending_question(session_id: str | None) -> dict[str, Any] | None:
    return _questions.get(session_id or "")


def answer_question(session_id: str, question_id: str, answer: str | None) -> bool:
    control = _active_runs.get(session_id)
    question = _questions.get(session_id)
    if not control or not question or question.get("question_id") != question_id:
        return False
    if answer is not None and (not answer.strip() or len(answer.encode()) > 10000):
        return False
    message = {"type": "question.answer", "question_id": question_id, "answer": answer}
    control[0].call_soon_threadsafe(_answers[session_id].put_nowait, message)
    _questions.pop(session_id, None)
    return True


def is_run_active(session_id: str | None) -> bool:
    return bool(session_id and session_id in _active_runs)


def cancel_run(session_id: str | None) -> bool:
    control = _active_runs.get(session_id or "")
    if control is None:
        return False
    loop, cancelled = control
    loop.call_soon_threadsafe(cancelled.set)
    return True


def get_repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def get_default_cwd() -> Path:
    for env_var in ("TMPDIR", "TEMP", "TMP"):
        configured = (os.getenv(env_var) or "").strip()
        if configured:
            return Path(configured).expanduser()
    return Path(tempfile.gettempdir())


def get_alfred_home() -> Path:
    configured = (os.getenv("ALFRED_HOME") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / DEFAULT_ALFRED_HOME_NAME


def get_runtime_root() -> Path:
    from scripts.sandbox import get_sandbox_config

    configured = (os.getenv("ALFRED_RUNTIME_ROOT") or "").strip()
    if configured:
        root = Path(configured).expanduser()
        if not root.is_absolute():
            root = get_repo_root() / root
    else:
        root = get_alfred_home() / "runtime"
    if get_sandbox_config().enabled:
        root /= "web"
    root.mkdir(parents=True, exist_ok=True)
    return root


def get_sessions_root() -> Path:
    root = get_runtime_root() / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    return root


def get_backend_sessions_root() -> Path:
    from scripts.sandbox import get_sandbox_config

    if get_sandbox_config().enabled:
        return get_alfred_home() / "web-state" / "sessions"
    if configured := (os.getenv("ALFRED_SESSIONS_ROOT") or "").strip():
        return Path(configured).expanduser()
    return get_alfred_home() / "sessions"


def _session_id_in_use(candidate: str) -> bool:
    if (get_sessions_root() / candidate).exists():
        return True
    backend_root = get_backend_sessions_root()
    return any(
        (backend_root / f"{candidate}{suffix}").exists()
        for suffix in (".jsonl", ".meta.json", ".events.ndjson")
    )


def timestamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def ensure_session(session_id: str | None = None) -> tuple[str, Path]:
    if session_id is None:
        while True:
            candidate = f"{timestamp()}-{uuid4().hex[:8]}"
            if not _session_id_in_use(candidate):
                session_id = candidate
                break
    if (
        not session_id
        or len(session_id) > 128
        or not all(char.isascii() and (char.isalnum() or char in "-_") for char in session_id)
    ):
        raise ValueError("Invalid session identity")
    session_dir = get_sessions_root() / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "artifacts").mkdir(parents=True, exist_ok=True)
    return session_id, session_dir


def write_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def append_jsonl(path: Path, payload: Any) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload) + "\n")


def get_messages_path(session_dir: Path) -> Path:
    return session_dir / "messages.ndjson"


_IMAGE_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}


def _persist_request_images(session_dir: Path, request_payload: dict[str, Any]) -> list[str]:
    raw_images = request_payload.get("images")
    if not isinstance(raw_images, list) or not raw_images:
        return []
    uploads_dir = session_dir / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    saved_refs: list[str] = []
    batch_id = f"{timestamp()}-{uuid4().hex[:8]}"
    for idx, image in enumerate(raw_images):
        if not isinstance(image, dict):
            continue
        data = image.get("data")
        if not isinstance(data, str) or not data:
            continue
        try:
            raw_bytes = base64.b64decode(data)
        except Exception:
            continue
        media_type = str(image.get("media_type") or "image/png").lower()
        ext = _IMAGE_EXTENSIONS.get(media_type, ".png")
        rel_path = f"uploads/{batch_id}-{idx}{ext}"
        (session_dir / rel_path).write_bytes(raw_bytes)
        saved_refs.append(rel_path)
    return saved_refs


def append_message(
    session_dir: Path,
    role: str,
    content: str,
    status: str | None = None,
    image_ref: str | None = None,
    image_refs: list[str] | None = None,
) -> None:
    msg: dict[str, Any] = {
        "role": role,
        "content": content,
    }
    if status:
        msg["status"] = status
    refs = [ref for ref in (image_refs or []) if ref]
    if image_ref and image_ref not in refs:
        refs.insert(0, image_ref)
    if refs:
        msg["image_ref"] = refs[0]
        if len(refs) > 1:
            msg["image_refs"] = refs
    append_jsonl(get_messages_path(session_dir), msg)


def event(event_type: str, **payload: Any) -> dict[str, Any]:
    return {"type": event_type, **payload}


def format_sse_event(payload: dict[str, Any]) -> str:
    event_type = str(payload.get("type", "message"))
    body = json.dumps(payload, ensure_ascii=True)
    return f"event: {event_type}\ndata: {body}\n\n"


def print_event(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def resolve_alfred_binary() -> Path | None:
    candidates: list[Path] = []
    if configured := os.getenv("ALFRED_CLI_BIN"):
        candidates.append(Path(configured))

    cli_root = get_repo_root() / "cli"
    candidates.extend(
        [
            cli_root / "target" / "release" / "alfred",
            cli_root / "target" / "debug" / "alfred",
        ]
    )

    if not os.getenv("ALFRED_CLI_BIN"):
        candidates.sort(key=lambda path: path.stat().st_mtime if path.exists() else 0, reverse=True)
    for candidate in candidates:
        if candidate.exists() and os.access(candidate, os.X_OK):
            return candidate

    path_binary = shutil_which("alfred")
    return Path(path_binary) if path_binary else None


def shutil_which(binary: str) -> str | None:
    for path in os.getenv("PATH", "").split(os.pathsep):
        candidate = Path(path) / binary
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def cli_command(group: str, *arguments: str) -> Any:
    """Consume the CLI's authoritative model transcript; never reconstruct it in Python."""
    binary = resolve_alfred_binary()
    if binary is None:
        raise RuntimeError("Build the Alfred CLI to use shared conversation history.")
    from scripts.sandbox import build_bwrap_command, get_sandbox_config

    command = [str(binary), group, *arguments]
    env = None
    sandbox = get_sandbox_config()
    if sandbox.enabled:
        command, env = build_bwrap_command(command, cwd=sandbox.root.absolute(), config=sandbox)
    try:
        completed = subprocess.run(
            command,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            "The Alfred CLI did not respond. Rebuild it for shared history."
        ) from error
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(
            "The Alfred binary does not support shared history. Rebuild the CLI."
        ) from error
    if completed.returncode or isinstance(payload, dict) and payload.get("error"):
        raise RuntimeError(payload.get("error", "Session operation failed"))
    return payload


def session_command(*arguments: str) -> Any:
    return cli_command("session", *arguments)


def workspace_command(*arguments: str) -> Any:
    return cli_command("workspace", *arguments)


def build_alfred_run_command(
    prompt: str,
    cwd: str | None = None,
    binary_override: Path | None = None,
    session_id: str | None = None,
) -> list[str]:
    binary = binary_override or resolve_alfred_binary()
    if binary is None:
        raise FileNotFoundError(
            "No scriptable `alfred` binary found. "
            "Set ALFRED_CLI_BIN or `cargo build -p alfred-cli` under cli/. "
        )

    command = [
        str(binary),
        "run",
        "--jsonl",
        "--prompt",
        prompt,
    ]
    if cwd:
        command.extend(["--cwd", cwd])
    if session_id:
        command.extend(["--session-id", session_id])
    return command


def build_alfred_acp_command(
    cwd: str | None = None,
    binary_override: Path | None = None,
) -> list[str]:
    binary = binary_override or resolve_alfred_binary()
    if binary is None:
        raise FileNotFoundError(
            "No ACP-capable `alfred` binary found. "
            "Set ALFRED_CLI_BIN or `cargo build -p alfred-cli` under cli/."
        )

    command = [str(binary), "acp"]
    if cwd:
        command.extend(["--cwd", cwd])
    return command


def select_fs_agent_backend(requested: FsAgentBackend) -> tuple[str, Path | None]:
    binary = resolve_alfred_binary()
    if requested in (FS_AGENT_BACKEND_AUTO, FS_AGENT_BACKEND_ALFRED):
        if binary:
            return FS_AGENT_BACKEND_ALFRED, binary
    return FS_AGENT_BACKEND_ALFRED, None


async def _stop_process(process: asyncio.subprocess.Process) -> None:
    """Stop a CLI process on client cancellation without racing a normal exit."""
    if process.returncode is not None:
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=0.2)
        return
    except TimeoutError:
        pass
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except TimeoutError:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
        await process.wait()


async def relay_subprocess(
    command: list[str],
    *,
    session_dir: Path,
    request_payload: dict[str, Any],
    cwd: str | None = None,
    meta_extra: dict[str, Any] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    request_path = session_dir / "request.json"
    events_path = session_dir / "events.ndjson"
    result_path = session_dir / "result.json"
    write_json(request_path, request_payload)

    prompt = request_payload.get("prompt", "")
    if prompt:
        append_message(session_dir, "user", prompt)

    effective_cwd = (cwd or "").strip() or str(get_default_cwd())
    meta_payload = event(
        "meta",
        session_id=session_dir.name,
        command=shlex.join(command),
        cwd=effective_cwd,
        **(meta_extra or {}),
    )
    yield meta_payload

    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=effective_cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=os.name == "posix",
    )

    stdout_stream = process.stdout
    stderr_stream = process.stderr
    assert stdout_stream is not None
    assert stderr_stream is not None

    stderr_lines: list[str] = []

    async def collect_stderr(stream: asyncio.StreamReader) -> None:
        async for raw_line in stream:
            line = raw_line.decode("utf-8").strip()
            if line:
                stderr_lines.append(line)

    stderr_task = asyncio.create_task(collect_stderr(stderr_stream))

    try:
        async for raw_line in stdout_stream:
            line = raw_line.decode("utf-8").strip()
            if not line:
                continue

            payload = parse_cli_event(line)
            append_jsonl(events_path, payload)

            if payload["type"] == "artifact" and payload.get("path"):
                artifact_path = session_dir / "artifacts" / "manifest.json"
                existing = []
                if artifact_path.exists():
                    existing = json.loads(artifact_path.read_text(encoding="utf-8"))
                existing.append(payload)
                write_json(artifact_path, existing)

            if payload["type"] == "done":
                write_json(result_path, payload)

            yield payload
    finally:
        await _stop_process(process)
        await stderr_task

    return_code = process.returncode or 0
    stderr_text = "\n".join(stderr_lines).strip()

    if return_code != 0:
        error_payload = event(
            "error",
            session_id=session_dir.name,
            message=stderr_text or f"`alfred run` exited with status {return_code}",
            exit_code=return_code,
        )
        append_jsonl(events_path, error_payload)
        yield error_payload
        if prompt:
            append_message(
                session_dir,
                "assistant",
                stderr_text or f"Exit code {return_code}",
                status="error",
            )
        return

    if stderr_text:
        note_payload = event("error", session_id=session_dir.name, message=stderr_text)
        append_jsonl(events_path, note_payload)
        yield note_payload
        if prompt:
            append_message(session_dir, "assistant", stderr_text, status="error")

    if not result_path.exists():
        payload = event("done", session_id=session_dir.name, result="completed")
        write_json(result_path, payload)
        append_jsonl(events_path, payload)
        yield payload
        if prompt:
            append_message(session_dir, "assistant", "Task completed", status="done")


_CANCEL_TIMEOUT_SECONDS = 10.0


async def relay_acp_subprocess(
    command: list[str],
    *,
    session_dir: Path,
    request_payload: dict[str, Any],
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Keep ACP stdin open for Stop and require a terminal event on every turn."""
    session_id = session_dir.name
    if session_id in _active_runs:
        yield event("error", session_id=session_id, message="This conversation is still running.")
        return
    cancelled = asyncio.Event()
    _answers[session_id] = asyncio.Queue()
    _active_runs[session_id] = (asyncio.get_running_loop(), cancelled)
    process = None
    stderr_task = None
    read_task = None
    cancel_task = None
    answer_task = None
    events_path = session_dir / "events.ndjson"
    result_path = session_dir / "result.json"
    prompt = str(request_payload.get("prompt", ""))
    assistant_content = ""
    terminal = False
    failed = False
    cancel_sent = False
    cancel_deadline: float | None = None
    stderr_lines: list[str] = []

    def persist(payload: dict[str, Any]) -> dict[str, Any]:
        payload.setdefault("session_id", session_id)
        append_jsonl(events_path, payload)
        return payload

    def finish(payload: dict[str, Any]) -> None:
        payload.setdefault("session_id", session_id)
        write_json(result_path, payload)
        result = payload.get("result")
        status = "cancelled" if result == "cancelled" else "error" if failed else "done"
        if prompt:
            append_message(
                session_dir,
                "assistant",
                assistant_content or str(payload.get("message") or result or "Run failed"),
                status=status,
            )

    try:
        write_json(session_dir / "request.json", request_payload)
        saved_images = _persist_request_images(session_dir, request_payload)
        if prompt or saved_images:
            append_message(
                session_dir,
                "user",
                prompt,
                image_ref=saved_images[0] if saved_images else None,
                image_refs=saved_images or None,
            )
        effective_cwd = (cwd or "").strip() or str(get_default_cwd())
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=None if request_payload.get("sandboxed") else effective_cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=os.name == "posix",
            limit=16 * 1024 * 1024,
            env=env,
        )
        assert process.stdin is not None and process.stdout is not None
        assert process.stderr is not None

        async def collect_stderr() -> None:
            assert process is not None and process.stderr is not None
            async for raw in process.stderr:
                stderr_lines.append(raw.decode("utf-8", errors="replace").rstrip())
                del stderr_lines[:-100]

        async def send(payload: dict[str, Any] | str) -> None:
            assert process is not None and process.stdin is not None
            process.stdin.write((json.dumps(payload) + "\n").encode())
            await process.stdin.drain()

        stderr_task = asyncio.create_task(collect_stderr())
        start_message: dict[str, Any] = {
            "type": "session.start",
            "session_id": session_id,
            "cwd": effective_cwd,
            "workspace_id": request_payload.get("workspace_id", "general"),
        }
        if request_payload.get("model"):
            start_message["model"] = request_payload["model"]
        if env and env.get("ALFRED_ACP_KEY_STDIN"):
            from scripts.sandbox import provider_key

            await send(provider_key())
        await send(start_message)
        prompt_message = {"type": "prompt.send", "prompt": prompt}
        if request_payload.get("images"):
            prompt_message["images"] = request_payload["images"]
        await send(prompt_message)
        cancel_task = asyncio.create_task(cancelled.wait())
        answer_task = asyncio.create_task(_answers[session_id].get())
        while not terminal:
            if read_task is None:
                read_task = asyncio.create_task(process.stdout.readline())
            waiting: set[asyncio.Task[Any]] = (
                {read_task} if cancel_sent else {read_task, cancel_task}
            )
            if not cancel_sent:
                waiting.add(answer_task)
            timeout: float | None = None
            if cancel_sent:
                assert cancel_deadline is not None
                timeout = cancel_deadline - asyncio.get_running_loop().time()
            if timeout is not None and timeout <= 0:
                ready = set()
            else:
                ready, _ = await asyncio.wait(
                    waiting,
                    return_when=asyncio.FIRST_COMPLETED,
                    timeout=timeout,
                )
            if not ready:
                # Older/broken binaries may not implement live cancellation.
                # Terminate the owned process group before releasing the run lock.
                await _stop_process(process)
                payload = persist(event("done", result="cancelled"))
                terminal = True
                finish(payload)
                yield payload
                break
            if cancel_task in ready and not cancel_sent:
                try:
                    await send({"type": "session.cancel"})
                except (BrokenPipeError, ConnectionResetError):
                    pass
                cancel_sent = True
                cancel_deadline = asyncio.get_running_loop().time() + _CANCEL_TIMEOUT_SECONDS
                yield persist(event("state", status="cancelling"))
            if answer_task in ready and not cancel_sent:
                await send(answer_task.result())
                answer_task = asyncio.create_task(_answers[session_id].get())
            if read_task not in ready:
                continue
            raw = read_task.result()
            read_task = None
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            payload = parse_cli_event(line)
            kind = payload["type"]
            if kind == "question":
                _questions[session_id] = payload
            elif kind == "delta":
                assistant_content += str(payload.get("content", ""))
            elif kind == "artifact" and payload.get("path"):
                manifest = session_dir / "artifacts" / "manifest.json"
                existing = json.loads(manifest.read_text()) if manifest.exists() else []
                existing.append(payload)
                write_json(manifest, existing)
            elif kind == "error":
                failed = True
                # An error is terminal even for older servers that omit done.
                terminal = True
                finish(payload)
            elif kind == "done":
                result = payload.get("result")
                if result not in ("completed", "cancelled"):
                    failed = True
                    payload = event("error", message=f"Agent run ended: {result or 'unknown'}")
                terminal = True
                finish(payload)
            yield persist(payload)
        if not terminal:
            failed = True
            payload = persist(
                event(
                    "error",
                    message="ACP stream ended without a terminal result."
                    + (" " + "\n".join(stderr_lines) if stderr_lines else ""),
                )
            )
            finish(payload)
            terminal = True
            yield payload
    except Exception as error:
        failed = True
        terminal = True
        payload = persist(event("error", message=str(error)))
        finish(payload)
        yield payload
    finally:
        # Closing a generator (navigation/disconnection) also cancels its agent.
        try:
            if process is not None:
                if process.stdin is not None and process.returncode is None:
                    try:
                        process.stdin.write(
                            b'{"type":"session.cancel"}\n'
                            if not terminal
                            else b'{"type":"session.close"}\n'
                        )
                        await process.stdin.drain()
                        process.stdin.close()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                await _stop_process(process)
            if not terminal:
                payload = persist(event("done", result="cancelled"))
                finish(payload)
        finally:
            for task in (read_task, cancel_task, answer_task, stderr_task):
                if task is not None:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            _active_runs.pop(session_id, None)
            _answers.pop(session_id, None)
            _questions.pop(session_id, None)


def parse_cli_event(line: str) -> dict[str, Any]:
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return event("delta", content=line)

    if "type" not in payload:
        payload["type"] = "delta"
    return cast(dict[str, Any], payload)


def build_arg_parser(
    name: str, description: str, include_cwd: bool = False
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=name, description=description)
    parser.add_argument("prompt", help="Task or prompt text")
    parser.add_argument("--session-id", dest="session_id")
    if include_cwd:
        parser.add_argument("--cwd", dest="cwd")
    return parser
