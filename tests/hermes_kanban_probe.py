"""Verify native in-process Kanban from the Hermes memory hook dispatcher."""
import json
import os
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from central_brain import auto_observe


def verify_boundary_lease():
    from agent import side_question_lease as leases

    class Agent:
        _cached_system_prompt = 'Synthetic system prompt'
        _current_turn_id = 'first'
        session_id = 'fixture-session'
        tools = []

    agent = Agent()
    with patch.object(leases, 'runtime_key', return_value='fixture', create=True), \
         patch.object(leases, '_consented_plugin_loaded', return_value=True), \
         patch.object(leases, 'time', SimpleNamespace(monotonic=lambda: 100.0)):
        expires = leases.issue_side_question_token(agent, [], 'first')
        later = leases.issue_side_question_token(agent, [], 'first', replace_older=False)
        assert expires and later
        agent._current_turn_id = 'second'
        assert leases.take_lease(later, 'Synthetic boundary prompt', plugin_id='central-brain') is None
        agent._current_turn_id = 'first'
    with patch.object(leases, 'time', SimpleNamespace(monotonic=lambda: 161.0)):
        assert leases.take_lease(expires, 'Synthetic boundary prompt', plugin_id='central-brain') is None
    print('Native same-agent lease rejected after the next turn and after 61 seconds; no model called')


def hand_over(board, mark, *findings):
    """One package from the outbox of the default profile to its card, as a session does it."""
    outbox, cards = auto_observe.Outbox(Path(os.environ['HERMES_HOME'])), []
    assert outbox.enqueue(mark, mark, findings, 'fixture')
    outbox.flush(mark, lambda key, body: cards.append(auto_observe.create_card(key, body, board=board)), board)
    return cards[0]


def waiting(card=None):
    """The states of all findings that wait, or of those of one card, by the names of their cards."""
    from central_brain import watch

    view = watch._look()
    found = {view.cards[package.key].id: list(package.waiting.values()) for package in watch._waiting(view.packages)}
    return found if card is None else found.get(card, [])


def package_of(card):
    from central_brain import delivery, watch

    cards = watch._look().cards
    return next(package for package in delivery.packages().values() if cards[package.key].id == card)


def verify_parking(home, board):
    """The real board, the real pre_tool_call dispatcher and the real timer keep an unconfirmed card open."""
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.plugins import PluginContext, PluginManifest, get_plugin_manager, resolve_pre_tool_block

    from central_brain import delivery

    PluginContext(PluginManifest(name='fixture', key='fixture'), get_plugin_manager()).register_hook('pre_tool_call', delivery.gate)
    card = hand_over(board, 'e', ('measured', 'The native timer wakes a parked package.'))

    def attempt(tool):
        with closing(connect(board)) as db:
            claim = kanban_db.claim_task(db, card, expect_assignee='brain')
            assert claim is not None
        with patch.dict(os.environ, {'HERMES_PROFILE_NAME': 'brain', 'HERMES_KANBAN_TASK': card,
                                     'HERMES_KANBAN_RUN_ID': str(claim.current_run_id),
                                     'HERMES_KANBAN_CLAIM_LOCK': claim.claim_lock}):
            asked = resolve_pre_tool_block(tool, {'summary': 'done'})
            parked = resolve_pre_tool_block(tool, {'summary': 'done'})
        assert 'index 0' in (asked or '') and 'geparkt' in (parked or ''), (asked, parked)
        with closing(connect(board)) as db:
            return kanban_db.get_task(db, card)

    task = attempt('kanban_complete')
    assert task.status == 'scheduled' and task.scheduled_until and task.claim_lock is None, task
    with closing(connect(board)) as db:
        kanban_db.recompute_ready(db)
        assert kanban_db.get_task(db, card).status == 'scheduled', 'The park must hold until its deadline'
        with kanban_db.write_txn(db):
            db.execute('UPDATE tasks SET scheduled_until=1 WHERE id=?', (card,))
        kanban_db.recompute_ready(db)
        assert kanban_db.get_task(db, card).status == 'ready', 'The board timer must start the next attempt'
    digest, = package_of(card).digests
    delivery.Ledger(home).confirm(task.idempotency_key, digest, 1, '1', seen=False)
    with closing(connect(board)) as db:
        claim = kanban_db.claim_task(db, card, expect_assignee='brain')
    with patch.dict(os.environ, {'HERMES_PROFILE_NAME': 'brain', 'HERMES_KANBAN_TASK': card,
                                 'HERMES_KANBAN_RUN_ID': str(claim.current_run_id),
                                 'HERMES_KANBAN_CLAIM_LOCK': claim.claim_lock}):
        assert resolve_pre_tool_block('kanban_complete', {'summary': 'done'}) is None
    print(f'Native board: {card} parked while unconfirmed, woken by its timer, closable once confirmed')


def verify_no_publish_call(board):
    """The worker of a real loss: it reads the card, leaves a draft in a comment and completes, and never publishes.

    Through Hermes' own tool dispatcher. Without the gate this closes the card, which must still count as undelivered.
    """
    from hermes_cli import kanban_db, plugins
    from hermes_cli.kanban_db_connect import connect
    from tools.calls import handle_function_call
    from tools.registry import discover_builtin_tools

    from central_brain import brain_publication, watch

    discover_builtin_tools()
    plugins.PluginContext(plugins.PluginManifest(name='fixture', key='fixture'), plugins.get_plugin_manager()).register_tool(
        brain_publication.TOOL, 'fixture', brain_publication.SCHEMA, brain_publication.handle)
    findings = [('relayed', f'The hand-off number {number} waits for its page.') for number in range(3)]

    def run(card, *calls):
        with closing(connect(board)) as db:
            claim = kanban_db.claim_task(db, card, expect_assignee='brain')
        with patch.dict(os.environ, {'HERMES_PROFILE_NAME': 'brain', 'HERMES_KANBAN_TASK': card, 'HERMES_KANBAN_BOARD': '',
                                     'HERMES_KANBAN_RUN_ID': str(claim.current_run_id),
                                     'HERMES_KANBAN_CLAIM_LOCK': claim.claim_lock}):
            assert json.loads(handle_function_call('kanban_show', {}))['task']['id'] == card
            assert json.loads(handle_function_call('kanban_comment', {'task_id': card, 'body': 'Draft, not published.'}))['ok']
            replies = [handle_function_call(tool, args) for tool, args in calls]
        with closing(connect(board)) as db:
            return card, replies, kanban_db.get_task(db, card).status

    done = ('kanban_complete', {'summary': 'Draft stored.', 'metadata': {}})
    with patch.object(plugins, '_dispatch_pre_tool_call_hooks', return_value=(None, None)):
        early, replies, status = run(hand_over(board, '6', *findings), done)
    assert json.loads(replies[0]).get('ok') and status == 'done', (replies, status)
    assert len(waiting(early)) == 3, waiting(early)

    assert f'- {watch.EXPLAIN[watch.CARD_CLOSED]}: {early}' in watch.check(), watch.check()
    with closing(connect(board)) as db:
        hold = kanban_db.create_task(db, title='Hold', assignee='default')
        kanban_db.link_tasks(db, hold, early)
    assert watch.resend() == ([early], [])
    assert watch.check() == '', 'It is on its way again'
    with closing(connect(board)) as db:
        kanban_db.recompute_ready(db)
        assert kanban_db.get_task(db, early).status == 'todo', 'An unfinished parent still holds it'
        assert kanban_db.complete_task(db, hold, summary='fixture')
        kanban_db.recompute_ready(db)
        claim = kanban_db.claim_task(db, early, expect_assignee='brain')
        assert claim is not None and claim.completed_at is None, 'The closed card must be sendable again'
        assert kanban_db.block_task(db, early, reason='fixture', expected_run_id=claim.current_run_id)

    card, replies, status = run(hand_over(board, '7', *findings), done, done)
    assert 'index 0, index 1, index 2' in replies[0] and 'geparkt' in replies[1] and status == 'scheduled', (replies, status)
    assert [state['failure'] for state in waiting(card)] == ['not_attempted'] * 3, waiting(card)
    blocked = ('kanban_block', {'reason': 'No read tools.', 'kind': 'needs_input'})
    _, replies, status = run(hand_over(board, '8', *findings), blocked, blocked)
    assert 'index 0' in replies[0] and 'geparkt' in replies[1] and status == 'scheduled', (replies, status)
    print(f'Native tools: {card} without any publish call is parked with 3 waiting findings; {early}, closed without the gate, '
          f'still counts as undelivered, is listed at once and starts again by hand')

    changed = hand_over(board, '5', *findings)
    original = package_of(changed).body
    with closing(connect(board)) as db, kanban_db.write_txn(db):
        db.execute('UPDATE tasks SET body=? WHERE id=?', (auto_observe._CARD_INSTRUCTION + json.dumps(
            {'version': 1, 'findings': findings[1:], 'destination': 'fixture'}, separators=(',', ':')), changed))
    publish = (brain_publication.TOOL, {'index': 0, 'node': 'Operations'})
    _, replies, status = run(changed, publish, done)
    assert json.loads(replies[0])['reason'] == 'card_changed' and 'geparkt' in replies[1] and status == 'scheduled', (replies, status)
    assert len(waiting(changed)) == 3 and f'- {watch.EXPLAIN[watch.CARD_CHANGED]}: {changed}' in watch.check(), watch.check()
    assert changed in watch.resend()[0]
    with closing(connect(board)) as db:
        assert kanban_db.get_task(db, changed).body == original, 'The outbox has the original'
        assert kanban_db.block_task(db, changed, reason='fixture')
    print(f'Native tools: {changed}, from which a finding was taken off, cannot be sent or completed, and is restored by hand')

    old = auto_observe.create_card(auto_observe.KEY_PREFIX + '4' * 64, original, board=board)
    _, replies, status = run(old, publish, done, blocked)
    assert json.loads(replies[0])['reason'] == 'old_handoff' and 'Nachholen' in replies[1] and status == 'blocked', (replies, status)
    assert not waiting(old) and old not in watch.resend()[0] and watch.check().endswith('Altbestand: 1 Karte(n) fehlen in der Liste'), watch.check()
    print(f'Native tools: {old} without a package in an outbox is neither sent nor completed, and can only be blocked')

    decline = [(brain_publication.TOOL, {'index': index, 'decline': 'not_durable'}) for index in range(3)]
    refusing, replies, status = run(hand_over(board, '9', *findings), *decline, done, blocked)
    assert [json.loads(reply)['result'] for reply in replies[:3]] == ['declined'] * 3, replies
    assert 'kanban_block' in replies[3] and json.loads(replies[4]).get('ok') and status == 'blocked', (replies, status)
    print(f'Native tools: {refusing} with declined findings cannot complete and stays blocked for a person')


def verify_reminder(home, board):
    """Silent while retries go on, the same list with every check after the deadline, silent again after the last save."""
    from hermes_cli.kanban_db_connect import connect

    from central_brain import delivery, old_handoffs, watch

    old_handoffs.save(delivery.old_list(), [])
    cards = [hand_over(board, mark, ('measured', text))
             for mark, text in zip('12', ('The first stuck package waits.', 'The second stuck package waits as well.'))]

    def everything():
        with closing(connect(board)) as db:
            return [tuple(row) for table in ('tasks', 'task_events', 'kanban_notify_subs') for row in db.execute(f'SELECT * FROM {table}')]

    book, now, before = delivery.Ledger(home), time.time, everything()
    for package in delivery.packages().values():
        for digest in package.waiting:
            book.fail(package.key, digest, book.begin(package.key, digest), 'incomplete_search')
            assert book.begin(package.key, digest) is None, 'One attempt per date'
    assert watch.check() == '', 'Waiting for the next attempt is not overdue'
    with patch.object(time, 'time', lambda: now() + watch.LONGEST_WAIT + 60):
        first = watch.check()
        assert all(card in first for card in cards) and watch.EXPLAIN['incomplete_search'] in first, first
        assert watch.check() == first, 'It comes back until it is solved'
    assert everything() == before, 'A check changes nothing on the board'
    for package in delivery.packages().values():
        for digest in package.waiting:
            book.confirm(package.key, digest, 1, '1', seen=False)
    with patch.object(time, 'time', lambda: now() + watch.LONGEST_WAIT + 60):
        assert (waiting(), watch.check()) == ({}, '')
    print(f'Native board: {", ".join(cards)} listed by every check after the deadline, nothing listed after the save, board untouched')


def main():
    # Fail closed rather than reading or writing the live board.
    with TemporaryDirectory(prefix='cb-kanban-probe-') as directory:
        home = Path(directory)
        for key in tuple(os.environ):
            if key.startswith(('HERMES_KANBAN_', 'HERMES_GATEWAY_', 'HERMES_DELEGATED_')):
                del os.environ[key]
        os.environ.update(HERMES_HOME=directory, HERMES_REAL_HOME=directory)
        from agent.memory_manager import MemoryManager
        from agent.memory_provider import MemoryProvider
        from hermes_cli import kanban_db
        from hermes_cli.kanban_db_connect import connect
        from hermes_cli.profiles import get_profile_dir

        brain = get_profile_dir('brain')
        assert brain.resolve().is_relative_to(home.resolve()), brain
        brain.mkdir(parents=True)
        board = home / 'kanban.db'
        ids = []
        outbox = auto_observe.Outbox(home)
        private = 'Velvet Umbrella'
        finding = 'Repeated verification gave the same result.'

        class Probe(MemoryProvider):
            name = 'fixture-central-brain'

            def is_available(self):
                return True

            def initialize(self, session_id, **kwargs):
                pass

            def get_tool_schemas(self):
                return []

            def on_pre_compress(self, messages):
                outbox.flush('fixture', self.create, board)
                return ''

            def create(self, key, body):
                ids.append(auto_observe.create_card(key, body))
                if len(ids) == 1:
                    raise OSError('synthetic loss before acknowledgement')

        manager = MemoryManager()
        manager.add_provider(Probe())
        os.environ['HERMES_KANBAN_DB'] = str(board)
        reason, findings = auto_observe.admit(
            f'What did the repeated repository test establish? Unmarked codename {private}.',
            f'Unmarked answer mentions {private}.\n\n[obs]\nmeasured: {finding}\n[/obs]')
        assert reason is None and outbox.enqueue('fixture', 'session', findings)
        assert manager.on_pre_compress([]) == ''
        assert manager.on_pre_compress([]) == ''
        assert manager.on_pre_compress([]) == ''
        assert len(ids) == 2 and ids[0] == ids[1], ids
        with closing(connect(board)) as db:
            task = kanban_db.get_task(db, ids[0])
            assert task is not None
            assert (task.assignee, task.status, task.model_override, task.provider_override) == ('brain', 'ready', None, None)
            assert task.body and finding in task.body and private not in task.body
            assert db.execute('select count(*) from tasks').fetchone()[0] == 1
        assert private.encode() not in outbox.path.read_bytes()
        assert list(waiting()) == ids[:1], 'Waits from the hand-over on'
        print(f'Native MemoryManager callback: {ids[0]}, brain, ready, no overrides, '
              'one row after external-commit retry; raw text absent')
        os.environ['HERMES_PROFILE_NAME'] = 'brain'  # From here on this home is the brain profile's own.
        verify_parking(home, board)
        verify_reminder(home, board)
        verify_no_publish_call(board)
        verify_boundary_lease()


if __name__ == '__main__':
    main()
