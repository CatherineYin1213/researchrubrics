# /// script
# requires-python = ">=3.12"
# dependencies = ["httpx==0.28.1"]
# ///
"""Local transport shim: supply Codex's omitted Responses output budget.

Both parity arms must use the same proxy and budget. All other request fields
and upstream response bytes are preserved. No completion status is rewritten.
Logs contain request hashes and terminal response metadata, never credentials,
prompts, tool outputs, or generated text.
"""

import argparse
import hashlib
import hmac
import json
import shlex
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx


class ProxyServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, *, upstream_base, api_key, max_output_tokens, log_path):
        super().__init__(address, Handler)
        self.upstream_base = upstream_base.rstrip("/")
        self.api_key = api_key
        self.max_output_tokens = max_output_tokens
        self.log_path = log_path
        self.log_lock = threading.Lock()
        self.client = httpx.Client(timeout=httpx.Timeout(180, connect=20))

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
            self.reply(200, {"status": "ok", "max_output_tokens": self.server.max_output_tokens})
        else:
            self.reply(404, {"error": "Unsupported route"})

    def do_POST(self):
        if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + self.server.api_key):
            self.reply(401, {"error": "Unauthorized"})
            return
        if self.path not in {"/v1/responses", "/v1/chat/completions"}:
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
        original_hash = hashlib.sha256(raw).hexdigest()
        added_budget = self.path == "/v1/responses" and "max_output_tokens" not in body
        if added_budget:
            body["max_output_tokens"] = self.server.max_output_tokens
        outgoing = json.dumps(body).encode() if added_budget else raw
        entry = {"started_epoch": time.time(), "path": self.path,
                 "model": body.get("model"), "added_budget": added_budget,
                 "max_output_tokens": body.get("max_output_tokens"),
                 "request_sha256": original_hash,
                 "forwarded_sha256": hashlib.sha256(outgoing).hexdigest()}
        started_response = False
        buffer = b""
        try:
            with self.server.client.stream(
                "POST", self.server.upstream_base + self.path.removeprefix("/v1"),
                headers={"Authorization": "Bearer " + self.server.api_key,
                         "Content-Type": "application/json", "Accept-Encoding": "identity"},
                content=outgoing,
            ) as response:
                entry["http_status"] = response.status_code
                self.send_response(response.status_code)
                self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
                self.send_header("Connection", "close")
                self.end_headers()
                started_response = True
                for chunk in response.iter_bytes():
                    # Relay each chunk immediately; parsing below is metadata-only.
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    if "text/event-stream" in response.headers.get("Content-Type", ""):
                        buffer += chunk
                        while b"\n" in buffer:
                            line, buffer = buffer.split(b"\n", 1)
                            if not line.startswith(b"data:"):
                                continue
                            try:
                                event = json.loads(line[5:].strip())
                            except ValueError:
                                continue
                            if event.get("type") in {"response.completed", "response.incomplete", "response.failed"}:
                                record = event.get("response", {})
                                usage = record.get("usage") or {}
                                entry["terminal"] = {"event": event["type"], "model": record.get("model"),
                                    "status": record.get("status"), "incomplete_details": record.get("incomplete_details"),
                                    "input_tokens": usage.get("input_tokens", usage.get("prompt_tokens")),
                                    "output_tokens": usage.get("output_tokens", usage.get("completion_tokens"))}
        except (httpx.HTTPError, OSError) as exc:
            entry["transport_error_type"] = type(exc).__name__
            if not started_response:
                self.reply(502, {"error": "Upstream transport failed"})
        finally:
            self.close_connection = True
            entry["duration_sec"] = round(time.time() - entry["started_epoch"], 3)
            self.server.record(entry)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--api-key-env", default="API_KEY")
    parser.add_argument("--log-path", type=Path, required=True)
    parser.add_argument("--upstream-base", default="https://app.ppapi.ai/v1")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--max-output-tokens", type=int, default=32768)
    args = parser.parse_args()
    if args.max_output_tokens <= 0:
        parser.error("max-output-tokens must be positive")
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
    with ProxyServer((args.host, args.port), upstream_base=args.upstream_base,
                     api_key=key, max_output_tokens=args.max_output_tokens, log_path=args.log_path) as server:
        print(json.dumps({"status": "listening", "port": server.server_port,
                          "max_output_tokens": args.max_output_tokens}), flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
