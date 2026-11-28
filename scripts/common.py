from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
from collections.abc import AsyncGenerator, AsyncIterator, Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

from models import (
    FS_AGENT_BACKEND_ALFRED,
    FS_AGENT_BACKEND_AUTO,
    FsAgentBackend,
)

DEFAULT_RUNTIME_ROOT = ".alfred-runtime"
SHARED_HISTORY_ACP_VERSION = "4"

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


def get_runtime_root() -> Path:
    configured = os.getenv("ALFRED_RUNTIME_ROOT", DEFAULT_RUNTIME_ROOT)
    root = Path(configured)
    if not root.is_absolute():
        root = get_repo_root() / root
    with _directory_fd(root, create=True):
        pass
    return root


def get_sessions_root() -> Path:
    root = get_runtime_root() / "sessions"
    with _directory_fd(root, create=True):
        pass
    return root


def get_model_sessions_root() -> Path:
    configured = os.getenv("ALFRED_SESSIONS_ROOT")
    if configured:
        return Path(configured).absolute()
    return Path.home() / ".config" / "alfred" / "sessions"


def timestamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def ensure_session(session_id: str | None = None) -> tuple[str, Path]:
    if session_id is None:
        runtime_root = get_sessions_root()
        model_root = get_model_sessions_root()
        with _directory_fd(model_root, create=True):
            pass
        while True:
            candidate = f"{timestamp()}-{uuid4().hex}"
            if any(
                os.path.lexists(path)
                for path in (
                    runtime_root / candidate,
                    model_root / f"{candidate}.jsonl",
                    model_root / f"{candidate}.meta.json",
                    model_root / f"{candidate}.events.ndjson",
                    model_root / f"{candidate}.commit.json",
                    model_root / f"{candidate}.context.json",
                )
            ):
                continue
            try:
                with _directory_fd(model_root) as directory:
                    os.close(
                        _regular_fd(
                            directory, f"{candidate}.reserved", os.O_WRONLY | os.O_CREAT | os.O_EXCL
                        )
                    )
            except FileExistsError:
                continue
            session_id = candidate
            break
    if (
        not session_id
        or len(session_id) > 128
        or not all(char.isascii() and (char.isalnum() or char in "-_") for char in session_id)
    ):
        raise ValueError("Invalid session identity")
    session_dir = get_sessions_root() / session_id
    with _directory_fd(session_dir / "artifacts", create=True):
        pass
    return session_id, session_dir


def is_legacy_session(session_id: str) -> bool:
    directory = get_sessions_root() / session_id
    if not any(
        (directory / name).is_file()
        for name in ("request.json", "messages.ndjson", "events.ndjson")
    ):
        return False
    model_root = get_model_sessions_root()
    if (model_root / f"{session_id}.reserved").is_file() or os.path.lexists(
        model_root / f"{session_id}.commit.json"
    ):
        return False
    try:
        metadata = json.loads(read_history_text(model_root / f"{session_id}.meta.json"))
        if isinstance(metadata, dict) and metadata.get("shared") is True:
            return False
    except (FileNotFoundError, ValueError):
        pass
    transcript = model_root / f"{session_id}.jsonl"
    try:
        return transcript.stat().st_size == 0
    except FileNotFoundError:
        return True


LEGACY_READ_ONLY = (
    "Legacy Gradio conversation is read-only because its model context is unavailable. "
    "Start a new conversation."
)


@contextmanager
def _directory_fd(path: Path, *, create: bool = False) -> Generator[int]:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor or ".", flags)
    try:
        for part in path.parts[1:] if path.anchor else path.parts:
            if part == "..":
                raise ValueError("Parent traversal is invalid in history paths")
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _regular_fd(directory: int, name: str, flags: int) -> int:
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ValueError("History entry must be a regular file with one link")
    except BaseException:
        os.close(fd)
        raise
    return fd


def list_history_names(path: Path) -> list[str]:
    with _directory_fd(path) as directory:
        return os.listdir(directory)


def read_history_bytes(path: Path) -> bytes:
    with _directory_fd(path.parent) as directory:
        with os.fdopen(_regular_fd(directory, path.name, os.O_RDONLY), "rb") as handle:
            return handle.read()


def read_history_text(path: Path) -> str:
    return read_history_bytes(path).decode("utf-8")


def write_json(path: Path, payload: Any) -> None:
    with _directory_fd(path.parent, create=True) as directory:
        temporary = f".{uuid4().hex}.tmp"
        fd = _regular_fd(directory, temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
            os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass


def append_jsonl(path: Path, payload: Any) -> None:
    with _directory_fd(path.parent) as directory:
        fd = _regular_fd(directory, path.name, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload) + "\n")


def get_messages_path(session_dir: Path) -> Path:
    return session_dir / "messages.ndjson"


def append_message(
    session_dir: Path,
    role: str,
    content: str,
    status: str | None = None,
    image_ref: str | None = None,
) -> None:
    msg: dict[str, Any] = {
        "role": role,
        "content": content,
    }
    if status:
        msg["status"] = status
    if image_ref:
        msg["image_ref"] = image_ref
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
    try:
        completed = subprocess.run(
            [str(binary), group, *arguments],
            capture_output=True,
            text=True,
            timeout=10,
            env={
                **os.environ,
                "ALFRED_RUNTIME_ROOT": str(get_runtime_root()),
                "ALFRED_SESSIONS_ROOT": str(get_model_sessions_root()),
            },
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

    meta_payload = event(
        "meta",
        session_id=session_dir.name,
        command=shlex.join(command),
        cwd=cwd or str(get_repo_root()),
        **(meta_extra or {}),
    )
    yield meta_payload

    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd or str(get_repo_root()),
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
                    existing = json.loads(read_history_text(artifact_path))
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


async def relay_acp_subprocess(
    command: list[str],
    *,
    session_dir: Path,
    request_payload: dict[str, Any],
    cwd: str | None = None,
    require_shared_history: bool = False,
    selected_revision: str | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Keep ACP stdin open for Stop and require a terminal event on every turn."""
    session_id = session_dir.name
    if session_id in _active_runs:
        yield event("error", session_id=session_id, message="This conversation is still running.")
        return
    try:
        with _directory_fd(session_dir) as directory:
            relay_lock = _regular_fd(directory, ".relay.lock", os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(relay_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(relay_lock)
            raise
    except (OSError, ValueError) as error:
        yield event(
            "error", session_id=session_id, message=f"Cannot acquire conversation relay: {error}"
        )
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
    stderr_lines: list[str] = []
    accepted = False
    turn_id = uuid4().hex
    turn_events: list[dict[str, Any]] = []

    def persist(payload: dict[str, Any]) -> dict[str, Any]:
        payload.setdefault("session_id", session_id)
        if accepted:
            turn_events.append(payload.copy())
            append_jsonl(events_path, payload)
        return payload

    def finish(payload: dict[str, Any]) -> None:
        if not accepted:
            return
        payload.setdefault("session_id", session_id)
        events = [*turn_events]
        if not events or events[-1] != payload:
            events.append(payload)
        write_json(
            session_dir / "turns" / f"{turn_id}.json",
            {"request": request_payload, "result": payload, "events": events},
        )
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
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(get_repo_root()),
            env={
                **os.environ,
                "ALFRED_RUNTIME_ROOT": str(session_dir.parent.parent.absolute()),
                "ALFRED_SESSIONS_ROOT": str(get_model_sessions_root()),
            },
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=os.name == "posix",
            limit=16 * 1024 * 1024,
        )
        assert process.stdin is not None and process.stdout is not None
        assert process.stderr is not None

        async def collect_stderr() -> None:
            assert process is not None and process.stderr is not None
            async for raw in process.stderr:
                stderr_lines.append(raw.decode("utf-8", errors="replace").rstrip())
                del stderr_lines[:-100]

        async def send(payload: dict[str, Any]) -> None:
            assert process is not None and process.stdin is not None
            process.stdin.write((json.dumps(payload) + "\n").encode())
            await process.stdin.drain()

        stderr_task = asyncio.create_task(collect_stderr())
        await send(
            {
                "type": "session.start",
                "session_id": session_id,
                "cwd": str(Path(cwd).resolve()) if cwd else None,
                "workspace_id": request_payload.get("workspace_id", "general"),
            }
        )
        prompt_message = {"type": "prompt.send", "prompt": prompt}
        if request_payload.get("images"):
            prompt_message["images"] = request_payload["images"]
        resolved_cwd = None
        handshake = None
        prompt_sent = not require_shared_history
        if prompt_sent:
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
            ready, _ = await asyncio.wait(
                waiting,
                return_when=asyncio.FIRST_COMPLETED,
                timeout=10 if cancel_sent else None,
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
                await send({"type": "session.cancel"})
                cancel_sent = True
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
            if not prompt_sent and kind not in {"error", "state"}:
                if (
                    kind != "meta"
                    or payload.get("version") != SHARED_HISTORY_ACP_VERSION
                    or payload.get("session_id") != session_id
                    or not isinstance(payload.get("revision"), str)
                ):
                    payload = event(
                        "error", message="Rebuild the Alfred CLI for safe shared-history resume."
                    )
                    kind = "error"
                else:
                    resolved_cwd = payload.get("cwd")
                    handshake = payload
                    prompt_message["revision"] = (
                        payload["revision"] if selected_revision is None else selected_revision
                    )
                    yield persist(payload)
                    if cancelled.is_set():
                        terminal = True
                        yield persist(event("done", result="cancelled"))
                        break
                    await send(prompt_message)
                    prompt_sent = True
                    continue
            if not accepted and (
                kind == "turn_accepted"
                if require_shared_history
                else kind not in {"error", "state"}
            ):
                accepted = True
                native_turn_id = payload.get("turn_id")
                if isinstance(native_turn_id, str):
                    try:
                        turn_id = UUID(native_turn_id).hex
                    except ValueError:
                        pass
                resolved_cwd = resolved_cwd or payload.get("cwd")
                if resolved_cwd:
                    request_payload = {**request_payload, "cwd": resolved_cwd}
                write_json(session_dir / "request.json", request_payload)
                if prompt:
                    append_message(session_dir, "user", prompt)
                if handshake is not None:
                    persist(handshake)
            if (
                require_shared_history
                and not accepted
                and kind not in {"meta", "error", "state"}
                and not (kind == "done" and payload.get("result") == "cancelled")
            ):
                payload = event(
                    "error", message="ACP ended or produced output before accepting the turn."
                )
                kind = "error"
            if kind == "question":
                _questions[session_id] = payload
            elif kind == "delta":
                assistant_content += str(payload.get("content", ""))
            elif kind == "artifact" and payload.get("path"):
                manifest = session_dir / "artifacts" / "manifest.json"
                existing = json.loads(read_history_text(manifest)) if manifest.exists() else []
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
            os.close(relay_lock)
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
