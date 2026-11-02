"""Request policy for vendor SDKs: timeout and retry rules. See ``core/sdk/README.md``."""

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .errors import SDKError


class Backoff(BaseModel):
    """Wait ``initial * factor ** (attempt - 1)`` seconds, capped at ``max``.

    Examples:
        >>> [
        ...     Backoff(initial=1, factor=2, max=5).wait(n)
        ...     for n in (1, 2, 3, 4)
        ... ]
        [1, 2, 4, 5]
    """

    model_config = ConfigDict(frozen=True, extra='forbid')

    initial: float = Field(default=1.0, ge=0)
    factor: float = Field(default=2.0, ge=1)
    max: float = Field(default=60.0, ge=0)

    def wait(self, attempt: int) -> float:
        """Return the wait before retry number ``attempt`` (1 on the first retry)."""
        return min(self.initial * self.factor ** (attempt - 1), self.max)


class RetryRule(BaseModel):
    """When to retry a failed call, and how. The first rule that matches the error wins.

    ``on`` takes HTTP statuses and/or SDKError classes. ``max_attempts=0`` turns a rule off.

    Examples:
        >>> RetryRule(
        ...     on={502, 503, 504}, methods={'POST'}, max_seconds=120
        ... )
        >>> RetryRule(on={SDKRateLimitError}, max_attempts=0)
    """

    model_config = ConfigDict(frozen=True, extra='forbid')

    on: frozenset[int | type[SDKError]]
    methods: frozenset[str] | None = None
    max_attempts: int | None = Field(default=None, ge=0)
    max_seconds: float = Field(default=300, ge=0)
    backoff: Backoff = Backoff()
    use_retry_after: bool = False
    max_wait: float | None = Field(default=None, ge=0)
    penalize_limiter: bool = False
    refresh_auth: bool = False

    @field_validator('methods')
    @classmethod
    def upper_methods(cls, value: frozenset[str] | None) -> frozenset[str] | None:
        """Allow ``{'post'}`` as well as ``{'POST'}``."""
        if value is None:
            return None
        return frozenset(method.upper() for method in value)

    def default_name(self) -> str:
        """Return a name made from the rule, e.g. ``POST:502,503`` or ``SDKRateLimitError``."""
        on = ','.join(sorted(o.__name__ if isinstance(o, type) else str(o) for o in self.on))
        return f'{"|".join(sorted(self.methods))}:{on}' if self.methods else on

    def matches(self, err: SDKError, method: str) -> bool:
        """Return True if this rule applies to ``err`` on a ``method`` request."""
        if self.methods is not None and method.upper() not in self.methods:
            return False
        for on in self.on:
            if isinstance(on, type) and isinstance(err, on):
                return True
            if on == err.status_code:
                return True
        return False


class SDKPolicy(BaseModel):
    """How a call behaves: its timeout and retry rules.

    The base has no retry rules: the first error is raised, which suits a playbook (it runs
    once and the platform re-runs it). Each app type subclasses it with its own defaults, e.g.
    ``TiePolicy`` in ``core/sdk/tie_config.py``. ``SDKConfig.policy`` holds the one every call
    uses; a call can pass another with ``policy=``.

    Rules are kept by name, so they can be added, replaced and removed one at a time
    (``add_retry_rule``, ``remove_retry_rule``).

    Examples:
        >>> SDKPolicy(
        ...     timeout=300,
        ...     retry={
        ...         'post-503': RetryRule(on={503}, methods={'POST'})
        ...     },
        ... )
    """

    model_config = ConfigDict(extra='forbid', validate_assignment=True)

    timeout: float = Field(default=30, gt=0)
    #: rules by name, checked in order, the first match wins; empty = no retries
    retry: dict[str, RetryRule] = {}
    #: hard cap on one call, all retries included
    max_seconds: float = Field(default=900, gt=0)

    def add_retry_rule(
        self, rule: RetryRule, name: str | None = None, *, first: bool = False
    ) -> 'SDKPolicy':
        """Add ``rule`` and return the policy, so calls chain.

        ``name`` is how it is removed (``remove_retry_rule``); without one it is generated from
        the rule, e.g. ``POST:502,503``. A name can only be used once. The rule goes last, after
        the rules already there. The first matching rule wins, so pass ``first=True`` for a rule
        that must override one of them.

        Examples:
            >>> self.config.policy.add_retry_rule(
            ...     RetryRule(on={502, 503}, methods={'POST'})
            ... )
            >>> self.config.policy.add_retry_rule(
            ...     RetryRule(on={503}, max_attempts=0),
            ...     name='no-503',
            ...     first=True,
            ... )
        """
        name = name or rule.default_name()
        if name in self.retry:
            ex_msg = f'retry rule {name!r} already exists; remove_retry_rule({name!r}) first'
            raise ValueError(ex_msg)
        self.retry = {name: rule, **self.retry} if first else {**self.retry, name: rule}
        return self

    def remove_retry_rule(self, name: str) -> 'SDKPolicy':
        """Remove a retry rule by name, e.g. one a default policy sets.

        Raises ``KeyError`` for a name that isn't there.
        """
        del self.retry[name]
        return self

    def match(self, err: SDKError, method: str) -> RetryRule | None:
        """Return the first rule that matches ``err``, or None."""
        for rule in self.retry.values():
            if rule.matches(err, method):
                return rule
        return None
