# Making a Short (`shorts/1`)

A production is one saved record of a Short: topic, a frozen copy of the series settings, each step, its job, and the exact files (with hashes) that were accepted.

## What is automated and what is manual

| Step | Done by |
|---|---|
| script, caption timings, storyboard | by hand (no integration exists) |
| narration | Edge TTS if configured, else by hand. Edge TTS sends the text to Microsoft. |
| pictures | Codex if configured (owner approval per picture), else by hand |
| clips | Flow if configured (owner approval per clip, a Flow project already open), else by hand |
| assemble | local build if configured, else by hand |
| scheduling, hand-offs, hashes, staleness | automatic |
| running jobs | `crea worker` |
| approval, review, recovery | you |

## Setup

`<state dir>/capabilities.toml` must offer a manual `content.write` capability, plus whatever else you use. A file that only lists the automated adapters leaves the script step blocked.

```toml
[[capability]]
id = "content.write"
adapter = "manual"
timeout_s = 3600
```

Add the same kind of `manual` entry for `voice.generate`, `image.generate`, `video.generate` if you want `rebuild --manual` to work for them.

`<workspace>/series/learnwithskdev.toml`:

```toml
voice = "en-US-AndrewNeural"
aspect_ratio = "9:16"
size = [1080, 1920]
target_seconds = 30
fit = "contain"   # or "cover" (fill the frame, crop the overflow)
brand_references = ["brand-kit/presenter/pose.png"]   # use real files; pinned by hash
output_dir = "assets/shorts"                          # must be inside an output root

[adapters]          # leave a line out to use the cheapest capability (manual)
voice = "edge-tts"
image = "codex-cli"
clip = "flow-mcp"
assemble = "assemble"

[clip]
max_credits = 20
duration = 6
```

## Commands

With a non-default state folder, put `--state-dir <dir>` after `crea`. The commands that `status` suggests already include it.

Keep a worker running in a second terminal:

```bash
crea worker
```

```bash
crea production create "Why is the disk still full?" --workspace /path/to/ws --series learnwithskdev
```

```bash
crea production status <production>
```

`status` names the blocking step and the exact next action. Depending on it:

```bash
crea approve <job>
```

```bash
crea review <job> accept
```

Manual steps: read `.agentbridge/outbox/<job>.md`, save the named files into `.agentbridge/inbox/<job>/`.

After each acceptance, schedule what became eligible:

```bash
crea production advance <production>
```

After a restart:

```bash
crea production resume --workspace /path/to/ws
```

Redo one step, then the work that became stale because of it:

```bash
crea production rebuild <production> image:fix
```

```bash
crea production rebuild <production> --stale
```

`rebuild` only records the decision; `advance` creates the new jobs. Use `--manual` to supply a step yourself.

MCP equivalents: `create_production`, `list_productions`, `get_production`, `advance_production`, `resume_productions`, `rebuild_production_step`.

## Pictures: Codex or Gemini

Series setting `[adapters] image` picks `codex-cli` or `flow-mcp` (Google Flow, Nano Banana). Flow
pictures are capped at 0 credits, take at most 3 brand references, and still need approval and review.

## The inbox

```bash
crea inbox          # in a terminal: pick a number to act, c to continue, q to quit
crea inbox --list   # read only
```

`c` works from the list and from an open item. Rejecting asks you to type `reject`. Single jobs you
gave up on are no longer listed.

| Section | What it shows | Actions |
|---|---|---|
| Needs approval | tool, usage limit, files it will make | approve execution, deny |
| Needs review | preview of the staged files | accept output, reject, open |
| Needs your files | missing file names, folder, instructions | open folder |
| Needs recovery | a run whose outcome is unknown (for Flow, the clip name to look for) | look for the result, attach a downloaded file, run again, give up |
| Blocked or failed | the reason | make a new version, or the command to run |

`c` schedules ready steps and runs queued work; it spends only what you approved. Approving permits one run (24 hours, bound to the job as shown) and never accepts the result. Acting needs a terminal; `crea approve` still works as before.

Step states: `waiting` (on earlier steps), `ready`, `queued` (no worker has started it), `executing`, `finishing` (being checked or saved).

## Adjusting the final build

Trim or slow a clip, or change how odd shapes are fitted, without redoing the storyboard or anything accepted:

```bash
crea production adjust <production> --fit extend --clip sale-night:2.0:0.63
```

`--push SCENE:ZOOM` swaps a scene's camera moves for one slow centred zoom; `--label SCENE:FROM:Y` sets when its label appears and how far down (0 to 1). `--green "SCENE:FIRST WORDS"` puts those opening words of the label in a green box above the rest.

`extend` keeps the whole picture and grows its plain background into the spare space (stills; clips behave as `contain`). If the video was already built, `rebuild <production> assemble` first.

## Hand-offs

- `script.txt`: only the spoken words.
- `narration.mp3`.
- `timings.json`: `{"captions": [[start, end, "text"], ...]}`.
- `storyboard.json`: `{"scenes": [{"id", "until", "image_prompt", "clip": {"prompt", "trim", "speed"}, "camera", "pulses", "label"}]}`. `until` is omitted on the last scene.
- One `<scene>.png` per scene and one `<scene>.mp4` per scene with a `clip`.
- Final `<production>.mp4` and `.srt`.

## Rules and limits

- The coordinator never retries. Failed, rejected and stale steps wait for `rebuild`.
- `rebuild` marks every later step that used the old work as stale, even if the new file turns out identical or the change did not affect that scene. Replacing the storyboard therefore makes all pictures and clips stale.
- A step cannot be rebuilt while its job is running, awaiting review, being promoted or `outcome_unknown`. There is no way to go back to a superseded version, although its files are kept.
- Productions cannot be cancelled or deleted yet.
- Assembly never stretches. `contain` adds black bars to a picture or clip of another shape; `cover` crops it. `camera` and `pulses` positions are relative to the finished frame.
- `advance` does not run on its own.

## Not yet tested live

Each needs its own approval: Edge TTS with the series voice; one Codex picture with brand references from a production job; one Flow clip from a production job (credits); a full Short made through `crea production` in the real workspace.
