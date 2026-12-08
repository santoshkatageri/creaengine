# creaEngine: Architecture

Status: Proposed, 2026-12-06 (M1 core + manual adapter approved for implementation; Codex adapter and overall architecture still Proposed). Library choices: [ADR-001](ADR-001-LIBRARY-SELECTION.md). Code Mode: [ADR-002](ADR-002-CODE-MODE.md).

## Principle

creaEngine is a **deterministic control plane**. It contains no LLM. Judgement (what to make, whether it is good) belongs to the Director and the owner; creaEngine does bookkeeping, routing, enforcement and validation.

## Processes

```
 Claude Code (Director)
      | MCP over stdio                      owner terminal
      v                                          |
 +-------------------+     SQLite (WAL)     +----v-----+
 | creaengine-mcp    |<-------------------->| crea CLI |  approve, cancel, doctor
 | FastMCP server    |   <state>/ab.db      +----------+
 | tools (+CodeMode) |          ^
 +-------------------+          | leases, heartbeats
                                v
                      +--------------------+      subprocess / MCP client / HTTP / file-drop
                      | creaengine-worker  |----> codex exec | claude -p | gemini -p
                      | daemon, own PID    |----> elevenlabs-mcp, vidIQ (via FastMCP Client)
                      +--------------------+----> manual outbox/inbox (Khiladi, Antigravity GUI)
```

- **MCP server** is stateless and short-lived (one per Claude session). It only reads/writes the DB, so closing Claude loses nothing.
- **Worker** is a separate long-running process (foreground `crea worker`, optionally a launchd LaunchAgent). It claims jobs by lease, runs adapters, validates, updates state. It never talks to Claude.
- **CLI `ab`** is the owner's control surface: `submit`, `status`, `approve`, `deny`, `cancel`, `doctor`, `registry`. Approvals live here, not in the MCP tool list.

## Components

| Module | Responsibility | Source |
|---|---|---|
| `store` | schema, migrations, WAL, transactions | build (sqlite3) |
| `jobs` | state machine, idempotency, retry/lease logic | build |
| `registry` | capability catalogue from `capabilities.toml` + live health | build |
| `router` | deterministic selection: filter by capability, health, policy; order by owner preference then cost class | build |
| `policy` | approval rules, concurrency, retry, budget, workspace roots | build |
| `briefs` | parse `image-requests/*.md` front matter into a job spec | build |
| `validate` | output checks and no-clobber promote | build |
| `adapters/` | cli, mcp, manual (MVP); rest later | build, MCP via FastMCP Client |
| `server` | MCP tools, resources | FastMCP |
| `codemode` | optional wrapper | FastMCP `CodeMode` + Monty |
| `audit` | append-only, hash-chained event log | build |

## Data model (SQLite)

`jobs`, `job_events` (append-only audit), `attempts`, `approvals`, `artifacts` (path, sha256, size, mime, dims), `capabilities` (cache), `leases`, `snippets`, `meta`. Fields in [JOB_CONTRACT.md](JOB_CONTRACT.md). State lives in the owner's state dir (`~/Library/Application Support/AgentBridge/`), **not** in the workspace; the workspace gets only a git-ignored `.agentbridge/` for outbox, inbox and staging.

## Request flow (image brief)

1. Director calls `submit_brief(path="image-requests/gitops-long-thumbnail-16x9.md")`.
2. `briefs` parses front matter; refuses `status: draft`; resolves `output:` under allowed roots; computes `idempotency_key = sha256(workspace, brief content, output)`.
3. Router picks capability `image.generate` -> candidates. Policy marks the job `awaiting_approval` if the chosen capability is subscription/paid or the output exists.
4. Owner runs `crea approve <job>` (or answers an elicitation). Job becomes `queued`.
5. Worker leases job, builds the prompt packet from the brief (brief is wrapped as untrusted data), runs the adapter with `cwd` = a per-job **staging dir**.
6. Adapter returns candidate files; the worker copies them into per-attempt staging. `validate` checks the **staged copy** (type, dimensions, size, transparency, name). Nothing reaches `output:` yet.
7. Job -> `awaiting_review`. Director inspects the staged artifact via `get_job`, calls `review(job, accept|reject, note)`. Reject never touches final paths; a re-run needs fresh owner approval for spend-bearing capabilities.
8. On `accept`, job -> `promoting`: **staged artifact promotion** (below) -> `succeeded`.

## Staged artifact promotion

(Owner-confirmed 2026-12-06: validation establishes technical correctness; review establishes suitability.) Principle: the final path is written exactly once, only after validation **and** acceptance, and never by overwrite.

1. **Capture.** Adapter output is copied (never moved) into `<workspace>/.agentbridge/staging/<job>/<attempt>/`. For Codex the source is `~/.codex/generated_images/<thread_id>/` and stays untouched. Record source path, size, sha256.
2. **Validate staged copy** against the job's rules. Measured facts are stored even on failure (SPIKE-CODEX-001 produced 1254x1254 RGB; a 1280x720 or alpha requirement would fail with those numbers). No silent resize, crop or recolour. A transform to fit the brief, if the owner wants one, is a declared derived artifact with lineage (original kept); not in MVP. A dimension waiver requires owner approval.
3. **Review** happens on the staged file. Rejected files stay in staging until retention expires (default 7 days after terminal state).
4. **Promote on accept**, under a per-output-path lock: re-resolve `realpath`, confirm inside `output_roots`, then `os.link(staged, final)` (fails with `EEXIST` if anything appeared meanwhile, which is the TOCTOU guard), `fsync` the file and parent directory, verify sha256 at the final path, record the artifact, then unlink the staged name. If staging and target are on different filesystems: copy to a temp name inside the target directory with `O_EXCL`, `os.link` that to the final name, unlink the temp. `rename` over an existing path is forbidden. Missing parent directories are created only inside `output_roots`.
5. **Failure of promotion** (`EEXIST`, hash mismatch, I/O error) leaves the job in `promoting` with the staged file intact and an `E_PROMOTE_*` error; the owner resolves it (version suffix, waive, abandon). Never auto-retry with `--force`.
6. **Existing assets** are never opened for writing by any component other than this exclusive create.

## Existing-rule preservation

- `output:` is the only destination; no other path is ever written outside staging.
- Existing file at `output:` -> `E_OUTPUT_EXISTS`; owner may approve a `-v2` suffix (the Khiladi rule) but never an overwrite by default.
- `status: ready` is read, never written. Brief files are read-only to creaEngine.
- Brand-kit rules stay in the brief text; creaEngine forwards the brief and referenced files verbatim and checks mechanical acceptance (size, alpha, no overwrite). Subjective checks (palette, style) go to Director review.

## Worker semantics

Lease 60 s, heartbeat every 15 s, expired lease -> job returns to `queued` with `attempt` unchanged and an event noting the crash. Global concurrency 2, per-capability 1 by default (Codex runs share `~/.codex/generated_images`, so one at a time keeps harvesting unambiguous). Adapter timeout default 15 min. **Automatic retries apply only to `free` capabilities** (cap 2, backoff 30 s, 120 s). `subscription` and `paid` capabilities get **zero automatic retries and zero automatic lease-expiry requeues**: an uncertain outcome goes to `outcome_unknown` for owner recovery ([JOB_CONTRACT.md](JOB_CONTRACT.md#ambiguous-outcome-recovery)).

## Failure handling

Every adapter exit maps to one of: success with artifacts, `retryable` (timeout, rate limit, crash), `terminal` (policy, bad brief, auth), `needs_manual` (harness cannot do it). The worker never retries `terminal`.

## Configuration

**Workspace settings live in the owner's state DB, not in the workspace** (M1 implementation): output roots, brief dirs, `max_artifact_bytes` and the manual-adapter `settle_s` are registered with `crea workspace add` and stored in the state directory (`~/Library/Application Support/AgentBridge`, or `AB_STATE_DIR`). A config file inside the workspace would be writable by the same agents the output roots are meant to constrain, so an agent could widen its own sandbox; it is therefore never read. `capabilities.toml` (state directory, optional; defaults to manual-only) holds harness entries (cost class, approval, concurrency, timeout). Approvals bind to a capability's execution settings, so editing `capabilities.toml` invalidates outstanding approvals by design. Validator rules per job type and preferred capability order remain Proposed. No secrets in either; secrets are env-var or Keychain references.

**M1 limitation:** free-capability retries are immediate (max 2 attempts); the 30 s / 120 s backoff above is deferred to M2. Spend-bearing capabilities never auto-retry regardless.

## Open items

Codex headless image harvesting (see ADR-001), remote-OAuth MCP from the worker (vidIQ), whether Antigravity ever gets a scriptable surface.

## Runtime and video workflow boundary

- **Runtime** (`creaengine/`): runs single jobs through adapters; approvals, concurrency, retries, attempts, recovery, validation through the `Validator` interface (`validation.py`), review and promotion. It stores no production state. It offers two seams: `jobs.submit(link=...)` (commit the job together with the caller's own record) and `store.migrate(component, versions)` (additive per-component schema).
- **Video workflow** (`creaengine/video/`): `series.py` (settings), `shorts.py` (the fixed `shorts/1` steps and hand-offs), `production.py` (state and coordinator), `media.py` (media checks), `storyboard.py` (`crea build`), `surface.py` (CLI and MCP).
- Still shared, not yet separated: the job type to capability table in `registry.py`, the media adapters in `adapters/`, and `cli.py`/`server.py`, which compose both layers. `validation.default_validator()` and `service.submit_storyboard` point into the video layer so existing callers keep working.

See [PRODUCTION_WORKFLOW.md](PRODUCTION_WORKFLOW.md).
