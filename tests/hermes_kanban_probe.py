"""Verify native in-process Kanban from the Hermes memory hook dispatcher."""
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
    with patch.object(leases, 'runtime_key', return_value='fixture'), \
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


def verify_parking(home, board):
    """The real board, the real pre_tool_call dispatcher and the real timer keep an unconfirmed card open."""
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.plugins import PluginContext, PluginManifest, get_plugin_manager, resolve_pre_tool_block

    from central_brain import delivery

    PluginContext(PluginManifest(name='fixture', key='fixture'), get_plugin_manager()).register_hook('pre_tool_call', delivery.gate)
    payload = '{"version":1,"findings":[["measured","The native timer wakes a parked package."]],"destination":"fixture"}'
    card = auto_observe.create_card(auto_observe.KEY_PREFIX + 'e' * 64, auto_observe._CARD_INSTRUCTION + payload, board=board)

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
    digest, = delivery.package_digests(task)
    delivery.Ledger(home).confirm(card, digest, None, '1', seen=False)
    with closing(connect(board)) as db:
        claim = kanban_db.claim_task(db, card, expect_assignee='brain')
    with patch.dict(os.environ, {'HERMES_PROFILE_NAME': 'brain', 'HERMES_KANBAN_TASK': card,
                                 'HERMES_KANBAN_RUN_ID': str(claim.current_run_id),
                                 'HERMES_KANBAN_CLAIM_LOCK': claim.claim_lock}):
        assert resolve_pre_tool_block('kanban_complete', {'summary': 'done'}) is None
    print(f'Native board: {card} parked while unconfirmed, woken by its timer, closable once confirmed')


def verify_no_publish_call(home, board):
    """The worker of a real loss: it reads the card, leaves a draft in a comment and completes, and never publishes.

    Through Hermes' own tool dispatcher. Without the gate this closes the card, which must still count as undelivered.
    """
    import json

    from hermes_cli import kanban_db, plugins
    from hermes_cli.kanban_db_connect import connect
    from tools.calls import handle_function_call
    from tools.registry import discover_builtin_tools

    from central_brain import brain_publication, delivery, watch

    discover_builtin_tools()
    plugins.PluginContext(plugins.PluginManifest(name='fixture', key='fixture'), plugins.get_plugin_manager()).register_tool(
        brain_publication.TOOL, 'fixture', brain_publication.SCHEMA, brain_publication.handle)
    findings = [['relayed', f'The hand-off number {number} waits for its page.'] for number in range(3)]

    def run(mark, *calls):
        payload = json.dumps({'version': 1, 'findings': findings, 'destination': 'fixture-' + mark}, separators=(',', ':'))
        card = auto_observe.create_card(auto_observe.KEY_PREFIX + mark * 64, auto_observe._CARD_INSTRUCTION + payload, board=board)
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

    def waiting(card):
        return [row for row in delivery.Ledger(home).waiting() if row['card'] == card]

    done = ('kanban_complete', {'summary': 'Draft stored.', 'metadata': {}})
    with patch.object(plugins, '_dispatch_pre_tool_call_hooks', return_value=(None, None)):
        early, replies, status = run('6', done)
    assert json.loads(replies[0]).get('ok') and status == 'done', (replies, status)
    assert len(waiting(early)) == 3, waiting(early)

    with patch.dict(os.environ, {'HERMES_PROFILE_NAME': 'brain'}):
        watch.review()
        with closing(connect(board)) as db:
            incident = watch._incident_card(db, waiting(early)[0]['incident'])
            assert incident['status'] == 'blocked' and f'- {early}: ' in incident['body'], tuple(incident)
            # Closed by a person although something waits, once also after an unblock: it comes back and nobody starts it.
            for unblock in (False, True):
                if unblock:
                    assert kanban_db.unblock_task(db, incident['id'])
                assert kanban_db.complete_task(db, incident['id'], summary='fixture')
                watch.review()
                kanban_db.recompute_ready(db)
                again = kanban_db.get_task(db, incident['id'])
                assert (again.status, again.completed_at) == ('blocked', None), again
        sent, gone = watch.resend()
    assert early in sent and gone == [], (sent, gone)
    with closing(connect(board)) as db:
        kanban_db.recompute_ready(db)
        claim = kanban_db.claim_task(db, early, expect_assignee='brain')
        assert claim is not None and claim.completed_at is None, 'The closed card must be sendable again'
        assert kanban_db.block_task(db, early, reason='fixture', expected_run_id=claim.current_run_id)

    card, replies, status = run('7', done, done)
    assert 'index 0, index 1, index 2' in replies[0] and 'geparkt' in replies[1] and status == 'scheduled', (replies, status)
    assert [row['failure'] for row in waiting(card)] == ['not_attempted'] * 3, waiting(card)
    blocked = ('kanban_block', {'reason': 'No read tools.', 'kind': 'needs_input'})
    _, replies, status = run('8', blocked, blocked)
    assert 'index 0' in replies[0] and 'geparkt' in replies[1] and status == 'scheduled', (replies, status)
    print(f'Native tools: {card} without any publish call is parked with 3 waiting findings; {early}, closed without the gate, '
          f'still counts as undelivered, is reported on {incident["id"]} and starts again by hand')

    decline = [(brain_publication.TOOL, {'index': index, 'decline': 'not_durable'}) for index in range(3)]
    refusing, replies, status = run('9', *decline, done, blocked)
    assert [json.loads(reply)['result'] for reply in replies[:3]] == ['declined'] * 3, replies
    assert 'kanban_block' in replies[3] and json.loads(replies[4]).get('ok') and status == 'blocked', (replies, status)
    print(f'Native tools: {refusing} with declined findings cannot complete and stays blocked for a person')


def verify_incident(home, board):
    """What the native notifier would claim: one owner question per disruption, nothing for retries or recovery."""
    from hermes_cli import kanban_db
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.kanban_db_notify import add_notify_sub, list_notify_subs, unseen_events_for_sub

    from central_brain import delivery, watch

    chat, stranger = {'platform': 'telegram', 'chat_id': '4711'}, {'platform': 'telegram', 'chat_id': 'somebody-else'}
    (home / 'config.yaml').write_text('memory:\n  central_brain_incident_chat:\n    platform: telegram\n    chat_id: 4711\n', encoding='utf-8')
    payload = '{"version":1,"findings":[["measured","%s"]],"destination":"fixture"}'
    texts = ('The first stuck package shares one message.', 'The second stuck package stays silent.')
    with closing(connect(board)) as db:
        ordinary = kanban_db.create_task(db, title='Ordinary', assignee='default')
        add_notify_sub(db, task_id=ordinary, notifier_profile='default', delivery_mode='notify+wake', **stranger)
    cards = [auto_observe.create_card(auto_observe.KEY_PREFIX + mark * 64, auto_observe._CARD_INSTRUCTION + payload % text,
                                      board=board) for mark, text in zip('12', texts)]
    digests = [delivery.finding_digest('fixture', text) for text in texts]

    def claimed():
        with closing(connect(board)) as db:
            incidents = [row[0] for row in db.execute('SELECT id FROM tasks WHERE idempotency_key LIKE ?', (watch.KEY_PREFIX + '%',))]
            return incidents, [event for card in incidents for event in unseen_events_for_sub(
                db, task_id=card, kinds=('completed', 'blocked', 'status', 'unblocked', 'archived'), **chat)[1]]

    book, now = delivery.Ledger(home), time.time
    with patch.dict(os.environ, {'HERMES_PROFILE_NAME': 'brain'}):
        for run in range(5):
            for card, digest in zip(cards, digests):
                book.fail(book.begin(card, digest, str(run)), 'incomplete_search')
                watch.review()
            assert claimed() == ([], []), 'Waiting for the next attempt is no disruption'
        with patch.object(time, 'time', lambda: now() + watch.LONGEST_WAIT + 60):
            for _ in range(3):
                watch.review()
        incidents, events = claimed()
        with closing(connect(board)) as db:
            assert [row['chat_id'] for card in incidents for row in list_notify_subs(db, card)] == ['4711'], incidents
            body = kanban_db.get_task(db, incidents[0]).body
        assert len(events) == len(incidents) == 1 and all(f'- {card}: ' in body for card in cards), (incidents, events, body)
        assert events[0].kind == 'blocked' and events[0].payload['kind'] == 'needs_input', events
        # The card of the first check waits as well, so the message counts three.
        incident = book.waiting()[0]['incident']
        assert events[0].payload['reason'] == watch.message(incident, dict.fromkeys('123', 'incomplete_search')), events
        # A person has blocked the card with a reason of their own before the message was possible: it is still sent, once.
        with closing(connect(board)) as db, kanban_db.write_txn(db):
            db.execute('DELETE FROM task_events WHERE task_id=?', (incidents[0],))
        book._write('UPDATE incidents SET reported=NULL', ())
        with patch.object(time, 'time', lambda: now() + watch.LONGEST_WAIT + 60):
            for _ in range(2):
                watch.review()
        assert [event.payload['reason'] for event in claimed()[1]] == [watch.message(incident, dict.fromkeys('123', 'incomplete_search'))]
        for row in book.waiting():
            book.confirm(row['card'], row['digest'], None, '1', seen=False)
        watch.review()
        with closing(connect(board)) as db:
            assert kanban_db.get_task(db, incidents[0]).status == 'done' and not list_notify_subs(db, incidents[0])
    print(f'Native board: ten failed attempts on two cards, one message on {incidents[0]} after the deadline, closed silently after recovery')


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

        from central_brain import delivery

        brain = get_profile_dir('brain')
        assert brain.resolve().is_relative_to(home.resolve()), brain
        brain.mkdir(parents=True)
        board = home / 'fixture.db'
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
                outbox.flush('fixture', self.create)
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
        assert [row['card'] for row in delivery.Ledger(brain).waiting()] == ids[:1], 'Waits from the hand-over on'
        print(f'Native MemoryManager callback: {ids[0]}, brain, ready, no overrides, '
              'one row after external-commit retry; raw text absent')
        os.environ['HERMES_PROFILE_NAME'] = 'brain'  # From here on this home is the brain profile's own.
        verify_parking(home, board)
        verify_incident(home, board)
        verify_no_publish_call(home, board)
        verify_boundary_lease()


if __name__ == '__main__':
    main()
