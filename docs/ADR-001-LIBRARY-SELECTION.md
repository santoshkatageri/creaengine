# ADR-001: Library selection (reuse / build / defer)

- Status: **Proposed** (2026-12-06). Owner approved M1 (core runtime + manual adapter) for implementation on 2026-12-06. The Codex adapter and the overall architecture remain Proposed until their open questions are resolved.
- Basis: Phase 0 spike run on the owner's Mac (Python 3.15.2, macOS 26, arm64). Evidence below was observed, not assumed. Items marked **UNVERIFIED** were not tested.

## Decision

Reuse **FastMCP** (server, client, mount/proxy, optional Code Mode), **pydantic** (models) and **pydantic-monty** (sandbox, only through FastMCP's `CodeMode`). Use stdlib **sqlite3** and **subprocess/asyncio** for the store and worker. Build the job runtime, registry, validator and adapters ourselves. Defer pydantic-ai, `fastmcp-tasks`/Docket, REST adapter and any UI.

| Concern | Choice | Licence | Why |
|---|---|---|---|
| MCP server + client | `fastmcp` 4.2.7 | Apache-2.0 | Python >=3.11; pulls official `mcp` 2.3.0 (MIT). Mount, proxy, middleware, elicitation all present. |
| Protocol types | `mcp` 2.3.0 (transitive) | MIT | Do not depend on it directly; FastMCP pins `mcp>=2.3,<3`. Pin both. |
| Models/validation | `pydantic` 2.14 | MIT | Already a FastMCP dependency. |
| Sandbox | `pydantic-monty` 1.7.0 via `fastmcp[code-mode]` | MIT | Rust interpreter, no fs/env/net unless granted. See ADR-002. |
| Durable state | stdlib `sqlite3`, WAL | public domain | Local-first, zero services. |
| Worker | own, ~400 lines | n/a | Required by the "survives MCP client lifecycle" constraint. See comparison below. |
| Agent framework | **defer** `pydantic-ai-slim` 2.79.0 (MIT) | MIT | Brings an LLM loop creaEngine must not have. Revisit only for an optional "LLM-backed worker" adapter. |
| Cloudflare `agents` / `@cloudflare/codemode` | **ideas only** | MIT-style, TS | TypeScript and Workers loader; Cloudflare infra would become mandatory. |

## Evidence from the spike

**FastMCP Code Mode.**
- Lives at `fastmcp.experimental.transforms.code_mode.CodeMode` (the `experimental` namespace is the main stability risk). Extra: `fastmcp[code-mode]` -> `pydantic-monty>=1.1,<2`.
- Spike: wrapped a 2-tool server with `mcp.add_transform(CodeMode())`. `list_tools` returned only `search`, `get_schema`, `execute` (progressive discovery). One `execute` call chained `submit_job` then `get_job` and returned the result. `import os` inside `execute` failed with `PermissionError`.
- Defaults: `max_tool_calls=50`, `max_feed_duration_secs=30`, `max_memory=100 MB`, optional `wall_clock_timeout_secs`.

**Monty 1.7.0 probes** (each run in a fresh `AsyncMonty` checkout):

| Probe | Result |
|---|---|
| arithmetic, class definitions, `json`/`re`/`typing`/`asyncio` imports | works |
| `import os; os.listdir('/')`, `open('/etc/passwd')`, `Path.read_text` | `PermissionError` (fs denied by default) |
| `import subprocess` | `ModuleNotFoundError` |
| `__import__` | `NameError` |
| `while True: pass` with `max_feed_duration_secs=0.5` | `TimeoutError` at 500 ms |
| `[0]*10**9` with `max_memory=50 MB` | `MemoryError` |
| unbounded recursion with `max_recursion_depth=100` | `RecursionError` |
| host callback passed via `external_lookup` | works, returns host value |

- Cold start of the first worker was ~1.7 s; subsequent sessions from the pool took ~5-7 ms.
- Monty runs in a **separate worker process** (`worker_pid` exposed), which is useful for isolation.
- FastMCP's own source notes that Monty leaves host callbacks running after a sandbox exits (`pydantic/monty#821`). Mitigation: callbacks must be idempotent and short; creaEngine callbacks only touch SQLite.

**Composition and proxy.** `parent.mount(child, namespace="eleven")` exposed `eleven_ping`; `create_proxy(child)` exposed `ping` and forwarded calls. Both work in-process. **UNVERIFIED:** proxying a remote OAuth server (vidIQ) from a headless worker.

**Background tasks** (Phase 0 item 7):

| Option | Survives Claude session? | Needs extra infra | Fit |
|---|---|---|---|
| Claude Code background commands / subagents | No (tied to the session) | none | UNVERIFIED by test; per tool contract they report back into the session. Good for short waits, wrong for hour-long generation queues. |
| `fastmcp-tasks` (SEP-2663) | Server-side yes, with a Redis-backed Docket | Docket (`pydocket` 0.33.2, MIT). Installing it pulls the `redis` Python client and `burner-redis` as hard dependencies. | **Corrected 2026-12-06.** An earlier draft said it "requires Redis". Verified: Docket accepts a `memory://` URL served in-process by `burner-redis` (docstring: "in-memory backend for testing"), so a Redis *server* is not strictly needed to run it. But (a) the memory backend lives inside one process, so it is not durable across restarts and not shared with a separate worker, and (b) a durable multi-process setup needs a real Redis server, which breaks the no-Redis constraint. It also adds Redis client libraries and ~15 transitive packages. Not chosen; SQLite gives durability with no server. |
| Codex `codex queue` / `app-server` | Per Codex session | Codex-only | Not harness-neutral. |
| **SQLite + separate worker** | **Yes** | none | **Chosen.** |

**Harness inventory.**

| Harness | Found | Headless surface (from `--help`) | Verdict |
|---|---|---|---|
| Claude Code 2.1.337 | `~/.local/bin/claude` | `-p`, `--output-format json/stream-json`, `--allowed-tools`, `--disallowed-tools`, `--permission-mode`, `--max-budget-usd`, `--json-schema`, `--strict-mcp-config`, `--no-session-persistence`, `--add-dir` | Good worker for text/code/content jobs. |
| Codex 0.173.0-alpha.4.1 | Bundled in `ChatGPT.app/Contents/Resources/codex-cli/bin/codex`; **not on PATH** | `exec`, `--sandbox`, `--cd`, `--add-dir`, `--ephemeral`, `--ignore-user-config`, `--json`, `--output-schema`, `-o`; feature `image_generation` = stable | Candidate for image jobs. Adapter must resolve the binary path explicitly. |
| Gemini CLI 0.70.0 | `gemini` on PATH | `-p`, `-o json`, `--approval-mode default/auto_edit/yolo/plan`, `--policy`, `--include-directories`, `--acp` | Text/code worker. No image-generation claim made. |
| Antigravity | `/Applications/Antigravity.app`, GUI only; only `agy-desktop-*` helpers, no CLI on PATH | none found | Treat as **manual adapter** target. |

**Codex headless image generation: closed for n = 1 by [SPIKE-CODEX-001](spike/codex-001/SPIKE-CODEX-001.md) (one bounded run, 2026-12-06): `codex exec` generated a 1254x1254 RGB PNG headlessly; file lands in `~/.codex/generated_images/<thread_id>/`; no generation event in `--json`; image-allowance cost not reported. The paragraph below is the pre-spike state, kept for the record.** *(pre-spike: partially answered, not closed.)* `image_generation` is a stable feature and `~/.codex/generated_images/<thread-id>/exec-*.png` holds 50 images from earlier Codex runs. That proves Codex can generate images and shows **where it writes them (its own folder, not the brief's `output:` path)**. It does **not** prove `codex exec` generates images non-interactively under a workspace-write sandbox. Closing this needs one real generation, which spends subscription quota and falls under the project's "never generate / run paid tools" rule, so it needs the owner's explicit yes.

**MCP integrations.** `elevenlabs-mcp` 0.12.2 (MIT, official, stdio, needs `ELEVENLABS_API_KEY`, usage is paid). vidIQ is a hosted HTTP MCP at `https://mcp.vidiq.com/mcp` (already in the project's `.mcp.json`, OAuth, credit-metered). ElevenLabs tools visible in the Claude desktop app are a claude.ai connector and are **not** reachable from a worker process; the worker needs its own `elevenlabs-mcp` install and key.

**Supply chain notes.** The PyPI project named `monty` is unrelated to Pydantic's; install only `pydantic-monty`. `uv` is not installed; plain `venv` + `pip` works. Lock with hashes and pin exact versions because `mcp` went to a 2.x major and `fastmcp.experimental` can change.

## What we build

Store schema and migrations; job state machine; lease/heartbeat worker; capability registry and deterministic router; output validator and no-clobber promoter; approval gate; audit log; adapters (cli, mcp, manual first; rest later); brief parser for `image-requests/*.md`.

## What we defer

pydantic-ai; Docket; REST adapter; UI; Antigravity automation; multi-machine; any LLM inside creaEngine.

## Consequences

- We own ~1.5k lines of runtime code but zero infrastructure.
- Code Mode stays optional and pinned; losing it costs nothing because every capability is also a plain MCP tool.
- Bumping `fastmcp` requires re-running `spike/` tests (kept in repo as regression tests).
