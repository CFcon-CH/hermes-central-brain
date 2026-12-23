"""The complete managed-page inventory against the measured Confluence pagination."""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest

from central_brain.contracts import Scope
from central_brain.onboarding import SetupError
from central_brain.search import SearchFailure
from central_brain.search_v2 import ConnectorSearch
from central_brain.service_account import WireError
from central_brain.setup_v2 import Destination
from central_brain.transport import ConnectionNeedsAttention
from cloud_fixture import ACCOUNT, CLOUD, Cloud

FINDING = 'Repeated verification gave the same result.'


class InventoryTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory()))

    def related(self, cloud, *, seconds=45, brief=FINDING):
        search = ConnectorSearch(cloud.config, Scope.bind(self.home, cloud.target), cloud.client(), None, for_write=True)
        return search.brain_related(brief, monotonic() + seconds, 3)

    def test_every_inventory_size_is_read_completely_although_cursor_pages_report_start_zero(self):
        for count in (0, 1, 25, 26, 50, 51, 300):
            with self.subTest(count=count):
                cloud = Cloud()
                cloud.seed(count)
                starts = []
                cloud.search_reply = lambda params, reply: starts.append((params.get('cursor'), reply['start'])) or reply
                self.assertEqual(self.related(cloud, brief='Seeded item number0 is somewhere else.'),
                                 () if count == 0 else tuple(str(20000 + number) for number in range(min(count, 3))))
                self.assertTrue(all(start == 0 for _, start in starts))
                self.assertEqual(sum(cursor is None for cursor, _ in starts), 1)

    def test_repeated_page_with_a_matching_total_is_still_refused(self):
        cloud = Cloud()
        cloud.seed(400)
        first = {}

        def repeat(params, reply):
            first.setdefault('results', reply['results'])
            # Same rows again, but the total, size and cursor chain all look right.
            return reply | {'results': first['results'], 'size': len(first['results'])}

        cloud.search_reply = repeat
        with self.assertRaises((SetupError, SearchFailure)):
            self.related(cloud)
        self.assertEqual(cloud.created(), [])

    def test_first_page_still_has_to_start_at_zero(self):
        cloud = Cloud()
        cloud.search_reply = lambda params, reply: reply | {'start': 25}
        with self.assertRaisesRegex(SetupError, 'Incomplete or inconsistent CQL results'):
            Destination(cloud.client(), cloud.target).search_page('', limit=25, start=0)

    def test_total_cursor_and_size_are_still_checked_on_cursor_pages(self):
        cases = {
            'total changed': lambda reply: reply | {'totalSize': reply['totalSize'] + 1},
            'size mismatch': lambda reply: reply | {'size': reply['size'] - 1},
            'cursor missing': lambda reply: reply | {'_links': {'base': reply['_links']['base']}},
            'foreign space': lambda reply: reply | {'results': [
                {'content': row['content'] | {'space': {'id': '2', 'key': 'XX'}}} for row in reply['results']]},
        }
        for name, change in cases.items():
            with self.subTest(name=name):
                cloud = Cloud()
                cloud.seed(300)
                cloud.search_reply = lambda params, reply, change=change: change(reply) if 'cursor' in params else reply
                with self.assertRaisesRegex(SearchFailure, '^incomplete_search$'):
                    self.related(cloud)

    def test_five_hundred_pages_need_one_read_each_and_no_repeated_identity_checks(self):
        cloud = Cloud()
        cloud.seed(500)
        self.related(cloud)
        self.assertEqual(cloud.kinds, {'token': 1, 'tenant': 2, 'user': 2, 'space': 1, 'search': 5, 'page': 500})

    def test_labels_are_listed_separately_unless_the_page_read_proves_them_complete(self):
        for change, listed in ((lambda labels: labels, 0), (lambda labels: labels | {'meta': {'hasMore': True}}, 30),
                               (lambda labels: labels | {'meta': None}, 30), (lambda labels: None, 30),
                               (lambda labels: labels | {'_links': {'next': '/wiki/api/v2/pages/1/labels?cursor=x'}}, 30)):
            with self.subTest(listed=listed):
                cloud = Cloud()
                cloud.seed(30)
                read = cloud._page
                cloud._page = lambda *args, read=read, change=change: (
                    lambda page: page | {'labels': change(page['labels'])})(read(*args))
                self.related(cloud)
                self.assertEqual(cloud.kinds['labels'], listed)

    def test_embedded_labels_still_have_to_confirm_the_managed_label(self):
        cloud = Cloud()
        cloud.seed(30)
        listing = cloud._rows
        cloud._rows = lambda page_id: [] if page_id == '20017' else listing(page_id)
        with self.assertRaisesRegex(SearchFailure, '^incomplete_search$'):
            self.related(cloud)

    def test_batch_rejects_an_account_or_tenant_that_changed_before_it_ended(self):
        for field, value in (('account', 'other-account'), ('cloud', 'other-cloud')):
            with self.subTest(field=field):
                cloud = Cloud()
                cloud.seed(30)
                cloud.search_reply = lambda params, reply: setattr(cloud, field, value) or reply
                with self.assertRaisesRegex(SearchFailure, '^connection_needs_attention$'):
                    self.related(cloud)
        self.assertEqual((ACCOUNT, CLOUD), ('fixture-account', 'fixture-cloud'))

    def test_every_new_token_is_checked_against_the_account_before_it_reads(self):
        cloud = Cloud()
        cloud.seed(30)
        cloud.search_reply = lambda params, reply: cloud.revoked.add('fixture-1') or reply
        self.related(cloud)
        # First token, replacement token inside the batch, closing check.
        self.assertEqual((cloud.grants, cloud.kinds['user'] >= 3), (2, True))
        cloud = Cloud()
        cloud.seed(30)
        cloud.search_reply = lambda params, reply: cloud.revoked.add('fixture-1') or setattr(cloud, 'account', 'other') or reply
        with self.assertRaisesRegex(SearchFailure, '^connection_needs_attention$'):
            self.related(cloud)

    def test_batch_scope_ends_with_the_batch(self):
        cloud = Cloud()
        client = cloud.client()
        with client.verified_reads():
            client.read('GET_SPACE_BY_ID', {'id': '1'})
            client.read('GET_SPACE_BY_ID', {'id': '1'})
        self.assertEqual((cloud.kinds['tenant'], cloud.kinds['user']), (2, 2))
        client.read('GET_SPACE_BY_ID', {'id': '1'})
        self.assertEqual((cloud.kinds['tenant'], cloud.kinds['user']), (3, 3))

    def test_batch_does_not_hide_a_failed_read_or_a_denied_token(self):
        for error, expected in ((WireError(500), 'read_unavailable'), (WireError(403), 'connection_needs_attention')):
            with self.subTest(expected=expected):
                cloud = Cloud()
                cloud.seed(30)
                cloud.faults.append(('page', 'before', error))
                with self.assertRaisesRegex(Exception, expected):
                    self.related(cloud)

    def test_limit_is_reported_by_name_and_early(self):
        cloud = Cloud()
        cloud.seed(501)
        with self.assertRaisesRegex(SearchFailure, '^inventory_limit_reached$'):
            self.related(cloud)
        self.assertEqual((cloud.kinds['search'], cloud.kinds['page']), (1, 0))
        search = ConnectorSearch(cloud.config, Scope.bind(self.home, cloud.target), cloud.client(), None, for_write=True)
        self.assertIsNone(search.inventory_total)
        with self.assertRaises(SearchFailure):
            search.brain_related(FINDING, monotonic() + 45, 3)
        self.assertEqual(search.inventory_total, 501)

    def test_mutation_guard_ignores_a_read_batch(self):
        cloud = Cloud()
        client = cloud.client()
        with client.verified_reads():
            cloud.account = 'other-account'
            with self.assertRaises(ConnectionNeedsAttention):
                client.write(cloud.binding, 'ADD_CONTENT_LABEL', {'id': '11', 'labels': []}, verify=lambda reply: reply)
            cloud.account = ACCOUNT
        self.assertEqual(cloud.kinds['label'], 0)


if __name__ == '__main__':
    unittest.main()
