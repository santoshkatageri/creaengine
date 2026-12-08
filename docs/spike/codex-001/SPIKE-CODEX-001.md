# SPIKE-CODEX-001: bounded headless Codex image generation

Date: 2026-12-06. Authorised by the owner: one bounded run. Architecture status is unchanged: **Proposed**.

## Bounds

One generation request, **zero retries**, fixed timeout 300 s, disposable workspace (`codex_spike_ws`, created empty by the runner, refuses to run if it already exists), `--sandbox workspace-write`, no bypass flags, no project directory in the sandbox. Existing assets were not reachable from the workspace.

## Environment

| Item | Observed |
|---|---|
| Codex CLI | `codex-cli 0.173.0-alpha.4.1` (bundled at `/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`; an alpha build) |
| Auth | `codex login status` -> "Logged in using ChatGPT". Credential files were not read by the runner. |
| Started | 2026-12-06T13:47:14Z; wall time 28.6 s; exit code 0; status `completed` (no timeout) |
| Model | not reported in the event stream (`--ignore-user-config` skipped `~/.codex/config.toml`, so the configured model was not forced) |

## Exact command

```
/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex exec \
  --sandbox workspace-write --cd <disposable-workspace> --ephemeral \
  --ignore-user-config --skip-git-repo-check --json \
  -o <evidence>/last_message.txt -
```

Run through `subprocess.Popen(start_new_session=True)` with an env allowlist (`PATH HOME LANG TMPDIR USER SHELL`), cwd = workspace, prompt on stdin. The prompt asked for exactly one built-in image generation (flat blue circle, white background, no text), one attempt, no retry, and to copy the result into the cwd as `spike-out.png`. Runner: [codex_spike.py](codex_spike.py). Raw evidence: [events.jsonl](events.jsonl), [meta.json](meta.json), [last_message.txt](last_message.txt).

## Relevant events (7 JSONL lines, empty stderr)

1. `thread.started` with `thread_id` `01a24b9b-d833-72f0-a347-04ed1c3ceb07` (first event).
2. `turn.started`.
3. `item.completed` `agent_message`.
4. `item.started` then `item.completed` `command_execution`, status `completed`, exit 0: `cp -n '<~/.codex/generated_images/<thread_id>/exec-<uuid>.png>' ./spike-out.png && cmp -s <source> ./spike-out.png`.
5. `item.completed` `agent_message` (final summary).
6. `turn.completed` with `usage`.

**There is no image-generation event, item or tool-call record in the stream.** Generation is only observable from the filesystem (and the model's own message). The `command_execution` was the *model's* copy, not something AgentBridge did.

## Output location

- Codex's own store: `~/.codex/generated_images/01a24b9b-d833-72f0-a347-04ed1c3ceb07/exec-0fdffffb-552f-4422-87ce-95f2eb978ca8.png`. Directory name = `thread_id` from event 1.
- The model then copied it into the workspace as `spike-out.png` (`cp -n`; reading the Codex store and writing into the workspace were both permitted under `workspace-write`).
- Directory snapshot before/after: exactly one new file in `generated_images`; no pre-existing image modified.

## Artifact validation (stdlib header parse)

| Check | Result |
|---|---|
| PNG magic | pass |
| Size | 953,914 bytes |
| Dimensions | **1254 x 1254** (prompt said "any size") |
| Colour type | 2 (RGB), **no alpha channel** |
| sha256 | `3401041efb95b1e904825878a30efc64770b146115c294efcdfc48160fd9b8be`, identical for store copy and workspace copy |
| Visual check | solid blue circle on near-white background, no text, matches the prompt |

## Usage as observed

`turn.completed.usage`: `input_tokens` 56,769, `cached_input_tokens` 41,088, `cache_write_input_tokens` 0, `output_tokens` 399, `reasoning_output_tokens` 0; wall time 28.6 s. These are text-token counts. **The CLI did not report how much subscription allowance the image itself consumed**, and no dashboard reading was taken, so image-allowance cost is unknown. Treat "one request" as the only bound, not "one unit of quota".

## Side effects outside the disposable workspace

One new file and directory in Codex's own `~/.codex/generated_images/`. Whether `--ephemeral` also suppressed other `~/.codex` session records was not audited. Nothing in `learnwithskdev` was touched.

## Findings that change the design

1. Headless `codex exec` **can** generate an image under `workspace-write` with `--ignore-user-config` and the owner's ChatGPT login (n = 1).
2. The deliverable lands in Codex's store keyed by `thread_id`, not at any path we choose. The adapter must harvest by `thread_id` (copy, never move), not depend on the model copying it, and not diff the directory (concurrent Codex use would pollute a diff).
3. Generation is invisible in `--json`. "Did it spend?" cannot be answered from events alone, which is why the recovery design treats `thread.started` + missing `turn.completed` as ambiguous.
4. Size and transparency are not controlled by the CLI: result was 1254x1254 RGB. Briefs that need exactly 1280x720 or a transparent PNG would fail mechanical validation. Whether a prompt can steer size/alpha was **not tested**.
5. The prompt was obeyed literally (one image, one attempt). Reliability over many runs is unknown.
6. The bound that was enforced is **one harness invocation**, not one image operation. The model could have made several internal generations; the event stream cannot enforce or fully audit that count. Collection by `thread_id` is the observed strategy, not a guaranteed interface.

## Not tested

Exact-size or transparent requests; reference-image inputs (`-i`, `--add-dir`); timeout and kill path; crash recovery; concurrent runs; failure/auth-expiry behaviour; output-schema use; repeatability (n = 1); `--ephemeral` persistence side effects.
