"""Whatever waits too long or is stuck gets one card and a message, and the status never claims more than was verified."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from board_fixture import FINDINGS, BrainCase
from central_brain import auto_observe as auto, delivery, watch
from central_brain.observation_writer import ObservationError
from central_brain.service_account import WireError
from test_host_integration import module

FAILED_READ = ('search', 'before', WireError(500))
OWNER = {'platform': 'telegram', 'chat_id': 4711}  # As `hermes config set` stores a numeric ID.
STRANGER = {'platform': 'local', 'chat_id': 'chat-of-somebody-else', 'chat_type': 'dm', 'notifier_profile': 'default',
            'delivery_mode': 'notify+wake'}
UNAVAILABLE = ObservationError('publication_journal_unavailable')


class WatchCase(BrainCase):
    def setUp(self):
        super().setUp()
        self.memory = {watch.OWNER_CHAT: dict(OWNER)}
        self.enterContext(patch.object(watch, 'memory_config', side_effect=lambda: self.memory))
        self.subscribe_stranger()

    @property
    def book(self):
        return delivery.Ledger(self.home)

    def subscribe_stranger(self):
        with closing(self.board.connect()) as db:
            other = self.board.create_task(db, title='Ordinary', body='text', assignee='default', workspace_kind='scratch',
                                           idempotency_key=None)
            self.board.add_notify_sub(db, task_id=other, **STRANGER)

    def disrupt(self, *cards, times=1):
        for _ in range(times):
            for card in cards:
                self.cloud.faults.append(FAILED_READ)
                self.run_card(card)
            self.wake_up()

    def exhaust(self, card):
        """Every automatic attempt fails, so the card is parked without a date."""
        self.disrupt(card, times=delivery.MAX_ATTEMPTS)
        self.assertEqual((self.board.task(card).status, self.board.task(card).scheduled_until), ('scheduled', None))

    def succeed(self, *cards):
        for card in cards:
            self.assertEqual(self.run_card(card)[-1], 'closed')

    def wake_up(self):
        self.now += delivery.RETRY_DELAYS[-1] + 1
        self.board.tick()

    def review(self, times=1):
        """A later session of the default profile on the same machine."""
        self.profile = 'default'
        try:
            for _ in range(times):
                watch.review()
        finally:
            self.profile = 'brain'

    def overdue(self):
        self.now += watch.LONGEST_WAIT + 1
        self.review()

    def set(self, card, **values):
        with closing(self.board.connect()) as db, db:
            db.execute(f'UPDATE tasks SET {", ".join(name + "=?" for name in values)} WHERE id=?', (*values.values(), card))

    def close_outside(self, card):
        """The command line closes a card without any tool call, so the gate never sees it."""
        with closing(self.board.connect()) as db:
            self.assertTrue(self.board.complete_task(db, card))

    def messages(self):
        """What the board notifier sent."""
        return self.board.all('SELECT task, reason FROM notified')

    def incidents(self):
        return self.board.all('SELECT id, status, body, block_kind, assignee, idempotency_key FROM tasks WHERE idempotency_key LIKE ? '
                              'ORDER BY rowid', watch.KEY_PREFIX + '%')

    def status(self):
        return watch.status(self.root, self.cloud.target)


class IncidentTest(WatchCase):
    def test_ordinary_waiting_is_no_disruption_and_the_deadline_makes_it_one(self):
        for name, prepare in (('not started', lambda card: None),
                              ('waits behind another card', lambda card: self.set(card, status='todo')),
                              ('worker always dies', self.board_claim),
                              ('waits for its date', lambda card: (self.cloud.faults.append(FAILED_READ), self.run_card(card)))):
            with self.subTest(name=name):
                self.setUp()
                card = self.card()
                prepare(card)
                self.now += watch.LONGEST_WAIT - 1
                self.review()
                self.assertEqual((self.incidents(), self.messages()), ([], []))
                self.now += 2
                self.review(3)
                incident, = self.incidents()
                self.assertEqual((incident['status'], incident['block_kind'], incident['assignee']), ('blocked', 'needs_input', 'default'))
                self.assertIn(card, incident['body'])
                message, = self.messages()
                self.assertEqual(message['task'], incident['id'])
                self.assertIn(incident['idempotency_key'].removeprefix(watch.KEY_PREFIX), message['reason'])

    def board_claim(self, card):
        self.board.claim(card)

    def test_owner_sets_the_deadline(self):
        for value, hours in ((1, 1), (0.5, 0.5), (48, 48), (0, 6), (-1, 6), ('1', 6), (True, 6), (None, 6)):
            with self.subTest(value=value):
                self.setUp()
                self.memory[watch.OWNER_HOURS] = value
                self.card()
                self.now += hours * 3600 - 1
                self.review()
                self.assertEqual(self.messages(), [])
                self.now += 2
                self.review()
                self.assertEqual(len(self.messages()), 1)

    def test_card_that_nothing_will_start_again_is_reported_at_once(self):
        for name, stop, reason in (
                ('blocked', lambda card: self.set(card, status='blocked'), 'wird nicht bearbeitet'),
                ('triage', lambda card: self.set(card, status='triage'), 'wird nicht bearbeitet'),
                ('parked without a date', lambda card: self.set(card, status='scheduled'), 'wird nicht bearbeitet'),
                ('closed', self.close_outside, 'geschlossen, bevor gespeichert war'),
                ('archived', lambda card: self.set(card, status='archived'), 'geschlossen, bevor gespeichert war'),
                ('deleted', self.board_delete, 'gelöscht')):
            with self.subTest(name=name):
                self.setUp()
                card = self.card()
                stop(card)
                self.review(5)
                incident, = self.incidents()
                self.assertEqual((incident['status'], len(self.messages())), ('blocked', 1))
                self.assertIn(reason, self.messages()[0]['reason'])
                self.assertEqual((self.status()['state'], self.status()['waiting']), ('failing', 1))

    def board_delete(self, card):
        self.board.delete(card)

    def test_many_packages_and_sessions_in_one_disruption_share_card_and_message(self):
        cards = [self.card(FINDINGS[index % 3], key='abcdef'[index]) for index in range(6)]
        self.disrupt(*cards, times=2)
        self.review(3)
        self.assertEqual(len(self.messages()), 1)
        incident, = self.incidents()
        for card in cards:
            self.assertIn(f'- {card}: ', incident['body'])

    def test_simultaneous_reviews_make_one_card(self):
        for card in (self.card(), self.card(FINDINGS[1], key='b')):
            self.set(card, status='blocked')
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda _: watch.review(), range(16)))
        self.review()
        self.assertEqual((len(self.messages()), len(self.incidents())), (1, 1))

    def test_recovery_closes_the_incident_silently_and_the_next_disruption_reports_again(self):
        first, second = self.card(FINDINGS[0], key='a'), self.card(FINDINGS[1], key='b')
        self.disrupt(first, second)
        self.review()
        self.succeed(first)
        self.review()
        incident, = self.incidents()
        self.assertEqual(incident['status'], 'blocked', 'One package still waits')
        self.assertNotIn(f'- {first}:', incident['body'])
        self.succeed(second)
        self.review(2)
        self.assertEqual((self.incidents()[0]['status'], len(self.messages())), ('done', 1))
        self.assertFalse([row for row in self.board.all('SELECT task FROM subs') if row['task'] == incident['id']])
        self.disrupt(self.card(FINDINGS[2], key='c'))
        self.review()
        self.assertEqual(([row['status'] for row in self.incidents()], len(self.messages())), (['done', 'blocked'], 2))

    def test_new_disruption_is_not_hidden_by_an_older_stuck_package(self):
        stuck, fine, later = self.card(FINDINGS[0], key='a'), self.card(FINDINGS[1], key='b'), self.card(FINDINGS[2], key='c')
        self.set(stuck, status='blocked')
        self.review()
        self.now += 60
        self.succeed(fine)
        self.set(later, status='blocked')
        self.review(3)
        self.assertEqual((len(self.messages()), len(self.incidents())), (2, 2))

    def test_finding_that_joins_while_a_disruption_ends_is_never_part_of_the_ended_one(self):
        first, late = self.card(FINDINGS[0], key='a'), self.card(FINDINGS[1], key='b')
        self.set(first, status='blocked')
        self.review()
        self.set(first, status='ready')
        self.succeed(first)
        self.set(late, status='blocked')
        self.review(2)
        ended, new = self.incidents()
        self.assertEqual((ended['status'], new['status'], len(self.messages())), ('done', 'blocked', 2))
        self.assertIn(late, new['body'])
        row, = self.book.waiting()
        self.assertEqual(watch.KEY_PREFIX + row['incident'], new['idempotency_key'])

    def test_incident_closed_by_hand_comes_back_while_something_waits(self):
        self.set(self.card(), status='blocked')
        self.review()
        incident = self.incidents()[0]['id']
        for closing_status in ('done', 'archived'):
            self.set(incident, status=closing_status)
            self.review()
            self.assertEqual([(row['id'], row['status']) for row in self.incidents()], [(incident, 'blocked')])

    def test_all_clear_needs_a_result_and_not_a_closed_card(self):
        """From the review: a reported card is closed from outside, and the incident must not say that all is saved."""
        card = self.card()
        self.disrupt(card, times=3)
        self.close_outside(card)
        self.review(5)
        incident, = self.incidents()
        self.assertEqual((incident['status'], self.status()['waiting'], len(self.messages())), ('blocked', 1, 1))
        self.assertIn('geschlossen, bevor gespeichert war', incident['body'])
        self.assertEqual(self.cloud.created(), [])
        self.assertEqual(self.board.all('SELECT count(*) AS cards FROM tasks WHERE idempotency_key LIKE ?', auto.KEY_PREFIX + '%'),
                         [{'cards': 1}], 'No replacement card')

    def test_ledger_that_takes_no_notes_is_reported_and_hides_nothing(self):
        """From the review: a card closed after its create, then a ledger that can only be read."""
        for name, broken in (('read only', '_open'), ('unreadable', 'transaction')):
            with self.subTest(name=name):
                self.setUp()
                closed, parked = self.card(), self.card(FINDINGS[1], key='b')
                self.assertTrue(self.kill(closed, self.publish, 'create', 'after'))
                self.close_outside(closed)
                self.set(parked, status='blocked')
                with patch.object(delivery.Ledger, broken, side_effect=UNAVAILABLE), self.assertLogs(auto.__name__, 'WARNING'):
                    self.review(5)
                    incident, = self.incidents()
                    self.assertEqual((incident['status'], len(self.messages())), ('blocked', 1))
                    self.assertIn('Zustellnachweis', self.messages()[0]['reason'])
                    self.assertIn(parked, incident['body'])
                    self.assertEqual(closed in incident['body'], name == 'read only')
                    self.overdue()
                    self.assertEqual(self.status()['state'], 'failing' if name == 'read only' else 'unknown')
                self.review(2)
                outage, stuck = self.incidents()
                self.assertEqual((outage['status'], stuck['status'], len(self.messages())), ('done', 'blocked', 2))
                self.assertTrue(closed in stuck['body'] and parked in stuck['body'])

    def test_ledger_that_is_only_busy_is_no_disruption(self):
        self.card()
        with patch.object(delivery.Ledger, '_open', side_effect=UNAVAILABLE), self.assertLogs(auto.__name__, 'WARNING'):
            self.review(3)
            self.assertEqual((self.incidents(), self.messages()), ([], []))
            self.now += watch.LONGEST_WAIT + 1
            self.review(3)
            self.assertEqual((len(self.incidents()), len(self.messages())), (1, 1))

    def test_disruption_that_cannot_be_shown_does_not_hide_the_others(self):
        first, second = self.card(FINDINGS[0], key='a'), self.card(FINDINGS[1], key='b')
        self.set(first, status='blocked')
        self.book.assess([first], str(self.board.path))
        self.now += 60
        self.succeed(self.card(FINDINGS[2], key='c'))
        self.set(second, status='blocked')
        show, bad = watch._show, self.book.waiting()[0]['incident']

        def fails(db, kanban_db, incident, body):
            if incident == bad:
                raise OSError('private path')
            return show(db, kanban_db, incident, body)

        with patch.object(watch, '_show', fails), self.assertLogs(watch.__name__, 'WARNING') as logs:
            self.review(2)
        self.assertNotIn('private path', ' '.join(logs.output))
        self.assertEqual((len(self.incidents()), len(self.messages())), (1, 1))
        self.assertIn(second, self.incidents()[0]['body'])
        self.assertIsNone(self.status()['last_check'], 'The check was not complete')
        self.review()
        self.assertEqual((len(self.incidents()), len(self.messages())), (2, 2))
        self.assertEqual(self.status()['last_check'], {'time': watch._iso(self.now), 'late': False})

    def test_message_goes_only_to_the_owner(self):
        self.subscribe_stranger()
        self.set(self.card(), status='blocked')
        self.review()
        self.assertEqual((self.recipients(), len(self.messages())), ([('telegram', '4711')], 1))

    def recipients(self):
        return [(row['platform'], row['chat']) for row in self.board.all(
            'SELECT platform, chat FROM subs WHERE task IN (SELECT id FROM tasks WHERE idempotency_key LIKE ?)', watch.KEY_PREFIX + '%')]

    def test_without_a_released_chat_nobody_is_messaged_and_the_blocked_card_stays_visible(self):
        for memory in ({}, {watch.OWNER_CHAT: None}, {watch.OWNER_CHAT: 'telegram:4711'}, {watch.OWNER_CHAT: {'platform': 'telegram'}},
                       {watch.OWNER_CHAT: {'platform': '', 'chat_id': '4711'}}, {watch.OWNER_CHAT: {'platform': 'telegram', 'chat_id': True}},
                       {watch.OWNER_CHAT: OWNER | {'user': 'x'}}, {watch.OWNER_CHAT: {'platform': 'telegram', 'chat_id': '47\n11'}}):
            with self.subTest(memory=memory):
                self.setUp()
                self.memory = memory
                self.disrupt(self.card(), times=2)
                self.review()
                self.assertEqual((self.recipients(), self.messages()), ([], []))
                incident, = self.incidents()
                self.assertEqual(incident['status'], 'blocked')
                self.assertIn('Confluence antwortet nicht', incident['body'])

    def test_unreadable_configuration_leaves_the_card_visible_as_well(self):
        with patch.object(watch, 'memory_config', side_effect=watch.SetupError('profile_config_unavailable')):
            self.disrupt(self.card(), times=2)
            self.assertEqual((self.recipients(), self.incidents()[0]['status']), ([], 'blocked'))

    def test_chat_released_during_a_disruption_gets_its_message_whatever_somebody_did_with_the_card(self):
        def blocked_again(incident):
            with closing(self.board.connect()) as db:
                self.assertTrue(self.board.block_task(db, incident, reason='Seen, waiting for the owner.', kind='needs_input'))

        for name, change in (('untouched', lambda incident: None), ('blocked with another reason', blocked_again),
                             ('scheduled', lambda incident: self.set(incident, status='scheduled')),
                             ('triage', lambda incident: self.set(incident, status='triage')),
                             ('closed', self.close_outside)):
            with self.subTest(name=name):
                self.setUp()
                self.memory = {}
                self.disrupt(self.card(), times=2)
                change(self.incidents()[0]['id'])
                self.review()
                self.memory = {watch.OWNER_CHAT: OWNER | {'thread_id': '7'}}
                self.review(3)
                message, = self.messages()
                self.assertIn('Confluence antwortet nicht', message['reason'])
                self.assertEqual((self.recipients(), self.incidents()[0]['status']), ([('telegram', '4711')], 'blocked'))

    def test_quiet_board_is_never_locked_or_created(self):
        with patch.object(self.board, 'connect', side_effect=AssertionError('opened')) as connect:
            self.board.path = self.root / 'missing.db'
            watch.review()
            connect.assert_not_called()
        self.assertFalse(self.board.path.exists())

    def test_profile_that_never_handed_anything_over_gets_no_ledger(self):
        self.review()
        self.assertFalse(self.book.path.exists())

    def test_messages_fit_the_notifier_and_carry_no_finding_or_connection_detail(self):
        for code in (*watch.EXPLAIN, 'something_new', 'service_account_scope_missing:write:page:confluence', 'x' * 200):
            reason = watch.message('0a1b2c3d', dict.fromkeys(map(str, range(128)), code))
            with self.subTest(code=code):
                self.assertLessEqual(len(reason), 160)
                self.assertTrue(reason.isprintable())
        self.disrupt(self.card(), times=3)
        stored = json.dumps([self.board.all('SELECT * FROM task_events'), self.incidents(), self.messages()])
        for private in (FINDINGS[0], str(self.root), 'fixture-account', self.cloud.target.site):
            self.assertNotIn(private, stored)

    def test_incident_card_is_not_mistaken_for_a_package(self):
        self.disrupt(self.card(), times=2)
        task = self.board.task(self.incidents()[0]['id'])
        self.assertFalse(delivery.is_handoff(task))
        self.assertIsNone(delivery.gate(tool_name='kanban_complete', args={'task_id': task.id}))


class WaitingTest(WatchCase):
    """Only a stored result ends the waiting."""

    def test_finding_waits_from_the_hand_over_on_whatever_happens_to_its_card(self):
        card = self.card(*FINDINGS)
        self.assertEqual({row['card'] for row in self.book.waiting()}, {card})
        self.board.delete(card)
        self.assertEqual(self.status()['waiting'], 3)

    def test_hand_off_of_an_older_version_waits_as_soon_as_it_is_seen(self):
        for name, body in (('readable', None), ('unreadable', 'Changed by somebody')):
            with self.subTest(name=name):
                self.setUp()
                with patch.object(delivery, 'register'):
                    card = self.card(*FINDINGS[:2])
                if body:
                    self.set(card, body=body)
                self.assertFalse(self.book.path.exists())
                self.review()
                self.assertEqual(self.status()['waiting'], 1 if body else 2)
                self.board.delete(card)
                self.review()
                self.assertEqual(len(self.messages()), 1)

    def test_outbox_keeps_its_copy_until_the_ledger_knows_the_card(self):
        outbox = auto.Outbox(self.root)
        outbox.enqueue('scope', 'session', (('measured', FINDINGS[0]),), auto.destination_key(self.cloud.target))
        with patch.object(self, 'home', self.root / 'profiles' / 'missing'), patch.object(
                sys.modules['hermes_cli.profiles'], 'get_profile_dir', lambda _name: self.root / 'profiles' / 'missing'):
            self.profile = 'default'
            for _ in range(2):
                with self.assertRaisesRegex(ObservationError, 'publication_journal_unavailable'):
                    outbox.flush('scope', auto.create_card)
        self.assertEqual(outbox.pending_findings(), 1)
        outbox.flush('scope', auto.create_card)
        self.profile = 'brain'
        self.assertEqual((outbox.pending_findings(), len(self.book.waiting())), (0, 1))
        self.assertEqual(self.board.all('SELECT count(*) AS cards FROM tasks WHERE idempotency_key LIKE ?', auto.KEY_PREFIX + '%'),
                         [{'cards': 1}])

    def test_deadline_counts_from_the_outbox_and_not_from_the_card(self):
        outbox = auto.Outbox(self.root)
        destination = auto.destination_key(self.cloud.target)
        outbox.enqueue('scope', 'session', (('measured', FINDINGS[0]),), destination)
        self.now += watch.LONGEST_WAIT
        self.review()
        self.assertEqual((self.messages(), self.status()['state']), ([], 'waiting'))
        self.now += 1
        accepted, = outbox.pending(self.now).values()
        outbox.flush('scope', lambda key, body: auto.create_card(key, body, since=accepted))
        self.review()
        self.assertEqual(len(self.messages()), 1)

    def test_package_stuck_in_the_outbox_is_reported_by_its_own_profile_until_it_has_a_card(self):
        outbox = auto.Outbox(self.root)
        outbox.enqueue('changed setup', 'session', (('measured', FINDINGS[0]),), auto.destination_key(self.cloud.target))
        self.now += watch.LONGEST_WAIT + 1
        for _ in range(3):
            self.review()
            watch.review()  # The brain profile has another outbox and must not call this one settled.
        incident, = self.incidents()
        self.assertEqual((incident['status'], len(self.messages()), self.status()['state']), ('blocked', 1, 'failing'))
        self.assertIn('Einrichtung', self.messages()[0]['reason'])
        self.assertNotIn(FINDINGS[0], incident['body'])
        outbox.flush('changed setup', auto.create_card)
        self.review()
        self.assertEqual((self.incidents()[0]['status'], len(self.messages())), ('done', 1))

    def test_card_closed_before_this_version_is_left_alone(self):
        with patch.object(delivery, 'register'):
            card = self.card()
        self.close_outside(card)
        self.review(2)
        self.assertEqual((self.incidents(), self.messages(), self.status()['waiting']), ([], [], 0))

    def test_card_closed_during_its_write_waits_until_the_page_is_confirmed(self):
        """The old worker is still alive when somebody closes its card."""
        for moment, created in (('noted', 0), ('sending', 1)):
            with self.subTest(moment=moment):
                self.setUp()
                card, choose, request = self.card(), delivery.Ledger.choose, self.cloud.request

                def close_now():
                    if self.board.task(card).status == 'running':
                        self.close_outside(card)

                def noted(*args):
                    if moment == 'noted':
                        close_now()
                    choose(*args)

                def sending(method, url, **kwargs):
                    if moment == 'sending' and method == 'POST' and url.endswith('/pages'):
                        close_now()
                    return request(method, url, **kwargs)

                with patch.object(delivery.Ledger, 'choose', noted), patch.object(self.cloud, 'request', sending):
                    result, = self.worker(card, self.publish)
                self.assertEqual((result['result'], len(self.cloud.created())), ('failed', created))
                self.review()
                self.assertEqual((self.status()['waiting'], len(self.messages())), (1, 1))
                if created:  # Nobody can tell this from Auto-Write being switched off, so it stays held until Check and Apply.
                    self.now += 1000
                    watch.resend()
                    self.assertEqual(self.run_card(card)[0]['reason'], 'brain_publication_paused')
                    self.generation = 'applied-again'
                self.now += 1000
                self.assertEqual(watch.resend(), ([card], []))
                self.succeed(card)
                self.review()
                self.assertEqual((len(self.cloud.created()), self.status()['waiting'], self.incidents()[0]['status']), (1, 0, 'done'))

    def test_declined_finding_is_neither_a_success_nor_a_disruption(self):
        card = self.card()
        self.worker(card, self.decline, self.close, lambda: self.close('kanban_block'))
        self.overdue()
        self.assertEqual(self.board.task(card).status, 'blocked', 'The card itself stays visible for a person')
        self.assertEqual((self.incidents(), self.messages(), self.status()['waiting']), ([], [], 0))
        self.assertEqual((self.status()['state'], self.status()['last_success']), ('unproven', None))

    def test_disruption_ends_although_a_declined_finding_still_waits_for_a_person(self):
        card = self.card(*FINDINGS[:2])
        self.worker(card, lambda: self.decline(1))
        self.reclaim(card)
        self.disrupt(card, times=2)
        self.assertEqual([row['status'] for row in self.incidents()], ['blocked'])
        self.assertEqual(self.worker(card, self.publish, lambda: self.close('kanban_block'))[1], 'closed')
        self.review()
        self.assertEqual((self.board.task(card).status, [row['status'] for row in self.incidents()], len(self.messages())),
                         ('blocked', ['done'], 1))


class BoardsTest(WatchCase):
    """The brain profile has one ledger, but there can be several boards. A worker or a session sees only its own."""

    def setUp(self):
        super().setUp()
        self.main, self.second = self.board.path, self.root / 'second.db'
        self.use(self.second)
        self.board.create()
        self.there = self.card(FINDINGS[1], key='b')
        self.use(self.main)
        self.here = self.card()

    def use(self, path):
        self.board.path = path

    def test_card_on_another_board_is_not_taken_for_a_deleted_one(self):
        self.review(3)
        self.assertEqual((self.incidents(), self.messages(), self.status()['waiting']), ([], [], 2))
        for path, card in ((self.main, self.here), (self.second, self.there)):
            self.use(path)
            self.set(card, status='blocked')
            self.review(3)
        for path, card in ((self.main, self.here), (self.second, self.there)):
            self.use(path)
            self.review()
            incident, = self.incidents()
            self.assertEqual((incident['status'], len(self.messages()), incident['body'].count('- t_')), ('blocked', 1, 1))
            self.assertIn(f'- {card}: ', incident['body'])

    def test_one_command_reaches_every_board(self):
        self.close_outside(self.here)
        self.use(self.second)
        self.close_outside(self.there)
        self.assertEqual(watch.resend(), (sorted([self.here, self.there]), []))
        for path, card in ((self.main, self.here), (self.second, self.there)):
            self.use(path)
            self.succeed(card)
        self.assertEqual(self.status()['waiting'], 0)

    def test_cards_of_a_board_that_is_gone_are_reported_once_by_another_one(self):
        self.second.unlink()
        self.review(3)
        incident, = self.incidents()
        self.assertEqual(len(self.messages()), 1)
        self.assertIn(f'- {self.there}: Karte gel', incident['body'])
        self.assertEqual(watch.resend(), ([self.here], [self.there]))
        self.assertFalse(self.second.exists())


class ResendTest(WatchCase):
    """After the last attempt only a person starts a card again, with one command for all of them."""

    def test_no_save_and_no_review_ever_wakes_a_parked_card(self):
        """From the review: two checks with the same old view of the board gave a card a third extra attempt."""
        exhausted = self.card()
        self.exhaust(exhausted)
        self.now += 60
        self.succeed(self.card(FINDINGS[1], key='b'))
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _: watch.review(), range(8)))
        self.review(3)
        row, = self.book.waiting()
        self.assertEqual((self.board.task(exhausted).status, row['attempts']), ('scheduled', delivery.MAX_ATTEMPTS))

    def test_one_command_sends_everything_that_waits(self):
        parked = self.card()
        self.exhaust(parked)
        dated = self.card('A finding that waits for its date.', key='b')
        self.cloud.faults.append(FAILED_READ)
        self.run_card(dated)
        others = {status: self.card(f'A finding on a card that is {status}.', key=key)
                  for key, status in zip('cdef', ('blocked', 'triage', 'done', 'archived'))}
        for status, card in others.items():
            self.set(card, status=status)
        running, gone = self.card('A finding that is being sent.', key='1'), self.card('A finding on a deleted card.', key='2')
        saved, declined = self.card(FINDINGS[1], key='3'), self.card(FINDINGS[2], key='4')
        self.succeed(saved)
        self.worker(declined, self.decline, lambda: self.close('kanban_block'))
        self.board.claim(running)
        self.board.delete(gone)
        self.review()

        sent, lost = watch.resend()
        self.assertEqual((set(sent), lost), ({parked, dated, running, *others.values()}, [gone]))
        self.assertEqual([self.board.task(card).status for card in (running, saved, declined)], ['running', 'done', 'blocked'])
        for card in (parked, dated, *others.values()):
            self.assertEqual((self.board.task(card).status, self.board.task(card).completed_at), ('ready', None))
            self.succeed(card)
        self.reclaim(running)
        self.succeed(running)
        self.review()
        row, = self.book.waiting()
        self.assertEqual((row['card'], self.incidents()[-1]['status']), (gone, 'blocked'), 'A deleted card keeps its disruption open')
        self.assertEqual(len(self.cloud.created()), len(sent) + 1)

    def test_repeated_command_never_makes_a_second_page(self):
        card = self.card()
        self.cloud.faults.append(('create', 'after', WireError(0)))
        self.run_card(card)
        for _ in range(3):
            self.now += 1000
            watch.resend()
        self.succeed(card)
        self.assertEqual(watch.resend(), ([], []))
        self.assertEqual((len(self.cloud.created()), self.board.task(card).status), (1, 'done'))

    def test_command_line(self):
        """As Hermes loads it: cli.py alone, below a package that never ran the plugin's __init__.py."""
        root = Path(__file__).resolve().parents[1]
        package = module('cb_cli_fixture')
        package.__path__ = [str(root)]
        spec = importlib.util.spec_from_file_location('cb_cli_fixture.cli', root / 'cli.py')
        with patch.dict(sys.modules, {'cb_cli_fixture': package}):
            cli = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cli)
            parser = argparse.ArgumentParser()
            cli.register_cli(parser)

            def run():
                args, shown = parser.parse_args(['resend']), io.StringIO()
                with redirect_stdout(shown):
                    args.func(args)
                return shown.getvalue()

            self.assertEqual(run(), 'Sending again: nothing waits\n')
            card, gone = self.card(), self.card(FINDINGS[1], key='b')
            self.close_outside(card)
            self.board.delete(gone)
            self.assertEqual(run(), f'Sending again: {card}\nDeleted from the board, their text is lost: {gone}\n')
            self.assertEqual(self.board.task(card).status, 'ready')
            with self.assertRaises(SystemExit), patch.object(sys, 'stderr', io.StringIO()):
                parser.parse_args([])


class StatusTest(WatchCase):
    def test_nothing_recorded_is_not_reported_as_working(self):
        self.assertEqual(self.status(), {'state': 'unproven', 'waiting': 0, 'last_success': None, 'last_failure': None, 'last_check': None})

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
                self.wake_up()
                self.worker(card, self.close, self.close)
                self.assertEqual((self.board.task(card).status, len(self.messages())), ('scheduled', 1))
                self.wake_up()
                self.assertEqual(self.run_card(card, 3)[-1], 'closed')
                self.assertEqual((self.status()['state'], self.status()['waiting'], len(self.cloud.created())), ('ok', 0, 3))

    def test_waiting_failing_and_recovered(self):
        card = self.card(*FINDINGS)
        self.assertEqual((self.status()['state'], self.status()['waiting']), ('waiting', 3))
        self.cloud.faults.append(FAILED_READ)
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

    def test_last_complete_check_is_shown_and_warns_once_it_is_too_old(self):
        self.card()
        self.review()
        checked = self.now
        for wait, late in ((watch.LONGEST_WAIT, False), (1, True)):
            self.now += wait
            self.assertEqual(self.status()['last_check'], {'time': watch._iso(checked), 'late': late})

    def test_unreadable_board_or_ledger_is_unknown_never_ok(self):
        self.run_card(self.card())
        self.assertEqual(self.status()['state'], 'ok')
        with patch.object(delivery, 'ledger', side_effect=OSError('private path')), self.assertLogs(watch.__name__, 'WARNING') as logs:
            self.assertEqual(self.status(), {'state': 'unknown', 'waiting': None, 'last_success': None, 'last_failure': None,
                                             'last_check': None})
        self.assertNotIn('private path', ' '.join(logs.output))

    def test_reading_the_status_creates_nothing(self):
        before = sorted(self.root.rglob('*'))
        self.profile = 'default'
        self.status()
        self.assertEqual(sorted(self.root.rglob('*')), before)


if __name__ == '__main__':
    unittest.main()
