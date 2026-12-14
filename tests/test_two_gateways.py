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
from central_brain.observation_publisher import ObservationPublisher
from central_brain.observation_runtime import Journal, run_observation
from central_brain.recall import TurnRecall, twg_login_profile
from central_brain.search import build_search_adapter
from central_brain.search_twg import CommandResult
from test_publisher import FakeConfluence
from test_writer import CFG, TARGET


class TwoGateways(unittest.TestCase):
    def test_cross_recall_and_same_session_replay(self):
        api = FakeConfluence()
        ready, published = Barrier(2, timeout=8), Barrier(2, timeout=8)
        lock = Lock()
        reader_ids = {('reader@example.invalid', f'reader-{i}') for i in (0, 1)}
        publisher_ids = {('publisher@example.invalid', f'publisher-{i}') for i in (0, 1)}
        writer_calls, rank_calls, cli_calls = [], [], []
        keywords = ('Orchid', 'Bamboo')
        session = 'same-session'
        start = monotonic()

        def transport(method, url, auth, payload, timeout):
            with lock:
                parsed = urlsplit(url)
                path = parsed.path.split('/wiki')[-1]
                if path == '/_edge/tenant_info':
                    assert parsed.netloc == 'fixture.atlassian.net' and auth is None
                    return {'cloudId': TARGET.cloud_id}
                assert parsed.netloc == 'api.atlassian.com' and parsed.path.startswith('/ex/confluence/' + TARGET.cloud_id + '/wiki/')
                if auth in publisher_ids:
                    return api(method, url, auth, payload, timeout)
                assert auth in reader_ids and method == 'GET' and payload is None
                query = parse_qs(parsed.query)
                if path == '/rest/api/user/current':
                    return {'accountId': 'reader', 'type': 'known'}
                if path == '/api/v2/spaces/20':
                    return {'id': '20', 'key': 'TEST', 'status': 'current'}
                if path == '/api/v2/spaces/20/pages':
                    return {'results': list(api.pages.values())}
                if path == '/rest/api/search':
                    assert 'space = "TEST"' in query['cql'][0]
                    return {'results': [{'content': {'id': p['id'], 'type': 'page', 'status': 'current'},
                                         'excerpt': p['body']['atlas_doc_format']['value']}
                                        for p in api.pages.values()]}
                return api(method, url, auth, payload, timeout)

        def gateway(index, home):
            cfg = replace(CFG, search_backend=('model', 'twg')[index], writer=ModelTarget('writer', f'writer-{index}'))
            scope = Scope.bind(home, TARGET)
            journal = Journal(home)
            reader = ('reader@example.invalid', f'reader-{index}')
            publisher = ('publisher@example.invalid', f'publisher-{index}')
            brief = f'{keywords[index]} migration validates the observation reader and publisher paths.'
            evidence = TurnEvidence(scope, journal.instance_id(start + 15), session, 'same-turn', brief)

            def complete(**kwargs):
                assert (kwargs['provider'], kwargs['model']) == ('writer', f'writer-{index}')
                assert json.loads(kwargs['messages'][-1]['content']) == {'evidence': brief, 'candidate_page_ids': []}
                writer_calls.append(index)
                return SimpleNamespace(text=json.dumps({'findings': [{'quote': brief}]}), provider='writer', model=f'writer-{index}')

            def write():
                return run_observation(cfg, scope, evidence, complete, lambda: ObservationPublisher(
                    cfg, scope, publisher, reader[1], transport, reserve=journal.reserve),
                    is_current=lambda: True, deadline=start + 15)

            ready.wait()
            own = write()
            published.wait()
            assert write() == own
            peer_keyword = keywords[1-index]
            query = f'Work brief: Find {peer_keyword} migration'

            def rank(target, messages, deadline):
                assert index == 0 and target == CFG.ranker
                rank_calls.append(index)
                args = json.loads(messages[-1]['content'])
                matching = [p['id'] for p in args['candidates'] if peer_keyword in p['excerpt']]
                assert len(matching) == 1
                return json.dumps({'selections': matching})

            def cli(args, deadline):
                assert index == 1
                cli_calls.append(args)
                if '--version' in args:
                    return CommandResult(0, b'1.4.5', b'')
                assert args[args.index('--site')+1] == TARGET.cloud_id
                assert args[args.index('--profile')+1] == twg_login_profile(scope)
                if 'whoami' in args:
                    output = {'accountId': 'fake-rovo'}
                else:
                    assert args[args.index('--space')+1] == TARGET.space_id
                    [page_id] = [p['id'] for p in api.pages.values() if peer_keyword in p['body']['atlas_doc_format']['value']]
                    output = {'items': [{'type': 'page', 'id': page_id,
                                         'url': f'{TARGET.site}/wiki/pages/viewpage.action?pageId={page_id}'}],
                              'resultInfo': {'partial': False}}
                return CommandResult(0, json.dumps({'data': output}).encode(), b'')

            def build():
                kwargs = {'rank': rank} if index == 0 else {'twg_run': cli, 'twg_find': lambda _: str(home / 'twg.exe')}
                def read(url, auth, timeout):
                    return transport('GET', url, auth, None, timeout)
                return build_search_adapter(cfg, home, reader, transport=read, with_evidence=True,
                                            twg_profile=twg_login_profile(scope), **kwargs)

            recall = TurnRecall(scope, session, build, enabled=True, primary=True, site=TARGET.site)
            recall.start(query + ' [private]')
            assert recall.prefetch(query + ' [private]', session).state == RecallState.PRIVACY_SKIP
            recall.start(query)
            result = recall.prefetch(query, session)
            assert result.state == RecallState.HITS, result
            assert result.sources[0].scope == scope
            assert result.sources[0].evidence_label == 'evidence-relayed'
            return own, result.sources[0], evidence.instance_id

        with TemporaryDirectory(dir=Path.cwd()) as temp, ThreadPoolExecutor(2) as pool:
            paths = [Path(temp) / f'profile-{i}' for i in range(2)]
            for path in paths:
                path.mkdir()
            futures = [pool.submit(gateway, i, path) for i, path in enumerate(paths)]
            a, b = [f.result(timeout=20) for f in futures]
        self.assertNotEqual(a[0].scope.profile_home, b[0].scope.profile_home)
        self.assertNotEqual(a[2], b[2])
        self.assertEqual((a[0].page_id, a[0].url), (b[1].page_id, b[1].url))
        self.assertEqual((b[0].page_id, b[0].url), (a[1].page_id, a[1].url))
        self.assertEqual(sorted(writer_calls), [0, 0, 1, 1])
        self.assertEqual(rank_calls, [0])
        self.assertEqual(len(cli_calls), 3)
        self.assertEqual(len(api.pages), 2)
        self.assertEqual(sum(method == 'POST' for method, *_ in api.calls), 4)
        self.assertTrue(all(method in ('GET', 'POST') for method, *_ in api.calls))
        print(f'Two simulated gateways: both directions, verified peer locators, two creates, no overwrite ({monotonic()-start:.3f}s elapsed)')
