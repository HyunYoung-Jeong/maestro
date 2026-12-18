"""Maestro runtime."""

__version__ = "0.3.1"


class MaestroError(Exception):
    """User-facing error. `code` is a stable machine-readable tag."""

    def __init__(self, message: str, code: str = "error", **details):
        super().__init__(message)
        self.code = code
        self.details = details
