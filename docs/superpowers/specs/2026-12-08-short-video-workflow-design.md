# One short video through AgentBridge (design, awaiting owner approval)

## Why
Prove one complete content workflow end to end, in small milestones with a visible result each. Extend to Grok, Gemini and other projects only afterwards.

## What gets made
One vertical (9:16) Short of about 30 seconds on the Linux "disk still full" hook (assumed; owner may change the topic). Made in the practice copy `trial/project`. Nothing in learnwithskdev is modified and nothing is published.

## Who does what
| Step | Tool | Through AgentBridge | Approval |
|---|---|---|---|
| Script and scene list | Claude | no (Director) | owner reads it |
| Still pictures (1-2) | Codex | existing `codex-cli` adapter | per job |
| Moving clips (1-2) | Google Flow via `tools/flow-mcp` | new adapter | per job (uses Flow credits) |
| Voice | Edge TTS `en-US-AndrewNeural`, rate +0%, pitch +0Hz | new adapter | none (free) |
| Join and captions | ffmpeg / flow-mcp `flow_assemble`, `flow_captions` | new step | none (local) |
| Final review | owner | existing review | accept or reject |

## Milestones
1. Script approved.
2. Voice file from Andrew, through AgentBridge.
3. Pictures from Codex.
4. One clip from Flow.
5. Finished video with captions.

## Constraints
- Andrew is the voice for all learnwithskdev videos. No ElevenLabs.
- Andrew is free but not offline: Edge TTS sends the script text to Microsoft's service.
- Captions as sidecar .srt, not burned in (series rule).
- Never overwrite; staged, validated, reviewed, then saved.
- Subscription or credit use needs per-job approval; zero automatic retries after an unclear outcome. No paid-API dispatch.
- Never silently resize.

## Approaches considered
1. AgentBridge runs each tool through an adapter (**chosen**: with ElevenLabs gone, no API key is needed).
2. Claude calls the tools itself, AgentBridge only records: faster, but does not prove task hand-off.

## Not yet verified (check before building each part)
- `edge-tts` is not on PATH; it needs installing into the AgentBridge venv.
- That the worker can drive flow-mcp over stdio, and that its Google sign-in is still valid.
- Job validation covers images and documents only: audio and video checks must be added.
- Flow drives a website in Chrome; it can break, and the Mac must stay awake. Owner to check Google's automation terms.

## Outcome (2026-12-08): all five milestones done, owner accepted video v2
- Final: `trial/project/exports/linux-disk-full-short/2026-12-08_linux-disk-full-short_youtube-shorts_v2.mp4` and `.srt`. Not published.
- Through AgentBridge: voice (edge-tts), two Codex stills (one earlier attempt `outcome_unknown`, prompt rule fixed), one Flow clip (18 credits).
- The Flow job is recorded `failed` (validator mistook the mp4 for svg; fixed). The same bytes were imported as a manual job.
- Assembly was a script (`projects/2026-12-08_linux-disk-full-short/build.py`), **not** an AgentBridge job. Next gap to close.
- Flow drew the gauge needle drifting off maximum; the clip was trimmed at 1.65 s.
- Later the same day: the build step became `ab build` (adapter `assemble`), and the Short was rebuilt through it (v3, 227 tests pass). `build.py` is superseded.
