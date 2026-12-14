#!/usr/bin/env python3
"""Agent-facing research client. All external retrieval is owned by the host guard."""
import argparse
import base64
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="kind", required=True)
    search = sub.add_parser("search")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=6)
    fetch = sub.add_parser("fetch")
    fetch.add_argument("url")
    fetch.add_argument("--max-chars", type=int, default=30000)
    download = sub.add_parser("download")
    download.add_argument("url")
    download.add_argument("--output", required=True)
    sub.add_parser("status")
    sub.add_parser("finish")
    args = vars(parser.parse_args())
    config = json.loads(Path('/etc/research-guard.json').read_text())
    request = urllib.request.Request(config['url'] + '/research',
        data=json.dumps(args).encode(), headers={'Content-Type': 'application/json',
        'X-Research-Token': config['token']})
    try:
        with urllib.request.urlopen(request, timeout=65) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        print(exc.read().decode(errors='replace'), file=sys.stderr)
        raise SystemExit(42) from None
    if args['kind'] == 'download':
        Path(args['output']).write_bytes(base64.b64decode(result['data_base64'], validate=True))
        print(json.dumps({'url': result['url'], 'saved': args['output']}))
    else:
        print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
