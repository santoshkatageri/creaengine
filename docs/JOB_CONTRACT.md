# Job Contract

Status: Proposed, 2026-12-06. Version `job/1`.

## Job object

```json
{
  "id": "job_01J...",                       // ULID, assigned by creaEngine
  "schema": "job/1",
  "workspace": "/Users/spk/workspace/learnwithskdev",
  "type": "image.generate",                 // dotted capability name
  "source": {"kind": "brief", "path": "image-requests/gitops-long-thumbnail-16x9.md", "sha256": "..."},
  "spec": {                                 // type-specific, validated by pydantic model
    "prompt_ref": "brief:Generation brief",
    "references": ["exports/kubernetes-refresher/kubernetes-refresher-thumbnail.png"],
    "aspect_ratio": "16:9", "target_size": "1280x720", "alpha": false
  },
  "outputs": [{"path": "assets/images/gitops-long/gitops-long-thumbnail-16x9.png", "required": true}],
  "idempotency_key": "sha256(...)",
  "route": {"capability": "image.generate", "adapter": "codex-cli", "reason": "..."},
  "policy": {"approval": "required|auto", "allow_overwrite": false, "allow_versioned": true,
             "max_attempts": 3, "timeout_s": 900},
  "state": "awaiting_review",
  "attempt": 1,
  "artifacts": [{"path": "...", "sha256": "...", "bytes": 812345, "mime": "image/png", "width": 1280, "height": 720}],
  "review": {"decision": null, "note": null, "by": null},
  "error": null,
  "created_at": "...", "updated_at": "..."
}
```

## States

```
draft ──► awaiting_approval ──► queued ──► leased ──► running ──► validating ──► awaiting_review ──► promoting ──► succeeded
(added 2026-12-06: `promoting` = staged artifact promotion after accept; `outcome_unknown` = spend-bearing run whose result cannot be established; see sections below which override this diagram)
 running/leased ──► outcome_unknown ──► validating (adopt evidence) | queued (owner retry, new approval) | failed (abandon)
                │                  ▲           │          │           │                 │
                ▼                  └───────────┴──retry───┴───────────┘                 ├─► rejected ─► queued (if attempts left)
             denied                                                                      └─► cancelled / failed
 any non-terminal ──► cancelled        running ──► needs_manual (adapter says human step needed) ──► validating (file appears)
 any non-terminal ──► failed (terminal error or retries exhausted)
```

Terminal: `succeeded`, `failed`, `cancelled`, `denied`. Transitions are written in one SQLite transaction together with a `job_events` row; illegal transitions raise `E_BAD_TRANSITION`.

## Rules

1. `submit` is idempotent on `idempotency_key`: same key returns the existing job (any state) with `deduplicated: true`.
2. A brief with `status: draft` is rejected `E_BRIEF_NOT_READY`. creaEngine never edits a brief.
3. Outputs must resolve (after `realpath`) inside `output_roots`. Symlinks that leave the roots are rejected.
4. If an output path exists: `E_OUTPUT_EXISTS` unless `allow_versioned` (writes `-v2`, `-v3`) or the owner approved `allow_overwrite` for that job.
5. Adapters write only to staging. Promotion happens **after Director acceptance**, is exclusive (`os.link`, `EEXIST` = refuse) and is specified in [ARCHITECTURE.md](ARCHITECTURE.md#staged-artifact-promotion).
6. `review` is Director-callable; `approve` is **not** (owner CLI/elicitation only).
7. `attempt` increments on each lease. `attempt > max_attempts` -> `failed` with `E_RETRIES_EXHAUSTED`. Default `max_attempts` is 2 for `free` capabilities and **1 for `subscription`/`paid`** (an example value of 3 in the object above is illustrative only, for free capabilities).

## Validation checks (per type, mechanical only)

| Check | image.generate default |
|---|---|
| file exists, non-empty, <= 50 MB | yes |
| magic bytes match extension | yes (PNG/JPEG/WebP via stdlib header parse) |
| dimensions equal `target_size` (tolerance 0, or accept 2x with flag) | yes |
| alpha channel present when `alpha: true` | yes |
| filename equals `output:` basename | yes |
| path inside `output_roots`, not existing | yes |
| text-in-image, palette, style | **no**, Director review |

## MCP tool surface (Director)

| Tool | Purpose | Side effects |
|---|---|---|
| `list_capabilities(type?)` | registry with health | none |
| `scan_briefs(glob?)` | list briefs with parsed status and whether output exists | none |
| `submit_brief(path, prefer?)` | create job from brief | creates job |
| `submit_job(type, spec, outputs, prefer?)` | generic job | creates job |
| `get_job(id)` / `list_jobs(state?, limit)` | status | none |
| `wait_job(id, timeout_s<=20)` | bounded poll | none |
| `review(id, decision, note)` | accept / reject | state change |
| `cancel_job(id)` | own jobs | state change |
| `explain_route(type, spec)` | dry-run routing and policy outcome | none |

Resources: `creaengine://jobs/{id}`, `creaengine://registry`, `creaengine://policy` (read-only).
Not exposed as tools: approve, deny, set policy, edit registry.

## Error codes

`E_BRIEF_NOT_READY`, `E_BRIEF_INVALID`, `E_PATH_ESCAPE`, `E_OUTPUT_EXISTS`, `E_NO_CAPABILITY`, `E_APPROVAL_REQUIRED`, `E_DENIED`, `E_LIMIT_CONCURRENCY`, `E_RETRIES_EXHAUSTED`, `E_ADAPTER_TIMEOUT`, `E_ADAPTER_FAILED`, `E_VALIDATION_FAILED`, `E_BAD_TRANSITION`, `E_NEEDS_MANUAL`. Each carries `retryable: bool` and a human `hint`.

## Duplicate-spend prevention

"Spend-bearing" = any capability with `cost` of `subscription` or `paid`. Goal: one approved request never produces two billable harness invocations, even across crashes, restarts, double submits and a Director that loops.

**Unit of authorisation.** One approval authorises one *harness invocation*, not necessarily one generation operation. The model inside an invocation may perform several internal operations (e.g. more than one image), and the observed event stream (SPIKE-CODEX-001) can neither enforce nor fully audit that count. creaEngine bounds invocations, not internal operations; artifacts beyond the expected outputs are reported as extra candidates, never silently accepted.

**Spend key.** `spend_key = sha256(workspace, capability, adapter, canonical spec, brief sha256, output paths)`. Unlike `idempotency_key` it ignores job id, so a *new* job for the same work collides with the old one.

**`spend_attempts` ledger** (SQLite, append-only): `attempt_id, job_id, spend_key, adapter, approval_id, state (reserved | started | finished | unknown | not_started), thread_ref (e.g. Codex thread_id), reserved_at, started_at, ended_at, evidence_path`.

**Reserve-before-spawn.** Inside one `BEGIN IMMEDIATE` transaction the worker (a) verifies a valid approval ([SECURITY_MODEL.md](SECURITY_MODEL.md#approval-enforcement)), (b) checks the ledger for any row with the same `spend_key` in `reserved`, `started`, `unknown` or `finished`, (c) inserts `reserved` with `UNIQUE(approval_id)` so one approval buys at most one attempt. Only after commit does it spawn the adapter. Spawn failures before the harness process exists write `not_started`.

**Rules.**
1. Zero automatic retries and zero automatic lease-expiry requeues for spend-bearing jobs; the worker marks the attempt `unknown` instead.
2. A second submit of the same work returns the existing job (`deduplicated: true`). If the earlier job is terminal-failed, a new job is allowed but starts in `awaiting_approval` and the approval screen lists every prior attempt and its evidence.
3. Re-running after `finished` (e.g. Director rejected the image) always needs a new approval that names the earlier artifact.
4. Per-capability concurrency 1 for spend-bearing capabilities; global daily cap on spend-bearing attempts (default 10, owner-configurable).
5. Code Mode and direct tools share the same ledger; a script cannot bypass it.
6. `thread_ref` is written to the ledger the moment the harness reports it (Codex: first event `thread.started`), before the run ends, so a crash still leaves a pointer to the evidence.

## Ambiguous-outcome recovery

**Entering `outcome_unknown`** (spend-bearing only): worker crash or lease expiry after `started`; adapter timeout or kill; non-zero exit after the harness showed a thread/turn start; truncated or unparsable event log; staging present but no `turn.completed`. SPIKE-CODEX-001 shows generation is invisible in `--json`, so "no image event" never proves "no spend".

**Reconcile (automatic, read-only, no spend)** on worker start and on `crea recover <job>`:
1. Load the attempt's raw event log and `thread_ref`.
2. Look for artifacts by reference, not by directory diff: Codex `~/.codex/generated_images/<thread_ref>/`, plus the attempt's staging dir.
3. Exactly one valid candidate found: copy into staging, validate, move job to `validating` (state `finished`, evidence recorded). No new spend.
4. No `thread_ref` and no harness start event in the log: classify `not_started` (safe to retry, still needs a fresh approval).
5. Zero candidates despite a recorded thread/turn start, two or more candidates, or an unreadable candidate: return an explicit `unresolved` result (`no_candidates` | `multiple_candidates` | `unreadable`) and stay `outcome_unknown`. Collection by `thread_id` is the observed strategy for Codex, not a guaranteed interface, and the collector never chooses the newest or largest file; the owner picks with `--adopt`.

**Owner resolution** (CLI only, never an MCP tool): `crea recover <job> --adopt <file>` (owner supplies a file; it still goes through staging and validation), `--retry` (shows evidence, states "may duplicate spend", creates a fresh approval, counts as a new attempt in the ledger), or `--abandon` (job `failed`, ledger row stays `unknown`). The Director can read state and evidence but cannot choose.

**Safety invariants.** Reconcile never deletes harness-store files; an `unknown` row blocks any other **non-terminal** job with the same `spend_key` until resolved (rows owned by a terminal job never block; they are listed on the next approval screen); recovery actions are audit-logged with the evidence hash.
