import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError
from unittest.mock import patch

from central_brain.contracts import ConfigV1, Scope, SearchState
from test_search_model import AUTH, TARGET, Fixture, page

FAKE_TWG = str(Path.cwd() / 'fake-install' / 'twg.exe')


def payload(items=(), **info):
    return {'items': list(items), 'resultInfo': {'partial': False, **info}}


def hit(i, *, host='fixture.atlassian.net', **fields):
    return {'type': 'page', 'id': f'ari:cloud:confluence:{TARGET.cloud_id}:page/{i}',
            'url': f'https://{host}/wiki/spaces/BRAIN/pages/{i}/Title', 'title': 'unverified title',
            'snippet': 'unverified snippet', **fields}


class TwgTests(unittest.TestCase):
    def setUp(self):
        self.home = Path('test-profile')
        self.scope = Scope.bind(self.home, TARGET)
        self.calls = []

    def search(self, fixture, data=None, *, version=b'1.4.5\n', whoami=None, path=FAKE_TWG,
               search_exit=0, stderr=b'', query='--app slack; echo not-a-shell', limit=5):
        from central_brain.search import build_search_adapter
        from central_brain.search_twg import CommandResult

        def invoke(argv, deadline):
            self.calls.append(argv)
            self.assertGreater(deadline, monotonic())
            if '--version' in argv:
                return CommandResult(0, version, b'')
            if 'whoami' in argv:
                if isinstance(whoami, CommandResult):
                    return whoami
                return CommandResult(0, b'{"data":{"accountId":"rovo-user"}}' if whoami is None else whoami, b'')
            if isinstance(data, Exception):
                raise data
            raw = data if isinstance(data, bytes) else json.dumps(data).encode()
            return CommandResult(search_exit, raw, stderr)

        def bad_rank(*args):
            self.fail('TWG must not call the model ranker')

        adapter = build_search_adapter(ConfigV1(TARGET, search_backend='twg'), self.home, AUTH,
                                       transport=fixture, rank=bad_rank, twg_run=invoke,
                                       twg_find=lambda _: path)
        return adapter.search(self.scope, query, limit=limit, deadline=monotonic() + 5)

    def test_scoped_argv_and_verified_deduplicated_results(self):
        fixture = Fixture({'/api/v2/pages/3': page(3, 'Verified title'), '/api/v2/pages/4': page(4)})
        result = self.search(fixture, payload([hit(3), hit(3), hit(4)]), limit=1)
        self.assertEqual((result.state, result.hits[0].title), (SearchState.HITS, 'Verified title'))
        self.assertIsNone(result.hits[0].excerpt)
        self.assertTrue(result.truncated)
        self.assertEqual(sum(path == '/api/v2/pages/3' for path, _ in fixture.calls), 1)
        self.assertEqual(self.calls[0], [FAKE_TWG, '--version'])
        self.assertIn('whoami', self.calls[1])
        argv = self.calls[2]
        self.assertEqual(argv[-2:], ['--', '--app slack; echo not-a-shell'])
        for opt, val in [('--site', TARGET.cloud_id), ('--app', 'confluence'), ('--type', 'page'), ('--space', '42'), ('--output', 'json')]:
            self.assertEqual(argv[argv.index(opt) + 1], val)
        self.assertNotIn(AUTH[1], argv)
        self.assertFalse(any(path.endswith('/search') for path, _ in fixture.calls))

    def test_empty_requires_valid_complete_response(self):
        result = self.search(Fixture(), payload())
        self.assertEqual(result.state, SearchState.VERIFIED_EMPTY)
        for bad in (payload(partial=True), payload(skipped=['confluence']), payload(failures=[{'status': 403}]),
                    {'items': []}, b'{oops', b'{"items":[],"items":[],"resultInfo":{"partial":false}}',
                    {'items': [], 'resultInfo': {'partial': False}, 'warnings': ['403 Forbidden']}):
            with self.subTest(bad=bad):
                self.assertEqual(self.search(Fixture(), bad).state, SearchState.UNAVAILABLE)

    def test_install_version_and_separate_login_diagnostics(self):
        from central_brain.search_twg import CommandResult
        for kwargs, reason, calls in [({'path': None}, 'twg_not_installed', 0),
                                      ({'version': b'0.0.1'}, 'twg_unsupported_version', 1),
                                      ({'whoami': CommandResult(1, b'', b'Error: Not logged in. Run twg login.')},
                                       'twg_auth_required', 2),
                                      ({'whoami': b'{"data":{}}'}, 'twg_invalid_response', 2)]:
            with self.subTest(reason=reason):
                self.calls.clear()
                result = self.search(Fixture(), payload(), **kwargs)
                self.assertEqual((result.state, result.reason), (SearchState.UNAVAILABLE, reason))
                self.assertEqual(len(self.calls), calls)

    def test_cli_failures_never_fall_back(self):
        for kwargs, data, reason in [({'search_exit': 1, 'stderr': b'HTTP 403: token junk'}, payload(), 'twg_forbidden'),
                                     ({'search_exit': 1, 'stderr': b'HTTP 429'}, payload(), 'twg_rate_limited'),
                                     ({}, TimeoutError(), 'timeout'),
                                     ({'search_exit': 3}, payload(), 'twg_incomplete')]:
            with self.subTest(reason=reason):
                fixture = Fixture()
                self.assertEqual(self.search(fixture, data, **kwargs).reason, reason)
                self.assertEqual(len(fixture.calls), 3)

    def test_id_collision_with_foreign_site_is_not_hydrated(self):
        fixture = Fixture({'/api/v2/pages/3': page(3)})
        result = self.search(fixture, payload([hit(3, host='evil.atlassian.net')]))
        self.assertEqual(result.state, SearchState.UNAVAILABLE)
        self.assertFalse(any(path == '/api/v2/pages/3' for path, _ in fixture.calls))

    def test_independent_scope_readback_and_403_never_become_empty(self):
        for value in (page(3, space='43'), HTTPError('private url', 403, '', {}, None)):
            result = self.search(Fixture({'/api/v2/pages/3': value}), payload([hit(3)]))
            self.assertEqual(result.state, SearchState.UNAVAILABLE)

    def test_rovo_top_k_limit_is_not_pagination(self):
        items = [hit(i) for i in range(1, 26)]
        fixture = Fixture({f'/api/v2/pages/{i}': page(i) for i in range(1, 26)})
        result = self.search(fixture, payload(items), limit=100)
        self.assertEqual(len(result.hits), 25)
        self.assertTrue(result.truncated)
        self.assertEqual(len(self.calls), 3)

    def test_real_process_caps_combined_output_and_time(self):
        from central_brain.search import SearchFailure
        from central_brain.search_twg import run_command

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            script = Path(folder) / 'fake-cli.py'
            script.write_text('import os, sys\nfrom time import sleep\n'
                              'if sys.argv[1] == "big":\n'
                              '    os.write(2, b"x" * 1000000)\n'
                              'elif sys.argv[1] == "slow":\n'
                              '    sleep(10)\n'
                              'else:\n'
                              '    assert "CENTRAL_BRAIN_READER_TOKEN" not in os.environ\n'
                              '    print(sys.argv[1])\n', encoding='utf-8')
            for arg, budget, reason in [('big', 3, 'twg_output_limit'), ('slow', .25, 'timeout')]:
                starting = monotonic()
                with self.assertRaisesRegex(SearchFailure, '^' + reason + '$'):
                    run_command([sys.executable, str(script), arg], starting + budget)
                self.assertLess(monotonic() - starting, 3)
            with patch.dict(os.environ, {'CENTRAL_BRAIN_READER_TOKEN': 'isolated-value'}):
                result = run_command([sys.executable, str(script), 'literal ; --x'], monotonic() + 3)
            self.assertEqual(result.stdout.strip(), b'literal ; --x')
