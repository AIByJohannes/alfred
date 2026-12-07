# Android → main Alfred parity

Parent: [[alfred] Align architecture and features to Alfred Android.](https://ticktick.com/webapp/#p/61e00c6c8f0828657f6c9bd4/tasks/6a7b41721a3055ddd7c10e60)

Reviewed 2026-10-25. Android baseline: `AIByJohannes/alfred-android` commit
`5f3cb31c6f717205f92def0abf149a2bde7807e3`, especially its README and source inventory.
This is a desktop implementation against that baseline, not a claim of full parity.
Android device tests and paid model evaluations have not been run.

## Architecture decisions

- Keep Cersei as the execution engine. Both interfaces consume its exact model messages;
  Python must not reconstruct a fork by injecting a displayed transcript into the prompt.
- Keep existing backend transcripts in `~/.config/alfred/sessions/`; override with
  `ALFRED_SESSIONS_ROOT` for isolated instances or tests. Sidecar metadata records title,
  workspace ownership, fork provenance, and recoverable deletion. Raw TUI event files use
  `.events.ndjson`, never `.jsonl`, so they cannot be mistaken for conversations.
- Use the shared offline `alfred session ...` and `alfred workspace ...` commands for history
  and workspace operations. Existing `.alfred-runtime/` files remain UI/run artifacts.
- Import existing UI workspace membership once. Keep the old mixed `graph.db` untouched;
  new graphs are isolated under `~/.config/alfred/workspace-memory/<workspace-id>/graph.db`.
  Automatic reassignment of mixed historical facts would disclose context across workspaces.
- Lock a conversation for the duration of its agent run. Atomic sidecar replacement and a
  locked workspace catalog prevent partially published metadata. This uses Rust 1.89+ file locks.
- ACP reads controls concurrently. Cancellation holds the run until the worker yields.
  Python owns and cleans up the CLI process group, including on generator close.
- `ask_user` suspends the same run. A null answer means cancel-question, never a guessed answer.
  Invalid or stale answers leave the pending question unchanged. Stop cancels the run.

## Capability matrix and existing tickets

The previous ticket breakdown already existed; no duplicate tickets were created.
“Implemented” below describes code and deterministic coverage, not paid or device verification.

| Capability | Gradio | TUI | Existing TickTick ticket | Remaining acceptance work |
|---|---|---|---|---|
| Shared history and resume | Backend chats visible/reopenable; rename; recoverable delete/restore | `/chats [deleted\|all]`, `/resume`, `/rename`, recoverable `/delete [id]` and `/restore` | `6adb55598f08dc4113db2196` | Live cross-interface model evaluation |
| Cancellation and failures | Stop sends live ACP cancel; interrupted streams fail | Holds cancelling state; premature EOF is failure | `6adb55598f08640fc3462d03` | Provider/tool cancellation evaluation and terminal UI exercise |
| Structured clarification | Inline choices/custom text/cancel-question | Choice number/custom text, `/cancel-question`; Ctrl+C stops | `6adb55598f08f39504e61aec` | Provider-driven end-to-end evaluation |
| Multiline and images | Existing multimodal input | Bracketed paste, Alt+Enter, `/attach`, `/detach`; same image blocks | `6adb55598f08f39504e61aed` | Terminal compatibility and vision-model evaluation |
| Reliable forks | Fork seeds a new backend identity | `/fork` copies exact model context and provenance | `6adb55598f08640fc3462d08` | Generated artifact lifecycle and paid inherited-context evaluation |
| Shared workspaces | Shared catalog, create/rename/delete-empty, switching clears context | `/workspaces`, `/workspace`, `/workspace-new`, `/workspace-rename`, `/workspace-delete` | `6a1b10412a8e79b411536886` | User-facing migration recovery and concurrent external edit scenarios |
| Workspace memory/search | Workspace passed through ACP | Same workspace ownership and isolated graph | `6adb55598f08dc4113db21a6` | Explicit opt-in migration of old mixed facts; graph recall evaluation |
| Complete tool traces | Exact event/model inspection and JSON download | `/trace [id]` displays and exports raw model/tool records | `6adb55598f08f39504e61aee` | Reasoning stream/correlation metadata and clipboard UX |
| Shared skills | Existing runtime Skill tool | Catalog refresh each submitted turn | `697710cfc272e2a6f7c1867a` | Gradio catalog/invocation and validated skill management tools |
| Model/tool/privacy settings | Existing controls only | Existing config only | `6adb55598f081c311b665304` | Persistent shared settings, disabled-tool enforcement, confirmed cost, routing support |
| Assistant integrations | Existing MCP bridge | Existing MCP bridge | `6adb55598f08408070bc0aa7` | Configure/verify TickTick, Notion, GitHub, Obsidian, web search; actionable setup failures |
| Image generation and visual previews | Existing artifact display only | Existing textual output only | `6adb55598f08640fc3462d0a` | Generation persistence, validated weather/YouTube previews, terminal access |
| Shared verification | Python bridge/UI scenarios and offline report | Rust lifecycle/history/ownership tests | `6adb55598f08408070bc0aa8` | Device lane and opt-in paid evaluations |

## Implementation sequence

1. Establish truthful run outcomes and live controls; reject overlapping writes.
2. Unify backend identities, history, forks, and workspace ownership before adding retrieval.
3. Add same-run clarification, exact traces, and multimodal terminal input.
4. Finish skills and shared settings through the existing runtime. The pinned Cersei OpenAI
   adapter currently forwards reasoning effort but not arbitrary OpenRouter routing options.
   Do not present ZDR, fallback routing, or cache routing as enforced until the request path
   forwards those fields and request-contract tests verify them. Preserve selected model IDs;
   model defaults belong to the separate existing model-update ticket.
5. Configure integrations through existing MCP infrastructure, with bounded results and
   actionable setup errors. Verify representative reads and authorized writes against isolated
   fixtures before connecting real accounts. Do not mark configured-but-untested services passing.
6. Add generated-image artifacts and validated rich previews. Persist assets with their chat;
   make paths and links usable in terminals without inline graphics.
7. Run device and explicit paid evaluations. Keep this parent goal open until the matrix is
   complete and the remaining acceptance work above passes.

## Running verification

```bash
.venv/bin/python -m pytest -q
cargo test --manifest-path cli/Cargo.toml --workspace --offline
.venv/bin/python -m scripts.parity --output .alfred-runtime/parity-report
```

The report separates deterministic regression results from unsupported and unverified
capabilities. `--require-full-parity` fails if any capability lacks complete verification.
Paid evaluation is reported as **not run**, including when credentials are absent; deterministic
success is never represented as proof of paid provider behavior or Android device behavior.

## Interface usage

Run the rebuilt CLI from the project, or point `ALFRED_CLI_BIN` at it. Default binary discovery
chooses the most recently built debug/release binary, so an older release cannot silently hide
new protocol features. An explicit `ALFRED_CLI_BIN` always wins.

TUI: `/chats`, `/resume <id>`, `/fork`, `/rename <title>`, `/delete`, `/restore <id>`,
`/trace [id]`, `/workspaces`, `/workspace <id>`, `/workspace-new <name>`,
`/workspace-rename <name>`, `/workspace-delete`, `/attach <path>`, `/detach`.
Alt+Enter inserts a newline; bracketed paste never submits. The compact composer shows the
last line and line count. Shift+Enter depends on the terminal; local microphone UI is outside
this parity ticket. Pending questions accept a choice number, custom text, or `/cancel-question`.

ACP `session.start` accepts `workspace_id` (default `general`). Server `question` events contain
`question_id`, `question`, and `choices`; reply with `question.answer` containing the ID and an
exact `answer` string, or JSON null to cancel only the question. `session.cancel` stops the run.
Terminal `done.result` is `completed`, `cancelled`, or `failed`. Stream EOF alone is never success.
