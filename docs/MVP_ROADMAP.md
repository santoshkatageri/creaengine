# MVP Roadmap

Status: Proposed, 2026-12-06. Each milestone ends in something the owner can use on `learnwithskdev`.

## M0: Research spike (done)

Result: ADR-001/002 evidence. Throwaway code stays out of the product. Regression probes (Monty limits, CodeMode e2e, mount/proxy) get promoted to `tests/spike/`.

## Spike 2 (done 2026-12-06 with the owner's yes; n = 1, passed with limits)

Result: [SPIKE-CODEX-001](spike/codex-001/SPIKE-CODEX-001.md). Headless generation works; output is outside our control for size/alpha (1254x1254 RGB); generation is invisible in events; allowance cost not reported. A second spike (exact size/transparency steering, reference images, kill/recovery path) is a prerequisite of M2 and needs its own owner approval.

Original plan, kept for context:

One real `codex exec` image generation in a throwaway staging dir, using the owner's Codex login. Questions: does headless exec generate an image under `--sandbox workspace-write`? Where does the file land (staging vs `~/.codex/generated_images/<thread>/`)? Does `--json` expose the thread id? Does `--ignore-user-config` break auth? Cost: one image of subscription quota. Not run yet because the project rule forbids generation without a direct ask.

## M1: Core and manual path (approved for implementation 2026-12-06)

- Package skeleton (`creaengine/`, Python >=3.11, pinned deps, `venv`).
- SQLite store, migrations, state machine, audit chain, idempotency.
- Brief parser; `scan_briefs` over the 25 existing briefs (drafts refused, ready accepted).
- Validator + no-clobber promoter (PNG/JPEG/WebP header parsing, no Pillow).
- `manual` adapter with outbox/inbox; `ab` CLI: `submit`, `status`, `approve`, `doctor`.
- FastMCP server with the tools in [JOB_CONTRACT.md](JOB_CONTRACT.md).
- Worker v0 (foreground), lease + heartbeat.

Done when: a ready brief becomes a job, the owner drops a file in the inbox, validation promotes it to `output:`, the Director reviews it, and killing the worker mid-job loses nothing.

## M2: Codex adapter (adapter implemented and tested offline 2026-12-06; still Proposed until live-verified). Preconditions: M1 passes; then separately bounded live Codex tests for reference inputs, transparency and dimensions (each with its own owner approval); crash recovery is tested with the fake adapter first, and a live interruption test is reserved for behaviour simulation cannot establish

CLI adapter with argv denylist and env scrub; Codex harvesting; retry/backoff; concurrency limits; `crea worker` as launchd agent (optional). Claude headless and Gemini adapters for text/content jobs.

Status: `adapters/codex.py` is implemented and covered by 32 offline tests with a fake `codex` executable (dispatch, thread-id persistence, thread-scoped collection, cancel/timeout/process-group cleanup, restart recovery, `outcome_unknown` with zero retries). The live transparency plan passed once (2026-12-07, n = 1). Not yet done: the live dimensions plan (unapproved), a real brief run (unapproved), interruption (deferred). Exact dimensions and transparency remain unverified capabilities; the adapter never resizes or removes backgrounds.

Done when: one `ready` thumbnail brief round-trips through Codex into the correct `output:` path with approval, validation and review, without a human touching files.

## M3: Registry and routing (~1-2 days)

`capabilities.toml`, preflight health, `explain_route`, owner preference order, MCP adapter via FastMCP Client with tool allowlist (start read-only/free, then ElevenLabs behind approval). Decide vidIQ based on OAuth-from-worker test.

## M4: Code Mode and snippets (~1-2 days)

Opt-in `--code-mode` endpoint, allowlist and limits from ADR-002, snippet table with hash-pinned review. Gate: only if the owner finds batch operations tedious through plain tools.

## M5: Hardening

Security test suite from [SECURITY_MODEL.md](SECURITY_MODEL.md), `crea doctor`, backup/restore, docs, upgrade drill for `fastmcp`/`mcp` bumps.

## Deferred

REST adapter, UI/dashboard, Antigravity automation, multi-workspace scheduler, pydantic-ai worker, cross-machine queue, per-job cost accounting beyond caps.

## Risks to watch

| Risk | Early signal | Fallback |
|---|---|---|
| Codex output cannot meet exact size/alpha requirements | Spike 2 returned 1254x1254 RGB; a second spike confirms | Declared derived-artifact step or owner waiver; else Codex stays `manual` for those briefs |
| `fastmcp.experimental.CodeMode` API moves | upgrade breaks `codemode.py` | disable endpoint; plain tools unaffected |
| `mcp` 2.x / FastMCP pin churn | resolver conflicts | lockfile with hashes, upgrade drill |
| Remote OAuth MCP unusable headless | vidIQ preflight `auth_required` | keep vidIQ Director-side only |
| Harness CLI flags change (Codex is an alpha build) | adapter conformance test fails | pin tested version in `capabilities.toml`, warn on mismatch |

## Decisions needed from the owner

1. Approve the green path (M1 manual+validator first, Codex after Spike 2).
2. Strict vs amended `CLAUDE.md` rule on generation (default: strict).
3. Permission for a second bounded Codex spike (size/alpha steering, reference images, kill/recovery path). Spike 1 is done.
4. Where the creaEngine repo lives (suggested: `/Users/spk/workspace/creaengine`, separate from `learnwithskdev`).
