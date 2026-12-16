"""LAN sandboxing policy, path confinement, and bubblewrap isolation for Alfred."""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from scripts.common import get_alfred_home, get_default_cwd, get_runtime_root

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
SANDBOX_CONTAINER_HOME = "/sandbox"
SANDBOX_CONTAINER_ALFRED_HOME = "/var/lib/alfred"
SANDBOX_CONTAINER_BINARY = "/opt/alfred/bin/alfred"

_ALLOWED_ENV_KEYS = (
    "TERM",
    "LANG",
    "LC_ALL",
    "OPENROUTER_API_KEY",
    "OPENROUTER_MODEL",
    "OPENROUTER_FALLBACK_MODELS",
    "OPENROUTER_BASE_URL",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)
_SYSTEM_ROOT_ENTRIES = ("/bin", "/sbin", "/lib", "/lib64")
_ETC_RO_BIND_PATHS = (
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/nsswitch.conf",
    "/etc/ssl",
    "/etc/ca-certificates",
    "/etc/pki",
    "/etc/localtime",
)


@dataclass(frozen=True)
class SandboxConfig:
    enabled: bool
    root: Path
    unshare_net: bool = False
    allow_unisolated: bool = False


def get_web_host() -> str:
    raw = os.getenv("ALFRED_WEB_HOST") or os.getenv("GRADIO_SERVER_NAME") or "127.0.0.1"
    return raw.strip() or "127.0.0.1"


def is_loopback_host(host: str) -> bool:
    return host.strip().lower() in LOOPBACK_HOSTS


def _parse_bool_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean (true/false), got {raw!r}")


def _parse_sandbox_enabled() -> bool:
    raw = (os.getenv("ALFRED_WEB_SANDBOX") or "auto").strip().lower()
    if raw in {"", "auto"}:
        return not is_loopback_host(get_web_host())
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"ALFRED_WEB_SANDBOX must be auto, true, or false, got {raw!r}")


def get_sandbox_root() -> Path:
    configured = (os.getenv("ALFRED_SANDBOX_ROOT") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return get_alfred_home() / "sandbox"


def get_sandbox_config() -> SandboxConfig:
    return SandboxConfig(
        enabled=_parse_sandbox_enabled(),
        root=get_sandbox_root(),
        unshare_net=_parse_bool_flag("ALFRED_SANDBOX_UNSHARE_NET", default=False),
        allow_unisolated=_parse_bool_flag("ALFRED_SANDBOX_ALLOW_UNISOLATED", default=False),
    )


def ensure_sandbox_root(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(root, 0o700)
    return root.resolve()


def resolve_sandbox_cwd(raw_cwd: str | None, config: SandboxConfig | None = None) -> Path:
    """Resolve the agent working directory, confining it to the sandbox root when enabled."""
    cfg = config or get_sandbox_config()
    stripped = (raw_cwd or "").strip()
    if not cfg.enabled:
        return Path(stripped).expanduser() if stripped else get_default_cwd()

    root = ensure_sandbox_root(cfg.root)
    if not stripped:
        return root

    candidate = Path(stripped).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(root):
        raise PermissionError(f"Working directory must stay inside the Alfred sandbox ({root}).")
    if resolved.exists() and not resolved.is_dir():
        raise PermissionError("Working directory must be a directory inside the Alfred sandbox.")
    return resolved


def get_allowed_attachment_roots(config: SandboxConfig | None = None) -> list[Path]:
    cfg = config or get_sandbox_config()
    gradio_temp = (os.getenv("GRADIO_TEMP_DIR") or "").strip()
    upload_root = (
        Path(gradio_temp).expanduser() if gradio_temp else Path(tempfile.gettempdir()) / "gradio"
    )
    return [upload_root.resolve(strict=False), ensure_sandbox_root(cfg.root)]


def is_allowed_attachment_source(path: Path, config: SandboxConfig | None = None) -> bool:
    """Block arbitrary host file reads when the LAN sandbox is enabled."""
    cfg = config or get_sandbox_config()
    if not cfg.enabled:
        return True
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return False
    return any(resolved.is_relative_to(root) for root in get_allowed_attachment_roots(cfg))


def build_sandbox_env(source_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a minimal allowlisted environment for sandboxed agent subprocesses."""
    env_src = os.environ if source_env is None else source_env
    result = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": SANDBOX_CONTAINER_HOME,
        "TMPDIR": "/tmp",
        "ALFRED_HOME": SANDBOX_CONTAINER_ALFRED_HOME,
    }
    for key in _ALLOWED_ENV_KEYS:
        value = env_src.get(key)
        if value:
            result[key] = value
    return result


def _append_system_mounts(args: list[str]) -> None:
    args.extend(["--ro-bind", "/usr", "/usr"])
    for entry in _SYSTEM_ROOT_ENTRIES:
        path = Path(entry)
        if path.is_symlink():
            args.extend(["--symlink", os.readlink(path), entry])
        elif path.is_dir():
            args.extend(["--ro-bind", entry, entry])
    for etc_path in _ETC_RO_BIND_PATHS:
        args.extend(["--ro-bind-try", etc_path, etc_path])


def _append_alfred_state_mounts(args: list[str], alfred_home: Path) -> None:
    sessions_dir = alfred_home / "sessions"
    memory_dir = alfred_home / "workspace-memory"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    memory_dir.mkdir(parents=True, exist_ok=True)
    args.extend(
        [
            "--dir",
            SANDBOX_CONTAINER_ALFRED_HOME,
            "--bind",
            str(sessions_dir.resolve()),
            f"{SANDBOX_CONTAINER_ALFRED_HOME}/sessions",
            "--bind",
            str(memory_dir.resolve()),
            f"{SANDBOX_CONTAINER_ALFRED_HOME}/workspace-memory",
            "--ro-bind-try",
            str((alfred_home / "prompts").resolve(strict=False)),
            f"{SANDBOX_CONTAINER_ALFRED_HOME}/prompts",
            "--ro-bind-try",
            str((alfred_home / "config.toml").resolve(strict=False)),
            f"{SANDBOX_CONTAINER_ALFRED_HOME}/config.toml",
        ]
    )


def build_bwrap_command(
    command: list[str],
    *,
    cwd: Path,
    config: SandboxConfig,
    alfred_home: Path | None = None,
    source_env: Mapping[str, str] | None = None,
    bwrap_bin: str | None = None,
) -> tuple[list[str], dict[str, str]]:
    """Wrap an ACP command in bubblewrap with mount, PID, IPC, and env isolation."""
    resolved_cwd = resolve_sandbox_cwd(str(cwd), config)
    sandbox_root = ensure_sandbox_root(config.root)
    sandbox_env = build_sandbox_env(source_env)

    resolved_bwrap = bwrap_bin if bwrap_bin is not None else shutil.which("bwrap")
    if not resolved_bwrap:
        if config.allow_unisolated:
            return list(command), sandbox_env
        raise RuntimeError(
            "LAN sandbox is enabled, but `bwrap` (bubblewrap) was not found on PATH."
        )

    binary_path = Path(command[0]).resolve()
    args: list[str] = [
        resolved_bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--hostname",
        "alfred-sandbox",
        "--cap-drop",
        "ALL",
        "--clearenv",
    ]
    if config.unshare_net:
        args.append("--unshare-net")
    for key, value in sandbox_env.items():
        args.extend(["--setenv", key, value])

    _append_system_mounts(args)
    args.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"])
    args.extend(["--dir", SANDBOX_CONTAINER_HOME])
    _append_alfred_state_mounts(args, alfred_home or get_alfred_home())
    args.extend(["--ro-bind", str(binary_path), SANDBOX_CONTAINER_BINARY])
    args.extend(["--bind", str(sandbox_root), str(sandbox_root)])
    args.extend(["--chdir", str(resolved_cwd)])
    args.extend(["--", SANDBOX_CONTAINER_BINARY, *command[1:]])
    return args, sandbox_env


def get_gradio_path_policy(
    config: SandboxConfig | None = None,
) -> tuple[list[str] | None, list[str]]:
    """Return (allowed_paths, blocked_paths) for Gradio's file serving endpoints."""
    cfg = config or get_sandbox_config()
    home = Path.home()
    alfred_home = get_alfred_home()
    blocked_paths = [
        str(home / ".ssh"),
        str(home / ".gnupg"),
        str(home / ".config"),
        str(home / ".local"),
        str(alfred_home / ".env"),
        str(alfred_home / "tls"),
        "/etc",
        "/proc",
        "/sys",
        "/root",
    ]
    if not cfg.enabled:
        return None, blocked_paths
    allowed_paths = [str(ensure_sandbox_root(cfg.root)), str(get_runtime_root())]
    return allowed_paths, blocked_paths
