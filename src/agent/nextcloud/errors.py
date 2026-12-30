"""Nextcloud errors."""

from __future__ import annotations


class NextcloudError(Exception):
    """Safe, user-facing Nextcloud error with optional HTTP diagnostics."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        method: str = "",
        path: str = "",
        auth_header_present: bool | None = None,
        reason: str = "",
        http_diagnostic: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.method = method
        self.path = path
        self.auth_header_present = auth_header_present
        self.reason = reason
        self.http_diagnostic = http_diagnostic
