"""Unit tests for `core.sdk` SDKBase, policies, auth strategies, errors, and RateLimiter.

No network: HTTP is mocked with `responses` (in deps_tests/), sessions are real tcex
ExternalSessions, and time is a fake clock so rate-limit waits are instant.
"""

import io
import logging
import threading
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace

import pytest
import responses
from pydantic import Field, ValidationError
from requests import HTTPError, PreparedRequest, Response
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ConnectTimeout, ReadTimeout, SSLError
from tcex.requests_external.external_session import ExternalSession
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

import core.sdk.auth
import core.sdk.rate_limiter
import core.sdk.sdk_base
from core.sdk import (
    Backoff,
    BasicAuth,
    BearerAuth,
    CustomAuth,
    HeaderAuth,
    OAuth2ClientCredentials,
    RateLimiter,
    RetryRule,
    SDKAuth,
    SDKAuthError,
    SDKBase,
    SDKConfig,
    SDKConnectionError,
    SDKError,
    SDKNotFoundError,
    SDKPolicy,
    SDKRateLimitError,
    SDKResponseError,
    SDKServerError,
    SDKTimeoutError,
    TiePolicy,
    TieSDKConfig,
)

BASE = 'https://api.example.com'
TOKEN_URL = 'https://auth.example.com/oauth/token'


class FakeTcex:
    """Just what SDKBase uses: a logger and fresh external sessions."""

    def __init__(self):
        self.log = logging.getLogger('tcex')
        self.requests_external = SimpleNamespace(get_session=ExternalSession)


class Clock:
    """Fake `time` module: sleep() advances monotonic() instantly and is recorded."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    for module in (core.sdk.sdk_base, core.sdk.auth, core.sdk.rate_limiter):
        monkeypatch.setattr(module, 'time', fake)
    return fake


@pytest.fixture
def api():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        yield rsps


def make_sdk(
    policy: SDKPolicy | None = None,
    *,
    tie: bool = True,
    limits: list[tuple[int, timedelta | float, str]] | None = None,
    **config,
) -> SDKBase:
    """SDKBase with config overrides as kwargs, e.g. make_sdk(auth=BearerAuth('x')).

    ``tie=True`` uses ``TieSDKConfig`` (``TiePolicy``); ``tie=False`` the base ``SDKConfig``
    (no retries). ``policy`` replaces the config's. ``limits`` are (count, window, name).
    """
    config.setdefault('base_url', BASE)
    if policy is not None:
        config['policy'] = policy
    sdk_config = (TieSDKConfig if tie else SDKConfig)(**config)
    for count, time_window, name in limits or ():
        sdk_config.add_rate_limit(count, time_window, name)
    return SDKBase(FakeTcex(), sdk_config)


def oauth(**kwargs) -> OAuth2ClientCredentials:
    return OAuth2ClientCredentials(TOKEN_URL, 'client-id', 'super-secret-value', **kwargs)


def add_token(api, token='tok-1', **body):
    api.add(responses.POST, TOKEN_URL, json={'access_token': token, 'expires_in': 3600, **body})


class SpyLimiter:
    """Count acquire() calls on a real limiter."""

    def __init__(self, limiter: RateLimiter):
        self.count = 0
        original = limiter.acquire

        def acquire():
            self.count += 1
            original()

        limiter.acquire = acquire


@pytest.mark.unit
class TestSDKBaseRequests:
    """Session, path joining, JSON handling, error mapping."""

    def test_bearer_auth_and_base_url_join(self, api):
        api.add(responses.GET, f'{BASE}/v1/items', json={'ok': True})
        sdk = make_sdk(auth=BearerAuth('abc'))

        assert sdk.get('v1/items').json() == {'ok': True}  # leading slash added
        assert api.calls[0].request.headers['Authorization'] == 'Bearer abc'
        assert api.calls[0].request.headers['Accept'] == 'application/json'

    def test_absolute_https_url_not_joined(self, api):
        api.add(responses.GET, 'https://other.example.com/next', json=[])
        assert make_sdk().get('https://other.example.com/next').json() == []

    def test_header_auth(self, api):
        api.add(responses.GET, f'{BASE}/x', json={})
        make_sdk(auth=HeaderAuth('X-API-Key', 'key-123')).get('/x')

        assert api.calls[0].request.headers['X-API-Key'] == 'key-123'

    def test_put_patch_delete(self, api):
        api.add(responses.PUT, f'{BASE}/x', json={'m': 'put'})
        api.add(responses.PATCH, f'{BASE}/x', json={'m': 'patch'})
        api.add(responses.DELETE, f'{BASE}/x', status=204)
        sdk = make_sdk()

        assert sdk.put('/x', json={}).json() == {'m': 'put'}
        assert sdk.patch('/x', json={}).json() == {'m': 'patch'}
        assert sdk.delete('/x').status_code == 204

    def test_non_json_bodies_returned_untouched(self, api):
        api.add(responses.GET, f'{BASE}/feed.csv', body='ip,score\n1.2.3.4,90\n')
        api.add(responses.GET, f'{BASE}/report.pdf', body=b'%PDF-1.7 binary')
        sdk = make_sdk()

        assert sdk.get('/feed.csv').text == 'ip,score\n1.2.3.4,90\n'
        assert sdk.get('/report.pdf', stream=True).content == b'%PDF-1.7 binary'

    def test_response_is_last_response_per_thread(self, api):
        api.add(responses.GET, f'{BASE}/a', json={}, headers={'X-Total-Count': '42'})
        api.add(responses.GET, f'{BASE}/b', status=404)
        sdk = make_sdk()
        assert sdk.response is None

        sdk.get('/a')
        assert sdk.response.headers['X-Total-Count'] == '42'

        with pytest.raises(SDKNotFoundError):
            sdk.get('/b')
        assert sdk.response.status_code == 404  # the failing response is kept too

        seen = []
        other = threading.Thread(target=lambda: seen.append(sdk.response))
        other.start()
        other.join()
        assert seen == [None]

    def test_default_timeout_applied_and_overridable(self, api):
        api.add(responses.GET, f'{BASE}/x', json={})
        sdk = make_sdk()
        sdk.get('/x')
        sdk.get('/x', timeout=5)

        assert api.calls[0].request.req_kwargs['timeout'] == 30
        assert api.calls[1].request.req_kwargs['timeout'] == 5

    @pytest.mark.parametrize(
        ('status', 'error'),
        [
            (400, SDKResponseError),
            (403, SDKAuthError),
            (404, SDKNotFoundError),
            (500, SDKServerError),
        ],
    )
    def test_error_mapping(self, api, clock, status, error):
        api.add(responses.GET, f'{BASE}/x', status=status, body='nope')

        with pytest.raises(error) as ex:
            make_sdk().get('/x')

        assert isinstance(ex.value, HTTPError)  # existing `except HTTPError` still works
        assert ex.value.status_code == status
        assert 'nope' in str(ex.value)

    def test_on_success_override(self, api):
        api.add(responses.POST, f'{BASE}/graphql', json={'errors': [{'message': 'bad query'}]})

        class GraphQLSDK(SDKBase):
            def on_success(self, response):
                if response.json().get('errors'):
                    raise SDKResponseError('graphql error', response=response)

        with pytest.raises(SDKResponseError, match='graphql error'):
            GraphQLSDK(FakeTcex(), TieSDKConfig(base_url=BASE)).post('/graphql', json={})

    def test_own_session_per_sdk(self):
        tcex = FakeTcex()
        first, second = SDKBase(tcex), SDKBase(tcex)

        assert first.session is first.session
        assert first.session is not second.session

    @pytest.mark.parametrize('url', [f'{BASE}/x', 'http://api.example.com/x'])
    def test_mounted_adapter_never_retries(self, url):
        """Every retry is the policy's; urllib3 and tcex's rate-limit handler do nothing."""
        adapter = make_sdk().session.get_adapter(url)

        assert adapter.max_retries.total == 0
        assert getattr(adapter, 'rate_limit_handler', None) is None


@pytest.mark.unit
class TestSDKBaseRateLimits:
    """429 handling, Retry-After parsing, limiters."""

    def test_429_waits_retry_after_then_succeeds(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=429, headers={'Retry-After': '7'})
        api.add(responses.GET, f'{BASE}/x', json={'ok': 1})
        sdk = make_sdk(limits=[(100, 1, 'global')])
        spy = SpyLimiter(sdk.limiter('global'))

        assert sdk.get('/x').json() == {'ok': 1}
        assert sum(clock.sleeps) == pytest.approx(7)
        assert spy.count == 2  # the re-send counts against the budget too

    def test_429_retried_until_its_time_budget_runs_out(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=429, headers={'Retry-After': '100'})

        with pytest.raises(SDKRateLimitError) as ex:
            make_sdk().get('/x')

        assert ex.value.retry_after == 100
        assert len(api.calls) == 7  # 6 waits of 100s fill the 600s budget
        assert sum(clock.sleeps) == pytest.approx(600)

    def test_429_without_retry_after_backs_off(self, api, clock):
        for _ in range(3):
            api.add(responses.GET, f'{BASE}/x', status=429)
        api.add(responses.GET, f'{BASE}/x', json={})
        make_sdk().get('/x')

        assert sum(clock.sleeps) == pytest.approx(2 + 4 + 8)

    def test_429_longer_than_max_raises_immediately(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=429, headers={'Retry-After': '3600'})

        with pytest.raises(SDKRateLimitError) as ex:
            make_sdk().get('/x')

        assert ex.value.retry_after == 3600
        assert len(api.calls) == 1
        assert clock.sleeps == []

    @pytest.mark.parametrize(
        ('headers', 'expected'),
        [
            ({}, None),
            ({'Retry-After': '2.5'}, 2.5),
            ({'Retry-After': '-3'}, 0.0),
            ({'Retry-After': 'garbage'}, None),
        ],
    )
    def test_retry_after_parsing(self, headers, expected):
        response = Response()
        response.headers.update(headers)

        assert make_sdk().parse_retry_after(response) == expected

    @pytest.mark.parametrize(
        'value',
        [
            lambda at: format_datetime(at, usegmt=True),  # HTTP date
            lambda at: at.isoformat(),  # ISO 8601 with offset
            lambda at: at.strftime('%Y-%m-%dT%H:%M:%SZ'),  # ISO 8601, Z
            lambda at: at.replace(tzinfo=None).isoformat(),  # ISO 8601, naive = UTC
            lambda at: str(int(at.timestamp())),  # epoch seconds
            lambda at: str(int(at.timestamp() * 1000)),  # epoch milliseconds
        ],
    )
    def test_retry_after_timestamps(self, value):
        response = Response()
        response.headers['Retry-After'] = value(datetime.now(UTC) + timedelta(seconds=120))

        assert make_sdk().parse_retry_after(response) == pytest.approx(120, abs=3)

    @pytest.mark.parametrize(
        'value',
        [
            format_datetime(datetime(2020, 1, 1, tzinfo=UTC), usegmt=True),
            '2020-01-01T00:00:00Z',
            '1577836800',
        ],
    )
    def test_retry_after_in_the_past_is_zero(self, value):
        response = Response()
        response.headers['Retry-After'] = value

        assert make_sdk().parse_retry_after(response) == 0.0

    def test_call_passes_every_rate_limit_by_default(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', json={})
        sdk = make_sdk(limits=[(100, 1, 'global'), (100, 1, 'export')])
        spies = [SpyLimiter(sdk.limiter('global')), SpyLimiter(sdk.limiter('export'))]

        sdk.get('/x')

        assert [spy.count for spy in spies] == [1, 1]

    def test_call_picks_rate_limits_by_name(self, api, clock):
        api.add(responses.GET, f'{BASE}/export', json={})
        sdk = make_sdk(limits=[(100, 1, 'global'), (1, timedelta(minutes=5), 'export')])
        spies = [SpyLimiter(sdk.limiter('global')), SpyLimiter(sdk.limiter('export'))]

        sdk.get('/export', rate_limits=['export'])
        sdk.get('/export', rate_limits=['export'])

        assert [spy.count for spy in spies] == [0, 2]
        assert sum(clock.sleeps) == pytest.approx(300)  # second call waited on the export window

    def test_empty_list_passes_no_rate_limits(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', json={})
        sdk = make_sdk(limits=[(1, timedelta(minutes=5), 'global')])
        spy = SpyLimiter(sdk.limiter('global'))

        sdk.get('/x', rate_limits=[])
        sdk.get('/x', rate_limits=[])

        assert spy.count == 0
        assert clock.sleeps == []

    def test_unknown_rate_limit_raises(self):
        with pytest.raises(KeyError, match="Unknown rate limit 'nope'"):
            make_sdk().get('/x', rate_limits=['nope'])

    def test_unthrottled_until_a_limit_is_added(self):
        assert make_sdk().config.rate_limits == {}
        assert make_sdk(limits=[(1, 60, 'global')]).limiter('global').limits == [(1, 60.0)]


@pytest.mark.unit
class TestSDKConfig:
    """Defaults, vendor subclasses, per-instance overrides, validation."""

    def test_defaults(self):
        config = SDKConfig()

        assert (config.base_url, config.verify_ssl, config.auth) == (None, True, None)
        assert SDKBase(FakeTcex()).config == config

    def test_vendor_subclass_then_instance_override(self):
        class VendorConfig(SDKConfig):
            verify_ssl: bool = False
            headers: dict[str, str] = Field(default_factory=lambda: {'Accept': 'text/csv'})

        config = VendorConfig(base_url='https://api.vendor.com/', verify_ssl=True)

        assert config.base_url == 'https://api.vendor.com'  # trailing slash dropped
        assert (config.verify_ssl, config.headers) == (True, {'Accept': 'text/csv'})

    def test_config_values_drive_requests(self, api):
        api.add(responses.GET, f'{BASE}/x', json={})
        sdk = make_sdk(SDKPolicy(timeout=7), headers={'Accept': 'text/csv'})
        sdk.get('/x')

        assert api.calls[0].request.req_kwargs['timeout'] == 7
        assert api.calls[0].request.headers['Accept'] == 'text/csv'

    @pytest.mark.parametrize(
        'bad',
        [
            {'verify_ssl': 'not-a-bool'},
            {'not_a_field': 1},
        ],
    )
    def test_validation(self, bad):
        with pytest.raises(ValidationError):
            SDKConfig(**bad)

    def test_validated_on_assignment(self):
        config = SDKConfig()

        with pytest.raises(ValidationError):
            config.headers = 'not-a-dict'


@pytest.mark.unit
class TestRateLimiter:
    """Sliding windows and penalties, on a fake clock."""

    def test_waits_for_window(self, clock):
        limiter = RateLimiter(
            [{'count': 2, 'time_window': timedelta(seconds=10)}], sleep=clock.sleep
        )
        for _ in range(3):
            limiter.acquire()

        assert clock.sleeps == [10]

    def test_multiple_windows(self, clock):
        limiter = RateLimiter(
            [
                {'count': 1, 'time_window': timedelta(seconds=1)},
                {'count': 2, 'time_window': timedelta(seconds=60)},
            ],
            sleep=clock.sleep,
        )
        for _ in range(3):
            limiter.acquire()

        assert clock.sleeps == [1, 59]

    def test_sub_second_window(self, clock):
        limiter = RateLimiter(
            [{'count': 1, 'time_window': timedelta(milliseconds=500)}], sleep=clock.sleep
        )
        limiter.acquire()
        limiter.acquire()

        assert clock.sleeps == [pytest.approx(0.5)]

    def test_penalize_applies_without_limits(self, clock):
        limiter = RateLimiter(sleep=clock.sleep)
        limiter.penalize(5)
        limiter.acquire()

        assert clock.sleeps == [5]


@pytest.mark.unit
class TestHeartbeat:
    """Heartbeat-safe sleep is chunked and thread-local."""

    def test_sleep_pings_heartbeat_between_chunks(self, clock):
        sdk, pings = make_sdk(), []

        with sdk.heartbeat(lambda: pings.append(clock.now)):
            sdk.sleep(65)

        assert clock.sleeps == [30, 30, 5]
        assert len(pings) == 2

    def test_heartbeat_is_thread_local_and_restored(self, clock):
        sdk, pings = make_sdk(), []

        with sdk.heartbeat(lambda: pings.append('main')):
            other = threading.Thread(target=sdk.sleep, args=(65,))
            other.start()
            other.join()

        sdk.sleep(65)
        assert pings == []

    def test_rate_limit_wait_pings_heartbeat(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=429, headers={'Retry-After': '90'})
        api.add(responses.GET, f'{BASE}/x', json={})
        sdk, pings = make_sdk(), []

        with sdk.heartbeat(lambda: pings.append(1)):
            sdk.get('/x')

        assert len(pings) == 2  # 90s wait → pings after 30s and 60s


@pytest.mark.unit
class TestAuth:
    """OAuth token lifecycle, 401 handling, secret masking."""

    def test_oauth_token_cached(self, api, clock):
        add_token(api)
        api.add(responses.GET, f'{BASE}/x', json={})
        sdk = make_sdk(auth=oauth(scope='read'))
        sdk.get('/x')
        sdk.get('/x')

        token_calls = [c for c in api.calls if c.request.url == TOKEN_URL]
        assert len(token_calls) == 1
        assert 'grant_type=client_credentials' in token_calls[0].request.body
        assert 'scope=read' in token_calls[0].request.body
        assert api.calls[-1].request.headers['Authorization'] == 'Bearer tok-1'

    def test_oauth_refreshes_before_expiry(self, api, clock):
        add_token(api, 'tok-1')
        add_token(api, 'tok-2')
        api.add(responses.GET, f'{BASE}/x', json={})
        sdk = make_sdk(auth=oauth())
        sdk.get('/x')
        clock.now += 3600 - 59  # inside the 60s refresh margin
        sdk.get('/x')

        assert api.calls[-1].request.headers['Authorization'] == 'Bearer tok-2'

    def test_oauth_send_as_basic_and_token_type(self, api, clock):
        add_token(api, token_type='bearer')
        api.add(responses.GET, f'{BASE}/x', json={})
        make_sdk(auth=oauth(send_as='basic', extra_data={'audience': 'wiz-api'})).get('/x')

        token_request = api.calls[0].request
        assert token_request.headers['Authorization'].startswith('Basic ')
        assert 'client_secret' not in token_request.body
        assert 'audience=wiz-api' in token_request.body
        assert api.calls[1].request.headers['Authorization'] == 'Bearer tok-1'

    def test_oauth_token_failure(self, api, clock):
        api.add(responses.POST, TOKEN_URL, status=400, json={'error': 'invalid_client'})

        with pytest.raises(SDKAuthError, match='OAuth token request failed'):
            make_sdk(auth=oauth()).get('/x')

    def test_401_refreshes_token_once_then_succeeds(self, api, clock):
        add_token(api, 'tok-1')
        add_token(api, 'tok-2')
        api.add(responses.GET, f'{BASE}/x', status=401)
        api.add(responses.GET, f'{BASE}/x', json={'ok': 1})

        assert make_sdk(auth=oauth()).get('/x').json() == {'ok': 1}
        assert api.calls[-1].request.headers['Authorization'] == 'Bearer tok-2'

    def test_second_401_raises(self, api, clock):
        add_token(api)
        api.add(responses.GET, f'{BASE}/x', status=401)

        with pytest.raises(SDKAuthError):
            make_sdk(auth=oauth()).get('/x')

        assert len([c for c in api.calls if c.request.url != TOKEN_URL]) == 2

    @pytest.mark.parametrize(
        'auth',
        [
            BearerAuth('t'),
            HeaderAuth('X-Key', 'k'),
            BasicAuth('user', 'pw'),
            CustomAuth(apply=bool),
        ],
        ids=['bearer', 'header', 'basic', 'fn-without-refresh'],
    )
    def test_401_without_refresh_raises_without_retry(self, api, auth):
        api.add(responses.GET, f'{BASE}/x', status=401)

        assert auth.can_refresh is False
        with pytest.raises(SDKAuthError):
            make_sdk(auth=auth).get('/x')
        assert len(api.calls) == 1

    def test_basic_auth_header(self, api):
        api.add(responses.GET, f'{BASE}/x', json={})
        make_sdk(auth=BasicAuth('user', 'pw')).get('/x')

        assert api.calls[0].request.headers['Authorization'].startswith('Basic ')

    def test_401_skips_refresh_if_another_thread_already_refreshed(self, clock):
        auth = oauth()
        make_sdk(auth=auth)  # attach
        auth._header, auth._expires_at = 'Bearer new', clock.now + 3600
        stale = Response()
        stale.request = PreparedRequest()
        stale.request.prepare(
            method='GET', url=f'{BASE}/x', headers={'Authorization': 'Bearer old'}
        )

        assert auth.handle_unauthorized(stale) is True  # retry with the new token
        assert auth._header == 'Bearer new'  # no refetch happened (would need the network)

    def test_secrets_not_in_debug_logs(self, api, clock, caplog):
        caplog.set_level(logging.DEBUG, logger='tcex')
        api.add(responses.POST, TOKEN_URL, status=400, json={'error': 'invalid_client'})
        api.add(responses.GET, f'{BASE}/x', status=404)

        with pytest.raises(SDKAuthError):
            make_sdk(auth=oauth()).get('/x')
        with pytest.raises(SDKNotFoundError):
            make_sdk(auth=HeaderAuth('X-Custom-Key', 'key-value-123')).get('/x')

        assert caplog.text.count('curl') >= 2  # tcex logged both failed requests
        assert 'super-secret-value' not in caplog.text
        assert 'key-value-123' not in caplog.text


@pytest.mark.unit
class TestFunctionAuth:
    """SDKAuth built from apply / refresh / should_refresh functions."""

    def _login_auth(self, state: dict, expired=lambda: False) -> SDKAuth:
        def refresh():
            state['logins'] += 1
            state['token'] = f'session-{state["logins"]}'

        return CustomAuth(
            apply=lambda r: r.headers.update({'X-Session': state['token']}),
            refresh=refresh,
            should_refresh=expired,
            mask_patterns=['X-Session'],
        )

    def test_apply_only(self, api):
        api.add(responses.GET, f'{BASE}/x', json={})
        auth = CustomAuth(apply=lambda r: r.headers.update({'X-Key': 'k'}))
        make_sdk(auth=auth).get('/x')

        assert api.calls[0].request.headers['X-Key'] == 'k'

    def test_should_refresh_runs_refresh_before_request(self, api):
        api.add(responses.GET, f'{BASE}/x', json={})
        state = {'logins': 0, 'token': None}
        auth = self._login_auth(state, expired=lambda: state['token'] is None)
        sdk = make_sdk(auth=auth)
        sdk.get('/x')
        sdk.get('/x')

        assert state['logins'] == 1  # only when triggered
        assert api.calls[-1].request.headers['X-Session'] == 'session-1'

    def test_401_refreshes_then_retries_once(self, api):
        api.add(responses.GET, f'{BASE}/x', status=401)
        api.add(responses.GET, f'{BASE}/x', json={'ok': 1})
        state = {'logins': 0, 'token': 'revoked'}

        assert make_sdk(auth=self._login_auth(state)).get('/x').json() == {'ok': 1}
        assert state['logins'] == 1
        assert api.calls[1].request.headers['X-Session'] == 'session-1'

    def test_subclass_overrides_hooks(self, api):
        api.add(responses.GET, f'{BASE}/x', status=401)
        api.add(responses.GET, f'{BASE}/x', json={})

        class Rotating(SDKAuth):
            def __init__(self):
                super().__init__()
                self.key = 'old'

            def apply(self, r):
                r.headers['X-Key'] = self.key
                return r

            def refresh(self):
                self.key = 'new'

        auth = Rotating()
        make_sdk(auth=auth).get('/x')

        assert auth.can_refresh is True
        assert api.calls[1].request.headers['X-Key'] == 'new'

    def test_missing_apply_raises(self):
        with pytest.raises(NotImplementedError, match='must implement apply'):
            SDKAuth().apply(PreparedRequest())
        assert SDKAuth().can_refresh is False
        assert CustomAuth(apply=bool, refresh=lambda: None).can_refresh is True

    def test_refresh_not_supported_by_default(self):
        with pytest.raises(NotImplementedError, match='does not support refresh'):
            BearerAuth('t').refresh()


@pytest.mark.unit
class TestRetries:
    """The retry loop: default rules, call and named policies, transport errors, bodies."""

    @pytest.mark.parametrize(
        ('status', 'error'),
        [(400, SDKResponseError), (403, SDKAuthError), (404, SDKNotFoundError)],
    )
    def test_not_retried(self, api, clock, status, error):
        add_token(api)
        api.add(responses.GET, f'{BASE}/x', status=status)

        with pytest.raises(error):
            make_sdk(auth=oauth()).get('/x')
        assert len([c for c in api.calls if c.request.url != TOKEN_URL]) == 1

    def test_attempts_counted_per_rule(self, api, clock):
        add_token(api, 'tok-1')
        add_token(api, 'tok-2')
        api.add(responses.GET, f'{BASE}/x', status=429, headers={'Retry-After': '1'})
        api.add(responses.GET, f'{BASE}/x', status=401)
        api.add(responses.GET, f'{BASE}/x', status=429, headers={'Retry-After': '1'})
        api.add(responses.GET, f'{BASE}/x', json={'ok': 1})

        assert make_sdk(auth=oauth()).get('/x').json() == {'ok': 1}

    def test_5xx_get_retried_with_backoff(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=502)
        api.add(responses.GET, f'{BASE}/x', status=503)
        api.add(responses.GET, f'{BASE}/x', json={'ok': 1})

        assert make_sdk().get('/x').json() == {'ok': 1}
        assert clock.sleeps == [1, 2]

    def test_5xx_gives_up_when_its_budget_runs_out(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=500)

        with pytest.raises(SDKServerError):
            make_sdk().get('/x')

        assert clock.sleeps == [1, 2, 4, 8, 16, 30, 30]  # 91s; one more 30s passes 120s
        assert len(api.calls) == 8

    def test_503_honours_retry_after(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=503, headers={'Retry-After': '7'})
        api.add(responses.GET, f'{BASE}/x', json={})
        make_sdk().get('/x')

        assert clock.sleeps == [7]

    def test_post_5xx_not_retried_by_default(self, api, clock):
        api.add(responses.POST, f'{BASE}/x', status=503)

        with pytest.raises(SDKServerError):
            make_sdk().post('/x', json={})
        assert len(api.calls) == 1

    def test_post_opts_in_with_a_call_rule(self, api, clock):
        api.add(responses.POST, f'{BASE}/search', status=503)
        api.add(responses.POST, f'{BASE}/search', json={'ok': 1})
        search = SDKPolicy(retry={'post-503': RetryRule(on={503}, methods={'post'})})

        assert make_sdk().post('/search', json={}, policy=search).json() == {'ok': 1}

    def test_call_policy_rules_replace_the_config_rules(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=429, headers={'Retry-After': '3'})
        only_503 = SDKPolicy(retry={'only-503': RetryRule(on={503})})

        with pytest.raises(SDKRateLimitError):
            make_sdk().get('/x', policy=only_503)
        assert len(api.calls) == 1

    def test_base_default_retries_nothing(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=503)

        with pytest.raises(SDKServerError):
            make_sdk(tie=False).get('/x')
        assert len(api.calls) == 1
        assert clock.sleeps == []

    def test_policy_without_rules_retries_nothing(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=429, headers={'Retry-After': '3'})

        with pytest.raises(SDKRateLimitError):
            make_sdk().get('/x', policy=SDKPolicy(timeout=99))
        assert [c.request.req_kwargs['timeout'] for c in api.calls] == [99]

    def test_tie_policy_on_a_base_config(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=429, headers={'Retry-After': '3'})
        api.add(responses.GET, f'{BASE}/x', json={})
        make_sdk(tie=False).get('/x', policy=TiePolicy(timeout=99))

        assert [c.request.req_kwargs['timeout'] for c in api.calls] == [99, 99]
        assert sum(clock.sleeps) == pytest.approx(3)

    def test_config_policy_used_when_no_policy_given(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=503)
        sdk = make_sdk(SDKPolicy(retry={}))

        with pytest.raises(SDKServerError):
            sdk.get('/x')
        assert len(api.calls) == 1

    def test_call_policy_and_rate_limits(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=502)
        api.add(responses.GET, f'{BASE}/x', json={})
        sdk = make_sdk(limits=[(100, 1, 'export')])
        spy = SpyLimiter(sdk.limiter('export'))
        sdk.get('/x', policy=TiePolicy(timeout=300), rate_limits=['export'])

        assert [c.request.req_kwargs['timeout'] for c in api.calls] == [300, 300]
        assert spy.count == 2
        assert clock.sleeps == [1]

    def test_call_max_seconds_caps_every_rule(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=500)

        with pytest.raises(SDKServerError):
            make_sdk().get('/x', policy=TiePolicy(max_seconds=10))
        assert clock.sleeps == [1, 2, 4]  # 7s spent; the next 8s wait would pass 10s

    def test_opt_in_retry_of_403_for_a_static_key(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=403)
        api.add(responses.GET, f'{BASE}/x', status=403)
        api.add(responses.GET, f'{BASE}/x', json={'ok': 1})
        rule = RetryRule(on={401, 403}, max_seconds=300, backoff=Backoff(initial=10))
        sdk = make_sdk(SDKPolicy(retry={'static-key': rule}), auth=BearerAuth('k'))

        assert sdk.get('/x').json() == {'ok': 1}
        assert clock.sleeps == [10, 20]

    @pytest.mark.parametrize('method', ['GET', 'POST'])
    def test_not_sent_retried_for_any_method(self, api, clock, method):
        api.add(method, f'{BASE}/x', body=ConnectTimeout('connect timed out'))
        api.add(method, f'{BASE}/x', json={'ok': 1})

        assert make_sdk().request(method, '/x').json() == {'ok': 1}

    def test_read_timeout_retried_for_get_not_post(self, api, clock):
        api.add(responses.GET, f'{BASE}/get', body=ReadTimeout('read timed out'))
        api.add(responses.GET, f'{BASE}/get', json={'ok': 1})
        api.add(responses.POST, f'{BASE}/post', body=ReadTimeout('read timed out'))
        sdk = make_sdk()

        assert sdk.get('/get').json() == {'ok': 1}
        with pytest.raises(SDKTimeoutError):
            sdk.post('/post', json={})
        assert len([c for c in api.calls if c.request.url.endswith('/post')]) == 1

    @pytest.mark.parametrize(
        ('ex', 'error'),
        [
            (
                RequestsConnectionError(
                    MaxRetryError(None, f'{BASE}/x', NewConnectionError(None, 'refused'))
                ),
                SDKConnectionError,
            ),
            (RequestsConnectionError(ProtocolError('Connection aborted.')), SDKTimeoutError),
            (ConnectTimeout('connect timed out'), SDKConnectionError),
            (ReadTimeout('read timed out'), SDKTimeoutError),
        ],
        ids=['refused', 'dropped', 'connect-timeout', 'read-timeout'],
    )
    def test_transport_error_says_whether_it_was_sent(self, ex, error):
        assert type(SDKBase._transport_error(ex, 'GET', '/x')) is error

    def test_ssl_error_not_retried(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', body=SSLError('certificate verify failed'))

        with pytest.raises(SDKError) as ex:
            make_sdk().get('/x')
        assert type(ex.value) is SDKError
        assert len(api.calls) == 1

    @pytest.mark.parametrize(
        'body',
        [(chunk for chunk in [b'payload']), io.BytesIO(b'payload')],
        ids=['generator', 'file'],
    )
    def test_body_used_up_by_the_first_send_not_retried(self, api, clock, caplog, body):
        api.add(responses.PUT, f'{BASE}/x', status=503)

        with pytest.raises(SDKServerError):
            make_sdk().put('/x', data=body)
        assert len(api.calls) == 1
        assert 'body-not-replayable' in caplog.text

    def test_on_failure_override_turns_403_into_a_rate_limit(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=403, body='rate exceeded')
        api.add(responses.GET, f'{BASE}/x', json={})

        class ThrottlingSDK(SDKBase):
            def on_failure(self, response):
                if response.status_code == 403 and 'rate' in response.text:
                    return SDKRateLimitError(response.text, retry_after=5, response=response)
                return super().on_failure(response)

        ThrottlingSDK(FakeTcex(), TieSDKConfig(base_url=BASE)).get('/x')
        assert sum(clock.sleeps) == pytest.approx(5)

    def test_throttle_in_a_2xx_body_retried_like_a_429(self, api, clock):
        api.add(responses.POST, f'{BASE}/graphql', json={'errors': [{'code': 'THROTTLED'}]})
        api.add(responses.POST, f'{BASE}/graphql', json={'data': 1})

        class GraphQLSDK(SDKBase):
            def on_success(self, response):
                if response.json().get('errors'):
                    raise SDKRateLimitError('throttled', retry_after=4, response=response)

        sdk = GraphQLSDK(FakeTcex(), TieSDKConfig(base_url=BASE))
        assert sdk.post('/graphql', json={}).json() == {'data': 1}
        assert sum(clock.sleeps) == pytest.approx(4)

    def test_penalty_lands_on_the_calls_rate_limits(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=429, headers={'Retry-After': '3'})
        api.add(responses.GET, f'{BASE}/x', json={})
        sdk = make_sdk(limits=[(100, 1, 'x'), (100, 1, 'other')])
        sdk.get('/x', rate_limits=['x'])

        assert sdk.limiter('x')._blocked_until > 0
        assert sdk.limiter('other')._blocked_until == 0

    def test_429_without_rate_limits_still_waits(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=429, headers={'Retry-After': '3'})
        api.add(responses.GET, f'{BASE}/x', json={})
        make_sdk(limits=[(100, 1, 'x')]).get('/x', rate_limits=[])

        assert sum(clock.sleeps) == pytest.approx(3)


@pytest.mark.unit
class TestSDKPolicy:
    """Rule matching and backoff."""

    @staticmethod
    def _error(status: int, cls: type[SDKError] = SDKServerError) -> SDKError:
        response = Response()
        response.status_code = status
        return cls('x', response=response)

    def test_first_matching_rule_wins(self):
        first = RetryRule(on={503})
        policy = SDKPolicy(retry={'first': first, 'second': RetryRule(on={502, 503})})

        assert policy.match(self._error(503), 'GET') is first
        assert policy.match(self._error(502), 'GET').on == {502, 503}
        assert policy.match(self._error(404, SDKNotFoundError), 'GET') is None

    def test_rule_matches_status_class_and_method(self):
        rule = RetryRule(on={418, SDKRateLimitError}, methods={'get'})

        assert rule.matches(self._error(418, SDKResponseError), 'get')
        assert rule.matches(self._error(200, SDKRateLimitError), 'GET')
        assert not rule.matches(self._error(418, SDKResponseError), 'POST')
        assert not rule.matches(self._error(500), 'GET')

    def test_base_policy_has_no_rules(self):
        assert SDKPolicy().retry == {}
        assert SDKPolicy().match(self._error(503), 'GET') is None

    def test_tie_policy_skips_5xx_on_post_but_not_429(self):
        policy = TiePolicy()

        assert policy.match(self._error(503), 'POST') is None
        assert policy.match(self._error(429, SDKRateLimitError), 'POST') is not None

    def test_policy_can_be_changed_and_stays_validated(self, api, clock):
        api.add(responses.GET, f'{BASE}/x', status=503)
        api.add(responses.GET, f'{BASE}/x', json={})
        sdk = make_sdk(tie=False)
        sdk.config.policy.retry['more'] = RetryRule(on={503}, max_seconds=60)
        sdk.config.policy.timeout = 5

        sdk.get('/x')
        assert [c.request.req_kwargs['timeout'] for c in api.calls] == [5, 5]
        with pytest.raises(ValidationError):
            sdk.config.policy.timeout = -1

    def test_add_retry_rule_goes_last_or_first(self):
        base, other = RetryRule(on={503}), RetryRule(on={502})
        urgent = RetryRule(on={503}, methods={'GET'})
        policy = SDKPolicy(retry={'base': base})

        assert policy.add_retry_rule(other, 'other') is policy
        assert list(policy.retry.values()) == [base, other]
        policy.add_retry_rule(urgent, 'urgent', first=True)
        assert list(policy.retry) == ['urgent', 'base', 'other']
        assert policy.match(self._error(503), 'GET') is urgent

    def test_add_retry_rule_generates_a_name(self):
        policy = SDKPolicy()
        policy.add_retry_rule(RetryRule(on={503, 502}, methods={'post'}))
        policy.add_retry_rule(RetryRule(on={SDKRateLimitError, 401}))

        assert list(policy.retry) == ['POST:502,503', '401,SDKRateLimitError']

    def test_retry_rule_name_can_only_be_used_once(self):
        policy = SDKPolicy().add_retry_rule(RetryRule(on={503}), 'a')

        with pytest.raises(ValueError, match="retry rule 'a' already exists"):
            policy.add_retry_rule(RetryRule(on={502}), 'a')
        with pytest.raises(ValueError, match='already exists'):
            policy.add_retry_rule(RetryRule(on={500})).add_retry_rule(RetryRule(on={500}))

    def test_remove_retry_rule(self):
        policy = TiePolicy().remove_retry_rule('server-error')

        assert 'server-error' not in policy.retry
        assert policy.match(self._error(503), 'GET') is None
        assert 'server-error' in TiePolicy().retry  # another policy keeps its own rules
        with pytest.raises(KeyError):
            policy.remove_retry_rule('server-error')

    def test_add_retry_rule_to_the_config_policy(self, api, clock):
        api.add(responses.POST, f'{BASE}/x', status=503)
        api.add(responses.POST, f'{BASE}/x', json={})
        sdk = make_sdk()  # TiePolicy: a POST is not retried on a 503
        sdk.config.policy.add_retry_rule(RetryRule(on={503}, methods={'POST'}))

        sdk.post('/x', json={})
        assert len(api.calls) == 2

    def test_backoff_caps(self):
        backoff = Backoff(initial=1, factor=3, max=20)

        assert [backoff.wait(n) for n in range(1, 5)] == [1, 3, 9, 20]


@pytest.mark.unit
class TestAddRateLimit:
    """SDKConfig.add_rate_limit()."""

    def test_limits_are_kept_by_name(self):
        config = (
            SDKConfig()
            .add_rate_limit(6, timedelta(seconds=30), 'burst')
            .add_rate_limit(180, 600)  # seconds, name generated
            .add_rate_limit(10, timedelta(weeks=1), name='export')
        )

        assert list(config.rate_limits) == ['burst', '180/600s', 'export']
        assert config.rate_limits['burst'] == {'count': 6, 'time_window': timedelta(seconds=30)}

    def test_each_limit_is_its_own_limiter(self):
        sdk = make_sdk(limits=[(6, 30, 'burst'), (180, 600, 'hour')])

        assert sdk.limiter('burst').limits == [(6, 30.0)]
        assert sdk.limiter('hour').limits == [(180, 600.0)]

    def test_remove_rate_limit(self):
        config = SDKConfig().add_rate_limit(1, 1, 'a').add_rate_limit(2, 1, 'b')

        assert list(config.remove_rate_limit('a').rate_limits) == ['b']
        with pytest.raises(KeyError):
            config.remove_rate_limit('a')

    def test_name_can_only_be_used_once(self):
        config = SDKConfig().add_rate_limit(1, 1, 'a')

        with pytest.raises(ValueError, match="rate limit 'a' already exists"):
            config.add_rate_limit(2, 1, 'a')
        with pytest.raises(ValueError, match='already exists'):
            config.add_rate_limit(5, 60).add_rate_limit(5, 60)

    def test_count_must_be_positive(self):
        with pytest.raises(ValueError, match='count must be >= 1'):
            SDKConfig().add_rate_limit(0, 10)

    def test_not_shared_between_sdks(self):
        make_sdk(limits=[(1, 1, 'a')])

        assert make_sdk().config.rate_limits == {}


@pytest.mark.unit
class TestConfigAuthHelpers:
    """set_auth_* helpers on SDKConfig."""

    def test_helpers_set_auth_and_chain(self):
        assert isinstance(SDKConfig().set_auth_bearer('t').auth, BearerAuth)
        assert isinstance(SDKConfig().set_auth_header('X-Key', 'k').auth, HeaderAuth)
        assert isinstance(SDKConfig().set_auth_basic('u', 'p').auth, BasicAuth)
        config = SDKConfig(base_url=BASE).set_auth_oauth2(TOKEN_URL, 'id', 'secret', scope='s')
        assert isinstance(config.auth, OAuth2ClientCredentials)
        assert config.auth.scope == 's'
        assert config.base_url == BASE

    def test_auth_never_serialized_or_shown(self):
        config = SDKConfig().set_auth_bearer('very-secret-token')

        assert 'auth' not in config.model_dump()
        assert 'very-secret-token' not in repr(config)

    def test_auth_must_be_sdk_auth(self):
        with pytest.raises(ValidationError):
            SDKConfig(auth='not-an-auth')
