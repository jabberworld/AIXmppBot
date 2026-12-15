"""Nextcloud errors."""

from __future__ import annotations


class NextcloudError(Exception):
    """Safe, user-facing Nextcloud error."""

    def __init__(self, message: str, *, status_code: int = 0) -> None:
        super().__init__(message)
        self.status_code = status_code
