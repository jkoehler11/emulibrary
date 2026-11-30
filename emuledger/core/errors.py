from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class EmuError(Exception):
    """A domain error that maps to one machine-readable status code."""

    code: str
    message: str
    http_status: int = 400
    remediation: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__init__(self.message)

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message, "level": "error"}
        if self.remediation:
            out["remediation"] = self.remediation
        if self.details:
            out["details"] = self.details
        return out


def ok_status(code: str = "OK", message: str = "", **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"code": code, "message": message, "level": "info"}
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


def warning_status(code: str, message: str, remediation: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"code": code, "message": message, "level": "warning"}
    if remediation:
        out["remediation"] = remediation
    return out
