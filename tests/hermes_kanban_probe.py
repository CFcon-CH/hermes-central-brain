"""Verify native in-process Kanban from the Hermes memory hook dispatcher."""
import os
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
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
    delivery.Ledger(home).confirm(card, digest, '1', seen=False)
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

    def packages():
        with closing(connect(board)) as db:
            book = delivery.Ledger(home)
            return {package.card: package for package in watch._packages(db, kanban_db, book.cards(), book.started_at())}

    done = ('kanban_complete', {'summary': 'Draft stored.', 'metadata': {}})
    with patch.object(plugins, '_dispatch_pre_tool_call_hooks', return_value=(None, None)):
        early, replies, status = run('6', done)
    assert json.loads(replies[0]).get('ok') and status == 'done', (replies, status)
    assert (packages()[early].status, packages()[early].waiting) == ('done', 3), packages()

    def reissued():
        with closing(connect(board)) as db:
            body = kanban_db.get_task(db, early).body
            return [tuple(row) for row in db.execute('SELECT id, status FROM tasks WHERE body=? AND id != ?', (body, early))]

    with closing(connect(board)) as db:
        digest = delivery.package_digests(kanban_db.get_task(db, early))[0]
    delivery.Ledger(home).commit_to(early, digest, None)  # As if the worker had died during this write.
    inherit = delivery.Ledger.inherit

    def dies(book, *cards):
        seen.append(reissued())
        inherit(book, *cards)
        raise KeyboardInterrupt

    seen = []
    with patch.dict(os.environ, {'HERMES_PROFILE_NAME': 'brain'}):
        with patch.object(delivery.Ledger, 'inherit', dies):
            try:
                watch.review()
            except KeyboardInterrupt:
                seen.append(reissued())
        assert seen == [[], []] and packages()[early].waiting == 3, 'The new card must not be visible before its state is stored'
        watch.review()
        watch.review()
    again = reissued()
    assert [status for _, status in again] == ['ready'], again
    states = delivery.Ledger(home).cards()[again[0][0]]
    assert {key: row['state'] for key, row in states.items()} == {digest: 'sending'}, states

    card, replies, status = run('7', done, done)
    assert 'index 0, index 1, index 2' in replies[0] and 'geparkt' in replies[1] and status == 'scheduled', (replies, status)
    assert (packages()[card].waiting, packages()[card].failure) == (3, 'not_attempted'), packages()
    blocked = ('kanban_block', {'reason': 'No read tools.', 'kind': 'needs_input'})
    _, replies, status = run('8', blocked, blocked)
    assert 'index 0' in replies[0] and 'geparkt' in replies[1] and status == 'scheduled', (replies, status)
    print(f'Native tools: {card} without any publish call is parked with 3 waiting findings; {early}, closed without the gate, '
          f'still counts as undelivered and is issued once more as {again[0][0]}')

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

    with patch.dict(os.environ, {'HERMES_PROFILE_NAME': 'brain'}):
        for run in range(1, 6):
            for card, digest in zip(cards, digests):
                delivery.Ledger(home).fail(card, digest, 'incomplete_search', str(run))
                watch.review()
            incidents, events = claimed()
            with closing(connect(board)) as db:
                assert all(row['chat_id'] == '4711' for card in incidents for row in list_notify_subs(db, card))
            assert len(events) == len(incidents) == int(run >= watch.REPORT_AFTER), (run, incidents, events)
        assert events[0].kind == 'blocked' and events[0].payload['kind'] == 'needs_input', events
        # The card of the first check waits as well, so the message counts three.
        assert events[0].payload['reason'] == watch.message('incomplete_search', 3), events
        for digest, card in zip(digests, cards):
            delivery.Ledger(home).confirm(card, digest, '1', seen=False)
            with closing(connect(board)) as db:
                assert kanban_db.complete_task(db, card, summary='fixture')
        with closing(connect(board)) as db, kanban_db.write_txn(db):
            db.execute('UPDATE tasks SET created_at=created_at - ? WHERE id=?', (watch.GRACE + 1, incidents[0]))
        watch.review()
        with closing(connect(board)) as db:
            assert kanban_db.get_task(db, incidents[0]).status == 'done' and not list_notify_subs(db, incidents[0])
    print(f'Native board: ten failed attempts on two cards, one message on {incidents[0]}, closed silently after recovery')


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
        print(f'Native MemoryManager callback: {ids[0]}, brain, ready, no overrides, '
              'one row after external-commit retry; raw text absent')
        verify_parking(home, board)
        verify_incident(home, board)
        verify_no_publish_call(home, board)
        verify_boundary_lease()


if __name__ == '__main__':
    main()
