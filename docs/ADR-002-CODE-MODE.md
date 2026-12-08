# ADR-002: Code Mode (optional programmable orchestration)

- Status: **Proposed** (2026-12-06)
- Depends on: [ADR-001](ADR-001-LIBRARY-SELECTION.md)

## Context

Cloudflare's Code Mode idea: instead of the model calling many tools one by one, it writes a small program against a typed API of those tools, and the program runs in an isolate that can only reach the tools it was handed. Wins: fewer round trips, intermediate data stays out of the model's context, tool catalogue is discovered progressively (search -> schema -> execute).

FastMCP 4.2.7 ships the same pattern for Python: `CodeMode` transform exposing `search`, `get_schema`, `execute`, running code in Monty. It lives under `fastmcp.experimental`.

## Decision

1. Traditional MCP tools are the **primary, always-on** interface. They are sufficient for every MVP workflow.
2. Code Mode is an **opt-in second endpoint** (`crea serve --code-mode`), off by default, using FastMCP's `CodeMode` + `MontySandboxProvider`. We do not write our own sandbox or interpreter.
3. The sandbox sees only a **read/submit allowlist** (below). It cannot approve, overwrite, cancel others' jobs, or reach files, env, network or subprocesses.
4. Pin `fastmcp` and `pydantic-monty` exactly; wrap `CodeMode` construction in one module (`creaengine/codemode.py`) so an upstream API move is a one-file fix.

## What we take from Cloudflare (ideas, not code)

| Cloudflare concept | creaEngine equivalent |
|---|---|
| Progressive tool discovery | FastMCP `search` / `get_schema` over the registry |
| Sandboxed execution | Monty worker process with `ResourceLimits` |
| Service connectors / bindings (code never holds keys) | Adapters run host-side; sandbox only receives tool functions. Secrets never enter the sandbox. |
| Durable execution | SQLite jobs + worker; a Code Mode script only *submits and polls*, it never blocks on a long job |
| Approval policies | `awaiting_approval` state; approval only via CLI/elicitation, never a tool the model can call |
| Reusable workflow snippets | `snippets` table: named, versioned, hash-pinned Monty scripts, human-reviewed before they become callable |

Not adopted: Workers, Durable Objects, V8 isolates, `@cloudflare/codemode` (TypeScript, requires a Workers loader).

## Sandbox allowlist

Exposed to Monty as external functions: `list_capabilities`, `submit_job`, `get_job`, `list_jobs`, `wait_job(timeout<=20s)`, `validate_output` (dry run), `run_snippet`.
Never exposed: `approve_*`, `allow_overwrite`, `retry_beyond_limit`, `cancel_all`, any adapter secret, raw adapter invocation.

## Limits (starting values)

| Limit | Value | Source |
|---|---|---|
| `max_tool_calls` per execute | 25 (FastMCP default 50) | `CodeMode(max_tool_calls=...)` |
| `max_feed_duration_secs` | 10 | Monty `ResourceLimits` |
| `max_memory` | 64 MB | Monty `ResourceLimits` |
| `max_recursion_depth` | 200 | Monty `ResourceLimits` |
| `wall_clock_timeout_secs` | 30 | `CodeMode` |
| jobs submitted per execute | 20 | enforced in our `submit_job` wrapper |

Spike results confirming these controls work (timeout, memory, recursion, fs/subprocess denial) are in ADR-001.

## Risks and mitigations

- **Experimental API.** Pin; one wrapper module; spike tests re-run on upgrade.
- **Callbacks outlive sandbox** (`monty#821`). Our callbacks are DB-only, idempotent via job idempotency keys.
- **Model-written code as injection channel.** Briefs and harness output are data; they are never concatenated into executable code. Scripts are logged verbatim in the audit log with a hash.
- **Cold start ~1.7 s** for the first session; keep a warm pool in the MCP process.
- **Cost amplification** (a loop submitting paid jobs). Per-script job cap plus global concurrency, retry and daily budget limits ([SECURITY_MODEL.md](SECURITY_MODEL.md)); paid capabilities always require approval regardless of caller.

## When to use which

- One job, simple status check: traditional tools.
- "Submit all `status: ready` briefs for episode X, wait for the first batch, summarise failures": Code Mode, or a saved snippet.

## Revisit when

FastMCP promotes `CodeMode` out of `experimental`, or Monty reaches 2.0, or a snippet library has proven valuable enough to justify review tooling.
