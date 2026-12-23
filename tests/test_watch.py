"""One visible message per disruption, and a status that never claims more than was verified."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
import re
import unittest
from unittest.mock import patch

from board_fixture import FINDINGS, BrainCase, Killed
from central_brain import auto_observe as auto, delivery, watch
from central_brain.service_account import WireError

FAILED_READ = ('search', 'before', WireError(500))
OWNER = {'platform': 'telegram', 'chat_id': 4711}  # As `hermes config set` stores a numeric ID.
STRANGER = {'platform': 'local', 'chat_id': 'chat-of-somebody-else', 'chat_type': 'dm', 'notifier_profile': 'default',
            'delivery_mode': 'notify+wake'}


class WatchCase(BrainCase):
    def setUp(self):
        super().setUp()
        watch._idle_since.clear()
        self.memory = {watch.OWNER_CHAT: dict(OWNER)}
        self.enterContext(patch.object(watch, 'memory_config', side_effect=lambda: self.memory))
        self.subscribe_stranger()

    def subscribe_stranger(self):
        with closing(self.board.connect()) as db:
            other = self.board.create_task(db, title='Ordinary', body='text', assignee='default', workspace_kind='scratch',
                                           idempotency_key=None)
            self.board.add_notify_sub(db, task_id=other, **STRANGER)

    def fail(self, *cards, times=1):
        for _ in range(times):
            for card in cards:
                self.cloud.faults.append(FAILED_READ)
                self.run_card(card)
            self.wake_up()

    def succeed(self, *cards):
        for card in cards:
            self.assertEqual(self.run_card(card)[-1], 'closed')

    def wake_up(self):
        self.now += delivery.RETRY_DELAYS[-1] + 1
        self.board.tick()

    def review(self):
        """A later session of the default profile on the same machine."""
        self.profile = 'default'
        try:
            watch.review()
        finally:
            self.profile = 'brain'

    def set(self, card, **values):
        with closing(self.board.connect()) as db, db:
            db.execute(f'UPDATE tasks SET {", ".join(name + "=?" for name in values)} WHERE id=?', (*values.values(), card))

    def messages(self):
        """What the board notifier would send: owner questions on cards with a subscription at that time."""
        return self.board.all("SELECT task, reason FROM events WHERE kind='notified'")

    def incidents(self):
        return self.board.all('SELECT id, status, body, block_kind, assignee FROM tasks WHERE idempotency_key LIKE ? ORDER BY rowid',
                              watch.KEY_PREFIX + '%')


class IncidentTest(WatchCase):
    def test_third_failed_attempt_sends_exactly_one_message(self):
        card = self.card()
        for attempt in range(1, len(delivery.RETRY_DELAYS) + 2):
            self.fail(card)
            self.review()
            self.assertEqual(len(self.messages()), int(attempt >= watch.REPORT_AFTER), attempt)
        incident, = self.incidents()
        self.assertEqual((incident['status'], incident['block_kind']), ('blocked', 'needs_input'))
        self.assertIn(card, incident['body'])
        message, = self.messages()
        self.assertIn('nichts ist verloren', message['reason'])
        sub, = [row for row in self.board.all('SELECT * FROM subs') if row['task'] == incident['id']]
        self.assertEqual((sub['platform'], sub['chat'], sub['profile']), ('telegram', '4711', 'default'))

    def test_many_packages_and_sessions_in_one_disruption_share_the_message(self):
        cards = [self.card(FINDINGS[index % 3], key='abcdef'[index]) for index in range(6)]
        self.fail(*cards, times=4)
        for _ in range(3):
            self.review()
        self.assertEqual(len(self.messages()), 1)
        incident, = self.incidents()
        text = incident['body'] + ' '.join(row['body'] for row in self.board.all('SELECT body FROM comments WHERE task=?', incident['id']))
        self.assertEqual(set(cards) - set(re.findall(r't_[0-9a-f]+', text)), set())

    def test_simultaneous_reviews_send_one_message(self):
        card = self.card()
        with patch.object(watch, 'review'):
            self.fail(card, times=3)
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda _: watch.review(), range(16)))
        self.assertEqual((len(self.messages()), len(self.incidents())), (1, 1))

    def test_recovery_closes_the_incident_silently_and_the_next_disruption_reports_again(self):
        first, second = self.card(FINDINGS[0], key='a'), self.card(FINDINGS[1], key='b')
        self.fail(first, second, times=3)
        self.succeed(first)
        self.review()
        self.assertEqual(self.incidents()[0]['status'], 'blocked', 'One package still waits')
        self.succeed(second)
        self.now += watch.GRACE + 1
        self.review()
        self.assertEqual(self.incidents()[0]['status'], 'done')
        self.assertEqual(len(self.messages()), 1)
        self.assertFalse([row for row in self.board.all('SELECT task FROM subs') if row['task'] == self.incidents()[0]['id']])
        third = self.card(FINDINGS[2], key='c')
        self.now += 60
        self.fail(third, times=3)
        self.review()
        self.assertEqual((len(self.messages()), len(self.incidents())), (2, 2))

    def test_new_disruption_is_not_hidden_by_an_older_stuck_package(self):
        stuck, fine, later = self.card(FINDINGS[0], key='a'), self.card(FINDINGS[1], key='b'), self.card(FINDINGS[2], key='c')
        self.fail(stuck, times=3)
        self.now += 60
        self.succeed(fine)
        self.review()
        self.assertEqual(len(self.messages()), 1)
        self.fail(later, times=3)
        self.review()
        self.assertEqual(len(self.messages()), 2)
        self.fail(stuck, later, times=2)
        self.review()
        self.assertEqual(len(self.messages()), 2)

    def test_incident_closed_by_hand_does_not_come_back_for_the_same_disruption(self):
        card = self.card()
        self.fail(card, times=3)
        with closing(self.board.connect()) as db:
            self.board.complete_task(db, self.incidents()[0]['id'])
        self.fail(card, times=2)
        self.review()
        self.assertEqual((len(self.messages()), len(self.incidents())), (1, 1))

    def test_crash_between_card_and_message_is_finished_later_once(self):
        card = self.card()
        with patch.object(watch, '_announce', side_effect=OSError('killed')):
            self.fail(card, times=3)
        self.assertEqual((len(self.messages()), len(self.incidents())), (0, 1))
        self.now += watch.GRACE + 1
        self.review()
        self.review()
        self.assertEqual((len(self.messages()), len(self.incidents())), (1, 1))

    def test_blocked_or_abandoned_hand_off_is_reported_although_no_publish_failed(self):
        for name, prepare in (('blocked', lambda card: self.set(card, status='blocked')),
                              ('triage', lambda card: self.set(card, status='triage')),
                              ('never started', lambda card: setattr(self, 'now', self.now + watch.OVERDUE + 1)),
                              ('worker always dies', lambda card: (self.board.claim(card), setattr(self, 'now', self.now + watch.OVERDUE + 1))),
                              ('parked without a date', lambda card: (self.set(card, status='scheduled'), setattr(self, 'now', self.now + watch.OVERDUE + 1)))):
            with self.subTest(name=name):
                self.setUp()
                card = self.card()
                self.review()
                self.assertEqual(self.messages(), [])
                prepare(card)
                self.review()
                if name not in ('blocked', 'triage'):
                    self.assertEqual(self.messages(), [], 'The machine may just have slept')
                    watch._idle_since[card] -= watch.IDLE_PROOF
                self.review()
                self.review()
                self.assertEqual(len(self.messages()), 1)

    def test_card_held_back_behind_another_card_is_waiting_and_not_a_disruption(self):
        card = self.card()
        self.set(card, status='todo')
        self.now += 10 * watch.OVERDUE
        self.review()
        self.assertEqual((self.messages(), watch._idle_since), ([], {}))
        status = watch.status(self.root, self.cloud.target)
        self.assertEqual((status['state'], status['waiting']), ('waiting', 1))

    def test_card_that_moves_on_after_sleep_is_never_reported(self):
        card = self.card()
        self.now += watch.OVERDUE + 1
        self.review()
        watch._idle_since[card] -= watch.IDLE_PROOF - 60
        self.succeed(card)
        self.review()
        self.assertEqual((self.messages(), watch._idle_since), ([], {}))

    def test_packages_without_a_date_get_one_more_attempt_after_recovery(self):
        exhausted, other = self.card(FINDINGS[0], key='a'), self.card(FINDINGS[1], key='b')
        self.fail(exhausted, times=len(delivery.RETRY_DELAYS) + 1)
        task = self.board.task(exhausted)
        self.assertEqual((task.status, task.scheduled_until), ('scheduled', None))
        self.review()
        self.assertEqual(self.board.task(exhausted).status, 'scheduled')
        self.now += 60
        self.succeed(other)
        self.review()
        self.assertEqual(self.board.task(exhausted).status, 'ready')
        self.fail(exhausted)
        self.review()
        self.assertEqual(self.board.task(exhausted).status, 'scheduled', 'Nothing was saved since')
        for key, status in (('c', 'ready'), ('d', 'scheduled')):
            self.now += 60
            self.succeed(self.card(FINDINGS[2], key=key) if key == 'c' else self.card('Another save after the last extra attempt.', key=key))
            self.review()
            self.assertEqual(self.board.task(exhausted).status, status, 'Two extra attempts at most')
            if status == 'ready':
                self.fail(exhausted)

    def recipients(self):
        return [(row['platform'], row['chat']) for row in self.board.all(
            'SELECT platform, chat FROM subs WHERE task IN (SELECT id FROM tasks WHERE idempotency_key LIKE ?)', watch.KEY_PREFIX + '%')]

    def test_message_goes_to_the_owner_although_a_newer_subscription_of_somebody_else_exists(self):
        card = self.card()
        self.now += 60
        self.subscribe_stranger()
        self.fail(card, times=3)
        self.assertEqual(self.recipients(), [('telegram', '4711')])
        self.assertEqual(len(self.messages()), 1)

    def test_without_a_released_chat_nobody_is_messaged_and_the_blocked_card_stays_visible(self):
        for memory in ({}, {watch.OWNER_CHAT: None}, {watch.OWNER_CHAT: 'telegram:4711'}, {watch.OWNER_CHAT: {'platform': 'telegram'}},
                       {watch.OWNER_CHAT: {'platform': '', 'chat_id': '4711'}}, {watch.OWNER_CHAT: {'platform': 'telegram', 'chat_id': True}},
                       {watch.OWNER_CHAT: OWNER | {'user': 'x'}}, {watch.OWNER_CHAT: {'platform': 'telegram', 'chat_id': '47\n11'}}):
            with self.subTest(memory=memory):
                self.setUp()
                self.memory = memory
                with self.assertLogs(watch.__name__, 'WARNING') as logs:
                    self.fail(self.card(), times=4)
                    self.now += watch.GRACE + 1
                    self.review()
                self.assertEqual([record.getMessage() for record in logs.records].count(
                    'Central Brain watch: incident_without_owner_chat'), 1)
                self.assertEqual((self.recipients(), self.messages()), ([], []))
                incident, = self.incidents()
                self.assertEqual(incident['status'], 'blocked')
                self.assertIn('Confluence antwortet nicht', incident['body'])

    def test_unreadable_configuration_leaves_the_card_visible_as_well(self):
        with patch.object(watch, 'memory_config', side_effect=watch.SetupError('profile_config_unavailable')):
            self.fail(self.card(), times=3)
            self.assertEqual((self.recipients(), self.incidents()[0]['status']), ([], 'blocked'))

    def test_chat_released_during_a_disruption_gets_its_one_message(self):
        self.memory = {}
        card = self.card()
        self.fail(card, times=3)
        self.memory = {watch.OWNER_CHAT: OWNER | {'thread_id': '7'}}
        self.now += watch.GRACE + 1
        for _ in range(3):
            self.review()
        self.assertEqual((len(self.messages()), self.recipients()), (1, [('telegram', '4711')]))

    def test_quiet_board_is_never_locked_or_created(self):
        with patch.object(self.board, 'connect', side_effect=AssertionError('opened')) as connect:
            self.board.path = self.root / 'missing.db'
            watch.review()
            connect.assert_not_called()
        self.assertFalse(self.board.path.exists())

    def test_messages_fit_the_notifier_and_carry_no_finding_or_connection_detail(self):
        for code in (*watch.EXPLAIN, 'something_new', 'service_account_scope_missing:write:page:confluence'):
            reason = watch.message(code, 128)
            with self.subTest(code=code):
                self.assertLessEqual(len(reason), 160)
                self.assertTrue(reason.isprintable())
        self.fail(self.card(), times=3)
        stored = json.dumps([self.board.all("SELECT * FROM events"), self.incidents(), self.board.all('SELECT * FROM comments')])
        for private in (FINDINGS[0], str(self.root), 'fixture-account', self.cloud.target.site):
            self.assertNotIn(private, stored)

    def test_incident_card_is_not_mistaken_for_a_package(self):
        self.fail(self.card(), times=3)
        with closing(self.board.connect()) as db:
            task = self.board.get_task(db, self.incidents()[0]['id'])
        self.assertFalse(delivery.is_handoff(task))
        self.assertIsNone(delivery.gate(tool_name='kanban_complete', args={'task_id': task.id}))


class ClosedEarlyTest(WatchCase):
    """The command line closes a card without any tool call, so the gate never sees it."""

    def close_outside(self, card):
        with closing(self.board.connect()) as db:
            self.assertTrue(self.board.complete_task(db, card))

    def handoffs(self):
        return [row['id'] for row in self.board.all('SELECT id FROM tasks WHERE idempotency_key LIKE ? ORDER BY rowid',
                                                    auto.KEY_PREFIX + '%')]

    def test_card_closed_without_proof_is_issued_once_more_and_delivered(self):
        card = self.card(*FINDINGS)
        self.cloud.faults.append(FAILED_READ)
        self.worker(card, self.publish, lambda: self.publish(1))
        self.close_outside(card)
        self.assertEqual((watch.status(self.root, self.cloud.target)['state'],
                          watch.status(self.root, self.cloud.target)['waiting']), ('failing', 2))
        for _ in range(3):
            self.review()
        self.assertEqual(len(self.handoffs()), 2)
        again = self.handoffs()[1]
        self.assertEqual(self.board.task(again).body, self.board.task(card).body)
        self.assertEqual(watch.status(self.root, self.cloud.target)['waiting'], 2, 'Not counted on both cards')
        self.assertEqual(self.run_card(again, 3)[-1], 'closed')
        self.review()
        self.assertEqual((len(self.handoffs()), self.messages(), len(self.cloud.created())), (2, [], 3))

    def test_begun_write_stays_begun_on_the_new_card(self):
        for name, begin in (('reply lost', lambda card: (
                self.cloud.faults.append(('create', 'after', WireError(0))), self.worker(card, self.publish))),
                            ('worker killed', lambda card: self.kill(card, self.publish, 'create', 'after'))):
            with self.subTest(name=name):
                self.setUp()
                card = self.card()
                begin(card)
                self.now += 1000
                self.close_outside(card)
                self.review()
                again = self.handoffs()[1]
                refused, *_ = self.worker(again, self.decline)
                self.assertEqual(refused['reason'], 'decline_after_publish')
                self.reclaim(again)
                self.assertEqual(self.run_card(again)[1], 'closed')
                page, = self.cloud.created()
                self.assertIn('cb-managed', self.cloud.labels[page['id']])

    def begun(self, key='a'):
        """A card whose worker died around the create, and that was then closed from outside."""
        card = self.card(key=key)
        self.assertTrue(self.kill(card, self.publish, 'create', 'after'))
        self.now += 1000
        self.close_outside(card)
        return card

    def test_new_card_and_its_state_appear_together_or_not_at_all(self):
        inherit = delivery.Ledger.inherit

        def dies(book, card, successor):
            seen.append(self.board.task(successor))  # As every other process sees the board at this moment.
            if moment == 'after':
                inherit(book, card, successor)
            raise Killed

        for moment in ('before', 'after'):
            with self.subTest(moment=moment):
                self.doCleanups()
                self.setUp()
                card, seen = self.begun(), []
                with patch.object(delivery.Ledger, 'inherit', dies):
                    for _ in range(2):
                        self.assertRaises(Killed, watch.review)
                self.assertEqual((seen, self.handoffs()), ([None, None], [card]))
                self.assertEqual(watch.status(self.root, self.cloud.target)['waiting'], 1)
                self.review()
                self.review()
                again, = set(self.handoffs()) - {card}
                self.assertEqual(self.worker(again, self.decline)[0]['reason'], 'decline_after_publish')
                self.assertEqual(watch.status(self.root, self.cloud.target)['waiting'], 1)
                self.reclaim(again)
                self.assertEqual((self.run_card(again)[1], len(self.cloud.created())), ('closed', 1))

    def test_ledger_that_cannot_be_written_leaves_no_new_card(self):
        card = self.begun()
        with patch.object(delivery.Ledger, 'inherit', side_effect=delivery.ObservationError('publication_journal_unavailable')), \
                self.assertLogs(auto.__name__, 'WARNING'):
            self.review()
        self.assertEqual(self.handoffs(), [card])
        self.review()
        self.assertEqual(len(self.handoffs()), 2)

    def test_dispatcher_that_starts_the_new_card_at_once_finds_its_state(self):
        """A second process claims the new card in the moment it can see it, while several reviews run."""
        for _ in range(10):
            self.doCleanups()
            self.setUp()
            card = self.begun()
            with ThreadPoolExecutor(4) as pool:
                reviews = [pool.submit(watch.review) for _ in range(3)]
                while len(self.handoffs()) < 2:
                    self.assertFalse(all(review.done() for review in reviews) and len(self.handoffs()) < 2)
                again, = set(self.handoffs()) - {card}
                self.assertEqual(self.worker(again, self.decline)[0]['reason'], 'decline_after_publish')
            self.assertEqual(len(self.handoffs()), 2)

    def test_two_cards_with_the_same_text_each_keep_their_own_state(self):
        for order in ((0, 1), (1, 0)):
            with self.subTest(order=order):
                self.doCleanups()
                self.setUp()
                untouched, begun = self.card(), self.card(key='b')
                self.assertTrue(self.kill(begun, self.publish, 'create', 'after'))
                self.now += 1000
                for card in ((untouched, begun)[index] for index in order):
                    self.close_outside(card)
                    self.review()
                new = self.handoffs()[2:]
                self.assertEqual((len(new), watch.status(self.root, self.cloud.target)['waiting']), (2, 2))
                states = [delivery.Ledger(self.home).cards().get(card, {}) for card in new]
                self.assertEqual([[row['state'] for row in rows.values()] for rows in states], [[['sending'], []][index] for index in order[::-1]])
                for card in new:
                    self.assertEqual(self.run_card(card)[1], 'closed')
                self.assertEqual((len(self.cloud.created()), watch.status(self.root, self.cloud.target)['waiting']), (1, 0))

    def test_card_closed_during_its_write_hands_on_that_the_write_had_begun(self):
        """The old worker is still alive. Whether it may send is checked after its note, so the new card knows, or nothing is sent."""
        for moment in ('noted', 'sending'):
            with self.subTest(moment=moment):
                self.doCleanups()
                self.setUp()
                card, commit_to, request = self.card(), delivery.Ledger.commit_to, self.cloud.request

                def close_now():
                    if len(self.handoffs()) == 1:
                        self.close_outside(card)
                        self.review()

                def noted(*args):
                    if moment == 'noted':
                        close_now()
                    commit_to(*args)

                def sending(method, url, **kwargs):
                    if moment == 'sending' and method == 'POST' and url.endswith('/pages'):
                        close_now()
                    return request(method, url, **kwargs)

                with patch.object(delivery.Ledger, 'commit_to', noted), patch.object(self.cloud, 'request', sending):
                    self.worker(card, self.publish)
                again = self.handoffs()[1]
                self.assertEqual(len(self.cloud.created()), int(moment == 'sending'))
                self.assertEqual(self.worker(again, self.decline)[0]['result'], 'failed' if moment == 'sending' else 'declined')

    def test_second_early_close_is_reported_instead_of_looping(self):
        card = self.card()
        delivery.Ledger(self.home).start()
        self.now += 1
        self.close_outside(card)
        self.review()
        self.close_outside(self.handoffs()[1])
        for _ in range(3):
            self.review()
        self.assertEqual((len(self.handoffs()), len(self.messages())), (2, 1))
        self.assertIn('ohne Nachweis', self.messages()[0]['reason'])

    def test_early_close_does_not_count_as_recovery(self):
        first, second = self.card(FINDINGS[0], key='a'), self.card(FINDINGS[1], key='b')
        self.fail(first, times=3)
        self.now += 60
        self.close_outside(self.card(FINDINGS[2], key='c'))
        self.fail(second, times=3)
        self.review()
        self.assertEqual(len(self.messages()), 1)

    def test_cards_closed_before_this_version_are_left_alone(self):
        card = self.card()
        self.close_outside(card)
        self.review()
        self.now += 60
        delivery.Ledger(self.home).start()
        self.review()
        self.assertEqual((self.handoffs(), self.messages()), ([card], []))
        self.assertEqual(watch.status(self.root, self.cloud.target)['waiting'], 0)

    def test_card_archived_after_an_early_close_is_still_found(self):
        card = self.card()
        delivery.Ledger(self.home).start()
        self.now += 1
        self.close_outside(card)
        self.set(card, status='archived')
        self.review()
        self.assertEqual(len(self.handoffs()), 2)

    def test_card_archived_by_a_person_without_completion_stays_archived(self):
        card = self.card()
        delivery.Ledger(self.home).start()
        self.set(card, status='archived')
        self.review()
        self.assertEqual((self.handoffs(), self.messages()), ([card], []))


class StatusTest(WatchCase):
    def status(self):
        return watch.status(str(self.root), self.cloud.target)

    def test_nothing_recorded_is_not_reported_as_working(self):
        self.assertEqual(self.status(), {'state': 'unproven', 'waiting': 0, 'last_success': None, 'last_failure': None})

    def test_card_with_no_or_only_some_publish_calls_counts_as_undelivered(self):
        for sent in ((), (0,), (0, 2)):
            with self.subTest(sent=sent):
                self.setUp()
                card = self.card(*FINDINGS)
                steps = [lambda index=index: self.publish(index) for index in sent]
                *_, asked, parked = self.worker(card, *steps, self.close, self.close)
                missing = [index for index in range(3) if index not in sent]
                self.assertIn(', '.join(f'index {index}' for index in missing) + '.', asked)
                self.assertIn(f'{len(missing)} von 3', parked)
                self.assertEqual(self.board.task(card).status, 'scheduled')
                status = self.status()
                self.assertEqual((status['state'], status['waiting'], status['last_failure']['reason']),
                                 ('failing', len(missing), 'not_attempted'))
                for _ in range(watch.REPORT_AFTER - 1):
                    self.wake_up()
                    self.worker(card, self.close, self.close)
                self.assertEqual((self.board.task(card).status, len(self.messages())), ('scheduled', 1))
                self.wake_up()
                self.succeed_all(card)
                self.assertEqual((self.status()['state'], self.status()['waiting'], len(self.cloud.created())), ('ok', 0, 3))

    def succeed_all(self, card):
        self.assertEqual(self.run_card(card, 3)[-1], 'closed')

    def test_waiting_failing_and_recovered(self):
        card = self.card(*FINDINGS)
        self.assertEqual((self.status()['state'], self.status()['waiting']), ('waiting', 3))
        self.cloud.faults.append(('search', 'before', WireError(500)))
        failed_at = self.now
        self.run_card(card, 3)
        status = self.status()
        self.assertEqual((status['state'], status['waiting']), ('failing', 1))
        self.assertEqual(status['last_failure'], {'time': watch._iso(failed_at), 'reason': 'read_unavailable'})
        self.assertEqual(set(status['last_success']), {'time', 'page_id', 'url'})
        self.wake_up()
        self.run_card(card, 3)
        status = self.status()
        self.assertEqual((status['state'], status['waiting']), ('ok', 0))
        self.assertEqual(status['last_failure']['reason'], 'read_unavailable')
        self.assertTrue(status['last_success']['url'].startswith(self.cloud.target.site + '/wiki/pages/'))

    def test_failure_of_a_finding_that_was_saved_earlier_is_shown_and_seeing_it_again_is_no_new_save(self):
        self.succeed(self.card())
        saved = self.status()
        self.assertEqual(saved['state'], 'ok')
        self.now += 60
        self.cloud.credentials_valid = False
        again = self.card(key='b')
        self.run_card(again)
        status = self.status()
        self.assertEqual((status['state'], status['waiting'], status['last_failure']['reason']), ('failing', 1, 'token_unavailable'))
        self.cloud.credentials_valid = True
        self.wake_up()
        self.succeed(again)
        status = self.status()
        self.assertEqual((status['state'], status['waiting']), ('unproven', 0), 'Nothing was saved since the failure')
        self.assertEqual(status['last_success'], saved['last_success'])
        self.now += 60
        self.succeed(self.card(FINDINGS[1], key='c'))
        self.assertEqual(self.status()['state'], 'ok')

    def test_write_that_landed_although_its_reply_was_lost_counts_as_a_save_once_confirmed(self):
        card = self.card()
        self.cloud.faults.append(('label', 'after', WireError(0)))
        self.run_card(card)
        self.assertIsNone(self.status()['last_success'])
        self.wake_up()
        self.succeed(card)
        self.assertEqual((self.status()['state'], self.status()['last_success']['time']), ('ok', watch._iso(self.now)))

    def test_page_of_another_machine_is_no_save_of_this_one(self):
        self.succeed(self.card())
        cloud = self.cloud
        self.setUp()
        self.cloud = cloud
        self.succeed(self.card())
        self.assertEqual((self.status()['state'], self.status()['last_success']), ('unproven', None))

    def test_first_failure_shows_at_once_and_queued_findings_count(self):
        outbox = auto.Outbox(self.root)
        outbox.enqueue('scope', 'session', (('measured', FINDINGS[0]), ('relayed', FINDINGS[1])), 'destination')
        self.assertEqual((self.status()['state'], self.status()['waiting']), ('waiting', 2))
        card = self.card(FINDINGS[2])
        self.cloud.faults.append(FAILED_READ)
        self.run_card(card)
        self.assertEqual((self.status()['state'], self.status()['waiting']), ('failing', 3))

    def test_blocked_card_counts_as_failing(self):
        card = self.card()
        with closing(self.board.connect()) as db:
            self.board.block_task(db, card, reason='x')
        self.assertEqual(self.status()['state'], 'failing')
        self.assertEqual(self.status()['last_failure'], None)

    def test_declined_finding_is_neither_a_success_nor_a_disruption(self):
        card = self.card()
        self.worker(card, self.decline, self.close, lambda: self.close('kanban_block'))
        self.now += watch.OVERDUE + 1
        self.review()
        self.assertEqual(self.board.task(card).status, 'blocked', 'The card itself stays visible for a person')
        self.assertEqual((self.incidents(), self.messages()), ([], []))
        self.assertEqual(self.status(), {'state': 'unproven', 'waiting': 0, 'last_success': None, 'last_failure': None})

    def test_disruption_ends_although_a_declined_finding_still_waits_for_a_person(self):
        card = self.card(*FINDINGS[:2])
        self.worker(card, lambda: self.decline(1))
        self.reclaim(card)
        self.fail(card, times=3)
        self.assertEqual([row['status'] for row in self.incidents()], ['blocked'])
        self.assertEqual(self.worker(card, self.publish, lambda: self.close('kanban_block'))[1], 'closed')
        self.now += watch.GRACE + 1
        self.review()
        self.assertEqual((self.board.task(card).status, [row['status'] for row in self.incidents()], len(self.messages())),
                         ('blocked', ['done'], 1))

    def test_unreadable_board_or_ledger_is_unknown_never_ok(self):
        self.run_card(self.card())
        self.assertEqual(self.status()['state'], 'ok')
        for owner, name in ((delivery, 'ledger'), (watch, '_packages')):
            with patch.object(owner, name, side_effect=OSError('private path')):
                self.assertEqual(self.status(), {'state': 'unknown', 'waiting': None, 'last_success': None, 'last_failure': None})

    def test_reading_the_status_creates_nothing(self):
        before = sorted(self.root.rglob('*'))
        self.profile = 'default'
        self.status()
        self.assertEqual(sorted(self.root.rglob('*')), before)


if __name__ == '__main__':
    unittest.main()
