"""SDK errors.

Every error subclasses ``requests.HTTPError`` so existing ``except HTTPError`` blocks keep
working, and carries the ``response`` that caused it (when there is one).

    SDKError
    ├── SDKAuthError         401 / 403, or the auth token request failed
    ├── SDKNotFoundError     404
    ├── SDKRateLimitError    429 after retries (``retry_after`` in seconds, if known)
    ├── SDKServerError       5xx after retries
    ├── SDKResponseError     any other non-2xx, or raised by ``on_success``
    ├── SDKConnectionError   the request never reached the vendor (DNS, refused, connect timeout)
    └── SDKTimeoutError      sent, but no full response (read timeout, connection dropped)
"""

from requests import HTTPError, Response


class SDKError(HTTPError):
    """Base class for SDK errors."""

    @property
    def status_code(self) -> int | None:
        """Return the HTTP status code of the response, if any."""
        return self.response.status_code if self.response is not None else None


class SDKAuthError(SDKError):
    """Authentication or authorization failed."""


class SDKNotFoundError(SDKError):
    """The requested resource does not exist."""


class SDKRateLimitError(SDKError):
    """Still rate limited after retries, or asked to wait longer than allowed."""

    def __init__(self, *args, retry_after: float | None = None, response: Response | None = None):
        """Initialize the error."""
        super().__init__(*args, response=response)
        self.retry_after = retry_after


class SDKServerError(SDKError):
    """The vendor returned a 5xx after retries."""


class SDKResponseError(SDKError):
    """Any other non-2xx response, or a body that signals an error."""


class SDKConnectionError(SDKError):
    """The request never reached the vendor, so it is safe to re-send with any method."""


class SDKTimeoutError(SDKError):
    """The request was sent but no full response came back; the vendor may have acted on it."""
