"""The runtime's validator interface. The checks themselves are supplied by the layer that knows
the artifact kinds. A validator judges one STAGED file; it never writes."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol


@dataclass
class Validation:
    ok: bool
    facts: dict
    failures: list = field(default_factory=list)   # [{"check":..., "expected":..., "actual":...}]

    def to_dict(self) -> dict:
        return {"ok": self.ok, "facts": self.facts, "failures": self.failures}


class Validator(Protocol):
    def __call__(self, path: Path, *, job: dict, output_rel: str, max_bytes: int) -> Validation: ...


def default_validator() -> Validator:
    """Fails closed: a worker built without a validator still gets every media check."""
    from .video.media import validate_job_artifact
    return validate_job_artifact
