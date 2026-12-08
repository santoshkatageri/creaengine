# creaEngine (M1)

creaEngine is a multi-harness execution runtime.

Local-first MCP gateway and durable job runtime. Claude Code (the Director) submits jobs over MCP; a
separate worker process runs them through adapters; results are staged, validated, reviewed, then
promoted with exclusive-create (never overwriting). State is one SQLite file. No LLM inside, no cloud.

Status: M1 (core runtime + manual adapter) implemented. **No paid dispatch exists**: only the manual
adapter and a test-only fake adapter. The Codex adapter and the overall architecture remain Proposed
(see `docs/`).

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest tests            # 227 tests, no network, no subscription usage
crea workspace add /path/to/repo --output-root assets
crea scan --workspace /path/to/repo            # read-only
crea worker                                    # separate process
crea serve --workspace /path/to/repo           # stdio MCP server for Claude Code
```

Owner-only actions (`approve`, `deny`, `allow-versioned`, `recover`) are deliberately not MCP tools and ask for an
interactive terminal. That TTY check guards against accidents and scripts; it is **not** a security boundary against
a same-user agent that allocates a pty. See `docs/SECURITY_MODEL.md` (item 6).

`crea build --workspace <repo> <storyboard.json>` queues a free, local video build (stills and clips plus a voice
track into an .mp4 and .srt, held for review). The file format is documented in `src/creaengine/storyboard.py`;
register it with a capability `id="video.assemble"`, `adapter="assemble"`.

## Names kept from before the rename (AgentBridge)

These hold persisted data or are part of existing setups, so they are unchanged for now:

- state directory `~/Library/Application Support/AgentBridge` (`~/.local/share/agentbridge` elsewhere)
- database file `agentbridge.db`
- the per-workspace `.agentbridge/` folder (staging, inbox, outbox, logs)
- environment variables `AB_STATE_DIR`, `AB_ALLOW_FAKE`, `AB_LIVE_ROOT`
- the `ab` command, a deprecated alias of `crea`
- error codes and class names starting `E_` / `Ab`

If a registered workspace moves, leave a symlink at the old path and add `{"<old>": "<new>"}` to
`workspace-moves.json` in the state directory. Stored records are not rewritten.

## Productions (Shorts)

`crea production create|status|advance|resume|rebuild` links every job and file of one Short, and resumes after a restart. See [docs/PRODUCTION_WORKFLOW.md](docs/PRODUCTION_WORKFLOW.md).

## What is waiting for you

`crea inbox` lists approvals, reviews, missing files and problems, named by topic and step. See [the production workflow](docs/PRODUCTION_WORKFLOW.md#the-inbox).
