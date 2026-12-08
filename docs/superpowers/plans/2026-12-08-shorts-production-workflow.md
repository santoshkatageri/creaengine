# Shorts production workflow (`shorts/1`): implementation plan

**Goal:** one durable, resumable record that links every job and output of a Short, on top of the existing runtime. Offline only; no live harnesses.

## Boundary

- Runtime (`creaengine/`): jobs, adapters, approvals, retries, recovery, staging, review, promotion. Gains only: a component schema migration helper, a `link` hook inside `jobs.submit` (job insert and workflow link commit together), a validator interface, and `instructions` in manual packets.
- Video layer (`creaengine/video/`): series settings, the fixed step graph and hand-offs, production state, coordinator, media validation, storyboard build, and the production CLI/MCP surface.

## Steps and hand-offs

| Step | Job type | Automation | Inputs | Outputs |
|---|---|---|---|---|
| script | content | manual | topic | `script.txt` |
| narration | voice | edge-tts or manual | script | `narration.mp3` |
| timings | content | manual | script, narration | `timings.json` |
| storyboard | content | manual | script, timings | `storyboard.json` (scenes, image and motion prompts) |
| image:<scene> | image | codex-cli or manual | storyboard, brand references | `<scene>.png` |
| clip:<scene> | video | flow-mcp or manual | storyboard, image | `<scene>.mp4` |
| assemble | assemble | local build or manual | narration, timings, storyboard, images, clips | `.mp4`, `.srt` |

Outputs live at `<output_dir>/<production>/<step>/g<generation>/`, so nothing is ever overwritten.

## Rules

- Schedule only when every dependency is accepted and its files match the recorded hashes.
- The coordinator never resubmits on its own. Failed, rejected and stale steps need `rebuild`.
- `rebuild` marks every dependent with a job stale and cancels dependent jobs that have not started.
- `rebuild` refuses while the step's job is running, in review, being promoted or `outcome_unknown`.
- Creating a production grants no approval.

## Tasks

1. Migration helper, `link` hook, validator interface; existing suite stays green.
2. `video/series.py`, `video/shorts.py`, `video/media.py`.
3. `video/production.py` (state and coordinator).
4. `video/surface.py` (CLI and MCP), edge-tts honours `spec.voice`.
5. `tests/test_production.py` for the eight required demonstrations; docs.
