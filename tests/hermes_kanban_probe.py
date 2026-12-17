"""Verify native in-process Kanban from the Hermes memory hook dispatcher."""
import os
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


def main():
    # Fail closed rather than reading or writing the live board.
    with TemporaryDirectory(prefix='cb-kanban-probe-') as directory:
        home = Path(directory)
        for key in tuple(os.environ):
            if key.startswith(('HERMES_KANBAN_', 'HERMES_GATEWAY_')):
                del os.environ[key]
        os.environ.update(HERMES_HOME=directory, HERMES_REAL_HOME=directory)
        from agent.memory_manager import MemoryManager
        from agent.memory_provider import MemoryProvider
        from hermes_cli import kanban_db
        from hermes_cli.kanban_db_connect import connect

        board = home / 'fixture.db'
        ids = []

        class Probe(MemoryProvider):
            name = 'fixture-central-brain'

            def is_available(self):
                return True

            def initialize(self, session_id, **kwargs):
                pass

            def get_tool_schemas(self):
                return []

            def on_pre_compress(self, messages):
                with closing(connect(board)) as db, kanban_db.write_txn(db):
                    ids.append(kanban_db.create_task(db, title='Synthetic provider probe',
                                                    assignee='brain', workspace_kind='scratch',
                                                    idempotency_key='fixture:provider-probe'))
                return ''

        manager = MemoryManager()
        manager.add_provider(Probe())
        assert manager.on_pre_compress([]) == ''
        assert manager.on_pre_compress([]) == ''
        assert len(ids) == 2 and ids[0] == ids[1], ids
        with closing(connect(board)) as db:
            task = kanban_db.get_task(db, ids[0])
            assert task is not None
            assert (task.assignee, task.status, task.model_override, task.provider_override) == ('brain', 'ready', None, None)
            assert db.execute('select count(*) from tasks').fetchone()[0] == 1
        print(f'Native MemoryManager callback: {ids[0]}, brain, ready, no override, two calls, one row')


if __name__ == '__main__':
    main()
