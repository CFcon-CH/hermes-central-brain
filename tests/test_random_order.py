"""Everybody at once, in random order: sessions, two checks, brain workers, a person at the board, crashes, the clock and leftovers.

Each participant is a thread, but only one runs at a time. Before every transaction and every change in Confluence it may lose
its turn to any other one, for a moment or for long, or die there. After every single step the same few promises are checked
against what the test itself knows, not against what the plugin noted. A failure names its seed: ``CB_RANDOM_SEED=<seed>``
runs exactly that order again, ``CB_RANDOM_RUNS=<number>`` runs more of them.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import partial
from itertools import count
import json
import os
import random
import sys
import threading
import unittest
from unittest.mock import patch

from board_fixture import Board, BrainCase, Killed, handoffs, partial_block, partial_complete
from central_brain import auto_observe as auto, brain_publication as brain, delivery, old_handoffs, watch
from central_brain.observation_runtime import Journal
from central_brain.service_account import WireError
from cloud_fixture import Cloud, NODE, body_of
from test_host_integration import module

RUNS, STEPS = int(os.environ.get('CB_RANDOM_RUNS', 40)), 150
FIRST_SEED = 20261224
# Each text with the wiki topics a model may choose for it. The last two merge into the same page.
TEXTS = {'Repeated verification gave the same result.': ('verification', 'result'),
         'The nightly export finishes within two minutes.': ('export',),
         'The export repeats every verification step.': ('export', 'verification')}
OLD_TEXT = 'An older version has handed over this finding.'
ASK, CALM, OPT_OUT = 'Please look after both machines tonight, then report.', 'Please be brief.', 'Bitte nichts davon speichern.'
FAULTS = [('search', 'before', 500), ('title', 'before', 500), ('create', 'before', 0), ('create', 'after', 0), ('label', 'before', 0),
          ('label', 'after', 0), ('update', 'before', 0), ('update', 'after', 0)]
USUAL = {'chat': 3, 'session': 4, 'look': 5, 'work': 9, 'clock': 6}
# Each order has only some of these. With all of them at once, one trouble would hide the other.
TROUBLES = {'person': 3, 'resend': 2, 'fault': 3, 'index': 1, 'other': 2, 'caught up': 0.2, 'late': 0.5, 'board': 3, 'brain': 1.5,
            'recorded': 0.5, 'switched': 3, 'back': 0.7, 'set': 2}
WAITS = (1, 60, 301, 1000, 3700, 6 * 3600 + 1, 25 * 3600, 40 * 24 * 3600)  # The last one is longer than anything was ever kept.
JUMPS = (-400 * 24 * 3600, -3700, -30, 30, 3700, 400 * 24 * 3600)  # By how much somebody sets the clock.
KANBAN = ('HERMES_KANBAN_TASK', 'HERMES_KANBAN_RUN_ID', 'HERMES_KANBAN_CLAIM_LOCK')
CARD_STATES = ('todo', 'ready', 'scheduled', 'blocked', 'triage', 'done', 'archived')
EDITS = {'remove': lambda rows: rows.pop(0), 'replace': lambda rows: rows[0].__setitem__(1, 'Somebody wrote another finding here.'),
         'add': lambda rows: rows.append(['measured', 'Somebody added a finding here.']), 'swap': lambda rows: rows.reverse()}
WRITE_TXN, TRANSACTION, REQUEST, CONNECT, CREATE = Board.write_txn, Journal.transaction, Cloud.request, Board.connect, Board.create_task


@dataclass
class Late:
    """A hand-off that an older version made after its cards were listed."""
    board: object
    known: bool  # Whether its outbox still has the key.
    card: bool  # Whether it still has a card.


class Participant(threading.Thread):
    """A process of its own: with its environment and its memory, and nothing left of either once it is dead."""

    def __init__(self, name, body, profile='default', environment=(), board=None):
        super().__init__(name=name, daemon=True)
        self.body, self.profile, self.environment, self.board = body, profile, dict(environment), board
        self.asked, self.holds = set(), set()
        self.mine, self.back = threading.Semaphore(0), threading.Semaphore(0)
        self.depth, self.asleep, self.dying, self.over, self.error = 0, 0, False, False, None
        self.wrote = False  # A page of which this process has not noted anything yet.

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
    hook_runs = 0.8  # How often the plugin is told which message starts a turn.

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

        def create_task(board, db, **kwargs):
            if isinstance(threading.current_thread(), Participant):
                case.assertFalse(case.off, 'A new card although it is off')
            return CREATE(board, db, **kwargs)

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
                if isinstance(who, Participant):
                    who.wrote |= cloud.pages.keys() != before

        self.participants, self.hasty, self.lagging = [], [], False
        self.expected, self.declined, self.attempts, self.sessions = {}, set(), {}, 0
        self.old, self.old_pages, self.late, self.listed = None, 0, [], 0
        self.taken = {}  # The findings of the packages an older version took over, by key. They belong to the list.
        self.transcript, self.told, self.hermes, self.latest = [], [], '1.1', 0  # ``latest``: the furthest the clock ever was.
        self.numbers = count()  # Of the messages.
        self.away, self.archived = None, None  # What is gone of the second board: ``(where it is, where it belongs, its name)``.
        self.note_away = None  # The note at the old place of the archived one.
        self.brain_away, self.brain_moves, self.refusals = None, 0, set()
        for owner, name, wrapper in ((Board, 'write_txn', write_txn), (Cloud, 'request', request), (Board, 'create_task', create_task),
                                     (Board, 'connect', lambda board, *args, **kwargs: fast(CONNECT(board, *args, **kwargs))),
                                     (Journal, 'transaction', lambda journal, deadline=None: step(TRANSACTION(journal, deadline)))):
            self.enterContext(patch.object(owner, name, wrapper))
        super().setUp()
        self.main, self.side = self.board.path, self.side_board()
        self.chat = auto.Collection(self.root, 'fixture', lambda: not self.off, lambda *entry: self.told.append(entry[2]),
                                    destination=auto.destination_key(self.cloud.target), board=lambda: self.main)
        self.chat._scope = lambda board: 'scope'
        for path in (self.main, self.side):
            with closing(self.board.connect(path)) as db:
                db.execute('PRAGMA journal_mode=WAL')  # As on the native board: a reader blocks nobody.
        begin, release, confirm = delivery.Ledger.begin, delivery.Ledger.release, delivery.Ledger.confirm

        def counted(book, key, digest, *args, **kwargs):
            admitted = begin(book, key, digest, *args, **kwargs)
            if admitted is not None:
                self.note_attempt(key, digest, self.now)  # Nobody else had a turn since the commit.
            return admitted

        def released(book, key):
            release(book, key)
            for finding in [finding for finding in self.attempts if finding[0] == key]:
                del self.attempts[finding]  # A person has sent it again, so it is due at once.

        def confirmed(book, *args, **kwargs):
            confirm(book, *args, **kwargs)
            threading.current_thread().wrote = False

        self.enterContext(patch.object(delivery.Ledger, 'begin', counted))
        self.enterContext(patch.object(delivery.Ledger, 'release', released))
        self.enterContext(patch.object(delivery.Ledger, 'confirm', confirmed))
        self.addCleanup(self.finish, kill=True)

    # --- Whose turn it is ---

    def turn(self, who):
        """Let one participant go on until it pauses or ends."""
        os.environ.update({name: who.environment.get(name, '') for name in KANBAN})
        self.profile, delivery._asked, Journal._pending_holds = who.profile, who.asked, who.holds
        self.board.path = who.board or self.main
        who.mine.release()
        who.back.acquire()
        self.board.path = self.main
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

    def session(self, board=None):
        self.boundary(board or self.main)

    def look(self):
        self.may_fail(watch.check)

    def resend(self):
        self.may_fail(watch.resend)

    def may_fail(self, step):
        """If the brain profile goes away in the middle of a command, that one ends with an error. It never takes it for an empty one."""
        moves = self.brain_moves
        try:
            step()
        except auto.ObservationError:
            if moves == self.brain_moves:
                raise

    def waiting(self):
        """The number the user is shown."""
        return watch.status(self.cloud.target)['waiting']

    def everything_overdue_is_listed(self):
        """Without any session, only by the clock and the schedule."""
        reminder, held = watch.check().splitlines(), self.on_hold()
        old = reminder.pop().removeprefix('Altbestand: ') if reminder and reminder[-1].startswith('Altbestand: ') else None
        self.old_is_said(old)
        if held:
            self.assertRegex(reminder.pop(), f'^Central Brain: {held} angehalten')
        waiting = self.waiting() - held
        self.assertEqual(bool(reminder), waiting > 0, 'Nothing waits, nothing is listed')
        self.assertEqual(any(line.startswith(f'Central Brain: {waiting} Beobachtung') for line in reminder), waiting > 0, reminder)

    def old_is_said(self, line):
        """What there is to say about the cards an older version left, and about a board nobody can read."""
        old, _, board = (line or '').partition('; ') if 'Board' not in (line or '')[:5] else ('', '', line)
        # Nobody can count the cards on a board that is gone. Then the board itself has to be named, see below.
        late, open_ = sum(late.known or self.in_sight(late) for late in self.late), self.listed + (self.old == 'recorded')
        said = [f'{open_} ohne Ergebnis'] * bool(open_) + [f'{late} Karte(n) fehlen in der Liste'] * bool(late)
        self.assertEqual(old, 'Profil brain fehlt' if self.brain_away else ', '.join(said), 'A hand-off of an older version went out of sight')
        named = set(board.removeprefix('Board fehlt oder ist nicht lesbar: ').split(', ')) if board else set()
        # The old place of an archived board is named as long as a package waits for its card there.
        self.assertEqual(named - ({'second'} if self.archived else set()), {self.away[2]} - ({'second'} if self.archived else set()) if self.away else set(),
                         'A board nobody can read')
        if self.away:
            self.assertIn(self.away[2], named, 'A board nobody can read')

    def on_hold(self):
        """How many findings get no card now, because it is off and there is none yet."""
        if not self.off or self.brain_away:
            return 0
        noted = {key for key, _, _, board, _ in self.outbox.unsaved() if board} | {card['idempotency_key'] for card in self.cards()}
        return sum(len(package.waiting) for key, package in delivery.packages().items() if key not in noted)

    def in_sight(self, late):
        return late.card and not (self.away and late.board == self.side)

    def nobody_is_alarmed(self):
        self.assertEqual(watch.check(), '')

    def text_at(self, card, index):
        """The finding a call is about: what was accepted, whatever the card says by now."""
        texts = self.expected.get(self.key_of(card), ())
        return texts[index] if index < len(texts) else None

    def refused(self, key, text):
        """A model asked for it, and it was stored. A model that dies in between leaves the finding open."""
        if self.brain_away:
            return (key, text) in self.refusals  # Nobody can have refused anything since.
        outcome = delivery.ledger().outcome(key, delivery.finding_digest(auto.destination_key(self.cloud.target), text))
        refused = outcome is not None and outcome['result'] == 'declined' and (key, text) in self.declined
        if refused:
            self.refusals.add((key, text))
        return refused

    def worker(self, card, order):
        """A model that may repeat a call, change its mind, decline or forget a finding, and close whenever it likes."""
        def decide(index, action):
            args = {'index': index, 'decline': 'not_durable'} if action == 'decline' else {'index': index, 'node': NODE}
            if action not in ('decline', 'observation'):
                args['topic'] = action
            if action == 'decline':
                self.declined.add((self.key_of(card), self.text_at(card, index)))
            brain.handle(args)

        def body():
            for index, action in order:
                decide(index, action)
            for tool, move in (('kanban_complete', partial_complete), ('kanban_complete', partial_complete), ('kanban_block', partial_block)):
                if not self.board.all('SELECT 1 FROM tasks WHERE id=? AND current_run_id=?', card, int(os.environ[KANBAN[1]])):
                    return  # Parked by the gate, or taken away by somebody else.
                key = self.key_of(card)
                if delivery.gate(tool_name=tool, args={}) is None:
                    self.may_close(key, tool)
                    with closing(self.board.connect()) as db:
                        move(self.board, db, card, int(os.environ[KANBAN[1]]))

        return body

    def may_close(self, key, tool):
        """What the gate has just allowed, against what the test itself knows."""
        if tool == 'kanban_complete' and key is not None:
            texts = self.expected.get(key)
            self.assertIsNotNone(texts, 'A worker finished a card of an older version')
            for text in texts:
                self.assertTrue(self.pages(text) and not self.refused(key, text), 'A worker finished a card with an open finding')

    # --- The other hands ---

    def key_of(self, card):
        return next((row['idempotency_key'] for row in self.board.all('SELECT idempotency_key FROM tasks WHERE id=?', card)), None)

    def boards(self):
        return [path for path in (self.main, self.side) if path.exists()]

    def cards(self, *states):
        return [row | {'board': path} for path in self.boards() for row in self.on(
            path, self.board.all, 'SELECT id, idempotency_key, status, body FROM tasks WHERE idempotency_key LIKE ? ORDER BY rowid', auto.KEY_PREFIX + '%')
                if not states or row['status'] in states]

    def at(self, card):
        """The board of a card. No two cards have the same ID."""
        return next((path for path in self.boards() if self.on(path, self.board.task, card)), self.main)

    def put(self, card, **values):
        with closing(self.board.connect(self.at(card))) as db, db:
            db.execute(f'UPDATE tasks SET {", ".join(name + "=?" for name in values)} WHERE id=?', (*values.values(), card))

    def reclaim(self):
        """The dispatcher gives the cards of dead workers to new runs."""
        alive = {who.environment.get('HERMES_KANBAN_TASK') for who in self.participants}
        for row in self.cards('running'):
            if row['id'] not in alive:
                self.put(row['id'], status='ready', current_run_id=None, claim_lock=None)

    def talk(self, rng, texts):
        """One reply in the only chat there is, with what the user writes meanwhile, a compression, and an end or none."""
        self.now += 5
        self.sessions += 1
        session, rows, meanwhile, said = f'session {self.sessions}', self.transcript, [], []
        for row in rows if rng.random() < 0.3 else ():
            row.pop('_turn_token', None)  # The chat is loaded from the store again.

        def add(role, content, **more):
            rows.append({'role': role, 'content': content, 'timestamp': self.now, 'message_uid': f'message {next(self.numbers)}'} | more | (
                {'_turn_token': session} if self.hermes == '1.1' else {}))

        # What an earlier reply left behind counts only if nobody can tell any more where this one begins.
        earlier = any(OPT_OUT in row['content'] for row in rows if self.is_interjection(row))
        known = rng.random() < self.hook_runs or self.hermes == '1.1'
        add('user', rng.choice(('{}', '[Fri 2026-12-25 15:00] {}', '[Fri 2026-12-25 15:00] {}\n\n[Note: a notice of the host.]')).format(ASK))
        host = {'agent': module('agent'), 'agent.message_metadata': module('agent.message_metadata', current_turn_token=lambda: session)}
        with patch.dict(sys.modules, host if self.hermes == '1.1' else {}):
            if known:
                self.before_turn(session, rows)
            self.now += 1
            self.chat.start(session, bool(self.off), user=ASK)
        for kind in rng.choices(('steer', 'redirect', 'compression'), (3, 3, 1), k=rng.choice((0, 0, 1, 2, 3))):
            self.now += 1
            if 'set' in self.events and rng.random() < 0.3:
                self.set_clock(rng)
            text = rng.choice((CALM, CALM, OPT_OUT))
            if kind == 'compression':
                self.chat.overhear(list(rows))
                rows[:] = [{'role': 'user', 'content': 'A summary of the chat so far.', 'timestamp': self.now - 2}]
                continue
            add('assistant', 'Half a reply.')
            if kind == 'steer':
                add('user', f'[OUT-OF-BAND USER MESSAGE]\n{text}\n[/OUT-OF-BAND USER MESSAGE]', display_kind='steer')
            else:
                add('user', text, api_content=f'{auto._REDIRECT}\nHalf a reply.\n\n{text}')
                meanwhile.append(text)
            said.append(text)
        if rng.random() < 0.2:
            return  # Broken off for good: there is no reply, and what was said about it counts for no other one.
        findings = [('measured', text) for text in texts]
        reply = '\n'.join(('Done.', '', '[obs]', *(f'{origin}: {text}' for origin, text in findings), '[/obs]'))
        add('assistant', reply)
        user = ASK + ''.join(f'\n\nUser correction during the turn: {text}' for text in meanwhile)
        self.told.clear()
        if rng.random() < 0.5:
            auto.post_turn(None, session_id=session, user_message=user, assistant_response=reply, conversation_history=list(rows))
        self.chat.sync(session, user, reply, list(rows))
        key = auto.KEY_PREFIX + auto._hash((auto._hash(('scope', session)), findings))
        accepted = key in [row[0] for row in self.outbox.unsaved()]
        doubtful = earlier and not known
        self.assertEqual(accepted, not self.off and OPT_OUT not in said and not doubtful,
                         'What the user said about this reply, and only about this one')
        # On Hermes 1.0 nobody can tell either what was said after a compression.
        reasons = {'user_opt_out'} if self.hermes == '1.1' else {auto.OPT_OUT_UNCLEAR} if not known else {'user_opt_out', auto.OPT_OUT_UNCLEAR}
        self.assertEqual(len(self.told), (OPT_OUT in said or doubtful) and not self.off)
        self.assertLessEqual(set(self.told), reasons)
        if accepted:
            self.expected[key] = tuple(texts)

    @staticmethod
    def is_interjection(row):
        return 'display_kind' in row or 'api_content' in row

    def before_turn(self, session, rows):
        auto.pre_turn(session_id=session, conversation_history=list(rows))

    def set_clock(self, rng):
        self.latest = max(self.latest, self.now)
        self.now += rng.choice(JUMPS)

    def leave_behind(self, rng):
        """A card of an older version, whose outbox forgot its text. Its page may be there, and known to the search or not."""
        body = auto._CARD_INSTRUCTION + json.dumps({'version': 1, 'findings': [['measured', OLD_TEXT]],
                                                    'destination': auto.destination_key(self.cloud.target)}, separators=(',', ':'))
        with closing(self.board.connect()) as db:
            card = self.board.create_task(db, title=auto.TITLE, body=body, assignee='brain', workspace_kind='scratch',
                                          idempotency_key=auto.KEY_PREFIX + 'f' * 64)
        self.put(card, status=rng.choice(CARD_STATES))
        if rng.random() < 0.5:
            self.cloud._add('999', rng.choice((OLD_TEXT.rstrip('.'), 'Central Brain wiki: version')), '11', body_of(OLD_TEXT),
                            rng.choice(((), ('cb-managed', 'type-wiki', 'cb-state-1-assumed'))))
            self.cloud.unindexed.update(rng.choice(((), ('999',))))
        self.old_pages = len(self.pages(OLD_TEXT))
        self.record_old()
        self.old = 'recorded'

    def come_late(self, rng):
        """An older version hands over once more after its cards were listed: on any board, and its outbox may know it or not."""
        self.sessions += 1
        key, board = f'{auto.KEY_PREFIX}{self.sessions:064x}', rng.choice(self.boards())
        with closing(self.board.connect(board)) as db:
            card = self.board.create_task(db, title=auto.TITLE, body='unreadable', assignee='brain', workspace_kind='scratch', idempotency_key=key)
        self.put(card, status=rng.choice(CARD_STATES))
        late = Late(board, rng.random() < 0.3, True)
        if late.known:
            with self.outbox.transaction() as db:
                self.outbox._prepare(db)
                db.execute('INSERT INTO packages VALUES (?, ?, ?, NULL, ?)', (key, 'session', self.now, 'scope'))
            if rng.random() < 0.5:
                self.on(board, self.board.delete, card)
                late.card = False
        self.late.append(late)

    def move_board(self, rng):
        """Hermes archives the second board for good, or its file is gone for a while. Of an archived one the folder may be gone
        as well, or everything but the folder."""
        if self.away:
            kept, place, _ = self.away
            if self.note_away:
                place.rmdir()
                self.note_away.rename(self.side.parent)
            kept.rename(place)
            self.away = self.note_away = None
        elif not any(who.board == self.side or who.name == 'resend' for who in self.participants):  # Nobody works on it just then.
            board = self.archived or self.side
            with closing(self.board.connect(board)) as db:
                db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            if not self.archived and rng.random() < 0.5:
                self.archived = self.archive(self.side)
            elif self.archived and rng.random() < 0.6:
                self.away = board.parent.rename(self.root / 'elsewhere'), board.parent, 'second'
                if rng.random() < 0.5:
                    self.note_away = self.side.parent.rename(self.root / 'note elsewhere')
                    board.parent.mkdir()
                    self.away = *self.away[:2], board.parent.name
            else:
                self.away = board.rename(board.with_name('elsewhere.db')), board, board.parent.name

    def move_brain(self):
        """The folder of the profile that keeps the results is gone for a while. None of its workers can run then."""
        if self.brain_away:
            self.brain_away.rename(self.home)
            self.brain_away = None
            self.brain_moves += 1
        elif not any(who.profile == 'brain' for who in self.participants):
            self.brain_moves += 1
            self.promises_hold()  # So that the test knows every refusal there is.
            self.brain_away = self.home.rename(self.root / 'brain elsewhere')

    def record_again(self):
        """Somebody stops Hermes and repeats the recording, as the guide says. It lists what it can see, and says so if that is not all."""
        self.finish(kill=True)
        gap = self.away and self.archived
        try:
            shown = self.record_old()
        except handoffs.NotSafe as reason:
            unnoted = {key for key, _, _, board, _ in self.outbox.unsaved() if board is None} & {card['idempotency_key'] for card in self.cards()}
            self.assertTrue(self.brain_away or self.away and not gap or unnoted, reason)
            return
        self.assertEqual('NOT COMPLETE' in shown, bool(gap), shown)
        seen = [late for late in self.late if self.in_sight(late) or late.known and not gap]
        self.late = [late for late in self.late if late not in seen]
        self.listed += len(seen)

    def still_open(self, package):
        """How many of its findings the list has to show as open, once an older version has taken the package over."""
        return len(package.waiting)

    def back_and_forth(self, rng):
        """Somebody goes back to an older version, which runs for a while or not at all, and installs this one again."""
        self.finish(kill=True)
        texts, there = {row[0] for row in self.outbox.unsaved()}, {card['idempotency_key'] for card in self.cards()}
        before = None if self.brain_away else {key: package for key, package in delivery.packages().items() if package.waiting}
        try:
            self.go_back()
        except handoffs.NotSafe as reason:
            # Hermes parks no card that is in triage, so a person has to move that one first.
            self.assertTrue(self.brain_away or self.away and not self.archived or texts - there or self.cards('triage'), reason)
            return
        self.assertFalse(self.brain_away or texts - there)
        runs = rng.choice(('on', 'off', 'not at all'))
        if runs != 'not at all':
            self.older_version_runs(off=runs == 'off')
            for key in before:
                self.taken[key] = self.expected.pop(key)
                self.listed += self.still_open(before[key])
        for card in self.cards():
            if rng.random() < 0.3:
                self.meddle(card, rng.choice(('delete', 'edit', *EDITS)))
        self.record_again()

    def switch(self):
        """Somebody turns Auto-Observe off or on again, at whatever moment."""
        self.off ^= {self.root}

    def catch_up(self):
        """The only one that enters results for the cards of an older version."""
        path = delivery.old_list()
        cards = old_handoffs.load(path)
        for card in cards:
            card['results'] = [{'result': 'written', 'page_id': '999'}]
        old_handoffs.save(path, cards)
        self.old, self.listed = self.old and 'caught up', 0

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
        unsaved = {(key, text) for key, texts in self.expected.items() for text in texts
                   if not self.pages(text) and not self.refused(key, text)}
        status = watch.status(self.cloud.target)
        self.assertGreaterEqual(status['waiting'], len(unsaved), 'A finding without a page is not counted as waiting')
        self.every_finding_is_accounted_for(status['old'])
        held = self.on_hold()
        self.assertEqual((status['held'] or '').split(',')[0], f'{held} angehalten' * bool(held), 'What is on hold')
        cards = [(card['board'], card['idempotency_key']) for card in self.cards()]
        self.assertEqual(len(cards), len(set(cards)), 'Two cards for one package')

    def every_finding_is_accounted_for(self, old_line):
        """Each finding of an outbox has a result or waits, and the card of an older version is seen and left alone."""
        found, book, target = delivery.packages(), delivery.ledger(), auto.destination_key(self.cloud.target)
        ended = 0
        for key, texts in self.expected.items():
            for text in texts:
                digest = delivery.finding_digest(target, text)
                open_ = key in found and digest in found[key].waiting
                if self.brain_away:  # Nobody knows the results. Then everything that still has a text is open.
                    self.assertEqual(open_, key in found, 'A finding ended without the profile that keeps the results')
                    continue
                outcome = book.outcome(key, digest)
                self.assertNotEqual(open_, outcome is not None, 'Neither a result nor waiting')
                ended += outcome is not None
        if not self.brain_away:
            self.assertEqual(ended + sum(len(package.waiting) for package in found.values()), sum(map(len, self.expected.values())), 'The balance')
        self.old_is_said(old_line)
        self.assertEqual(len(self.pages(OLD_TEXT)), self.old_pages)
        if self.taken and not self.brain_away:
            listed = {card['key']: card['text'] for card in old_handoffs.load(delivery.old_list())}
            for key, texts in self.taken.items():
                self.assertEqual([text for text in texts if text not in listed.get(key, '')], [], 'A finding got lost on the way back')

    # --- One random order ---

    def disturb(self, rng):
        """One random event. Most of them only let somebody go on."""
        for who in self.participants:
            who.asleep = max(0, who.asleep - 1)
        awake = [who for who in self.participants if not who.asleep]
        if awake and rng.random() < 0.85:
            # Mostly the same one goes on, so that a whole run fits into a pause of another one.
            who = self.last if self.last in awake and rng.random() < 0.7 else rng.choice(awake)
            self.last, who.dying = who, rng.random() < (0.3 if who.wrote and self.deadly else self.deadly)
            if rng.random() >= self.sleepy:
                return self.turn(who)
            who.asleep = rng.randrange(150)  # Overtaken by everybody else, as on a machine that was busy for a while.
            self.turn(who)
            return self.ordinary_run() if rng.random() < 0.5 else None
        event, = rng.choices(list(self.events), self.events.values())
        if event == 'chat' and len(self.expected) < 4:
            self.talk(rng, rng.sample(list(TEXTS), rng.choice((1, 1, 2))))
        elif event == 'session' and sum(who.name == event for who in self.participants) < 2:
            board = rng.choice(self.boards())
            self.start(event, partial(self.session, board), board=board)
        elif event in ('look', 'resend') and sum(who.name == event for who in self.participants) < 2:
            self.start(event, getattr(self, event))
        elif event == 'work' and not self.brain_away:
            self.reclaim()
            ready = self.cards('ready')
            if ready:
                self.work(rng.choice(ready), self.start, lambda card: self.whims(self.findings(card), rng))
        elif event == 'person' and (cards := self.cards()):
            self.meddle(rng.choice(cards), rng.choice(('done', 'done', 'archived', 'blocked', 'ready', 'triage', 'delete', 'edit', 'edit', *EDITS)))
        elif event == 'clock':
            self.time_passes(rng.choice(WAITS))
        elif event == 'set':
            self.set_clock(rng)
        elif event == 'fault' and len(self.cloud.faults) < 2:
            kind, moment, status = rng.choice(FAULTS)
            self.cloud.faults.append((kind, moment, WireError(status)))
        elif event == 'index':
            self.lagging = not self.lagging
            if not self.lagging:
                self.cloud.unindexed.clear()
        elif event == 'other':
            self.somebody_else(rng)
        elif event == 'caught up' and (self.old or self.listed) and not self.brain_away:
            self.catch_up()
        elif event == 'brain':
            self.move_brain()
        elif event == 'recorded':
            self.record_again()
        elif event == 'late' and len(self.late) < 2:
            self.come_late(rng)
        elif event == 'board':
            self.move_board(rng)
        elif event == 'switched':
            self.switch()
        elif event == 'back':
            self.back_and_forth(rng)

    def time_passes(self, seconds):
        self.now += seconds
        for path in self.boards():
            self.on(path, self.board.tick)

    def work(self, row, begin, order):
        card, board = row['id'], row['board']
        environment = self.on(board, self.board.claim, card)
        begin('worker', self.worker(card, order(card)), profile='brain', environment=environment, board=board)

    def ordinary_run(self):
        """A session, the dispatcher and a check, each from its start to its end. Whoever was interrupted before stays so."""
        self.alone('session', self.session)
        self.reclaim()
        for row in self.cards('ready') if not self.brain_away else ():
            self.work(row, self.alone, lambda card: [(index, 'observation') for index in range(len(self.findings(card)))])
            self.promises_hold()
        self.alone('look', self.look)

    def somebody_else(self, rng):
        """For a version with more participants."""

    def whims(self, texts, rng):
        """Which calls a model makes, in which order."""
        order = []
        for index, text in enumerate(texts):
            for _ in range(rng.choice((0, 1, 1, 1, 2, 4))):
                topics = TEXTS.get(text, ())
                order.append((index, rng.choices((*topics, 'observation', 'decline'), (*[2] * len(topics), 3, 1))[0]))
        rng.shuffle(order)
        return order

    def findings(self, card):
        try:
            return [text for _, text in auto.package(self.on(self.at(card), self.board.task, card))[1]]
        except auto.ObservationError:
            return []

    def meddle(self, card, action):
        if action == 'delete' and self.expected.get(card['idempotency_key']) is None and card['idempotency_key'] != auto.KEY_PREFIX + 'f' * 64:
            pass  # Nobody can notice that a late card is gone, unless an outbox knows it. That one is deleted at once.
        elif action == 'delete':
            self.on(card['board'], self.board.delete, card['id'])
        elif action == 'edit' or action in EDITS and not self.findings(card['id']):
            self.put(card['id'], body='Changed by somebody')
        elif action in EDITS:
            self.put(card['id'], body=self.on(card['board'], self.edited, card['id'], EDITS[action]))
        else:
            self.put(card['id'], status=action, scheduled_until=None, current_run_id=None, claim_lock=None)

    def play(self, seed):
        rng = random.Random(seed)
        self.profile, self.last = 'default', None
        self.events = USUAL | {name: weight for name, weight in TROUBLES.items() if rng.random() < 0.5}
        self.deadly, self.sleepy = rng.choice((0, 0.01)), rng.choice((0.02, 0.1, 0.2))
        self.hermes = rng.choice(('1.0', '1.1'))
        if rng.random() < 0.3:
            self.leave_behind(rng)
        while not self.expected:
            self.talk(rng, rng.sample(list(TEXTS), 1))
        for _ in range(STEPS):
            self.disturb(rng)
            self.promises_hold()
        self.finish(kill=rng.random() < 0.5)
        self.promises_hold()
        self.settle()

    def settle(self):
        """Nobody disturbs any more. First only the clock runs, then ordinary days follow, and then a person sends what is left.

        If somebody set it back, it first has to come to where it was: what is due then stays due then.
        """
        self.cloud.faults.clear()
        self.time_passes(max(0, self.latest - self.now) + watch.LONGEST_WAIT + 1)
        self.alone('look', self.look)
        self.everything_overdue_is_listed()
        self.lagging = False
        self.cloud.unindexed.clear()
        if self.away:
            self.move_board(None)
        if self.brain_away:
            self.move_brain()
        self.promises_hold()
        if self.off:
            self.ordinary_run()
            self.promises_hold()
            self.switch()  # Now what was on hold has to go out by itself.
        if self.late or self.listed:
            self.alone('session', self.session)  # The recording asks for it if one died between a card and its note.
            self.record_old()
            self.late, self.old = [], self.old or 'caught up'
            self.catch_up()
        self.generation = 'applied again'  # A write that lost its card holds all others until Check and Apply.
        for day in range(4):
            if day >= 2 and self.waiting():
                self.alone('resend', self.resend)
            for card in self.cards('todo'):
                self.put(card['id'], status='ready')
            self.ordinary_run()
            self.time_passes(25 * 3600)
            self.alone('look', self.look)
            self.everything_overdue_is_listed()
        self.assertEqual(self.waiting(), 0, 'The command reaches everything that waits')
        results = [row for row in delivery.ledger()._rows('SELECT key, digest FROM outcomes') if row['key'] not in self.taken]
        self.assertEqual(len(results), sum(map(len, self.expected.values())), 'Each finding has exactly one result')
        if self.old:
            self.catch_up()
        self.nobody_is_alarmed()
        for key, texts in self.expected.items():
            for text in texts:
                if not self.refused(key, text):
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
