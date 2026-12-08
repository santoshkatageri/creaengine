# creaEngine: Product Brief

Status: Proposed, 2026-12-06. Owner: Santosh.

## One line

A local-first MCP gateway and job runtime that lets Claude Code direct several AI harnesses (Codex, Gemini CLI, Claude headless, MCP services, human/GUI agents) through one contract, with durable state, validation and approvals, and no LLM of its own.

## Problem

In `learnwithskdev`, Claude writes Markdown briefs into `image-requests/` and a human carries each one to another tool (Khiladi, a ChatGPT agent; or a CLI) and carries the result back. Nothing tracks whether a brief was picked up, whether the file landed at the right `output:` path, whether it matches the size and rules, or whether Claude has reviewed it. 25 briefs sit in that folder today.

## Users

- **Director**: Claude Code, via MCP. Plans, submits, reviews. Never holds credentials, never approves its own spending.
- **Owner**: Santosh. Approves paid/subscription runs and overwrites, owns `status: ready`.
- **Workers**: external harnesses doing the generation.

## Goals

1. Submit a `status: ready` brief as a job with one call, and see it through dispatch, output validation, and Director review.
2. Preserve every existing rule: brand-kit, `output:` paths, never overwrite, briefs are owner-controlled.
3. Provider independent: adding a harness means a config entry plus an adapter, not a rewrite.
4. Survive Claude sessions closing; resume after reboot.
5. Generic enough for non-image work (content, code, audio) without schema changes.

## Non-goals

Hosting, multi-user, a GUI, a custom agent framework, running an LLM inside creaEngine, replacing harness permission systems, circumventing subscription limits.

## Anti-goals (would be failure even if it "works")

- A harness writes straight onto an existing asset.
- The Director approves its own paid job.
- Anything edits `image-requests/`, `projects/` or `exports/` (the Khiladi prompt forbids it).
- Secrets or harness auth tokens are read, copied or logged.
- Setup needs Redis, Docker, cloud accounts or an extra paid API.

## Success criteria for the first use case

- All 25 existing briefs parse; drafts are refused, `ready` ones accepted.
- A brief submitted to the **manual** adapter produces a task packet, and the file dropped at `output:` is validated (existence, type, dimensions, transparency where required, no clobber) and marked done with no further human bookkeeping.
- Same brief to the **Codex** adapter ends in the same validated state. SPIKE-CODEX-001 shows headless generation works but returned 1254x1254 RGB, so exact-size and transparency briefs need a second spike (or an owner-approved waiver) before this criterion is realistic.
- Killing and restarting the worker mid-job loses no job.
- Re-submitting an identical brief is a no-op (idempotent).

## Open decision that changes scope

`CLAUDE.md` currently says Claude "does not generate assets" and never runs paid tools. creaEngine can route a job to Codex or a paid MCP. The owner must decide: keep the rule (creaEngine only runs `manual` and approved-by-owner jobs, Claude merely submits), or amend it to "Claude may submit; the owner approves each paid/subscription run". The design supports both; default is the strict reading.

See [ARCHITECTURE.md](ARCHITECTURE.md), [MVP_ROADMAP.md](MVP_ROADMAP.md).
