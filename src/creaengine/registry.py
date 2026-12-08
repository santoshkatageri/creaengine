"""Minimal capability registry and deterministic router (no LLM)."""
from __future__ import annotations

import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .errors import AbError

COST_ORDER = {"free": 0, "subscription": 1, "paid": 2}
REQUIRED_COST = {"codex-cli": "subscription", "flow-mcp": "subscription"}      # classification is mandatory, not owner-optional
TYPE_TO_CAPABILITY = {
    "image": "image.generate", "motion": "motion.generate",
    "video": "video.generate", "content": "content.write", "voice": "voice.generate",
    "assemble": "video.assemble",
}


@dataclass(frozen=True)
class Capability:
    id: str
    adapter: str
    cost: str = "free"            # free | subscription | paid
    approval: str = "auto"        # auto | required
    concurrency: int = 1
    timeout_s: float = 900.0
    tags: tuple = field(default_factory=tuple)
    options: tuple = field(default_factory=tuple)      # sorted (key, value) pairs, e.g. binary, expected_version

    def __post_init__(self):
        required = REQUIRED_COST.get(self.adapter)
        if required and self.cost != required:
            raise ValueError(f"adapter '{self.adapter}' must be classified cost='{required}'")
        if self.cost not in COST_ORDER:
            raise ValueError(f"bad cost class: {self.cost}")
        if self.cost != "free" and self.approval != "required":
            raise ValueError("spend-bearing capabilities must have approval='required'")
        if self.concurrency < 1:
            raise ValueError("concurrency must be >= 1")

    @property
    def spend_bearing(self) -> bool:
        return self.cost != "free"

    @property
    def option_dict(self) -> dict:
        return dict(self.options)

    @property
    def exec_fingerprint(self) -> str | None:
        """Hash of execution settings that live in code (argv shape, env policy); in the approval hash."""
        if self.adapter == "codex-cli":
            from .adapters.codex import profile_fingerprint
            return profile_fingerprint(self.option_dict)
        return None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["tags"] = list(self.tags)
        d["options"] = self.option_dict
        return d


class Registry:
    def __init__(self, caps: list[Capability]):
        self._caps = list(caps)

    @classmethod
    def default(cls) -> "Registry":
        return cls([Capability(id=c, adapter="manual", timeout_s=3600.0)
                    for c in TYPE_TO_CAPABILITY.values()])

    @classmethod
    def load(cls, path: str | Path | None) -> "Registry":
        if not path or not Path(path).exists():
            return cls.default()
        data = tomllib.loads(Path(path).read_text())
        caps = []
        for c in data.get("capability", []):
            c = dict(c)
            c["tags"] = tuple(c.get("tags", ()))
            c["options"] = tuple(sorted((c.get("options") or {}).items()))
            caps.append(Capability(**c))
        return cls(caps)

    def all(self) -> list[Capability]:
        return list(self._caps)

    def candidates(self, capability_id: str) -> list[Capability]:
        return [c for c in self._caps if c.id == capability_id]

    def get(self, capability_id: str, adapter: str | None = None) -> Capability | None:
        for c in self._caps:
            if c.id == capability_id and (adapter is None or c.adapter == adapter):
                return c
        return None

    def capability_for_type(self, type_: str) -> str:
        cap = TYPE_TO_CAPABILITY.get(type_)
        if cap is None and any(c.id == type_ for c in self._caps):
            cap = type_
        if cap is None or not self.candidates(cap):
            raise AbError("E_NO_CAPABILITY", f"no capability for job type '{type_}'")
        return cap

    def route(self, capability_id: str, prefer: list[str] | None = None,
              healthy: set[str] | None = None) -> Capability:
        return self.explain(capability_id, prefer, healthy)["chosen_cap"]

    def explain(self, capability_id: str, prefer: list[str] | None = None,
                healthy: set[str] | None = None) -> dict:
        cands = self.candidates(capability_id)
        trace, ok = [], []
        for i, c in enumerate(cands):
            if healthy is not None and c.adapter not in healthy:
                trace.append({"adapter": c.adapter, "excluded": "unhealthy"})
                continue
            pref = prefer.index(c.adapter) if prefer and c.adapter in prefer else 10**6
            ok.append((pref, COST_ORDER[c.cost], i, c))
            trace.append({"adapter": c.adapter, "cost": c.cost, "prefer_rank": pref})
        if not ok:
            raise AbError("E_NO_CAPABILITY", f"no healthy adapter for {capability_id}")
        ok.sort(key=lambda t: t[:3])
        chosen = ok[0][3]
        return {"capability": capability_id, "chosen": chosen.adapter, "chosen_cap": chosen,
                "needs_approval": chosen.spend_bearing or chosen.approval == "required",
                "trace": trace}
