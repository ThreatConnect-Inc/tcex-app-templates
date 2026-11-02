"""SDK configuration model.

Every tunable SDKBase behaviour lives here, in one validated pydantic (v2) model, the same way
``AppSettingsBase``/``AppSettings`` work. Each app type subclasses it with its own defaults
(``TieSDKConfig`` in ``core/sdk/tie_config.py``). To change a value for one instance, pass it
in. Rate limits and auth have helpers that chain:

    config = (
        SDKConfig(base_url=settings.api_url)
        .add_rate_limit(6, timedelta(seconds=30))
        .add_rate_limit(10, timedelta(weeks=1), name='export')
        .set_auth_bearer(api_key)
    )
"""

from datetime import timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .auth import BasicAuth, BearerAuth, HeaderAuth, OAuth2ClientCredentials, SDKAuth
from .policy import SDKPolicy
from .rate_limiter import RateLimitConstraint


class SDKConfig(BaseModel):
    """SDKBase configuration."""

    model_config = ConfigDict(
        arbitrary_types_allowed=True,
        extra='forbid',
        validate_assignment=True,
    )

    #: auth strategy; set it directly or with a ``set_auth_*`` helper. Set before creating
    #: the SDK (the SDK attaches it and builds its session from it).
    auth: SDKAuth | None = Field(None, exclude=True, repr=False)  # never serialize credentials
    #: joined to relative paths; absolute ``https`` URLs are sent as-is
    base_url: str | None = None
    verify_ssl: bool = True
    #: sent on every request (auth headers come from the auth strategy, not here)
    headers: dict[str, str] = Field(default_factory=lambda: {'Accept': 'application/json'})

    #: timeout and retry rules for every call; a call can pass its own with ``policy=``
    policy: SDKPolicy = Field(default_factory=SDKPolicy)

    #: every rate limit by name; a call passes all of them unless it picks with ``rate_limits=``
    rate_limits: dict[str, RateLimitConstraint] = {}

    @field_validator('base_url')
    @classmethod
    def strip_base_url(cls, value: str | None) -> str | None:
        """Drop the trailing slash; tcex joins ``base_url + path`` as plain strings."""
        return value.rstrip('/') or None if value else None

    # -- rate limit helper ---------------------------------------------------------------------

    def add_rate_limit(
        self, count: int, time_window: timedelta | float, name: str | None = None
    ) -> 'SDKConfig':
        """Allow at most ``count`` calls per ``time_window`` (timedelta or seconds).

        ``name`` is how a call picks it (``rate_limits=['export']``) and how it is removed
        (``remove_rate_limit``); without one it is generated, e.g. ``5/60s``. A name can only
        be used once. Add limits before creating the SDK, because the SDK builds its limiters
        once at startup.
        """
        if count < 1:
            ex_msg = f'count must be >= 1, got {count}'
            raise ValueError(ex_msg)
        if not isinstance(time_window, timedelta):
            time_window = timedelta(seconds=time_window)
        name = name or f'{count}/{time_window.total_seconds():g}s'
        if name in self.rate_limits:
            ex_msg = f'rate limit {name!r} already exists; remove_rate_limit({name!r}) first'
            raise ValueError(ex_msg)
        limit: RateLimitConstraint = {'count': count, 'time_window': time_window}
        self.rate_limits = {**self.rate_limits, name: limit}
        return self

    def remove_rate_limit(self, name: str) -> 'SDKConfig':
        """Remove a rate limit by name, e.g. one a vendor config sets by default.

        Raises ``KeyError`` for a name that isn't there.
        """
        del self.rate_limits[name]
        return self

    # -- auth helpers: each sets ``auth`` and returns self, so they chain ---------------------

    def set_auth(self, auth: SDKAuth) -> 'SDKConfig':
        """Use any SDKAuth, e.g. ``CustomAuth(apply=..., refresh=...)`` or a subclass."""
        self.auth = auth
        return self

    def set_auth_bearer(self, token: str) -> 'SDKConfig':
        """Static bearer token."""
        return self.set_auth(BearerAuth(token))

    def set_auth_header(self, header: str, value: str, prefix: str = '') -> 'SDKConfig':
        """Static API key in a custom header."""
        return self.set_auth(HeaderAuth(header, value, prefix))

    def set_auth_basic(self, username: str, password: str) -> 'SDKConfig':
        """HTTP Basic auth."""
        return self.set_auth(BasicAuth(username, password))

    def set_auth_oauth2(
        self, token_url: str, client_id: str, client_secret: str, **kwargs: Any
    ) -> 'SDKConfig':
        """OAuth2 token endpoint; kwargs go to ``OAuth2ClientCredentials``."""
        return self.set_auth(OAuth2ClientCredentials(token_url, client_id, client_secret, **kwargs))
