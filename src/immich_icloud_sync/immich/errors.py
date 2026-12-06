class ImmichError(Exception):
    """A request to Immich failed."""


class ImmichRefused(ImmichError):
    """Immich answered with an error."""

    def __init__(self, method: str, path: str, status: int, message: str) -> None:
        self.method = method
        self.path = path
        self.status = status
        self.message = message
        super().__init__(f"Immich answered {status} to {method} {path}: {message}")


class ImmichUnreachable(ImmichError):
    """No answer from Immich: connection refused, timeout."""
