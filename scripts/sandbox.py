"""LAN sandboxing policy, path confinement, and bubblewrap isolation for Alfred."""

from __future__ import annotations

import os
import shutil
import tempfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from scripts.common import get_alfred_home, get_default_cwd, get_repo_root

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
SANDBOX_CONTAINER_HOME = "/sandbox"
SANDBOX_CONTAINER_ALFRED_HOME = "/var/lib/alfred"
SANDBOX_CONTAINER_BINARY = "/opt/alfred/bin/alfred"

_ALLOWED_ENV_KEYS = (
    "TERM",
    "LANG",
    "LC_ALL",
    "OPENROUTER_MODEL",
    "OPENROUTER_FALLBACK_MODELS",
)
_SYSTEM_ROOT_ENTRIES = ("/bin", "/sbin", "/lib", "/lib64")
_ETC_RO_BIND_PATHS = (
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/nsswitch.conf",
    "/etc/ssl/certs",
    "/etc/ca-certificates",
    "/etc/localtime",
)


@dataclass(frozen=True)
class SandboxConfig:
    enabled: bool
    root: Path
    unshare_net: bool = False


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
    )


def ensure_sandbox_root(root: Path) -> Path:
    root = root.absolute()
    if root.resolve() != root or root in (
        Path("/"),
        Path.home(),
        get_alfred_home().absolute(),
        Path(tempfile.gettempdir()),
    ):
        raise PermissionError("Unsafe sandbox directory")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o022:
        raise PermissionError("Sandbox directory must be owned and writable only by this user")
    return root


def workspace_root(config: SandboxConfig) -> Path:
    root = config.root.absolute()
    home = get_alfred_home().absolute()
    runtime = Path(os.getenv("ALFRED_RUNTIME_ROOT") or home / "runtime").expanduser()
    if not runtime.is_absolute():
        runtime = get_repo_root() / runtime
    protected = (runtime, home / "web-state", home / "sessions", home / "tls", get_repo_root())
    if home.is_relative_to(root) or any(
        root.is_relative_to(path) or path.is_relative_to(root) for path in protected
    ):
        raise PermissionError("Keep the sandbox separate from application and runtime files.")
    return ensure_sandbox_root(root)


def resolve_sandbox_cwd(raw_cwd: str | None, config: SandboxConfig | None = None) -> Path:
    """Resolve the agent working directory, confining it to the sandbox root when enabled."""
    cfg = config or get_sandbox_config()
    stripped = (raw_cwd or "").strip()
    if not cfg.enabled:
        return Path(stripped).expanduser() if stripped else get_default_cwd()

    root = workspace_root(cfg)
    if not stripped:
        return root

    candidate = Path(stripped)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, ValueError, RuntimeError) as error:
        raise PermissionError("Choose an existing directory inside the sandbox.") from error
    if not resolved.is_relative_to(root):
        raise PermissionError(f"Working directory must stay inside the Alfred sandbox ({root}).")
    if not resolved.is_dir():
        raise PermissionError("Working directory must be a directory inside the Alfred sandbox.")
    return resolved


def upload_root() -> Path:
    return Path(os.getenv("GRADIO_TEMP_DIR") or Path(tempfile.gettempdir()) / "gradio").absolute()


def is_allowed_attachment_source(path: Path, config: SandboxConfig | None = None) -> bool:
    if not (config or get_sandbox_config()).enabled:
        return True
    root = upload_root()
    try:
        return (
            path.is_relative_to(root)
            and ".." not in path.parts
            and path.resolve(strict=True) == path
            and path.is_file()
            and path.stat().st_nlink == 1
        )
    except (OSError, ValueError, RuntimeError):
        return False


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
    state = ensure_sandbox_root(alfred_home / "web-state")
    args.extend(["--dir", SANDBOX_CONTAINER_ALFRED_HOME])
    for name in ("sessions", "workspace-memory"):
        directory = ensure_sandbox_root(state / name)
        args.extend(["--bind", str(directory), f"{SANDBOX_CONTAINER_ALFRED_HOME}/{name}"])


def provider_key() -> str:
    if key := os.getenv("OPENROUTER_API_KEY", "").strip():
        return key
    try:
        with (get_alfred_home() / "config.toml").open("rb") as stream:
            value: object = tomllib.load(stream).get("openrouter_api_key")
    except (OSError, ValueError):
        return ""
    return value.strip() if isinstance(value, str) else ""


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
    if command[1:2] == ["acp"]:
        sandbox_env["ALFRED_ACP_KEY_STDIN"] = "1"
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
    workspace_root(cfg)
    return [], blocked_paths
