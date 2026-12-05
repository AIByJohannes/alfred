---
name: alfred-android-parity
description: Verify and evaluate functional parity across Alfred Android, the Gradio web workbench, and the Rust TUI using shared user scenarios and a capability matrix. Use when checking Android-to-desktop or Gradio-to-TUI parity, running parity evaluations, auditing regressions across interfaces, or generating per-interface parity reports.
---

# Alfred Android Parity Evaluation

Use this skill to verify **Android → main Alfred** parity and **Gradio ↔ TUI** parity with repeatable, honest evidence.

## Core Principles

- **Separate verification lanes strictly:**
  1. **Deterministic lane** — offline/stubbed Python tests, Rust CLI workspace tests, and headless UI checks. Never sends paid LLM requests.
  2. **Paid LLM evaluation lane** — explicit opt-in only (requires `OPENROUTER_API_KEY` and explicit user approval to spend tokens). Missing credentials or skipped runs MUST be reported as `not_run` / `unverified`, never `pass`.
  3. **Android device lane** — requires executing scenarios on `alfred-android` (device, emulator, or instrumented/unit suite in `../alfred-android`). Desktop checks never prove Android behavior.
- **Separate presentation from functional parity:** Gradio, TUI, and Android may render controls differently (e.g., modal vs. inline prompt, microphone UI in Gradio/Android vs. text in TUI), but underlying session, workspace, clarification, trace, and failure contracts must match.
- **Record truthful per-interface outcomes:** Every evaluated capability or scenario gets an explicit status for **Android**, **Gradio**, and **TUI**: `pass`, `fail`, `unsupported`, or `unverified` (`not_run`).

## Workflow

### 1. Run the deterministic parity baseline

Run the offline parity harness from the repository root:

```bash
uv run --locked --python 3.12 --extra transcribe python -m scripts.parity --output .alfred-runtime/parity-report
```

If `cargo` is managed by `mise` without a default toolchain on `PATH`, wrap the command with `mise x rust@stable -- ...`.

Inspect `.alfred-runtime/parity-report/summary.md` and `.alfred-runtime/parity-report/results.json`.

- Use `--require-full-parity` only when checking whether every capability in the matrix is fully verified (it intentionally exits non-zero while acceptance gaps or unrun lanes remain).
- For focused local iteration, run:

```bash
just check
cargo test --manifest-path cli/Cargo.toml --workspace --offline
```

### 2. Review the capability matrix

Read `references/capability-matrix.md` and `docs/android-parity-plan.md` to map each parity area to:

- Existing deterministic checks (`tests/test_parity_contract.py`, `tests/test_app.py`, `cli/` Rust tests)
- Known remaining acceptance work
- The reviewed Android baseline (`AIByJohannes/alfred-android`)

### 3. Execute shared user scenarios

Read `references/shared-scenarios.md` and run the relevant scenarios independently on each target interface:

1. **Scenario 1 — Save, reopen, and continue a chat** (multi-turn memory + tool call ordering across close/reopen).
2. **Scenario 2 — Switch workspaces and verify directory assignments** (workspace A assigned / B unassigned, `A → B → A` isolation and restart persistence).
3. **Additional matrix scenarios** as scoped to the current change (clarification, forking, workspace memory, multiline/images, complete traces, cancellation/errors, settings, integrations).

Use stubbed or deterministic responses for automated checks. Do not claim a scenario passed on an interface where it was not actually executed.

### 4. Run opt-in paid LLM or Android lanes (only when requested)

- Check whether the sibling `../alfred-android` repository is present before attempting Android checks.
- See `references/capability-matrix.md` for the Android `:evals` lane (`./gradlew evalSmoke`, `./gradlew evalFull`, and strict gates) and required environment variables.
- Never run paid LLM evaluations silently or treat missing `OPENROUTER_API_KEY` as a passing result.

### 5. Report structured parity evidence

Use the reporting table in `references/shared-scenarios.md` and include:

- Exact commands executed and pass/fail/skip counts
- Per-interface status (`pass`, `fail`, `unsupported`, `unverified`) with observed behavior
- Explicit lane status for **Deterministic**, **Paid LLM evaluations**, and **Android device**
- Clear distinction between platform-specific presentation differences and functional parity regressions

## References

- Shared scenarios and report template: `references/shared-scenarios.md`
- Capability matrix, test mappings, and eval lanes: `references/capability-matrix.md`
- Repository parity plan: `docs/android-parity-plan.md`
