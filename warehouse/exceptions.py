"""
Business-rule errors raised by the service layer.

They carry no HTTP details. The API layer decides how to present each one
(e.g. 400 vs 409), so services can also be used from management commands and tests.
"""


class DomainError(Exception):
    """Base class for every warehouse business-rule violation."""


class GridError(DomainError):
    """An invalid warehouse grid definition or resize."""


class StockError(DomainError):
    """
    A load or unload was refused.

    `field` names the input at fault (or None), so the API can attach the
    message to the right form field. `code` is a short stable identifier the UI
    or tests can match on without parsing the message.
    """

    def __init__(self, message: str, *, field: str | None = None, code: str = "invalid"):
        super().__init__(message)
        self.message = message
        self.field = field
        self.code = code


class InvalidStockRequest(StockError):
    """The request itself is wrong (bad input, transfer point, retired cell). API → 400."""


class StockConflict(StockError):
    """The request is valid but clashes with current stock (occupied, duplicate). API → 409."""


class StockPermissionError(StockError):
    """The user's role may not move stock. API → 403."""
