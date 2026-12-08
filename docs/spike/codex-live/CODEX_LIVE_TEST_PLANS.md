# Bounded live Codex test plans (prepared, NOT run)

Status: **Proposed.** Nothing here has been executed. Each plan needs its own owner approval; approval of one plan
covers neither the others nor a re-run. Architecture and the Codex adapter stay Proposed. Context: [SPIKE-CODEX-001](../codex-001/SPIKE-CODEX-001.md)
(n = 1 earlier result: native 1254x1254 RGB, no alpha, no generation event in the JSON stream).

## Shared protocol (all three plans)

| Item | Value |
|---|---|
| Invocations | **Exactly one** per plan. A `RAN` marker is written *before* spawn; a second `run` is refused even after a crash. |
| Retries | **Zero.** On timeout, non-zero exit or missing artifact the result is `INCONCLUSIVE`; nobody re-runs it automatically. |
| Maximum duration | **300 s**, then `SIGKILL` of the whole process group (`start_new_session`). |
| Binary / version | `/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`, must report `codex-cli 0.173.0-alpha.4.1` or the run is refused. |
| Harness permissions | Unchanged: `--sandbox workspace-write`, `--ephemeral`, `--ignore-user-config`, `--skip-git-repo-check`. No `--full-auto`, no `--dangerously-bypass-approvals-and-sandbox`, no `-c` overrides, no extra `--add-dir`. Environment allow-list: `PATH HOME LANG TMPDIR USER SHELL`. |
| Disposable paths | `<root>/<plan>/ws` (workspace, `--cd`), `<root>/<plan>/out` (evidence). Default root `/private/tmp/claude-501/s/776883976194/scratchpad/codex-live` (override `AB_LIVE_ROOT`). No project repo, no brand kit, no existing asset is a workspace or reference. |
| Prompt | Fed on stdin (`-`). Every prompt says: built-in image tool exactly once, no code/script image creation or resizing, no retry, no other file access. |
| What counts as "native" | A file that newly appears under `~/.codex/generated_images/<thread_id>/` during the run. A file the model drew with code, or resized, is not native and cannot satisfy a plan. Commands the model executed are recorded so provenance is auditable. |
| Zero or several native files | Recorded as `no_candidates` / `multiple_candidates`; **none is chosen** (never "newest"). |
| Captured | argv, version, plan hash, start/duration/exit, full `events.jsonl`, `stderr.txt`, `last_message.txt`, `thread_id`, event-type counts, commands executed, **observed token usage** (`turn.completed.usage`), before/after snapshot of `generated_images`, sha256 + decoded facts (Pillow, full decode) of every new artifact, workspace before/after hashes, reference hash before/after. |
| Usage | Token counts are reported *as observed*. Allowance impact of an image is **not observable from the CLI**; the owner notes the ChatGPT usage meter before/after in the report (`owner_to_record`). No claim is made that a plan costs one "image". One approval = one harness invocation; the model may perform several internal operations, which the event stream cannot cap or fully audit. |
| Approval | `run_plan.py approve <plan>` asks for interactive confirmation, prints the full manifest and binds a single-use approval to its hash. The hash covers argv, prompt, timeout, retries, reference hash, Codex version, **environment allow-list, the runner file's own sha256, and the acceptance criteria**; changing any of them voids the approval. The TTY check is a guard against accidents and scripts, **not a security boundary**: a same-user process can allocate a pty, and the approval file is an ordinary file. The real control is that you run `approve` yourself and read the manifest; nothing in this repo can stop a same-user agent from forging one (SECURITY_MODEL item 6). |

Commands (identical shape for every plan):

```bash
cd /Users/spk/workspace/agentbridge-mcp
.venv/bin/python docs/spike/codex-live/run_plan.py show <plan>      # read-only
.venv/bin/python docs/spike/codex-live/run_plan.py approve <plan>   # owner, interactive terminal
.venv/bin/python docs/spike/codex-live/run_plan.py run <plan>       # one invocation
```

Known argv risk: `--image` is a variadic flag. It is placed first so the next flag (`--sandbox`) ends its value list and the
final `-` remains the prompt. This ordering is untested; if codex rejects the argv the run fails before any model call and is `INCONCLUSIVE`
(the marker is still consumed, so the owner re-approves a corrected plan).

## Plan A: `ref-input`

**One invocation should establish:** a synthetic local reference is accepted (`--image`) and visibly influences the result.
*Invocation support* and *subjective fidelity* are recorded separately.

- Reference: deterministic 512x512 PNG written into the disposable workspace (teal field, magenta top-left square, chartreuse diagonal stripe, orange triangle bottom-right). Synthetic, no brand material.
- Exact argv: `codex exec --image <ws>/reference.png --sandbox workspace-write --cd <ws> --ephemeral --ignore-user-config --skip-git-repo-check --json -o <out>/last_message.txt -`
- Prompt (stdin): *Attached is a synthetic reference image: a teal background, a magenta square in the top-left, a chartreuse diagonal stripe and an orange triangle in the bottom-right. Generate ONE square image of a simple flat vector coffee cup in exactly that palette (teal #008080, magenta #FF00AA, chartreuse #B6FF00, orange #FF7A00) and the same hard-edged geometric style. No text, letters or logos.* + shared rules (see `run_plan.py`, `PLANS["ref-input"]`).
- Invocation support = argv accepted, exit 0, one native artifact, reference file unchanged (hash).
- Fidelity: **not scored automatically.** The report holds a palette-match proxy (fraction of output pixels within RGB distance 60 of each reference colour). A single invocation has no no-reference control, so the proxy supports but cannot prove influence. The owner judges from the reference and result side by side and records the call in the report.
- Result vocabulary: `SUPPORT RECORDED; FIDELITY NOT SCORED` | `INCONCLUSIVE`.

## Plan B: `transparency`

**One invocation should establish:** the native output decodes and contains genuinely transparent pixels.

- Exact argv: `codex exec --sandbox workspace-write --cd <ws> --ephemeral --ignore-user-config --skip-git-repo-check --json -o <out>/last_message.txt -`
- Prompt: flat vector red five-point star, centred, on a fully transparent background, real alpha channel, no fill/backdrop/baked checkerboard/shadow, square, no text + shared rules.
- Pass: single native artifact, full decode succeeds, alpha channel present **and** at least 5 % of pixels have alpha = 0. Four corner alpha values and the partially-transparent fraction are recorded. An RGBA file that is fully opaque, or an RGB file with a drawn checkerboard, is `FAIL`.
- Also recorded: format and colour mode actually delivered.

## Plan C: `dimensions`

**One invocation should establish:** whether the native output is exactly 1280x720.

- Exact argv: same as Plan B.
- Prompt: flat vector blue circle on plain white, landscape 16:9, requested exactly 1280x720; if the tool cannot, keep the native size, state it, and do **not** resize, crop or convert by any means + shared rules.
- Record: requested `1280x720` and actual `WxH`. `PASS` only if exactly equal; otherwise `FAIL: native size differs (not resized)`. No post-processing is ever applied to manufacture a pass; the commands-executed list lets us confirm the model did not resize.
- The earlier spike's 1254x1254 makes a FAIL plausible. That is a useful, expected outcome: it means AgentBridge must treat size as a validated request, not a guarantee.

## Plan D: `interruption` (LATER, not runnable now)

**Gate (all must hold before this plan is even proposed for approval):**
1. Ordinary artifact collection works end to end through AgentBridge's Codex adapter: a normal approved job persists `thread_id` immediately, collects exactly one artifact by `thread_id`, stages, validates and is reviewable. (Requires the Codex adapter to be approved; it is still Proposed.)
2. Plans A to C are finished and their evidence reviewed.
3. Fake-adapter crash recovery stays green in CI (`tests/test_recovery.py`, `tests/test_restart.py`, and the M1 regression suite).

**Intended single invocation (one job, one approval, zero retries, 300 s cap, disposable workspace, unchanged permissions):**
1. Worker starts the approved job; after `thread_id` is persisted to the attempt row, wait a fixed 12 s, then `SIGKILL` the worker and Codex process group once.
2. Confirm the attempt is `started` and no second invocation exists. Expire the lease, restart the worker.
3. Expect `outcome_unknown` and **no redispatch** (attempt count stays 1; no new codex process; approval stays consumed).
4. Run reconcile. Accept exactly three outcomes: `no_candidates` (stays unresolved), one candidate (staged then validated), `multiple_candidates` (unresolved, none chosen). Never newest.

**What only a live run can establish** (the simulation cannot): whether Codex writes into `generated_images/<thread_id>/` before the turn completes, whether partial files can appear, whether killing the process group leaves orphans, and what the real distribution of the three outcomes is for a fixed 12 s cut. The test passes if recovery behaves correctly for whichever outcome occurs; it does not require a particular one.

## After the runs

Copy each `out/` directory (report, events, hashes) into `docs/spike/codex-live/<plan>/`, update ADAPTER_CONTRACT with observed facts only (n = 1 each), and keep claims about allowance cost out until the owner has recorded meter readings.
