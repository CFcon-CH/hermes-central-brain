"""Everybody at once, in random order: sessions, two checks, brain workers, a person at the board, crashes, the clock and leftovers.

Each participant is a thread, but only one runs at a time. Before every transaction and every change in Confluence it may lose
its turn to any other one, for a moment or for long, or die there. After every single step the same few promises are checked
against what the test itself knows, not against what the plugin noted. A failure names its seed: ``CB_RANDOM_SEED=<seed>``
runs exactly that order again, ``CB_RANDOM_RUNS=<number>`` runs more of them.
"""
from contextlib import closing, contextmanager
import json
import os
import random
import threading
import unittest
from unittest.mock import patch

from board_fixture import Board, BrainCase, Killed, partial_block, partial_complete
from central_brain import auto_observe as auto, brain_publication as brain, delivery, watch
from central_brain.observation_runtime import Journal
from central_brain.service_account import WireError
from cloud_fixture import Cloud, NODE

RUNS, STEPS = int(os.environ.get('CB_RANDOM_RUNS', 40)), 150
FIRST_SEED = 20261224
# Each text with the wiki topics a model may choose for it. The last two merge into the same page.
TEXTS = {'Repeated verification gave the same result.': ('verification', 'result'),
         'The nightly export finishes within two minutes.': ('export',),
         'The export repeats every verification step.': ('export', 'verification')}
FAULTS = [('search', 'before', 500), ('title', 'before', 500), ('create', 'before', 0), ('create', 'after', 0), ('label', 'before', 0),
          ('label', 'after', 0), ('update', 'before', 0), ('update', 'after', 0)]
USUAL = {'collect': 3, 'session': 4, 'look': 5, 'work': 9, 'clock': 6}
# Each order has only some of these. With all of them at once, one trouble would hide the other.
TROUBLES = {'person': 3, 'resend': 1, 'fault': 3, 'index': 1, 'other': 2}
WAITS = (1, 60, 301, 1000, 3700, 6 * 3600 + 1, 25 * 3600)
KANBAN = ('HERMES_KANBAN_TASK', 'HERMES_KANBAN_RUN_ID', 'HERMES_KANBAN_CLAIM_LOCK')
CARD_STATES = ('todo', 'ready', 'scheduled', 'blocked', 'triage', 'done', 'archived')
WRITE_TXN, TRANSACTION, REQUEST, CONNECT = Board.write_txn, Journal.transaction, Cloud.request, Board.connect


class Participant(threading.Thread):
    """A process of its own: with its environment and its memory, and nothing left of either once it is dead."""

    def __init__(self, name, body, profile='default', environment=()):
        super().__init__(name=name, daemon=True)
        self.body, self.profile, self.environment = body, profile, dict(environment)
        self.asked, self.holds = set(), set()
        self.mine, self.back = threading.Semaphore(0), threading.Semaphore(0)
        self.depth, self.asleep, self.dying, self.over, self.error = 0, 0, False, False, None

    def run(self):
        self.mine.acquire()
        try:
            if not self.dying:
                self.body()
        except Killed:
            pass
        except BaseException as error:
            self.error = error
        self.over = True
        self.back.release()

    def pause(self):
        """Any other participant may go on here, but never while this one holds a database lock."""
        if self.dying:
            raise Killed
        if self.depth == 0:
            self.back.release()
            self.mine.acquire()
            if self.dying:
                raise Killed


class RandomOrderCase(BrainCase):
    def setUp(self):
        case = self

        def fast(db):
            if not db.in_transaction:
                db.execute('PRAGMA synchronous=OFF')  # Nobody pulls the plug here; a dead participant is simply not resumed.
            return db

        def step(opened):
            @contextmanager
            def guarded():
                who = threading.current_thread()
                if not isinstance(who, Participant):
                    with opened as db:
                        yield fast(db)
                    return
                who.pause()
                who.depth += 1
                try:
                    with opened as db:
                        yield fast(db)
                finally:
                    who.depth -= 1
            return guarded()

        def write_txn(board, db, allow_nested=False):
            opened = WRITE_TXN(board, db, allow_nested)
            return opened if db.in_transaction else step(opened)

        def request(cloud, method, url, **kwargs):
            who = threading.current_thread()
            if isinstance(who, Participant) and method != 'GET' and not url.endswith('/oauth/token'):
                who.pause()
            before = set(cloud.pages)
            try:
                return REQUEST(cloud, method, url, **kwargs)
            finally:
                if case.lagging:
                    cloud.unindexed.update(cloud.pages.keys() - before)

        self.participants, self.hasty, self.lagging = [], [], False
        self.expected, self.declined, self.lost, self.attempts, self.sessions = {}, set(), set(), {}, 0
        for owner, name, wrapper in ((Board, 'write_txn', write_txn), (Cloud, 'request', request),
                                     (Board, 'connect', lambda board, *args, **kwargs: fast(CONNECT(board, *args, **kwargs))),
                                     (Journal, 'transaction', lambda journal, deadline=None: step(TRANSACTION(journal, deadline)))):
            self.enterContext(patch.object(owner, name, wrapper))
        super().setUp()
        with closing(self.board.connect()) as db:
            db.execute('PRAGMA journal_mode=WAL')  # As on the native board: a reader blocks nobody.
        begin, release = delivery.Ledger.begin, delivery.Ledger.release

        def counted(book, key, digest, *args, **kwargs):
            admitted = begin(book, key, digest, *args, **kwargs)
            if admitted is not None:
                self.note_attempt(key, digest, self.now)  # Nobody else had a turn since the commit.
            return admitted

        def released(book, key):
            release(book, key)
            for finding in [finding for finding in self.attempts if finding[0] == key]:
                del self.attempts[finding]  # A person has sent it again, so it is due at once.

        self.enterContext(patch.object(delivery.Ledger, 'begin', counted))
        self.enterContext(patch.object(delivery.Ledger, 'release', released))
        self.addCleanup(self.finish, kill=True)

    # --- Whose turn it is ---

    def turn(self, who):
        """Let one participant go on until it pauses or ends."""
        os.environ.update({name: who.environment.get(name, '') for name in KANBAN})
        self.profile, delivery._asked, Journal._pending_holds = who.profile, who.asked, who.holds
        who.mine.release()
        who.back.acquire()
        os.environ.update(dict.fromkeys(KANBAN, ''))
        self.profile, delivery._asked, Journal._pending_holds = 'default', set(), set()
        if who.over:
            who.join()
            self.participants.remove(who)
            if who.error:
                raise who.error

    def start(self, name, body, **kwargs):
        who = Participant(name, body, **kwargs)
        self.participants.append(who)
        who.start()
        return who

    def alone(self, name, body, **kwargs):
        who = self.start(name, body, **kwargs)
        while who in self.participants:
            self.turn(who)

    def finish(self, *, kill):
        while self.participants:
            self.participants[0].dying |= kill
            self.turn(self.participants[0])

    # --- What the participants do. A version with another command set overrides these. ---

    def session(self):
        self.outbox.flush('scope', auto.create_card, self.board.path)
        delivery.forget_saved(self.outbox)

    def look(self):
        watch.check()

    def resend(self):
        watch.resend()

    def queued(self):
        return self.outbox

    def waiting(self):
        """The number the user is shown."""
        return watch.status(self.cloud.target)['waiting']

    def everything_overdue_is_listed(self):
        """Without any session, only by the clock and the schedule."""
        reminder, waiting = watch.check(), self.waiting()
        self.assertEqual(reminder.startswith(f'Central Brain: {waiting} Beobachtungen'), waiting > 0, reminder)
        self.assertEqual(bool(reminder), waiting > 0, 'Nothing waits, nothing is listed')

    def nobody_is_alarmed(self):
        self.assertEqual(watch.check(), '')

    def leftovers(self, card, digest, state, topic):
        """The ledger of an earlier version beside today's."""
        with delivery.ledger().transaction() as db:
            db.execute('CREATE TABLE deliveries (card TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL, '
                       'run TEXT, asked TEXT, failure TEXT, failed_at REAL, PRIMARY KEY (card, digest))')
            db.execute('CREATE TABLE publications (digest TEXT PRIMARY KEY, topic TEXT, page_id TEXT, saved_at REAL)')
            db.execute('INSERT INTO deliveries VALUES (?, ?, ?, 1, NULL, NULL, NULL, NULL)', (card, digest, state))
            db.execute('INSERT INTO publications VALUES (?, ?, NULL, NULL)', (digest, topic))

    def worker(self, card, texts, order):
        """A model that may repeat a call, change its mind, decline or forget a finding, and close whenever it likes."""
        def decide(index, text, action):
            args = {'index': index, 'decline': 'not_durable'} if action == 'decline' else {'index': index, 'node': NODE}
            if action not in ('decline', 'observation'):
                args['topic'] = action
            finding = self.key_of(card), text
            new = action == 'decline' and finding not in self.declined
            if new:  # From here on it may be settled, whether or not the model lives to hear of it.
                self.declined.add(finding)
            if json.loads(brain.handle(args))['result'] != 'declined' and new:
                self.declined.remove(finding)

        def body():
            for index, action in order:
                decide(index, texts[index], action)
            for tool, move in (('kanban_complete', partial_complete), ('kanban_complete', partial_complete), ('kanban_block', partial_block)):
                if not self.board.all('SELECT 1 FROM tasks WHERE id=? AND current_run_id=?', card, int(os.environ[KANBAN[1]])):
                    return  # Parked by the gate, or taken away by somebody else.
                if delivery.gate(tool_name=tool, args={}) is None:
                    with closing(self.board.connect()) as db:
                        move(self.board, db, card, int(os.environ[KANBAN[1]]))

        return body

    # --- The other hands ---

    def key_of(self, card):
        return next((row['idempotency_key'] for row in self.board.all('SELECT idempotency_key FROM tasks WHERE id=?', card)), None)

    def cards(self, *states):
        return [row for row in self.board.all('SELECT id, idempotency_key, status, body FROM tasks WHERE idempotency_key LIKE ? ORDER BY rowid',
                                              auto.KEY_PREFIX + '%') if not states or row['status'] in states]

    def put(self, card, **values):
        with closing(self.board.connect()) as db, db:
            db.execute(f'UPDATE tasks SET {", ".join(name + "=?" for name in values)} WHERE id=?', (*values.values(), card))

    def reclaim(self):
        """The dispatcher gives the cards of dead workers to new runs."""
        alive = {who.environment.get('HERMES_KANBAN_TASK') for who in self.participants}
        for row in self.cards('running'):
            if row['id'] not in alive:
                self.put(row['id'], status='ready', current_run_id=None, claim_lock=None)

    def collect(self, texts):
        self.sessions += 1
        findings = [('measured', text) for text in texts]
        session = f'session {self.sessions}'
        assert self.queued().enqueue('scope', session, findings, auto.destination_key(self.cloud.target))
        key = auto.KEY_PREFIX + auto._hash((auto._hash(('scope', session)), findings))
        self.expected[key] = tuple(texts)

    def leave_behind(self, rng):
        """An older version handed over a card, forgot its text and began to write."""
        text = rng.choice(list(TEXTS))
        self.collect([text])
        key, = self.expected
        body = auto._CARD_INSTRUCTION + json.dumps({'version': 1, 'findings': [['measured', text]],
                                                    'destination': auto.destination_key(self.cloud.target)}, separators=(',', ':'))
        with closing(self.board.connect()) as db:
            card = self.board.create_task(db, title=auto.TITLE, body=body, assignee='brain', workspace_kind='scratch', idempotency_key=key)
        with self.queued().transaction() as db:
            db.execute('UPDATE packages SET payload=NULL WHERE key=?', (key,))
        self.put(card, status=rng.choice(CARD_STATES))
        if rng.random() < 0.8:
            digest = delivery.finding_digest(auto.destination_key(self.cloud.target), text)
            self.leftovers(card, digest, rng.choice(('asked', 'sending', 'failed')), rng.choice((None, *TEXTS[text])))
        self.forgotten = key

    # --- What must hold after every step ---

    def note_attempt(self, key, digest, moment):
        last = self.attempts.get((key, digest))
        self.attempts[key, digest] = moment
        if last is not None and moment - last < delivery.RETRY_DELAYS[0]:
            self.hasty.append((key, digest))  # Raised here, the tool would report it as an ordinary failure.

    def pages(self, text):
        return [page for page in self.cloud.pages.values() if text in page['body']['storage']['value']]

    def promises_hold(self):
        self.assertEqual(self.hasty, [], 'More than one attempt per date')
        for text in TEXTS:
            self.assertLessEqual(len(self.pages(text)), 1, 'Two pages for one finding')
        unsaved = [(key, text) for key, texts in self.expected.items() for text in texts
                   if key not in self.lost and (key, text) not in self.declined and not self.pages(text)]
        self.assertGreaterEqual(self.waiting(), len(unsaved), 'A finding without a page is not counted as waiting')

    # --- One random order ---

    def disturb(self, rng):
        """One random event. Most of them only let somebody go on."""
        for who in self.participants:
            who.asleep = max(0, who.asleep - 1)
        awake = [who for who in self.participants if not who.asleep]
        if awake and rng.random() < 0.85:
            # Mostly the same one goes on, so that a whole run fits into a pause of another one.
            who = self.last if self.last in awake and rng.random() < 0.7 else rng.choice(awake)
            self.last, who.dying = who, rng.random() < self.deadly
            if rng.random() >= self.sleepy:
                return self.turn(who)
            who.asleep = rng.randrange(150)  # Overtaken by everybody else, as on a machine that was busy for a while.
            self.turn(who)
            return self.ordinary_run() if rng.random() < 0.5 else None
        event, = rng.choices(list(self.events), self.events.values())
        if event == 'collect' and len(self.expected) < 4:
            self.collect(rng.sample(list(TEXTS), rng.choice((1, 1, 2))))
        elif event in ('session', 'look', 'resend') and sum(who.name == event for who in self.participants) < 2:
            self.start(event, getattr(self, event))
        elif event == 'work':
            self.reclaim()
            ready = self.cards('ready')
            if ready:
                card = rng.choice(ready)['id']
                texts = [text for _, text in self.findings(card)]
                self.start('worker', self.worker(card, texts, self.whims(texts, rng)), profile='brain', environment=self.board.claim(card))
        elif event == 'person' and (cards := self.cards()):
            self.meddle(rng.choice(cards), rng.choice(('done', 'done', 'archived', 'blocked', 'ready', 'triage', 'delete', 'edit')))
        elif event == 'clock':
            self.now += rng.choice(WAITS)
            self.board.tick()
        elif event == 'fault' and len(self.cloud.faults) < 2:
            kind, moment, status = rng.choice(FAULTS)
            self.cloud.faults.append((kind, moment, WireError(status)))
        elif event == 'index':
            self.lagging = not self.lagging
            if not self.lagging:
                self.cloud.unindexed.clear()
        elif event == 'other':
            self.somebody_else(rng)

    def ordinary_run(self):
        """A session, the dispatcher and a check, each from its start to its end. Whoever was interrupted before stays so."""
        self.alone('session', self.session)
        self.reclaim()
        for card in self.cards('ready'):
            texts = [text for _, text in self.findings(card['id'])]
            order = [(index, 'observation') for index in range(len(texts))]
            self.alone('worker', self.worker(card['id'], texts, order), profile='brain', environment=self.board.claim(card['id']))
            self.promises_hold()
        self.alone('look', self.look)

    def somebody_else(self, rng):
        """For a version with more participants."""

    def whims(self, texts, rng):
        """Which calls a model makes, in which order."""
        order = []
        for index, text in enumerate(texts):
            for _ in range(rng.choice((0, 1, 1, 1, 2, 4))):
                order.append((index, rng.choices((*TEXTS[text], 'observation', 'decline'), (*[2] * len(TEXTS[text]), 3, 1))[0]))
        rng.shuffle(order)
        return order

    def findings(self, card):
        try:
            return auto.package(self.board.task(card))[1]
        except auto.ObservationError:
            return []

    def meddle(self, card, action):
        only_copy = card['idempotency_key'] == getattr(self, 'forgotten', None)
        if action == 'delete':
            self.board.delete(card['id'])
        elif action == 'edit':
            self.put(card['id'], body='Changed by somebody')
        else:
            self.put(card['id'], status=action, scheduled_until=None, current_run_id=None, claim_lock=None)
        if only_copy and action in ('delete', 'edit'):
            self.lost.add(card['idempotency_key'])

    def play(self, seed):
        rng = random.Random(seed)
        self.profile, self.last = 'default', None
        self.events = USUAL | {name: weight for name, weight in TROUBLES.items() if rng.random() < 0.5}
        self.deadly, self.sleepy = rng.choice((0, 0.01)), rng.choice((0.02, 0.1, 0.2))
        if rng.random() < 0.3:
            self.leave_behind(rng)
        self.collect(rng.sample(list(TEXTS), 1))
        for _ in range(STEPS):
            self.disturb(rng)
            self.promises_hold()
        self.finish(kill=rng.random() < 0.5)
        self.promises_hold()
        self.settle()

    def settle(self):
        """Nobody disturbs any more. First only the clock runs, then ordinary days follow, and then a person sends what is left."""
        self.cloud.faults.clear()
        self.now += watch.LONGEST_WAIT + 1
        self.board.tick()
        self.alone('look', self.look)
        self.everything_overdue_is_listed()
        self.lagging = False
        self.cloud.unindexed.clear()
        self.generation = 'applied again'  # A write that lost its card holds all others until Check and Apply.
        for day in range(4):
            if day >= 2 and self.waiting():
                self.alone('resend', self.resend)
            for card in self.cards('todo'):
                self.put(card['id'], status='ready')
            self.ordinary_run()
            self.now += 25 * 3600
            self.board.tick()
            self.alone('look', self.look)
            self.everything_overdue_is_listed()
        self.assertLessEqual(self.waiting(), len(self.lost), 'The command reaches everything whose text still exists')
        if not self.waiting():
            self.nobody_is_alarmed()
        for key, texts in self.expected.items():
            for text in texts:
                if key not in self.lost and (key, text) not in self.declined:
                    page, = self.pages(text)
                    self.assertIn('cb-managed', self.cloud.labels[page['id']])


class RandomOrderTest(RandomOrderCase):
    def test_promises_hold_in_any_order(self):
        given = os.environ.get('CB_RANDOM_SEED')
        seeds = [int(given)] if given else [*range(FIRST_SEED, FIRST_SEED + RUNS), random.SystemRandom().randrange(10**9)]
        for seed in seeds:
            with self.subTest(CB_RANDOM_SEED=seed):
                self.doCleanups()
                self.setUp()
                self.play(seed)


if __name__ == '__main__':
    unittest.main()
