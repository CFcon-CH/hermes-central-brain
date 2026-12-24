"""Run scripts/central-brain-check.py as a native cron job without a model, in a disposable home without any connected chat."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from central_brain import auto_observe, old_handoffs, watch  # noqa: E402

SCRIPT = 'central-brain-check.py'


def main():
    with TemporaryDirectory(prefix='cb-reminder-probe-') as directory:
        home = Path(directory).resolve() / '.hermes'
        shutil.copytree(ROOT, home / 'plugins' / 'central-brain',
                        ignore=shutil.ignore_patterns('tests', 'docs', '.*', '__pycache__', 'coverage.xml'))
        (home / 'scripts').mkdir()
        shutil.copy(ROOT / 'scripts' / SCRIPT, home / 'scripts')
        (home / 'config.yaml').write_text('memory:\n  provider: central-brain\nplugins:\n  enabled: [central-brain]\n', encoding='utf-8')
        env = {key: value for key, value in os.environ.items() if not key.startswith('HERMES_') or key == 'HERMES_DISABLE_LAZY_INSTALLS'}
        env.update(dict.fromkeys(('HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA'), directory), HERMES_HOME=str(home))

        def cron(*args):
            done = subprocess.run([sys.executable, '-m', 'hermes_cli.main', 'cron', *args], env=env, cwd=directory,
                                  capture_output=True, text=True, encoding='utf-8', timeout=120, check=False)
            jobs = json.loads((home / 'cron' / 'jobs.json').read_text(encoding='utf-8'))['jobs']
            assert len(jobs) == 1, (done.stdout, done.stderr)
            return jobs[0]

        def run():
            result = cron('run', job)
            newest = max((home / 'cron' / 'output' / job).iterdir(), key=lambda path: path.stat().st_mtime_ns)
            return result, newest.read_text(encoding='utf-8')

        job = cron('create', '0 0,6,12,18 * * *', '--name', 'central-brain', '--no-agent', '--script', SCRIPT,
                   '--deliver', 'telegram:4711')['id']
        subprocess.run([sys.executable, '-m', 'hermes_cli.main', 'kanban', 'init'], env=env, cwd=directory, capture_output=True, timeout=120, check=True)
        old_list = home / 'profiles' / 'brain' / old_handoffs.NAME
        old_list.parent.mkdir(parents=True)
        old_handoffs.save(old_list, [])
        result, output = run()
        assert (result['last_status'], result['last_delivery_error']) == ('ok', None) and 'silent' in output, (result, output)

        outbox, now = auto_observe.Outbox(home), time.time()
        with patch.object(time, 'time', lambda: now - watch.LONGEST_WAIT - 60):
            assert outbox.enqueue('fixture', 'session', [('measured', 'The fixture export finishes in time.')], 'fixture')
        result, output = run()
        assert result['last_error'] is None and result['last_status'] == 'delivery_failed' and result['last_delivery_error'], result
        assert watch.EXPLAIN[watch.NO_CARD] in output and 'fixture export' not in output and 'Altbestand' not in output, output

        old_list.unlink()
        _, output = run()
        assert 'Altbestand: Liste fehlt' in output, output

        outbox.path.write_bytes(b'This is no database. ' * 100)
        result, output = run()
        assert result['last_status'] == 'error' and 'gescheitert' in result['last_error'], result
        print('Native cron job without a model: silent, then a list whose failed delivery is shown, then a failed check that is shown')


if __name__ == '__main__':
    main()
