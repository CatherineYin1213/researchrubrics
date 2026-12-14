#!/usr/bin/env python3
"""Shared research tools for both parity arms; no search API key required."""

import argparse
import base64
import json
import subprocess
import urllib.request

from bs4 import BeautifulSoup
from ddgs import DDGS


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    search = commands.add_parser("search", help="Search Bing for source URLs and snippets")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=6)
    fetch = commands.add_parser("fetch", help="Read a public HTML or PDF source")
    fetch.add_argument("url")
    fetch.add_argument("--max-chars", type=int, default=30000)
    download = commands.add_parser("download", help="Download bytes through the research guard")
    download.add_argument("url")
    args = parser.parse_args()
    if args.command == "search":
        results = DDGS(timeout=30).text(
            args.query, max_results=max(1, min(args.limit, 10)), backend="bing"
        )
        if not results:
            raise RuntimeError("Search returned no results")
        print(json.dumps(results, ensure_ascii=False))
        return
    if not args.url.startswith(("https://", "http://")):
        raise ValueError("fetch supports HTTP(S) URLs only")
    request = urllib.request.Request(args.url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=45) as response:
        body = response.read(20_000_001)
        if len(body) > 20_000_000:
            raise ValueError("Source exceeds the 20 MB fetch limit")
        url = response.url
        content_type = response.headers.get("Content-Type", "")
    if args.command == "download":
        print(json.dumps({"url": url, "data_base64": base64.b64encode(body).decode()}))
        return
    if body.startswith(b"%PDF"):
        text = subprocess.check_output(["pdftotext", "-", "-"], input=body).decode(errors="replace")
        links = []
    else:
        soup = BeautifulSoup(body, "html.parser")
        links = [{"text": a.get_text(" ", strip=True), "href": a["href"]}
                 for a in soup.select("a[href]")][:100]
        for element in soup(["script", "style", "noscript"]):
            element.decompose()
        text = soup.get_text("\n", strip=True)
    limit = max(100, min(args.max_chars, 100000))
    print(json.dumps({"url": url, "content_type": content_type,
                      "text": text[:limit], "truncated": len(text) > limit,
                      "links": links}, ensure_ascii=False))


if __name__ == "__main__":
    main()
