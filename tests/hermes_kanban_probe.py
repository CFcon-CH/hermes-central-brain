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
            first = resolve_pre_tool_block(tool, {'summary': 'done'})
            second = resolve_pre_tool_block(tool, {'summary': 'done'})
        assert 'index 0' in (first or '') or first == second or 'geparkt' in (first or ''), first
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
    delivery.Ledger(home).settle(digest, 'confirmed', page_id='1')
    with closing(connect(board)) as db:
        claim = kanban_db.claim_task(db, card, expect_assignee='brain')
    with patch.dict(os.environ, {'HERMES_PROFILE_NAME': 'brain', 'HERMES_KANBAN_TASK': card,
                                 'HERMES_KANBAN_RUN_ID': str(claim.current_run_id),
                                 'HERMES_KANBAN_CLAIM_LOCK': claim.claim_lock}):
        assert resolve_pre_tool_block('kanban_complete', {'summary': 'done'}) is None
    print(f'Native board: {card} parked while unconfirmed, woken by its timer, closable once confirmed')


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
        verify_boundary_lease()


if __name__ == '__main__':
    main()
