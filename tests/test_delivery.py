"""No silent loss: a package stays open until every finding has a verified result."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import re
import unittest
from unittest.mock import patch

from board_fixture import FINDINGS, BrainCase, Killed
from central_brain import activity, brain_publication as brain, delivery, watch
from central_brain.observation_runtime import RESERVATION_SECONDS, Journal
from central_brain.service_account import WireError

FAILED_READ = ('search', 'before', WireError(500))


class DeliveryTest(BrainCase):
    def test_verified_package_closes_the_card(self):
        card = self.card(*FINDINGS)
        *results, closed = self.run_card(card, 3)
        self.assertEqual([result['result'] for result in results], ['written'] * 3)
        self.assertEqual((closed, self.board.task(card).status), ('closed', 'done'))
        self.assertEqual(len(self.cloud.created()), 3)

    def test_failed_write_reports_the_real_reason_and_keeps_the_card_open(self):
        card = self.card()
        self.cloud.faults.append(FAILED_READ)
        with self.assertLogs(brain.__name__, 'WARNING') as logs:
            result, closed = self.run_card(card)
        self.assertEqual((result['result'], result['reason']), ('failed', 'read_unavailable'))
        self.assertIn('read_unavailable', logs.output[0])
        self.assertIn('read_unavailable', closed)
        task = self.board.task(card)
        self.assertEqual((task.status, task.completed_at), ('scheduled', None))
        self.assertIn(FINDINGS[0], task.body)
        self.assertGreater(task.scheduled_until, self.now)
        row = self.history()[0]
        self.assertEqual((row['result'], row['reason']), ('failed', 'read_unavailable'))

    def history(self):
        path = self.home / 'central-brain' / 'activity.json'
        return json.loads(path.read_text(encoding='utf-8'))['writes']

    def test_unverifiable_inventory_is_named_instead_of_publication_unconfirmed(self):
        self.cloud.seed(30)
        self.cloud.search_reply = lambda params, reply: reply | {'totalSize': reply['totalSize'] + 1}
        result, _ = self.run_card(self.card())
        self.assertEqual(result['reason'], 'incomplete_search')
        self.assertEqual(self.cloud.created(), [])

    def inventory(self, count, window):
        """Managed pages that arrive in windows, and a record of what each reply claimed."""
        self.cloud.seed(count)
        self.cloud.search_window = window
        seen = []

        def record(params, reply):
            if 'label = "cb-managed"' in params['cql']:
                seen.append(('cursor' in params, reply['start'], [row['content']['id'] for row in reply['results']]))
            return reply

        self.cloud.search_reply = record
        return seen

    def test_second_result_page_that_says_start_zero_and_has_new_pages_is_saved(self):
        for count, window in ((25, 25), (26, 25), (30, 25), (50, 25), (51, 25), (60, 25), (150, 100), (260, 100)):
            with self.subTest(count=count, window=window):
                self.setUp()
                seen = self.inventory(count, window)
                result, closed = self.run_card(self.card())
                self.assertEqual((result['result'], closed), ('written', 'closed'))
                self.assertEqual([start for _, start, _ in seen], [0] * -(-count // window))
                self.assertEqual(len({page for _, _, pages in seen for page in pages}), count)
                self.assertEqual((len(self.cloud.created()), self.cloud.kinds['create']), (1, 1))

    def test_second_result_page_that_says_start_25_and_repeats_the_first_stops_before_any_write(self):
        # 26 pages: measured, 25 + 25 rows for a total of 26. 50 pages: every count fits, only the page IDs repeat.
        for count, start, reason in ((26, 25, 'incomplete_search'), (50, 25, 'confluence_response_invalid'),
                                     (50, 0, 'confluence_response_invalid')):
            for topic in ({}, {'topic': 'verification'}):
                with self.subTest(count=count, start=start, topic=topic):
                    self.setUp()
                    self.inventory(count, 25)
                    first, repeated = [], []

                    def repeat(params, reply):
                        if 'cursor' not in params:
                            first.append(reply)
                            return reply
                        repeated.append(True)
                        return reply | {'results': first[0]['results'], 'size': 25, 'start': start}

                    self.cloud.search_reply = repeat
                    card = self.card()
                    result, closed = self.worker(card, lambda: self.publish(**topic), self.close)
                    self.assertEqual(result, {'result': 'failed', 'reason': reason})
                    self.assertTrue(repeated)
                    self.assertIn(reason, closed)
                    self.assertEqual(self.board.task(card).status, 'scheduled')
                    self.assertEqual([self.cloud.kinds[kind] for kind in ('create', 'update', 'label')], [0, 0, 0])
                    self.assertEqual(delivery.ledger().choice(self.package(card).digests[0], 'open'),
                                     'open', 'Nothing was sent, so the choice is still open')

    def test_every_closing_tool_is_held_while_a_finding_is_unconfirmed(self):
        for number, tool in enumerate(('kanban_complete', 'kanban_block', 'kanban_schedule', 'kanban_request_review')):
            with self.subTest(tool=tool):
                card = self.card(key='abcd'[number])
                self.cloud.faults.append(FAILED_READ)
                self.worker(card, self.publish, lambda tool=tool: self.close(tool))
                self.assertEqual(self.board.task(card).status, 'scheduled')

    def test_retry_intervals_grow_are_bounded_and_end_without_losing_the_package(self):
        card = self.card()
        waits = []
        for _ in delivery.RETRY_DELAYS:
            self.cloud.faults.append(FAILED_READ)
            self.run_card(card)
            waits.append(round(self.board.task(card).scheduled_until - self.now))
            self.now = self.board.task(card).scheduled_until + 1
            self.assertEqual(self.board.tick(), 1)
        self.assertEqual(tuple(waits), tuple(delay + 1 for delay in delivery.RETRY_DELAYS), 'Never woken before the finding is due')
        self.assertEqual(sorted(waits), waits)
        self.cloud.faults.append(FAILED_READ)
        self.run_card(card)
        task = self.board.task(card)
        self.assertEqual((task.status, task.scheduled_until), ('scheduled', None))
        self.assertIn(FINDINGS[0], task.body)

    def test_retry_after_recovery_writes_once_and_closes(self):
        card = self.card(*FINDINGS[:2])
        self.cloud.faults.append(FAILED_READ)
        first, second, closed = self.run_card(card, 2)
        self.assertEqual((first['result'], second['result']), ('failed', 'written'))
        self.assertIn('1 von 2', closed)
        self.now += delivery.RETRY_DELAYS[0] + 1
        self.board.tick()
        first, second, closed = self.run_card(card, 2)
        self.assertEqual((first['result'], second['reason'], closed), ('written', 'already_published', 'closed'))
        self.assertEqual(sorted(page['title'] for page in self.cloud.created()),
                         sorted(text.rstrip('.') for text in FINDINGS[:2]))

    def test_one_attempt_per_date_also_within_one_run_and_none_after_the_last(self):
        """From the review: eight failures in one run used up every attempt, without any wait between them."""
        card = self.card()
        for number, delay in enumerate((*delivery.RETRY_DELAYS, None), 1):
            self.cloud.faults[:] = [FAILED_READ]
            first, *others, closed = self.worker(card, *[self.publish] * 9, self.close)
            self.assertEqual(first['reason'], 'read_unavailable')
            self.assertEqual(others, [{'result': 'not_due', 'reason': 'publication_not_due'}] * 8)
            row, = self.states(card)
            self.assertEqual((row['number'], row['due']), (number, delay and self.now + delay))
            self.assertIn(f'Versuch {number})', closed)
            if delay:  # Whoever wakes the card early changes nothing.
                self.now += delay - 1
                self.wake(card)
                early, parked = self.worker(card, self.publish, self.close)
                self.assertEqual((early['result'], self.states(card)), ('not_due', [row]))
                self.assertIn(f'Versuch {number})', parked, 'Not asked to send what the gate refuses')
                self.now += 2
                self.board.tick()
        self.assertIn('Kein weiterer automatischer Termin', closed)
        self.assertEqual((self.cloud.created(), self.cloud.kinds['create']), ([], 0))
        self.now += 90_000
        self.wake(card)
        self.assertEqual(self.worker(card, self.publish, self.close)[0]['result'], 'not_due')
        self.assertEqual(self.status()['overdue'][0]['reason'], 'read_unavailable')

    def put(self, card, **values):
        with closing(self.board.connect()) as db, db:
            db.execute(f'UPDATE tasks SET {", ".join(name + "=?" for name in values)} WHERE id=?', (*values.values(), card))

    def package(self, card):
        return delivery.packages()[self.board.task(card).idempotency_key]

    def states(self, card):
        return list(self.package(card).waiting.values())

    def status(self):
        return watch.status(self.cloud.target)

    def test_not_due_is_no_refusal_and_no_failure(self):
        card = self.card()
        self.cloud.faults.append(FAILED_READ)
        failure = self.worker(card, self.publish, self.publish, self.publish)[-1]
        self.assertEqual(failure['result'], 'not_due')
        self.assertEqual((self.status()['waiting'], self.status()['declined'], self.status()['last_failure']['reason']), (1, [], 'read_unavailable'))
        self.assertEqual(len([row for row in self.history() if row['result'] == 'failed']), 1)

    def test_shortest_wait_is_longer_than_any_publication_may_run(self):
        self.assertGreater(delivery.RETRY_DELAYS[0], RESERVATION_SECONDS)

    def test_simultaneous_calls_get_one_attempt(self):
        book = delivery.ledger()
        with ThreadPoolExecutor(8) as pool:
            numbers = list(pool.map(lambda _: book.begin('key', 'digest'), range(16)))
        self.assertEqual(sorted(filter(None, numbers)), [1])

    def test_late_failure_changes_nothing_and_a_late_page_always_counts(self):
        book, finding = delivery.ledger(), ('key', 'digest')
        late = book.begin(*finding)
        self.now += delivery.RETRY_DELAYS[0]
        self.assertEqual(book.begin(*finding), late + 1)
        book.fail(*finding, late, 'timeout')
        self.assertIsNone(book.waiting({'key': ['digest']})['key']['digest']['failed_at'])
        book.confirm(*finding, 1, '12', seen=False)
        book.confirm(*finding, 1, '13', seen=False)
        self.assertEqual((book.outcome(*finding)['page_id'], book.waiting({'key': ['digest']})), ('12', {'key': {}}))
        self.now += 90_000
        self.assertIsNone(book.begin(*finding), 'Settled for good')

    def test_outcome_needs_a_page_unless_the_finding_was_declined(self):
        book = delivery.ledger()
        with self.assertRaisesRegex(brain.ObservationError, 'publication_journal_unavailable'):
            book.confirm('key', 'digest', 1, None, seen=False)
        self.assertEqual(len(book.waiting({'key': ['digest']})['key']), 1)

    def test_lost_create_reply_is_reconciled_without_a_second_page(self):
        for error in (WireError(0), WireError(500), WireError(200)):
            for lag in (False, True):
                with self.subTest(status=error.status, index_lag=lag):
                    self.setUp()
                    card = self.card()
                    self.cloud.faults.append(('create', 'after', error))
                    result, _ = self.run_card(card)
                    self.assertEqual(result['result'], 'failed')
                    self.assertIn(result['reason'], ('publication_reconciliation_required', 'publication_author_unverified'))
                    page, = self.cloud.created()
                    self.assertEqual(self.cloud.labels[page['id']], set())
                    if lag:  # The search index does not know the page yet; the direct title read does.
                        self.cloud.unindexed.add(page['id'])
                    self.now += delivery.RETRY_DELAYS[0] + 1
                    self.board.tick()
                    result, closed = self.run_card(card)
                    self.assertEqual((result['result'], result['page_id'], closed), ('written', page['id'], 'closed'))
                    self.assertEqual(len(self.cloud.created()), 1)
                    self.assertLessEqual({'cb-managed', 'type-observation', 'cb-state-1-assumed'}, self.cloud.labels[page['id']])
                    self.assertFalse(Journal(self.home).suspended(self.generation))

    def test_create_that_never_landed_is_sent_again_only_after_the_other_writer_must_be_done(self):
        card = self.card()
        self.cloud.faults.append(('create', 'before', WireError(0)))
        self.assertEqual(self.run_card(card)[0]['reason'], 'publication_reconciliation_required')
        self.assertEqual(self.cloud.created(), [])
        # A person sends it again at once; a possibly running writer still owns the reservation.
        self.now += 5
        watch.resend()
        self.assertEqual(self.run_card(card)[0]['reason'], 'publication_in_progress')
        self.assertEqual(self.cloud.created(), [])
        self.now += delivery.RETRY_DELAYS[0] + 1
        self.board.tick()
        result, closed = self.run_card(card)
        self.assertEqual((result['result'], closed, len(self.cloud.created())), ('written', 'closed', 1))

    def wake(self, card):
        db = self.board.connect()
        self.addCleanup(db.close)
        self.assertTrue(self.board.unblock_task(db, card))

    def test_lost_label_reply_is_finished_without_a_second_page(self):
        for moment in ('before', 'after'):
            with self.subTest(moment=moment):
                self.setUp()
                card = self.card()
                self.cloud.faults.append(('label', moment, WireError(0)))
                self.assertEqual(self.run_card(card)[0]['result'], 'failed')
                self.now += delivery.RETRY_DELAYS[0] + 1
                self.board.tick()
                result, closed = self.run_card(card)
                self.assertEqual((result['result'] in ('written', 'skipped'), closed), (True, 'closed'))
                page, = self.cloud.created()
                self.assertIn('cb-managed', self.cloud.labels[page['id']])

    def test_retry_may_choose_another_node_for_the_page_it_already_created(self):
        self.cloud.pages['12'] = self.cloud.pages['11'] | {'id': '12', 'title': 'Kherep'}
        self.cloud.labels['12'] = set()
        self.cloud.target.nodes['Kherep'] = '12'
        card = self.card()
        self.cloud.faults.append(('create', 'after', WireError(0)))
        self.run_card(card)
        self.now += delivery.RETRY_DELAYS[0] + 1
        self.board.tick()
        result, closed = self.worker(card, lambda: self.publish(node='Kherep'), self.close)
        self.assertEqual((result['result'], closed, len(self.cloud.created())), ('written', 'closed', 1))

    def test_second_machine_with_the_same_package_finds_the_page(self):
        self.assertEqual(self.run_card(self.card())[0]['result'], 'written')
        first = self.cloud
        self.setUp()  # Another home, board and journal; the same Confluence.
        self.cloud = first
        result, closed = self.run_card(self.card())
        self.assertEqual((result['reason'], closed, len(first.created())), ('already_published', 'closed', 1))

    def test_simultaneous_create_on_two_machines_leaves_one_page(self):
        card = self.card()
        self.cloud.faults.append(('create', 'after', WireError(400)))  # The other machine won between lookup and create.
        self.assertEqual(self.run_card(card)[0]['result'], 'failed')
        self.now += delivery.RETRY_DELAYS[0] + 1
        self.board.tick()
        self.assertEqual(self.run_card(card)[1], 'closed')
        self.assertEqual(len(self.cloud.created()), 1)

    def test_unlabelled_page_of_another_author_is_never_adopted(self):
        card = self.card()
        self.cloud.faults.append(('create', 'after', WireError(0)))
        self.run_card(card)
        page, = self.cloud.created()
        page['authorId'] = page['version']['authorId'] = 'someone-else'
        self.now += delivery.RETRY_DELAYS[0] + 1
        self.board.tick()
        result, _ = self.run_card(card)
        self.assertEqual((result['result'], result['reason']), ('failed', 'not_a_current_managed_topic'))
        self.assertEqual(self.cloud.labels[page['id']], set())

    def test_rejected_token_and_renewed_credentials(self):
        card = self.card()
        self.cloud.revoked.add('fixture-1')  # Expired early: one 401, then a fresh grant in the same call.
        self.assertEqual(self.run_card(card), [{'result': 'written', 'reason': 'published', 'page_id': '1000'}, 'closed'])
        card = self.card(FINDINGS[1], key='b')
        self.cloud.credentials_valid = False
        result, closed = self.run_card(card)
        self.assertEqual(result['reason'], 'token_unavailable')
        self.assertNotRegex(json.dumps(result) + closed, 'fixture-[0-9]')
        self.assertEqual(self.board.task(card).status, 'scheduled')
        self.cloud.credentials_valid = True
        self.now += delivery.RETRY_DELAYS[0] + 1
        self.board.tick()
        self.assertEqual(self.run_card(card)[1], 'closed')
        self.assertEqual(len(self.cloud.created()), 2)

    def test_hold_that_needs_a_person_is_not_released_by_a_retry(self):
        card = self.card()
        self.cloud.account = 'other-account'
        self.assertEqual(self.run_card(card)[0]['reason'], 'connection_binding_mismatch')
        self.cloud.account = 'fixture-account'
        for _ in range(2):
            self.now += 90_000
            self.board.tick()
            self.assertEqual(self.run_card(card)[0]['reason'], 'brain_publication_paused')
        self.assertEqual(self.cloud.created(), [])
        self.generation = 'applied-again'
        self.now += 90_000
        self.board.tick()
        self.assertEqual(self.run_card(card)[1], 'closed')

    def test_hold_recorded_by_an_older_version_still_needs_check_and_apply(self):
        Journal(self.home).suspend(self.generation)
        self.assertEqual(self.run_card(self.card())[0]['reason'], 'brain_publication_paused')
        self.assertEqual(self.cloud.kinds['create'], 0)

    def retry(self, card, *steps):
        """The board's timer wakes the parked card for its next run."""
        self.now += delivery.RETRY_DELAYS[-1] + 1
        self.board.tick()
        return self.worker(card, *steps, self.close)

    def holding(self, text=FINDINGS[0]):
        """Titles of all pages that carry a finding, labelled or not."""
        return sorted(page['title'] for page in self.cloud.pages.values() if text in page['body']['storage']['value'])

    def test_unclear_create_keeps_its_page_when_the_model_chooses_differently(self):
        own, wiki = FINDINGS[0].rstrip('.'), 'Central Brain wiki: '
        for first, second, title in (({'topic': 'verification'}, {}, wiki + 'verification'),
                                     ({'topic': 'verification'}, {'topic': 'result'}, wiki + 'verification'),
                                     ({}, {'topic': 'verification'}, own)):
            for landed in ('after', 'before'):
                for lag in (False, True):
                    with self.subTest(first=first, second=second, landed=landed, index_lag=lag):
                        self.setUp()
                        card = self.card()
                        self.cloud.faults.append(('create', landed, WireError(0)))
                        result, _ = self.worker(card, lambda: self.publish(**first), self.close)
                        self.assertEqual(result['result'], 'failed')
                        self.cloud.unindexed.update(page['id'] for page in self.cloud.created() if lag)
                        result, closed = self.retry(card, lambda: self.publish(**second))
                        self.assertEqual((result['result'], closed, self.holding()), ('written', 'closed', [title]))
                        page, = self.cloud.created()
                        self.assertIn('type-wiki' if title.startswith(wiki) else 'type-observation', self.cloud.labels[page['id']])

    def test_unclear_wiki_merge_keeps_its_page_when_the_model_chooses_differently(self):
        self.worker(self.card(FINDINGS[1], key='b'), lambda: self.publish(topic='export'), self.close)
        other = 'The export repeats every verification step.'
        for landed in ('after', 'before'):
            with self.subTest(landed=landed):
                text = other.replace('every', 'each') if landed == 'before' else other
                card = self.card(text, key='cd'[landed == 'before'])
                self.cloud.faults.append(('update', landed, WireError(0)))
                result, _ = self.worker(card, lambda: self.publish(topic='export'), self.close)
                self.assertEqual(result['result'], 'failed')
                result, closed = self.retry(card, self.publish)
                self.assertIn(result['result'], ('written', 'skipped'))
                self.assertEqual((closed, self.holding(text)), ('closed', ['Central Brain wiki: export']))

    def test_choice_stays_open_until_a_write_may_have_been_sent(self):
        card = self.card()
        self.cloud.faults.append(FAILED_READ)
        self.worker(card, lambda: self.publish(topic='verification'), self.close)
        result, closed = self.retry(card, self.publish)
        self.assertEqual((result['result'], closed, self.holding()), ('written', 'closed', [FINDINGS[0].rstrip('.')]))

    def test_second_machine_with_another_choice_finds_the_same_page(self):
        for first in self.CHOICES:
            for second in self.CHOICES:
                for reply in ('received', 'lost'):
                    with self.subTest(first=first, second=second, reply=reply):
                        self.setUp()
                        if reply == 'lost':
                            self.cloud.faults.append(('create', 'after', WireError(0)))
                        self.worker(self.card(), lambda: self.publish(**first), self.close)
                        cloud, title = self.cloud, self.holding()
                        self.assertEqual(len(title), 1)
                        self.setUp()  # Another home, board and ledger; the same Confluence.
                        self.cloud = cloud
                        result, closed = self.worker(self.card(), lambda: self.publish(**second), self.close)
                        self.assertEqual((result['reason'], closed), (
                            'already_published' if reply == 'received' else 'published', 'closed'))
                        self.assertEqual(self.holding(), title)

    CHOICES = ({}, {'topic': 'verification'}, {'topic': 'result'})

    def test_another_card_on_this_machine_never_makes_a_second_page(self):
        for first in self.CHOICES:
            for second in self.CHOICES:
                for reply in ('received', 'lost'):
                    with self.subTest(first=first, second=second, reply=reply):
                        self.setUp()
                        if reply == 'lost':
                            self.cloud.faults.append(('create', 'after', WireError(0)))
                        self.worker(self.card(), lambda: self.publish(**first), self.close)
                        self.cloud.unindexed.update(page['id'] for page in self.cloud.created())
                        title, = self.holding()
                        result, closed = self.worker(self.card(key='b'), lambda: self.publish(**second), self.close)
                        self.assertEqual((result['result'], closed, self.holding()),
                                         ('written' if reply == 'lost' else 'skipped', 'closed', [title]))

    def test_second_machine_needs_no_search_index_for_an_observation_or_the_same_topic(self):
        # The remaining cases, a new wiki page and another choice, are the gap described in OBSERVATION-WRITER.md.
        for first, second in [({}, second) for second in self.CHOICES] + [(topic, topic) for topic in self.CHOICES[1:]]:
            for reply in ('received', 'lost'):
                with self.subTest(first=first, second=second, reply=reply):
                    self.setUp()
                    if reply == 'lost':
                        self.cloud.faults.append(('create', 'after', WireError(0)))
                    self.worker(self.card(), lambda: self.publish(**first), self.close)
                    cloud = self.cloud
                    cloud.unindexed.update(page['id'] for page in cloud.created())
                    self.setUp()  # Another home, board and ledger; the same Confluence.
                    self.cloud = cloud
                    self.assertEqual(self.worker(self.card(), lambda: self.publish(**second), self.close)[1], 'closed')
                    self.assertEqual(len(self.holding()), 1)

    def test_two_runs_with_different_choices_cannot_both_write(self):
        book = delivery.Ledger(self.home)
        book.choose('d' * 64, 'first')
        book.choose('d' * 64, 'first')
        for topic in (None, 'second'):
            self.assertEqual(book.choice('d' * 64, topic), 'first')
            with self.assertRaisesRegex(brain.ObservationError, 'publication_in_progress'):
                book.choose('d' * 64, topic)

    def test_finding_that_reads_like_a_wiki_title_is_still_an_observation(self):
        text = 'Central Brain wiki: merges keep every earlier fact.'
        result, again, closed = self.worker(self.card(text), self.publish, self.publish, self.close)
        self.assertEqual((result['result'], again['reason'], closed), ('written', 'already_published', 'closed'))
        self.assertIn('type-observation', self.cloud.labels[result['page_id']])

    def test_one_finding_stays_on_one_page_when_it_is_published_twice_on_purpose(self):
        first, second, closed = self.worker(self.card(), self.publish, lambda: self.publish(topic='verification'), self.close)
        self.assertEqual((first['result'], second['reason'], closed), ('written', 'already_published', 'closed'))
        self.assertEqual(first['page_id'], second['page_id'])
        self.assertEqual(len(self.cloud.created()), 1)

    def test_older_proof_does_not_close_a_card_whose_own_publish_failed(self):
        self.assertEqual(self.run_card(self.card())[1], 'closed')
        self.cloud.credentials_valid = False
        second = self.card(key='b')
        result, closed = self.run_card(second)
        self.assertEqual(result, {'result': 'failed', 'reason': 'token_unavailable'})
        self.assertIn('token_unavailable', closed)
        self.assertEqual(self.board.task(second).status, 'scheduled')
        self.cloud.credentials_valid = True
        result, closed = self.retry(second, self.publish)
        self.assertEqual((result['reason'], closed, len(self.cloud.created())), ('already_published', 'closed', 1))

    def test_declining_on_one_card_leaves_the_same_finding_on_another_card_open(self):
        first, second = self.card(), self.card(key='b')
        self.cloud.faults.append(FAILED_READ)
        self.run_card(first)
        self.assertEqual(self.worker(second, self.decline, lambda: self.close('kanban_block'))[1], 'closed')
        self.assertIsNotNone(delivery.gate('kanban_complete', {'task_id': first}))
        result, closed = self.retry(first, self.publish)
        self.assertEqual((result['result'], closed), ('written', 'closed'))

    def test_card_cannot_decline_what_it_already_tried_to_publish(self):
        saved, failed = self.card(), self.card(FINDINGS[1], key='b')
        written, refused, closed = self.worker(saved, self.publish, self.decline, self.close)
        self.assertEqual((written['result'], refused['reason'], closed), ('written', 'decline_after_publish', 'closed'))
        self.cloud.faults.append(FAILED_READ)
        _, refused, parked = self.worker(failed, self.publish, self.decline, self.close)
        self.assertEqual(refused, {'result': 'failed', 'reason': 'decline_after_publish'})
        self.assertIn('read_unavailable', parked)
        self.assertEqual(self.board.task(failed).status, 'scheduled')

    def test_result_is_never_overwritten_and_needs_no_second_request(self):
        written, again, closed = self.worker(self.card(), self.publish, lambda: (
            setattr(self.cloud, 'credentials_valid', False), self.publish())[1], self.close)
        self.assertEqual((written['result'], again['result'], again['page_id'], closed),
                         ('written', 'skipped', written['page_id'], 'closed'))

    def test_every_run_that_sends_nothing_counts_as_an_attempt(self):
        card = self.card()
        self.cloud.faults.append(FAILED_READ)
        self.run_card(card)
        waits = []
        for _ in delivery.RETRY_DELAYS[1:]:
            self.now = self.board.task(card).scheduled_until + 1
            self.board.tick()
            asked, parked = self.worker(card, self.close, self.close)
            self.assertIn('index 0', asked)
            self.assertIn('not_attempted', parked)
            waits.append(round(self.board.task(card).scheduled_until - self.now))
        self.assertEqual(tuple(waits), tuple(delay + 1 for delay in delivery.RETRY_DELAYS[1:]))

    def test_restart_with_waiting_packages_needs_nothing_but_board_and_ledger(self):
        card = self.card()
        self.cloud.faults.append(FAILED_READ)
        self.run_card(card)
        with patch.object(activity._registry, 'bindings', activity.OrderedDict()), patch.object(Journal, '_pending_holds', set()):
            self.now += delivery.RETRY_DELAYS[0] + 1
            self.board.tick()
            self.assertEqual(self.run_card(card)[1], 'closed')
        self.assertEqual(len(self.cloud.created()), 1)

    def test_begun_write_cannot_end_as_a_refusal_after_a_crash(self):
        for kind in ('create', 'label'):
            for moment in ('before', 'after'):
                for first, second in (({}, {}), ({'topic': 'verification'}, {}), ({}, {'topic': 'verification'})):
                    with self.subTest(kind=kind, moment=moment, first=first, second=second):
                        self.setUp()
                        card = self.card()
                        self.assertTrue(self.kill(card, lambda: self.publish(**first), kind, moment))
                        self.assertEqual(len(self.cloud.created()), (kind, moment) != ('create', 'before'))
                        self.reclaim(card)
                        refused, asked, parked = self.worker(card, self.decline, self.close, self.close)
                        self.assertEqual(refused, {'result': 'failed', 'reason': 'decline_after_publish'})
                        self.assertIn('index 0', asked)
                        self.assertNotIn('decline', asked)
                        self.assertIn('not_attempted', parked)
                        self.assertEqual(self.board.task(card).status, 'scheduled')
                        # Only a verified result settles it, and it completes the page the dead run had chosen.
                        result, closed = self.retry(card, lambda: self.publish(**second))
                        self.assertIn(result['result'], ('written', 'skipped'))
                        title = 'Central Brain wiki: verification' if first else FINDINGS[0].rstrip('.')
                        self.assertEqual((closed, self.board.task(card).status, self.holding()), ('closed', 'done', [title]))
                        self.assertIn('cb-managed', self.cloud.labels[result['page_id']])

    def test_begun_wiki_merge_cannot_end_as_a_refusal_after_a_crash(self):
        for moment in ('before', 'after'):
            with self.subTest(moment=moment):
                self.setUp()
                self.worker(self.card(FINDINGS[1], key='b'), lambda: self.publish(topic='export'), self.close)
                text = 'The export repeats every verification step.'
                card = self.card(text)
                self.assertTrue(self.kill(card, lambda: self.publish(topic='export'), 'update', moment))
                self.reclaim(card)
                self.assertEqual(self.worker(card, self.decline)[0]['reason'], 'decline_after_publish')
                self.reclaim(card)
                result, closed = self.worker(card, self.publish, self.close)
                self.assertIn(result['result'], ('written', 'skipped'))
                self.assertEqual((closed, self.holding(text)), ('closed', ['Central Brain wiki: export']))

    def test_begun_write_after_a_question_cannot_end_as_a_refusal(self):
        card = self.card()
        self.assertTrue(self.kill(card, lambda: (self.close(), self.publish()), 'create', 'after'))
        self.reclaim(card)
        refused, still_open = self.worker(card, self.decline, self.close)
        self.assertEqual(refused['reason'], 'decline_after_publish')
        self.assertIn('index 0', still_open)
        self.reclaim(card)
        self.assertEqual((self.run_card(card)[1], len(self.cloud.created())), ('closed', 1))

    def test_attempt_that_died_before_any_write_cannot_end_as_a_refusal_either(self):
        # The gate cannot know how far the dead run came, so it does not guess.
        card = self.card()
        self.assertTrue(self.kill(card, self.publish, 'title', 'after'))
        self.assertEqual(self.cloud.kinds['create'], 0)
        self.reclaim(card)
        self.assertEqual(self.worker(card, self.decline)[0]['reason'], 'decline_after_publish')
        self.reclaim(card)
        self.assertEqual((self.run_card(card)[1], len(self.cloud.created())), ('closed', 1))

    def test_begun_write_cannot_be_refused_on_another_card_with_the_same_finding_either(self):
        first, second = self.card(), self.card(key='b')
        self.assertTrue(self.kill(first, self.publish, 'create', 'after'))
        self.assertEqual(self.worker(second, self.decline)[0]['reason'], 'decline_after_publish')
        self.reclaim(first)
        self.assertEqual(self.worker(first, self.decline)[0]['reason'], 'decline_after_publish')
        self.reclaim(second)
        self.assertEqual((self.run_card(second)[1], len(self.cloud.created())), ('closed', 1))
        self.assertIsNotNone(delivery.gate('kanban_complete', {'task_id': first}), 'Every package needs its own proof')

    def test_refusal_on_another_card_settles_only_that_one(self):
        first, second = self.card(), self.card(key='b')
        self.assertEqual(self.worker(second, self.decline, lambda: self.close('kanban_block'))[1], 'closed')
        self.assertEqual(self.status()['waiting'], 1)
        self.assertEqual((self.run_card(first)[1], len(self.cloud.created())), ('closed', 1))

    def test_worker_killed_at_any_request_never_loses_or_doubles_a_finding(self):
        kinds = ('tenant', 'user', 'space', 'search', 'page', 'title', 'labels', 'create', 'label')
        for kind in kinds:
            for moment in ('before', 'after'):
                for skip in range(3):
                    with self.subTest(kind=kind, moment=moment, occurrence=skip):
                        self.setUp()
                        card = self.card()
                        self.kill(card, self.publish, kind, moment, skip)
                        for _ in range(3):  # The dispatcher reclaims the dead run and tries again.
                            db = self.board.connect()
                            if self.board.task(card).status == 'running':
                                self.board._move(db, card, ('running',), status='ready')
                            db.close()
                            self.now += 1000
                            self.board.tick()
                            if self.run_card(card)[1] == 'closed':
                                break
                        self.assertEqual(self.board.task(card).status, 'done')
                        self.assertEqual(len(self.cloud.created()), 1)

    def test_untried_finding_is_asked_for_once_and_then_parked(self):
        card = self.card(*FINDINGS[:2])
        first, asked, parked = self.worker(card, self.publish, self.close, self.close)
        self.assertEqual(first['result'], 'written')
        self.assertIn('index 1', asked)
        self.assertIn('decline', asked)
        self.assertIn('not_attempted', parked)
        self.assertEqual(self.board.task(card).status, 'scheduled')

    def test_worker_that_cannot_read_confluence_has_no_way_to_close_the_card(self):
        """Seen on a real board: no read tools, so the worker wrote a draft into a comment and closed the card."""
        for tool in ('kanban_complete', 'kanban_block'):
            with self.subTest(tool=tool):
                self.setUp()
                card = self.card(*FINDINGS)
                *refused, asked, parked = self.worker(
                    card, *[lambda index=index: self.decline(index, 'not_verifiable') for index in range(3)],
                    lambda: self.close(tool), lambda: self.close(tool))
                self.assertEqual(refused, [{'result': 'failed', 'reason': 'invalid_brain_selection'}] * 3)
                self.assertIn('index 0, index 1, index 2', asked)
                self.assertIn('Lesewerkzeuge', asked)
                self.assertIn('not_attempted', parked)
                self.assertEqual(self.board.task(card).status, 'scheduled')
                self.now = self.board.task(card).scheduled_until + 1
                self.board.tick()
                self.assertEqual(self.run_card(card, 3)[-1], 'closed')
                self.assertEqual(len(self.cloud.created()), 3)
        self.assertNotIn('not_verifiable', json.dumps(brain.SCHEMA))

    def test_brain_can_decline_a_finding_but_never_finish_the_card_with_it(self):
        card = self.card(*FINDINGS[:2])
        written, declined, refused, again, blocked = self.worker(
            card, self.publish, lambda: self.decline(1), self.close, self.close, lambda: self.close('kanban_block'))
        self.assertEqual((written['result'], blocked), ('written', 'closed'))
        for message in (refused, again):
            self.assertIn('index 1', message)
            self.assertNotIn('index 0', message)
            self.assertIn('kanban_block', message)
        self.assertEqual((self.board.task(card).status, self.board.task(card).block_kind), ('blocked', 'needs_input'))
        self.assertEqual(declined, {'result': 'declined', 'reason': 'declined_not_durable'})
        self.assertEqual(self.history()[0]['reason'], 'declined_not_durable')
        for args in ({'index': 0, 'decline': 'because'}, {'index': 9, 'decline': 'not_durable'},
                     {'index': 0, 'decline': 'not_durable', 'node': 'Operations'}):
            with self.subTest(args=args):
                card = self.card(FINDINGS[2], key='bcd'[len(args) - 2] if 'node' in args else 'be'[args['index'] > 0])
                refused, = self.worker(card, lambda args=args: json.loads(brain.handle(args)))
                self.assertEqual(refused, {'result': 'failed', 'reason': 'invalid_brain_selection'})

    def test_refusal_is_final_and_a_person_closes_the_card(self):
        card = self.card()
        self.worker(card, self.decline, lambda: self.close('kanban_block'))
        self.wake(card)
        result, refused, _ = self.worker(card, self.publish, self.close, lambda: self.close('kanban_block'))
        self.assertEqual(result, {'result': 'failed', 'reason': 'already_declined'})
        self.assertIn('kanban_block', refused)
        self.assertEqual((self.cloud.created(), self.status()['waiting']), ([], 0))
        self.profile = 'default'
        self.assertIsNone(delivery.gate('kanban_complete', {'task_id': card}))

    def test_wrong_arguments_do_not_count_as_a_delivery_failure(self):
        card = self.card()
        wrong, right, closed = self.worker(card, lambda: self.publish(topic='Not a slug'), self.publish, self.close)
        self.assertEqual((wrong['reason'], right['result'], closed), ('invalid_wiki_topic', 'written', 'closed'))

    def test_card_cannot_be_closed_early_from_another_session(self):
        card = self.card()
        self.assertIn('kein bestätigtes Ergebnis', self.close(task_id=card))
        self.profile = 'default'
        self.assertIn('kein bestätigtes Ergebnis', self.close(task_id=card))
        self.assertIsNone(delivery.gate(tool_name='kanban_block', args={'task_id': card}))
        self.assertEqual(self.board.task(card).status, 'ready')

    def test_gate_ignores_other_tools_and_ordinary_cards(self):
        db = self.board.connect()
        self.addCleanup(db.close)
        other = self.board.create_task(db, title='Ordinary', body='text', assignee='default', workspace_kind='scratch', idempotency_key=None)
        self.assertIsNone(delivery.gate(tool_name='terminal', args={'task_id': other}))
        self.assertIsNone(delivery.gate(tool_name='kanban_complete', args={'task_id': other}))
        self.assertIsNone(delivery.gate(tool_name='kanban_complete', args={}))
        self.assertIsNone(delivery.gate(tool_name='kanban_complete', args={'task_id': 't_unknown'}))

    def test_gate_fails_closed_for_its_own_worker_and_open_for_everyone_else(self):
        card = self.card()
        with patch.object(delivery, '_load', side_effect=OSError('private path')):
            message, = self.worker(card, self.close)
            self.assertNotIn('private path', message)
            self.assertIn('kanban_complete', message)
            self.profile = 'default'
            self.assertIsNone(delivery.gate(tool_name='kanban_complete', args={'task_id': card}))

    def test_nobody_finishes_a_hand_off_whose_proof_cannot_be_read(self):
        card = self.card()
        for profile in ('brain', 'default'):
            self.profile = profile
            for broken in ('packages', 'ledger'):
                with self.subTest(profile=profile, broken=broken), patch.object(delivery, broken, side_effect=OSError('private path')):
                    message = self.close(task_id=card)
                    self.assertIn('nicht lesbar', message)
                    self.assertNotIn('private path', message)
                    self.assertIsNone(delivery.gate(tool_name='kanban_block', args={'task_id': card}))

    EDITS = {'removed': lambda rows: rows.pop(0), 'last removed': lambda rows: rows.pop(),
             'changed': lambda rows: rows[0].__setitem__(1, 'Somebody wrote another finding here.'),
             'added': lambda rows: rows.append(['measured', 'Somebody added a finding here.']), 'swapped': lambda rows: rows.reverse()}

    def test_card_with_another_text_is_neither_sent_nor_finished_and_the_original_can_still_be_saved(self):
        """From the review: a failed finding was taken off the card, the other one saved, and the card closed as done."""
        for name, change in (*self.EDITS.items(), ('unreadable', None)):
            for tool in delivery.CLOSING_TOOLS:
                with self.subTest(edit=name, tool=tool):
                    self.setUp()
                    card = self.card(*FINDINGS[:2])
                    original = self.board.task(card).body
                    body = self.edited(card, change) if change else 'A person has noted something here.'
                    self.cloud.faults.append(FAILED_READ)
                    first, _, *refused, parked = self.worker(
                        card, self.publish, lambda body=body: self.put(card, body=body), self.publish, lambda: self.publish(1), self.decline,
                        lambda tool=tool: self.close(tool))
                    self.assertEqual(first['reason'], 'read_unavailable')
                    self.assertEqual({(reply['result'], reply['reason']) for reply in refused}, {('failed', 'card_changed')})
                    self.assertIn('geändert', refused[0]['message'])
                    self.assertIn('2 von 2 Befunden noch nicht gespeichert (Grund: card_changed', parked)
                    task = self.board.task(card)
                    self.assertEqual((task.status, task.scheduled_until, self.cloud.created()), ('scheduled', None, []))
                    status = self.status()
                    self.assertEqual((status['waiting'], [(row['card'], row['reason']) for row in status['overdue']]), (2, [(card, 'card_changed')]))
                    self.assertEqual(watch.resend(), ([card], []))
                    self.assertEqual(self.board.task(card).body, original)
                    self.now += 1000
                    self.assertEqual(self.run_card(card, 2)[-1], 'closed')
                    self.assertEqual((len(self.cloud.created()), self.status()['waiting']), (2, 0))

    def test_finding_that_was_saved_before_the_edit_stays_saved_and_the_other_one_open(self):
        card = self.card(*FINDINGS[:2])
        _, _, parked = self.worker(card, self.publish, lambda: self.put(card, body=self.edited(card, lambda rows: rows.pop())), self.close)
        self.assertIn('1 von 2', parked)
        self.assertEqual((self.board.task(card).status, self.status()['waiting']), ('scheduled', 1))

    def test_edit_after_every_finding_has_a_result_keeps_nothing_open(self):
        for forgotten in (False, True):
            with self.subTest(forgotten=forgotten):
                self.setUp()
                card = self.card(*FINDINGS[:2])

                def change():
                    if forgotten:
                        delivery.forget_saved()
                    self.put(card, body=self.edited(card, self.EDITS['changed']))

                *_, again, closed = self.worker(card, self.publish, lambda: self.publish(1), change, self.publish, self.close)
                self.assertEqual((again['reason'], closed), ('already_settled' if forgotten else 'card_changed', 'closed'))
                self.assertEqual((self.status()['waiting'], len(self.cloud.created())), (0, 2))

    def test_failed_park_allows_only_a_block(self):
        card = self.card()
        self.cloud.faults.append(FAILED_READ)
        with patch.object(delivery, '_park', side_effect=OSError('private')):
            _, refused, blocked = self.worker(card, self.publish, self.close, lambda: self.close('kanban_block'))
        self.assertIn('kanban_block', refused)
        self.assertEqual((blocked, self.board.task(card).status), ('closed', 'blocked'))

    def test_restart_after_the_page_was_written_but_not_noted_finds_it_without_the_search_index(self):
        """Whatever the model chooses then: the first choice was noted before the write, and its title is read directly."""
        for first, second in (({}, {'topic': 'verification'}), ({'topic': 'verification'}, {}), ({'topic': 'verification'}, {'topic': 'result'})):
            for state in ('open', 'done', 'archived', 'deleted'):
                with self.subTest(first=first, second=second, card=state):
                    self.setUp()
                    card = self.card()
                    with patch.object(delivery.Ledger, 'confirm', side_effect=Killed), self.assertRaises(Killed):
                        self.worker(card, lambda: self.publish(**first))
                    page, = self.cloud.created()
                    self.cloud.unindexed.add(page['id'])
                    self.reclaim(card)
                    if state == 'deleted':
                        self.board.delete(card)
                    elif state != 'open':
                        self.put(card, status=state)
                    self.assertEqual(self.status()['waiting'], 1)
                    (card,), _ = watch.resend()
                    result, closed = self.worker(card, lambda: self.publish(**second), self.close)
                    self.assertEqual((result['page_id'], closed, len(self.cloud.created())), (page['id'], 'closed', 1))

    def test_ledger_and_messages_contain_no_finding_text(self):
        card = self.card()
        self.cloud.faults.append(FAILED_READ)
        result, closed = self.run_card(card)
        self.assertNotIn(FINDINGS[0], json.dumps(result) + closed)
        for path in self.home.rglob('*'):
            if path.is_file():
                self.assertNotIn(FINDINGS[0].encode(), path.read_bytes(), path.name)

    def test_failure_codes_never_carry_exception_payloads(self):
        for error, code in ((RuntimeError('/private/path'), 'unexpected_error'), (OSError('/private/path'), 'profile_io_error'),
                            (brain.SetupError('Confluence space binding mismatch'), 'confluence_response_invalid'),
                            (brain.ObservationError('Free text /private'), 'confluence_response_invalid'),
                            (TimeoutError('x'), 'timeout'),
                            (brain.ConnectionNeedsAttention('service_account_scope_missing:write:page:confluence'),
                             'service_account_scope_missing:write:page:confluence')):
            with self.subTest(code=code):
                self.assertEqual(brain.failure_code(error), code)
                self.assertTrue(re.fullmatch('[a-z_:-]+', code))


if __name__ == '__main__':
    unittest.main()
