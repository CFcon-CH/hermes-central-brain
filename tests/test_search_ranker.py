import unittest
from time import monotonic
from types import SimpleNamespace as NS
from unittest.mock import Mock

from central_brain.contracts import ModelTarget
from central_brain.search import SearchFailure
from central_brain.search_model import RANKER_PURPOSE, gated_rank, no_ranker, ranker_failure


class APITimeoutError(Exception):
    pass


class GatedRankTests(unittest.TestCase):
    def setUp(self):
        self.target = ModelTarget('openrouter', 'test/model')
        self.complete = Mock(return_value=NS(text='{"selections":[]}', provider='openrouter', model='test/model'))

    def test_one_gated_request_names_provider_model_and_purpose(self):
        messages = [{'role': 'user', 'content': 'fixture'}]
        self.assertEqual(gated_rank(self.complete, self.target, messages, monotonic() + 5), '{"selections":[]}')
        self.complete.assert_called_once()
        kwargs = self.complete.call_args.kwargs
        self.assertEqual((kwargs['provider'], kwargs['model'], kwargs['purpose'], kwargs['messages']),
                         ('openrouter', 'test/model', RANKER_PURPOSE, messages))
        self.assertLessEqual(kwargs['timeout'], 15.0)

    def test_substituted_route_never_becomes_a_selection(self):
        for provider, model in (('other', 'test/model'), ('openrouter', 'other'), (None, None)):
            with self.subTest(provider=provider, model=model):
                self.complete.return_value = NS(text='{"selections":[1]}', provider=provider, model=model)
                with self.assertRaisesRegex(SearchFailure, 'ranker_route_mismatch'):
                    gated_rank(self.complete, self.target, [], monotonic() + 5)

    def test_missing_plugin_llm_is_unavailable(self):
        with self.assertRaisesRegex(SearchFailure, 'ranker_unavailable'):
            no_ranker(self.target, [], monotonic() + 5)

    def test_failures_map_to_stable_codes(self):
        for error, code in ((NS(status_code=401), 'ranker_auth_required'), (NS(status_code=403), 'ranker_forbidden'),
                            (NS(status_code=429), 'ranker_rate_limited'), (PermissionError('gate'),
                                                                           'ranker_not_authorized'),
                            (TimeoutError(), 'timeout'), (APITimeoutError(), 'timeout'),
                            (RuntimeError('secret'), 'ranker_unavailable')):
            with self.subTest(code=code):
                self.assertEqual(ranker_failure(error), code)
