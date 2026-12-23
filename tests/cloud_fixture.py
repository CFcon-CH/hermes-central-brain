"""Confluence Cloud substitute at the HTTPS wire, with the response shapes measured on a live tenant.

Two measured details matter: every cursor page reports ``start: 0``, and page titles are unique per
space (case-insensitive), so a second create of the same title is refused with HTTP 400.
"""
from collections import Counter
import json
import re
from threading import Lock
from time import monotonic, sleep
from urllib.parse import parse_qsl, urlencode, urlsplit

from central_brain.contracts import ConfigV2, ConnectorTarget, FeatureFlags, ModelTarget
from central_brain.publisher_v2 import MARKER
from central_brain.service_account import Credentials, Session, WireError
from central_brain.service_transport import PUBLISH_SCOPES, ServiceConfluence
from central_brain.transport import BRAIN_IDENTITY, ServiceBinding

SITE = 'https://fixture.atlassian.net'
ACCOUNT, CLOUD = 'fixture-account', 'fixture-cloud'
SPACE = {'id': '1', 'key': 'KB', 'status': 'current', 'homepageId': '10', 'name': 'Knowledge'}
NODE = 'Operations'


def body_of(text, state='assumed'):
    lines = (MARKER, 'Finding: ' + text, 'Evidence state: ' + state, 'Origin: relayed from a Hermes reply, extracted by brain',
             'Source: Hermes session fixture, turn fixture', 'Timestamp: 2026-12-21T00:00:00Z')
    return ''.join(f'<p>{line}</p>' for line in lines)


class Cloud:
    def __init__(self, *, latency=0.0):
        self.binding = ServiceBinding(BRAIN_IDENTITY, ACCOUNT, SITE, CLOUD)
        self.target = ConnectorTarget(self.binding, SPACE['id'], SPACE['key'], {NODE: '11'})
        self.config = ConfigV2(self.target, FeatureFlags(False, True), ModelTarget('rank', 'one'), ModelTarget('write', 'two'))
        self.latency = latency
        self.lock = Lock()
        self.kinds = Counter()
        self.faults = []  # (kind, before or after the change, error), consumed in order
        self.pages, self.labels, self.unindexed = {}, {}, set()
        self.account = ACCOUNT
        self.cloud = CLOUD
        self.grants, self.revoked = 0, set()
        self.credentials_valid = True
        self.next_id = 1000
        self.search_reply = lambda params, reply: reply
        self.search_window = None  # Confluence may deliver fewer rows per page than requested.
        self._add('11', NODE, '10', '<p>Parent</p>')

    def _add(self, page_id, title, parent, storage, labels=()):
        self.pages[page_id] = {'id': page_id, 'spaceId': SPACE['id'], 'parentId': parent, 'status': 'current',
                               'title': title, 'authorId': ACCOUNT, 'body': {'storage': {'value': storage}},
                               'version': {'number': 1, 'authorId': ACCOUNT}}
        self.labels[page_id] = set(labels)

    def seed(self, count):
        """Add managed observation pages that share no title words with a real finding."""
        for number in range(count):
            text = f'Seeded item number{number} stays unrelated.'
            self._add(str(20000 + number), text.rstrip('.'), '11', body_of(text),
                      ('cb-managed', 'type-observation', 'cb-state-1-assumed', f'cb-digest-{number:064x}'))

    def created(self):
        return [page for page in self.pages.values() if int(page['id']) >= 1000 and int(page['id']) < 20000]

    def client(self, **callbacks):
        session = Session(lambda: Credentials('fixture', 'fixture'), lambda: 0, self.request)
        return ServiceConfluence(BRAIN_IDENTITY, ACCOUNT, SITE, session, cloud=CLOUD, request=self.request,
                                 **({'is_current': lambda: True} | callbacks))

    def request(self, method, url, *, headers, body, deadline):
        if self.latency:
            sleep(self.latency)
        if monotonic() >= deadline:
            raise WireError
        parsed = urlsplit(url)
        path, params = parsed.path, dict(parse_qsl(parsed.query))
        with self.lock:
            kind, handler = self._route(method, path)
            self.kinds[kind] += 1
            if kind not in ('token', 'tenant'):
                self._authorize(headers)
            fault = next((row for row in self.faults if row[0] == kind), None)
            if fault is not None:
                self.faults.remove(fault)
                if fault[1] == 'before':
                    raise fault[2]
            reply = handler(path, params, json.loads(body) if body and kind != 'token' else None)
            if fault is not None:
                raise fault[2]
            return reply

    def _authorize(self, headers):
        token = headers['Authorization'].removeprefix('Bearer ')
        if token in self.revoked:
            raise WireError(401)

    def _route(self, method, path):
        if path == '/oauth/token':
            return 'token', self._token
        if path == '/_edge/tenant_info':
            return 'tenant', lambda *_: {'cloudId': self.cloud}
        for verb, pattern, kind, handler in (
            ('GET', r'/rest/api/user/current', 'user', self._user),
            ('GET', r'/rest/api/search', 'search', self._search),
            ('GET', r'/api/v2/spaces/\d+', 'space', lambda *_: SPACE | {'_links': {'base': SITE + '/wiki'}}),
            ('GET', r'/api/v2/pages', 'title', self._by_title),
            ('GET', r'/api/v2/pages/\d+/labels', 'labels', self._list_labels),
            ('GET', r'/api/v2/pages/\d+', 'page', self._page),
            ('POST', r'/api/v2/pages', 'create', self._create),
            ('PUT', r'/api/v2/pages/\d+', 'update', self._update),
            ('POST', r'/rest/api/content/\d+/label', 'label', self._label),
        ):
            if method == verb and re.fullmatch('/ex/confluence/[^/]+/wiki' + pattern, path):
                return kind, handler
        raise AssertionError(f'Unexpected request {method} {path}')

    def _token(self, *_):
        if not self.credentials_valid:
            raise WireError(401)
        self.grants += 1
        return {'access_token': f'fixture-{self.grants}', 'token_type': 'Bearer', 'expires_in': 3600,
                'scope': ' '.join(PUBLISH_SCOPES)}

    def _user(self, *_):
        return {'type': 'known', 'accountId': self.account, 'displayName': 'Fixture'}

    def _search(self, _path, params, _body):
        rows = [page for number, page in sorted(self.pages.items()) if number not in self.unindexed]
        for name in re.findall(r' AND label = "([^"]+)"', params['cql']):
            rows = [page for page in rows if name in self.labels[page['id']]]
        for name, text in re.findall(r' AND \(label = "([^"]+)" OR text ~ "([^"]+)"\)', params['cql']):
            rows = [page for page in rows if name in self.labels[page['id']] or text in page['body']['storage']['value']]
        for title in re.findall(r' AND title = "((?:[^"\\]|\\.)*)"', params['cql']):
            rows = [page for page in rows if page['title'].casefold() == title.replace('\\"', '"').casefold()]
        offset, limit = int(params.get('cursor', 'offset-0').removeprefix('offset-')), int(params['limit'])
        chunk = rows[offset:offset + min(limit, self.search_window or limit)]
        links = {'base': SITE + '/wiki'}
        if offset + len(chunk) < len(rows):
            following = urlencode({'cql': params['cql'], 'limit': limit, 'cursor': f'offset-{offset + len(chunk)}'})
            links['next'] = '/rest/api/search?' + following
        content = [{'content': {'id': page['id'], 'type': 'page', 'status': 'current', 'title': page['title'],
                                'space': {'id': SPACE['id'], 'key': SPACE['key']}}} for page in chunk]
        return self.search_reply(params, {'results': content, 'start': 0, 'limit': limit, 'size': len(content),
                                          'totalSize': len(rows), '_links': links})

    def _view(self, page):
        return json.loads(json.dumps(page))

    def _by_title(self, _path, params, _body):
        rows = [self._view(page) for page in self.pages.values() if page['title'].casefold() == params['title'].casefold()]
        assert params['space-id'] == SPACE['id'] and params['status'] == 'current'
        return {'results': rows, '_links': {'base': SITE + '/wiki'}}

    def _rows(self, page_id):
        return [{'id': str(index), 'prefix': 'global', 'name': name}
                for index, name in enumerate(sorted(self.labels[page_id]), 1)]

    def _page(self, path, params, _body):
        page = self.pages.get(path.rsplit('/', 1)[1])
        if page is None:
            raise WireError(404)
        view = self._view(page) | {'_links': {'base': SITE + '/wiki'}}
        if params.get('include-labels') == 'true':
            view['labels'] = {'results': self._rows(page['id']), 'meta': {'hasMore': False}, '_links': {'self': 'self'}}
        return view

    def _list_labels(self, path, _params, _body):
        return {'results': self._rows(path.split('/')[-2]), '_links': {'base': SITE + '/wiki'}}

    def _create(self, _path, _params, body):
        if any(page['title'].casefold() == body['title'].casefold() for page in self.pages.values()):
            raise WireError(400)
        page_id = str(self.next_id)
        self.next_id += 1
        self._add(page_id, body['title'], body['parentId'], body['body']['value'])
        return self._view(self.pages[page_id])

    def _update(self, path, _params, body):
        page = self.pages[path.rsplit('/', 1)[1]]
        if body['version']['number'] != page['version']['number'] + 1:
            raise WireError(409)
        page.update(title=body['title'], body={'storage': {'value': body['body']['value']}},
                    version={'number': body['version']['number'], 'authorId': ACCOUNT})
        return self._view(page)

    def _label(self, path, _params, body):
        page_id = path.split('/')[-2]
        self.labels[page_id].update(row['name'] for row in body)
        return self._rows(page_id)
