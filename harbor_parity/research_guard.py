"""Host-owned per-trial research budget and Docker egress enforcement.

Only the host can register a trial. Containers can spend their existing budget
or close it, never reset it. The agent and its subprocesses have no direct
external route; only the model relay and research gateway ports are allowed.
"""
import argparse
import hashlib
import ipaddress
import json
import os
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse


# The progress ledger is agent-owned evidence, not guard infrastructure. Bad
# JSON means an unknown phase; only a successful Docker execution can report a
# phase. Docker/Python failures still propagate and make the guard fail closed.
PROGRESS_PHASE_SCRIPT = '''import json,pathlib,sys
try:
    value=json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
except (FileNotFoundError,UnicodeDecodeError,json.JSONDecodeError):
    value=None
phase=value.get("phase","") if isinstance(value,dict) else ""
print(phase if isinstance(phase,str) else "")'''


def save(path, data):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data, indent=2) + '\n')
    temp.replace(path)


def docker(*args, **kwargs):
    return subprocess.run(['docker', *args], check=True, capture_output=True,
                          text=True, timeout=60, **kwargs).stdout.strip()


def install_guard(container, directory, gateway_url, model_url, *, max_requests=80, max_seconds=2700):
    """Called by both runners immediately before Codex; no agent runs before it."""
    directory = Path(directory)
    registry = directory / 'registry'
    registry.mkdir(parents=True, exist_ok=True)
    full_id = docker('inspect', '--format', '{{.Id}}', container)
    image = docker('inspect', '--format', '{{.Image}}', container)
    token = secrets.token_hex(32)
    guard_id = hashlib.sha256(token.encode()).hexdigest()
    allowed = []
    for url in (gateway_url, model_url):
        parsed = urlparse(url)
        if parsed.scheme != 'http' or not parsed.port:
            raise ValueError('Guard requires explicit local HTTP relay ports')
        address = docker('exec', full_id, 'python', '-c',
                         'import socket,sys;print(socket.gethostbyname(sys.argv[1]))', parsed.hostname)
        ipaddress.IPv4Address(address)
        allowed.append((address, parsed.port))
        # Avoid any DNS exception in the firewall, including Docker DNS.
        docker('exec', '-i', full_id, 'python', '-c',
               'import sys;open("/etc/hosts","a").write(sys.stdin.read())',
               input=f'\n{address} {parsed.hostname}\n')
    config = {'url': f'http://{allowed[0][0]}:{allowed[0][1]}', 'token': token}
    docker('exec', '-i', full_id, 'python', '-c',
           'import sys,pathlib;p=pathlib.Path("/etc/research-guard.json");p.write_text(sys.stdin.read());p.chmod(0o444)',
           input=json.dumps(config))
    rules = ['set -eu', 'iptables -F OUTPUT', 'iptables -P OUTPUT DROP',
             'ip6tables -F OUTPUT', 'ip6tables -P OUTPUT DROP']
    for address, port in allowed:
        rules.append(f'iptables -A OUTPUT -p tcp -d {address} --dport {port} -j ACCEPT')
    rules += ['iptables -A OUTPUT -p tcp -j REJECT --reject-with tcp-reset',
              'iptables -A OUTPUT -j REJECT', 'ip6tables -A OUTPUT -j REJECT',
              'iptables -S OUTPUT', 'ip6tables -S OUTPUT']
    # Only this short-lived helper has NET_ADMIN. Agent containers never do.
    firewall = docker('run', '--rm', '--network', f'container:{full_id}',
                      '--cap-add', 'NET_ADMIN', image, 'sh', '-c', '\n'.join(rules))
    caps = docker('exec', full_id, 'python', '-c',
                  'print(next(l for l in open("/proc/self/status") if l.startswith("CapEff:")))')
    if int(caps.split()[1], 16) & (1 << 12):
        raise RuntimeError('Agent container must not have NET_ADMIN')
    state = {'guard_id': guard_id, 'container': full_id, 'image': image,
             'started_epoch': time.time(), 'max_requests': max_requests, 'max_seconds': max_seconds,
             'admitted': 0, 'closed_reason': None, 'firewall': firewall,
             'allowed_endpoints': allowed, 'agent_has_net_admin': False}
    save(registry / f'{guard_id}.json', state)
    return guard_id


def export_guard(directory, guard_id, output):
    """Keep token-free authoritative evidence alongside each trial."""
    directory, output = Path(directory), Path(output)
    output.mkdir(parents=True, exist_ok=True)
    state = json.loads((directory / 'registry' / f'{guard_id}.json').read_text())
    save(output / 'research-guard.json', state)
    log = directory / 'events' / f'{guard_id}.jsonl'
    (output / 'research-guard-events.jsonl').write_text(log.read_text() if log.exists() else '')


class GuardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, directory, worker):
        super().__init__(address, Handler)
        self.directory = Path(directory)
        self.worker = worker
        self.lock = threading.Lock()
        (self.directory / 'events').mkdir(parents=True, exist_ok=True)

    def record(self, key, event):
        with self.lock, (self.directory / 'events' / f'{key}.jsonl').open('a') as log:
            log.write(json.dumps(event) + '\n')

    def reserve(self, key, kind):
        with self.lock:
            path = self.directory / 'registry' / f'{key}.json'
            if not path.is_file():
                raise PermissionError('Unknown research trial')
            state = json.loads(path.read_text())
            now = time.time()
            remaining = state['started_epoch'] + state['max_seconds'] - now
            if remaining <= 0:
                state['closed_reason'] = state['closed_reason'] or 'deadline'
            if state['admitted'] >= state['max_requests']:
                state['closed_reason'] = state['closed_reason'] or 'request_budget'
            if kind == 'finish':
                state['closed_reason'] = state['closed_reason'] or 'agent_finished_research'
            # Check the real container ledger, not caller-supplied phase/counts.
            # Any observed synthesis/complete transition closes the gate forever.
            if not state['closed_reason']:
                phase = docker('exec', state['container'], 'python', '-c',
                               PROGRESS_PHASE_SCRIPT, '/app/research-state.json')
                if phase.lower() in {'synthesis', 'complete'}:
                    state['closed_reason'] = 'phase_' + phase.lower()
            remaining = state['started_epoch'] + state['max_seconds'] - time.time()
            if remaining <= 0:
                state['closed_reason'] = state['closed_reason'] or 'deadline'
            allowed = kind in {'status', 'finish'} or not state['closed_reason']
            if allowed and kind not in {'status', 'finish'}:
                state['admitted'] += 1
            save(path, state)
            return allowed, state, min(50, remaining)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, code, value):
        body = json.dumps(value).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(200 if self.path == '/health' else 404, {'status': 'research-guard'})

    def do_POST(self):
        if self.path != '/research':
            self.reply(404, {'error': 'Unsupported route'})
            return
        key = hashlib.sha256(self.headers.get('X-Research-Token', '').encode()).hexdigest()
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length < 32768:
                raise ValueError('Invalid request size')
            request = json.loads(self.rfile.read(length))
            kind = request['kind']
            if kind not in {'search', 'fetch', 'download', 'status', 'finish'}:
                raise ValueError('Unknown research operation')
            if kind == 'search':
                command = ['search', str(request['query']), '--limit', str(max(1, min(10, int(request.get('limit', 6)))))]
            elif kind in {'fetch', 'download'}:
                url = str(request['url'])
                if not url.startswith(('http://', 'https://')):
                    raise ValueError('Research URLs must be HTTP(S)')
                command = [kind, url]
                if kind == 'fetch':
                    command += ['--max-chars', str(max(100, min(100000, int(request.get('max_chars', 30000)))))]
            allowed, state, timeout = self.server.reserve(key, kind)
            if kind in {'status', 'finish'}:
                self.reply(200, {k: state[k] for k in ('started_epoch', 'admitted', 'max_requests', 'max_seconds', 'closed_reason')})
                return
            entry = {'kind': kind, 'admitted': allowed, 'epoch': time.time(),
                     'sequence': state['admitted'], 'closed_reason': state['closed_reason'],
                     'request_sha256': hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()}
            if not allowed:
                self.server.record(key, entry)
                self.reply(429, {'error': 'RESEARCH CLOSED. Use cached evidence to finish /app/report.md. Do not retry external research.',
                                 'reason': state['closed_reason'], 'admitted': state['admitted']})
                return
            # Worker is separate from the restricted agent namespace. A Linux
            # timeout kills the actual worker process, not just docker exec.
            seconds = max(.01, timeout)
            try:
                result = subprocess.run(['docker', 'exec', self.server.worker, 'timeout',
                    '--signal=KILL', str(seconds), '/opt/research-web', *command],
                    check=False, capture_output=True, text=True, timeout=seconds + 5)
                entry['returncode'] = result.returncode
                entry['finished_epoch'] = time.time()
                self.server.record(key, entry)
                if result.returncode:
                    self.reply(502, {'error': 'Research retrieval failed; this attempt consumed one unit.',
                                     'detail': result.stderr[-1800:]})
                else:
                    self.reply(200, json.loads(result.stdout))
            except subprocess.TimeoutExpired:
                entry.update(error='retrieval_timeout', finished_epoch=time.time())
                self.server.record(key, entry)
                self.reply(504, {'error': 'Research retrieval timed out; this attempt consumed one unit.'})
        except PermissionError as exc:
            self.reply(403, {'error': str(exc)})
        except (ValueError, KeyError, TypeError):
            self.reply(400, {'error': 'Invalid research request'})
        except (OSError, subprocess.SubprocessError):
            # Fail closed if Docker or authoritative guard state is unavailable.
            self.reply(503, {'error': 'Research guard unavailable; no retrieval was started.'})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--worker', required=True)
    parser.add_argument('--host', default='0.0.0.0')
    parser.add_argument('--port', type=int, default=8772)
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    os.chmod(args.directory, 0o700)
    with GuardServer((args.host, args.port), args.directory, args.worker) as server:
        server.serve_forever()


if __name__ == '__main__':
    main()
