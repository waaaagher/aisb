"""Structured errors shared by every layer.

Every error carries a stable machine code, a human message, an actionable
``hint`` for an AI agent, and whether a retry could plausibly succeed.  The API
layer serialises this verbatim, so agents never have to parse prose.
"""
from __future__ import annotations

from typing import Any, Dict, Optional


class AisbError(Exception):
    code = "E_AISB"
    http_status = 400
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        hint: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        retryable: Optional[bool] = None,
        http_status: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        self.hint = hint
        self.details = details or {}
        if retryable is not None:
            self.retryable = retryable
        if http_status is not None:
            self.http_status = http_status

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": bool(self.retryable),
        }
        if self.hint:
            data["hint"] = self.hint
        if self.details:
            data["details"] = self.details
        return data


class NotFound(AisbError):
    code = "E_NOT_FOUND"
    http_status = 404


class InvalidInput(AisbError):
    code = "E_INVALID_INPUT"
    http_status = 400


class Conflict(AisbError):
    code = "E_CONFLICT"
    http_status = 409


class PolicyDenied(AisbError):
    code = "E_POLICY_DENIED"
    http_status = 403


class RuntimeUnavailable(AisbError):
    code = "E_RUNTIME_UNAVAILABLE"
    http_status = 409

    def __init__(self, message: str, **kw: Any) -> None:
        kw.setdefault(
            "hint",
            "Run `aisb doctor` to see which backends are available, then pass a matching "
            "backend or install one (see docs/ANDROID.md / docs/WINDOWS.md).",
        )
        super().__init__(message, **kw)


class BackendError(AisbError):
    code = "E_BACKEND"
    http_status = 502


class Timeout(AisbError):
    code = "E_TIMEOUT"
    http_status = 504
    retryable = True


class LimitExceeded(AisbError):
    code = "E_LIMIT"
    http_status = 413


class VersionError(AisbError):
    code = "E_VERSION"
    http_status = 409
