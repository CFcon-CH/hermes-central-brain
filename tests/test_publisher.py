import json
import unittest
from dataclasses import replace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from central_brain.contracts import FeatureFlags, Finding
from test_writer import CFG, SCOPE, TARGET, BRIEF, deadline

KEY = 'a' * 64
FINDING = Finding('Central Brain Observation', BRIEF, 'relayed', ('evidence-relayed',),
                  ('status-author-central-brain',), ('runtime-hermes',), ('41',))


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

    def __call__(self, method, url, auth, payload, timeout):
        from central_brain.observation_publisher import RequestFailure
        parsed = urlsplit(url)
        path = parsed.path.split('/wiki')[-1]
        self.calls.append((method, path, auth, payload))
        if self.denied == (method, path):
            raise RequestFailure('confluence_http_403', 403)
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
        if path == '/api/v2/pages' and method == 'GET':
            [title] = parse_qs(parsed.query)['title']
            return {'results': [{k: v for k, v in page.items() if k != 'labels'}
                                for page in self.pages.values() if page['title'] == title]}
        if path == '/api/v2/pages' and method == 'POST':
            self.create_query = parse_qs(parsed.query)
            pid = str(90 + len(self.pages))
            body = {'atlas_doc_format': {'value': payload['body']['value']}}
            self.pages[pid] = dict(payload, id=pid, parentId=payload.get('parentId'), body=body,
                                   authorId=self.account, labels=[])
            if self.lost_create_response:
                raise RequestFailure('confluence_unavailable')
            return {'id': pid}
        if path.endswith('/label') and method == 'POST':
            self.pages[path.split('/')[-2]]['labels'] = payload
            return payload
        if path.endswith('/labels'):
            page = self.pages[path.split('/')[-2]]
            return {'results': page['labels'] if self.readback_change != 'labels' else []}
        if path.startswith('/api/v2/pages/'):
            page = self.pages[path.rsplit('/', 1)[-1]].copy()
            if self.readback_change == 'body':
                page['body'] = {'atlas_doc_format': {'value': json.dumps({})}}
            if self.readback_change == 'id':
                page['id'] = '99'
            if self.readback_change == 'parent':
                page['parentId'] = '999'
            return page
        raise AssertionError(path)


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeConfluence()

    def publish(self, config=CFG, scope=SCOPE, finding=FINDING, publisher=('pub@example.invalid', 'fixture-pub'),
                reader_token='fixture-reader', key=KEY):
        from central_brain.observation_publisher import ObservationPublisher
        return ObservationPublisher(config, SCOPE, publisher, reader_token, self.api).publish(
            scope, finding, idempotency_key=key, deadline=deadline())

    def test_new_page_then_verified_readback_then_replay(self):
        receipt = self.publish()
        self.assertEqual((receipt.page_id, receipt.url), ('90', TARGET.site + '/wiki/pages/viewpage.action?pageId=90'))
        self.assertEqual(self.publish(), receipt)
        self.assertEqual([path for method, path, *_ in self.api.calls if method == 'POST'],
                         ['/api/v2/pages', '/rest/api/content/90/label'])
        self.assertTrue(all(auth == ('pub@example.invalid', 'fixture-pub') for _, path, auth, _ in self.api.calls
                            if path != '/_edge/tenant_info'))
        self.assertIsNone(self.api.calls[0][2])
        body = json.loads(self.api.pages['90']['body']['atlas_doc_format']['value'])
        self.assertIn(TARGET.site + '/wiki/pages/viewpage.action?pageId=41', json.dumps(body))
        self.assertEqual(self.publish(key='b' * 64).page_id, '91')

    def test_disabled_foreign_scope_and_shared_token_abort_before_io(self):
        from central_brain.observation_writer import ObservationError
        for args in ({'config': replace(CFG, features=FeatureFlags())},
                     {'scope': replace(SCOPE, profile_home='foreign')}, {'reader_token': 'fixture-pub'}):
            with self.subTest(args=args), self.assertRaises(ObservationError):
                self.publish(**args)
            self.assertEqual(self.api.calls, [])

    def test_target_and_identity_mismatch_never_create(self):
        from central_brain.observation_writer import ObservationError
        for field in ('cloud_id', 'account', 'space_id', 'parent_space', 'reference_space'):
            self.api = FakeConfluence()
            setattr(self.api, field, '99')
            with self.subTest(field=field), self.assertRaises(ObservationError):
                self.publish()
            self.assertFalse(any(call[0] == 'POST' for call in self.api.calls))

    def test_denied_permissions_no_receipt(self):
        from central_brain.observation_writer import ObservationError
        self.api.can_create = False
        with self.assertRaises(ObservationError):
            self.publish()
        self.assertEqual(self.api.pages, {})
        for denied in [('POST', '/api/v2/pages'), ('POST', '/rest/api/content/90/label'), ('GET', '/api/v2/pages/90/labels')]:
            self.api = FakeConfluence()
            self.api.denied = denied
            with self.subTest(denied=denied), self.assertRaises(ObservationError):
                self.publish()
            self.assertEqual(sum(call[0] == 'POST' and call[1] == '/api/v2/pages' for call in self.api.calls), 1)

    def test_readback_mismatch_no_receipt_no_replacement(self):
        from central_brain.observation_writer import ObservationError
        for change in ('body', 'id', 'labels', 'parent'):
            self.api = FakeConfluence()
            self.api.readback_change = change
            for _ in range(2):
                with self.subTest(change=change), self.assertRaises(ObservationError):
                    self.publish()
            self.assertEqual(len(self.api.pages), 1)

    def test_lost_create_response_does_not_retry_or_label_existing_page(self):
        from central_brain.observation_writer import ObservationError
        self.api.lost_create_response = True
        for _ in range(2):
            with self.assertRaises(ObservationError):
                self.publish()
        self.assertEqual([path for method, path, *_ in self.api.calls if method == 'POST'], ['/api/v2/pages'])

    def test_without_parent_creates_verified_root_page(self):
        config = replace(CFG, target=replace(TARGET, parent_id=None))
        receipt = self.publish(config=config, finding=replace(FINDING, candidate_page_ids=()))
        self.assertEqual(self.api.create_query, {'root-level': ['true']})
        self.assertIsNone(self.api.pages[receipt.page_id]['parentId'])

    def test_reserved_key_with_no_visible_page_never_recreates(self):
        from central_brain.observation_publisher import ObservationPublisher
        from central_brain.observation_writer import ObservationError
        reserve = Mock(return_value=False)
        publisher = ObservationPublisher(CFG, SCOPE, ('pub@example.invalid', 'fixture-pub'),
                                         'fixture-read', self.api, reserve=reserve)
        with self.assertRaisesRegex(ObservationError, 'publication_reconciliation_required'):
            publisher.publish(SCOPE, FINDING, idempotency_key=KEY, deadline=deadline())
        reserve.assert_called_once()
        self.assertEqual(self.api.pages, {})
        self.assertFalse(any(call[0] == 'POST' for call in self.api.calls))
