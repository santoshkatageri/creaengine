# Security Model

Status: Proposed, 2026-12-06.

## Trust boundaries

| Actor | Trust | Can |
|---|---|---|
| Owner (terminal `ab`) | full | approve, deny, change policy |
| Director (Claude via MCP) | **untrusted for authority** | read, submit, review, cancel own jobs |
| Briefs, harness output, upstream MCP responses | **untrusted data** | never interpreted as instructions to creaEngine |
| Harness processes | least privilege, sandboxed by their own mechanisms | write to staging only |
| Code Mode scripts | untrusted code | call allowlisted functions inside Monty |

## Assets to protect

Existing brand assets and exports; the owner's harness logins (`~/.codex/auth.json` exists on this machine); API keys; subscription quota and paid credits; the integrity of `image-requests/`, `projects/`, `exports/`.

## Threats and controls

| # | Threat | Control |
|---|---|---|
| 1 | Prompt injection inside a brief or harness output tells the Director/worker to approve, overwrite, exfiltrate | Approval is not an MCP tool. Briefs are wrapped as data in the prompt packet. Worker acts only on structured job fields. |
| 2 | Path traversal / symlink escape on `output:` | `realpath` on every path; must be inside `output_roots`; symlinks leaving roots rejected; `..` and absolute paths outside roots -> `E_PATH_ESCAPE`. |
| 3 | Overwriting an existing asset | Harness writes only to staging; promotion uses exclusive create (`os.link` then unlink staging). Existing target -> `E_OUTPUT_EXISTS`; versioned `-vN` allowed per policy; overwrite needs per-job owner approval. |
| 4 | Runaway spend / quota burn | Capabilities carry `cost`; `subscription` and `paid` default to `approval=required`. Global concurrency 2, per-capability 1, max 1 attempt and no automatic retry for spend-bearing capabilities (2 for free ones), reserve-before-spawn spend ledger, daily attempt/credit caps, `--max-budget-usd` on Claude headless. |
| 5 | Model-generated code runs on the host | Code Mode only via Monty (separate worker process; no fs, env, net, subprocess). `ResourceLimits` and tool-call caps set ([ADR-002](ADR-002-CODE-MODE.md)). **No `exec`/`eval` of model text in the host process. Ever.** |
| 6 | Credential theft | creaEngine never opens harness credential files. Secrets are env-var names or Keychain references in config; subprocess env is an allowlist (PATH, HOME, locale, per-adapter vars). DB and logs redact values matching key patterns. |
| 7 | Harness permission bypass | No `--dangerously-bypass...`, `--yolo`, or equivalent flags, enforced by an argv denylist test. Official CLIs only, under the owner's own login; no token extraction, no scraping of web sessions, no multi-account rotation. |
| 8 | Workspace cross-talk | Each job bound to one workspace; adapters get `cwd=staging` and read-only `--add-dir` for declared references only. Reference paths must be inside the workspace. |
| 9 | Tampered audit trail | `job_events` is append-only with hash chain (`prev_hash`); `crea doctor` verifies. DB file mode 0600 in the owner's state dir. |
| 10 | Stale or hostile MCP upstream | Per-capability tool allowlist; upstream returns data only; downloads size-capped and type-checked; HTTP hosts allowlisted. |
| 11 | Code Mode cost amplification | Per-script job cap (20), tool-call cap (25), and the same global limits as direct calls. |
| 12 | Worker crash mid-write | Staging is per attempt and disposable; promotion is the only commit point; leases expire and re-queue. |

## Approval policy

`approval = auto` only for `free` capabilities that cannot spend quota or overwrite. Everything else is `awaiting_approval` until the owner acts via `crea approve <job>` (shows harness, cost class, output path, whether it exists) or an MCP elicitation answered by the owner in the Claude UI. Approvals are single-job, recorded with timestamp and exact job hash, and void if the brief hash changes.

Default-deny list, enabled only by owner config: paid MCP capabilities (vidIQ generation, ElevenLabs synthesis), any `rest` adapter, `allow_overwrite`.

## Project-rule alignment

`learnwithskdev/CLAUDE.md` says Claude only writes briefs and never runs paid tools. Default configuration honours that literally: Claude can **submit**, but nothing paid or subscription-backed starts without the owner's approval, and `manual` is the default route. If the owner amends the rule, only the approval defaults change.

## Out of scope for MVP

Multi-user auth, network-exposed server (stdio only; HTTP binds 127.0.0.1 with a random token if ever added), OS-level sandboxing of CLI harnesses beyond what they provide, encrypted DB.

## Verification

Tests required before M2 ships: path-escape suite, no-clobber race test (two promoters), argv denylist, env-scrub test, Monty escape probes (the spike set), audit hash-chain break detection, lease-expiry recovery.

## Approval enforcement

Approval is enforced where spend happens, not where requests arrive.

1. **Worker gate.** Only the worker can start a spend-bearing adapter. Its claim is one `BEGIN IMMEDIATE` transaction that requires a matching, unexpired, unused row in `approvals` (see [JOB_CONTRACT.md](JOB_CONTRACT.md#duplicate-spend-prevention)); no row, no `leased`. Adapters never read the approvals table and cannot start themselves.
2. **Approval binding.** Row = `(approval_id, job_id, job_hash, capability, adapter, output paths, max_attempts = 1, expires_at, created_at)`. `job_hash` covers spec, brief sha256 and outputs; any change voids it. Default expiry 24 h (confirmed by the owner 2026-12-06), **checked immediately before dispatch** inside the claim transaction, not only when the approval is created. Any change to the approved inputs or execution settings (spec, brief and referenced-file hashes, outputs, adapter, capability settings such as timeout and cost class) invalidates it. Consumed by the `reserved` ledger insert (`UNIQUE(approval_id)`). **One approval authorises one harness invocation, not necessarily one image-generation operation**: the model may perform several internal operations, and the event stream cannot enforce or fully audit that count.
3. **Who can write approvals.** Only `crea approve` writes them. The MCP server has no approve code path and no tool for it; the Code Mode allowlist excludes it. `crea approve` requires an interactive TTY (a guard against accidental and scripted use, **not a security boundary**: see item 6), displays harness, cost class, output path (and whether it exists) and prior attempts, and asks the owner to type the short job id. Approvals are written with `approved_by = tty:<user>`.
4. **MCP elicitation** (client-mediated) is allowed only for `auto`-eligible actions by default; for spend-bearing ones it is disabled unless the owner enables it, because its authenticity depends on the client UI.
5. **Tamper evidence.** Approval and spend events enter the hash-chained audit log; `crea doctor` flags an approval row with no matching log event.
6. **Defence in depth against a Director with a shell.** Claude Code and creaEngine run as the same OS user, so a Director allowed to run arbitrary Bash could invoke `ab approve`. **The TTY check does not stop this**: a same-user process can allocate a pseudo-terminal and type the confirmation. This was reproduced on 2026-12-06: a caller with no terminal ran `ab approve` under `pty.fork()`, typed the short job id, and an approval row `approved_by = tty:<user>` was recorded. The TTY requirement only blocks accidents, pipes and naive scripts. Controls that actually help: a Claude Code permission **deny** rule for `Bash(crea approve:*)`, `Bash(crea recover:*)`, the same two for the `ab` alias, and direct `sqlite3` on the state DB, and the audit check above. **Residual risk, stated plainly:** an agent that can execute arbitrary commands as the owner's user and defeat those rules is not contained; true separation needs a separate OS user or Keychain-gated signing, deferred past MVP.
7. **Tests:** worker refuses to lease without approval; refuses on expired, hash-mismatched and reused approval; MCP tool list contains no approve/recover/overwrite tool; `crea approve` fails without a TTY (guard behaviour only; a pty-allocating caller is explicitly *not* blocked, and that limitation is documented, not tested away).
