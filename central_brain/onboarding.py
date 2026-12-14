"""Read-only Confluence Cloud onboarding with an injectable transport."""
from __future__ import annotations

import base64
import http.client
import json
import re
from dataclasses import dataclass
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID


class SetupError(ValueError):
    """A sanitized onboarding error; must not include remote bodies or credentials."""


Credentials = tuple[str, str]
SITE = re.compile(r'https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.atlassian\.net')
DIGITS = re.compile(r'[1-9][0-9]{0,31}')


class GetJSON(Protocol):
    def __call__(self, url: str, auth: Credentials | None) -> dict: ...


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def get_json(url: str, auth: Credentials | None) -> dict:
    headers = {'Accept': 'application/json'}
    if auth is not None:
        headers['Authorization'] = 'Basic ' + base64.b64encode(':'.join(auth).encode()).decode('ascii')
    request = Request(url, headers=headers, method='GET')
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            data = response.read(2_000_001)
            links = response.headers.get_all('Link', [])
        if len(data) > 2_000_000:
            raise SetupError('Confluence response exceeded size limit')
        result = obj(json.loads(data))
        if links and urlsplit(url).path.endswith('/wiki/api/v2/spaces'):
            header_next = re.findall(r'<([^>]+)>\s*;\s*rel\s*=\s*"?next"?(?=\s*(?:[,;]|$))', ','.join(links))
            if len(header_next) > 1:
                raise SetupError('Ambiguous space pagination header')
            if header_next:
                result['_links'] = obj(result.get('_links', {})) | {'next': header_next[0]}
        return result
    except HTTPError as error:
        error.close()
        raise SetupError(f'Confluence HTTP {error.code}; check site, scopes and permissions') from None
    except (URLError, OSError, http.client.HTTPException):
        raise SetupError('Confluence unavailable or request timed out') from None
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise SetupError('Invalid JSON from Confluence') from None


def obj(value) -> dict:
    if not isinstance(value, dict):
        raise SetupError('Invalid Confluence response object')
    return value


def records(data: dict, key: str = 'results') -> list[dict]:
    results = data.get(key)
    if not isinstance(results, list):
        raise SetupError('Invalid Confluence response list')
    return [obj(record) for record in results]


def numeric_id(value) -> str:
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not DIGITS.fullmatch(value):
        raise SetupError('Invalid space or page ID')
    return value


def cloud_uuid(value) -> str:
    if not isinstance(value, str):
        raise SetupError('Invalid Confluence cloud ID')
    try:
        parsed = UUID(value)
        if str(parsed) == value and parsed.int:
            return value
    except ValueError:
        pass
    raise SetupError('Invalid Confluence cloud ID')


def site_origin(value: str) -> str:
    if not isinstance(value, str):
        raise SetupError('A Confluence Cloud site URL is required')
    value = value.strip().lower().removesuffix('/').removesuffix('/wiki')
    if not SITE.fullmatch(value):
        raise SetupError('Use the canonical HTTPS *.atlassian.net site URL')
    return value


def check_credentials(auth: Credentials) -> None:
    email, token = auth
    if (not re.fullmatch(r'[^\s:@]+@[^\s:@]+', email) or not token or
            any(not field.isascii() or not field.isprintable() or ' ' in field for field in auth)):
        raise SetupError('Missing or invalid Atlassian credential')


class Client:
    def __init__(self, transport: GetJSON, cloud_id: str, auth: Credentials):
        self.root = f'https://api.atlassian.com/ex/confluence/{cloud_uuid(cloud_id)}/wiki'
        check_credentials(auth)
        self._auth = auth
        self._transport = transport

    def get(self, path: str, **query) -> dict:
        if not re.fullmatch(r'/(?:api/v2|rest/api)(?:/[a-zA-Z0-9_-]+)+', path):
            raise SetupError('Invalid Confluence API path')
        return obj(self._transport(self.root + path + ('?' + urlencode(query) if query else ''), self._auth))


def next_cursor(data, site: str, client: Client) -> str | None:
    next_url = obj(data.get('_links', {})).get('next')
    if next_url is None:
        return None
    if isinstance(next_url, str) and 0 < len(next_url) < 8192:
        # Never follow URLs from response bodies. Extract only a cursor from an expected URL.
        try:
            parsed = urlsplit(next_url)
            absolute = f'{parsed.scheme}://{parsed.netloc}{parsed.path}'
            allowed = {client.root + '/api/v2/spaces', site + '/wiki/api/v2/spaces'}
            relative = (not parsed.scheme and not parsed.netloc and
                        parsed.path in ('/wiki/api/v2/spaces', '/api/v2/spaces'))
            cursor = parse_qs(parsed.query).get('cursor', [])
            if (relative or absolute in allowed) and not parsed.fragment and len(cursor) == 1 and cursor[0]:
                return cursor[0]
        except ValueError:
            pass
    raise SetupError('Invalid space pagination link')


def select_space(client: Client, site: str, selector: str, by_name: bool) -> dict:
    if not selector.strip() or len(selector) > 255 or not selector.isprintable():
        raise SetupError('An explicit space key or name is required')
    selector = selector.strip()
    matches = {}
    cursors = set()
    query = {} if by_name else {'keys': selector}
    expected = selector.casefold() if by_name else selector
    for _ in range(50):
        data = client.get('/api/v2/spaces', **query, status='current', limit=100)
        field = 'name' if by_name else 'key'
        for space in records(data):
            label = space.get(field)
            if not isinstance(label, str):
                raise SetupError('Invalid space list entry')
            match_key = label.casefold() if by_name else label
            if match_key == expected:
                sid = numeric_id(space.get('id'))
                if sid in matches and matches[sid] != space:
                    raise SetupError('Inconsistent space listing')
                matches[sid] = space
                if len(matches) > 1:
                    raise SetupError('Space name is ambiguous; use its unique key')
        cursor = next_cursor(data, site, client)
        if cursor is None:
            break
        if cursor in cursors:
            raise SetupError('Space pagination repeated a cursor')
        cursors.add(cursor)
        query = {'cursor': cursor}
    else:
        raise SetupError('Space pagination limit exceeded; use a space key')
    if not matches:
        raise SetupError('No accessible space matches the selector')
    return next(iter(matches.values()))


def current_user(client: Client) -> str:
    data = client.get('/rest/api/user/current')
    account = data.get('accountId')
    if (data.get('type') != 'known' or not isinstance(account, str) or
            not re.fullmatch(r'[a-zA-Z0-9:_-]{1,256}', account)):
        raise SetupError('Authenticated Atlassian identity could not be verified')
    return account


def verify_space(client: Client, space_id: str, key: str) -> dict:
    space = client.get('/api/v2/spaces/' + numeric_id(space_id))
    if (numeric_id(space.get('id')) != space_id or space.get('key') != key or
            space.get('status') != 'current'):
        raise SetupError('Confluence space binding mismatch or space is not current')
    return space


def verify_parent(client: Client, space_id: str, parent_id: str) -> None:
    page = client.get('/api/v2/pages/' + numeric_id(parent_id))
    if (numeric_id(page.get('id')) != parent_id or numeric_id(page.get('spaceId')) != space_id or
            page.get('status') != 'current'):
        raise SetupError('Target parent is not a current page in the selected space')


def verify_page_access(client: Client, space_id: str) -> None:
    pages = client.get('/api/v2/spaces/' + numeric_id(space_id) + '/pages', limit=1, status='current')
    for page in records(pages):
        if numeric_id(page.get('spaceId')) != space_id:
            raise SetupError('Page listing returned a foreign space')


@dataclass(frozen=True)
class VerifiedTarget:
    site: str
    cloud_id: str
    space_id: str
    space_key: str
    parent_id: str | None
    reader_account_id: str
    publisher_account_id: str | None


def verify(transport: GetJSON, *, site: str, selector: str, by_name: bool,
           reader: Credentials, parent_id: str | None = None,
           publisher: Credentials | None = None, probe_cql: bool = False) -> VerifiedTarget:
    site = site_origin(site)
    check_credentials(reader)
    if publisher is not None:
        check_credentials(publisher)
        if reader[1] == publisher[1]:
            raise SetupError('Reader and publisher require separate API tokens')
    if parent_id is not None:
        parent_id = numeric_id(parent_id)
    cloud_id = cloud_uuid(obj(transport(site + '/_edge/tenant_info', None)).get('cloudId'))
    client = Client(transport, cloud_id, reader)
    reader_id = current_user(client)
    choice = select_space(client, site, selector, by_name)
    space_id, key = numeric_id(choice.get('id')), choice.get('key')
    if not isinstance(key, str) or not key or len(key) > 255 or not key.isprintable():
        raise SetupError('Invalid space key')
    space = verify_space(client, space_id, key)
    if by_name and space.get('name') != choice.get('name'):
        raise SetupError('Confluence space binding mismatch; name changed during setup')
    verify_page_access(client, space_id)
    if probe_cql:
        escaped_key = key.replace('\\', '\\\\').replace('"', '\\"')
        records(client.get('/rest/api/search', cql=f'type = page AND space = "{escaped_key}"', limit=1))
    if parent_id is not None:
        verify_parent(client, space_id, parent_id)
    publisher_id = None
    if publisher is not None:
        writer = Client(transport, cloud_id, publisher)
        publisher_id = current_user(writer)
        verify_space(writer, space_id, key)
        verify_page_access(writer, space_id)
        operations = records(writer.get('/api/v2/spaces/' + space_id + '/operations'), 'operations')
        if not any(op.get('operation') == 'create' and op.get('targetType') == 'page' for op in operations):
            raise SetupError('Publisher lacks permission to create pages in this space')
        if parent_id is not None:
            verify_parent(writer, space_id, parent_id)
    return VerifiedTarget(site, cloud_id, space_id, key, parent_id, reader_id, publisher_id)
