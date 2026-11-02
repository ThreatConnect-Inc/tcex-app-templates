"""Shared building blocks for vendor SDKs."""

from .auth import (
    BasicAuth,
    BearerAuth,
    CustomAuth,
    HeaderAuth,
    OAuth2ClientCredentials,
    SDKAuth,
)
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
from .policy import Backoff, RetryRule, SDKPolicy
from .rate_limiter import RateLimitConstraint, RateLimiter
from .sdk_base import SDKBase
from .tie_config import TiePolicy, TieSDKConfig

__all__ = [
    'Backoff',
    'BasicAuth',
    'BearerAuth',
    'CustomAuth',
    'HeaderAuth',
    'OAuth2ClientCredentials',
    'RateLimitConstraint',
    'RateLimiter',
    'RetryRule',
    'SDKAuth',
    'SDKAuthError',
    'SDKBase',
    'SDKConfig',
    'SDKConnectionError',
    'SDKError',
    'SDKNotFoundError',
    'SDKPolicy',
    'SDKRateLimitError',
    'SDKResponseError',
    'SDKServerError',
    'SDKTimeoutError',
    'TiePolicy',
    'TieSDKConfig',
]
