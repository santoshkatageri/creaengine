"""Bounded Codex headless image-generation spike. ONE attempt, NO retries."""
import hashlib, json, os, signal, struct, subprocess, sys, time, datetime, pathlib, zlib

CODEX = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
TIMEOUT_S = 300
SCRATCH = pathlib.Path("/private/tmp/claude-501/s/776883976194/scratchpad")
WS = SCRATCH / "codex_spike_ws"          # disposable workspace
OUT = SCRATCH / "codex_spike_out"        # evidence
GEN = pathlib.Path.home() / ".codex" / "generated_images"

if WS.exists() or OUT.exists():
    sys.exit("refusing: spike dirs already exist (one attempt only)")
WS.mkdir(); OUT.mkdir()

PROMPT = """Generate exactly ONE image using your built-in image generation tool, once.
Subject: a flat vector illustration of a single blue circle centred on a plain white background. No text, letters, numbers or logos.
Square, any size. Do not generate more than one image. Do not retry if it fails.
If you can, copy the resulting image file into the current directory as spike-out.png and print its original path.
Do not read, modify or delete anything else."""

def snap():
    out = {}
    if GEN.exists():
        for p in GEN.rglob("*"):
            if p.is_file():
                st = p.stat(); out[str(p)] = (st.st_size, st.st_mtime)
    return out

def png_info(p):
    b = p.read_bytes()
    if b[:8] != b"\x89PNG\r\n\x1a\n":
        return {"png": False, "magic": b[:8].hex()}
    w, h = struct.unpack(">II", b[16:24])
    ct = b[25]
    return {"png": True, "width": w, "height": h, "color_type": ct, "has_alpha_channel": ct in (4, 6)}

def sha(p): return hashlib.sha256(p.read_bytes()).hexdigest()

ver = subprocess.run([CODEX, "--version"], capture_output=True, text=True).stdout.strip()
argv = [CODEX, "exec", "--sandbox", "workspace-write", "--cd", str(WS), "--ephemeral",
        "--ignore-user-config", "--skip-git-repo-check", "--json",
        "-o", str(OUT / "last_message.txt"), "-"]
env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR", "USER", "SHELL") if k in os.environ}
before = snap()
t0 = time.time()
meta = {"codex_version": ver, "argv": argv, "timeout_s": TIMEOUT_S,
        "started_utc": datetime.datetime.now(datetime.UTC).isoformat(), "retries": 0}
proc = subprocess.Popen(argv, cwd=str(WS), env=env, stdin=subprocess.PIPE,
                        stdout=open(OUT / "events.jsonl", "wb"), stderr=open(OUT / "stderr.txt", "wb"),
                        start_new_session=True)
status = "completed"
try:
    proc.communicate(PROMPT.encode(), timeout=TIMEOUT_S)
except subprocess.TimeoutExpired:
    status = "timeout"
    os.killpg(proc.pid, signal.SIGKILL); proc.wait()
meta.update(status=status, exit_code=proc.returncode, duration_s=round(time.time() - t0, 1))

after = snap()
new_gen = sorted(set(after) - set(before))
changed_gen = [p for p in before if p in after and before[p] != after[p]]
ws_files = [str(p.relative_to(WS)) for p in WS.rglob("*") if p.is_file()]
meta.update(new_files_in_codex_generated_images=new_gen, modified_existing_generated_images=changed_gen,
            files_in_workspace=ws_files)
arts = []
for p in [pathlib.Path(x) for x in new_gen] + [WS / f for f in ws_files]:
    if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
        arts.append({"path": str(p), "bytes": p.stat().st_size, "sha256": sha(p), **png_info(p)})
meta["artifacts"] = arts
(OUT / "meta.json").write_text(json.dumps(meta, indent=2))
print(json.dumps(meta, indent=2))
