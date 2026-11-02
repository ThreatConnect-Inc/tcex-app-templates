"""TIE defaults: a running service, so it rides out throttles and vendor outages.

A playbook runs once and the platform re-runs it, so its config keeps the base ``SDKPolicy``
(no retries). See ``core/sdk/README.md``.
"""

from pydantic import Field

from .config import SDKConfig
from .errors import SDKConnectionError, SDKRateLimitError, SDKTimeoutError
from .policy import Backoff, RetryRule, SDKPolicy


class TiePolicy(SDKPolicy):
    """``SDKPolicy`` with the retry rules a TIE app needs."""

    retry: dict[str, RetryRule] = Field(
        default_factory=lambda: {
            # 401: refresh the credentials once, then retry
            'unauthorized': RetryRule(
                on={401}, max_attempts=1, refresh_auth=True, backoff=Backoff(initial=0)
            ),
            # 429: wait what the vendor asks, and make every thread on the rate limits back off
            'rate-limited': RetryRule(
                on={SDKRateLimitError},
                max_seconds=600,
                use_retry_after=True,
                max_wait=300,
                penalize_limiter=True,
                backoff=Backoff(initial=2),
            ),
            # 5xx: not POST/PATCH, the vendor may have acted before it failed
            'server-error': RetryRule(
                on={500, 502, 503, 504},
                methods={'GET', 'HEAD', 'OPTIONS', 'PUT', 'DELETE'},
                max_seconds=120,
                use_retry_after=True,
                backoff=Backoff(max=30),
            ),
            # never reached the vendor: safe for any method
            'not-sent': RetryRule(
                on={SDKConnectionError}, max_seconds=120, backoff=Backoff(max=30)
            ),
            # sent, but no full response: not POST/PATCH
            'no-response': RetryRule(
                on={SDKTimeoutError},
                methods={'GET', 'HEAD', 'OPTIONS', 'PUT', 'DELETE'},
                max_seconds=120,
                backoff=Backoff(max=30),
            ),
        }
    )


class TieSDKConfig(SDKConfig):
    """``SDKConfig`` whose policy is ``TiePolicy``."""

    policy: SDKPolicy = Field(default_factory=TiePolicy)
