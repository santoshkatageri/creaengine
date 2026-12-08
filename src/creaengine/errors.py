from __future__ import annotations


class AbError(Exception):
    """Contract error (see docs/JOB_CONTRACT.md error codes)."""

    def __init__(self, code: str, message: str = "", *, retryable: bool = False,
                 hint: str = "", data: dict | None = None):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.hint = hint
        self.data = data or {}

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "retryable": self.retryable,
                "hint": self.hint, "data": self.data}
