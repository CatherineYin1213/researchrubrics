"""Offline concurrency/restart/deadline/progress tests for the authoritative guard."""
import concurrent.futures
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from research_guard import GuardServer, PROGRESS_PHASE_SCRIPT, save


def check_progress_phase_script():
    cases = [
        ('missing', None, ''),
        ('empty', '', ''),
        ('missing comma', '{"phase":"research","uncertainties":["first" "second"]}', ''),
        ('non-object', '[{"phase":"complete"}]', ''),
        ('non-string phase', '{"phase":["complete"]}', ''),
        ('null phase', '{"phase":null}', ''),
        ('invalid UTF-8', b'\xff', ''),
        ('research', '{"phase":"research"}', 'research'),
        ('synthesis', '{"phase":"synthesis"}', 'synthesis'),
        ('complete', '{"phase":"complete"}', 'complete'),
    ]
    with tempfile.TemporaryDirectory() as folder:
        progress = Path(folder) / 'research-state.json'
        for name, content, expected in cases:
            if content is None:
                progress.unlink(missing_ok=True)
            elif isinstance(content, bytes):
                progress.write_bytes(content)
            else:
                progress.write_text(content)
            result = subprocess.run(
                [sys.executable, '-I', '-c', PROGRESS_PHASE_SCRIPT, str(progress)],
                check=True, capture_output=True, text=True, timeout=10,
            )
            assert result.stdout.strip() == expected, name


def main():
    check_progress_phase_script()
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        (root / 'registry').mkdir()
        path = root / 'registry/test.json'
        baseline = {'started_epoch': time.time(), 'max_seconds': 100, 'max_requests': 3,
                    'admitted': 0, 'closed_reason': None, 'container': 'fixture'}
        save(path, baseline)
        with patch('research_guard.docker', return_value='research'):
            with GuardServer(('127.0.0.1', 0), root, 'worker') as server:
                with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
                    outcomes = list(pool.map(lambda _: server.reserve('test', 'fetch')[0], range(20)))
                assert sum(outcomes) == 3
                assert server.reserve('test', 'status')[1]['admitted'] == 3
            with GuardServer(('127.0.0.1', 0), root, 'worker') as restarted:
                assert not restarted.reserve('test', 'fetch')[0]
                save(path, {**baseline, 'started_epoch': time.time()-200})
                assert not restarted.reserve('test', 'fetch')[0]
                assert json.loads(path.read_text())['closed_reason'] == 'deadline'
                save(path, baseline)
                assert restarted.reserve('test', 'finish')[0]
                assert not restarted.reserve('test', 'fetch')[0]
                try:
                    restarted.reserve('unregistered', 'fetch')
                except PermissionError:
                    pass
                else:
                    raise AssertionError('Unregistered trial admitted')
        save(path, baseline)
        with GuardServer(('127.0.0.1', 0), root, 'worker') as server:
            with patch('research_guard.docker', return_value='complete'):
                assert not server.reserve('test', 'fetch')[0]
            with patch('research_guard.docker', return_value='research'):
                assert not server.reserve('test', 'fetch')[0], 'Phase reset reopened research'
            save(path, baseline)
            with patch('research_guard.docker', return_value='synthesis'):
                assert not server.reserve('test', 'fetch')[0]
            save(path, baseline)
            with patch('research_guard.docker', return_value=''):
                assert server.reserve('test', 'fetch')[0], 'Unknown phase closed research'
                assert json.loads(path.read_text())['closed_reason'] is None
            save(path, baseline)
            with patch('research_guard.docker',
                       side_effect=subprocess.CalledProcessError(1, 'docker exec')):
                try:
                    server.reserve('test', 'status')
                except subprocess.CalledProcessError:
                    pass
                else:
                    raise AssertionError('Docker failure did not fail closed')
    print('PASS: budget/restart/deadline, irreversible finish/phase, malformed progress, fail-closed Docker')


if __name__ == '__main__':
    main()
