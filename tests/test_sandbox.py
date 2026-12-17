"""Tests for LAN sandboxing, path confinement, and bubblewrap isolation."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest


def test_sandbox_auto_enables_on_non_loopback_and_disables_on_loopback(tmp_path, monkeypatch):
    from scripts.sandbox import get_sandbox_config

    monkeypatch.setenv("ALFRED_HOME", str(tmp_path / "alfred-home"))
    monkeypatch.delenv("ALFRED_SANDBOX_ROOT", raising=False)
    monkeypatch.delenv("ALFRED_WEB_SANDBOX", raising=False)

    for host in ("127.0.0.1", "localhost", "::1"):
        monkeypatch.setenv("ALFRED_WEB_HOST", host)
        cfg = get_sandbox_config()
        assert cfg.enabled is False

    for host in ("0.0.0.0", "192.168.1.42"):
        monkeypatch.setenv("ALFRED_WEB_HOST", host)
        cfg = get_sandbox_config()
        assert cfg.enabled is True
        assert cfg.root == tmp_path / "alfred-home" / "sandbox"

    monkeypatch.setenv("ALFRED_WEB_HOST", "127.0.0.1")
    monkeypatch.setenv("ALFRED_WEB_SANDBOX", "true")
    assert get_sandbox_config().enabled is True

    monkeypatch.setenv("ALFRED_WEB_HOST", "0.0.0.0")
    monkeypatch.setenv("ALFRED_WEB_SANDBOX", "false")
    assert get_sandbox_config().enabled is False

    monkeypatch.setenv("ALFRED_WEB_SANDBOX", "maybe")
    with pytest.raises(ValueError, match="ALFRED_WEB_SANDBOX"):
        get_sandbox_config()


def test_resolve_sandbox_cwd_confines_paths_and_blocks_symlink_escapes(tmp_path):
    from scripts.sandbox import SandboxConfig, resolve_sandbox_cwd

    sandbox_root = tmp_path / "sandbox"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    cfg = SandboxConfig(enabled=True, root=sandbox_root)

    default_cwd = resolve_sandbox_cwd(None, cfg)
    assert default_cwd == sandbox_root.resolve()
    assert default_cwd.is_dir()

    sub = sandbox_root / "project"
    sub.mkdir()
    assert resolve_sandbox_cwd("project", cfg) == sub.resolve()
    assert resolve_sandbox_cwd(str(sub), cfg) == sub.resolve()

    escape_link = sandbox_root / "escape"
    escape_link.symlink_to(outside_dir)

    for bad_cwd in (
        "/etc",
        str(outside_dir),
        "../outside",
        str(sandbox_root / ".." / "outside"),
        str(escape_link),
        "escape",
    ):
        with pytest.raises(PermissionError, match="sandbox"):
            resolve_sandbox_cwd(bad_cwd, cfg)


def test_sandbox_blocks_forged_attachment_paths_outside_gradio_upload_and_sandbox(
    tmp_path, monkeypatch
):
    from app.attachments import file_to_image, stage_workspace_file

    sandbox_root = tmp_path / "sandbox"
    gradio_tmp = tmp_path / "gradio-uploads"
    gradio_tmp.mkdir()
    host_secret_dir = tmp_path / "host-secrets"
    host_secret_dir.mkdir()

    secret_txt = host_secret_dir / ".env"
    secret_txt.write_text("OPENROUTER_API_KEY=secret\n", encoding="utf-8")
    secret_png = host_secret_dir / "private.png"
    secret_png.write_bytes(b"\x89PNG\r\n\x1a\nsecret")

    # Symlink inside gradio upload dir pointing to host secret must also be rejected
    symlink_txt = gradio_tmp / "link.txt"
    symlink_txt.symlink_to(secret_txt)

    legit_txt = gradio_tmp / "upload.txt"
    legit_txt.write_text("hello sandbox", encoding="utf-8")
    legit_png = gradio_tmp / "upload.png"
    legit_png.write_bytes(b"\x89PNG\r\n\x1a\nok")

    monkeypatch.setenv("ALFRED_WEB_SANDBOX", "true")
    monkeypatch.setenv("ALFRED_SANDBOX_ROOT", str(sandbox_root))
    monkeypatch.setenv("GRADIO_TEMP_DIR", str(gradio_tmp))

    assert stage_workspace_file({"path": str(secret_txt)}, sandbox_root, "b1") is None
    assert stage_workspace_file({"path": str(symlink_txt)}, sandbox_root, "b1") is None
    assert file_to_image({"path": str(secret_png)}) is None

    staged = stage_workspace_file({"path": str(legit_txt)}, sandbox_root, "b1")
    assert staged is not None
    assert Path(staged["path"]).resolve().is_relative_to(sandbox_root.resolve())
    assert file_to_image({"path": str(legit_png)}) is not None


async def test_gradio_submission_rejects_cwd_outside_sandbox(tmp_path, monkeypatch):
    from app.submission import _handle_send_stream

    sandbox_root = tmp_path / "sandbox"
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("ALFRED_WEB_SANDBOX", "true")
    monkeypatch.setenv("ALFRED_SANDBOX_ROOT", str(sandbox_root))

    called = False

    async def fake_stream(*args, **kwargs):
        nonlocal called
        called = True
        yield {"type": "done", "result": "completed"}

    monkeypatch.setattr("app.submission.stream_filesystem_agent", fake_stream)

    outputs = [
        item
        async for item in _handle_send_stream(
            "Hello",
            [],
            None,
            "/etc",
            "auto",
            [],
            None,
            None,
            "general",
        )
    ]

    assert called is False
    assert outputs[-1][3] == "error"
    assert "sandbox" in outputs[-1][4].lower()


def test_launch_config_sandbox_paths_lan_auth_guard_and_security_headers(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.server import SandboxSecurityMiddleware, get_launch_config

    monkeypatch.setenv("ALFRED_HOME", str(tmp_path / "alfred-home"))
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("ALFRED_WEB_HOST", "0.0.0.0")
    monkeypatch.delenv("ALFRED_WEB_AUTH", raising=False)
    monkeypatch.delenv("ALFRED_WEB_SANDBOX", raising=False)
    monkeypatch.delenv("ALFRED_WEB_REQUIRE_AUTH_ON_LAN", raising=False)

    cfg = get_launch_config()
    assert cfg["sandbox_enabled"] is True
    assert cfg["server_name"] == "127.0.0.1"
    monkeypatch.setenv("ALFRED_WEB_REQUIRE_AUTH_ON_LAN", "false")
    assert get_launch_config()["server_name"] == "0.0.0.0"
    assert cfg["allowed_paths"] == []
    assert any(p.endswith(".env") for p in cfg["blocked_paths"])
    assert any(p.endswith("tls") for p in cfg["blocked_paths"])

    monkeypatch.setenv("ALFRED_WEB_REQUIRE_AUTH_ON_LAN", "true")
    with pytest.raises(ValueError, match="ALFRED_WEB_AUTH"):
        get_launch_config()

    monkeypatch.setenv("ALFRED_WEB_AUTH", "alice:secret")
    assert get_launch_config()["auth"] == [("alice", "secret")]

    web = FastAPI()
    web.add_middleware(SandboxSecurityMiddleware)

    @web.get("/ping")
    def ping():
        return {"ok": True}

    with TestClient(web) as client:
        resp = client.get("/ping")
        assert resp.status_code == 200
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["x-frame-options"] == "DENY"
        assert resp.headers["referrer-policy"] == "no-referrer"
        assert resp.headers["cross-origin-opener-policy"] == "same-origin"


def test_build_bwrap_command_fails_closed_when_bwrap_missing(tmp_path):
    from scripts.sandbox import SandboxConfig, build_bwrap_command

    fake_bin = tmp_path / "alfred"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    sandbox_root = tmp_path / "sandbox"
    cfg = SandboxConfig(enabled=True, root=sandbox_root)

    with pytest.raises(RuntimeError, match="bwrap"):
        build_bwrap_command(
            [str(fake_bin), "acp"],
            cwd=sandbox_root,
            config=cfg,
            alfred_home=tmp_path / "home",
            bwrap_bin="",
        )


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="bubblewrap (bwrap) not installed")
async def test_bwrap_acp_subprocess_cannot_escape_sandbox(tmp_path, monkeypatch):
    """Live Linux kernel namespace test: verify bwrap isolates FS, env, and PIDs."""
    from scripts.fs_agent import stream_filesystem_agent

    alfred_home = tmp_path / "alfred-home"
    alfred_home.mkdir()
    (alfred_home / ".env").write_text("ALFRED_WEB_AUTH=admin:topsecret\n", encoding="utf-8")
    (alfred_home / "tls").mkdir()
    (alfred_home / "tls" / "ceres.key").write_text("PRIVATE-KEY", encoding="utf-8")

    host_canary = tmp_path / "host-canary.txt"
    host_canary.write_text("HOST-SECRET", encoding="utf-8")
    sandbox_root = tmp_path / "sandbox"

    probe_cli = tmp_path / "probe-alfred"
    probe_cli.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "assert json.loads(sys.stdin.readline()) == 'or-test'\n"
        "for raw in sys.stdin:\n"
        "    msg = json.loads(raw)\n"
        "    if msg.get('type') == 'session.start':\n"
        "        print(json.dumps({'type': 'meta', 'session_id': msg['session_id'], "
        "'cwd': msg['cwd'], 'backend': 'alfred-cli', 'transport': 'acp', 'version': '1'}), "
        "flush=True)\n"
        "    elif msg.get('type') == 'prompt.send':\n"
        "        target_canary = Path(msg['prompt'])\n"
        "        cwd = Path.cwd()\n"
        "        (cwd / 'inside.txt').write_text('ok', encoding='utf-8')\n"
        "        ro_blocked = False\n"
        "        try:\n"
        "            Path('/usr/alfred-escape-test').write_text('nope')\n"
        "        except OSError:\n"
        "            ro_blocked = True\n"
        "        report = {\n"
        "            'canary_exists': target_canary.exists(),\n"
        "            'dotenv_exists': Path('/var/lib/alfred/.env').exists(),\n"
        "            'tls_exists': Path('/var/lib/alfred/tls').exists(),\n"
        "            'has_web_auth_env': 'ALFRED_WEB_AUTH' in os.environ,\n"
        "            'has_ssh_sock_env': 'SSH_AUTH_SOCK' in os.environ,\n"
        "            'has_openrouter_env': os.environ.get('OPENROUTER_API_KEY') == 'or-test',\n"
        "            'home': os.environ.get('HOME'),\n"
        "            'alfred_home': os.environ.get('ALFRED_HOME'),\n"
        "            'pid': os.getpid(),\n"
        "            'ro_blocked': ro_blocked,\n"
        "            'sessions_writable': os.access('/var/lib/alfred/sessions', os.W_OK),\n"
        "        }\n"
        "        print(json.dumps({'type': 'delta', 'content': json.dumps(report)}), flush=True)\n"
        "        print(json.dumps({'type': 'done', 'result': 'completed'}), flush=True)\n"
        "    elif msg.get('type') == 'session.close':\n"
        "        break\n",
        encoding="utf-8",
    )
    probe_cli.chmod(0o755)

    monkeypatch.setenv("ALFRED_HOME", str(alfred_home))
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.setenv("ALFRED_CLI_BIN", str(probe_cli))
    monkeypatch.setenv("ALFRED_WEB_SANDBOX", "true")
    monkeypatch.setenv("ALFRED_SANDBOX_ROOT", str(sandbox_root))
    monkeypatch.setenv("ALFRED_WEB_AUTH", "admin:topsecret")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/run/user/1000/ssh-agent")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test")

    events = [
        item
        async for item in stream_filesystem_agent(
            str(host_canary),
            session_id="sandbox-probe-1",
        )
    ]

    deltas = [str(e["content"]) for e in events if e.get("type") == "delta"]
    assert deltas, f"Unexpected events: {events}"
    report = json.loads("".join(deltas))

    assert report["canary_exists"] is False
    assert report["dotenv_exists"] is False
    assert report["tls_exists"] is False
    assert report["has_web_auth_env"] is False
    assert report["has_ssh_sock_env"] is False
    assert report["has_openrouter_env"] is False
    from scripts.common import get_sessions_root

    request = get_sessions_root() / "sandbox-probe-1" / "request.json"
    assert "or-test" not in request.read_text()
    assert report["home"] == "/sandbox"
    assert report["alfred_home"] == "/var/lib/alfred"
    assert report["pid"] <= 5
    assert report["ro_blocked"] is True
    assert report["sessions_writable"] is True
    assert (sandbox_root / "inside.txt").read_text(encoding="utf-8") == "ok"


def test_sandbox_rejects_redirected_mounts_and_omits_host_state(tmp_path):
    from scripts.sandbox import SandboxConfig, build_bwrap_command

    home = tmp_path / "home"
    root = tmp_path / "workspace"
    cfg = SandboxConfig(True, root)

    def build():
        return build_bwrap_command(
            ["/usr/bin/true", "session", "list"],
            cwd=root,
            config=cfg,
            alfred_home=home,
            bwrap_bin="bwrap",
            source_env={"OPENROUTER_API_KEY": "marker"},
        )

    args, env = build()
    assert "marker" not in args and "OPENROUTER_API_KEY" not in env
    assert str(home / "config.toml") not in args
    assert str(home / "sessions") not in args
    assert str(home / "web-state" / "sessions") in args
    root.rmdir()
    root.symlink_to(home)
    with pytest.raises(PermissionError):
        build()


def test_staging_rejects_redirects_and_forged_drafts(tmp_path, monkeypatch):
    from app.attachments import file_to_image, stage_workspace_file
    from app.drafts import normalize_draft

    root = tmp_path / "workspace"
    root.mkdir()
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    monkeypatch.setenv("ALFRED_WEB_SANDBOX", "true")
    monkeypatch.setenv("ALFRED_SANDBOX_ROOT", str(root))
    monkeypatch.setenv("GRADIO_TEMP_DIR", str(uploads))
    file = uploads / "sample.txt"
    file.write_text("test")
    (root / "alfred-attachments").symlink_to(tmp_path)
    assert stage_workspace_file(file, root, "batch") is None
    assert not (tmp_path / "batch").exists()
    assert stage_workspace_file(file, root, "../outside") is None
    forged = root / "fake.png"
    forged.write_bytes(b"fake")
    assert file_to_image(forged) is None
    assert normalize_draft({"files": [{"path": str(forged)}]})["files"] == []


def test_lan_cannot_disable_isolation(monkeypatch):
    from app.server import get_launch_config

    monkeypatch.setenv("ALFRED_WEB_HOST", "0.0.0.0")
    monkeypatch.setenv("ALFRED_WEB_SANDBOX", "off")
    with pytest.raises(ValueError, match="SANDBOX"):
        get_launch_config()


@pytest.mark.skipif(
    not shutil.which("bwrap") or not Path("cli/target/debug/alfred").is_file(),
    reason="Requires bubblewrap and native debug CLI",
)
def test_web_workspace_rename_survives_cached_membership(tmp_path, monkeypatch):
    from app.workspaces import create_workspace, read_workspaces, rename_workspace

    monkeypatch.setenv("ALFRED_WEB_SANDBOX", "true")
    monkeypatch.setenv("ALFRED_CLI_BIN", str(Path("cli/target/debug/alfred").absolute()))
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(tmp_path / "runtime"))
    workspace = create_workspace("Original")["value"]
    rename_workspace(workspace, "Renamed")
    assert read_workspaces()[workspace]["name"] == "Renamed"
    assert not (tmp_path / "model-sessions").exists()


def test_workspace_cannot_expose_host_runtime(tmp_path, monkeypatch):
    from scripts.sandbox import SandboxConfig, resolve_sandbox_cwd

    runtime = tmp_path / "store" / "runtime"
    monkeypatch.setenv("ALFRED_RUNTIME_ROOT", str(runtime))
    for root in (runtime, runtime.parent, runtime / "sessions"):
        with pytest.raises(PermissionError, match="separate"):
            resolve_sandbox_cwd(None, SandboxConfig(True, root))
    assert not runtime.exists()
