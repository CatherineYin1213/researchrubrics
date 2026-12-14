# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx==0.28.1"]
# ///
"""Local judge transport relay: OpenAI /v1/chat/completions -> query-key gateway.

Preserves request payload and upstream response bytes without altering prompts,
schemas, verdicts, or scoring. Supports optional model-name mapping for gateways
that expose a model under an alias. Logs metadata only (never credentials,
prompts, or generated text).
"""

import argparse
import hashlib
import hmac
import json
import shlex
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode

import httpx


class JudgeProxyServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, *, upstream_url, api_key, log_path, model_map=None, max_concurrent=5):
        super().__init__(address, Handler)
        self.upstream_url = upstream_url
        self.api_key = api_key
        self.log_path = log_path
        self.model_map = dict(model_map or {})
        self.upstream_sem = threading.Semaphore(max_concurrent)
        self.log_lock = threading.Lock()
        self.client = httpx.Client(
            timeout=httpx.Timeout(180, connect=20),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
        )

    def record(self, entry):
        with self.log_lock, self.log_path.open("a") as log:
            log.write(json.dumps(entry) + "\n")

    def server_close(self):
        super().server_close()
        self.client.close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def reply(self, code, body):
        payload = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True

    def do_GET(self):
        if self.path == "/health":
            self.reply(200, {"status": "ok"})
        else:
            self.reply(404, {"error": "Unsupported route"})

    def do_POST(self):
        if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + self.server.api_key):
            self.reply(401, {"error": "Unauthorized"})
            return
        if self.path != "/v1/chat/completions":
            self.reply(404, {"error": "Unsupported route"})
            return
        if self.headers.get("Content-Encoding", "identity") != "identity":
            self.reply(415, {"error": "Compressed requests are not supported"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 32 * 1024 * 1024:
                raise ValueError("Invalid request length")
            raw = self.rfile.read(length)
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise TypeError("Expected an object")
        except (ValueError, TypeError):
            self.reply(400, {"error": "Invalid request body"})
            return

        requested_model = body.get("model")
        if isinstance(requested_model, str) and requested_model in self.server.model_map:
            body["model"] = self.server.model_map[requested_model]
        body.setdefault("stream", False)
        outgoing = json.dumps(body).encode()
        log_id = f"rr-judge-{uuid.uuid4().hex[:12]}"
        entry = {
            "started_epoch": time.time(),
            "path": self.path,
            "log_id": log_id,
            "model": requested_model,
            "forwarded_model": body.get("model"),
            "request_sha256": hashlib.sha256(raw).hexdigest(),
        }
        sep = "&" if "?" in self.server.upstream_url else "?"
        target = f"{self.server.upstream_url}{sep}{urlencode({'ak': self.server.api_key})}"
        try:
            resp = None
            retries = 0
            for attempt in range(6):
                with self.server.upstream_sem:
                    resp = self.server.client.post(
                        target,
                        headers={
                            "Content-Type": "application/json",
                            "X-TT-LOGID": log_id,
                            "Accept-Encoding": "identity",
                        },
                        content=outgoing,
                    )
                if resp.status_code != 429 or attempt == 5:
                    break
                retries += 1
                time.sleep(min(2 * (2 ** attempt), 30))
            entry["http_status"] = resp.status_code
            if retries:
                entry["proxy_429_retries"] = retries
            content = resp.content
            try:
                parsed = resp.json()
                if isinstance(parsed, dict):
                    entry["served_model"] = parsed.get("model")
                    usage = parsed.get("usage") or {}
                    entry["prompt_tokens"] = usage.get("prompt_tokens")
                    entry["completion_tokens"] = usage.get("completion_tokens")
            except ValueError:
                pass
            self.send_response(resp.status_code)
            self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(content)
        except (httpx.HTTPError, OSError) as exc:
            entry["transport_error_type"] = type(exc).__name__
            self.reply(502, {"error": "Upstream judge transport failed"})
        finally:
            self.close_connection = True
            entry["duration_sec"] = round(time.time() - entry["started_epoch"], 3)
            self.server.record(entry)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--api-key-env", default="OLD_MODELHUB_KEY")
    parser.add_argument("--upstream-url", required=True)
    parser.add_argument("--model-map", action="append", default=[],
                        help="Optional request-to-upstream model mapping as SRC=DST")
    parser.add_argument("--log-path", type=Path, required=True)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8873)
    parser.add_argument("--max-concurrent", type=int, default=5)
    args = parser.parse_args()
    model_map = {}
    for item in args.model_map:
        src, sep, dst = item.partition("=")
        if not sep or not src or not dst:
            parser.error("--model-map must be SRC=DST")
        model_map[src] = dst
    key = None
    for line in args.env_file.read_text().splitlines():
        name, separator, value = line.strip().removeprefix("export ").partition("=")
        if separator and name.strip() == args.api_key_env:
            parts = shlex.split(value, comments=True)
            if len(parts) != 1:
                raise ValueError(f"{args.api_key_env} must be a single dotenv value")
            key = parts[0]
    if not key:
        raise ValueError(f"{args.api_key_env} is missing")
    args.log_path.parent.mkdir(parents=True, exist_ok=True)
    with JudgeProxyServer((args.host, args.port), upstream_url=args.upstream_url,
                          api_key=key, log_path=args.log_path, model_map=model_map,
                          max_concurrent=args.max_concurrent) as server:
        print(json.dumps({"status": "listening", "port": server.server_port,
                          "model_map": model_map}), flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
