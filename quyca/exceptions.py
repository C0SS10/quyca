class ConflictException(Exception):
    """The change collides with existing data (the email or institution already has a user). HTTP 409."""


class DatosException(Exception):
    """Error of the table viewer: answered as {"error", "tipo"} with `status`; `extra` adds fields to the body."""

    def __init__(
        self, message: str, tipo: str, status: int, extra: dict | None = None, retry_after: int | None = None
    ) -> None:
        super().__init__(message)
        self.tipo = tipo
        self.status = status
        self.extra = extra or {}
        self.retry_after = retry_after


class EmailDeliveryException(Exception):
    """The email with the credentials could not be sent, so nothing was saved. HTTP 502."""


class ForbiddenException(Exception):
    """The session is valid but may not do this (not admin, another user's account, deactivated). HTTP 403."""


class InvalidParamException(Exception):
    """A request parameter (query string or path) has an invalid value. Answered with HTTP 400."""


class NotEntityException(Exception):
    pass


class ObservatoryNotLoadedException(Exception):
    """The observatory tables (obs_bundle, obs_corte) have no data for the request yet. HTTP 503."""


class ProjectFileException(Exception):
    """Archive of projects cannot be read (extension, unreadable content or without headers)."""


class RerankerUnavailableException(Exception):
    """The reranker of the topic curation tool is off, failed or took too long. HTTP 503."""


class UnauthorizedException(Exception):
    """There is no valid session (missing or expired token, wrong credentials). Answered with HTTP 401."""
