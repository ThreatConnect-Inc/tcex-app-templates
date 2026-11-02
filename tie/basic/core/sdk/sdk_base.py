"""Base class for vendor SDKs.

An app SDK subclasses ``SDKBase``, builds an ``SDKConfig`` (including its auth), and only
writes vendor endpoints. Everything else is handled once, here:

- a fresh, proxied session per SDK (never the shared ``tcex.session.external``)
- auth on every request (``core.sdk.auth``): refreshed when triggered, and once on a 401
- all tuning in one validated ``SDKConfig``, including its ``SDKPolicy`` (timeout, retry rules)
- proactive rate limiting: named limits from the config; a call passes all, or picks some
- one retry loop for every error (429, 5xx, 401, connection), heartbeat-safe and time-boxed
- errors mapped to ``core.sdk.errors``
- structured debug logging, including the request that failed

See ``core/sdk/README.md``.
"""

import logging
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from functools import cached_property
from typing import TYPE_CHECKING, Any, cast

from requests import Response
from requests.adapters import HTTPAdapter
from requests.exceptions import ChunkedEncodingError, ConnectTimeout, ProxyError, SSLError, Timeout
from requests.exceptions import ConnectionError as RequestsConnectionError
from tcex.requests_external.external_session import ExternalSession
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError

from .auth import SDKAuth
from .config import SDKConfig
from .errors import (
    SDKAuthError,
    SDKConnectionError,
    SDKError,
    SDKNotFoundError,
    SDKRateLimitError,
    SDKResponseError,
    SDKServerError,
    SDKTimeoutError,
)
from .policy import RetryRule, SDKPolicy
from .rate_limiter import RateLimiter, RateLimitConstraint

if TYPE_CHECKING:
    from tcex import TcEx

HEARTBEAT_INTERVAL_SECONDS = 30
#: a numeric Retry-After at or above these is an epoch timestamp, not a number of seconds
#: (1e9 seconds is 31 years, and 1e9 epoch seconds is 2001)
EPOCH_SECONDS_MIN = 1_000_000_000
EPOCH_MS_MIN = 1_000_000_000_000


class SDKBase:
    """Base class for vendor SDKs.

    All tuning lives in an ``SDKConfig`` (``core.sdk.config``): connection settings, rate
    limits and the one ``policy`` every call uses. Each app type has its own config class with
    its own defaults (``TieSDKConfig`` for TIE). A call can pass another ``policy=``.

    Overridable hooks: ``on_success``, ``on_failure``, ``parse_retry_after``, ``retry_wait``.

    Examples:
        >>> class SDK(SDKBase):
        ...     def __init__(self, tcex, settings):
        ...         config = TieSDKConfig(
        ...             base_url=settings.api_url
        ...         ).add_rate_limit(1, timedelta(seconds=2))
        ...         super().__init__(
        ...             tcex, config.set_auth_bearer(settings.api_key)
        ...         )
        ...
        ...     def search(self, body: dict) -> dict:
        ...         return self.post('/alerts/search', json=body).json()
    """

    def __init__(
        self,
        tcex: 'TcEx',
        config: SDKConfig | None = None,
        *,
        logger: logging.Logger | None = None,
    ):
        """Initialize the SDK. ``config`` defaults to ``SDKConfig()`` (no auth)."""
        self.tcex = tcex
        self.config = config or SDKConfig()
        self.log = logger or tcex.log
        self._local = threading.local()
        self._limiters = {
            name: self._new_limiter([limit]) for name, limit in self.config.rate_limits.items()
        }
        if self.auth:
            self.auth.attach(self)

    @property
    def auth(self) -> SDKAuth | None:
        """Return the auth strategy from ``config.auth``."""
        return self.config.auth

    # -- session ----------------------------------------------------------------------------

    def new_session(self) -> ExternalSession:
        """Return a fresh tcex external session (proxies, User-Agent), not configured further."""
        return self.tcex.requests_external.get_session()

    @cached_property
    def session(self) -> ExternalSession:
        """Return this SDK's own configured session.

        Built on first use from ``config``: base_url, verify_ssl and headers are read once
        here. The policy is read on every request.

        Every retry happens in ``request``, driven by the policy, so the session
        retries nothing: tcex's retrying adapter (urllib3 retries plus its own rate-limit
        handler) is replaced on https:// and http:// by a plain one.
        """
        config = self.config
        session = self.new_session()
        if config.base_url:
            session.base_url = config.base_url
        adapter = HTTPAdapter(max_retries=0)
        session.mount('https://', adapter)
        session.mount('http://', adapter)
        session.verify = config.verify_ssl
        session.headers.update(config.headers)
        if self.auth:
            session.auth = self.auth
            session.mask_patterns = self.auth.mask_patterns
        return session

    # -- rate limiting ----------------------------------------------------------------------

    def limiter(self, name: str) -> RateLimiter:
        """Return the limiter of a rate limit in ``config.rate_limits`` by name."""
        try:
            return self._limiters[name]
        except KeyError:
            ex_msg = f'Unknown rate limit {name!r}; configured: {sorted(self._limiters)}'
            raise KeyError(ex_msg) from None

    def _limits_for(self, rate_limits: list[str] | None) -> list[str]:
        """Return the rate limit names a call passes: all for None, only those listed otherwise."""
        names = list(self._limiters) if rate_limits is None else rate_limits
        for name in names:
            self.limiter(name)
        return names

    def _new_limiter(self, limits: Iterable[RateLimitConstraint]) -> RateLimiter:
        return RateLimiter(limits, sleep=self.sleep, logger=self.log)

    # -- heartbeat-safe waiting -------------------------------------------------------------

    @contextmanager
    def heartbeat(self, callback: Callable[[], Any]) -> Iterator[None]:
        """Ping ``callback`` during long waits made by this thread inside the block.

        Thread-local: tasks sharing one SDK each get their own callback.

        Examples:
            >>> with sdk.heartbeat(
            ...     partial(self.update_heartbeat, verbose=False)
            ... ):
            ...     for alert in sdk.alerts():
            ...         ...
        """
        previous = getattr(self._local, 'heartbeat', None)
        self._local.heartbeat = callback
        try:
            yield
        finally:
            self._local.heartbeat = previous

    def sleep(self, seconds: float):
        """Sleep, pinging this thread's heartbeat (if any) at least every 30 seconds."""
        callback = getattr(self._local, 'heartbeat', None)
        remaining = seconds
        while remaining > 0:
            chunk = min(HEARTBEAT_INTERVAL_SECONDS, remaining)
            time.sleep(chunk)
            remaining -= chunk
            if callback and remaining > 0:
                callback()

    # -- requests ---------------------------------------------------------------------------

    @property
    def response(self) -> Response | None:
        """Return the last response this thread received (including 401/429/error responses).

        Per thread: tasks sharing one SDK each see their own last response.
        """
        return getattr(self._local, 'response', None)

    def request(
        self,
        method: str,
        path: str,
        *,
        policy: SDKPolicy | None = None,
        rate_limits: list[str] | None = None,
        **kwargs,
    ) -> Response:
        """Send a request, retrying as the policy says; raise an ``SDKError`` if it fails.

        ``policy`` replaces ``config.policy`` for this call. ``rate_limits`` picks which of
        ``config.rate_limits`` the call passes, by name: None is all of them, ``[]`` is none.

        Returns the ``requests.Response`` untouched (JSON, CSV, gzip, PDF, ...), so the caller
        decides how to read it: ``.json()``, ``.text``, ``.content``, ``.iter_content()``.

        ``path`` is joined to ``base_url`` unless it is an absolute ``https`` URL (tcex
        rule: an absolute ``http://`` URL would be prefixed too). Other kwargs go to
        ``requests`` (``params``, ``json``, ``data``, ``headers``, ``timeout``, ...).
        """
        if not path.startswith(('http', '/')):
            path = f'/{path}'
        policy = self.config.policy if policy is None else policy
        kwargs.setdefault('timeout', policy.timeout)
        try:
            return self._send_with_retries(
                method, path, policy, self._limits_for(rate_limits), **kwargs
            )
        except SDKError:
            self.log.debug(
                f'action=sdk-request, status=failed, method={method}, path={path}, '
                f'params={kwargs.get("params")}, json={kwargs.get("json")}'
            )
            raise

    def _send_with_retries(
        self, method: str, path: str, policy: SDKPolicy, limits: list[str], **kwargs
    ) -> Response:
        """Send until it works, or until no retry rule matches or its budget runs out."""
        started = time.monotonic()
        retries: dict[RetryRule, tuple[int, float]] = {}  # rule -> (attempts, first error at)
        while True:
            try:
                return self._raise_for_response(self._send(method, path, limits, **kwargs))
            except SDKError as err:
                rule = policy.match(err, method)
                if rule is None or not self._can_resend(method, path, kwargs):
                    raise
                attempt, first_error_at = retries.get(rule, (0, time.monotonic()))
                attempt += 1
                retries[rule] = (attempt, first_error_at)

                wait = self.retry_wait(rule, err, attempt)
                deadline = min(started + policy.max_seconds, first_error_at + rule.max_seconds)
                if wait is None or time.monotonic() + wait > deadline:
                    raise
                if rule.refresh_auth and not self._refresh_auth(err):
                    raise
                self.log.warning(
                    f'action=sdk-request, event=retry, method={method}, path={path}, '
                    f'error={type(err).__name__}, status_code={err.status_code}, '
                    f'attempt={attempt}, wait_seconds={wait:.2f}'
                )
                self._wait_to_retry(rule, limits, wait)

    def _send(self, method: str, path: str, limits: list[str], **kwargs) -> Response:
        """Wait for the call's rate limits, send once, and record the response.

        Every send counts against the limits, retries included. Auth is not passed here:
        requests applies ``session.auth`` (see ``session``) to every request on its own.
        ``tc_is_retry=True`` switches off tcex's own 429 retry, so the policy is the only one
        retrying.
        """
        for name in limits:
            self.limiter(name).acquire()
        started = time.monotonic()
        try:
            response = cast(
                'Response', self.session.request(method, path, tc_is_retry=True, **kwargs)
            )
        except (RequestsConnectionError, Timeout, ChunkedEncodingError) as ex:
            raise self._transport_error(ex, method, path) from ex
        self._local.response = response
        self.log.debug(
            f'action=sdk-request, method={method}, url={response.url}, '
            f'status_code={response.status_code}, '
            f'rate_limits={",".join(limits) or "-"}, '
            f'duration_ms={int((time.monotonic() - started) * 1000)}'
        )
        return response

    @staticmethod
    def _transport_error(ex: Exception, method: str, path: str) -> SDKError:
        """Return ``SDKConnectionError`` if the request was never sent, else ``SDKTimeoutError``.

        An SSL failure is a plain ``SDKError``: a certificate problem won't fix itself.
        """
        message = f'{method} {path} -> {type(ex).__name__}: {ex}'
        if isinstance(ex, SSLError):
            return SDKError(message)
        reason = getattr(ex.args[0], 'reason', None) if ex.args else None
        if isinstance(ex, (ConnectTimeout, ProxyError)):
            return SDKConnectionError(message)
        if isinstance(reason, (NewConnectionError, ConnectTimeoutError)):
            return SDKConnectionError(message)
        return SDKTimeoutError(message)

    def _can_resend(self, method: str, path: str, kwargs: dict) -> bool:
        """Return False if the body was used up by the first send (a file, generator, files=)."""
        body = kwargs.get('data')
        if 'files' not in kwargs and isinstance(body, (type(None), str, bytes, dict, list, tuple)):
            return True
        self.log.warning(
            f'action=sdk-request, event=retry-skipped, reason=body-not-replayable, '
            f'method={method}, path={path}'
        )
        return False

    def _refresh_auth(self, err: SDKError) -> bool:
        """Refresh the credentials after ``err``; return False if the auth can't refresh."""
        if self.auth is None or err.response is None:
            return False
        return self.auth.handle_unauthorized(err.response)

    def _wait_to_retry(self, rule: RetryRule, limits: list[str], wait: float):
        """Sleep ``wait``, or with ``penalize_limiter`` pause the call's rate limits for everyone.

        A penalty is waited out by the next ``_send`` in ``acquire()``, heartbeat-safe. A call
        with no rate limits has nothing to penalize, so it sleeps.
        """
        if not (rule.penalize_limiter and limits):
            self.sleep(wait)
            return
        for name in limits:
            self.limiter(name).penalize(wait)

    def _raise_for_response(self, response: Response) -> Response:
        """Return a good response; raise the matching ``SDKError`` for a bad one."""
        if response.ok:
            self.on_success(response)
            return response
        raise self.on_failure(response)

    def get(
        self,
        path: str,
        *,
        policy: SDKPolicy | None = None,
        rate_limits: list[str] | None = None,
        **kwargs,
    ) -> Response:
        """Send a GET; see ``request``."""
        return self.request('GET', path, policy=policy, rate_limits=rate_limits, **kwargs)

    def post(
        self,
        path: str,
        *,
        policy: SDKPolicy | None = None,
        rate_limits: list[str] | None = None,
        **kwargs,
    ) -> Response:
        """Send a POST; see ``request``."""
        return self.request('POST', path, policy=policy, rate_limits=rate_limits, **kwargs)

    def put(
        self,
        path: str,
        *,
        policy: SDKPolicy | None = None,
        rate_limits: list[str] | None = None,
        **kwargs,
    ) -> Response:
        """Send a PUT; see ``request``."""
        return self.request('PUT', path, policy=policy, rate_limits=rate_limits, **kwargs)

    def patch(
        self,
        path: str,
        *,
        policy: SDKPolicy | None = None,
        rate_limits: list[str] | None = None,
        **kwargs,
    ) -> Response:
        """Send a PATCH; see ``request``."""
        return self.request('PATCH', path, policy=policy, rate_limits=rate_limits, **kwargs)

    def delete(
        self,
        path: str,
        *,
        policy: SDKPolicy | None = None,
        rate_limits: list[str] | None = None,
        **kwargs,
    ) -> Response:
        """Send a DELETE; see ``request``."""
        return self.request('DELETE', path, policy=policy, rate_limits=rate_limits, **kwargs)

    # -- overridable hooks --------------------------------------------------------------------

    def on_success(self, response: Response) -> None:
        """Runs on every 2xx. Override to raise for vendors that report errors in a 2xx body.

        A raised ``SDKError`` goes through the retry rules like any other, so a throttle
        reported in the body can be raised as ``SDKRateLimitError`` and is retried as a 429.

        Examples:
            >>> def on_success(self, response):  # GraphQL
            ...     if errors := response.json().get('errors'):
            ...         raise SDKResponseError(
            ...             str(errors), response=response
            ...         )
        """

    def on_failure(self, response: Response) -> SDKError:
        """Return the error for a non-2xx response. Override for vendors with odd statuses.

        Examples:
            >>> def on_failure(
            ...     self, response
            ... ):  # vendor sends 403 when throttling
            ...     if (
            ...         response.status_code == 403
            ...         and 'rate' in response.text
            ...     ):
            ...         return SDKRateLimitError(
            ...             response.text,
            ...             retry_after=self.parse_retry_after(response),
            ...             response=response,
            ...         )
            ...     return super().on_failure(response)
        """
        status = response.status_code
        message = f'{response.request.method} {response.url} -> {status}: {response.text[:500]}'
        if status in (401, 403):
            return SDKAuthError(message, response=response)
        if status == 404:
            return SDKNotFoundError(message, response=response)
        if status == 429:
            retry_after = self.parse_retry_after(response)
            return SDKRateLimitError(message, retry_after=retry_after, response=response)
        if status >= 500:
            return SDKServerError(message, response=response)
        return SDKResponseError(message, response=response)

    def parse_retry_after(self, response: Response) -> float | None:
        """Return the ``Retry-After`` wait in seconds, else None.

        The value can be a number of seconds, an epoch timestamp (seconds, or milliseconds), an
        HTTP date, or an ISO 8601 timestamp. A moment in the past is a wait of 0.

        Override for vendors that say it somewhere else, e.g. ``X-RateLimit-Reset`` or the body.

        Examples:
            >>> def parse_retry_after(self, response):
            ...     reset = response.headers.get('X-RateLimit-Reset')
            ...     return float(reset) - time.time() if reset else None
        """
        value = response.headers.get('Retry-After')
        if not value:
            return None
        try:
            number = float(value)
        except ValueError:
            pass
        else:
            if number >= EPOCH_MS_MIN:
                number /= 1000
            if number >= EPOCH_SECONDS_MIN:
                number -= datetime.now(UTC).timestamp()
            return max(number, 0.0)
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            try:
                retry_at = datetime.fromisoformat(value)
            except ValueError:
                return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        return max((retry_at - datetime.now(UTC)).total_seconds(), 0.0)

    def retry_wait(self, rule: RetryRule, err: SDKError, attempt: int) -> float | None:
        """Return the wait before retry ``attempt`` (1 on the first), or None to give up.

        Uses what the vendor asks for when the rule says so (``use_retry_after``), else the
        rule's backoff. Gives up past ``max_attempts`` or when the wait is over ``max_wait``.
        """
        if rule.max_attempts is not None and attempt > rule.max_attempts:
            return None
        wait = None
        if rule.use_retry_after:
            wait = getattr(err, 'retry_after', None)
            if wait is None and err.response is not None:
                wait = self.parse_retry_after(err.response)
        if wait is None:
            wait = rule.backoff.wait(attempt)
        if rule.max_wait is not None and wait > rule.max_wait:
            return None
        return wait

    # -- helpers ----------------------------------------------------------------------------

    def test_connection(self):
        """Make a cheap authenticated call; raise if it fails. Called by preflight checks."""
        raise NotImplementedError
