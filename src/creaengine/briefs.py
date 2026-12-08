"""Parse image-requests/*.md briefs (read-only) into job arguments."""
from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from .errors import AbError
from .jobs import sha256_file
from .paths import safe_read_path
from .workspaces import Workspace

TYPES = {"image", "motion", "video", "content"}
_TEMPLATE = re.compile(r"[<>{}*]|\s\+\s|\sand\s|,|\s")


def parse_front_matter(text: str) -> tuple[dict, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    fm: dict = {}
    for i, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            return fm, "\n".join(lines[i + 1:])
        if line[:1] in (" ", "\t", "#", "-") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        fm[k.strip()] = v.strip().strip('"').strip("'")
    return {}, text            # unterminated front matter: treat as none


def _references(body: str) -> list[str]:
    m = re.search(r"^##\s+References\s*$(.*?)(?=^##\s|\Z)", body, re.S | re.M)
    if not m:
        return []
    return re.findall(r"`([^`\s]+\.[A-Za-z0-9]+)`", m.group(1))


def load_brief(ws: Workspace, rel: str) -> dict:
    """Raises AbError for anything that must not become a job; returns job args otherwise."""
    p = PurePosixPath(rel)
    if not any(p.is_relative_to(d) for d in ws.brief_dirs) or p.suffix != ".md":
        raise AbError("E_BRIEF_INVALID", f"{rel} is not a .md file under {list(ws.brief_dirs)}")
    path = safe_read_path(ws.path, rel)
    if not path.is_file():
        raise AbError("E_BRIEF_INVALID", f"{rel} not found")
    text = path.read_text()
    fm, body = parse_front_matter(text)
    if not fm:
        raise AbError("E_BRIEF_INVALID", "no front matter (not a structured brief)")
    for k in ("id", "status", "type", "output"):
        if not fm.get(k):
            raise AbError("E_BRIEF_INVALID", f"front matter missing '{k}'")
    if fm["status"] != "ready":
        raise AbError("E_BRIEF_NOT_READY", f"status is '{fm['status']}'; only the owner sets status: ready",
                      hint="creaEngine never edits briefs")
    if fm["type"] not in TYPES:
        raise AbError("E_BRIEF_INVALID", f"unknown type '{fm['type']}'")
    out = fm["output"]
    if _TEMPLATE.search(out) or not PurePosixPath(out).suffix:
        raise AbError("E_BRIEF_BATCH", f"output '{out}' is a template or batch, not one file",
                      hint="split into one brief per deliverable")
    inputs = {rel: sha256_file(path)}
    refs_missing = []
    for r in _references(body):
        try:
            rp = safe_read_path(ws.path, r)
        except AbError:
            refs_missing.append(r)
            continue
        if rp.is_file():
            inputs[r] = sha256_file(rp)
        else:
            refs_missing.append(r)
    spec = {"brief_id": fm["id"], "brief": rel, "aspect_ratio": fm.get("aspect_ratio"),
            "target_size": fm.get("target_size"), "alpha": fm.get("alpha", "").lower() == "true",
            "references": sorted(k for k in inputs if k != rel), "references_missing": sorted(refs_missing)}
    return {"type_": fm["type"], "spec": spec, "outputs": [out],
            "source": {"kind": "brief", "path": rel, "sha256": inputs[rel]}, "inputs": inputs}


def scan(ws: Workspace) -> list[dict]:
    rows = []
    for d in ws.brief_dirs:
        base = ws.path / d
        if not base.is_dir():
            continue
        for f in sorted(base.glob("*.md")):
            rel = f"{d}/{f.name}"
            row = {"path": rel}
            try:
                args = load_brief(ws, rel)
                row.update(classification="submittable", output=args["outputs"][0],
                           output_exists=(ws.path / args["outputs"][0]).exists())
            except AbError as e:
                row.update(classification={"E_BRIEF_NOT_READY": "not_ready", "E_BRIEF_BATCH": "batch",
                                           }.get(e.code, "invalid"), reason=e.message)
            rows.append(row)
    return rows
