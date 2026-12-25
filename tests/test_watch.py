"""Whatever waits is counted, listed once it is overdue and can be sent again, and the status claims no more than was verified."""
import argparse
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime
import importlib.util
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from board_fixture import FINDINGS, BrainCase, Killed, handoffs
from central_brain import auto_observe as auto, delivery, old_handoffs, watch
from central_brain.observation_writer import ObservationError
from central_brain.service_account import WireError
from test_host_integration import module

FAILED_READ = ('search', 'before', WireError(500))
UNAVAILABLE = ObservationError('publication_journal_unavailable')
STAT, ITERDIR, CARDS = Path.stat, Path.iterdir, old_handoffs.cards
NOTHING = {'state': 'unproven', 'waiting': 0, 'last_success': None, 'last_failure': None, 'overdue': [], 'declined': [], 'held': None,
           'old': None}
CARD_STATES = ('todo', 'ready', 'running', 'scheduled', 'blocked', 'triage', 'done', 'archived')


def denied(path):
    raise PermissionError(13, 'Permission denied', str(path))


class WatchCase(BrainCase):
    def disrupt(self, *cards, times=1):
        for _ in range(times):
            for card in cards:
                self.cloud.faults.append(FAILED_READ)
                self.run_card(card)
            self.wake_up()

    def succeed(self, *cards, count=1):
        for card in cards:
            self.assertEqual(self.run_card(card, count)[-1], 'closed')

    def wake_up(self):
        self.now += delivery.RETRY_DELAYS[-1] + 2
        self.board.tick()

    def set(self, card, **values):
        with closing(self.board.connect()) as db, db:
            db.execute(f'UPDATE tasks SET {", ".join(name + "=?" for name in values)} WHERE id=?', (*values.values(), card))

    def close_outside(self, card):
        """The command line closes a card without any tool call, so the gate never sees it."""
        with closing(self.board.connect()) as db:
            self.assertTrue(self.board.complete_task(db, card))

    def check(self):
        """The scheduled command, in the default profile."""
        with patch.object(self, 'profile', 'default'):
            return watch.check()

    def status(self):
        return watch.status(self.cloud.target)

    def overdue(self):
        return [(row['card'], row['reason']) for row in self.status()['overdue']]

    def hand_off_cards(self):
        return self.board.all('SELECT id, status, body FROM tasks WHERE idempotency_key LIKE ? ORDER BY rowid', auto.KEY_PREFIX + '%')


class CheckTest(WatchCase):
    def test_ordinary_waiting_is_silent_and_the_deadline_makes_it_overdue(self):
        for name, prepare, reason in (
                ('not started', lambda card: None, 'not_processed'),
                ('waits behind another card', lambda card: self.set(card, status='todo'), 'not_processed'),
                ('worker always dies', lambda card: self.board.claim(card), 'not_processed'),
                ('waits for its date', lambda card: (self.cloud.faults.append(FAILED_READ), self.run_card(card)), 'read_unavailable')):
            with self.subTest(name=name):
                self.setUp()
                card = self.card()
                prepare(card)
                self.now += watch.LONGEST_WAIT
                self.assertEqual((self.check(), self.overdue()), ('', []))
                self.now += 1
                self.assertEqual(self.overdue(), [(card, reason)])
                self.assertIn(f'- {watch.EXPLAIN[reason]}: {card}', self.check())

    def test_reminder_comes_back_until_the_last_overdue_finding_has_a_result(self):
        """From the review: a message lost by a fast recovery, and an alarm left open for good. Nothing is remembered any more."""
        first, second = self.card(), self.card(*FINDINGS[1:], key='b')
        self.now += watch.LONGEST_WAIT + 1
        for _ in range(3):
            self.assertIn('3 Beobachtungen', self.check())
        self.succeed(first)
        for _ in range(3):
            reminder = self.check()
            self.assertIn('2 Beobachtungen', reminder)
            self.assertNotIn(first, reminder)
        self.run_card(second, 2)
        self.assertEqual((self.check(), self.status()['overdue']), ('', []))

    def test_check_and_status_change_no_card_and_no_file(self):
        self.disrupt(self.card(), self.card(FINDINGS[1], key='b'))
        self.close_outside('t_1')

        def everything():
            return self.board.all('SELECT * FROM tasks'), self.board.all('SELECT * FROM task_events'), {
                path: path.read_bytes() for path in self.root.rglob('*') if path.is_file()}

        self.check()
        before = everything()
        self.assertTrue(self.check())
        self.status()
        self.assertEqual(everything(), before)

    def test_owner_sets_the_deadline(self):
        for value, hours in ((1, 1), (0.5, 0.5), (48, 48), (0, 6), (-1, 6), ('1', 6), (True, 6), (None, 6)):
            with self.subTest(value=value):
                self.setUp()
                self.memory = {watch.OVERDUE_HOURS: value}
                self.card()
                self.now += hours * 3600
                self.assertEqual(self.check(), '')
                self.now += 1
                self.assertTrue(self.check())
        with patch.object(watch, 'memory_config', side_effect=watch.SetupError('profile_config_unavailable')):
            self.assertEqual(watch.longest_wait(), watch.LONGEST_WAIT)

    def test_card_that_nothing_will_start_again_is_overdue_at_once(self):
        for name, stop, reason in (
                ('blocked', lambda card: self.set(card, status='blocked'), 'not_processed'),
                ('triage', lambda card: self.set(card, status='triage'), 'not_processed'),
                ('parked without a date', lambda card: self.set(card, status='scheduled'), 'not_processed'),
                ('closed', self.close_outside, 'card_closed'),
                ('archived', lambda card: self.set(card, status='archived'), 'card_closed'),
                ('deleted', lambda card: self.board.delete(card), 'card_gone')):
            with self.subTest(name=name):
                self.setUp()
                card = self.card()
                stop(card)
                (shown, found), = self.overdue()
                self.assertEqual((found, shown.startswith('Paket ') if name == 'deleted' else shown), (reason, name == 'deleted' or card))
                self.assertIn(watch.EXPLAIN[reason], self.check())
                self.assertEqual((self.status()['state'], self.status()['waiting']), ('failing', 1))

    def test_finding_without_attempts_left_is_overdue_although_its_card_has_another_date(self):
        card = self.card(*FINDINGS[:2])
        self.cloud.faults.extend([FAILED_READ] * 2)
        self.run_card(card, 2)
        with delivery.ledger()._open() as db:
            db.execute('UPDATE attempts SET due=NULL WHERE rowid=1')
        self.assertEqual((self.board.task(card).status, self.overdue()), ('scheduled', [(card, 'read_unavailable')]))

    def test_long_list_stays_short(self):
        for number in range(13):
            self.close_outside(self.card(f'Finding number{number} stays on its card.', key=str(number)))
        reminder = self.check()
        self.assertIn('13 Beobachtungen', reminder)
        self.assertIn('t_10 und 3 weitere', reminder)
        self.assertEqual(len(reminder.splitlines()), 3)

    def test_reminder_and_status_carry_no_finding_or_connection_detail(self):
        self.disrupt(self.card(), times=2)
        self.board.delete(self.card(FINDINGS[1], key='b'))
        self.queue(FINDINGS[2], session='c')
        self.now += watch.LONGEST_WAIT + 1
        shown = self.check() + json.dumps(self.status())
        self.assertIn('Paket ', shown)
        for private in (*FINDINGS, str(self.root), 'fixture-account'):
            self.assertNotIn(private, shown)

    def test_ledger_that_cannot_be_read_is_an_error_and_never_silence(self):
        self.card()
        with patch.object(delivery.Ledger, 'waiting', side_effect=UNAVAILABLE), self.assertRaises(ObservationError):
            self.check()
        with patch.object(delivery.Ledger, '_open', side_effect=UNAVAILABLE):
            self.now += watch.LONGEST_WAIT + 1
            self.assertTrue(self.check(), 'Reading needs no write lock')


class WaitingTest(WatchCase):
    """There is one question, and only a stored result ends the waiting."""

    def test_finding_waits_from_the_outbox_on_whatever_happens_to_its_card(self):
        self.queue(*FINDINGS)
        self.assertEqual((self.status()['waiting'], self.status()['state']), (3, 'waiting'))
        card, = self.hand_over()
        self.assertEqual(self.status()['waiting'], 3)
        self.board.delete(card)
        self.assertEqual(self.status()['waiting'], 3)

    def test_deadline_counts_from_the_outbox_and_not_from_the_card(self):
        self.queue()
        self.now += watch.LONGEST_WAIT + 1
        card, = self.hand_over()
        self.assertEqual(self.overdue(), [(card, 'not_processed')])

    def test_package_that_never_got_a_card_is_overdue(self):
        self.queue()
        self.now += watch.LONGEST_WAIT + 1
        (name, reason), = self.overdue()
        self.assertEqual((name[:6], reason), ('Paket ', 'no_card'))
        self.assertIn('Einrichtung', self.check())

    def test_text_leaves_the_outbox_once_every_finding_has_a_result(self):
        card = self.card(*FINDINGS[:2])
        self.worker(card, self.publish)
        delivery.forget_saved()
        self.assertEqual(len(self.outbox.unsaved()), 1, 'One of two is saved')
        self.reclaim(card)
        self.run_card(card, 2)
        delivery.forget_saved()
        self.assertEqual(self.outbox.unsaved(), [])
        self.assertNotIn(FINDINGS[0], str(self.outbox.unsaved()))
        self.assertFalse(self.outbox.enqueue('scope', 'a', [('measured', text) for text in FINDINGS[:2]],
                                             auto.destination_key(self.cloud.target)), 'Its key still prevents a second hand-over')
        self.card(FINDINGS[2], key='c')
        with patch.object(delivery.Ledger, 'waiting', side_effect=UNAVAILABLE), self.assertLogs(auto.__name__, 'WARNING'):
            delivery.forget_saved()
        self.assertEqual(len(self.outbox.unsaved()), 1)

    def test_every_profile_that_hands_over_is_asked(self):
        other = auto.Outbox(self.root / 'profiles' / 'other')
        other.path.parent.mkdir()
        other.enqueue('scope', 'session', [('measured', FINDINGS[0])], auto.destination_key(self.cloud.target))
        self.queue(FINDINGS[1])
        self.assertEqual(self.status()['waiting'], 2)

    def test_card_on_another_board_is_asked_as_well_and_a_board_that_is_gone_stays_gone(self):
        for name, leave in (('deleted', lambda path: path.unlink()), ('archived', self.archive)):
            with self.subTest(board=name):
                self.setUp()
                second = self.side_board() if name == 'archived' else self.root / 'second.db'
                if name == 'deleted':
                    self.on(second, self.board.create)
                there = self.on(second, self.card)
                self.assertEqual((self.status()['waiting'], self.overdue()), (1, []))
                self.on(second, self.close_outside, there)
                self.assertEqual(self.overdue(), [(there, 'card_closed')])
                self.assertEqual(watch.resend(), ([there], []))
                self.assertEqual(self.on(second, self.board.task, there).status, 'ready')
                leave(second)
                self.assertEqual([reason for _, reason in self.overdue()], ['board_unread'])
                (moved,), left = watch.resend()
                self.assertEqual((second.exists(), left, self.board.task(moved).status), (False, [], 'ready'))
                self.succeed(moved)
                self.assertEqual((self.status()['waiting'], self.status()['state'], self.check()), (0, 'ok', ''))

    def test_board_that_cannot_be_read_hides_nothing_and_gets_no_second_card(self):
        second = self.side_board()
        there, here = self.on(second, self.card), self.card(FINDINGS[1], key='b')
        self.close_outside(here)
        whole = second.read_bytes()
        for damaged in (b'This is no database. ' * 100, b''):
            with self.subTest(damaged=damaged[:10]):
                second.write_bytes(damaged)
                (missing, reason), (closed, _) = self.overdue()
                self.assertEqual((missing[:6], reason, closed, self.status()['waiting']), ('Paket ', 'board_unread', here, 2))
                self.assertIn(watch.EXPLAIN['board_unread'], self.check())
                self.assertEqual(watch.resend(), ([here], [missing]))
                self.close_outside(here)
        self.assertEqual(len(self.hand_off_cards()), 1, 'Its card may still be there, so it gets no other one')
        second.write_bytes(whole)
        self.assertEqual(set(watch.resend()[0]), {there, here})

    def test_package_without_a_card_waits_however_long_and_every_flush_keeps_it(self):
        """From the review: an ordinary flush after 30 days dropped a package that never got a card."""
        self.queue()
        for days in (8, 31, 400):
            with self.subTest(days=days):
                self.now += days * 24 * 3600
                self.assertEqual(self.outbox.flush('another scope', auto.create_card, self.board.path), 0)
                with self.assertRaises(OSError):
                    self.outbox.flush('scope', lambda *_: (_ for _ in ()).throw(OSError('no board')), self.board.path)
                delivery.forget_saved()
                self.assertEqual((self.status()['waiting'], [reason for _, reason in self.overdue()]), (1, ['no_card']))
                self.assertIn('1 Beobachtung ist', self.check())
        with patch.object(self, 'profile', 'default'):
            (card,), left = watch.resend()
        self.succeed(card)
        self.assertEqual((left, self.status()['waiting'], self.check()), ([], 0, ''))

    def test_package_of_a_preview_version_waits_until_a_person_sends_it(self):
        self.queue()
        with self.outbox.transaction() as db:
            db.execute('UPDATE packages SET scope=NULL')
        self.record_old()
        self.now += 31 * 24 * 3600
        self.assertEqual((self.hand_over(), self.status()['waiting'], [reason for _, reason in self.overdue()]), ([], 1, ['no_card']))
        with patch.object(self, 'profile', 'default'):
            (card,), _ = watch.resend()
        self.succeed(card)
        self.assertEqual((self.status()['waiting'], self.check()), (0, ''))

    def test_profile_that_cannot_be_looked_at_is_an_error_and_not_an_empty_one(self):
        other = self.root / 'profiles' / 'other'
        other.mkdir()
        (self.root / 'profiles' / 'a file.txt').write_text('no profile', encoding='utf-8')
        self.assertEqual(self.check(), '')
        with patch.object(Path, 'stat', autospec=True, side_effect=lambda path, **kwargs: (_ for _ in ()).throw(PermissionError(path))
                          if other in path.parents else STAT(path, **kwargs)):
            with self.assertRaises(PermissionError):
                self.check()
            self.assertEqual(self.status()['state'], 'unknown')
        for folder in ('profiles', 'kanban/boards', 'kanban/boards/_archived'):
            with self.subTest(folder=folder):
                (self.root / folder).mkdir(parents=True, exist_ok=True)
                with patch.object(Path, 'iterdir', autospec=True, side_effect=lambda path: (_ for _ in ()).throw(PermissionError(path))
                                  if path == (self.root / folder).resolve() or path == self.root / folder else ITERDIR(path)):
                    with self.assertRaises(PermissionError):
                        self.check()
                    self.assertEqual(self.status()['state'], 'unknown')

    def test_changed_card_waits_and_is_sent_with_the_original_text(self):
        card = self.card()
        body = self.board.task(card).body
        self.set(card, body='Changed by somebody')
        self.assertEqual(self.status()['waiting'], 1)
        watch.resend()
        self.assertEqual(self.board.task(card).body, body)
        self.succeed(card)

    def test_text_this_version_does_not_take_waits_as_a_whole_and_stops_nothing_else(self):
        """A filter that became stricter since the finding was accepted."""
        with patch.object(auto, 'safe_candidate', return_value=True):
            refused = self.card('Too short', key='b')
        saved = self.card()
        self.assertEqual(self.status()['waiting'], 2)
        self.succeed(saved)
        result, asked, parked = self.worker(refused, self.publish, self.close, self.close)
        self.assertEqual((result['result'], self.board.task(refused).status, self.status()['waiting']), ('failed', 'scheduled', 1))
        self.assertIn('index 0', asked)
        self.assertIn('1 von 1', parked)

    def test_note_on_a_card_is_no_new_finding_once_the_package_is_settled(self):
        """Found by the random order: a refused package was forgotten, and a changed card brought it back for good."""
        for settled, waiting in ((1, 1), (2, 0)):
            for result in ('decline', 'publish'):
                with self.subTest(settled=settled, result=result):
                    self.setUp()
                    card = self.card(*FINDINGS[:2])
                    self.worker(card, *[lambda index=index: getattr(self, result)(index) for index in range(settled)])
                    delivery.forget_saved()
                    self.set(card, status='blocked', body='A person has noted something here.')
                    self.assertEqual(self.status()['waiting'], waiting)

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
                self.assertEqual(self.overdue(), [(card, 'card_closed')])
                if created:  # Nobody can tell this from Auto-Write being switched off, so it stays held until Check and Apply.
                    self.now += 1000
                    watch.resend()
                    self.assertEqual(self.run_card(card)[0]['reason'], 'brain_publication_paused')
                    self.generation = 'applied-again'
                self.now += 1000
                self.assertEqual(watch.resend(), ([card], []))
                self.succeed(card)
                self.assertEqual((len(self.cloud.created()), self.status()['waiting'], self.check()), (1, 0, ''))


class SwitchedOffTest(WatchCase):
    """Auto-Observe is off. What has no card yet stays here and is not sent, it is on hold and in nobody's way."""
    HELD = '{} angehalten, Auto-Observe ist aus (Profil {}, seit {}). Beim Wiedereinschalten werden sie gesendet.'

    def day(self):
        return datetime.fromtimestamp(self.now).strftime('%d.%m.%Y')

    def held(self):
        """What the status and the reminder say, which must be the same."""
        shown = self.status()['held']
        self.assertEqual([line for line in self.check().splitlines() if 'angehalten' in line], ['Central Brain: ' + shown] if shown else [])
        return shown

    def test_what_has_no_card_is_held_however_long_and_sent_once_it_is_on_again(self):
        sent, since = self.card(FINDINGS[2], key='b'), self.day()
        self.queue(*FINDINGS[:2])
        self.off = {self.root}
        for days in (0, 1, 400):
            self.now += days * 24 * 3600
            self.boundary()
            self.assertEqual((self.held(), self.status()['waiting']), (self.HELD.format(2, 'default', since), 3 - (days > 0)))
            self.assertEqual((self.overdue(), self.status()['declined'], len(self.hand_off_cards())), ([], [], 1))
            sent_again, (left,) = watch.resend()
            self.assertEqual((sent_again, left[:6]), ([sent] if days == 0 else [], 'Paket '))
            if days == 0:
                self.succeed(sent)  # What has a card goes on as usual.
                self.assertEqual(self.status()['state'], 'waiting')
        self.assertEqual(self.check(), 'Central Brain: ' + self.HELD.format(2, 'default', since), 'Nothing else is wrong')
        self.off = set()
        self.assertEqual((self.held(), [reason for _, reason in self.overdue()]), (None, ['no_card']))
        self.boundary()
        card = self.hand_off_cards()[-1]['id']
        self.succeed(card, count=2)
        self.assertEqual((self.status()['waiting'], self.check(), len(self.cloud.created()), len(self.hand_off_cards())), (0, '', 3, 2))

    def test_card_whose_note_is_missing_goes_on_and_gets_no_second_one(self):
        """From the review: switched off right after the card was created, its finding was declined for good."""
        for begun in (False, True):
            with self.subTest(begun=begun):
                self.setUp()
                self.queue()
                with patch.object(auto.Outbox, 'handed_over', side_effect=Killed), self.assertRaises(Killed):
                    self.boundary()
                card, = [row['id'] for row in self.hand_off_cards()]
                self.off = {self.root}
                self.boundary()
                self.assertEqual((self.held(), self.status()['waiting'], self.status()['declined'], len(self.outbox.unsaved())), (None, 1, [], 1))
                if begun:
                    self.kill(card, self.publish, 'create', 'after')
                    self.reclaim(card)
                    self.boundary()
                    self.assertEqual((self.status()['waiting'], len(self.outbox.unsaved())), (1, 1))
                self.off = set()
                self.boundary()
                self.assertEqual([row['id'] for row in self.hand_off_cards()], [card])
                self.assertEqual(self.outbox.queued('scope'), [], 'The note is there now')
                self.succeed(card)
                self.assertEqual((len(self.cloud.created()), self.status()['waiting'], self.check()), (1, 0, ''))

    def test_text_stays_while_the_brain_profile_is_gone(self):
        """From the review: without a place for a result the only text was dropped."""
        self.queue()
        kept = self.home.rename(self.root / 'kept')
        self.off = {self.root}
        self.boundary()
        self.assertEqual(([reason for _, reason in self.overdue()], self.held(), len(self.outbox.unsaved())), (['brain_gone'], None, 1))
        self.assertFalse(self.home.exists())
        kept.rename(self.home)
        self.assertEqual((self.held(), self.status()['waiting'], self.status()['old']), (self.HELD.format(1, 'default', self.day()), 1, None))
        self.off = set()
        self.boundary()
        self.succeed(self.hand_off_cards()[0]['id'])
        self.assertEqual((self.status()['waiting'], self.check()), (0, ''))

    def test_no_command_makes_a_new_card_while_it_is_off(self):
        card = self.card()
        self.board.delete(card)
        self.off = {self.root}
        sent, (left,) = watch.resend()
        self.assertEqual((sent, left[:6], self.hand_off_cards(), self.held()), ([], 'Paket ', [], None))
        self.assertEqual([reason for _, reason in self.overdue()], ['card_gone'], 'A person has to send it, so it is not on hold')
        self.off = set()
        (again,), left = watch.resend()
        self.succeed(again)
        self.assertEqual((left, self.status()['waiting'], self.check()), ([], 0, ''))

    def test_saved_text_leaves_the_outbox_although_it_is_off(self):
        self.succeed(self.card())
        self.off = {self.root}
        self.boundary()
        self.assertEqual((self.outbox.unsaved(), self.status()['old'], self.check()), ([], None, ''))

    def test_setting_of_each_profile_counts_for_its_own_packages(self):
        other = auto.Outbox(self.root / 'profiles' / 'other')
        other.path.parent.mkdir()
        other.enqueue('scope', 'session', [('measured', text) for text in FINDINGS[:2]], auto.destination_key(self.cloud.target))
        self.queue(FINDINGS[2])
        for off, shown in ((set(), None), ({other.path.parent}, (2, 'other')), ({self.root}, (1, 'default')),
                           ({self.root, other.path.parent}, (3, 'default, other'))):
            with self.subTest(shown=shown):
                self.off = off
                self.assertEqual(self.held(), shown and self.HELD.format(*shown, self.day()))
                self.assertEqual((self.status()['waiting'], self.status()['state']), (3, 'waiting'))


class ResendTest(WatchCase):
    """After the last attempt only a person starts a card again, with one command for all of them."""

    def test_nothing_but_the_command_wakes_a_parked_card(self):
        parked = self.card()
        self.disrupt(parked, times=len(delivery.RETRY_DELAYS) + 1)
        self.succeed(self.card(FINDINGS[1], key='b'))
        for _ in range(3):
            self.check()
            self.wake_up()
        self.assertEqual((self.board.task(parked).status, self.overdue()), ('scheduled', [(parked, 'read_unavailable')]))

    def test_one_command_sends_everything_that_waits(self):
        parked = self.card()
        self.disrupt(parked, times=len(delivery.RETRY_DELAYS) + 1)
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
        self.queue('A finding that never got a card.', session='6')

        with patch.object(self, 'profile', 'default'):
            sent, left = watch.resend()
        known = {parked, dated, running, *others.values()}
        self.assertEqual((known - set(sent), left), (set(), []))
        self.assertEqual(len(set(sent) - known), 2, 'New cards for the deleted one and for the one that never had any')
        self.assertEqual([self.board.task(card).status for card in (running, saved, declined)], ['running', 'done', 'blocked'])
        for card in set(sent) - {running}:
            self.assertEqual((self.board.task(card).status, self.board.task(card).completed_at), ('ready', None))
            self.succeed(card)
        self.reclaim(running)
        self.succeed(running)
        self.assertEqual((self.status()['waiting'], self.check(), len(self.cloud.created())), (0, '', len(sent) + 1))

    def test_repeated_command_never_makes_a_second_page_or_card(self):
        card = self.card()
        self.cloud.faults.append(('create', 'after', WireError(0)))
        self.run_card(card)
        for _ in range(3):
            self.now += 1000
            watch.resend()
        self.succeed(card)
        self.assertEqual(watch.resend(), ([], []))
        self.assertEqual((len(self.cloud.created()), self.board.task(card).status, len(self.hand_off_cards())), (1, 'done', 1))

    def test_command_that_was_overtaken_leaves_nothing_wrong_behind(self):
        """From the review: a check that was overtaken opened a settled incident again, for good."""
        card = self.card()
        self.set(card, status='blocked')
        old = watch._look()
        watch.resend()
        self.succeed(card)
        with patch.object(watch, '_look', return_value=old):
            self.assertEqual(watch.resend(), ([card], []))
        self.assertEqual((self.status()['waiting'], self.check()), (0, ''))
        self.assertEqual((self.run_card(card)[-1], len(self.cloud.created())), ('closed', 1))

    def test_package_without_a_card_needs_the_opt_in_of_its_own_profile(self):
        self.queue()
        for name, setting in (('switched off', False), ('not configured', None)):
            with self.subTest(name=name), patch.object(watch, 'observing', side_effect={self.root: setting}.get):
                sent, (left,) = watch.resend()
                self.assertEqual((sent, left[:6], self.hand_off_cards()), ([], 'Paket ', []))
        self.assertEqual(self.status()['waiting'], 1)
        (card,), left = watch.resend()
        self.assertEqual((left, self.board.task(card).status), ([], 'ready'))
        self.assertEqual(self.outbox.queued('scope'), [], 'Noted as handed over, so no session does it again')

    def test_command_line(self):
        """As Hermes loads it: cli.py alone, below a package that never ran the plugin's __init__.py."""
        root = Path(__file__).resolve().parents[1]
        package = module('cb_cli_fixture')
        package.__path__ = [str(root)]
        spec = importlib.util.spec_from_file_location('cb_cli_fixture.cli', root / 'cli.py')
        with patch.dict(sys.modules, {'cb_cli_fixture': package}):
            cli = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cli)
            loaded = importlib.import_module('cb_cli_fixture.central_brain.watch')
            self.enterContext(patch.object(loaded, 'memory_config', return_value={}))
            self.enterContext(patch.object(loaded, 'observing', return_value=True))
            parser = argparse.ArgumentParser()
            cli.register_cli(parser)

            def run(command):
                args, shown = parser.parse_args([command]), io.StringIO()
                with redirect_stdout(shown):
                    args.func(args)
                return shown.getvalue()

            self.assertEqual((run('check'), run('resend')), ('', 'Sending again: nothing waits\n'))
            card = self.card()
            self.close_outside(card)
            self.assertIn(card, run('check'))
            self.assertEqual((run('resend'), self.board.task(card).status), (f'Sending again: {card}\n', 'ready'))
            with patch.object(loaded, 'check', side_effect=OSError('/private/path')), self.assertRaises(SystemExit) as failed:
                run('check')
            self.assertIn('Prüfung gescheitert (OSError)', failed.exception.code)
            self.assertNotIn('private', failed.exception.code)
            with patch.object(loaded, 'check', side_effect=lambda: denied('/private/boards')), self.assertRaises(SystemExit) as failed:
                run('check')
            self.assertIn('Prüfung gescheitert (PermissionError bei boards)', failed.exception.code)
            self.assertNotIn('private', failed.exception.code)
            with patch.object(loaded, 'resend', return_value=([], ['Paket 1'])):
                self.assertRegex(run('resend'), 'Left alone, because Auto-Observe is off .* or the brain profile is missing: Paket 1')
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                parser.parse_args([])


class OldHandoffTest(WatchCase):
    """What an older version left behind is not sent and not closed here. It has a list, and that list may not lose anything."""
    LINE = 'Altbestand: {} ohne Ergebnis'

    @property
    def path(self):
        return self.home / old_handoffs.NAME

    def old(self):
        """What the status and the reminder say, which must be the same."""
        shown = self.status()['old']
        self.assertEqual([line for line in self.check().splitlines() if line.startswith('Altbestand')], ['Altbestand: ' + shown] if shown else [])
        return shown

    def enter(self, *results):
        """The catch-up is the only one that does this."""
        cards = old_handoffs.load(self.path)
        found = iter(results)
        for card in cards:
            card['results'] = [next(found, result) for result in card['results']]
        old_handoffs.save(self.path, cards)

    def test_worker_neither_sends_nor_declines_nor_finishes_it_and_can_only_block(self):
        for name, spoil in (('as it was', None), ('one finding taken off', lambda rows: rows.pop()), ('unreadable', 'nothing')):
            for listed in (True, False):
                with self.subTest(card=name, listed=listed):
                    self.setUp()
                    card = self.old_card(*FINDINGS[:2])
                    if spoil:
                        self.set(card, body=self.edited(card, spoil) if callable(spoil) else spoil)
                    if listed:
                        self.record_old()
                    *replies, complete, review, blocked = self.worker(
                        card, self.publish, self.decline, self.close, lambda: self.close('kanban_request_review'), lambda: self.close('kanban_block'))
                    self.assertEqual([(reply['result'], reply['reason']) for reply in replies], [('failed', 'old_handoff')] * 2)
                    for text in (replies[0]['message'], complete, review):
                        self.assertIn('Alte Übergabe, läuft über das Nachholen', text)
                    self.assertEqual((blocked, self.board.task(card).status, self.cloud.kinds), ('closed', 'blocked', {}))
                    self.profile = 'default'
                    self.assertIn('Alte Übergabe', self.close(task_id=card))

    def test_nothing_that_happens_to_the_card_changes_the_line(self):
        """From the review: an unreadable card left the status, the reminder and the command by being closed."""
        for text, count in (('as it was', 2), ('unreadable', 1)):
            for state in CARD_STATES:
                with self.subTest(text=text, state=state):
                    self.setUp()
                    card = self.old_card(*FINDINGS[:2])
                    self.set(card, status=state, **({'body': 'Changed by somebody'} if text == 'unreadable' else {}))
                    shown = self.record_old()
                    self.assertIn(f'1 hand-off(s) of an older version, {count} finding(s) without a result, {2 - count} card(s) unreadable', shown)
                    before = self.board.task(card)
                    for change in ({}, {'status': 'done'}, {'status': 'archived'}, {'body': 'Something else'}, {'status': 'blocked'}):
                        self.set(card, **change or {'status': state})
                        self.now += watch.LONGEST_WAIT + 1
                        self.assertEqual((self.old(), self.check()), (f'{count} ohne Ergebnis', self.LINE.format(count)))
                        self.assertEqual((self.status()['waiting'], self.status()['overdue'], watch.resend()), (0, [], ([], [])))
                    self.assertEqual(self.board.task(card).status, 'blocked', 'The command leaves it alone')
                    self.board.delete(card)
                    self.assertEqual(self.old(), f'{count} ohne Ergebnis')
                    recorded, = old_handoffs.load(self.path)
                    self.assertEqual((recorded['card'], recorded['status'], recorded['text']), (card, state, before.body))

    def test_only_complete_results_end_the_line_and_no_tool_closes_the_card(self):
        card = self.old_card(*FINDINGS)
        self.record_old()
        written = {'result': 'written', 'page_id': '12'}
        for incomplete in ({'result': 'written'}, {'result': 'written', 'page_id': None}, {'result': 'already_published', 'page_id': ''},
                           {'result': 'sent'}, 'written', {}, None, 1):
            with self.subTest(result=incomplete):
                self.enter(written, {'result': 'already_published', 'page_id': '13'}, incomplete)
                self.assertEqual(self.old(), '1 ohne Ergebnis')
        for complete in (written, {'result': 'unreadable', 'note': 'Shown to the owner'}, {'result': 'left_out'}):
            with self.subTest(result=complete):
                self.enter(written, written, complete)
                self.assertEqual((self.old(), self.check()), (None, ''))
                self.assertIn('Nachholen', self.close(task_id=card))

    def test_list_that_is_missing_or_damaged_or_incomplete_is_never_silence(self):
        self.old_card(*FINDINGS[:2])
        self.record_old()
        whole = self.path.read_text(encoding='utf-8')
        self.old_card(FINDINGS[2], key='b')
        self.assertEqual(self.old(), '2 ohne Ergebnis, 1 Karte(n) fehlen in der Liste')
        self.enter(*[{'result': 'left_out'}] * 2)
        self.assertEqual(self.old(), '1 Karte(n) fehlen in der Liste')
        without_a_card = json.loads(whole) | {'cards': []}
        shortened = json.loads(whole)
        shortened['cards'][0]['results'].pop()
        for damaged in ('', '[]', '{}', 'null', whole[:-20], whole.replace(FINDINGS[0], FINDINGS[2]), json.dumps(without_a_card), json.dumps(shortened)):
            with self.subTest(damaged=damaged[:20]):
                self.path.write_text(damaged, encoding='utf-8')
                self.assertEqual(self.old(), 'Liste beschädigt oder nicht lesbar')
                with self.assertRaisesRegex(handoffs.NotSafe, 'damaged'):
                    self.record_old()
        self.path.unlink()
        self.assertEqual(self.old(), 'Liste fehlt')
        self.record_old()
        self.assertEqual(self.old(), '3 ohne Ergebnis')
        self.assertEqual(self.path.stat().st_mode & 0o077 if sys.platform != 'win32' else 0, 0, 'It holds finding texts')

    def test_recording_again_adds_what_is_new_and_keeps_every_result(self):
        """As after going back to an older version and installing this one once more."""
        self.old_card()
        self.record_old()
        self.enter({'result': 'written', 'page_id': '12'})
        saved, forgotten, open_, taken = (self.card(text, key=key) for text, key in zip((*FINDINGS[1:], 'A finding that waits here.', FINDINGS[0]), 'bcde'))
        self.succeed(saved, forgotten)
        delivery.forget_saved()
        self.assertEqual(self.old(), None, 'Own packages are never old ones')
        self.record_old()
        self.assertEqual((self.old(), self.status()['waiting']), (None, 2))
        with self.outbox.transaction() as db:  # What an older version does to a package it finds in the outbox.
            db.execute('UPDATE packages SET payload=NULL WHERE key=?', (self.board.task(taken).idempotency_key,))
        self.assertEqual((self.old(), self.status()['waiting']), ('1 Karte(n) fehlen in der Liste', 1))
        self.old_card('A finding of the older version.', key='f')
        self.record_old()
        self.assertEqual((self.old(), self.status()['waiting']), ('2 ohne Ergebnis', 1))
        self.assertEqual([card['results'] for card in old_handoffs.load(self.path)], [[{'result': 'written', 'page_id': '12'}], [None], [None]])
        self.succeed(open_)
        self.record_old()
        self.assertEqual((self.old(), self.status()['waiting']), ('2 ohne Ergebnis', 0))

    def test_half_saved_package_that_an_older_version_took_over_is_not_taken_for_a_settled_one(self):
        """Going back in between: the older version forgets the text, and the ledger has a result for one of two findings."""
        card = self.card(*FINDINGS[:2])
        self.assertEqual(self.worker(card, self.publish)[0]['result'], 'written')
        with self.outbox.transaction() as db:
            db.execute('UPDATE packages SET payload=NULL WHERE key=?', (self.board.task(card).idempotency_key,))
        self.assertEqual(self.old(), '1 Karte(n) fehlen in der Liste')
        self.assertIn('Alte Übergabe', self.close(task_id=card))
        self.record_old()
        self.assertEqual((self.old(), self.status()['waiting']), ('2 ohne Ergebnis', 0))

    def test_deleted_card_of_an_older_version_is_listed_because_its_outbox_knows_it(self):
        self.board.delete(self.old_card())
        self.now += 400 * 24 * 3600
        delivery.forget_saved()
        self.card(FINDINGS[1], key='b')
        self.assertEqual(self.old(), '1 Karte(n) fehlen in der Liste')
        self.assertIn('1 card(s) unreadable', self.record_old())
        self.assertEqual(self.old(), '1 ohne Ergebnis')
        self.record_old()
        self.assertEqual(self.old(), '1 ohne Ergebnis', 'Not listed twice')

    def test_late_hand_off_is_noticed_on_every_board_and_stays_so_when_its_board_is_archived(self):
        """From the review: one on another board, unreadable and closed, was in nobody's sight."""
        for name in ('main', 'second', 'without a note', 'archived'):
            with self.subTest(board=name):
                self.setUp()
                board = self.board.path if name == 'main' else self.side_board()
                if name == 'without a note':
                    (board.parent / 'board.json').unlink()
                listed = self.on(board, self.old_card, key='listed')
                self.record_old()
                self.enter({'result': 'written', 'page_id': '12'})
                self.assertEqual((self.old(), self.check()), (None, ''))
                late = auto.create_card(auto.KEY_PREFIX + '7' * 64, 'unreadable', board=board)
                self.on(board, self.close_outside, late)
                if name == 'archived':
                    self.archive(board)
                for _ in range(2):
                    self.assertEqual((self.old(), watch.resend()), ('1 Karte(n) fehlen in der Liste', ([], [])))
                    self.now += 400 * 24 * 3600
                self.record_old()
                self.assertEqual(self.old(), '1 ohne Ergebnis')
                self.assertEqual([card['card'] for card in old_handoffs.load(self.path)], [listed, late], 'Not listed again under its new place')

    def recorded_with_a_gap(self, name):
        """The recording goes on, but it does not claim to be complete."""
        self.assertRegex(self.record_old(), f'NOT COMPLETE: archived board missing or not readable: {name}\\.')

    def test_board_that_is_gone_or_cannot_be_read_is_named_and_only_one_in_use_stops_the_recording(self):
        gone = 'Board fehlt oder ist nicht lesbar: {}'
        for name, spoil in (('gone', lambda path: path.unlink()), ('no database', lambda path: path.write_bytes(b'no database ' * 100)),
                            ('empty', lambda path: path.write_bytes(b''))):
            for place in ('default', 'second', 'second-1'):
                with self.subTest(name=name, place=place):
                    self.setUp()
                    main, board = self.board.path, self.side_board()
                    if place == 'second-1':
                        board = self.archive(board)
                    spoil(main if place == 'default' else board)
                    self.assertEqual((self.old(), self.status()['state']), (gone.format(place), 'unknown'))
                    if place == 'second-1':
                        self.recorded_with_a_gap(place)
                        self.assertEqual(self.old(), gone.format(place), 'Recording it does not end that')
                        continue
                    with self.assertRaisesRegex(handoffs.NotSafe, 'cannot read .*' + ('kanban.db' if place == 'default' else place)):
                        self.record_old()
        self.setUp()
        board = self.side_board()
        self.old_card()
        self.record_old()
        board.unlink()
        self.assertEqual(self.old(), '1 ohne Ergebnis; ' + gone.format('second'))
        self.path.unlink()
        self.assertEqual(self.old(), 'Liste fehlt; ' + gone.format('second'))

    def test_late_hand_off_on_an_archived_board_is_not_forgotten_while_anything_of_the_archive_is_missing(self):
        """From the review: with its file gone, the archived board counted as an empty one."""
        gone, late = 'Board fehlt oder ist nicht lesbar: {}', '1 Karte(n) fehlen in der Liste'
        for name, away, shown in (('its file', lambda path: path, 'second-1'), ('its folder', lambda path: path.parent, 'second'),
                                  ('the whole archive', lambda path: path.parent.parent, 'second')):
            for noted in (True, False):
                with self.subTest(gone=name, noted=noted):
                    self.setUp()
                    side = self.side_board()
                    auto.create_card(auto.KEY_PREFIX + 'a' * 64, 'unreadable', board=side)
                    if not noted:
                        (side.parent / 'board.json').unlink()
                    archived = self.archive(side)
                    self.assertEqual(self.old(), late)
                    away_from = away(archived)
                    kept = away_from.rename(self.root / 'kept')
                    if name == 'its file':
                        (archived.parent / 'kanban.db.init.lock').touch()  # Hermes leaves that beside every board.
                    for _ in range(2):
                        self.assertEqual((self.old(), self.status()['state']), (gone.format(shown), 'unknown'))
                        self.recorded_with_a_gap(shown)
                        self.assertEqual(old_handoffs.load(self.path), [])
                    kept.rename(away_from)
                    self.assertEqual(self.old(), late)
                    self.assertNotIn('NOT COMPLETE', self.record_old())
                    self.assertEqual(self.old(), '1 ohne Ergebnis')

    def test_card_that_may_be_in_a_missing_archive_is_not_listed_without_its_text(self):
        """Its outbox still knows it. Listed now, it would count as one finding without a text for good."""
        side = self.side_board()
        self.on(side, self.old_card, *FINDINGS[:2])
        archived = self.archive(side)
        kept = archived.rename(self.root / 'kept.db')
        self.recorded_with_a_gap('second-1')
        self.assertEqual(self.old(), '1 Karte(n) fehlen in der Liste; Board fehlt oder ist nicht lesbar: second-1')
        kept.rename(archived)
        self.record_old()
        self.assertEqual(self.old(), '2 ohne Ergebnis')

    def test_way_back_names_a_missing_archive_and_goes_on(self):
        archived = self.archive(self.side_board())
        for command in (handoffs.check, handoffs.hold):
            for there in (True, False):
                with self.subTest(command=command.__name__, there=there), patch.object(handoffs, 'require_stopped'), \
                        patch.dict(sys.modules, {'hermes_cli.kanban_db_connect': SimpleNamespace(connect=None, _dispatch_tick_lock=None)}), \
                        redirect_stdout(io.StringIO()) as shown:
                    kept = archived if there else archived.rename(self.root / 'kept.db')
                    command(self.root)
                    kept.rename(archived)
                    self.assertIn('Safe: Hermes is stopped', shown.getvalue())
                    self.assertEqual('NOT COMPLETE: archived board missing or not readable: second-1.' in shown.getvalue(), not there)

    def test_missing_brain_profile_is_unknown_and_not_an_empty_one(self):
        """It keeps all results. Without it nothing is forgotten, sent or listed as done."""
        saved, waiting = self.card(), self.card(FINDINGS[1], key='b')
        self.succeed(saved)
        self.old_card(FINDINGS[2], key='c')
        self.record_old()
        before = self.status()
        with patch.object(self, 'profile', 'default'):
            kept = self.home.rename(self.root / 'kept')
            status = self.status()
            self.assertEqual((status['state'], status['old']), ('unknown', 'Profil brain fehlt'))
            self.assertEqual({row['reason'] for row in status['overdue']}, {'brain_gone'})
            self.assertGreaterEqual(status['waiting'], 1)
            self.assertIn('Altbestand: Profil brain fehlt', self.check())
            delivery.forget_saved()
            with self.assertRaisesRegex(handoffs.NotSafe, 'profile that keeps the results is missing'):
                self.record_old()
            sent, left = watch.resend()
            self.assertEqual((sent, waiting in left), ([], True))
            self.assertFalse(self.home.exists(), 'Looking brings no profile back')
            kept.rename(self.home)
        self.assertEqual((self.status(), before['waiting']), (before, 1))
        self.succeed(waiting)

    def test_hand_off_that_only_the_ledger_still_knows_is_missed(self):
        """Its profile was removed after the first attempt, and its card as well. No board would tell."""
        other = auto.Outbox(self.root / 'profiles' / 'other')
        other.path.parent.mkdir()
        other.enqueue('scope', 'session', [('measured', text) for text in FINDINGS[:2]], auto.destination_key(self.cloud.target))
        other.flush('scope', auto.create_card, self.board.path)
        card = self.hand_off_cards()[0]['id']
        self.cloud.faults.append(('search', 'before', WireError(500)))
        self.worker(card, lambda: self.publish(0), lambda: self.publish(1), self.close)
        self.assertEqual((self.status()['waiting'], self.old()), (1, None))
        self.board.delete(card)
        kept = other.path.parent.rename(self.root / 'kept')
        self.assertEqual((self.status()['waiting'], self.old()), (0, '1 Karte(n) fehlen in der Liste'))
        self.record_old()
        self.assertEqual(self.old(), '1 ohne Ergebnis')
        kept.rename(other.path.parent)
        self.assertEqual((self.status()['waiting'], self.old()), (1, None), 'Counted once, by its own package')
        self.succeed(*watch.resend()[0], count=2)
        self.assertEqual((self.status()['waiting'], self.old()), (0, None))

    def test_what_hermes_leaves_beside_the_boards_is_no_missing_board(self):
        self.archive(self.side_board())
        self.note(self.root / 'kanban' / 'boards' / 'default' / 'kanban.db', archived=False)
        (self.root / 'kanban' / 'boards' / 'a file.txt').write_text('no board', encoding='utf-8')
        (self.root / 'kanban' / 'boards' / 'empty').mkdir()
        self.assertEqual((self.old(), self.check()), (None, ''))
        (self.root / 'kanban' / 'boards' / 'empty' / 'board.json').write_text('damaged', encoding='utf-8')
        self.assertEqual(self.old(), 'Board fehlt oder ist nicht lesbar: empty', 'In doubt it is named')

    def test_folder_of_a_board_that_nobody_may_open_is_named(self):
        self.old_card()
        self.record_old()
        for place, board in (('second', self.side_board()), ('third-1', self.archive(self.side_board('third')))):
            with self.subTest(place=place), \
                    patch.object(Path, 'iterdir', autospec=True, side_effect=lambda path: denied(path) if path == board.parent else ITERDIR(path)), \
                    patch.object(old_handoffs, 'cards', side_effect=lambda path: denied(path) if path == board else CARDS(path)):
                self.assertEqual(self.old(), f'1 ohne Ergebnis; Board fehlt oder ist nicht lesbar: {place}')

    def test_card_with_a_text_that_is_no_text_is_listed_like_any_other(self):
        card = self.old_card()
        with closing(self.board.connect()) as db, db:
            db.execute("UPDATE tasks SET body=CAST(x'ff00fe' AS TEXT) WHERE id=?", (card,))
        self.assertEqual(self.old(), '1 Karte(n) fehlen in der Liste')
        self.assertIn('1 card(s) unreadable', self.record_old())
        self.assertEqual(self.old(), '1 ohne Ergebnis')

    def test_card_whose_hand_over_was_not_noted_belongs_to_nobody_yet(self):
        card = self.card()
        with self.outbox.transaction() as db:
            db.execute('DROP TABLE handed_over')  # The older version died between the card and its note.
        with self.assertRaisesRegex(handoffs.NotSafe, 'not noted'):
            self.record_old()
        self.board.delete(card)
        self.record_old()
        self.assertEqual((self.old(), self.status()['waiting']), (None, 1), 'Without a card it is an ordinary package')

    def test_card_that_appears_during_the_look_is_not_taken_for_an_old_one(self):
        look = watch._look

        def overtaken():
            found = look()
            self.card()
            return look()._replace(packages=found.packages)

        with patch.object(watch, '_look', overtaken):
            self.assertIsNone(self.status()['old'])

    def test_ledger_of_a_preview_version_changes_nothing(self):
        with delivery.ledger().transaction() as db:
            db.execute('CREATE TABLE findings (card TEXT, digest TEXT, since REAL, board TEXT, attempts INTEGER, attempt TEXT, expires REAL, '
                       'run TEXT, failure TEXT, failed_at REAL, incident TEXT)')
            db.execute('CREATE TABLE results (card TEXT, digest TEXT)')
            db.execute('CREATE TABLE choices (digest TEXT PRIMARY KEY NOT NULL, topic TEXT)')
            db.execute("INSERT INTO findings (card, digest, attempts) VALUES ('t_gone', 'digest', 1)")
        self.assertEqual((self.status(), self.check(), watch.resend()), (NOTHING, '', ([], [])))
        self.succeed(self.card())
        self.assertEqual((self.status()['state'], self.status()['waiting']), ('ok', 0))


class StatusTest(WatchCase):
    def test_nothing_recorded_is_not_reported_as_working(self):
        self.assertEqual(self.status(), NOTHING)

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
                self.assertEqual((self.board.task(card).status, self.overdue()), ('scheduled', [(card, 'not_attempted')]))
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

    def test_declined_findings_are_listed_with_their_reason_and_are_neither_a_save_nor_overdue(self):
        card = self.card(*FINDINGS[:2])
        self.worker(card, self.decline, lambda: self.decline(1, 'out_of_scope'), self.close, lambda: self.close('kanban_block'))
        declined = [{'card': card, 'reason': f'declined_{reason}', 'time': watch._iso(self.now)} for reason in ('not_durable', 'out_of_scope')]
        self.now += watch.LONGEST_WAIT + 1
        status = self.status()
        self.assertEqual(sorted(status['declined'], key=lambda row: row['reason']), declined)
        self.assertEqual((status['state'], status['waiting'], status['last_success'], self.check()), ('unproven', 0, None, ''))
        self.assertEqual(self.board.task(card).status, 'blocked', 'The card itself waits for a person')
        self.close_outside(card)
        self.assertEqual(len(self.status()['declined']), 2, 'A closed card hides no refusal')
        self.board.delete(card)
        self.assertEqual({row['card'][:6] for row in self.status()['declined']}, {'Paket '})
        self.now += watch.DECLINED_SHOWN
        self.assertEqual(self.status()['declined'], [])

    def test_unreadable_board_or_ledger_is_unknown_never_ok(self):
        self.run_card(self.card())
        self.assertEqual(self.status()['state'], 'ok')
        for owner, broken in ((watch, '_look'), (delivery, 'ledger')):
            with patch.object(owner, broken, side_effect=OSError('private path')), self.assertLogs(watch.__name__, 'WARNING') as logs:
                self.assertEqual(self.status(), NOTHING | {'state': 'unknown', 'waiting': None})
            self.assertNotIn('private path', ' '.join(logs.output))

    def test_reading_the_status_creates_nothing(self):
        before = sorted(self.root.rglob('*'))
        self.profile = 'default'
        self.status()
        self.assertEqual(sorted(self.root.rglob('*')), before)


if __name__ == '__main__':
    unittest.main()
