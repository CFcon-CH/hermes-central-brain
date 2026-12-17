"""Offline mirror tests: real journal and publisher, synthetic connector and model."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from functools import partial
from io import StringIO
import importlib
import json
from pathlib import Path
import runpy
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from central_brain.contracts import Candidate, Scope, SearchState, TurnEvidence
from central_brain.fact_journal import Claim, FactJournal
from central_brain.memory_mirror import admit_memory_write, brief_digest
from central_brain.mirror_publication import TrackedPublication
from central_brain.observation_runtime import Journal, run_observation
from central_brain.observation_writer import ObservationError
from central_brain.publisher_v2 import Publisher, managed_content, storage
from central_brain.service_account import Credentials, Session, WireError
from central_brain.service_transport import PUBLISH_SCOPES, ServiceConfluence
from central_brain.transport import ConnectionNeedsAttention, ConnectorError, ServiceBinding
from service_fixture import service_fixture
from confluence_fixture import reply, user
from test_observation_runtime import searching
import test_publisher_v2 as publisher_tests
from test_writer import BRIEF, CFG, model

PROVENANCE = {'session_id': 'session', 'write_origin': 'assistant_tool', 'execution_context': 'foreground'}
REVISED = 'The synthetic deployment uses a dedicated runner.'
FILTERED = 'The synthetic password should not be published.'


class CloudFixture:
    def __init__(self):
        self.base = publisher_tests.PublisherV2Tests()
        self.base.setUp()
        binding = ServiceBinding('codex', self.base.binding.account_id, self.base.binding.site, 'fixture-cloud')
        target = replace(self.base.config.target, binding=binding)
        self.config = replace(self.base.config, target=target, writer=CFG.writer)
        self.calls, self.origin = self.base.calls, self.base.origin
        self.pages, self.tags = {}, defaultdict(set)
        self.next_id = '100'
        self.on_create = lambda page_id: None
        self.fail_next = set()
        self.fail_outdated_label = False

    def dispatch(self, name, args, request_id):
        op = name.split('__')[-1]
        if op == 'GET_CURRENT_USER':
            return user(self.config.target.binding.account_id)
        if op == 'GET_SPACE_BY_ID' or op == 'GET_PAGE_BY_ID' and args['id'] == '11':
            return self.base.dispatch(name, args, request_id)
        self.calls.append((op, args))
        fail = op in self.fail_next
        self.fail_next.discard(op)
        page_id = args.get('id')
        if op == 'GET_PAGE_BY_ID':
            return reply(self.pages[page_id])
        if op == 'CQL_SEARCH':
            query = args['cql']
            text = query.rsplit('"', 2)[1]
            if ' AND label = ' in query:
                matches = [page for ident, page in self.pages.items() if text in self.tags[ident]]
            else:
                matches = [page for page in self.pages.values() if page['title'] == text]
            rows = [{'content': page | {'type': 'page', 'space': {'id': '1', 'key': 'KB'}}} for page in matches]
            return reply({'results': rows, 'size': len(rows), 'start': 0, 'totalSize': len(rows), '_links': self.origin})
        if op in ('CREATE_PAGE', 'UPDATE_PAGE'):
            if op == 'CREATE_PAGE':
                page_id = self.next_id
                self.next_id = str(int(page_id) + 1)
                parent = args['parentId']
                body = args['body']
                version = {'number': 1}
            else:
                old = self.pages[page_id]
                parent, body, version = old['parentId'], {'storage': args['body']}, args['version']
                assert version['number'] == old['version']['number'] + 1
            self.pages[page_id] = {'id': page_id, 'spaceId': '1', 'parentId': parent, 'status': 'current',
                                   'title': args['title'], 'body': body, 'version': version, '_links': self.origin}
            if op == 'CREATE_PAGE':
                self.on_create(page_id)
            return '{"error":{"code":"UPSTREAM_ERROR"}}' if fail else reply({'id': page_id})
        if op == 'GET_LABELS_FOR_PAGE':
            return reply({'results': [{'prefix': 'global', 'name': tag} for tag in self.tags[page_id]],
                          '_links': self.origin})
        if op == 'ADD_CONTENT_LABEL':
            if self.fail_outdated_label and any(item['name'].endswith('-outdated') for item in args['labels']):
                self.fail_outdated_label = False
                fail = True
            if fail:
                return '{"error":{"code":"UPSTREAM_ERROR"}}'
            self.tags[page_id].update(item['name'] for item in args['labels'])
            return reply({})
        raise AssertionError(op)

    def mutations(self, operation):
        return [args for name, args in self.calls if name == operation]


class MirrorPublicationTests(unittest.TestCase):
    def setUp(self):
        self.cloud = CloudFixture()
        self.home = self.new_home()
        self.deadline = time.monotonic() + 60
        self.generation = 'fixture-generation'
        self.scopes = PUBLISH_SCOPES

    def new_home(self):
        return Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))

    def lower_id_competitor(self, page_id):
        self.cloud.pages['99'] = self.cloud.pages[page_id] | {'id': '99'}
        self.cloud.tags['99'].update({'cb-digest-' + brief_digest(BRIEF), 'cb-state-1-assumed'})

    def deliver(self, action='add', brief=BRIEF, *, prior=None, home=None, writer=None, search=None, line=False,
                on_privacy_skip=None):
        home = home or self.home
        config = self.cloud.config
        scope = Scope.bind(home, config.target)
        journal = Journal(home)
        current = lambda: not journal.suspended(self.generation)
        event = None if line else admit_memory_write('session', action, brief, PROVENANCE | {'previous_content': prior},
                                                     on_privacy_skip=on_privacy_skip)
        assert line or event is not None
        evidence = TurnEvidence(scope, journal.instance_id(self.deadline), 'session',
                                str(uuid4()) if event is None else event.turn_id,
                                brief if event is None else event.brief, '2026-01-01T00:00:00Z')
        binding = config.target.binding
        assert isinstance(binding, ServiceBinding)
        wire = service_fixture(self.cloud.dispatch, self.scopes, WireError, alias='example', account=binding.account_id)
        session = Session(lambda: Credentials('fixture', 'fixture'), lambda: 0, wire)
        client = ServiceConfluence(binding.identity, binding.account_id, binding.site, session, cloud=binding.cloud_id,
                                   request=wire, is_current=current, suspend=lambda: journal.suspend(self.generation))
        publisher = Publisher(config, scope, client, reserve=journal.reserve)
        tracked = TrackedPublication(publisher, FactJournal(journal, scope), evidence, event, self.deadline)
        if writer is None:
            writer = model({'findings': [{'quote': brief, 'node': 'Operations'}]})
        return run_observation(config, scope, evidence, writer, lambda: publisher, search=search or searching(),
                               is_current=current, deadline=self.deadline, tracked=tracked)

    def test_peer_created_page_uses_revision_author_and_missing_proof_pauses_new_work(self):
        page = self.deliver().page_id
        original = self.cloud.dispatch
        def authored(name, args, key):
            raw = original(name, args, key)
            if name.endswith('UPDATE_PAGE'):
                current = self.cloud.pages[page]
                current['authorId'] = 'peer-account'
                if current['version']['number'] == 3:
                    current['version']['authorId'] = None
            return raw
        with patch.object(self.cloud, 'dispatch', side_effect=authored):
            self.assertEqual(self.deliver('replace', REVISED, prior=BRIEF).page_id, page)
            labels = len(self.cloud.mutations('ADD_CONTENT_LABEL'))
            revised = 'The deployment uses a verified isolated scheduler.'
            with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_author_unverified$'):
                self.deliver('replace', revised, prior=REVISED)
        self.assertEqual(self.cloud.pages[page]['authorId'], 'peer-account')
        self.assertEqual(len(self.cloud.mutations('ADD_CONTENT_LABEL')), labels)
        self.assertTrue(Journal(self.home).suspended(self.generation))
        with self.assertRaisesRegex(ObservationError, 'auto_write_disabled_or_reconfigured'):
            self.deliver()

    def test_unavailable_fresh_readback_latches_hold(self):
        original = self.cloud.dispatch
        def unreadable(name, args, key):
            if name.endswith('GET_PAGE_BY_ID') and args.get('id') == '100':
                return '{"error":{"code":"UPSTREAM_ERROR"}}'
            return original(name, args, key)
        with (patch.object(self.cloud, 'dispatch', side_effect=unreadable),
              self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_author_unverified$')):
            self.deliver()
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)
        self.assertFalse(self.cloud.mutations('ADD_CONTENT_LABEL'))

    def test_first_denied_write_with_omitted_scope_blocks_unrelated_publication(self):
        self.scopes = None
        original = self.cloud.dispatch
        attempted = []

        def deny_create(name, args, key):
            if name.endswith('CREATE_PAGE'):
                attempted.append(True)
                raise WireError(403)
            return original(name, args, key)

        with (patch.object(self.cloud, 'dispatch', side_effect=deny_create),
              self.assertRaisesRegex(ConnectionNeedsAttention, '^service_account_scope_missing:write$')):
            self.deliver()
        self.assertEqual(attempted, [True])
        self.assertFalse(self.cloud.mutations('ADD_CONTENT_LABEL'))
        self.assertTrue(Journal(self.home).suspended(self.generation))
        unrelated = 'The synthetic scheduler has a separate worker.'
        with self.assertRaisesRegex(ObservationError, '^auto_write_disabled_or_reconfigured$'):
            self.deliver(brief=unrelated)
        self.assertFalse(self.cloud.mutations('CREATE_PAGE'))
        self.generation = uuid4().hex
        self.assertFalse(self.deliver(brief=unrelated).duplicate)

    def test_unproven_publication_persists_hold_without_repeating_mutations(self):
        kinds = {'create': 'CREATE_PAGE', 'update': 'UPDATE_PAGE', 'label': 'ADD_CONTENT_LABEL',
                 'withdraw': 'UPDATE_PAGE', 'mirror-replace': 'UPDATE_PAGE'}
        faults = ('wire', 'tenant', 'account', '401', '403', 'revision', 'author', 'unexpected')
        for kind, operation in kinds.items():
            for fault in faults + (('labels',) if kind == 'label' else ()):
                with self.subTest(kind=kind, fault=fault):
                    self._assert_mutation_holds(kind, operation, fault)

    def _assert_mutation_holds(self, kind, operation, fault):
        self.cloud, self.home, self.generation = CloudFixture(), self.new_home(), uuid4().hex
        run = self._prepare_mutation(kind)
        original = self.cloud.dispatch
        attempts = []
        proof_faults = []
        proof_read = 'GET_LABELS_FOR_PAGE' if kind == 'label' and fault not in ('revision', 'author') else 'GET_PAGE_BY_ID'

        def dispatch(name, args, key):
            result = original(name, args, key)
            if name.endswith(operation):
                attempts.append(name)
                if fault == 'wire':
                    raise WireError(500)
                if fault == 'tenant':
                    return reply({'cloudId': 'different-fixture-cloud'})
            elif attempts and not proof_faults:
                if fault == 'account' and name.endswith('GET_CURRENT_USER'):
                    proof_faults.append(fault)
                    return user('different-fixture-account')
                if name.endswith(proof_read) and fault != 'account':
                    proof_faults.append(fault)
                    if fault in ('401', '403'):
                        raise WireError(int(fault))
                    if fault == 'unexpected':
                        raise RuntimeError('Synthetic private detail')
                    if fault == 'labels':
                        return reply({'results': [], '_links': self.cloud.origin})
                    return self._alter_proof(kind, fault, args['id'])
            return result

        def mutations():
            return [name for name, _ in self.cloud.calls if name in {'CREATE_PAGE', 'UPDATE_PAGE', 'ADD_CONTENT_LABEL'}]

        before = mutations()
        author_or_revision = 'publication_readback_mismatch' if kind == 'label' else 'publication_author_unverified'
        reason = {'tenant': 'connection_binding_mismatch', 'account': 'connection_binding_mismatch',
                  '401': 'connection_needs_attention', '403': 'connection_needs_attention',
                  'revision': author_or_revision, 'author': author_or_revision,
                  'labels': 'publication_labels_unconfirmed'}.get(fault, 'publication_reconciliation_required')
        with (patch.object(self.cloud, 'dispatch', side_effect=dispatch),
              self.assertRaisesRegex(ConnectionNeedsAttention, f'^{reason}$')):
            run()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(mutations(), [*before, operation])
        journal = Journal(self.home)
        self.assertTrue(journal.suspended(self.generation))
        unrelated = 'The synthetic scheduler has a separate worker.'
        with self.assertRaisesRegex(ObservationError, '^auto_write_disabled_or_reconfigured$'):
            self.deliver(brief=unrelated)
        self.assertEqual(mutations(), [*before, operation])

        self.generation = uuid4().hex  # A fresh CHECK/APPLY; never implicitly clear the old generation.
        outcome = run()
        self.assertTrue(outcome.duplicate)
        self.assertEqual(mutations().count(operation), before.count(operation) + 1)
        self.assertFalse(self.deliver(brief=unrelated).duplicate)

    def _prepare_mutation(self, kind):
        if kind == 'create':
            return self.deliver
        page_id = self.deliver().page_id
        if kind == 'withdraw':
            return partial(self.deliver, 'remove', '', prior=BRIEF)
        if kind == 'mirror-replace':
            return partial(self.deliver, 'replace', REVISED, prior=BRIEF)
        label = 'cb-digest-' + brief_digest(BRIEF)
        self.cloud.tags[page_id].remove(label)
        if kind == 'update':
            page = self.cloud.pages[page_id]
            body = managed_content(page)
            page['body'] = {'storage': storage((*body[:2], 'Evidence state: confirmed', *body[3:]))}
            self.cloud.tags[page_id].remove('cb-state-1-assumed')
            self.cloud.tags[page_id].add('cb-state-1-confirmed')
        self.home = self.new_home()
        return self.deliver

    def _alter_proof(self, kind, fault, page_id):
        page = self.cloud.pages[page_id]
        if fault == 'revision':
            return reply(page | {'version': {'number': page['version']['number'] + 1}})
        if kind == 'create':
            return reply(page | {'authorId': 'different-fixture-account'})
        return reply(page | {'version': page['version'] | {'authorId': 'different-fixture-account'}})

    def test_label_only_dispatch_requires_a_positive_integer_revision(self):
        api = self.cloud.base
        api.publish()
        page = api.known
        assert page is not None
        label = 'type-observation'
        journal = Journal(self.home)
        scope = Scope.bind(self.home, self.cloud.config.target)
        binding = self.cloud.config.target.binding
        assert isinstance(binding, ServiceBinding)
        page['version']['authorId'] = 'peer-account'  # Label-only writes need not prove body authorship.

        def publish(dispatch):
            wire = service_fixture(dispatch, PUBLISH_SCOPES, WireError, alias='example')
            session = Session(lambda: Credentials('fixture', 'fixture'), lambda: 0, wire)
            client = ServiceConfluence(binding.identity, binding.account_id, binding.site, session,
                                       cloud=binding.cloud_id, request=wire,
                                       is_current=lambda: not journal.suspended(self.generation),
                                       suspend=lambda: journal.suspend(self.generation))
            publisher = Publisher(self.cloud.config, scope, client, reserve=journal.reserve)
            return publisher.publish(scope, api.finding, idempotency_key='b' * 64, deadline=self.deadline)

        for version in ({}, *({'number': value} for value in (None, 0, -1, '1', 1.0, True))):
            for after_dispatch in (False, True):
                with self.subTest(version=version, after_dispatch=after_dispatch):
                    self.generation = uuid4().hex
                    api.calls.clear()
                    api.labels.discard(label)

                    def dispatch(name, args, key):
                        result = api.dispatch(name, args, key)
                        if name.endswith('GET_PAGE_BY_ID') and args['id'] == page['id']:
                            sent = any(op == 'ADD_CONTENT_LABEL' for op, _ in api.calls)
                            if sent == after_dispatch:
                                return reply(page | {'version': {'authorId': 'peer-account'} | version})
                        return result

                    error = ConnectionNeedsAttention if after_dispatch else ObservationError
                    with self.assertRaises(error):
                        publish(dispatch)
                    self.assertEqual(Journal(self.home).suspended(self.generation), after_dispatch)
                    mutations = [op for op, _ in api.calls if op in {'ADD_CONTENT_LABEL', 'UPDATE_PAGE', 'CREATE_PAGE'}]
                    self.assertEqual(mutations, ['ADD_CONTENT_LABEL'] if after_dispatch else [])
        self.generation = uuid4().hex
        api.calls.clear()
        api.labels.remove(label)
        self.assertTrue(publish(api.dispatch).duplicate)
        self.assertEqual([op for op, _ in api.calls].count('ADD_CONTENT_LABEL'), 1)
        self.assertIn(label, api.labels)

    def test_reconfirmation_replay_checks_the_event_revision_author(self):
        self.cloud.base.publish()
        self.cloud.base.publish(replace(self.cloud.base.finding, outdated=True))
        self._check_directive_replay(replace(self.cloud.base.finding, reconfirmed=True), 'cb-state-3-confirmed')

    def test_terminal_withdrawal_replay_checks_the_event_revision_author(self):
        self.cloud.base.publish()
        self._check_directive_replay(replace(self.cloud.base.finding, outdated=True), 'cb-state-2-outdated')

    def _check_directive_replay(self, finding, expected_label):
        api = self.cloud.base
        binding = self.cloud.config.target.binding
        assert isinstance(binding, ServiceBinding)
        journal = Journal(self.home)
        original = api.dispatch

        def authored(name, args, key):
            raw = original(name, args, key)
            if name.endswith('UPDATE_PAGE'):
                assert api.known is not None
                api.known['version']['authorId'] = 'peer-account'
            return raw

        def publish(generation, directive=finding, event='b' * 64):
            wire = service_fixture(authored, PUBLISH_SCOPES, WireError, alias='example')
            session = Session(lambda: Credentials('fixture', 'fixture'), lambda: 0, wire)
            client = ServiceConfluence(binding.identity, binding.account_id, binding.site, session,
                                       cloud=binding.cloud_id, request=wire,
                                       is_current=lambda: not journal.suspended(generation),
                                       suspend=lambda: journal.suspend(generation))
            scope = Scope.bind(self.home, self.cloud.config.target)
            publisher = Publisher(self.cloud.config, scope, client, reserve=journal.reserve)
            return publisher.publish(scope, directive, idempotency_key=event, deadline=self.deadline)

        api.calls.clear()
        for author, generation in (('peer-account', 'initial'), ('peer-account', 'wrong'), (None, 'missing')):
            with self.subTest(generation=generation):
                assert api.known is not None
                api.known['version']['authorId'] = author
                with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_author_unverified$'):
                    publish(generation)
                self.assertTrue(Journal(self.home).suspended(generation))
                self.assertNotIn(expected_label, api.labels)
        assert api.known is not None
        api.known['version']['authorId'] = binding.account_id
        revision = api.known['version']
        for number, generation in ((revision['number'] + 1, 'wrong-revision'), (None, 'missing-revision')):
            api.known['version'] = revision | {'number': number}
            with self.subTest(generation=generation):
                with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_author_unverified$'):
                    publish(generation)
                self.assertTrue(Journal(self.home).suspended(generation))
                self.assertNotIn(expected_label, api.labels)
        api.known['version'] = revision
        if finding.outdated:
            body = api.known['body']['storage']
            content = managed_content(api.known)
            assert content is not None
            legacy_body = storage((*content[:6], *content[7:]))
            api.known['body']['storage'] = legacy_body
            with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_author_unverified$'):
                publish('missing-event-proof')
            self.assertTrue(Journal(self.home).suspended('missing-event-proof'))
            api.known['body']['storage'] = body
        self.assertNotIn('ADD_CONTENT_LABEL', {op for op, _ in api.calls})
        self.assertTrue(publish('matching').duplicate)
        self.assertIn(expected_label, api.labels)
        self.assertFalse(journal.suspended('matching'))
        if finding.outdated:
            api.known['version']['authorId'] = 'peer-account'
            unrelated = replace(finding, turn_id=str(uuid4()))
            self.assertTrue(publish('no-body-write', unrelated, 'c' * 64).duplicate)
            self.assertFalse(journal.suspended('no-body-write'))
            api.known['body']['storage'] = legacy_body
            self.assertTrue(publish('legacy-no-body-write', unrelated, 'd' * 64).duplicate)
            self.assertFalse(journal.suspended('legacy-no-body-write'))
        self.assertEqual(sum(op == 'UPDATE_PAGE' for op, _ in api.calls), 1)

    def test_pending_label_only_duplicate_is_bound_to_the_original_service(self):
        page = self.deliver().page_id
        self.cloud.tags[page].remove('cb-digest-' + brief_digest(BRIEF))
        self.cloud.pages[page]['authorId'] = 'peer-account'
        self.cloud.pages[page]['version']['authorId'] = 'peer-account'
        self.cloud.fail_next.add('ADD_CONTENT_LABEL')
        second = self.new_home()
        with self.assertRaises(ConnectorError):
            self.deliver(home=second)
        original, generation = self.cloud.config, self.generation
        assert isinstance(original.target.binding, ServiceBinding)
        binding = replace(original.target.binding, identity='claude')
        self.generation = 'new-checked-generation'
        before = self.cloud.mutations('ADD_CONTENT_LABEL')
        for changed in (binding, replace(original.target.binding, account_id='peer-account')):
            with self.subTest(identity=changed.identity):
                self.cloud.config = replace(original, target=replace(original.target, binding=changed))
                with self.assertRaisesRegex(ObservationError, '^publication_claim_binding_mismatch$'):
                    self.deliver(home=second)
        self.assertEqual(self.cloud.mutations('ADD_CONTENT_LABEL'), before)
        self.assertNotIn('cb-digest-' + brief_digest(BRIEF), self.cloud.tags[page])

        # An explicit fresh generation of the original binding can resume its own claim.
        self.cloud.config = original
        self.generation = generation + '-renewed'
        self.assertTrue(self.deliver(home=second).duplicate)
        self.cloud.config = replace(original, target=replace(original.target, binding=binding))
        self.assertTrue(self.deliver(home=second).duplicate)  # A finished claim is not unfinished work.
        self.assertEqual(len(self.cloud.mutations('ADD_CONTENT_LABEL')), len(before) + 1)
        self.assertFalse(self.cloud.mutations('UPDATE_PAGE'))

    def test_legacy_journal_retains_finished_claims_but_does_not_adopt_unbound_pending_work(self):
        self.deliver()
        self.cloud.fail_next.add('ADD_CONTENT_LABEL')
        with self.assertRaises(ConnectorError):
            self.deliver(brief=REVISED)
        journal = Journal(self.home)
        with closing(sqlite3.connect(journal.path)) as db, db:
            db.execute('ALTER TABLE fact_claim DROP COLUMN binding_digest')
        self.generation = uuid4().hex
        self.assertTrue(self.deliver().duplicate)
        with self.assertRaisesRegex(ObservationError, '^publication_claim_binding_mismatch$'):
            self.deliver(brief=REVISED)
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 2)
        self.assertEqual(len(self.cloud.mutations('ADD_CONTENT_LABEL')), 2)

    def test_missing_revision_object_fails_authorship_before_label_repair(self):
        page = self.deliver().page_id
        original = self.cloud.dispatch
        def malformed(name, args, key):
            raw = original(name, args, key)
            if name.endswith('GET_PAGE_BY_ID') and args.get('id') == page and self.cloud.pages[page]['version']['number'] == 2:
                # Bypass the shared fixture's normal hydrated author defaults.
                return reply(self.cloud.pages[page] | {'version': {'authorId': self.cloud.config.target.binding.account_id}})
            return raw
        with (patch.object(self.cloud, 'dispatch', side_effect=malformed),
              self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_author_unverified$')):
            self.deliver('replace', REVISED, prior=BRIEF)
        self.assertTrue(Journal(self.home).suspended(self.generation))

    def test_legacy_pending_body_without_placement_proof_is_never_replayed(self):
        self.deliver()
        self.cloud.fail_next.add('ADD_CONTENT_LABEL')
        retry = partial(self.deliver, 'replace', REVISED, prior=BRIEF)
        with self.assertRaises(ConnectorError):
            retry()
        with closing(sqlite3.connect(Journal(self.home).path)) as db, db:
            db.execute('ALTER TABLE fact_claim DROP COLUMN placement_digest')
        self.generation = uuid4().hex
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_reconciliation_required$'):
            retry()
        self.assertEqual(len(self.cloud.mutations('UPDATE_PAGE')), 1)
        self.assertNotIn('cb-digest-' + brief_digest(REVISED), self.cloud.tags['100'])

    def test_fresh_and_replayed_receipts_share_the_publisher_receipt_contract(self):
        fresh = self.deliver()
        replayed = self.deliver()
        scope = Scope.bind(self.home, self.cloud.config.target)
        publisher = Publisher(self.cloud.config, scope, None, reserve=None)
        self.assertEqual(fresh, publisher.receipt(fresh.page_id, fresh.idempotency_key, False))
        self.assertEqual(replayed, publisher.receipt(fresh.page_id, fresh.idempotency_key, True))
        self.assertEqual(fresh.url, f'{scope.site_id}/wiki/pages/viewpage.action?pageId={fresh.page_id}')

    def test_reuses_digest_across_capture_paths_and_independent_hubs(self):
        page_id = self.deliver(line=True).page_id
        writer = Mock(side_effect=AssertionError('Replay must not call the writer'))
        self.assertTrue(self.deliver(writer=writer).duplicate)
        writer.assert_not_called()
        self.assertEqual(self.deliver(home=self.new_home()).page_id, page_id)
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)
        self.assertIn('cb-digest-' + brief_digest(BRIEF), self.cloud.tags[page_id])

    def test_second_cql_keeps_numeric_smallest_and_marks_loser_outdated(self):
        self.cloud.on_create = self.lower_id_competitor
        receipt = self.deliver()
        self.assertEqual(receipt.page_id, '99')
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)
        self.assertEqual(managed_content(self.cloud.pages['100'])[2], 'Evidence state: outdated')
        self.assertIn('cb-state-2-outdated', self.cloud.tags['100'])
        self.assertEqual(self.deliver(home=self.new_home()).page_id, '99')
        self.assertEqual(len(self.cloud.mutations('UPDATE_PAGE')), 1)

    def test_remove_withdraws_only_the_winner_after_two_hub_deduplication(self):
        self.assert_deduplicated_withdrawal('remove', '')

    def test_filtered_replace_withdraws_only_the_winner_after_two_hub_deduplication(self):
        self.assert_deduplicated_withdrawal('replace', FILTERED)
        self.assertNotIn(FILTERED, str(self.cloud.calls))

    def assert_deduplicated_withdrawal(self, action, brief):
        self.cloud.on_create = self.lower_id_competitor
        winner = self.deliver().page_id
        self.assertEqual(winner, '99')
        self.assertEqual(self.deliver(home=self.new_home()).page_id, winner)
        loser = self.cloud.pages['100']
        writer = Mock(side_effect=AssertionError('Withdrawal must not call the writer'))
        self.assertEqual(self.deliver(action, brief, prior=BRIEF, writer=writer).page_id, winner)
        writer.assert_not_called()
        self.assertEqual(managed_content(self.cloud.pages[winner])[2], 'Evidence state: outdated')
        self.assertIn('cb-state-2-outdated', self.cloud.tags[winner])
        self.assertEqual(self.cloud.pages['100'], loser)
        self.assertEqual([args['id'] for args in self.cloud.mutations('UPDATE_PAGE')], ['100', winner])
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)

    def test_bound_mutations_reject_active_or_unproven_prior_digest_competitors(self):
        for action, incoming in (('remove', ''), ('replace', FILTERED), ('replace', REVISED)):
            self.cloud = CloudFixture()
            home = self.new_home()
            original = self.deliver(home=home).page_id
            self.lower_id_competitor(original)
            body = managed_content(self.cloud.pages['99'])
            for competing_body in (body, (*body[:2], 'Evidence state: outdated', *body[3:]), ('Unmanaged fixture',)):
                with self.subTest(state=competing_body[2:3], action=action, incoming=incoming):
                    self.cloud.pages['99']['body'] = {'storage': storage(competing_body)}
                    with self.assertRaisesRegex(ObservationError, 'ambiguous_fact'):
                        self.deliver(action, incoming, prior=BRIEF, home=home)
                    self.assertEqual(self.cloud.mutations('UPDATE_PAGE'), [])

    def test_shared_adoption_ignores_a_lower_withdrawn_id(self):
        self.deliver()
        self.lower_id_competitor('100')
        body = managed_content(self.cloud.pages['99'])
        self.cloud.pages['99']['body'] = {'storage': storage((*body[:2], 'Evidence state: outdated', *body[3:]))}
        self.cloud.tags['99'].add('cb-state-2-outdated')
        self.assertEqual(self.deliver(home=self.new_home()).page_id, '100')
        self.assertEqual(self.cloud.mutations('UPDATE_PAGE'), [])

    def test_lost_duplicate_label_repairs_without_second_body_write(self):
        self.cloud.on_create = self.lower_id_competitor
        self.cloud.fail_outdated_label = True
        with self.assertRaises(ConnectorError):
            self.deliver()
        self.assertNotIn('cb-state-2-outdated', self.cloud.tags['100'])
        self.generation = uuid4().hex
        page_id = self.cloud.mutations('UPDATE_PAGE')[0]['id']
        page = self.cloud.pages[page_id]
        body = managed_content(page)
        assert body is not None
        self.cloud.pages[page_id] = page | {'body': {'storage': storage(
            (*body[:4], 'Source: unrelated fixture', *body[5:]))}}
        with self.assertRaisesRegex(ObservationError, '^publication_labels_unconfirmed$'):
            self.deliver()
        self.assertFalse(Journal(self.home).suspended(self.generation))
        self.cloud.pages[page_id] = page | {'body': {'storage': storage((*body[:6], *body[7:]))}}
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_author_unverified$'):
            self.deliver()
        self.assertTrue(Journal(self.home).suspended(self.generation))
        self.cloud.pages[page_id] = page
        self.generation = str(uuid4())
        self._assert_pending_revision_hold(page_id, self.deliver, 'cb-state-2-outdated')
        original = self.cloud.dispatch
        reads = 0

        def changed_readback(name, args, key):
            nonlocal reads
            result = original(name, args, key)
            if name.endswith('GET_PAGE_BY_ID') and args['id'] == page_id:
                reads += 1
                if reads == 2:
                    return reply(page | {'body': {'storage': storage((*body[:4], 'Source: unrelated fixture', *body[5:]))}})
            return result

        attempts = self.cloud.mutations('ADD_CONTENT_LABEL')
        with (patch.object(self.cloud, 'dispatch', side_effect=changed_readback),
              self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_reconciliation_required$')):
            self.deliver()
        self.assertTrue(Journal(self.home).suspended(self.generation))
        self.assertEqual(self.cloud.mutations('ADD_CONTENT_LABEL'), attempts)
        self.generation = uuid4().hex
        self.assertEqual(self.deliver().page_id, '99')
        self.assertIn('cb-state-2-outdated', self.cloud.tags['100'])
        self.assertEqual(len(self.cloud.mutations('UPDATE_PAGE')), 1)

    def test_uncertain_create_is_verified_and_not_repeated(self):
        self.cloud.fail_next.add('CREATE_PAGE')
        with self.assertRaises(ConnectorError):
            self.deliver()
        unrelated = self.cloud.pages['100'] | {'id': '101', 'body': {'storage': storage(['Unmanaged fixture'])}}
        self.cloud.pages['101'] = unrelated
        page_id = next(iter(self.cloud.pages))
        self._assert_pending_revision_hold(page_id, self.deliver, 'cb-digest-' + brief_digest(BRIEF))
        receipt = self.deliver()
        self.assertEqual(receipt.page_id, '100')
        self.assertTrue(receipt.duplicate)
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)
        self.assertIn('cb-digest-' + brief_digest(BRIEF), self.cloud.tags['100'])

    def test_committed_create_without_locator_persists_hold_and_retains_claim(self):
        original = self.cloud.dispatch

        def no_locator(name, args, key):
            raw = original(name, args, key)
            return reply({}) if name.endswith('CREATE_PAGE') else raw

        with (patch.object(self.cloud, 'dispatch', side_effect=no_locator),
              self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_author_unverified$')):
            self.deliver()

        journal = Journal(self.home)
        store = FactJournal(journal, Scope.bind(self.home, self.cloud.config.target))
        self.assertTrue(journal.suspended(self.generation))
        claim = store.lookup(brief_digest(BRIEF), self.deadline)
        assert claim is not None
        self.assertEqual((claim.state, claim.page_id), ('creating', None))
        self.assertFalse(self.cloud.mutations('ADD_CONTENT_LABEL'))
        with self.assertRaisesRegex(ObservationError, '^auto_write_disabled_or_reconfigured$'):
            self.deliver(brief=REVISED)
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)

        self.generation = 'freshly-checked-and-applied'
        receipt = self.deliver()
        self.assertTrue(receipt.duplicate)
        self.assertIn(receipt.page_id, self.cloud.pages)
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)
        self.assertIn('cb-digest-' + brief_digest(BRIEF), self.cloud.tags[receipt.page_id])
        self.assertFalse(self.deliver(brief=REVISED).duplicate)

    def test_missing_pending_page_is_not_recreated(self):
        self.cloud.fail_next.add('CREATE_PAGE')
        with self.assertRaises(ConnectorError):
            self.deliver()
        self.cloud.pages.clear()
        self.generation = uuid4().hex
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_reconciliation_required$'):
            self.deliver()
        self.assertTrue(Journal(self.home).suspended(self.generation))
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)

    def test_replace_publishes_when_previous_entry_contains_a_long_identifier(self):
        prior = 'The fixture uses memory.central_brain_mirror_opt_in.'
        page = self.deliver(brief=prior).page_id

        published = self.deliver('replace', REVISED, prior=prior)

        self.assertEqual(published.page_id, page)
        self.assertIn(REVISED, self.cloud.pages[page]['body']['storage']['value'])

    def test_bound_replacement_updates_existing_page_and_transfers_binding(self):
        page = self.deliver().page_id
        prior = BRIEF
        self.assertEqual(self.deliver('replace', REVISED, prior=prior).page_id, page)
        self.assertEqual(self.cloud.pages[page]['version']['number'], 2)
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)
        self.assertEqual([args['id'] for args in self.cloud.mutations('UPDATE_PAGE')], [page])
        journal = FactJournal(Journal(self.home), Scope.bind(self.home, self.cloud.config.target))
        self.assertEqual(journal.lookup(brief_digest(prior), self.deadline).state, 'superseded')
        self.assertEqual(journal.lookup(brief_digest(REVISED), self.deadline).page_id, page)

    def test_unbound_replace_publishes_only_the_new_brief_as_an_add(self):
        for prior in (FILTERED, 'The fixture uses memory.central_brain_mirror_opt_in.'):
            with self.subTest(prior=prior):
                self.cloud = CloudFixture()
                self.home = self.new_home()
                writer = model({'findings': [{'quote': REVISED, 'node': 'Operations'}]})
                receipt = self.deliver('replace', REVISED, prior=prior, writer=writer)
                payload = json.loads(writer.call_args.kwargs['messages'][1]['content'])
                self.assertEqual(payload['evidence'], REVISED)
                self.assertEqual(payload['related_pages'], [])
                self.assertNotIn(prior, str(payload))
                self.assertNotIn(prior, str(self.cloud.calls))
                self.assertEqual(managed_content(self.cloud.pages[receipt.page_id])[1], 'Finding: ' + REVISED)
                self.assertTrue(self.deliver('replace', REVISED, prior=prior).duplicate)
                self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)
                self.assertFalse(self.cloud.mutations('UPDATE_PAGE'))

    def test_filtered_replace_without_binding_skips_without_withdrawal(self):
        skip = Mock()
        writer = Mock(side_effect=AssertionError('A skipped replacement must not call the writer'))
        self.assertIsNone(self.deliver('replace', FILTERED, prior=BRIEF, writer=writer, on_privacy_skip=skip))
        skip.assert_called_once_with()
        writer.assert_not_called()
        self.assertEqual([op for op, _ in self.cloud.calls], ['GET_SPACE_BY_ID'])

    def test_remove_without_binding_still_fails_closed(self):
        with self.assertRaisesRegex(ObservationError, '^memory_binding_missing$'):
            self.deliver('remove', '', prior=BRIEF)
        self.assertEqual([op for op, _ in self.cloud.calls], ['GET_SPACE_BY_ID'])

    def test_privacy_rejected_replacement_only_withdraws_the_bound_fact(self):
        self.deliver()
        writer = Mock(side_effect=AssertionError('Withdrawal must not call the writer'))
        self.deliver('replace', FILTERED, prior=BRIEF, writer=writer)
        writer.assert_not_called()
        self.assertEqual(managed_content(self.cloud.pages['100'])[2], 'Evidence state: outdated')
        self.assertNotIn(FILTERED, str(self.cloud.calls))
        self.assertIsNone(self.deliver())
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)

    def test_pending_withdrawal_repairs_only_matching_revision(self):
        page_id = self.deliver().page_id
        retry = partial(self.deliver, 'remove', '', prior=BRIEF)
        self.cloud.fail_next.add('ADD_CONTENT_LABEL')
        with self.assertRaises(ConnectorError):
            retry()
        self._assert_pending_revision_hold(page_id, retry, 'cb-state-2-outdated')
        self.assertTrue(retry().duplicate)
        self.assertEqual(len(self.cloud.mutations('UPDATE_PAGE')), 1)
        self.assertIn('cb-state-2-outdated', self.cloud.tags[page_id])
        self.assertNotIn('cb-state-3-outdated', self.cloud.tags[page_id])

    def _assert_pending_revision_hold(self, page_id, retry, label):
        page = self.cloud.pages[page_id]
        labels = self.cloud.mutations('ADD_CONTENT_LABEL')
        journal = Journal(self.home)
        if journal.suspended(self.generation):
            self.generation = uuid4().hex
        for number in (page['version']['number'] + 1, None):
            with self.subTest(number=number):
                self.cloud.pages[page_id] = page | {'version': {'number': number}}
                with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_author_unverified$'):
                    retry()
                self.assertTrue(journal.suspended(self.generation))
                self.assertNotIn(label, self.cloud.tags[page_id])
                with self.assertRaisesRegex(ObservationError, '^auto_write_disabled_or_reconfigured$'):
                    self.deliver(brief='The unrelated fixture uses a spare scheduler.')
                self.assertEqual(self.cloud.mutations('ADD_CONTENT_LABEL'), labels)
                self.generation = str(uuid4())  # Simulate a fresh CHECK/APPLY.
        self.cloud.pages[page_id] = page
        self.assertFalse(journal.suspended(self.generation))

    def test_operator_can_clear_a_failed_replace_without_replaying_its_body(self):
        for landed in (False, True):
            with self.subTest(landed=landed):
                self.cloud, self.home, self.generation = CloudFixture(), self.new_home(), uuid4().hex
                page_id = self.deliver().page_id
                retry = partial(self.deliver, 'replace', REVISED, prior=BRIEF)
                dispatch = self.cloud.dispatch

                def fail(name, args, request_id):
                    if name.endswith('UPDATE_PAGE') and not landed:
                        raise WireError(500)
                    return dispatch(name, args, request_id)

                if landed:
                    self.cloud.fail_next.add('ADD_CONTENT_LABEL')
                with patch.object(self.cloud, 'dispatch', side_effect=fail), self.assertRaises(ConnectorError):
                    retry()
                if landed:
                    self.cloud.pages[page_id]['version']['number'] += 1  # An independent editor advanced it.
                before = self.cloud.mutations('UPDATE_PAGE')
                journal = Journal(self.home)
                scope = Scope.bind(self.home, self.cloud.config.target)
                facts = FactJournal(journal, scope)
                digest = brief_digest(REVISED)
                cmd = ['--profile', str(self.home), '--site', scope.site_id, '--space', scope.space_id, digest]
                event = json.loads(self.repair_command(cmd))['event']
                self.repair_command([*cmd, '--clear-event', str(uuid4())], error='publication_claim_not_clearable')
                self.assertEqual(facts.lookup(digest, self.deadline).event, event)
                self.assertIn('Claim abandoned', self.repair_command([*cmd, '--clear-event', event]))
                self.assertIsNone(facts.lookup(digest, self.deadline))
                self.assertIsNone(facts.lookup(brief_digest(BRIEF), self.deadline))
                self.assertTrue(journal.suspended(self.generation))
                self.generation = uuid4().hex  # Checked setup remains a separate operation.
                with patch.object(self.cloud, 'dispatch', wraps=self.cloud.dispatch) as wire:
                    self.assertIsNone(retry())
                    self.assertFalse(any(call.args[0].endswith(('UPDATE_PAGE', 'CREATE_PAGE', 'ADD_CONTENT_LABEL'))
                                         for call in wire.call_args_list))
                self.assertEqual(self.cloud.mutations('UPDATE_PAGE'), before)

    def repair_command(self, args, *, error=None):
        with patch('sys.argv', ['claim_repair', *args]), redirect_stdout(StringIO()) as stdout:
            if error is None:
                runpy.run_module('central_brain.claim_repair', run_name='__main__')
            else:
                with redirect_stderr(StringIO()) as stderr, self.assertRaises(SystemExit) as exit_code:
                    runpy.run_module('central_brain.claim_repair', run_name='__main__')
                self.assertEqual(exit_code.exception.code, 2)
                self.assertIn(error, stderr.getvalue())
        return stdout.getvalue()

    def test_operator_rejects_missing_or_invalid_claim_selectors(self):
        importlib.import_module('central_brain.claim_repair')  # Importing must not dispatch the CLI.
        digest = brief_digest(BRIEF)
        profile = ['--profile', str(self.home)]
        args = [*profile, '--site', self.cloud.config.target.site, '--space', '1']
        self.repair_command([*args, 'not-a-digest'], error='Invalid fact digest')
        self.repair_command([*args, digest], error='No publication journal')
        Journal(self.home).instance_id(self.deadline)
        self.repair_command([*profile, '--site', 'example.org', '--space', '1', digest],
                            error='Invalid site, space or event')
        self.repair_command([*args, digest], error='No matching fact claim')
        self.repair_command([*args, digest, '--clear-event', str(uuid4())], error='publication_claim_not_clearable')

    def test_operator_clears_stale_active_claim_and_only_retires_the_matching_event(self):
        page_id = self.deliver().page_id
        self.cloud.pages[page_id]['version']['number'] += 1
        scope = Scope.bind(self.home, self.cloud.config.target)
        facts = FactJournal(Journal(self.home), scope)
        digest = brief_digest(BRIEF)
        with self.assertRaisesRegex(ObservationError, 'memory_binding_mismatch'):
            self.deliver()
        self.repair_command(['--profile', str(self.home), '--site', scope.site_id, '--space', scope.space_id,
                             digest, '--clear-event', facts.lookup(digest, self.deadline).event])
        self.assertIsNone(self.deliver())
        self.assertTrue(self.deliver(line=True).duplicate)  # Fresh capture adopts the verified revision.
        self.assertFalse(self.cloud.mutations('UPDATE_PAGE'))

    def test_revert_to_historical_digest_withdraws_prior_without_reviving_old_fact(self):
        for historical in ('superseded', 'withdrawn'):
            with self.subTest(historical=historical):
                self.cloud = CloudFixture()
                self.home = self.new_home()
                self.deliver()
                if historical == 'withdrawn':
                    self.deliver('remove', '', prior=BRIEF)
                    current = self.deliver(brief=REVISED).page_id
                else:
                    current = self.deliver('replace', REVISED, prior=BRIEF).page_id
                self.cloud.fail_next.add('ADD_CONTENT_LABEL')
                retry = partial(self.deliver, 'replace', BRIEF, prior=REVISED)
                with self.assertRaises(ConnectorError):
                    retry()
                self.generation = uuid4().hex
                self.assertTrue(retry().duplicate)
                self.assertIsNone(retry())
                self.assertEqual(len(self.cloud.mutations('UPDATE_PAGE')), 2)
                self.assertEqual(managed_content(self.cloud.pages[current])[2], 'Evidence state: outdated')
                journal = FactJournal(Journal(self.home), Scope.bind(self.home, self.cloud.config.target))
                self.assertEqual(journal.lookup(brief_digest(BRIEF), self.deadline).state, historical)
                self.assertEqual(journal.lookup(brief_digest(REVISED), self.deadline).state, 'withdrawn')

    def test_unbound_replace_does_not_revive_a_historical_digest(self):
        self.deliver()
        self.deliver('remove', '', prior=BRIEF)
        self.cloud.calls.clear()
        self.assertIsNone(self.deliver('replace', BRIEF, prior=REVISED))
        self.assertLessEqual({op for op, _ in self.cloud.calls}, {'GET_SPACE_BY_ID'})

    def test_revert_does_not_claim_a_withdrawal_from_a_different_event(self):
        self.deliver()
        self.deliver('replace', REVISED, prior=BRIEF)
        self.deliver('remove', '', prior=REVISED)
        with self.assertRaisesRegex(ObservationError, '^memory_binding_changed$'):
            self.deliver('replace', BRIEF, prior=REVISED)
        self.assertEqual(len(self.cloud.mutations('UPDATE_PAGE')), 2)

    def _start_pending_replacement(self):
        page_id = self.deliver().page_id
        retry = partial(self.deliver, 'replace', REVISED, prior=BRIEF)
        self.cloud.fail_next.add('ADD_CONTENT_LABEL')
        with self.assertRaises(ConnectorError):
            retry()
        return page_id, retry

    def test_replace_reconciles_same_page_after_failed_label_write(self):
        page_id, retry = self._start_pending_replacement()
        self.generation = uuid4().hex
        with self.assertRaisesRegex(ObservationError, 'memory_binding_changed'):
            self.deliver('replace', 'A different synthetic replacement for this fact.', prior=BRIEF)
        label = 'cb-digest-' + brief_digest(REVISED)
        self._assert_pending_revision_hold(page_id, retry, label)
        self.assertTrue(retry().duplicate)
        self.assertIn(label, self.cloud.tags[page_id])
        self.assertEqual(len(self.cloud.mutations('UPDATE_PAGE')), 1)
        self.assertIsNone(self.deliver())
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)

    def test_pending_replacement_requires_complete_proof_before_labels(self):
        target = self.cloud.config.target
        self.cloud.config = replace(self.cloud.config, target=replace(target, nodes=target.nodes | {'Atlassian': '13'}))
        self.cloud.pages['13'] = {'id': '13', 'spaceId': '1', 'status': 'current', 'title': 'Atlassian',
                                  '_links': self.cloud.origin}
        page_id, retry = self._start_pending_replacement()
        page = self.cloud.pages[page_id]
        body = managed_content(page)
        assert body is not None
        digest = brief_digest(REVISED)
        label = 'cb-digest-' + digest
        attempts = self.cloud.mutations('ADD_CONTENT_LABEL')
        for name, changed in {
            'finding': {'body': {'storage': storage((body[0], 'Finding: ' + BRIEF, *body[2:]))}},
            'event': {'body': {'storage': storage((*body[:4], 'Source: unrelated fixture', *body[5:]))}},
            'placement': {'parentId': self.cloud.next_id},
            'moved to another mapped node': {'parentId': '13'},
            'retitled': {'title': 'A different synthetic title'},
        }.items():
            with self.subTest(name=name):
                self.generation = uuid4().hex
                self.cloud.pages[page_id] = page | changed
                with self.assertRaises(ConnectionNeedsAttention):
                    retry()
                journal = Journal(self.home)
                self.assertTrue(journal.suspended(self.generation))
                claim = FactJournal(journal, Scope.bind(self.home, self.cloud.config.target)).lookup(digest, self.deadline)
                assert claim is not None
                self.assertEqual(claim.state, 'replacing-to')
                self.assertNotIn(label, self.cloud.tags[page_id])
                with self.assertRaisesRegex(ObservationError, '^auto_write_disabled_or_reconfigured$'):
                    self.deliver(brief='The unrelated fixture uses a spare scheduler.')
                self.assertEqual(self.cloud.mutations('ADD_CONTENT_LABEL'), attempts)
        self.generation = uuid4().hex
        self.cloud.pages[page_id] = page
        self.assertTrue(retry().duplicate)
        self.assertIn(label, self.cloud.tags[page_id])
        self.assertEqual(len(self.cloud.mutations('UPDATE_PAGE')), 1)
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)

    def test_replace_rejects_a_stale_previous_binding(self):
        self.deliver()
        self.cloud.pages['100']['version']['number'] += 1
        with self.assertRaisesRegex(ObservationError, 'memory_binding_mismatch'):
            self.deliver('replace', REVISED, prior=BRIEF)
        self.assertEqual(self.cloud.mutations('UPDATE_PAGE'), [])

    def test_replace_rejects_a_binding_with_conflicting_labels(self):
        self.deliver()
        self.cloud.tags['100'].add('cb-state-2-outdated')
        self.assertIsNone(self.deliver())
        with self.assertRaisesRegex(ObservationError, 'memory_binding_changed'):
            self.deliver('replace', REVISED, prior=BRIEF)
        self.assertEqual(self.cloud.mutations('UPDATE_PAGE'), [])

    def test_model_cannot_override_replacement_binding_or_replace_on_add(self):
        scope = Scope.bind(self.home, self.cloud.config.target)
        self.deliver()
        other = self.deliver(brief='The spare synthetic runner is disconnected.').page_id
        candidate = Candidate(scope, other, 'https://example.invalid', 'Spare runner')
        writer = model({'findings': [{'quote': REVISED, 'node': 'Operations',
                                     'related_page_ids': [other], 'replace_page_id': other}]})
        for action in ('replace', 'add'):
            with (self.subTest(action=action), self.assertRaisesRegex(ObservationError, 'conflicting_memory_replacement')):
                self.deliver(action, REVISED, prior=BRIEF, writer=writer, search=searching(candidate))
        self.assertEqual(self.cloud.mutations('UPDATE_PAGE'), [])

    def test_existing_title_is_adopted_after_full_body_verification(self):
        self.deliver()
        digest_label = 'cb-digest-' + brief_digest(BRIEF)
        self.cloud.tags['100'].remove(digest_label)  # A page from the pre-digest writer.
        receipt = self.deliver(home=self.new_home())
        self.assertTrue(receipt.duplicate)
        self.assertEqual(receipt.page_id, '100')
        self.assertIn(digest_label, self.cloud.tags['100'])
        self.assertEqual(self.cloud.mutations('UPDATE_PAGE'), [])

    def test_existing_title_adoption_with_a_body_update_requires_revision_proof(self):
        page_id = self.deliver().page_id
        page = self.cloud.pages[page_id]
        body = managed_content(page)
        assert body is not None
        page['body'] = {'storage': storage((*body[:2], 'Evidence state: confirmed', *body[3:]))}
        label = 'cb-digest-' + brief_digest(BRIEF)
        self.cloud.tags[page_id].difference_update({label, 'cb-state-1-assumed'})
        self.cloud.tags[page_id].add('cb-state-1-confirmed')
        self.home = self.new_home()
        self.cloud.fail_next.add('ADD_CONTENT_LABEL')
        with self.assertRaises(ConnectorError):
            self.deliver()
        self._assert_pending_revision_hold(page_id, self.deliver, label)
        self.assertTrue(self.deliver().duplicate)
        self.assertIn(label, self.cloud.tags[page_id])
        self.assertEqual(len(self.cloud.mutations('UPDATE_PAGE')), 1)

    def test_ordinary_line_replacement_preserves_title_and_supersedes_previous_claim(self):
        scope = Scope.bind(self.home, self.cloud.config.target)
        self.deliver()
        page = self.cloud.pages['100']
        candidate = Candidate(scope, '100', 'https://example.invalid', page['title'])
        writer = model({'findings': [{'quote': REVISED, 'node': 'Operations', 'related_page_ids': ['100'],
                                     'replace_page_id': '100'}]})
        changed = page | {'version': {'number': 2}}
        self.cloud.pages['100'] = changed
        with self.assertRaisesRegex(ObservationError, 'memory_binding_changed'):
            self.deliver(brief=REVISED, line=True, writer=writer, search=searching(candidate))
        self.cloud.pages['100'] = page
        receipt = self.deliver(brief=REVISED, line=True, writer=writer, search=searching(candidate))
        self.assertEqual(receipt.page_id, '100')
        self.assertEqual(self.cloud.pages['100']['title'], page['title'])
        self.assertIsNone(self.deliver())

    def test_retained_stale_digest_label_stops_an_independent_hub(self):
        self.deliver()
        self.deliver('replace', REVISED, prior=BRIEF)
        with self.assertRaisesRegex(ObservationError, 'memory_binding_mismatch'):
            self.deliver(home=self.new_home())
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)

    def test_pending_create_requires_matching_source_revision(self):
        self.cloud.fail_next.add('CREATE_PAGE')
        with self.assertRaises(ConnectorError):
            self.deliver()
        self.cloud.pages['101'] = self.cloud.pages.pop('100') | {'id': '101'}
        self.cloud.pages['100'] = self.cloud.pages['101'] | {'id': '100'}
        self.generation = uuid4().hex
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_reconciliation_required$'):
            self.deliver()
        self.assertTrue(Journal(self.home).suspended(self.generation))
        self.assertEqual(self.cloud.mutations('ADD_CONTENT_LABEL'), [])

    def test_pending_withdrawal_rejects_an_unrelated_outdated_body(self):
        self.deliver()
        self.cloud.fail_next.add('ADD_CONTENT_LABEL')
        with self.assertRaises(ConnectorError):
            self.deliver('remove', '', prior=BRIEF)
        page = self.cloud.pages['100']
        body = managed_content(page)
        page['body'] = {'storage': storage((*body[:4], 'Source: unrelated fixture', *body[5:]))}
        self.generation = uuid4().hex
        with self.assertRaisesRegex(ConnectionNeedsAttention, '^publication_reconciliation_required$'):
            self.deliver('remove', '', prior=BRIEF)
        self.assertTrue(Journal(self.home).suspended(self.generation))
        self.assertEqual(len(self.cloud.mutations('UPDATE_PAGE')), 1)

    def test_shared_lookup_disagreement_fails_closed_before_any_create(self):
        self.deliver()
        original = self.cloud.dispatch

        def inconsistent(name, args, request_id):
            if name.endswith('CQL_SEARCH') and ' AND label = ' in args['cql']:
                results = [{'content': self.cloud.pages['100'] | {'type': 'page', 'space': {'id': '1', 'key': 'KB'}}}]
                return reply({'results': results * 2, 'size': 2, 'start': 0, 'totalSize': 2, '_links': self.cloud.origin})
            return original(name, args, request_id)

        with patch.object(self.cloud, 'dispatch', side_effect=inconsistent), self.assertRaisesRegex(ObservationError, 'ambiguous_fact'):
            self.deliver(home=self.new_home())
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)

    def test_stale_index_label_cannot_authorize_reuse(self):
        self.deliver()
        original = self.cloud.dispatch

        def stale_label(name, args, request_id):
            if name.endswith('GET_LABELS_FOR_PAGE') and args['id'] == '100':
                return reply({'results': [], '_links': self.cloud.origin})
            return original(name, args, request_id)

        with patch.object(self.cloud, 'dispatch', side_effect=stale_label), self.assertRaisesRegex(ObservationError, 'memory_binding_mismatch'):
            self.deliver(home=self.new_home())
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)

    def test_shared_outdated_page_is_not_reconfirmed_by_an_independent_hub(self):
        self.deliver()
        self.deliver('remove', '', prior=BRIEF)
        new_home = self.new_home()
        with self.assertRaisesRegex(ObservationError, 'reconfirmation_requires_current_evidence'):
            self.deliver(home=new_home)
        self.cloud.tags['100'].remove('cb-digest-' + brief_digest(BRIEF))
        with self.assertRaisesRegex(ObservationError, 'publication_reconciliation_required'):
            self.deliver(home=new_home)
        with self.assertRaisesRegex(ObservationError, 'reconfirmation_requires_current_evidence'):
            self.deliver(home=self.new_home())  # The title lookup also refuses an unlabeled withdrawal.
        self.assertEqual(len(self.cloud.mutations('UPDATE_PAGE')), 1)

    def test_replace_refuses_digest_owned_by_a_different_shared_page(self):
        self.deliver()
        self.deliver(brief=REVISED, home=self.new_home())
        with self.assertRaisesRegex(ObservationError, 'ambiguous_fact'):
            self.deliver('replace', REVISED, prior=BRIEF)
        self.assertEqual(self.cloud.mutations('UPDATE_PAGE'), [])

    def test_replace_does_not_republish_an_incoming_fact_withdrawn_by_another_hub(self):
        original = self.deliver().page_id
        other_home = self.new_home()
        withdrawn = self.deliver(brief=REVISED, home=other_home).page_id
        self.deliver('remove', '', prior=REVISED, home=other_home)

        with self.assertRaisesRegex(ObservationError, 'reconfirmation_requires_current_evidence'):
            self.deliver('replace', REVISED, prior=BRIEF)

        self.assertEqual([args['id'] for args in self.cloud.mutations('UPDATE_PAGE')], [withdrawn])
        self.assertEqual(self.deliver().page_id, original)  # The prior claim remains active.

    def test_title_lookup_stops_instead_of_overwriting_a_different_finding(self):
        self.deliver(brief=BRIEF + ' First fixture suffix.')
        with self.assertRaisesRegex(ObservationError, 'title_conflict'):
            self.deliver(brief=BRIEF + ' Second fixture suffix.')
        self.assertEqual(self.cloud.mutations('UPDATE_PAGE'), [])

    def test_line_and_mirror_racing_for_the_same_claim_only_create_once(self):
        actual_begin = FactJournal.begin

        def concurrent_claim(journal, digest, intent, deadline, **kwargs):
            with patch.object(FactJournal, 'begin', actual_begin):
                self.assertEqual(self.deliver().page_id, '100')
                return actual_begin(journal, digest, intent, deadline, **kwargs)

        with (patch.object(FactJournal, 'begin', autospec=True, side_effect=concurrent_claim),
              self.assertRaisesRegex(ObservationError, 'publication_claim_changed')):
            self.deliver(line=True)
        self.assertEqual(len(self.cloud.mutations('CREATE_PAGE')), 1)

    def test_candidate_at_the_existing_title_does_not_override_model_placement(self):
        self.deliver()
        target = self.cloud.config.target
        self.cloud.config = replace(self.cloud.config, target=replace(target, nodes=target.nodes | {'Atlassian': '12'}))
        self.cloud.pages['12'] = self.cloud.pages['100'] | {'id': '12', 'title': 'Atlassian', 'parentId': '10'}
        self.cloud.tags['100'].remove('cb-digest-' + brief_digest(BRIEF))
        writer = model({'findings': [{'quote': BRIEF, 'node': 'Atlassian'}]})
        with self.assertRaisesRegex(ObservationError, 'placement_unresolved'):
            self.deliver(home=self.new_home(), writer=writer)
        self.assertEqual(self.cloud.mutations('UPDATE_PAGE'), [])

    def test_unprovable_duplicate_state_is_not_overwritten(self):
        self.deliver()
        self.cloud.pages['101'] = self.cloud.pages['100'] | {'id': '101'}
        self.cloud.tags['101'].update(self.cloud.tags['100'] | {'cb-state-1-confirmed'})
        with self.assertRaisesRegex(ObservationError, 'memory_binding_changed'):
            self.deliver(home=self.new_home())
        self.assertEqual(self.cloud.mutations('UPDATE_PAGE'), [])

    def seed_race_fixture(self):
        self.cloud = CloudFixture()
        home = self.new_home()
        self.deliver(home=home)
        return home, self.cloud.dispatch

    def test_new_revision_is_checked_on_both_sides_of_a_replacement(self):
        for stage in ('preflight', 'readback'):
            with self.subTest(stage=stage):
                home, call = self.seed_race_fixture()
                selected_reads = 0

                def concurrent_edit(name, args, request_id):
                    nonlocal selected_reads
                    page_id = args.get('id')
                    if name.endswith('GET_PAGE_BY_ID') and page_id == '100':
                        selected_reads += 1
                        if stage == 'preflight' and selected_reads == 3:
                            self.cloud.pages[page_id]['version'] = {'number': 2}
                    result = call(name, args, request_id)
                    if stage == 'readback' and name.endswith('UPDATE_PAGE'):
                        self.cloud.pages[page_id]['version'] = {'number': 3}
                    return result

                error = ObservationError if stage == 'preflight' else ConnectionNeedsAttention
                reason = 'publication_readback_mismatch' if stage == 'preflight' else 'publication_author_unverified'
                with (patch.object(self.cloud, 'dispatch', side_effect=concurrent_edit),
                      self.assertRaisesRegex(error, reason)):
                    self.deliver('replace', REVISED, prior=BRIEF, home=home)
                self.assertEqual(bool(self.cloud.mutations('UPDATE_PAGE')), stage == 'readback')

    def test_numbered_withdrawal_refuses_label_sequence_drift_without_allocating_again(self):
        for stage in ('preflight', 'readback'):
            with self.subTest(stage=stage):
                home, call = self.seed_race_fixture()
                label_reads = 0

                def concurrent_label(name, args, request_id):
                    nonlocal label_reads
                    if name.endswith('GET_LABELS_FOR_PAGE'):
                        label_reads += 1
                        if stage == 'preflight' and label_reads == 3:
                            self.cloud.tags['100'].add('cb-state-2-assumed')
                    result = call(name, args, request_id)
                    if stage == 'readback' and name.endswith('UPDATE_PAGE'):
                        self.cloud.tags['100'].add('cb-state-2-assumed')
                    return result

                with (patch.object(self.cloud, 'dispatch', side_effect=concurrent_label),
                      self.assertRaisesRegex(ObservationError, 'publication_state_sequence_unavailable')):
                    self.deliver('remove', '', prior=BRIEF, home=home)
                self.assertNotIn('cb-state-3-outdated', self.cloud.tags['100'])

    def test_replace_pins_verified_related_page_without_forwarding_previous_text(self):
        self.cloud.on_create = self.lower_id_competitor
        winner = self.deliver().page_id
        writer = model({'findings': [{'quote': REVISED, 'node': 'Operations'}]})
        self.assertEqual(self.deliver('replace', REVISED, prior=BRIEF, writer=writer).page_id, winner)
        self.assertEqual([args['id'] for args in self.cloud.mutations('UPDATE_PAGE')], ['100', winner])
        payload = json.loads(writer.call_args.kwargs['messages'][1]['content'])
        self.assertEqual(payload['evidence'], REVISED)
        self.assertEqual(payload['related_pages'], [{'id': winner, 'title': 'Previously mirrored observation'}])
        self.assertNotIn(BRIEF, str(payload))

    def test_unavailable_search_and_empty_findings_never_publish(self):
        with self.assertRaisesRegex(ObservationError, 'related_search_unavailable'):
            self.deliver(search=searching(state=SearchState.UNAVAILABLE))
        writer = model({'findings': []})
        self.assertIsNone(self.deliver(writer=writer))
        self.assertFalse(self.cloud.pages)


class FactJournalTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        self.scope = Scope('fixture-site', '1', str(home))
        self.journal = Journal(home)
        self.deadline = time.monotonic() + 10
        self.store = FactJournal(self.journal, self.scope)

    def test_unique_claim_is_atomic_across_threads_and_scoped_to_space(self):
        store, deadline = self.store, self.deadline
        intent = Claim('creating', None, 1, str(uuid4()), None)
        digest = brief_digest(BRIEF)
        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(lambda _: store.begin(digest, intent, deadline), range(4)))
        self.assertEqual(outcomes.count(True), 1)
        self.assertEqual(store.lookup(digest, deadline), intent)
        self.assertTrue(FactJournal(self.journal, replace(self.scope, space_id='2')).begin(digest, intent, deadline))
        store.finish(digest, intent, '100', 1, 'active', deadline)
        with self.assertRaisesRegex(ObservationError, 'publication_claim_changed'):
            store.finish(digest, intent, '100', 1, 'active', deadline)
        self.assertNotIn(BRIEF.encode(), self.journal.path.read_bytes())

    def test_conflicting_new_digest_does_not_leave_prior_claim_pending(self):
        store, deadline = self.store, self.deadline
        previous, current = brief_digest(BRIEF), brief_digest(REVISED)
        pending = Claim('creating', None, 1, str(uuid4()), None)
        self.assertTrue(store.begin(previous, pending, deadline))
        store.finish(previous, pending, '100', 1, 'active', deadline)
        old_binding = store.lookup(previous, deadline)
        self.assertTrue(store.begin(current, pending, deadline))
        next_binding = Claim('replacing-to', '100', 2, str(uuid4()), None, previous)
        self.assertFalse(store.begin(current, next_binding, deadline, previous=(previous, old_binding)))
        self.assertEqual(store.lookup(previous, deadline), old_binding)
        self.assertFalse(store.begin(current, next_binding, deadline,
                                     previous=(previous, replace(old_binding, version=2))))

    def test_journal_fails_closed_if_storage_is_unavailable(self):
        journal = Journal(self.journal.path.parent / 'missing-parent')
        store = FactJournal(journal, self.scope)
        with self.assertRaisesRegex(ObservationError, 'publication_journal_unavailable'):
            store.lookup(brief_digest(BRIEF), self.deadline)

    def test_finish_does_not_activate_a_replacement_if_the_prior_claim_was_lost(self):
        store, deadline = self.store, self.deadline
        digest = brief_digest(REVISED)
        pending = Claim('replacing-to', '100', 2, str(uuid4()), None, brief_digest(BRIEF))
        self.assertTrue(store.begin(digest, pending, deadline))
        with self.assertRaisesRegex(ObservationError, 'publication_claim_changed'):
            store.finish(digest, pending, '100', 2, 'active', deadline)
        with self.assertRaisesRegex(ObservationError, 'publication_claim_changed'):
            store.clear(digest, pending.event, deadline)
        self.assertFalse(store.abandoned(pending.event, deadline))
        self.assertEqual(store.lookup(digest, deadline), pending)


class MemoryAdmissionTests(unittest.TestCase):
    def test_private_previous_entry_has_no_effect_on_add_identity(self):
        skip = Mock()
        prior = 'The fixture value is ghp_' + 'Ab3' * 12 + '.'
        with patch('central_brain.memory_mirror.brief_digest', wraps=brief_digest) as digest:
            event = admit_memory_write('session', 'replace', REVISED, PROVENANCE | {'previous_content': prior},
                                       on_privacy_skip=skip)
        self.assertEqual(event, admit_memory_write('session', 'add', REVISED, PROVENANCE))
        digest.assert_called_once_with(REVISED)
        skip.assert_not_called()

    def test_private_previous_and_unsafe_replacement_skip_at_admission(self):
        skip = Mock()
        self.assertIsNone(admit_memory_write('session', 'replace', FILTERED,
                                            PROVENANCE | {'previous_content': FILTERED + ' Fixture only.'},
                                            on_privacy_skip=skip))
        skip.assert_called_once_with()

    def test_replace_without_a_valid_previous_payload_is_not_admitted(self):
        for prior in ({}, {'previous_content': None}, {'previous_content': ''},
                      {'previous_content': ' \t'}, {'previous_content': [BRIEF]}):
            with self.subTest(prior=prior):
                self.assertIsNone(admit_memory_write('session', 'replace', REVISED, PROVENANCE | prior))

    def test_invalid_or_unqualified_entries_never_become_events(self):
        for action, brief, metadata in (
            ('list', BRIEF, PROVENANCE), ('add', FILTERED, PROVENANCE), ('remove', '', PROVENANCE),
            ('replace', '', PROVENANCE | {'previous_content': BRIEF}),
            ('replace', BRIEF, PROVENANCE | {'previous_content': BRIEF}),
            ('add', BRIEF, PROVENANCE | {'tool_name': 'custom'}),
        ):
            with self.subTest(action=action, brief=brief):
                self.assertIsNone(admit_memory_write('session', action, brief, metadata))
        self.assertIsNone(admit_memory_write('invalid session', 'add', BRIEF, PROVENANCE))

    def test_source_uuid_uses_full_event_identity_but_carries_no_metadata(self):
        first = PROVENANCE | {'tool_call_id': 'fixture-a', 'old_text': 'ignored'}
        second = first | {'tool_call_id': 'fixture-b'}
        left = admit_memory_write('session', 'add', BRIEF, first)
        right = admit_memory_write('session', 'add', BRIEF, second)
        self.assertNotEqual(left.turn_id, right.turn_id)
        self.assertEqual(left, admit_memory_write('session', 'add', BRIEF, first | {'old_text': 'also ignored'}))
        self.assertNotIn('fixture-a', repr(left))
