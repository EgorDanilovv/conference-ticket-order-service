class AppError(Exception):
    status = 500
    title = "Internal error"

    def __init__(self, detail="", retry_after=None, **extra):
        super().__init__(detail)
        self.detail = detail
        self.retry_after = retry_after
        self.extra = extra


class Unauthorized(AppError):
    status, title = 401, "Unauthorized"


class Forbidden(AppError):
    status, title = 403, "Forbidden"


class NotFound(AppError):
    status, title = 404, "Not found"


class TooManyRequests(AppError):
    status, title = 429, "Too many requests"


class Conflict(AppError):
    status, title = 409, "Conflict"


class Gone(AppError):
    status, title = 410, "Gone"


class Unprocessable(AppError):
    status, title = 422, "Unprocessable request"


class ServiceUnavailable(AppError):
    status, title = 503, "Dependency unavailable"


class ProviderUnavailable(Exception):
    """Платёжный провайдер недоступен."""


class CatalogUnavailable(Exception):
    """Catalog недоступен."""
