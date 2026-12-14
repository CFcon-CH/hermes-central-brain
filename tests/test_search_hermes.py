import sys
import unittest
from types import ModuleType, SimpleNamespace as NS
from time import monotonic
from unittest.mock import Mock, patch

from central_brain.contracts import ModelTarget
from central_brain.search import SearchFailure
from central_brain.search_model import hermes_rank


class HermesRankTests(unittest.TestCase):
    def setUp(self):
        self.target = ModelTarget('openrouter', 'test/model')
        self.complete = Mock(return_value=NS(choices=[NS(finish_reason='stop', message=NS(content='{"selections":[]}'))]))
        # Concrete resolver branches can return an untagged, already routed client.
        self.client = NS(chat=NS(completions=NS(create=self.complete)))
        self.resolve = Mock(return_value=(self.client, self.target.model))
        module = ModuleType('agent.auxiliary_client')
        module.resolve_provider_client = self.resolve
        module._normalize_aux_provider = lambda value: 'custom' if value == 'ollama' else value
        auth = ModuleType('hermes_cli.auth')
        auth.PROVIDER_REGISTRY = {'mock-external': NS(auth_type='external_process')}
        self.addCleanup(patch.stopall)
        patch.dict(sys.modules, {'agent.auxiliary_client': module, 'hermes_cli.auth': auth}).start()

    def test_direct_explicit_client_receives_one_request_without_aux_fallback(self):
        messages = [{'role': 'user', 'content': 'fixture'}]
        self.assertEqual(hermes_rank(self.target, messages, monotonic() + 5), '{"selections":[]}')
        self.resolve.assert_called_once_with(self.target.provider, model=self.target.model)
        self.complete.assert_called_once()
        self.assertEqual(self.complete.call_args.kwargs['model'], self.target.model)
        self.assertEqual(self.complete.call_args.kwargs['messages'], messages)

    def test_ambiguous_or_indirect_provider_is_rejected_before_resolver(self):
        for provider in ('main', 'moa', 'custom', 'ollama', 'mock-external'):
            with self.assertRaisesRegex(SearchFailure, 'ranker_unavailable'):
                hermes_rank(ModelTarget(provider, 'fixture'), [], monotonic() + 5)
        self.resolve.assert_not_called()

    def test_route_or_model_substitution_does_not_receive_query(self):
        self.resolve.return_value = (self.client, 'other-model')
        with self.assertRaisesRegex(SearchFailure, 'ranker_unavailable'):
            hermes_rank(self.target, [], monotonic() + 5)
        self.client._hermes_aux_backend_provider = 'unexpected'
        self.resolve.return_value = (self.client, self.target.model)
        with self.assertRaisesRegex(SearchFailure, 'ranker_unavailable'):
            hermes_rank(self.target, [], monotonic() + 5)
        self.complete.assert_not_called()

    def test_interrupted_or_tool_answer_never_becomes_a_selection(self):
        for reason, tools in [('length', []), ('stop', ['tool'])]:
            self.complete.return_value = NS(choices=[NS(finish_reason=reason, message=NS(
                content='{"selections":[]}', tool_calls=tools))])
            with self.assertRaisesRegex(SearchFailure, 'ranker_invalid_response'):
                hermes_rank(self.target, [], monotonic() + 5)
