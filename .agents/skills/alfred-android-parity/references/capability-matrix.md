# Alfred Parity Capability Matrix & Verification Lanes

Canonical architecture plan and ticket links live in `docs/android-parity-plan.md`.
Reviewed Android baseline: `AIByJohannes/alfred-android` commit `5f3cb31c6f717205f92def0abf149a2bde7807e3`.

## Verification Lanes

### 1. Deterministic Desktop Lane (Offline, Free)

Produces `.alfred-runtime/parity-report/results.json` and `summary.md`:

```bash
uv run --locked --python 3.12 --extra transcribe python -m scripts.parity --output .alfred-runtime/parity-report
```

Underlying suites:

- **Python checks & contracts:** `just check` (`ruff`, `ty`, `pytest`) — includes `tests/test_parity_contract.py`, `tests/test_app.py`, `tests/test_scripts.py`, `tests/test_transcription.py`.
- **Rust CLI & ACP workspace tests:** `cargo test --manifest-path cli/Cargo.toml --workspace --offline`
- **Strict full-parity gate:** append `--require-full-parity` to `scripts.parity` (expected to fail until all unsupported capabilities and unrun lanes are closed).

### 2. Paid LLM Evaluation Lane (Explicit Opt-In Only)

Never run paid model calls automatically during routine deterministic parity checks.

- **Android sibling repo (`../alfred-android`, see `evals/CI_CONTRACT.md`):**
  - Smoke eval: `./gradlew evalSmoke` (strict: `./gradlew evalSmokeStrict`)
  - Full eval: `./gradlew evalFull` (strict: `./gradlew evalFullStrict`)
  - Required env: `OPENROUTER_API_KEY`
  - Optional env: `EVAL_MODEL_MAIN`, `EVAL_MODEL_SEARCH`, `EVAL_JUDGE_ENABLED`, `EVAL_JUDGE_MODEL`, `EVAL_JUDGE_MIN_AVG_SCORE`
- **Desktop live model checks:** require explicit `OPENROUTER_API_KEY` and explicit user consent before invoking live models through Gradio, `alfred run`, `alfred acp`, or the TUI.
- **Honesty rule:** If `OPENROUTER_API_KEY` is missing or the lane was not explicitly executed, report `not_run` / `unverified` — never `pass`.

### 3. Android Device / Instrumented Lane

- Requires running shared scenarios against `../alfred-android` (unit/Robolectric tests, instrumented tests, or manual/automated execution on an Android emulator or device).
- Report Android status as `unverified` whenever only desktop checks were executed.

## Capability Matrix

| Capability | Deterministic Desktop Anchors | Current Gap / Remaining Acceptance Work |
|---|---|---|
| **History, resume & fork** | `tests/test_parity_contract.py` (`test_native_backend_fork_reopens_in_gradio_without_a_model_request`, `test_native_cross_interface_resume_tool_metadata_rename_and_recoverable_delete`), `tests/test_app.py`, Rust `history::tests::fork_copies_exact_model_context_and_preserves_source` | Live cross-interface model eval; Android scenario run |
| **Workspaces & directory assignments** | Rust `history::tests::workspace_search_cannot_read_another_workspaces_chat`, `tests/test_app.py` workspace/draft isolation tests | Per-workspace directory/vault assignment parity across Gradio/TUI/Android; migration recovery |
| **Structured clarification (`ask_user`)** | `test_clarification_answers_resume_the_same_acp_process`, Rust `clarification::tests::stale_or_empty_answers_never_resolve_a_question` | Live provider-driven end-to-end eval across interfaces |
| **Cancellation & failure reporting** | `test_acp_stop_keeps_stdin_open_and_prevents_overlapping_turns`, `test_gradio_never_displays_non_success_as_done`, Rust `tests::cancellation_stays_active_until_the_agent_finishes` | Live provider/tool cancel eval and interactive TUI exercise |
| **Multiline & image attachments** | `tests/test_app.py` per-turn image persistence & reopen tests; TUI `/attach`, `/detach`, Alt+Enter, bracketed paste | Terminal compatibility and live vision-model eval |
| **Complete tool traces** | `test_gradio_full_trace_preserves_original_unicode_and_backticks`, Rust `history::tests::full_trace_survives_fork_and_does_not_become_a_chat` | Reasoning stream/correlation metadata and clipboard UX |
| **Workspace memory & search** | Isolated workspace graph paths under `~/.config/alfred/workspace-memory/<workspace-id>/graph.db` | Opt-in migration of legacy mixed facts; graph recall eval |
| **Skills catalog & management** | Cersei `Skill` tool + TUI skill slash commands (`skills/`) | Gradio catalog/invocation UI and validated skill management tools |
| **Model, tool & privacy settings** | `app/app.py`, `~/.config/alfred/config.toml` | Persistent shared settings, disabled-tool enforcement, verified OpenRouter routing/ZDR forwarding |
| **Assistant integrations** | MCP bridge (`mcp_call`) | Verified TickTick, Notion, GitHub, Obsidian, and web-search workflows on isolated fixtures |
| **Image generation & visual previews** | Artifact display in Gradio / text output in TUI | Generated-image persistence and validated weather/YouTube previews |

## Platform-Specific Presentation vs. Functional Parity

Acceptable presentation differences (do **not** flag as functional parity failures):

- **Voice input:** Gradio and Android provide inline microphone controls; TUI accepts transcribed text without requiring native mic capture.
- **Image/artifact display:** Gradio and Android render inline previews; TUI provides usable local paths/links when inline terminal graphics are unavailable.
- **Prompting UI:** Gradio uses buttons/inputs, Android uses mobile sheets/cards, and TUI uses choice numbers, custom text, or `/cancel-question`.

True parity regressions (always flag as `fail`):

- Losing prior conversation context on reopen or fork
- Leaking chats, drafts, attachments, memory, or directory/vault assignments across workspaces
- Displaying cancelled, errored, or prematurely closed runs as completed/done
- Inventing an answer when a clarification question is cancelled
- Reporting unrun paid/device checks as passing
