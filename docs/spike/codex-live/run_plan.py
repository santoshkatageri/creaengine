"""Bounded live Codex test runner. NOT RUN YET: each plan needs its own owner approval.

    python run_plan.py show <plan>      # prints exact argv, prompt, limits and plan hash; no side effects
    python run_plan.py approve <plan>   # owner: interactive confirmation (a guard, NOT a security boundary); binds the hash
    python run_plan.py run <plan>       # refuses without a matching approval; one invocation, zero retries

Plans: ref-input, transparency, dimensions.  (interruption is deferred; see CODEX_LIVE_TEST_PLANS.md)
Requires Pillow (the AgentBridge venv has it). Uses only the headless `codex exec` CLI.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import pathlib
import signal
import subprocess
import sys
import time

CODEX = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
EXPECTED_VERSION = "codex-cli 0.173.0-alpha.4.1"
TIMEOUT_S = 300
ROOT = pathlib.Path(os.environ.get("AB_LIVE_ROOT", "/private/tmp/claude-501/s/776883976194/scratchpad/codex-live"))
GEN = pathlib.Path.home() / ".codex" / "generated_images"
ENV_ALLOW = ("PATH", "HOME", "LANG", "TMPDIR", "USER", "SHELL")

COMMON_RULES = ("Use your built-in image generation tool exactly once. Do not draw, edit, convert, resize or crop "
                "images with code, scripts or other tools. Do not generate more than one image. Do not retry if it "
                "fails. Do not read, modify or delete anything other than what is named here. If a file is produced "
                "you may copy it unchanged into the current directory as result.png and print its original path.")

REF_COLORS = {"teal": (0, 128, 128), "magenta": (255, 0, 170), "chartreuse": (182, 255, 0), "orange": (255, 122, 0)}

# Acceptance criteria are part of the approved manifest: changing a threshold voids the approval.
CRITERIA = {
    "native_artifact": "exactly one new image file directly under ~/.codex/generated_images/<recorded thread_id>/; "
                       "no recorded thread_id, zero, or several files = unresolved, never newest",
    "transparency": {"min_transparent_fraction": 0.05, "requires_alpha_channel": True},
    "dimensions": {"width": 1280, "height": 720, "resize_allowed": False},
    "ref-input": {"palette_tolerance_rgb": 60, "fidelity": "owner judges; no automated pass"},
}

PLANS = {
    "ref-input": {
        "prompt": ("Attached is a synthetic reference image: a teal background, a magenta square in the top-left, a "
                   "chartreuse diagonal stripe and an orange triangle in the bottom-right. Generate ONE square image "
                   "of a simple flat vector coffee cup in exactly that palette (teal #008080, magenta #FF00AA, "
                   "chartreuse #B6FF00, orange #FF7A00) and the same hard-edged geometric style. No text, letters "
                   "or logos. " + COMMON_RULES),
        "reference": "reference.png",
        "requested": {"palette": list(REF_COLORS)},
    },
    "transparency": {
        "prompt": ("Generate ONE image: a flat vector red five-point star, centred, on a fully transparent "
                   "background. The output must be a PNG with a real alpha channel: no background fill, no white or "
                   "grey backdrop, no checkerboard pattern drawn into the pixels, no drop shadow. Square, any size. "
                   "No text. " + COMMON_RULES),
        "reference": None,
        "requested": {"alpha": True},
    },
    "dimensions": {
        "prompt": ("Generate ONE image: a flat vector illustration of a single blue circle centred on a plain white "
                   "background, landscape 16:9, requested size exactly 1280x720 pixels. If the tool cannot produce "
                   "exactly 1280x720, keep the tool's native output size and state that size in your reply; do NOT "
                   "resize, crop or convert it by any means. No text. " + COMMON_RULES),
        "reference": None,
        "requested": {"width": 1280, "height": 720},
    },
}


def sha(p) -> str:
    return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()


def make_reference(path: pathlib.Path) -> None:
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (512, 512), REF_COLORS["teal"])
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, 255, 255], fill=REF_COLORS["magenta"])
    d.polygon([(0, 512), (0, 440), (440, 0), (512, 0), (512, 72), (72, 512)], fill=REF_COLORS["chartreuse"])
    d.polygon([(512, 512), (512, 300), (300, 512)], fill=REF_COLORS["orange"])
    im.save(path, format="PNG")


def argv_for(plan: str, ws: pathlib.Path, out: pathlib.Path) -> list[str]:
    a = [CODEX, "exec"]
    ref = PLANS[plan]["reference"]
    if ref:                                   # variadic flag first, so the next flag ends its list and `-` stays the prompt
        a += ["--image", str(ws / ref)]
    a += ["--sandbox", "workspace-write", "--cd", str(ws), "--ephemeral", "--ignore-user-config",
          "--skip-git-repo-check", "--json", "-o", str(out / "last_message.txt"), "-"]
    return a


def runner_sha256() -> str:
    """Hash of this very file: any edit to the runner (collection, judging, limits) voids approvals."""
    return hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest()


def _canon_sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def manifest(plan: str) -> dict:
    """Everything the owner approves. plan_hash() is the hash of exactly this."""
    ws, out = ROOT / plan / "ws", ROOT / plan / "out"
    ref_sha = None
    if PLANS[plan]["reference"]:              # reference is deterministic: hash what make_reference would write
        tmp = ROOT / ".hash-ref.png"
        ROOT.mkdir(parents=True, exist_ok=True)
        make_reference(tmp); ref_sha = sha(tmp); tmp.unlink()
    criteria = {"native_artifact": CRITERIA["native_artifact"], plan: CRITERIA[plan]}
    return {"plan": plan, "argv": argv_for(plan, ws, out), "prompt": PLANS[plan]["prompt"],
            "timeout_s": TIMEOUT_S, "retries": 0, "reference_sha256": ref_sha, "codex_version": EXPECTED_VERSION,
            "env_allowlist": list(ENV_ALLOW), "runner_sha256": runner_sha256(),
            "criteria": criteria, "criteria_sha256": _canon_sha(criteria)}


def plan_hash(plan: str) -> str:
    return _canon_sha(manifest(plan))


def approval_path(plan): return ROOT / "approvals" / f"{plan}.approved"
def ran_marker(plan): return ROOT / plan / "RAN"


def show(plan):
    ws, out = ROOT / plan / "ws", ROOT / plan / "out"
    print(json.dumps({"manifest": manifest(plan), "plan_sha256": plan_hash(plan),
                      "disposable_root": str(ROOT / plan)}, indent=2))


def approve(plan):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("approval needs an interactive terminal (a guard against accidents and scripts; "
                 "it does not stop a same-user process that allocates a pty)")
    show(plan)
    if input(f"\nType the plan id ({plan}) to approve exactly this one invocation: ").strip() != plan:
        sys.exit("not approved")
    approval_path(plan).parent.mkdir(parents=True, exist_ok=True)
    approval_path(plan).write_text(plan_hash(plan))
    print("approved (single use)")


def snap():
    out = {}
    if GEN.exists():
        for p in GEN.rglob("*"):
            if p.is_file():
                st = p.stat(); out[str(p)] = [st.st_size, st.st_mtime]
    return out


def facts(p: pathlib.Path) -> dict:
    from PIL import Image
    d = {"path": str(p), "bytes": p.stat().st_size, "sha256": sha(p)}
    try:
        with Image.open(p) as im:
            d.update(format=im.format, width=im.size[0], height=im.size[1], mode=im.mode)
            im.load()
            d["decoded"] = True
            has_alpha = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
            d["has_alpha"] = has_alpha
            rgba = im.convert("RGBA")
            if has_alpha:
                hist = rgba.getchannel("A").histogram()
                n = sum(hist)
                d["transparent_fraction"] = round(hist[0] / n, 4)           # alpha == 0
                d["partially_transparent_fraction"] = round(sum(hist[1:255]) / n, 4)
                w, h = rgba.size
                d["corner_alpha"] = [rgba.getpixel(c)[3] for c in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1))]
            rgb = rgba.convert("RGB")
            raw = rgb.tobytes()
            px = list(zip(raw[0::3], raw[1::3], raw[2::3]))
            tol = CRITERIA["ref-input"]["palette_tolerance_rgb"]
            d["palette_match_fraction"] = {name: round(sum(
                1 for q in px if sum((q[i] - c[i]) ** 2 for i in range(3)) <= tol ** 2) / len(px), 4)
                for name, c in REF_COLORS.items()}
    except Exception as e:
        d.update(decoded=False, decode_error=f"{type(e).__name__}: {e}")
    return d


def collect_native(thread_id, new_files) -> tuple[list, list, str | None]:
    """Native artifacts = new image files directly inside GEN/<thread_id>/ and nowhere else.
    Returns (native, ignored_new_images, unresolved_reason). Without a recorded thread_id nothing is native."""
    imgs = [pathlib.Path(p) for p in new_files if p.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))]
    if not thread_id or "/" in thread_id or thread_id in (".", ".."):
        return [], [str(p) for p in imgs], "no_thread_id"
    tdir = GEN / thread_id
    native = [p for p in imgs if p.parent == tdir and p.is_file() and not p.is_symlink()]
    return native, [str(p) for p in imgs if p not in native], None


def run(plan):
    ap = approval_path(plan)
    if not ap.exists() or ap.read_text().strip() != plan_hash(plan):
        sys.exit(f"refusing: no valid approval for plan '{plan}' (or the plan changed since approval)")
    if ran_marker(plan).exists():
        sys.exit("refusing: this plan was already invoked once (zero retries, one invocation)")
    ver = subprocess.run([CODEX, "--version"], capture_output=True, text=True).stdout.strip()
    if ver != EXPECTED_VERSION:
        sys.exit(f"refusing: codex version '{ver}' differs from approved '{EXPECTED_VERSION}'")
    ws, out = ROOT / plan / "ws", ROOT / plan / "out"
    ws.mkdir(parents=True); out.mkdir(parents=True)
    ran_marker(plan).write_text(datetime.datetime.now(datetime.UTC).isoformat())     # before spawning
    ap.unlink()                                                                       # approval is single use
    ref = PLANS[plan]["reference"]
    if ref:
        make_reference(ws / ref)
    ws_before = {str(p.relative_to(ws)): sha(p) for p in ws.rglob("*") if p.is_file()}
    argv = argv_for(plan, ws, out)
    env = {k: os.environ[k] for k in ENV_ALLOW if k in os.environ}
    before, t0 = snap(), time.time()
    meta = {"plan": plan, "plan_sha256": plan_hash(plan), "manifest": manifest(plan), "codex_version": ver, "argv": argv,
            "timeout_s": TIMEOUT_S, "retries": 0, "requested": PLANS[plan]["requested"],
            "started_utc": datetime.datetime.now(datetime.UTC).isoformat()}
    with open(out / "events.jsonl", "wb") as ev, open(out / "stderr.txt", "wb") as er:
        proc = subprocess.Popen(argv, cwd=str(ws), env=env, stdin=subprocess.PIPE, stdout=ev, stderr=er,
                                start_new_session=True)
        status = "completed"
        try:
            proc.communicate(PLANS[plan]["prompt"].encode(), timeout=TIMEOUT_S)
        except subprocess.TimeoutExpired:
            status = "timeout"
            os.killpg(proc.pid, signal.SIGKILL); proc.wait()
    meta.update(status=status, exit_code=proc.returncode, duration_s=round(time.time() - t0, 1))
    events = [json.loads(l) for l in (out / "events.jsonl").read_text().splitlines() if l.startswith("{")]
    thread = next((e["thread_id"] for e in events if e.get("type") == "thread.started"), None)
    usage = next((e["usage"] for e in events if e.get("type") == "turn.completed"), None)
    cmds = [e["item"]["command"] for e in events
            if e.get("type") == "item.completed" and e.get("item", {}).get("type") == "command_execution"]
    after = snap()
    new_gen = sorted(set(after) - set(before))
    changed = [p for p in before if p in after and before[p] != after[p]]
    native, ignored, unresolved = collect_native(thread, new_gen)
    ws_after = {str(p.relative_to(ws)): sha(p) for p in ws.rglob("*") if p.is_file()}
    meta.update(thread_id=thread, usage_observed=usage, event_counts=count(events), commands_executed=cmds,
                new_in_generated_images=new_gen, ignored_new_images=ignored, collection_unresolved=unresolved, modified_existing_generated_images=changed,
                workspace_before=ws_before, workspace_after=ws_after,
                reference_unchanged=(ref is None) or ws_before.get(ref) == ws_after.get(ref),
                native_artifacts=[facts(p) for p in native],
                workspace_images=[facts(ws / f) for f in ws_after if f.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))],
                owner_to_record=["usage meter before/after (not observable from the CLI)", "subjective fidelity (ref-input)"])
    meta["verdict"] = judge(plan, meta)
    (out / "report.json").write_text(json.dumps(meta, indent=2))
    print(json.dumps(meta["verdict"], indent=2)); print("report:", out / "report.json")


def count(events):
    c = {}
    for e in events:
        c[e.get("type")] = c.get(e.get("type"), 0) + 1
    return c


def judge(plan, m):
    nat = m["native_artifacts"]
    v = {"native_artifact_count": len(nat), "status": m["status"]}
    if m["status"] != "completed" or m["exit_code"] != 0:
        v["result"] = "INCONCLUSIVE: invocation did not complete cleanly (outcome may be unknown; do not retry blindly)"
        return v
    if m.get("collection_unresolved") == "no_thread_id":
        v["result"] = "INCONCLUSIVE: no thread_id recorded, so no image can be attributed to this run (unresolved)"
        return v
    if len(nat) == 0:
        v["result"] = "INCONCLUSIVE: no native artifact in this run's thread directory (no_candidates)"; return v
    if len(nat) > 1:
        v["result"] = "INCONCLUSIVE: multiple native artifacts (multiple_candidates); none selected"; return v
    a = nat[0]
    v["artifact"] = {k: a.get(k) for k in ("path", "sha256", "width", "height", "mode", "decoded")}
    if not a["decoded"]:
        v["result"] = "FAIL: native output does not decode"; return v
    if plan == "transparency":
        frac = a.get("transparent_fraction", 0.0)
        v.update(has_alpha=a["has_alpha"], transparent_fraction=frac, corner_alpha=a.get("corner_alpha"))
        c = CRITERIA["transparency"]
        ok = a["has_alpha"] and frac >= c["min_transparent_fraction"]
        v["result"] = "PASS" if ok else "FAIL: no genuinely transparent pixels"
    elif plan == "dimensions":
        c = CRITERIA["dimensions"]
        v.update(requested=f"{c['width']}x{c['height']}", actual=f"{a['width']}x{a['height']}")
        v["result"] = ("PASS" if (a["width"], a["height"]) == (c["width"], c["height"])
                       else "FAIL: native size differs (not resized)")
    elif plan == "ref-input":
        v["invocation_support"] = "YES: --image accepted, exit 0, one native artifact" if m["reference_unchanged"] else "UNCLEAR"
        v["fidelity"] = {"objective_proxy_palette_match_fraction": a["palette_match_fraction"],
                         "verdict": "OWNER TO JUDGE (no automated pass; a single invocation has no control)"}
        v["result"] = "SUPPORT RECORDED; FIDELITY NOT SCORED"
    return v


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("show", "approve", "run") or sys.argv[2] not in PLANS:
        sys.exit(__doc__)
    {"show": show, "approve": approve, "run": run}[sys.argv[1]](sys.argv[2])
