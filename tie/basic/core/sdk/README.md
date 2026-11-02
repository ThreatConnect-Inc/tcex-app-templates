# core/sdk: building blocks for vendor SDKs

An app's `sdk/sdk.py` subclasses `SDKBase`, builds an `SDKConfig`, and writes **only vendor endpoints**.
`SDKBase` handles everything else once:

- its own proxied session
- auth on every request, including refresh
- rate limiting
- one policy from the config, or one per call: timeout and retry rules (429, 5xx, 401, connection errors)
- named rate limits, all applied or picked per call
- typed errors
- heartbeat-safe waits
- debug logging that keeps secrets out of the logs

```python
from core.sdk import SDKBase, SDKPolicy, RetryRule, SDKRateLimitError, TieSDKConfig  # everything is exported here
```

| Module | What it gives you |
| :--- | :--- |
| `sdk_base.py` | `SDKBase`: session, `get/post/put/patch/delete`, the retry loop, hooks, `heartbeat` |
| `config.py` | `SDKConfig`: connection settings (base URL, SSL, headers), rate limits, the one `policy`, and `set_auth_*()` helpers |
| `policy.py` | `SDKPolicy` (timeout, retry rules; no retries by default), `RetryRule`, `Backoff` |
| `tie_config.py` | `TieSDKConfig` and `TiePolicy`: the TIE defaults (resilient retry rules). Playbook and job apps keep their own |
| `auth.py` | `SDKAuth` base, `BearerAuth`, `HeaderAuth`, `BasicAuth`, `OAuth2ClientCredentials`, `CustomAuth` |
| `rate_limiter.py` | `RateLimiter` (sliding window, several windows at once), `RateLimitConstraint` |
| `errors.py` | `SDKError` and its subclasses, all of which are `requests.HTTPError` |

---

## Quick start

```python
from datetime import timedelta

from core.sdk import SDKBase, TieSDKConfig


class SDK(SDKBase):
    """Vendor X API."""

    def __init__(self, tcex, settings):
        config = (
            TieSDKConfig(base_url=settings.api_url)  # TiePolicy: retries throttles and outages
            .add_rate_limit(1, timedelta(seconds=2))
            .set_auth_bearer(settings.api_key.value)
        )
        super().__init__(tcex, config)

    def alert(self, alert_id: str) -> dict:
        return self.get(f'/alerts/{alert_id}').json()

    def search(self, body: dict) -> dict:
        return self.post('/alerts/search', json=body).json()

    def test_connection(self):
        self.get('/me')
```

---

## Connection settings: `SDKConfig`

Where the vendor is and how to authenticate, in one pydantic (v2) model, the same pattern as `AppSettingsBase`/`AppSettings`.
Values are checked when the model is created **and** when a field is assigned later. Unknown fields are rejected.

| Field | Default | Notes |
| :--- | :--- | :--- |
| `auth` | `None` | An `SDKAuth`. Set it with a `set_auth_*` helper. It is never included in `model_dump()`, `model_dump_json()` or `repr`. |
| `base_url` | `None` | Joined to relative paths. A trailing `/` is dropped. |
| `verify_ssl` | `True` | |
| `headers` | `{'Accept': 'application/json'}` | Sent on every request. |

Three ways to set values (combine them freely):

```python
# 1. per instance
config = SDKConfig(base_url=url, verify_ssl=False)

# 2. vendor defaults, as a subclass
class DefenderSDKConfig(SDKConfig):
    base_url: str | None = 'https://graph.microsoft.com/v1.0'

# 3. auth helpers that chain
config = DefenderSDKConfig().set_auth_bearer(token)
```

> **Set auth before creating the SDK.** `SDKBase.__init__` attaches it. `base_url`, `verify_ssl` and
> `headers` are read once, when the session is first created.

Rate limits and the policy are config too (see [Rate limiting](#rate-limiting) and
[Retries](#retries-sdkpolicy)). Each app type has its own config class with its own defaults:
`TieSDKConfig` retries like a running service, the base `SDKConfig` retries nothing.

---

## Making requests

`get/post/put/patch/delete(path, *, policy=None, rate_limits=None, **kwargs)` all go through `request` and
**return the `requests.Response` unchanged**. You decide how to read it, so any body type works:

```python
self.get('/items', params={'q': 'x'}).json()
self.get('/feed.csv', headers={'Accept': 'text/csv'}).text
self.delete(f'/reports/{rid}')  # 204: just don't read the body

response = self.get(f'/reports/{rid}/pdf', stream=True, timeout=300)  # big download
with dest.open('wb') as fh:
    for chunk in response.iter_content(chunk_size=1024 * 1024):
        fh.write(chunk)
```

- **Paths:** a relative path is joined to `base_url` (a missing leading `/` is added). An absolute `https://` URL is sent as-is, which is useful for "next" links.
- **Other kwargs** go straight to requests: `params`, `json`, `data`, `headers`, `timeout`, `stream`, and so on.
- **`self.response`** is the last response *this thread* received, including 401, 429 and failed ones. Use it for headers:

```python
def fetch(offset):
    items = self.get('/reports', params={'offset': offset or 0, 'limit': 100}).json()
    total = int(self.response.headers.get('X-Total-Count', 0))
    offset = (offset or 0) + len(items)
    return items, offset if offset < total else None
```

---

## Auth

Auth is set **once on the session** (`session.auth`). requests then applies it to every request
automatically, so `request` never touches it. Every strategy is an `SDKAuth` with three hooks:

| Hook | Default | Purpose |
| :--- | :--- | :--- |
| `apply(r)` | required | Put the current credentials on the request. It must not refresh. |
| `refresh()` | not supported | Get new credentials. |
| `should_refresh()` | `False` | Return True to refresh **before** the next request, e.g. a token near expiry. |

How the hooks run:

- **Before each request:** if `should_refresh()` is true, `refresh()` runs first, under a lock.
- **On the first 401:** `refresh()` runs once and the request is retried.
- **Auth without `refresh`:** every static key falls in this group. A 401 raises `SDKAuthError` without a retry.
- **Two threads hitting a 401:** if another thread already refreshed, the retry uses the new credentials and does not refresh again.

### Built-ins

| Auth | Config helper | Seen in |
| :--- | :--- | :--- |
| `BearerAuth(token)` | `set_auth_bearer(token)` | CTTI, Feedly, Flashpoint |
| `HeaderAuth(header, value, prefix='')` | `set_auth_header('X-API-Key', key)` | GTI (`x-apikey`), Infrawatch, RF (`X-RFToken`) |
| `BasicAuth(user, password)` | `set_auth_basic(user, password)` | TAXII, Intel471 |
| `OAuth2ClientCredentials(token_url, id, secret, ...)` | `set_auth_oauth2(...)` | MS Defender, Wiz, Pulse, Sentinel |

`OAuth2ClientCredentials` options:

| Option | Default | Use |
| :--- | :--- | :--- |
| `scope` | none | |
| `extra_data` | none | Extra form fields, e.g. Wiz's `{'audience': 'wiz-api'}` |
| `grant_type` | `'client_credentials'` | `'password'` plus `extra_data={'username', 'password'}` |
| `send_as` | `'body'` | `'basic'` sends the client credentials as a Basic header |
| `refresh_margin` | `60` | Refresh this many seconds before expiry |

The token is cached until `expires_in - refresh_margin`. The token request goes through a fresh, proxied, unauthenticated session, and its form body is masked in tcex's debug logs.

```python
config = SDKConfig(base_url=api_url).set_auth_oauth2(
    'https://auth.app.wiz.io/oauth/token', client_id, client_secret,
    extra_data={'audience': 'wiz-api'},
)
```

### Function style: `CustomAuth`

For anything not built in, pass the hooks as functions. Example: a login endpoint that hands out an expiring session token.

```python
class LoginSessionSDK(SDKBase):
    def __init__(self, tcex, username, password):
        self._token, self._expires_at = None, 0.0
        auth = CustomAuth(
            apply=lambda r: r.headers.update({'X-Session-Token': self._token or ''}),
            refresh=partial(self._login, username, password),
            should_refresh=lambda: time.time() >= self._expires_at - 60,
            mask_patterns=['X-Session-Token'],  # custom header names: keep them out of logs
        )
        super().__init__(tcex, SDKConfig(base_url='https://api.vendor.com').set_auth(auth))

    def _login(self, username, password):
        # self.new_session(), NOT self.post: post would send the not-yet-valid auth,
        # and a failed login would trigger another refresh.
        response = self.new_session().post(
            f'{self.config.base_url}/auth/login',
            json={'username': username, 'password': password},
            timeout=30,
        )
        response.raise_for_status()
        self._token = response.json()['token']
        self._expires_at = time.time() + response.json()['expires_in']
```

### Subclass style

Override the hooks you need. If you leave out `refresh`, the auth is static.

```python
class HmacAuth(SDKAuth):
    def __init__(self, access_id, secret_key):
        super().__init__()  # pass mask_patterns=[...] for custom header names
        self.access_id, self.secret_key = access_id, secret_key

    def apply(self, r):
        ts = str(int(time.time()))
        sig = hmac.new(self.secret_key.encode(), f'{r.path_url}:{r.method}:{ts}'.encode(),
                       hashlib.sha256).hexdigest()
        r.headers.update({'Timestamp': ts, 'Authorization': f'HMAC {self.access_id}:{sig}'})
        return r
```

Inside hooks, `self.sdk` and `self.new_session()` are available once the SDK has attached the auth.

### Keeping secrets out of the logs

tcex logs a `curl` line at debug level for every **failed** request (or for every request, if `log_curl` is on). Headers are masked in that line by **name**, not by content:

- **Masked by default:** any header whose name contains `authorization`, `cookie`, `password`, `secret`, `session`, `token` or `username` (case-insensitive). The value is replaced by a short masked version.
- **Not masked:** every other header. `X-API-Key`, `x-apikey` and `X-Auth` all print in full.
- **Your own names:** `SDKBase` copies `auth.mask_patterns` onto the session, and tcex adds them to the list above.

`HeaderAuth` does this for you, because it knows its header name:

```python
SDKConfig().set_auth_header('X-API-Key', key)   # X-API-Key is masked in the curl log
```

`BearerAuth`, `BasicAuth` and `OAuth2ClientCredentials` use `Authorization`, which is masked by default.

With `CustomAuth` or a subclass, **you** list any header name that carries a secret and isn't covered above:

```python
CustomAuth(apply=lambda r: r.headers.update({'X-Vendor-Key': key}))                           # leaks
CustomAuth(apply=lambda r: r.headers.update({'X-Vendor-Key': key}), mask_patterns=['X-Vendor-Key'])  # masked
```

Patterns are matched as substrings, so `'X-Vendor'` masks every header with that in its name.

Not covered by header masking:

- **The URL.** tcex logs the full URL, so a key in the query string is printed. Use a header.
- **Request bodies.** They are logged as-is. The OAuth token request turns on `session.mask_body` for its own session, because its form carries `client_secret`. If your vendor takes a secret in a JSON body, set `self.session.mask_body = True`, which masks every body on this SDK's session.
- **The SDK's own failure log.** When a call fails, `request` logs `params` and `json` at debug level. Don't put a credential in either one.

---

## Rate limiting

A rate limit allows at most `count` calls per `time_window`, and has a name. Without one it gets a generated name like `180/600s`. A name can only be used once.

```python
config = (
    TieSDKConfig(base_url=settings.api_url)
    .add_rate_limit(6, timedelta(seconds=30), name='burst')
    .add_rate_limit(180, timedelta(minutes=10), name='ten-minutes')
    .add_rate_limit(5, timedelta(minutes=1), name='export')
)
config.remove_rate_limit('burst')  # e.g. drop one a vendor config sets by default
```

Which limits a call passes is up to the call (`rate_limits=`):

```python
self.get('/alerts')                           # None: every limit
self.post('/export', rate_limits=['export'])  # only 'export'
self.get('/health', rate_limits=[])           # []: no limits
```

Rate limits that come from app inputs can be added in a loop:

```python
for limit in self.model.advanced_settings.rate_limit_constraints:
    config.add_rate_limit(limit['count'], limit['time_window'])
```

Add limits before creating the SDK: it builds its limiters once, at startup.

- **No limits, no throttling.** A config with no rate limits never waits.
- **`None` and `[]` differ.** `None` passes every limit; `[]` passes none. A list passes only the names in it, and an unknown name raises `KeyError`.
- **Every send counts against the budget,** retries included, because each one is a real request to the vendor.
- **Over budget, the call waits:** it does not fail. Long waits ping the heartbeat (see below).
- **On a 429:** the call's rate limits are paused for `Retry-After`, so every thread using them backs off. The retry then waits inside `acquire()`. A call with no rate limits just sleeps.
- **Direct use:** `self.limiter('export')` returns the `RateLimiter` of that limit, for example to wrap a vendor-SDK call. Call `.acquire()` before it.

---

## Errors

Every failure is raised as a typed error. All of them are `requests.HTTPError`, so existing `except HTTPError` code keeps working.

```
SDKError                  .response, .status_code
├── SDKAuthError          401 / 403, or the OAuth token request failed
├── SDKNotFoundError      404
├── SDKRateLimitError     429 after retries     .retry_after (seconds, or None)
├── SDKServerError        5xx after retries
├── SDKResponseError      any other non-2xx, or raised by on_success
├── SDKConnectionError    never reached the vendor (DNS, refused, connect timeout)
└── SDKTimeoutError       sent, but no full response (read timeout, connection dropped)
```

An SSL/certificate failure is a plain `SDKError` and is not retried.

### Status quirks: override `on_success` / `on_failure`

These two methods decide what a response *means*. They are SDK-wide, not per call: a policy never changes what a status is.

| Hook | Runs on | Default |
| :--- | :--- | :--- |
| `on_success(response)` | every 2xx | nothing. Raise an `SDKError` to turn the response into a failure. |
| `on_failure(response) -> SDKError` | every non-2xx | the status map above |

A raised or returned error goes through the retry rules like any other. So a throttle reported in a 2xx body, raised as `SDKRateLimitError`, is retried exactly like a 429.

```python
def on_success(self, response):  # GraphQL returns 200 with "errors"
    if errors := response.json().get('errors'):
        if any(e.get('code') == 'THROTTLED' for e in errors):
            raise SDKRateLimitError('throttled', retry_after=10, response=response)
        raise SDKResponseError(f'GraphQL error: {errors}', response=response)

def on_failure(self, response):  # a vendor that sends 403 when throttling
    if response.status_code == 403 and 'rate limit' in response.text:
        return SDKRateLimitError(response.text, retry_after=self.parse_retry_after(response), response=response)
    return super().on_failure(response)
```

"404 means empty" stays at the call site: `except SDKNotFoundError: return []`.

---

## Retries: `SDKPolicy`

`config.policy` is the one `SDKPolicy` every call uses: its timeout and its retry rules. All retries happen in one loop in `request`:

- **Heartbeat-safe:** every wait goes through `self.sleep()`.
- **Counted:** every attempt passes the rate limiters.
- **Time-boxed:** each rule has its own budget, and the whole call has `max_seconds`.

urllib3 and tcex retry nothing.

```python
SDKPolicy(
    timeout=30,          # per request; a timeout= kwarg on the call wins
    retry={},            # rules by name, checked in order, the first match wins; empty = no retries
    max_seconds=900,     # hard cap on one call, all retries included
)
```

### Defaults per app type

`SDKPolicy` retries nothing: the first error is raised, which suits a playbook (it runs once and the platform re-runs it). Each app type subclasses it and its config with its own defaults. TIE is a running service, so `TiePolicy` / `TieSDKConfig` (`core/sdk/tie_config.py`) retry these rules:

| Rule name | Matches | Methods | Budget | Wait |
| :--- | :--- | :--- | :--- | :--- |
| `unauthorized` | 401 | all | 1 retry | refresh credentials first; an auth that can't refresh raises |
| `rate-limited` | `SDKRateLimitError` (429) | all | 600s | `Retry-After`, else backoff 2, 4, 8… up to 60s. A single wait over 300s raises at once (pause the job). The wait pauses every thread on the call's rate limits. |
| `server-error` | 500, 502, 503, 504 | GET HEAD OPTIONS PUT DELETE | 120s | `Retry-After`, else backoff 1, 2, 4… up to 30s |
| `not-sent` | `SDKConnectionError` | all | 120s | backoff 1, 2, 4… up to 30s |
| `no-response` | `SDKTimeoutError` | GET HEAD OPTIONS PUT DELETE | 120s | backoff 1, 2, 4… up to 30s |

POST and PATCH are **not** retried on a 5xx or a read timeout by `TiePolicy`, because the vendor may have acted before it failed. They are still retried for 429, 401 and "never sent", because the vendor didn't act on those.

### `RetryRule`

| Field | Default | Meaning |
| :--- | :--- | :--- |
| `on` | required | statuses and/or `SDKError` classes, e.g. `{502, 503}` or `{SDKConnectionError}` |
| `methods` | all | e.g. `{'POST'}` |
| `max_attempts` | none | retries before giving up; `0` turns the rule off |
| `max_seconds` | `300` | time budget for this rule in one call |
| `backoff` | `initial=1, factor=2, max=60` | wait `initial * factor ** (attempt - 1)` seconds, capped at `max`. Pass a dict with only what you change, e.g. `backoff={'initial': 0}`; no import needed |
| `use_retry_after` | `False` | wait what the vendor asks for (`retry_after()`), else backoff |
| `max_wait` | none | a single wait longer than this raises at once |
| `penalize_limiter` | `False` | put the wait on the call's rate limits, so every thread backs off |
| `refresh_auth` | `False` | refresh credentials before retrying; raise if the auth can't refresh |

### Changing the policy

For every call, set `policy` on the config (a vendor subclass of the app-type config, or per instance). For one call, pass `policy=`. A policy is used **as it is**: it only retries what its own `retry=` lists.

```python
class SDK(SDKBase):
    def __init__(self, tcex, settings):
        config = TieSDKConfig(base_url=settings.api_url).add_rate_limit(
            5, timedelta(minutes=1), name='export'
        )
        super().__init__(tcex, config)

    def report(self, report_id):
        # a slow endpoint: more time, the usual TIE retry rules
        return self.get(f'/reports/{report_id}', policy=TiePolicy(timeout=300)).json()

    def export(self, body):
        # exports 503 while they build: wait up to 15 minutes, on their own rate limit
        policy = SDKPolicy(timeout=300, retry={'building': RetryRule(on={503}, max_seconds=900)})
        return self.post('/export', json=body, policy=policy, rate_limits=['export']).json()

    def search(self, body):
        # a search POST that is safe to retry on 5xx, plus the usual 401 refresh and 429 wait
        policy = SDKPolicy(retry={
            'post-5xx': RetryRule(on={502, 503, 504}, methods={'POST'}, max_seconds=120),
            'unauthorized': RetryRule(on={401}, max_attempts=1, refresh_auth=True, backoff={'initial': 0}),
            'rate-limited': RetryRule(on={SDKRateLimitError}, use_retry_after=True, max_wait=300, penalize_limiter=True),
        })
        return self.post('/search', json=body, policy=policy).json()
```

Retry rules are kept by name, so you can add, replace or remove one on the config's policy:

```python
policy = self.config.policy
policy.add_retry_rule(RetryRule(on={502, 503}, methods={'POST'}))             # last; name generated: 'POST:502,503'
policy.add_retry_rule(RetryRule(on={503}, max_attempts=0), 'no-503', first=True)  # first match wins, so this overrides
policy.remove_retry_rule('server-error')                                       # drop a default rule
```

A name can only be used once, so replacing a rule is a remove and an add. The `TiePolicy` rules are named `unauthorized`, `rate-limited`, `server-error`, `not-sent` and `no-response`. Both methods return the policy, so they chain.

It changes the config's policy for every call. For one call only, build a new `SDKPolicy` as above.

### Overridable retry hooks

| Hook | Default | Override when |
| :--- | :--- | :--- |
| `parse_retry_after(response) -> float \| None` | `Retry-After` (seconds, an epoch timestamp, an HTTP date or an ISO 8601 timestamp; past = 0), else `None` | the vendor puts it somewhere else, e.g. `X-RateLimit-Reset` or the body |
| `retry_wait(rule, err, attempt) -> float \| None` | `parse_retry_after` when the rule says so, else the rule's backoff; `None` past `max_attempts` / `max_wait` | you need an unusual schedule |

### Bodies that can't be re-sent

A retry re-sends the same request.
- `json=`, `params=`, and `data=` as str, bytes or dict are re-sent as-is.
- A file or generator in `data=`, or `files=`, is used up by the first send, so that call is **not retried**. A `retry-skipped` warning is logged.

### In a task

```python
try:
    ...
except SDKRateLimitError as ex:   # the 429 budget ran out, or Retry-After > 300s
    self.pause(seconds=ex.retry_after)
except SDKAuthError:              # bad credentials: don't keep retrying the job
    raise
```

---

## Heartbeat and long waits

The task watchdog kills a task that is silent for longer than `max_execution_minutes`, and a long rate-limit wait looks silent. Wrap the work:

```python
with self.sdk.heartbeat(partial(self.update_heartbeat, verbose=False)):
    for alert in self.sdk.alerts(body):
        ...
```

- **Every SDK wait goes through `sdk.sleep()`:** limiter waits, every retry wait, and your own `self.sleep()` calls. It sleeps in chunks of at most 30s and pings the callback between them.
- **The heartbeat is per thread,** so tasks sharing one SDK each keep their own callback. It is restored when the `with` block ends.
- **Outside a `heartbeat` block**, for example in a UI endpoint thread, waits are plain sleeps.

---

## Other helpers

- `self.sleep(seconds)`: heartbeat-safe sleep, for your own waits.
- `self.new_session()`: a fresh, proxied, unauthenticated tcex session, for login and token endpoints or one-off calls.
- `test_connection()`: override it with a cheap authenticated call. The app's preflight check calls it.

---

## Limitations and gotchas

- **Limits are in memory.** They are per SDK instance and per process, and they reset on restart. A weekly budget ("10 per week") does not survive a restart, and two SDK instances or two apps on one key don't share a budget. Persist the counts yourself if that matters.
- **Settings are read at startup.** Auth is attached when the SDK is created. `base_url`, `verify_ssl` and `headers` are applied when the session is first created, so changing them afterwards has no effect.
- **Retries re-send the body.** A 401 or 429 re-sends the same request, POST included. That is safe for those statuses, since the vendor didn't process the request, but keep it in mind if a vendor returns them *after* acting on a request. 5xx and read timeouts only retry idempotent methods unless a rule opts in.
- **Absolute `http://` URLs get `base_url` prepended.** This is a tcex rule: only `https://` URLs pass through untouched.
- **There is no query-param auth.** tcex logs full URLs, so a key in the query string would leak into logs. Use a header if the vendor allows it, or `CustomAuth` and accept the risk knowingly.
- **Custom header names need `mask_patterns`** (see [Keeping secrets out of the logs](#keeping-secrets-out-of-the-logs)). tcex only masks header names containing `authorization`, `cookie`, `password`, `secret`, `session`, `token` or `username` by default. `HeaderAuth` adds its own header automatically. With `CustomAuth`, pass `mask_patterns` yourself.
- **Vendor SDKs (falconpy, etc.)** don't go through `request`, so they get no auth, limits, 429 handling or error mapping from here. They can still use `sleep`/`heartbeat` and `self.limiter('name').acquire()`.
- **Thread safety:** one SDK can be shared across tasks. Limiters and auth refresh are locked, and `heartbeat`/`response` are per thread. The underlying `requests.Session` is shared, which is the normal requests usage.
- **One 401 retry only** by default. A second 401 means the credentials really are bad. Add a rule (see above) if a vendor's auth is known to be flaky.
- **Waits are bounded, not short.** With the defaults, one call can spend up to `max_seconds` (900s) retrying. Lower it in the policy for UI-facing calls.

---

## Tests

- `tests/test_core_sdk_base.py` covers SDKBase, policies and retries, rate limits, config, auth and error mapping. HTTP is mocked with `responses`, and time uses a fake clock so waits are instant.

This is a good template for testing an app SDK built on this: a `FakeTcex` with `requests_external.get_session = ExternalSession`, plus `responses.RequestsMock`.
