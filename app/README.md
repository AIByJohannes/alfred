# Alfred Workbench

Gradio workbench for the local Alfred app.

## Development

```bash
just run
# Core workbench without the CUDA environment:
# uv run --locked python app/app.py
```

The Gradio app imports and calls Python wrappers directly; no API proxy is needed for the UI.

## Architecture

The launch entry point is [app.py](app.py). [server.py](server.py) owns launch configuration,
theme, and stylesheet loading. [navigation.py](navigation.py) and `navigation.js` serve the
`/settings` route inside the authenticated workbench.

UI layout and event wiring are separated: [workbench_view.py](workbench_view.py) builds the
chat/sidebar component tree, [settings.py](settings.py) builds the Settings page at `/settings`,
[workbench_handlers.py](workbench_handlers.py) provides stateless UI callbacks,
[workbench_events.py](workbench_events.py) binds settings/clarification/conversation events, and
[workbench.py](workbench.py) wires submission/state sync into `demo`.

Submission and conversation logic are split by concern:
- [submission_prep.py](submission_prep.py) stages attachments and builds prompt payloads;
  [submission_state.py](submission_state.py) reduces ACP events into Gradio updates;
  [submission.py](submission.py) orchestrates async streaming and voice input.
- [workspaces.py](workspaces.py) owns workspace persistence and CLI sync; [drafts.py](drafts.py)
  manages per-chat composer drafts; [session_catalog.py](session_catalog.py) discovers, filters,
  sorts, and exports sessions; [conversations.py](conversations.py) coordinates Gradio
  conversation state transitions.
- [transcript_events.py](transcript_events.py), [transcript_backend.py](transcript_backend.py),
  and [transcript_replay.py](transcript_replay.py) (re-exported via [transcript.py](transcript.py))
  render live ACP deltas, backend JSONL history, and reconciled local replays.
- [attachments.py](attachments.py) handles uploaded files and audio before submission;
  [presentation.py](presentation.py) renders the workbench's status and artifacts.

## Configuration

- Gradio binds to `127.0.0.1:8501` by default when launched via `python app/app.py` (`just serve`).
- Set `ALFRED_WEB_HOST=0.0.0.0` (or `GRADIO_SERVER_NAME`) and `ALFRED_WEB_PORT` (or `GRADIO_SERVER_PORT`) to expose the workbench on your local network.
- Set `ALFRED_WEB_AUTH=user:password` (comma-separated for multiple users) to enable Gradio's built-in login gate.
- Set `ALFRED_WEB_SSL_CERTFILE` and `ALFRED_WEB_SSL_KEYFILE` (plus `ALFRED_WEB_SSL_VERIFY=false` for local self-signed certs) to serve over HTTPS so mobile browsers allow inline microphone recording on LAN.
- Use `just serve` for LAN access. Keep the Gradio reload server local. Without credentials or an explicit `ALFRED_WEB_REQUIRE_AUTH_ON_LAN` choice, a LAN request falls back to loopback. Set the flag to `true` to fail startup without credentials or explicitly select `false` for warning-only access on a trusted LAN. All clients share the web workspace, conversations and provider budget. Use HTTPS.
- LAN access requires bubblewrap and `ALFRED_WEB_SANDBOX=auto` or `true`. Rebuild the Rust CLI before restarting. The web wrapper supplies the provider key in a private stdin frame. Old binaries cannot use it. There is no unisolated fallback.
- Use an existing working directory under `ALFRED_SANDBOX_ROOT` (default `~/.alfred/sandbox`). Use a dedicated private directory separate from application files and runtime data. Uploads are restricted to a per-process Gradio cache. Web history uses `~/.alfred/web-state` and the runtime root's `web` directory, separate from local CLI history. Host config and custom prompts are not mounted.
- Network access is shared by default, including LAN and loopback. `ALFRED_SANDBOX_UNSHARE_NET=true` also blocks direct inference. An allowlisted egress proxy and systemd hardening remain operator decisions. Treat users as trusted until network isolation is in place.
- Uses a customized `gr.themes.Base()` dark theme (local `Inter` / `JetBrains Mono` stack, rounded surfaces, no external fonts) plus the styles in [styles/](styles/), with `pwa=True` enabled for phone home-screen installation.
- Alfred is dark-first: the app sets the documented `?__theme=dark` parameter on
  first load. Removing that parameter (`head` in [server.py](server.py)) falls back to the
  system light/dark preference.
- Run with live reload: `gradio app/app.py --watch-dirs app`.

## Layout model

The workbench is a single-viewport, chat-first shell:

- One collapsible `gr.Sidebar` holds New Chat, workspace selection, session
  history, and a button that opens the **Settings** page at `/settings`.
- The main column owns the remaining height. Only the transcript scrolls; the
  composer is always visible, including on short windows.
- Voice input lives in the composer in normal layout flow.
- Attachments and submission use the native `gr.MultimodalTextbox`.
- Run state appears in a compact status line above the composer and stays hidden
  while idle.

## Styling rules

- Style Alfred-owned `elem_id` / `elem_classes` and use Gradio theme variables
  where possible.
- Do not target internal message markup (`.message-row`, `.user`, `.bot`,
  `[data-testid=...]`, deep `.wrap` / `.form` chains).
- No external fonts, CDNs, or analytics requests.
- Keep the chat stylesheet free of fixed-width floating controls.

## Tests

`just test` covers session/workspace behaviour, HTML escaping, status states,
draft-preserving transcription, and the layout invariants (voice controls in
flow, no external fonts). Browser-level checks are manual: verify empty,
restored, streaming, and error states at roughly 1440×900, 1280×720, 1024×600,
and a narrow viewport.

## Historical design notes

[`docs/gradio-web-interface-design.md`](../docs/gradio-web-interface-design.md)
records the original UX proposal.
