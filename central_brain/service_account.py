"""Profile-local Atlassian client-credentials session and bounded HTTPS wire."""
from dataclasses import dataclass, field
from http.client import HTTPException
import json
import re
from threading import Lock
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, parse_http_list

from .transport import ConnectionNeedsAttention

TOKEN_ENDPOINT = 'https://auth.atlassian.com/oauth/token'
RESPONSE_LIMIT = 2_000_000
CREDENTIAL_LIMIT = 16_384
_TOKEN = re.compile(r'[a-zA-Z0-9._~+/=-]{1,16384}')
_SCOPE_DENIAL = re.compile(r'error\s*=\s*"insufficient_scope"', re.IGNORECASE)


@dataclass(frozen=True, repr=False)
class Credentials:
    client: str
    secret: str


def parse_credentials(raw):
    try:
        pairs = [line.partition(':') for line in raw.decode('utf-8-sig').split('\n') if line.strip()]
        first, second = [(key.removeprefix('\ufeff').strip(), delimiter, value.strip())
                         for key, delimiter, value in pairs]
        if not all(all(pair) for pair in (first, second)):
            raise ValueError
        secret_first, secret_second = ('secret' in pair[0].lower() for pair in (first, second))
        if secret_first == secret_second:
            raise ValueError
    except ValueError:
        raise ConnectionNeedsAttention('credentials_invalid') from None
    return Credentials(second[2], first[2]) if secret_first else Credentials(first[2], second[2])


class WireError(Exception):
    def __init__(self, status=0, *, scope_denied=False):
        super().__init__('http_unavailable')
        self.status = status
        self.scope_denied = scope_denied


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _insufficient_scope(challenge):
    scheme, _, params = challenge.partition(' ')
    return scheme.lower() == 'bearer' and any(_SCOPE_DENIAL.fullmatch(param) for param in parse_http_list(params))


def _split_link(value, separator):
    """Split in one pass, leaving quoted values and URI references intact."""
    start, closing = 0, None
    delimiters = {'<': '>', '"': '"'}
    chars = enumerate(value)
    for index, char in chars:
        if closing == '"' and char == '\\':
            next(chars, None)
        elif closing is not None:
            if char == closing:
                closing = None
        elif char == separator:
            yield value[start:index].strip()
            start = index + 1
        else:
            closing = delimiters.get(char)
    yield value[start:].strip()


def _is_next_relation(params):
    for parameter in _split_link(params, ';'):
        key, _, value = parameter.partition('=')
        if key.strip().lower() == 'rel':
            return value.strip().lower() in ('next', '"next"')
    return False


def _successors(headers):
    for header in headers:
        for entry in _split_link(header, ','):
            target, end, params = entry.partition('>')
            if not end or not target.startswith('<') or len(target) == 1 or '<' in target[1:]:
                continue
            params = params.lstrip()
            if params.startswith(';') and _is_next_relation(params[1:]):
                yield target[1:]


def https_request(method, url, *, headers, body, deadline):
    timeout = min(8, deadline - monotonic())
    if timeout <= 0 or not url.startswith('https://'):
        raise WireError
    request = Request(url, data=body, headers={'Accept': 'application/json'} | headers, method=method)
    # No env proxies, no redirects, no tracing, and default certificate/host verification.
    status = 0
    try:
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=timeout) as response:
            status = response.status
            raw = bytearray()
            for chunk in iter(lambda: response.read1(65536), b''):
                if len(raw) + len(chunk) > RESPONSE_LIMIT or monotonic() >= deadline:
                    raise ValueError
                raw.extend(chunk)
            successors = list(_successors(response.headers.get_all('Link', ())))
        if monotonic() >= deadline:
            raise ValueError
        data = json.loads(raw)
        if not isinstance(data, (dict, list)):
            raise TypeError
        if successors:
            if len(successors) != 1 or not isinstance(data, dict):
                raise ValueError
            data['_next_header'] = successors[0]
        return data
    except HTTPError as error:
        challenges = error.headers.get_all('WWW-Authenticate', ()) if error.headers is not None else ()
        error.close()
        raise WireError(error.code, scope_denied=any(_insufficient_scope(value) for value in challenges)) from None
    except (OSError, HTTPException, ValueError, TypeError, RecursionError):
        raise WireError(status) from None


@dataclass(frozen=True)
class Token:
    value: str = field(repr=False)
    expires: float
    scopes: frozenset[str] | None


class Session:
    def __init__(self, read_credentials, stamp, request=https_request, *, clock=monotonic):
        self._read_credentials, self._stamp, self._request, self._clock = read_credentials, stamp, request, clock
        self._lock = Lock()
        self._token = None
        self._seen = None

    def _acquire(self, deadline):
        if not self._lock.acquire(timeout=max(0, deadline - self._clock())):
            raise ConnectionNeedsAttention('token_unavailable')

    def token(self, deadline):
        self._acquire(deadline)
        try:
            stamp = self._stamp()
            start = self._clock()
            if start >= deadline:
                raise ConnectionNeedsAttention('token_unavailable')
            if self._seen == stamp and self._token is not None and start < self._token.expires:
                return self._token
            self._token = None
            token = self._grant(start, deadline)
            if self._stamp() != stamp:
                raise ConnectionNeedsAttention('credentials_invalid')
            self._seen, self._token = stamp, token
            return token
        finally:
            self._lock.release()

    def _grant(self, start, deadline):
        credentials = self._read_credentials()
        try:
            data = self._request('POST', TOKEN_ENDPOINT, headers={'Content-Type': 'application/x-www-form-urlencoded'},
                                 body=urlencode({'grant_type': 'client_credentials', 'audience': 'api.atlassian.com',
                                                 'client_id': credentials.client,
                                                 'client_secret': credentials.secret}).encode('ascii'),
                                 deadline=deadline)
        except WireError:
            raise ConnectionNeedsAttention('token_unavailable') from None
        finally:
            del credentials
        if not isinstance(data, dict):
            raise ConnectionNeedsAttention('token_unavailable')
        value, kind, ttl = (data.get(key) for key in ('access_token', 'token_type', 'expires_in'))
        if not isinstance(value, str) or not _TOKEN.fullmatch(value) or str(kind).lower() != 'bearer':
            raise ConnectionNeedsAttention('token_unavailable')
        if type(ttl) not in (int, float) or not 0 < ttl <= 10**9:
            raise ConnectionNeedsAttention('token_unavailable')
        expires = start + (ttl - min(30, ttl / 10))
        scope = data.get('scope')
        scopes = frozenset(scope.split() if isinstance(scope, str) else ()) if 'scope' in data else None
        return Token(value, expires, scopes)

    def reject(self, token, deadline):
        self._acquire(deadline)
        try:
            if self._token is token:
                self._token = None
        finally:
            self._lock.release()

    def use_if_current(self, token, deadline, dispatch):
        """Do not let a refresh race the last credential check and dispatch."""
        self._acquire(deadline)
        try:
            if self._token is token and self._seen == self._stamp() and self._clock() < token.expires:
                return dispatch()
            return None
        finally:
            self._lock.release()
