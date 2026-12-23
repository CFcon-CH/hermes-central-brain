"""A crash before and after every durable step of a hand-off, from the outbox to the closed card.

The steps are recorded, not listed by hand: each scenario first runs without a crash and notes every commit of the
outbox, the board, the delivery ledger and the publication journal, every change in Confluence and every activity
entry. Then it runs again for each of these steps, dying once just before it and once just after it, and must recover.
"""
from contextlib import closing, contextmanager
import os
import sys
import unittest
from unittest.mock import patch

from board_fixture import FINDINGS, Board, Killed
from central_brain import activity, auto_observe as auto, delivery, watch
from central_brain.observation_runtime import Journal
from cloud_fixture import Cloud
from test_watch import FAILED_READ, WatchCase

WRITE_TXN, TRANSACTION, REQUEST, WRITE_ACTIVITY = Board.write_txn, Journal.transaction, Cloud.request, activity.write
HELPERS = ('_open', '_apply', '_move', 'event')
HANDED_OVER = {'Outbox.enqueue', 'Board.create_card', 'Outbox.flush'}
PUBLISHED = {'Journal.reserve_again', 'Ledger.commit_to', 'Confluence.create', 'Confluence.label', 'Ledger.confirm',
             'Activity.write', 'Board.complete_task'}


class CrashCase(WatchCase):
    texts = FINDINGS[:2]
    topics = {FINDINGS[0]: 'verification'}

    def setUp(self):
        self.steps, self.crash = [], None
        self.recording = self.dead = False
        self.accepted = set()

        @contextmanager
        def write_txn(board, db, allow_nested=False):
            opened = WRITE_TXN(board, db, allow_nested)
            with opened if db.in_transaction else self.commit('Board', opened):
                yield db

        def transaction(journal, deadline=None):
            return self.commit(type(journal).__name__, TRANSACTION(journal, deadline))

        def request(cloud, method, url, **kwargs):
            kind = cloud._route(method, url.split('?')[0].split('.net', 1)[-1].split('.com', 1)[-1])[0]
            changes = kind in ('create', 'update', 'label')
            if changes:
                self.passing('Confluence.' + kind, 'before')
            reply = REQUEST(cloud, method, url, **kwargs)
            if changes:
                self.passing('Confluence.' + kind, 'after')
            return reply

        def write_activity(*args, **kwargs):
            self.passing('Activity.write', 'before')
            WRITE_ACTIVITY(*args, **kwargs)
            self.passing('Activity.write', 'after')

        for owner, name, wrapper in ((Board, 'write_txn', write_txn), (Journal, 'transaction', transaction),
                                     (Cloud, 'request', request), (activity, 'write', write_activity)):
            self.enterContext(patch.object(owner, name, wrapper))
        super().setUp()

    # --- The process that dies ---

    @contextmanager
    def commit(self, store, opened):
        """A commit that changes rows is a step. A dead process commits nothing more, whatever still unwinds."""
        if self.dead:
            raise Killed
        name = None
        with opened as db:
            before = db.total_changes
            yield db
            if db.total_changes != before:
                name = f'{store}.{self.caller()}'
                self.passing(name, 'before')
        if name is not None:
            self.passing(name, 'after')

    @staticmethod
    def caller():
        frame = sys._getframe(1)
        while frame.f_code.co_name in HELPERS or os.path.basename(frame.f_code.co_filename) in ('contextlib.py', 'test_crash_points.py'):
            frame = frame.f_back
        return frame.f_code.co_name

    def passing(self, name, moment):
        if self.dead:
            raise Killed
        if self.recording:
            if moment == 'before':
                self.steps.append(name)
            if self.crash == (len(self.steps), moment):
                self.crash, self.dead = None, True
                raise Killed

    def process(self, body, *args, **kwargs):
        """One process. When it dies, the next one starts with nothing but the files, the board and Confluence."""
        self.recording = True
        try:
            body(*args, **kwargs)
        except Killed:
            pass
        self.recording = False
        if self.dead:
            self.dead, self.profile = False, 'brain'
            Journal._pending_holds.clear()
            watch._idle_since.clear()
            for card in self.cards('running'):
                self.reclaim(card)
        self.nothing_is_hidden()

    def reclaim(self, card):
        with closing(self.board.connect()) as db:
            self.board._move(db, card, ('running',), status='ready')
        self.now += 1000

    def cards(self, *states):
        """Hand-off cards in one of these states."""
        return [row['id'] for row in self.board.all('SELECT id, status FROM tasks WHERE idempotency_key LIKE ? ORDER BY rowid',
                                                    auto.KEY_PREFIX + '%') if row['status'] in states]

    # --- What the processes do ---

    def collect(self, *texts):
        outbox = auto.Outbox(self.root)
        before = outbox.pending_findings()
        self.process(outbox.enqueue, 'scope', 'session', [('measured', text) for text in texts],
                     auto.destination_key(self.cloud.target))
        if outbox.pending_findings() > before:  # Otherwise the session died with its reply, before there was a package.
            self.accepted.update(texts)

    def session(self):
        """A turn of the default profile: hand over what waits, then look after the cards."""
        self.profile = 'default'
        auto.Outbox(self.root).flush('scope', auto.create_card)
        watch.review()
        self.profile = 'brain'

    def brain(self, card, refuse=()):
        """One worker run. ``refuse``: findings it declines if it still may. It publishes all others."""
        def decide(index, text):
            if text not in refuse or self.decline(index)['result'] != 'declined':
                self.publish(index, **({'topic': self.topics[text]} if text in self.topics else {}))

        def finish():
            self.close()
            if self.board.task(card).status == 'running':
                self.close('kanban_block')

        self.worker(card, *[lambda index=index, text=text: decide(index, text)
                            for index, (_, text) in enumerate(auto.package(self.board.task(card))[1])], finish)

    def later(self):
        self.now += delivery.RETRY_DELAYS[-1] + 1
        self.board.tick()

    # --- What must hold ---

    def pages(self, text):
        """For every page with this finding: is it complete?"""
        return [{'cb-managed', 'cb-state-1-assumed'} <= self.cloud.labels[page['id']]
                for page in self.cloud.pages.values() if text in page['body']['storage']['value']]

    def declined(self):
        book, found = delivery.Ledger(self.home), set()
        states = [(digest, row['state']) for rows in book.cards().values() for digest, row in rows.items()]
        for text in self.accepted:
            digest = delivery.finding_digest(auto.destination_key(self.cloud.target), text)
            if (digest, 'declined') in states:
                self.assertEqual((book.choice(digest, 'open'), self.pages(text)), ('open', []), 'Declined although a write had begun')
                found.add(text)
        return found

    def nothing_is_hidden(self):
        """Once the outbox has accepted a finding, it is on one complete page, was declined unsent, or counts as waiting."""
        waiting, declined = watch.status(self.root, self.cloud.target)['waiting'], self.declined()
        for text in self.accepted - declined:
            self.assertLessEqual(len(self.pages(text)), 1, 'Never two pages')
            if not waiting:
                self.assertEqual(self.pages(text), [True], 'Hidden from the status')

    def settle(self, refuse=()):
        """Ordinary days after the crash: sessions, the dispatcher and its timer."""
        self.cloud.faults.clear()
        for _ in delivery.RETRY_DELAYS:
            self.process(self.session)
            for card in self.cards('ready'):
                self.process(self.brain, card, () if self.crash else refuse)
            self.later()
            if not self.cards('ready', 'scheduled') and not watch.status(self.root, self.cloud.target)['waiting']:
                break
        for _ in range(3):  # One may die, the next one finishes its work, the last one finds nothing to do.
            self.process(self.session)
        self.assertEqual(self.cards('ready', 'running', 'scheduled', 'todo', 'triage'), [])
        self.assertEqual(watch.status(self.root, self.cloud.target)['waiting'], 0)
        self.assertEqual([row for row in self.incidents() if row['status'] != 'done'], [])
        self.assertEqual(bool(self.cards('blocked')), bool(self.declined()), 'A refusal waits for a person, nothing else does')
        self.assertEqual(sum(len(self.pages(text)) for text in self.texts), len(self.accepted - self.declined()))

    def sweep(self, scenario, expected, *, refuse=((),)):
        scenario()
        self.settle()
        steps = tuple(self.steps)
        self.assertLessEqual(expected, set(steps))
        for refusing in refuse:
            for number, name in enumerate(steps, 1):
                for moment in ('before', 'after'):
                    with self.subTest(step=name, number=number, moment=moment, refuse=refusing):
                        self.doCleanups()
                        self.setUp()
                        self.crash = number, moment
                        scenario()
                        self.settle(refusing)
                        self.assertIsNone(self.crash, 'The step was reached')


class CrashPointTest(CrashCase):
    def saved(self):
        self.collect(*self.texts)
        self.process(self.session)
        for card in self.cards('ready'):
            self.process(self.brain, card)

    def test_hand_off_that_works(self):
        self.sweep(self.saved, HANDED_OVER | PUBLISHED, refuse=((), self.texts))

    def test_merge_into_a_wiki_page(self):
        def scenario():
            for text in self.texts:
                self.collect(text)
                self.process(self.session)
                for card in self.cards('ready'):
                    self.process(self.brain, card)

        self.texts = FINDINGS[1], 'The export repeats every verification step.'
        self.topics = dict.fromkeys(self.texts, 'export')
        self.sweep(scenario, {'Confluence.create', 'Confluence.update', 'Ledger.commit_to'}, refuse=((), self.texts))

    def silent(self):
        self.collect(*self.texts)
        self.process(self.session)
        for card in self.cards('ready'):
            self.process(self.worker, card, self.close, self.close)

    def test_worker_that_sends_nothing(self):
        self.sweep(self.silent, HANDED_OVER | PUBLISHED | {'Ledger.ask', 'Ledger.ignored', 'Board.schedule_task'},
                   refuse=((), self.texts))

    def test_declined_finding_on_a_card_with_a_saved_one(self):
        def scenario():
            self.collect(*self.texts)
            self.process(self.session)
            for card in self.cards('ready'):
                self.process(self.brain, card, self.texts[1:])

        self.sweep(scenario, {'Ledger.decline', 'Ledger.confirm', 'Board.block_task'}, refuse=(self.texts[1:],))

    def disrupted(self, rounds=watch.REPORT_AFTER + 2):
        self.collect(self.texts[0])
        self.process(self.session)
        for _ in range(rounds):
            for card in self.cards('ready'):
                self.cloud.faults[:] = [FAILED_READ]
                self.process(self.brain, card)
            self.process(self.session)
            self.later()
        self.cloud.faults.clear()

    def test_disruption_its_one_message_and_the_recovery(self):
        def scenario():
            self.disrupted()
            self.assertEqual(len(self.messages()), len(self.accepted))

        self.texts = FINDINGS[:1]
        self.sweep(scenario, {'Ledger.fail', 'Board.schedule_task', 'Board.review', 'Board.add_notify_sub', 'Board.block_task',
                              'Board.remove_notify_sub', 'Board.complete_task'})

    def test_last_attempt_after_the_timer_has_ended(self):
        def scenario():
            self.disrupted(len(delivery.RETRY_DELAYS) + 2)
            while self.texts[1] not in self.accepted:  # Only a save shows that saving works again.
                self.collect(self.texts[1])
            self.process(self.session)

        self.sweep(scenario, {'Board.unblock_task'})

    def closed_early(self, moment):
        self.collect(*self.texts)
        self.process(self.session)
        for card in self.cards('ready'):
            self.kill(card, self.publish, 'create', moment)
            self.now += 1000
            with closing(self.board.connect()) as db:
                self.board.complete_task(db, card)
            self.nothing_is_hidden()
        self.process(self.session)

    def test_card_closed_from_outside_during_a_write(self):
        for moment in ('before', 'after'):
            self.doCleanups()
            self.setUp()
            self.sweep(lambda moment=moment: self.closed_early(moment), {'Ledger.inherit'}, refuse=((), self.texts))


if __name__ == '__main__':
    unittest.main()
