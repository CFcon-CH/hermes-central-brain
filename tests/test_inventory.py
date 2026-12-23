"""The complete managed-page inventory against the measured Confluence pagination."""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import unittest

from central_brain.contracts import Scope
from central_brain.onboarding import SetupError
from central_brain.search import SearchFailure
from central_brain.search_v2 import ConnectorSearch
from central_brain.setup_v2 import Destination
from cloud_fixture import Cloud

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


if __name__ == '__main__':
    unittest.main()
