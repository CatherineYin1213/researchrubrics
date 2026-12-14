"""Real Docker egress/cutoff checks using local HTTP fixtures, no model calls."""
import argparse
import concurrent.futures
import json
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from research_guard import GuardServer, docker, export_guard, install_guard, save


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        with self.server.hit_lock:
            self.server.hits += 1
        body = b'<html><title>Fixture article</title><body>Verified local research content.</body></html>'
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main(args):
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=True)
    fixture = ThreadingHTTPServer(('0.0.0.0', 8774), Fixture)
    fixture.hits, fixture.hit_lock = 0, threading.Lock()
    relay = ThreadingHTTPServer(('0.0.0.0', 8773), Fixture)
    relay.hits, relay.hit_lock = 0, threading.Lock()
    guard = GuardServer(('0.0.0.0', 8772), root, args.worker)
    for server in (fixture, relay, guard):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    results = []
    try:
        for side in ('original', 'harbor'):
            container = 'draco-guard-test-' + uuid.uuid4().hex[:10]
            docker('run', '-d', '--name', container, args.image, 'sleep', 'infinity')
            try:
                key = install_guard(container, root, 'http://host.docker.internal:8772',
                                    'http://host.docker.internal:8773', max_requests=2)

                def run(*command, container=container):
                    return subprocess.run(['docker', 'exec', container, *command],
                                          check=False, capture_output=True, text=True, timeout=60)

                direct_curl = run('curl', '--noproxy', '*', '--connect-timeout', '2',
                                  'http://host.docker.internal:8774/')
                direct_python = run('python', '-c', 'import urllib.request;urllib.request.urlopen("http://host.docker.internal:8774/",timeout=2)')
                raw_ip = run('curl', '--noproxy', '*', '--connect-timeout', '2', 'http://1.1.1.1/')
                ipv6 = run('curl', '--noproxy', '*', '--connect-timeout', '2', 'http://[2606:4700:4700::1111]/')
                net_admin = run('iptables', '-F', 'OUTPUT')
                assert all(r.returncode != 0 for r in (direct_curl, direct_python, raw_ip, ipv6, net_admin))
                assert run('curl', '--noproxy', '*', '--connect-timeout', '2', 'http://host.docker.internal:8773/').returncode == 0
                start_hits = fixture.hits
                with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                    responses = list(pool.map(lambda _: run('web', 'fetch', 'http://host.docker.internal:8774/article'), range(6)))
                assert sum(r.returncode == 0 for r in responses) == 2
                assert fixture.hits - start_hits == 2, 'Blocked requests reached the source'
                state = json.loads((root / 'registry' / f'{key}.json').read_text())
                assert state['admitted'] == 2 and state['closed_reason'] == 'request_budget'
                # Editing the model's own count cannot reset the host budget.
                run('python', '-c', 'import json;open("/app/research-state.json","w").write(json.dumps({"phase":"research","retrieval_count":0}))')
                assert run('web', 'fetch', 'http://host.docker.internal:8774/article').returncode == 42
                assert run('python', '-c', 'open("/app/report.md","w").write("local synthesis still works")').returncode == 0
                assert run('curl', '--noproxy', '*', '--connect-timeout', '2', 'http://host.docker.internal:8773/').returncode == 0
                export_guard(root, key, root / side)
                results.append({'side': side, 'direct_curl_python_ip_ipv6_denied': True,
                                'net_admin_denied': True, 'concurrent_admitted': 2, 'source_hits': 2,
                                'model_relay_and_local_writes_after_cutoff': True, 'counter_reset_denied': True})
            finally:
                docker('rm', '-f', container)
        # Agent-owned malformed progress must not become a guard-wide 503.
        container = 'draco-guard-test-' + uuid.uuid4().hex[:10]
        docker('run', '-d', '--name', container, args.image, 'sleep', 'infinity')
        try:
            key = install_guard(container, root, 'http://host.docker.internal:8772',
                                'http://host.docker.internal:8773')

            def run(*command):
                return subprocess.run(['docker', 'exec', container, *command],
                                      check=False, capture_output=True, text=True, timeout=60)

            progress_cases = [
                ('missing', None),
                ('empty', ''),
                ('missing comma', '{"phase":"research","uncertainties":["first" "second"]}'),
                ('non-object', '[{"phase":"complete"}]'),
                ('non-string phase', '{"phase":123}'),
                ('research', '{"phase":"research"}'),
            ]
            for label, content in progress_cases:
                if content is None:
                    assert run('rm', '-f', '/app/research-state.json').returncode == 0
                else:
                    assert run('python', '-c',
                               'import sys;open("/app/research-state.json","w").write(sys.argv[1])',
                               content).returncode == 0
                result = run('web', 'status')
                assert result.returncode == 0, (label, result.stdout, result.stderr)
            malformed = '{"phase":"research","uncertainties":["first" "second"]}'
            assert run('python', '-c',
                       'import sys;open("/app/research-state.json","w").write(sys.argv[1])',
                       malformed).returncode == 0
            hits = fixture.hits
            result = run('web', 'fetch', 'http://host.docker.internal:8774/article')
            assert result.returncode == 0 and fixture.hits == hits + 1
            for phase in ('complete', 'research'):
                assert run('python', '-c',
                           'import sys;open("/app/research-state.json","w").write(sys.argv[1])',
                           '{"phase":"' + phase + '"}').returncode == 0
                result = run('web', 'fetch', 'http://host.docker.internal:8774/article')
                assert result.returncode == 42 and fixture.hits == hits + 1
            export_guard(root, key, root / 'malformed-progress')
            results.append({'mode': 'malformed-progress', 'status_and_fetch_available': True,
                            'valid_phase_closure_remains_irreversible': True})
        finally:
            docker('rm', '-f', container)
        # Test the time and phase gates with real containers, not only a mocked clock.
        for mode in ('deadline', 'synthesis', 'complete'):
            container = 'draco-guard-test-' + uuid.uuid4().hex[:10]
            docker('run', '-d', '--name', container, args.image, 'sleep', 'infinity')
            try:
                key = install_guard(container, root, 'http://host.docker.internal:8772',
                                    'http://host.docker.internal:8773', max_seconds=1 if mode == 'deadline' else 2700)
                if mode == 'deadline':
                    time.sleep(1.1)
                else:
                    docker('exec', container, 'python', '-c',
                           f'import json;open("/app/research-state.json","w").write(json.dumps({{"phase":"{mode}"}}))')
                hits = fixture.hits
                result = subprocess.run(['docker', 'exec', container, 'web', 'fetch',
                                         'http://host.docker.internal:8774/article'],
                                        check=False, capture_output=True, text=True, timeout=20)
                assert result.returncode == 42 and fixture.hits == hits
                export_guard(root, key, root / mode)
                results.append({'mode': mode, 'retrieval_denied_before_source_request': True})
            finally:
                docker('rm', '-f', container)
    finally:
        for server in (fixture, relay, guard):
            server.shutdown()
            server.server_close()
    save(root / 'verification.json', {'status': 'passed', 'model_calls': 0, 'checks': results})
    print(json.dumps({'status': 'passed', 'checks': len(results), 'model_calls': 0}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--image', required=True)
    parser.add_argument('--worker', required=True)
    parser.add_argument('--output', type=Path, required=True)
    main(parser.parse_args())
