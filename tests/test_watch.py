"""Whatever waits is counted, listed once it is overdue and can be sent again, and the status claims no more than was verified."""
import argparse
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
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
UNAVAILABLE = ObservationError('publication_journal_unavailable')
NOTHING = {'state': 'unproven', 'waiting': 0, 'last_success': None, 'last_failure': None, 'overdue': [], 'declined': []}
# What earlier versions of the ledger can have left in the same file: their tables, and whether they noted a topic.
OLD_LEDGERS = {
    'none': (),
    'by state': ('CREATE TABLE deliveries (card TEXT, digest TEXT, state TEXT, attempts INTEGER, run TEXT, asked TEXT, failure TEXT, failed_at REAL)',
                 'CREATE TABLE publications (digest TEXT PRIMARY KEY, topic TEXT, page_id TEXT, saved_at REAL)'),
    'by result': ('CREATE TABLE findings (card TEXT, digest TEXT, since REAL, board TEXT, attempts INTEGER, attempt TEXT, expires REAL, '
                  'run TEXT, failure TEXT, failed_at REAL, incident TEXT)', 'CREATE TABLE results (card TEXT, digest TEXT)',
                  'CREATE TABLE choices (digest TEXT PRIMARY KEY NOT NULL, topic TEXT)')}
CARD_STATES = ('todo', 'ready', 'running', 'scheduled', 'blocked', 'triage', 'done', 'archived')


class WatchCase(BrainCase):
    def disrupt(self, *cards, times=1):
        for _ in range(times):
            for card in cards:
                self.cloud.faults.append(FAILED_READ)
                self.run_card(card)
            self.wake_up()

    def succeed(self, *cards):
        for card in cards:
            self.assertEqual(self.run_card(card)[-1], 'closed')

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

    def seed_old_ledger(self, name, card, state, topic):
        """One begun write of an earlier version. The board card is all it left of the text."""
        digest, = delivery.package_digests(self.board.task(card))
        with delivery.ledger().transaction() as db:
            for statement in OLD_LEDGERS[name]:
                db.execute(statement)
            if name == 'by state':
                db.execute('INSERT INTO deliveries VALUES (?, ?, ?, 1, NULL, NULL, NULL, NULL)', (card, digest, state))
                db.execute('INSERT INTO publications VALUES (?, ?, NULL, NULL)', (digest, topic))
            elif name == 'by result':
                db.execute('INSERT INTO findings (card, digest, attempts) VALUES (?, ?, 1)', (card, digest))
                db.execute('INSERT INTO choices VALUES (?, ?)', (digest, topic))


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
        delivery.forget_saved(self.outbox)
        self.assertEqual(len(self.outbox.unsaved()), 1, 'One of two is saved')
        self.reclaim(card)
        self.run_card(card, 2)
        delivery.forget_saved(self.outbox)
        self.assertEqual(self.outbox.unsaved(), [])
        self.assertNotIn(FINDINGS[0], str(self.outbox.unsaved()))
        self.assertFalse(self.outbox.enqueue('scope', 'a', [('measured', text) for text in FINDINGS[:2]],
                                             auto.destination_key(self.cloud.target)), 'Its key still prevents a second hand-over')
        self.card(FINDINGS[2], key='c')
        with patch.object(delivery.Ledger, 'waiting', side_effect=UNAVAILABLE), self.assertLogs(auto.__name__, 'WARNING'):
            delivery.forget_saved(self.outbox)
        self.assertEqual(len(self.outbox.unsaved()), 1)

    def test_every_profile_that_hands_over_is_asked(self):
        other = auto.Outbox(self.root / 'profiles' / 'other')
        other.path.parent.mkdir()
        other.enqueue('scope', 'session', [('measured', FINDINGS[0])], auto.destination_key(self.cloud.target))
        self.queue(FINDINGS[1])
        self.assertEqual(self.status()['waiting'], 2)

    def test_card_on_another_board_is_asked_as_well_and_a_board_that_is_gone_stays_gone(self):
        main, second = self.board.path, self.root / 'second.db'

        def on(path, step, *args):
            self.board.path = path
            try:
                return step(*args)
            finally:
                self.board.path = main

        on(second, self.board.create)
        there = on(second, self.card)
        self.assertEqual((self.status()['waiting'], self.overdue()), (1, []))
        on(second, self.close_outside, there)
        self.assertEqual(self.overdue(), [(there, 'card_closed')])
        self.assertEqual(watch.resend(), ([there], []))
        self.assertEqual(on(second, self.board.task, there).status, 'ready')
        second.unlink()
        self.assertEqual([reason for _, reason in self.overdue()], ['card_gone'])
        (moved,), _ = watch.resend()
        self.assertFalse(second.exists())
        self.succeed(moved)
        self.assertEqual(self.status()['waiting'], 0)

    def test_every_state_an_older_version_can_have_left_counts_and_can_be_sent(self):
        """From the review: a begun write in an older ledger, with its topic, on a card that was closed. It had become invisible."""
        for ledger in OLD_LEDGERS:
            for state in ('asked', 'sending', 'failed') if ledger == 'by state' else (None,):
                for topic in (None, 'verification') if ledger != 'none' else (None,):
                    for card_state in CARD_STATES:
                        with self.subTest(ledger=ledger, state=state, topic=topic, card=card_state):
                            self.setUp()
                            card = self.old_card()
                            self.set(card, status=card_state)
                            self.seed_old_ledger(ledger, card, state, topic)
                            self.assertEqual(self.status()['waiting'], 1)
                            self.now += watch.LONGEST_WAIT + 1
                            self.assertIn(card, self.check())
                            self.assertEqual(watch.resend(), ([card], []))
                            self.set(card, status='ready')  # The board starts what is still queued, and reclaims what died.
                            if ledger != 'none':
                                refused, = self.worker(card, self.decline)
                                self.assertEqual(refused['reason'], 'decline_after_publish')
                                self.reclaim(card)
                            self.succeed(card)
                            page, = self.cloud.created()
                            self.assertEqual(page['title'].startswith('Central Brain wiki: '), topic is not None, 'The first choice stays')
                            self.assertEqual((self.status()['waiting'], self.check()), (0, ''))

    def test_page_an_older_version_never_heard_back_about_is_found_although_the_search_does_not_know_it(self):
        for topic in (None, 'verification'):
            with self.subTest(topic=topic):
                self.setUp()
                card = self.old_card()
                self.kill(card, lambda: self.publish(**({'topic': topic} if topic else {})), 'create', 'after')
                delivery.ledger().path.unlink()
                self.cloud.unindexed.update(page['id'] for page in self.cloud.created())
                self.seed_old_ledger('by state', card, 'sending', topic)
                self.close_outside(card)
                self.now += 1000
                watch.resend()
                self.succeed(card)
                self.assertEqual((len(self.cloud.created()), self.status()['waiting']), (1, 0))

    def test_changed_card_waits_and_is_sent_with_the_original_text(self):
        card = self.card()
        body = self.board.task(card).body
        self.set(card, body='Changed by somebody')
        self.assertEqual(self.status()['waiting'], 1)
        watch.resend()
        self.assertEqual(self.board.task(card).body, body)
        self.succeed(card)

    def test_changed_card_of_an_older_version_waits_until_a_person_closes_it(self):
        card = self.old_card()
        self.set(card, body='Changed by somebody')
        self.now += watch.LONGEST_WAIT + 1
        self.assertEqual(self.overdue(), [(card, 'not_processed')])
        self.close_outside(card)  # Its text is nowhere any more, so there is nothing left to send.
        self.assertEqual(self.status()['waiting'], 0)

    def test_note_on_a_card_is_no_new_finding_once_the_package_is_settled(self):
        """Found by the random order: a refused package was forgotten, and a changed card brought it back for good."""
        for settled, waiting in ((1, 1), (2, 0)):
            for result in ('decline', 'publish'):
                with self.subTest(settled=settled, result=result):
                    self.setUp()
                    card = self.old_card(*FINDINGS[:2])
                    self.worker(card, *[lambda index=index: getattr(self, result)(index) for index in range(settled)])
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
        old = self.old_card('A finding of an older version.', key='5')
        self.close_outside(old)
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
        known = {parked, dated, running, old, *others.values()}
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
        old = watch._waiting()
        watch.resend()
        self.succeed(card)
        with patch.object(watch, '_waiting', return_value=old):
            self.assertEqual(watch.resend(), ([card], []))
        self.assertEqual((self.status()['waiting'], self.check()), (0, ''))
        self.assertEqual((self.run_card(card)[-1], len(self.cloud.created())), ('closed', 1))

    def test_package_without_a_card_needs_the_opt_in_of_its_own_profile(self):
        self.queue()
        self.profile = 'default'
        opted_out = replace(self.cloud.config, features=replace(self.cloud.config.features, auto_observe=False))
        for name, change in (('switched off', patch.object(self.cloud, 'config', opted_out)),
                             ('not configured', patch.object(watch, 'configured', side_effect=watch.SetupError('missing'))),
                             ('other profile', patch.object(self, 'profile', 'brain'))):
            with self.subTest(name=name), change:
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
            with patch.object(loaded, 'resend', return_value=([], ['Paket 1'])):
                self.assertIn('Left alone, because Auto-Observe is off or they belong to another profile: Paket 1', run('resend'))
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                parser.parse_args([])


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
        for owner, broken in ((watch, '_cards'), (delivery, 'ledger')):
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
