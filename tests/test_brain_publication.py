from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5
import json
import sys
import unittest
from unittest.mock import patch

from central_brain import auto_observe as auto, brain_publication as brain, delivery
from central_brain.contracts import FeatureFlags
from central_brain.observation_writer import ObservationError
from central_brain.publisher_v2 import Publisher, managed_content
from central_brain.search import SearchFailure
from test_auto_observe import SUBSTANTIAL, candidate
from test_host_integration import module
import test_publisher_v2 as fixtures


class BrainPublicationTest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture = fixtures.PublisherV2Tests()
        fixture.setUp()
        self.publisher = Publisher(fixture.config, fixture.scope,
                                   fixtures.FakePublisherClient(fixture.dispatch, alias='example'), reserve=lambda *_: True)

    def publish(self, finding, topic):
        # Like the publication tool: the marker belongs to the finding.
        finding = replace(finding, turn_id=str(uuid5(NAMESPACE_URL, finding.observation)))
        return self.publisher.publish_brain(self.fixture.scope, finding, 'a' * 64, monotonic() + 10, topic=topic)

    def test_immutable_observation_deduplicates(self):
        finding = self.fixture.finding
        self.assertFalse(self.publish(finding, None).duplicate)
        self.assertTrue(self.publish(finding, None).duplicate)
        self.assertIn('type-observation', self.fixture.labels)
        self.assertEqual(self.fixture.known['version']['number'], 1)

    def test_wiki_merges_preserving_prior_facts_and_replays(self):
        finding = self.fixture.finding
        wiki = self.publish(finding, 'verification')
        other = replace(finding, observation='Verification uses two independent checks.')
        update = self.publish(other, 'verification')
        self.assertEqual(update.page_id, wiki.page_id)
        self.assertTrue(self.publish(finding, 'verification').duplicate)
        self.assertIn('Wiki finding: ' + finding.observation, managed_content(self.fixture.known))
        self.assertNotIn('type-observation', self.fixture.labels)
        self.assertIn('type-wiki', self.fixture.labels)

    def test_rejects_an_observation_replacement_and_invalid_wiki_title(self):
        finding = self.fixture.finding
        with self.assertRaisesRegex(ObservationError, 'invalid_brain_publication'):
            self.publish(replace(finding, replace_page_id='12'), None)
        with self.assertRaisesRegex(ObservationError, 'invalid_wiki_topic'):
            self.publish(finding, 'Not a slug')

    def test_immutable_collision_and_unmanaged_wiki_never_update(self):
        finding = self.fixture.finding
        self.publish(finding, None)
        with self.assertRaisesRegex(ObservationError, 'title_conflict'):
            self.publish(replace(finding, observation=finding.observation + ' Different support.'), None)
        self.fixture.known['title'] = 'Central Brain wiki: verification'
        with self.assertRaisesRegex(ObservationError, 'not_a_current_managed_topic'):
            self.publish(finding, 'verification')
        self.assertNotIn('UPDATE_PAGE', [op for op, _ in self.fixture.calls])

    def test_wiki_rejects_bad_retained_fact_and_does_not_truncate_full_topic(self):
        finding = self.fixture.finding
        self.publish(finding, 'verification')
        original = self.fixture.known['body']['storage']['value']
        alternative = replace(finding, observation='Verification uses two independent checks.')
        for suffix in ('<p>Wiki finding: The password is now available.</p>',
                       '<p>Wiki finding: Verification has an independent witness.</p>' * 7):
            self.fixture.known['body']['storage']['value'] = original + suffix
            with self.assertRaisesRegex(ObservationError, 'wiki_merge_unavailable'):
                self.publish(alternative, 'verification')
        self.assertNotIn('UPDATE_PAGE', [op for op, _ in self.fixture.calls])


    def test_wiki_refuses_escaped_body_that_would_exceed_readback_limit(self):
        finding = self.fixture.finding
        self.publish(finding, 'verification')
        previous = '<p>Wiki finding: ' + '&quot;' * 260 + ' durable reference material.</p>'
        page = self.fixture.known
        assert page is not None
        page['body']['storage']['value'] += previous * 4
        additional = replace(finding, observation='Update: ' + '"' * 390 + ' durable reference material.')
        with self.assertRaisesRegex(ObservationError, 'wiki_merge_unavailable'):
            self.publish(additional, 'verification')

    def test_ambiguous_digest_match_stops_before_mutation(self):
        dispatch = self.fixture.dispatch

        def ambiguous(name, args, request):
            if 'cb-digest-' in args.get('cql', ''):
                row = dict(self.fixture.known, type='page', space={'id': '1', 'key': 'KB'})
                from confluence_fixture import reply
                return reply({'results': [{'content': row}, {'content': row | {'id': '13'}}],
                              'totalSize': 2, 'size': 2, 'start': 0, '_links': self.fixture.origin})
            return dispatch(name, args, request)

        self.publish(self.fixture.finding, None)
        self.fixture.known['title'] = 'Renamed by a person'  # Only the search still finds it, and names a second page.
        self.publisher.client.dispatch = ambiguous
        with self.assertRaisesRegex(ObservationError, 'ambiguous_fact'):
            self.publish(self.fixture.finding, None)
        self.assertEqual([op for op, _ in self.fixture.calls].count('CREATE_PAGE'), 1)


class BrainCardTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))
        fixture = fixtures.PublisherV2Tests()
        fixture.setUp()
        self.fixture = fixture
        binding = replace(fixture.binding, identity='ATL_broker')
        self.target = replace(fixture.config.target, binding=binding)
        self.config = replace(fixture.config, target=self.target)
        self.client = fixtures.FakePublisherClient(fixture.dispatch, alias='example')
        self.client.identity = lambda: binding
        self.profile = 'brain'
        self.enterContext(patch.dict(sys.modules, {
            'hermes_constants': module('hermes_constants', get_hermes_home=lambda: self.home),
            'hermes_cli.profiles': module('hermes_cli.profiles', current_profile_name=lambda: self.profile, get_profile_dir=lambda name: self.home),
            'hermes_cli.kanban_db': module('hermes_cli.kanban_db', kanban_db_path=lambda: self.home / 'kanban.db'),
        }))
        self.enterContext(patch.dict('os.environ', {'HERMES_KANBAN_TASK': 't_fixture', 'HERMES_KANBAN_RUN_ID': '2',
                                                    'HERMES_KANBAN_CLAIM_LOCK': 'test-claim'}))
        self.current = self.enterContext(patch.object(brain, 'configured', side_effect=lambda: (self.config, 'fixture-generation')))
        self.open = self.enterContext(patch.object(brain, 'profile_client', return_value=self.client))
        self.current_task = self.enterContext(patch.object(auto, 'current_task', side_effect=lambda: self.task))
        self.args = {'index': 0, 'node': fixture.finding.node}
        self.outbox = outbox = auto.Outbox(self.home)
        reply = 'Unmarked private codename Velvet Umbrella.\n' + candidate()
        reason, findings = auto.admit(SUBSTANTIAL, reply)
        self.assertIsNone(reason)
        self.assertTrue(outbox.enqueue('binding', 'session', findings, auto.destination_key(self.target)))
        cards = {}
        outbox.flush('binding', cards.setdefault, 'board')
        key, body = next(iter(cards.items()))
        self.task = SimpleNamespace(id='t_fixture', idempotency_key=key, body=body, assignee='brain', title=auto.TITLE, status='running', created_at=1,
                                    model_override=None, provider_override=None, current_run_id=2, claim_lock='test-claim')

    def when_due(self, args):
        """One call of a later run, when the date of the attempt before has passed."""
        delivery.Ledger(self.home).release(self.task.idempotency_key if self.task else 'none')
        return json.loads(brain.handle(args))

    def test_card_to_observation_to_verified_receipt_never_writes_raw_text(self):
        result = json.loads(brain.handle(self.args))
        self.assertEqual(result, {'result': 'written', 'reason': 'published', 'page_id': '12'})
        self.assertEqual(json.loads(brain.handle(self.args))['reason'], 'already_published')
        self.assertNotIn('Velvet Umbrella', str(self.fixture.known))
        self.assertEqual(self.open.call_args.args, (self.target.binding,))
        self.assertEqual([op for op, _ in self.fixture.calls].count('CREATE_PAGE'), 1)

    def test_card_wiki_write_is_separate_from_observation(self):
        reply = json.loads(brain.handle(self.args | {'topic': 'verification'}))
        self.assertEqual(reply['result'], 'written')
        self.assertIn('type-wiki', self.fixture.labels)

    def test_verified_receipt_survives_activity_failure(self):
        with patch.object(brain.activity, 'write', side_effect=RuntimeError('private activity payload')):
            with self.assertLogs(auto.__name__, 'WARNING') as logs:
                self.assertEqual(json.loads(brain.handle(self.args)),
                                 {'result': 'written', 'reason': 'published', 'page_id': '12'})
            self.assertEqual(logs.records[0].getMessage(), 'publication_activity_failed')
        self.assertEqual(json.loads(brain.handle(self.args))['reason'], 'already_published')
        self.assertEqual([op for op, _ in self.fixture.calls].count('CREATE_PAGE'), 1)

    def test_rejects_wrong_role_provider_binding_selection_and_package(self):
        self.profile = 'default'
        self.assertEqual(self.when_due(self.args)['result'], 'rejected')
        self.profile = 'brain'
        for args in (self.args | {'id': '12'}, self.args | {'index': False}, self.args | {'index': 1},
                     self.args | {'node': []}, self.args | {'node': 'Unknown'}, self.args | {'topic': []},
                     self.args | {'topic': 'private-value'}, self.args | {'topic': 'a' * 65}):
            self.assertEqual(self.when_due(args)['result'], 'failed')
        with patch.object(self, 'config', replace(self.config, target=self.fixture.config.target)):
            self.assertEqual(self.when_due(self.args)['result'], 'failed')
        off = replace(self.config, target=replace(self.target, nodes={}), features=FeatureFlags(), ranker=None, writer=None)
        with patch.object(self, 'config', off):
            self.assertEqual(self.when_due(self.args)['result'], 'failed')
        for attr, value in (('assignee', 'another'), ('title', 'other'), ('status', 'ready'),
                            ('model_override', 'fixture'), ('provider_override', 'fixture'), ('current_run_id', 3),
                            ('claim_lock', 'lost'), ('idempotency_key', None), ('body', 'ordinary text'),
                            ('body', 'x' * 15001), ('body', None)):
            with patch.object(self.task, attr, value):
                self.assertEqual(self.when_due(self.args)['result'], 'failed')
        with patch.object(self, 'task', None):
            self.assertEqual(self.when_due(self.args)['result'], 'failed')
        self.open.assert_not_called()

    def test_invalid_card_data_stops_before_opening_connection(self):
        prefix = self.task.body.split('\n\n', 1)[0] + '\n\n'
        payload = json.loads(self.task.body.removeprefix(prefix))
        for invalid in ('{', 'null', '{}', json.dumps(payload | {'version': True}), json.dumps(payload | {'version': 2}),
                        json.dumps(payload | {'destination': 'wrong'}), json.dumps(payload | {'findings': False}),
                        json.dumps(payload | {'findings': ['text']}), json.dumps(payload | {'findings': [[1]]}),
                        json.dumps(payload | {'findings': [['measured', 'My password is not for sharing.']]})):
            with self.subTest(invalid=invalid[:40]), patch.object(self.task, 'body', prefix + invalid):
                self.assertEqual(json.loads(brain.handle(self.args))['reason'], 'card_changed')
                with self.outbox.transaction() as db:  # The same text in the outbox: a filter that has changed, or a damaged file.
                    db.execute('UPDATE packages SET payload=?', (invalid,))
                self.assertEqual(self.when_due(self.args), {'result': 'failed', 'reason': 'invalid_brain_package'})
                with self.outbox.transaction() as db:
                    db.execute('UPDATE packages SET payload=?', (json.dumps(payload, separators=(',', ':')),))
        self.open.assert_not_called()

    def test_identity_mismatch_holds_later_publication(self):
        self.client.identity = lambda: self.fixture.binding
        for _ in range(2):
            self.assertEqual(self.when_due(self.args)['result'], 'failed')
        self.open.assert_called_once()

    def test_changed_task_cannot_open_a_publication(self):
        changed = SimpleNamespace(**(vars(self.task) | {'body': 'Changed since selection'}))
        with patch.object(auto, 'current_task', side_effect=(self.task, changed)):
            self.assertEqual(json.loads(brain.handle(self.args))['result'], 'failed')
        self.open.assert_not_called()

    def test_incomplete_inventory_cannot_open_a_publication(self):
        for truncated, skipped in ((True, False), (False, True)):
            with self.subTest(truncated=truncated, skipped=skipped), patch.object(
                brain.ConnectorSearch, '_pool', return_value=([], truncated, skipped)
            ):
                # The model and the status get the reason code, never the exception.
                with self.assertRaises(SearchFailure) as failure:
                    _, text = auto.package(self.task)[1][0]
                    brain._publish(self.home, delivery.Ledger(self.home), self.config, 'fixture-generation', self.task, 'd' * 64, text,
                                   self.args['node'], None, lambda: True)
                self.assertEqual(failure.exception.args, ('incomplete_search',))
                self.assertEqual(self.when_due(self.args),
                                 {'result': 'failed', 'reason': 'incomplete_search'})
                self.assertIsNone(self.fixture.known)
