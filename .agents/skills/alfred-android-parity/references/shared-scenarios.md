# Shared Parity Scenarios

Run each applicable scenario independently in **Alfred Android**, **Gradio**, and **TUI**. Record `pass`, `fail`, `unsupported`, or `unverified` for every interface alongside observed behavior.

## Scenario 1: Save, reopen, and continue a chat

Use deterministic or stubbed model responses for automated checks.

1. Start a new chat and complete **two turns**:
   - **Turn 1:** Include a distinctive detail in the user prompt and assistant reply.
   - **Turn 2:** Trigger a tool call and tool result, followed by the assistant response.
2. Close and reopen the chat through each interface's normal history or resume flow (Android chat history, Gradio sidebar history, TUI `/chats` or `/resume <id>`).
3. Verify that both turns and the tool activity appear in the original order.
4. Send a **Turn 3** follow-up that depends on the distinctive detail from Turn 1.
5. Verify that the resumed session passes the earlier conversation history to the model (not a fresh context or lossy UI-only summary).
6. Record `pass`, `fail`, `unsupported`, or `unverified` for each interface with observed behavior.

## Scenario 2: Switch workspaces and verify directory assignments

1. Create two workspaces with distinct chats:
   - **Workspace A:** Assign a directory (in Alfred Android, attach one Obsidian vault — Android allows zero or one attached vault per workspace).
   - **Workspace B:** Leave unassigned (no directory / no vault attached).
2. Switch **A → B → A**.
3. After every switch, verify that the active workspace, visible chat history, active model context, and directory assignment agree.
4. Verify that **Workspace B** cannot inherit, read, or access Workspace A's assigned directory/vault through workspace state.
5. Verify that returning to **Workspace A** restores Workspace A's directory assignment and chats.
6. Reopen/restart the interface and confirm both workspaces and their directory assignments persist accurately.
7. Record `pass`, `fail`, `unsupported`, or `unverified` for each interface with observed behavior.
   - *Design boundary:* Multiple directory/vault attachments per workspace remain an open future design question, not a current parity requirement.

## Scenario Checklist for Broader Capability Coverage

Use these focused scenarios when evaluating the rest of the parity matrix:

| Area | What to verify across Android, Gradio, and TUI |
|---|---|
| **Clarification (`ask_user`)** | Model asks a structured question with choices; user selects a choice or enters custom text and resumes the *same* run. Cancel-question sends a null/cancelled answer without inventing text; Stop cancels the entire run. Invalid/stale answers leave the pending question unchanged. |
| **Reliable chat forking** | Fork creates a new backend session identity with exact model context copied from the source. Follow-up on the fork recalls pre-fork details; the source chat remains unmodified. |
| **Workspace memory & search** | Facts/search stay isolated per workspace (`~/.config/alfred/workspace-memory/<workspace-id>/graph.db` on desktop). Searching in Workspace B never leaks chats or facts from Workspace A. |
| **Multiline input & images** | Multiline drafts/pastes do not submit accidentally (Alt+Enter / bracketed paste in TUI; multimodal composer in Gradio/Android). Attached images persist per turn and render/reload when reopening the chat. |
| **Complete tool traces** | Raw tool requests, outputs (including long Unicode/backticks), and model events can be inspected and exported without truncation; trace files never appear as chats. |
| **Cancellation & failures** | Live Stop/cancel terminates an in-flight model stream or tool cleanly, leaves no orphan subprocess, prevents overlapping submissions while cancelling, and records `cancelled`/`failed` (never `completed`/`done`) on cancel, error, or premature EOF. |
| **Settings & privacy** | Model, reasoning, tool enablement, and privacy/routing settings persist consistently. Do not claim routing/ZDR options are enforced unless request-contract tests verify they are sent. |
| **Assistant integrations** | Configured integrations (MCP / TickTick / Notion / GitHub / Obsidian / web search) return bounded results and actionable setup errors when unconfigured; configured-but-untested integrations are never marked `pass`. |
| **Skills** | Skills are discoverable and invocable from the shared runtime catalog; newly created or edited skills refresh on the next turn without losing valid frontmatter. |

## Parity Report Template

```markdown
## Parity Evaluation Report

- **Date:** YYYY-MM-DD
- **Main Alfred commit:** `<sha>`
- **Android baseline / commit:** `<sha or not checked>`
- **Lanes:**
  - Deterministic: `pass` / `fail` (Python: X passed, Y skipped; Rust: Z passed)
  - Paid LLM evaluations: `not_run` / `pass` / `fail` (reason / model / command)
  - Android device: `not_run` / `pass` / `fail` (device/emulator or Gradle suite)

| Scenario / Capability | Android | Gradio | TUI | Observed behavior & presentation notes |
|---|---|---|---|---|
| Scenario 1: Save, reopen, and continue a chat | unverified | pass | pass | ... |
| Scenario 2: Switch workspaces & directory assignments | unverified | ... | ... | ... |
```
