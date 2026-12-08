# M1 Core Runtime Implementation Plan

> Execution: native, in one session (owner instructed "proceed with M1"). TDD per module: failing test, implement, pass.

**Goal:** SQLite job store, independent worker, manual adapter, minimal registry, staging, validation, Director review and exclusive-create promotion. No paid dispatch, no Codex adapter.

**Architecture:** [ARCHITECTURE.md](../ARCHITECTURE.md), [JOB_CONTRACT.md](../JOB_CONTRACT.md), [ADAPTER_CONTRACT.md](../ADAPTER_CONTRACT.md), [SECURITY_MODEL.md](../SECURITY_MODEL.md). Spec for M1: [MVP_ROADMAP.md](../MVP_ROADMAP.md#m1-core-and-manual-path-approved-for-implementation-2026-12-06).

**Tech stack:** Python >=3.11 stdlib (sqlite3, threading, os dir_fd), `fastmcp==4.2.7` only for `server.py`, `pytest`.

## Global constraints
- Core has no third-party runtime dependency; only `server.py` imports fastmcp.
- Harness never writes final paths; final path written only by `os.link` exclusive create after Director accept.
- Spend-bearing capability (`cost != free`): approval + reserve-before-spawn + no automatic retry. M1 ships **no** real spend-bearing adapter; the fake adapter proves the gates.
- `fake` adapter is test-only (`allow_fake=True`).
- Workspace config (output roots, brief dirs) is owner-registered in the state DB, never read from the workspace, so a harness cannot widen its own sandbox.

## Review focus (failure modes the tests must pin)
1. Briefs without front matter, with template outputs (`<name>`, `+ .svg`) or non-raster outputs: classified, never crashed on.
2. Symlinked directory component inside `output_roots` (brand-kit symlinks into `assets/images/`): rejected for writes.
3. Half-written manual drop: not picked up until settled; extra files make an explicit unresolved result, never "newest wins".
4. Approval expiry / changed inputs between approval and dispatch.
5. Crash at every promotion step.

## Tasks
| # | Module | Tests (file) |
|---|---|---|
| 1 | `errors`, `paths` | `test_paths.py` |
| 2 | `store`, `registry`, workspace records | `test_store.py` |
| 3 | `jobs` (submit, approve, claim, leases, review, cancel) | `test_jobs.py`, `test_concurrency.py` |
| 4 | `validate` | `test_validate.py` |
| 5 | `promote` (+ reconcile) | `test_promote.py` |
| 6 | `adapters`, `pipeline`, `recovery`, `worker` | `test_worker.py`, `test_recovery.py` |
| 7 | `briefs`, `server`, `cli` | `test_briefs.py`, `test_server.py`, `test_cli.py`, `test_restart.py` |

Done = `pytest` green, plus a read-only `ab scan` over `learnwithskdev/image-requests` and one manual-adapter end-to-end in a scratch workspace.
