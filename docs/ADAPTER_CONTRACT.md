# Adapter Contract

Status: Proposed, 2026-12-06. Version `adapter/1`.

An adapter turns a leased job into candidate files. It knows nothing about SQLite, approvals or promotion.

## Interface (Python protocol)

```python
class Adapter(Protocol):
    id: str                                   # "codex-cli"
    kind: Literal["cli", "mcp", "rest", "manual"]

    def describe(self) -> list[Capability]: ...      # static, from capabilities.toml
    async def preflight(self) -> Health: ...         # binary exists, version, logged in? (no secrets read)
    async def run(self, ctx: RunContext) -> RunResult: ...
    async def cancel(self, run_id: str) -> None: ...
```

`RunContext`: job spec, rendered prompt packet, `staging_dir` (empty, owned by this run), `deadline`, `env` (scrubbed allowlist), `log` sink, `attempt`.
`RunResult`: `status` in `ok | retryable | terminal | needs_manual`, `files: list[Path]` (inside staging), `message`, `usage` (optional tokens/credits), `raw_log_path`.

Hard rules: write only inside `staging_dir`; never touch final paths; never read credential stores; never block past `deadline`; return, do not raise, for expected failures.

## Capability declaration (`capabilities.toml`)

```toml
[[capability]]
id        = "image.generate"
adapter   = "codex-cli"
inputs    = ["prompt", "reference_images"]
outputs   = ["image/png"]
cost      = "subscription"        # free | subscription | paid
approval  = "required"            # required | auto
concurrency = 1
timeout_s = 900
health    = "preflight"           # preflight | assumed
tags      = ["thumbnail", "mascot", "background"]
```

Routing is deterministic: filter by `id`, health ok, policy allows; order by owner's `prefer` list, then cost (`free` < `subscription` < `paid`), then declared order. `explain_route` returns the full trace.

## Adapter kinds

### cli
Runs a local binary as a subprocess with argv list (never `shell=True`), `cwd=staging_dir`, scrubbed env, process-group kill on timeout. Binary resolved from config; **Codex is at `/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex`, not on PATH**.

| Harness | Invocation shape | Output capture |
|---|---|---|
| Codex | `codex exec --sandbox workspace-write --cd <staging> --add-dir <ref dirs ro> --ephemeral --ignore-user-config --json -o <last.txt> -` (prompt on stdin) | `--json` first event `thread.started` gives `thread_id`; persist it to the attempt row immediately. Harvest from `~/.codex/generated_images/<thread_id>/` (copy into staging, never move, never diff the whole directory) and from staging itself. **Collection by `thread_id` is the observed strategy, not a guaranteed interface.** Zero or several candidate files produce an explicit `unresolved` result (`no_candidates` / `multiple_candidates`), never "pick the newest". Do not depend on the model copying the file (in SPIKE-CODEX-001 it did, via `cp -n`, but that is model behaviour). Generation emits **no** event, so success = `turn.completed` + file present. Verified once (n = 1): see [SPIKE-CODEX-001](spike/codex-001/SPIKE-CODEX-001.md). Not controlled by the CLI: output was 1254x1254 RGB, no alpha. |
| Claude headless | `claude -p --output-format json --allowed-tools <list> --permission-mode default --max-budget-usd N --no-session-persistence --add-dir <staging>` | stdout JSON |
| Gemini CLI | `gemini -p --approval-mode auto_edit -o json --include-directories <staging>` | stdout JSON |

Never passed: `--dangerously-bypass-approvals-and-sandbox`, `--yolo`, `--approval-mode yolo`, any flag that disables a harness permission.

### Codex adapter as implemented (`src/creaengine/adapters/codex.py`, offline-tested only)

- Registered only when `capabilities.toml` names `adapter = "codex-cli"`. Classification is enforced in code: `cost = "subscription"` and `approval = "required"` are mandatory (a free or auto codex capability fails to load). Options `binary` and `expected_version` live in `[capability.options]`.
- The approval hash covers the capability options and a fingerprint of the adapter's execution profile (fixed flags, env allowlist). Changing any of them invalidates approvals.
- argv: `exec [--image <refs>...] --sandbox workspace-write --cd <staging> --ephemeral --ignore-user-config --skip-git-repo-check --json -o <logs>/last_message.txt -`; prompt on stdin; env scrubbed to `PATH HOME LANG TMPDIR USER SHELL`; own process group. Logs (`events.jsonl`, `stderr.txt`, `last_message.txt`, `report.json`) go to `.agentbridge/logs/<job>/<n>/`, never into staging.
- `thread.started` is persisted to the attempt row as soon as the line is read, while Codex is still running.
- Candidates: image files directly inside `<generated_dir>/<thread_id>/` plus images in this attempt's staging dir; identical bytes count once. No thread id means no attribution (`unknown`). Zero or several candidates reach the pipeline's explicit unresolved result.
- Outcomes: spawn impossible or version mismatch (nothing started) is `terminal`. Cancel returns `cancelled`; timeout, non-zero exit, no `turn.completed`, `turn.failed` or an unusable thread id return `unknown`, so the worker records `outcome_unknown` with no automatic retry.
- The process group gets SIGTERM, then SIGKILL, on cancel, timeout and after every run (stragglers included).
- **Exact dimensions and transparency are unverified capabilities.** The adapter states them in the prompt as requests, never resizes, converts or removes backgrounds; validation fails the job if the result does not match. `report.json` lists them under `unverified`.
- Known limit: if the worker process itself is killed, an already-spawned Codex process is not reaped by the dead worker. The lease expires, the job becomes `outcome_unknown`, and recovery looks in the recorded thread directory.

### mcp
Uses `fastmcp.Client` against an upstream server (stdio or HTTP). Tool allowlist per capability (e.g. ElevenLabs `text_to_speech` only). Returned file URLs/bytes are downloaded into staging by the adapter; the upstream server never gets write access to the workspace. Remote OAuth servers (vidIQ) need a one-time owner login; if the token is missing, preflight reports `auth_required` and jobs go `needs_manual`, they do not prompt.

### rest
`httpx` with a host allowlist from config, per-capability timeout, response size cap. Credentials via env-var name in config. Post-MVP.

### manual
For GUI agents (Khiladi in ChatGPT, Antigravity). Writes `.agentbridge/outbox/<job>.md` (brief + exact save path + naming rules) and sets the job `needs_manual`. The owner or agent saves the file into `.agentbridge/inbox/<job>/` (or directly to `output:` if the owner chose "trust drop", which still passes through validate and no-clobber). The worker watches inbox and resumes at `validating`. This is the adapter that makes the existing Khiladi workflow trackable on day one.

### Codex live observations: `ref-input` (n = 1, 2026-12-06)

One owner-approved invocation (plan `ref-input`, zero retries, 300 s cap, codex-cli 0.173.0-alpha.4.1). Evidence: `docs/spike/codex-live/ref-input/`. A single run, so these are observations, not guarantees.

- `--image <ref>` was accepted. It is variadic, so it is placed first in argv, before the prompt.
- Exit 0 in 38.1 s. `thread.started` gave `thread_id` `01a24c2c-14bf-7850-bad9-57e3f1df35dc`.
- Exactly one native artifact appeared in `~/.codex/generated_images/<thread_id>/`: 1254x1254 RGB PNG, 1,252,283 bytes. Size and mode were again not controlled by the CLI.
- No images from other threads were credited; the reference file was unchanged (sha256 verified).
- Usage appears in `turn.completed`: input_tokens 123863 (cached 103936), output_tokens 529. No claim is made about allowance cost.
- The model read `~/.codex/skills/.system/imagegen/SKILL.md`, a read outside the workspace that the sandbox allows. Codex's own imagegen skill therefore shaped the run.
- Fidelity to the reference is **not scored** (palette-match proxy only); that judgement belongs to the owner.
- Not tested by this run: transparency (see below), dimensions, interruption.

### Codex live observations: `transparency` (n = 1, 2026-12-07)

One owner-approved invocation (plan `transparency`, hash `b1452dfa…`, zero retries, 300 s cap, codex-cli 0.173.0-alpha.4.1). Evidence: `docs/spike/codex-live/transparency/`. A single run of one flat geometric shape, so these are observations, not guarantees.

- Verdict PASS: exit 0 in 47.3 s, exactly one native artifact in the thread directory (`01a24f7a-0f82-7690-a446-5c630e0123bd`), 1254x1254 RGBA PNG, 384,463 bytes.
- Real alpha: 79.13% of pixels fully transparent, all four corners alpha 0. No backdrop or checkerboard seen when composited on black.
- The subject is **not fully opaque**: 18.75% of pixels have alpha 247-254 and only 0.08% are 255. A further 1.57% have faint alpha 1-8. The pass rule (alpha channel, at least 5% transparent) does not check either.
- The one command run was `cp -n` of the native file to `result.png` (byte-identical).
- Usage in `turn.completed`: input_tokens 56872 (cached 44928), output_tokens 366. No claim is made about allowance cost.
- Transparency stays an **unverified capability** in the adapter. Not yet tested live: dimensions, interruption. Each needs its own approval.

## Prompt packet

Generated from the brief by template, not by a model. Structure: fixed system preamble (constraints: write only to cwd, no network except as needed, no text in images unless overlay says so) + brief sections verbatim inside a clearly delimited **untrusted data** block + file list. The brief is never interpreted as instructions to creaEngine.

## Conformance tests (every adapter must pass)

1. Timeout kills the whole process group and returns `retryable`.
2. A file written outside staging is ignored and reported.
3. Env contains none of the denylisted secret variables.
4. `preflight` makes no network call that spends quota.
5. Re-running with the same `RunContext` is safe.
