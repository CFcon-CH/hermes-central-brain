import json
import os
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from central_brain.contracts import FeatureFlags, Finding
from test_writer import BRIEF, CFG, SCOPE, SESSION, SHA, STAMP, TARGET, TURN_ID, deadline

KEY = 'a' * 64
FINDING = Finding(BRIEF, 'assumed', 'Operations', SESSION, TURN_ID, STAMP, 'writer/writing', (), ('41',))
PUBLISHER = ('pub@example.invalid', 'fixture-pub')
LABELS = ['type-observation', 'evidence-assumed', 'status-author-model', 'session-local-session', 'runtime-hermes-win']


class FakeConfluence:
    def __init__(self):
        self.calls = []
        self.pages = {}
        self.cloud_id = TARGET.cloud_id
        self.space_id = TARGET.space_id
        self.account = TARGET.publisher_account_id
        self.reference_space = TARGET.space_id
        self.parent_space = TARGET.space_id
        self.denied = None
        self.readback_change = None
        self.lost_create_response = False
        self.can_create = True
        self.extra_label = 'foreign'

    def page_view(self, pid):
        page = self.pages[pid].copy()
        changes = {'body': {'body': {'atlas_doc_format': {'value': json.dumps({})}}},
                   'id': {'id': '99'}, 'parent': {'parentId': '999'}}
        return page | changes.get(self.readback_change, {})

    def labels(self, pid):
        rows = [{'prefix': 'global', 'name': name} for name in self.pages[pid]['labels']]
        if self.readback_change == 'labels':
            return []
        return rows + ([{'prefix': 'global', 'name': self.extra_label}] if self.readback_change == 'extra_label' else [])

    def create(self, payload):
        from central_brain.observation_publisher import RequestFailure
        pid = str(90 + len(self.pages))
        body = {'atlas_doc_format': {'value': payload['body']['value']}}
        self.pages[pid] = dict(payload, id=pid, body=body, authorId=self.account, labels=[])
        if self.lost_create_response:
            raise RequestFailure('confluence_unavailable')
        return {'id': pid}

    def write(self, method, path, query, payload):
        if path == '/api/v2/pages':
            return self.create(payload)
        pid = path.split('/')[-2]
        if method == 'POST':
            self.pages[pid]['labels'] += [row['name'] for row in payload if row['name'] not in self.pages[pid]['labels']]
            return {'results': payload}
        self.pages[pid]['labels'].remove(query['name'][0])
        return {}

    def read(self, path, query):
        if path == '/_edge/tenant_info':
            return {'cloudId': self.cloud_id}
        if path.endswith('/user/current'):
            return {'type': 'known', 'accountId': self.account}
        if path.endswith('/spaces/20'):
            return {'id': self.space_id, 'key': 'TEST', 'status': 'current'}
        if path.endswith('/spaces/20/operations'):
            return {'operations': [{'operation': 'create', 'targetType': 'page'}] if self.can_create else []}
        if path in ('/api/v2/pages/30', '/api/v2/pages/41'):
            return {'id': path.rsplit('/', 1)[-1], 'spaceId': self.parent_space if path.endswith('30') else self.reference_space,
                    'status': 'current'}
        if path == '/api/v2/pages':
            return {'results': [{k: v for k, v in page.items() if k != 'labels'}
                                for page in self.pages.values() if page['title'] == query['title'][0]]}
        if path.endswith('/labels'):
            return {'results': self.labels(path.split('/')[-2])}
        return self.page_view(path.rsplit('/', 1)[-1])

    def __call__(self, method, url, auth, payload, timeout):
        from central_brain.observation_publisher import RequestFailure
        parsed = urlsplit(url)
        path = parsed.path.split('/wiki')[-1]
        self.calls.append((method, path, auth, payload))
        if self.denied == (method, path):
            raise RequestFailure('confluence_http_403', 403)
        query = parse_qs(parsed.query)
        return self.read(path, query) if method == 'GET' else self.write(method, path, query, payload)


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeConfluence()
        self.enterContext(patch.dict(os.environ, {'KHEREP_PROFILE': 'win'}))

    def publish(self, config=CFG, scope=SCOPE, finding=FINDING, publisher=PUBLISHER, reader_token='fixture-reader',
                key=KEY, reserve=None):
        from central_brain.observation_publisher import ObservationPublisher
        return ObservationPublisher(config, SCOPE, publisher, reader_token, self.api, reserve=reserve).publish(
            scope, finding, idempotency_key=key, deadline=deadline())

    def posts(self):
        return [path for method, path, *_ in self.api.calls if method == 'POST']

    def test_new_page_is_filed_under_node_with_kherep_labels_and_body(self):
        receipt = self.publish()
        self.assertEqual((receipt.page_id, receipt.url, receipt.duplicate),
                         ('90', TARGET.site + '/wiki/pages/viewpage.action?pageId=90', False))
        page = self.api.pages['90']
        self.assertEqual((page['title'], page['parentId']), ('The parser accepts an empty list without a fallback', '30'))
        self.assertEqual(page['labels'], LABELS)
        self.assertEqual(self.posts(), ['/api/v2/pages', '/rest/api/content/90/label'])
        self.assertTrue(all(auth == PUBLISHER for _, path, auth, _ in self.api.calls if path != '/_edge/tenant_info'))
        self.assertIsNone(self.api.calls[0][2])
        body = json.loads(page['body']['atlas_doc_format']['value'])
        self.assertIn(TARGET.site + '/wiki/pages/viewpage.action?pageId=41', json.dumps(body))

    def test_same_finding_in_a_later_turn_is_a_duplicate_without_writes(self):
        first = self.publish()
        self.api.calls.clear()
        later = self.publish(finding=replace(FINDING, turn_id='bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'), key='b' * 64)
        self.assertEqual((later.page_id, later.duplicate), (first.page_id, True))
        self.assertEqual(self.posts(), [])
        self.assertEqual(list(self.api.pages), ['90'])

    def test_same_title_with_other_finding_unlabelled_or_quarantined_page_is_not_reused(self):
        from central_brain.observation_writer import ObservationError
        self.publish()
        labels = self.api.pages['90']['labels']
        with self.assertRaisesRegex(ObservationError, '^title_conflict$'):
            self.publish(finding=replace(FINDING, observation=BRIEF + ' It also skips the cache.'))
        labels.append('status-pending-deletion')
        with self.assertRaisesRegex(ObservationError, '^duplicate_pending_deletion$'):
            self.publish()
        labels[:] = ['evidence-assumed']
        with self.assertRaisesRegex(ObservationError, '^title_conflict$'):
            self.publish()
        self.assertEqual(self.posts(), ['/api/v2/pages', '/rest/api/content/90/label'])

    def test_disabled_foreign_scope_and_shared_token_abort_before_io(self):
        from central_brain.observation_writer import ObservationError
        for args in ({'config': replace(CFG, features=FeatureFlags())},
                     {'scope': replace(SCOPE, profile_home='foreign')}, {'reader_token': 'fixture-pub'}):
            with self.subTest(args=args), self.assertRaises(ObservationError):
                self.publish(**args)
            self.assertEqual(self.api.calls, [])

    def test_target_identity_and_node_mismatch_never_create(self):
        from central_brain.observation_writer import ObservationError
        for field in ('cloud_id', 'account', 'space_id', 'parent_space', 'reference_space'):
            self.api = FakeConfluence()
            setattr(self.api, field, '99')
            with self.subTest(field=field), self.assertRaises(ObservationError):
                self.publish()
            self.assertEqual(self.posts(), [])

    def test_denied_create_and_answered_create_errors_leave_no_page(self):
        from central_brain.observation_writer import ObservationError
        self.api.can_create = False
        with self.assertRaisesRegex(ObservationError, '^publisher_create_forbidden$'):
            self.publish()
        self.api = FakeConfluence()
        self.api.denied = ('POST', '/api/v2/pages')
        with self.assertRaisesRegex(ObservationError, '^confluence_http_403$'):
            self.publish()
        self.assertEqual(self.api.pages, {})

    def test_wrong_new_page_is_quarantined_and_reported_with_its_id(self):
        from central_brain.observation_publisher import QuarantineError
        cases = (({'readback_change': 'body'}, 'body_readback_mismatch', True),
                 ({'readback_change': 'parent'}, 'page_readback_mismatch', True),
                 ({'readback_change': 'id'}, 'page_readback_mismatch', True),
                 ({'readback_change': 'labels'}, 'label_readback_mismatch', False),
                 ({'denied': ('POST', '/rest/api/content/90/label')}, 'confluence_http_403', False),
                 ({'denied': ('GET', '/api/v2/pages/90/labels')}, 'confluence_http_403', False))
        for settings, code, verified in cases:
            self.api = FakeConfluence()
            vars(self.api).update(settings)
            with self.subTest(settings=settings), self.assertRaises(QuarantineError) as raised:
                self.publish()
            error = raised.exception
            self.assertEqual((error.code, error.page_id, error.verified), (code, '90', verified))
            self.assertEqual(str(error), f'{code}; page 90 quarantine {"verified" if verified else "failed"}; '
                                         'deletion requested')
            self.assertEqual(len(self.api.pages), 1)
            self.assertNotIn('DELETE', [method for method, *_ in self.api.calls])

    def test_quarantine_removes_confirmed_evidence_and_reads_back_both_postconditions(self):
        from central_brain.observation_publisher import QuarantineError
        confirmed = replace(FINDING, observation=f'The parser in fixture-repo@{SHA} accepts empty lists.',
                            evidence='confirmed', revisions=(f'fixture-repo@{SHA}',))
        self.api.readback_change = 'extra_label'
        with self.assertRaises(QuarantineError) as raised:
            self.publish(finding=confirmed)
        self.assertTrue(raised.exception.verified)
        self.assertEqual([(method, path) for method, path, *_ in self.api.calls if method != 'GET'], [
            ('POST', '/api/v2/pages'), ('POST', '/rest/api/content/90/label'),
            ('DELETE', '/rest/api/content/90/label'), ('POST', '/rest/api/content/90/label')])
        labels = self.api.pages['90']['labels']
        self.assertIn('status-pending-deletion', labels)
        self.assertNotIn('evidence-confirmed', labels)

    def test_already_pending_page_is_not_labelled_twice(self):
        from central_brain.observation_publisher import QuarantineError
        self.api.readback_change, self.api.extra_label = 'extra_label', 'status-pending-deletion'
        with self.assertRaises(QuarantineError) as raised:
            self.publish()
        self.assertEqual((raised.exception.code, raised.exception.verified), ('label_readback_mismatch', True))
        self.assertEqual(self.posts(), ['/api/v2/pages', '/rest/api/content/90/label'])

    def test_unknown_create_outcome_is_never_retried_or_searched(self):
        from central_brain.observation_publisher import RequestFailure
        from central_brain.observation_writer import ObservationError
        self.api.lost_create_response = True
        with self.assertRaisesRegex(ObservationError, '^publication_unknown$'):
            self.publish()
        self.assertEqual(self.posts(), ['/api/v2/pages'])
        self.assertEqual([path for method, path, *_ in self.api.calls].count('/api/v2/pages'), 2)
        # A later run finds the unlabelled page by title and refuses to treat it as knowledge.
        with self.assertRaisesRegex(ObservationError, '^title_conflict$'):
            self.publish()
        for failure in (RequestFailure('confluence_http_500', 500), ObservationError('deadline_exceeded')):
            self.api = FakeConfluence()
            create = Mock(side_effect=failure)
            api = self.api

            def transport(method, url, auth, payload, timeout, create=create, api=api):
                if method == 'POST' and urlsplit(url).path.endswith('/api/v2/pages'):
                    return create()
                return api(method, url, auth, payload, timeout)

            self.api = transport
            with self.subTest(failure=str(failure)), self.assertRaisesRegex(ObservationError, '^publication_unknown$'):
                self.publish()
            create.assert_called_once_with()

    def test_guard_refusal_before_sending_keeps_its_code(self):
        from central_brain.observation_publisher import NotSent
        api = self.api

        def transport(method, url, auth, payload, timeout):
            if method == 'POST':
                raise NotSent('auto_write_disabled_or_reconfigured')
            return api(method, url, auth, payload, timeout)

        self.api = transport
        with self.assertRaisesRegex(NotSent, '^auto_write_disabled_or_reconfigured$'):
            self.publish()
        self.assertEqual(api.pages, {})

    def test_reserved_key_with_no_visible_page_never_recreates(self):
        from central_brain.observation_writer import ObservationError
        reserve = Mock(return_value=False)
        with self.assertRaisesRegex(ObservationError, '^publication_reconciliation_required$'):
            self.publish(reserve=reserve)
        reserve.assert_called_once()
        self.assertEqual(self.api.pages, {})
        self.assertEqual(self.posts(), [])

    def test_runtime_label_host_is_computed_never_supplied(self):
        from central_brain.observation_publisher import host_of, runtime_label
        with patch.dict(os.environ, {'KHEREP_PROFILE': 'mac'}):
            self.publish()
        self.assertIn('runtime-hermes-mac', self.api.pages['90']['labels'])
        for env, platform, host in (({'KHEREP_PROFILE': ' win '}, 'darwin', 'win'), ({}, 'darwin', 'mac'),
                                    ({'KHEREP_PROFILE': 'linux'}, 'linux', 'win'), ({}, 'win32', 'win')):
            with self.subTest(env=env, platform=platform):
                self.assertEqual(host_of(env, platform), host)
        with patch.dict(os.environ, {'KHEREP_PROFILE': ''}), patch('sys.platform', 'darwin'):
            self.assertEqual(runtime_label(), 'runtime-hermes-mac')

    def test_body_follows_kherep_template(self):
        from central_brain.observation_publisher import document, paragraph_texts
        bound = replace(FINDING, revisions=(f'fixture-repo@{SHA}',), related_page_ids=())
        self.assertEqual(paragraph_texts(document(TARGET.site, bound)), [
            'Finding: ' + BRIEF,
            'Origin: relayed from a Hermes assistant reply; evidence status assigned by writer model writer/writing',
            f'Source: Hermes session {SESSION}, turn {TURN_ID}',
            f'Timestamp: {STAMP}',
            f'Revision: fixture-repo@{SHA}',
            'Related: none; the search before writing found no matching page.',
        ])
        self.assertEqual(paragraph_texts(document(TARGET.site, FINDING))[-1], 'Related: page 41')
