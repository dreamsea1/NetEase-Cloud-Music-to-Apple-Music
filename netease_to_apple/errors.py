"""User-facing error types shared across the project."""


class AppError(Exception):
    """Base class for errors whose message is safe and useful to show to users."""


class AuthError(AppError):
    """A cookie, user token, or developer token is missing, invalid, or expired."""


class NetworkError(AppError):
    """The remote service could not be reached or timed out."""


class UpstreamError(AppError):
    """The remote service returned an unexpected response."""


class RateLimitError(AppError):
    """The remote service asked us to slow down (HTTP 429)."""


class PartialApplyError(AppError):
    """A playlist was created but not every batch could be written."""

    def __init__(self, message, *, playlist_id, added, total, original=None):
        super().__init__(message)
        self.playlist_id = playlist_id
        self.added = added
        self.total = total
        self.original = original
