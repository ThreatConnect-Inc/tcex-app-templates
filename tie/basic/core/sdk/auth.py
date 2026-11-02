"""Auth strategies for vendor SDKs.

Every strategy is an ``SDKAuth`` (a ``requests.auth.AuthBase``). SDKBase sets it as
``session.auth``, so requests applies it to every request and SDK methods never handle auth.

An ``SDKAuth`` is three hooks:

    apply(r)             put credentials on the request             (required)
    refresh()            get new credentials                        (optional)
    should_refresh()    True = refresh before this request         (optional, default False)

``refresh`` also runs once on a 401, then the request is retried. Auth without a
``refresh`` (every static key) raises on a 401 without retrying.

Use a built-in, pass the hooks as functions (``CustomAuth``), or subclass ``SDKAuth``:

    BearerAuth(token)                         Authorization: Bearer <token>
    HeaderAuth('X-API-Key', key)              API key in any header
    BasicAuth(user, password)                 HTTP Basic
    OAuth2ClientCredentials(...)              token endpoint, refreshed before expiry + on 401
    CustomAuth(apply=fn, refresh=fn, should_refresh=fn)
                                              anything else, e.g. a login endpoint
"""

import logging
import re
import threading
import time
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, Literal

from requests import PreparedRequest, Response
from requests.auth import AuthBase, HTTPBasicAuth

from .errors import SDKAuthError

if TYPE_CHECKING:
    from tcex.requests_external.external_session import ExternalSession

    from .sdk_base import SDKBase


class SDKAuth(AuthBase):
    """Base auth strategy.

    Subclass and override ``apply`` (and ``refresh`` / ``should_refresh`` if the
    credentials can be renewed). For function-style auth without a subclass, use
    ``CustomAuth``.
    """

    def __init__(self, mask_patterns: Iterable[str] = ()):
        """Initialize the auth. ``mask_patterns`` are header names tcex must mask in logs."""
        self._mask_patterns = [re.escape(p) for p in mask_patterns]
        self._lock = threading.Lock()
        self.sdk: SDKBase | None = None
        self.log = logging.getLogger('tcex')

    # -- the three hooks ------------------------------------------------------------------------

    def apply(self, r: PreparedRequest) -> PreparedRequest:
        """Put the current credentials on the request. Must not refresh."""
        ex_msg = f'{type(self).__name__} must implement apply()'
        raise NotImplementedError(ex_msg)

    def refresh(self):
        """Get new credentials. Default: not supported (static credentials)."""
        ex_msg = f'{type(self).__name__} does not support refresh'
        raise NotImplementedError(ex_msg)

    def should_refresh(self) -> bool:
        """Return True to refresh before the next request, e.g. a token near expiry."""
        return False

    # -- machinery (normally not overridden) -----------------------------------------------------

    @property
    def can_refresh(self) -> bool:
        """Return True if this auth can get new credentials (``refresh`` is overridden)."""
        return type(self).refresh is not SDKAuth.refresh

    @property
    def mask_patterns(self) -> list[str]:
        """Return header-name regexes tcex should mask in its curl debug logs."""
        return self._mask_patterns

    def attach(self, sdk: 'SDKBase'):
        """Called by SDKBase. Gives hooks ``self.sdk`` (e.g. ``self.sdk.new_session()``)."""
        self.sdk = sdk
        self.log = sdk.log

    def __call__(self, r: PreparedRequest) -> PreparedRequest:
        """Apply credentials to the outgoing request, refreshing first if triggered."""
        if self.can_refresh and self.should_refresh():
            with self._lock:
                if self.should_refresh():  # another thread may have just refreshed
                    self.refresh()
        return self.apply(r)

    def handle_unauthorized(self, response: Response) -> bool:
        """Refresh after a 401. Return True if the request is worth retrying.

        Skips the refresh if another thread already refreshed since this request was sent
        (its credentials differ from the current ones) and still returns True.
        """
        if not self.can_refresh:
            return False
        with self._lock:
            sent = response.request
            if dict(self.apply(sent.copy()).headers) == dict(sent.headers):
                self.log.info(
                    f'action=auth-refresh, reason=unauthorized, auth={type(self).__name__}'
                )
                self.refresh()
        return True

    def new_session(self) -> 'ExternalSession':
        """Return an unauthenticated session for refresh calls (login, token endpoints)."""
        if self.sdk is None:
            ex_msg = f'{type(self).__name__} is not attached to an SDK'
            raise RuntimeError(ex_msg)
        return self.sdk.new_session()


class CustomAuth(SDKAuth):
    """Function-style auth: pass the hooks instead of subclassing.

    Examples:
        >>> # vendor with a login endpoint that hands out an expiring session token
        >>> class SDK(SDKBase):
        ...     def __init__(self, tcex, user, password):
        ...         self._token, self._expires_at = None, 0.0
        ...         auth = CustomAuth(
        ...             apply=lambda r: r.headers.update(
        ...                 {'X-Session': self._token}
        ...             ),
        ...             refresh=partial(self._login, user, password),
        ...             should_refresh=lambda: (
        ...                 time.time() >= self._expires_at
        ...             ),
        ...             mask_patterns=['X-Session'],
        ...         )
        ...         config = SDKConfig(
        ...             base_url='https://api.vendor.com'
        ...         )
        ...         super().__init__(tcex, config.set_auth(auth))
        ...
        ...     def _login(self, user, password):
        ...         # self.new_session(), NOT self._post: _post would send the
        ...         # not-yet-valid auth, and a failed login would trigger another refresh
        ...         response = self.new_session().post(
        ...             f'{self.config.base_url}/login',
        ...             json={'user': user, 'password': password},
        ...         )
        ...         self._token = response.json()['token']
        ...         self._expires_at = (
        ...             time.time() + response.json()['ttl']
        ...         )
    """

    def __init__(
        self,
        apply: Callable[[PreparedRequest], Any],
        refresh: Callable[[], Any] | None = None,
        should_refresh: Callable[[], bool] | None = None,
        mask_patterns: Iterable[str] = (),
    ):
        """Initialize the auth. ``apply`` may edit the request in place or return it."""
        super().__init__(mask_patterns)
        self._apply_fn = apply
        self._refresh_fn = refresh
        self._trigger_fn = should_refresh

    @property
    def can_refresh(self) -> bool:
        """Return True if a ``refresh`` function was given."""
        return self._refresh_fn is not None

    def apply(self, r: PreparedRequest) -> PreparedRequest:
        """Put the current credentials on the request."""
        self._apply_fn(r)
        return r

    def refresh(self):
        """Get new credentials."""
        if self._refresh_fn is None:
            super().refresh()  # raises: not supported
        else:
            self._refresh_fn()

    def should_refresh(self) -> bool:
        """Return True to refresh before the next request."""
        return bool(self._trigger_fn and self._trigger_fn())


class BearerAuth(SDKAuth):
    """Static bearer token: ``Authorization: Bearer <token>``."""

    def __init__(self, token: str):
        """Initialize the auth."""
        super().__init__()
        self.token = token

    def apply(self, r: PreparedRequest) -> PreparedRequest:
        """Put the current credentials on the request."""
        r.headers['Authorization'] = f'Bearer {self.token}'
        return r


class HeaderAuth(SDKAuth):
    """Static API key in any header, e.g. ``HeaderAuth('X-API-Key', key)``."""

    def __init__(self, header: str, value: str, prefix: str = ''):
        """Initialize the auth."""
        super().__init__(mask_patterns=[header])
        self.header = header
        self.value = value
        self.prefix = prefix

    def apply(self, r: PreparedRequest) -> PreparedRequest:
        """Put the current credentials on the request."""
        r.headers[self.header] = f'{self.prefix}{self.value}'
        return r


class BasicAuth(SDKAuth):
    """HTTP Basic auth."""

    def __init__(self, username: str, password: str):
        """Initialize the auth."""
        super().__init__()
        self._basic = HTTPBasicAuth(username, password)

    def apply(self, r: PreparedRequest) -> PreparedRequest:
        """Put the current credentials on the request."""
        return self._basic(r)


class OAuth2ClientCredentials(SDKAuth):
    """OAuth2 token from a token endpoint: refreshed shortly before expiry and on a 401.

    Examples:
        >>> OAuth2ClientCredentials(  # MS Graph
        ...     f'https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token',
        ...     client_id,
        ...     client_secret,
        ...     scope='https://graph.microsoft.com/.default',
        ... )
        >>> OAuth2ClientCredentials(  # Wiz
        ...     'https://auth.app.wiz.io/oauth/token',
        ...     client_id,
        ...     client_secret,
        ...     extra_data={'audience': 'wiz-api'},
        ... )
        >>> OAuth2ClientCredentials(  # password grant (e.g. Sentinel legacy)
        ...     token_url,
        ...     client_id,
        ...     client_secret,
        ...     grant_type='password',
        ...     extra_data={'username': user, 'password': pw},
        ... )
    """

    def __init__(
        self,
        token_url: str,
        client_id: str,
        client_secret: str,
        *,
        scope: str | None = None,
        extra_data: dict[str, Any] | None = None,
        grant_type: str = 'client_credentials',
        send_as: Literal['body', 'basic'] = 'body',
        refresh_margin: float = 60,
    ):
        """Initialize the auth.

        ``send_as='body'`` posts client_id/client_secret in the form body; ``'basic'``
        sends them as an HTTP Basic header instead.
        """
        super().__init__()
        self.token_url = token_url
        self.client_id = client_id
        self.client_secret = client_secret
        self.scope = scope
        self.extra_data = extra_data or {}
        self.grant_type = grant_type
        self.send_as = send_as
        self.refresh_margin = refresh_margin
        self._header: str | None = None
        self._expires_at = 0.0

    def apply(self, r: PreparedRequest) -> PreparedRequest:
        """Put the current token on the request."""
        if self._header:
            r.headers['Authorization'] = self._header
        return r

    def should_refresh(self) -> bool:
        """Refresh when there is no token yet or it is inside the refresh margin."""
        return self._header is None or time.monotonic() >= self._expires_at - self.refresh_margin

    def refresh(self):
        """Fetch a new token from the token endpoint."""
        data = {'grant_type': self.grant_type, **self.extra_data}
        if self.scope:
            data['scope'] = self.scope
        kwargs: dict[str, Any] = {'data': data, 'timeout': 30}
        if self.send_as == 'basic':
            kwargs['auth'] = HTTPBasicAuth(self.client_id, self.client_secret)
        else:
            data.update(client_id=self.client_id, client_secret=self.client_secret)

        session = self.new_session()
        session.mask_body = True  # the form body carries client_secret
        # tc_is_retry=True: skip tcex's uncapped 429 sleep on the token endpoint
        response = session.post(self.token_url, tc_is_retry=True, **kwargs)

        try:
            body = response.json() if response.ok else {}
        except ValueError:
            body = {}
        if not body.get('access_token'):
            self.log.error(
                f'action=oauth-token, status=failed, url={self.token_url}, '
                f'status_code={response.status_code}'
            )
            ex_msg = f'OAuth token request failed: {self.token_url} -> {response.status_code}'
            raise SDKAuthError(ex_msg, response=response)

        token_type = str(body.get('token_type') or 'Bearer').title()
        self._header = f'{token_type} {body["access_token"]}'
        self._expires_at = time.monotonic() + float(body.get('expires_in') or 3600)
        self.log.info(
            f'action=oauth-token, status=fetched, expires_in={body.get("expires_in") or 3600}'
        )
