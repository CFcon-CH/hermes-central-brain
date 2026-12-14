"""Two independent gateway-shaped contexts against one synthetic Confluence space."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
from time import monotonic
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs, urlsplit

from central_brain.contracts import ModelTarget, RecallState, Scope, TurnEvidence
from central_brain.observation_publisher import POST_CREATE_RESERVE, ObservationPublisher
from central_brain.observation_runtime import Journal, run_observation
from central_brain.recall import TurnRecall, twg_login_profile
from central_brain.search import build_search_adapter
from central_brain.search_twg import CommandResult
from test_observation_runtime import searching
from test_publisher import FakeConfluence
from test_writer import CFG, STAMP, TARGET

KEYWORDS = ('Orchid', 'Bamboo')
SESSION = 'same-session'
READERS = {('reader@example.invalid', f'reader-{i}') for i in (0, 1)}
PUBLISHERS = {('publisher@example.invalid', f'publisher-{i}') for i in (0, 1)}


class Space:
    """The shared synthetic space: publishers write through FakeConfluence, readers see every page."""

    def __init__(self):
        self.api = FakeConfluence()
        self.lock = Lock()
        self.ready, self.published = Barrier(2, timeout=8), Barrier(2, timeout=8)
        self.writer_calls, self.rank_calls, self.cli_calls = [], [], []
        self.start = monotonic()

    def reader_view(self, path, query):
        pages = list(self.api.pages.values())
        if path == '/rest/api/search':
            assert 'space = "TEST"' in query['cql'][0]
            return {'results': [{'content': {'id': p['id'], 'type': 'page', 'status': 'current'},
                                 'excerpt': p['body']['atlas_doc_format']['value']} for p in pages]}
        return {'/rest/api/user/current': {'accountId': 'reader', 'type': 'known'},
                '/api/v2/spaces/20': {'id': '20', 'key': 'TEST', 'status': 'current'},
                '/api/v2/spaces/20/pages': {'results': pages}}.get(path)

    def transport(self, method, url, auth, payload, timeout):
        with self.lock:
            parsed = urlsplit(url)
            path = parsed.path.split('/wiki')[-1]
            if path == '/_edge/tenant_info':
                assert parsed.netloc == 'fixture.atlassian.net' and auth is None
                return {'cloudId': TARGET.cloud_id}
            assert parsed.netloc == 'api.atlassian.com'
            assert parsed.path.startswith('/ex/confluence/' + TARGET.cloud_id + '/wiki/')
            if auth not in PUBLISHERS:
                assert auth in READERS and method == 'GET' and payload is None
                view = self.reader_view(path, parse_qs(parsed.query))
                if view is not None:
                    return view
            return self.api(method, url, auth, payload, timeout)


class Gateway:
    def __init__(self, space, index, home):
        self.space, self.index, self.home = space, index, home
        self.config = replace(CFG, search_backend=('model', 'twg')[index],
                              writer=ModelTarget('writer', f'writer-{index}'))
        self.scope = Scope.bind(home, TARGET)
        self.journal = Journal(home)
        self.reader = ('reader@example.invalid', f'reader-{index}')
        self.publisher = ('publisher@example.invalid', f'publisher-{index}')
        self.brief = f'{KEYWORDS[index]} migration validates the observation reader and publisher paths.'
        self.peer = KEYWORDS[1 - index]

    def complete(self, **kwargs):
        assert (kwargs['provider'], kwargs['model']) == ('writer', f'writer-{self.index}')
        assert json.loads(kwargs['messages'][-1]['content']) == {
            'evidence': self.brief, 'nodes': ['Operations'], 'related_pages': []}
        self.space.writer_calls.append(self.index)
        findings = {'findings': [{'quote': self.brief, 'node': 'Operations'}]}
        return SimpleNamespace(text=json.dumps(findings), provider='writer', model=f'writer-{self.index}')

    def write(self, evidence):
        return run_observation(
            self.config, self.scope, evidence, self.complete,
            lambda: ObservationPublisher(self.config, self.scope, self.publisher, self.reader[1],
                                         self.space.transport, reserve=self.journal.reserve),
            search=searching(), is_current=lambda: True,
            deadline=self.space.start + 15 + POST_CREATE_RESERVE)

    def rank(self, target, messages, deadline):
        assert self.index == 0 and target == CFG.ranker
        self.space.rank_calls.append(self.index)
        args = json.loads(messages[-1]['content'])
        matching = [p['id'] for p in args['candidates'] if self.peer in p['excerpt']]
        assert len(matching) == 1
        return json.dumps({'selections': matching})

    def cli(self, args, deadline):
        assert self.index == 1
        self.space.cli_calls.append(args)
        if '--version' in args:
            return CommandResult(0, b'1.4.5', b'')
        assert args[args.index('--site') + 1] == TARGET.cloud_id
        assert args[args.index('--profile') + 1] == twg_login_profile(self.scope)
        if 'whoami' in args:
            return CommandResult(0, json.dumps({'data': {'accountId': 'fake-rovo'}}).encode(), b'')
        assert args[args.index('--space') + 1] == TARGET.space_id
        [page_id] = [p['id'] for p in self.space.api.pages.values()
                     if self.peer in p['body']['atlas_doc_format']['value']]
        output = {'items': [{'type': 'page', 'id': page_id,
                             'url': f'{TARGET.site}/wiki/pages/viewpage.action?pageId={page_id}'}],
                  'resultInfo': {'partial': False}}
        return CommandResult(0, json.dumps({'data': output}).encode(), b'')

    def build(self):
        kwargs = ({'rank': self.rank} if self.index == 0
                  else {'twg_run': self.cli, 'twg_find': lambda _: str(self.home / 'twg.exe')})
        return build_search_adapter(self.config, self.home, self.reader,
                                    transport=lambda url, auth, timeout: self.space.transport('GET', url, auth, None,
                                                                                              timeout),
                                    with_evidence=True, twg_profile=twg_login_profile(self.scope), **kwargs)

    def run(self):
        evidence = TurnEvidence(self.scope, self.journal.instance_id(self.space.start + 15), SESSION,
                                'cccccccc-cccc-cccc-cccc-cccccccccccc', self.brief, STAMP)
        self.space.ready.wait()
        own = self.write(evidence)
        self.space.published.wait()
        again = self.write(evidence)
        assert (again.page_id, again.duplicate, own.duplicate) == (own.page_id, True, False)
        query = f'Work brief: Find {self.peer} migration'
        recall = TurnRecall(self.scope, SESSION, self.build, enabled=True, primary=True, site=TARGET.site)
        recall.start(query + ' [private]')
        assert recall.prefetch(query + ' [private]', SESSION).state == RecallState.PRIVACY_SKIP
        recall.start(query)
        result = recall.prefetch(query, SESSION)
        assert result.state == RecallState.HITS, result
        assert result.sources[0].scope == self.scope
        assert result.sources[0].evidence_label == 'evidence-assumed'
        return own, result.sources[0], evidence.instance_id


class TwoGateways(unittest.TestCase):
    def test_cross_recall_and_same_session_replay(self):
        space = Space()
        with TemporaryDirectory(dir=Path.cwd()) as temp, ThreadPoolExecutor(2) as pool:
            paths = [Path(temp) / f'profile-{i}' for i in range(2)]
            for path in paths:
                path.mkdir()
            futures = [pool.submit(Gateway(space, i, path).run) for i, path in enumerate(paths)]
            a, b = [f.result(timeout=20) for f in futures]
        self.assertNotEqual(a[0].scope.profile_home, b[0].scope.profile_home)
        self.assertNotEqual(a[2], b[2])
        self.assertEqual((a[0].page_id, a[0].url), (b[1].page_id, b[1].url))
        self.assertEqual((b[0].page_id, b[0].url), (a[1].page_id, a[1].url))
        self.assertEqual(sorted(space.writer_calls), [0, 0, 1, 1])
        self.assertEqual(space.rank_calls, [0])
        self.assertEqual(len(space.cli_calls), 3)
        self.assertEqual(len(space.api.pages), 2)
        self.assertEqual(sum(method == 'POST' for method, *_ in space.api.calls), 4)
        self.assertTrue(all(method in ('GET', 'POST') for method, *_ in space.api.calls))
        print(f'Two simulated gateways: both directions, verified peer locators, two creates, no overwrite '
              f'({monotonic() - space.start:.3f}s elapsed)')
