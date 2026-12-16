#!/usr/bin/env python3
"""
A stand-in for Sentry's envelope endpoint, for the emulator tests.

Accepts `POST /api/<project>/envelope/` over plain HTTP, records each request, and answers
200 with the event id, as ingest does. Nothing is validated here: the tests read what was
recorded and decide. Keeping the server dumb means a test failure always points at the
firmware, never at a server that rejected something real ingest would have taken.

Used in-process by run.py (`IngestServer`), or standalone to watch a manual run:

    test/emu/fake_ingest.py --port 8765
"""

import argparse
import gzip
import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional


@dataclass
class Envelope:
    """One request: its path and headers, and the envelope split into header and items."""

    path: str
    headers: dict[str, str]
    raw: bytes
    header: dict[str, object] = field(default_factory=dict)
    items: list[tuple[dict[str, object], bytes]] = field(default_factory=list)

    def items_of_type(self, item_type: str) -> list[tuple[dict[str, object], bytes]]:
        return [(h, payload) for h, payload in self.items if h.get("type") == item_type]


def parse_envelope(body: bytes) -> tuple[dict[str, object], list[tuple[dict[str, object], bytes]]]:
    """
    Split an envelope into its header and items.

    An item's payload runs for `length` bytes when the item header gives one, or to the next
    newline otherwise (https://develop.sentry.dev/sdk/data-model/envelopes/).
    """
    lines = body.split(b"\n", 1)
    header = json.loads(lines[0])
    rest = lines[1] if len(lines) > 1 else b""
    items: list[tuple[dict[str, object], bytes]] = []
    while rest.strip():
        item_line, _, rest = rest.partition(b"\n")
        item_header = json.loads(item_line)
        length = item_header.get("length")
        if isinstance(length, int):
            payload, rest = rest[:length], rest[length:]
            rest = rest[1:] if rest.startswith(b"\n") else rest
        else:
            payload, _, rest = rest.partition(b"\n")
        items.append((item_header, payload))
    return header, items


class IngestServer:
    """Runs the fake endpoint on a background thread and keeps what it received."""

    def __init__(self, host: str = "0.0.0.0", port: int = 0):
        self.envelopes: list[Envelope] = []
        self.received = threading.Condition()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 — the stdlib's naming
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                envelope = Envelope(self.path, dict(self.headers.items()), body)
                try:
                    envelope.header, envelope.items = parse_envelope(body)
                except (ValueError, json.JSONDecodeError):
                    pass  # recorded as-is; a test reading it will say what was wrong
                event_id = str(envelope.header.get("event_id", ""))
                reply = json.dumps({"id": event_id}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)
                with server.received:
                    server.envelopes.append(envelope)
                    server.received.notify_all()

            def log_message(self, format: str, *args: object) -> None:
                pass

        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "IngestServer":
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def events(self) -> list[tuple[Envelope, dict[str, object]]]:
        """Every `event` item received so far, decoded, with the envelope it came in."""
        found = []
        for envelope in self.envelopes:
            for _, payload in envelope.items_of_type("event"):
                found.append((envelope, json.loads(payload)))
        return found

    def wait_for_event(self, predicate, timeout: float) -> Optional[dict[str, object]]:
        with self.received:
            self.received.wait_for(
                lambda: any(predicate(event) for _, event in self.events()), timeout)
        return next((event for _, event in self.events() if predicate(event)), None)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with IngestServer(port=args.port) as server:
        print(f"listening on :{server.port}")
        seen = 0
        while True:
            with server.received:
                server.received.wait_for(lambda: len(server.envelopes) > seen)
                for envelope in server.envelopes[seen:]:
                    types = [h.get("type") for h, _ in envelope.items]
                    print(f"{envelope.path} {len(envelope.raw)} bytes {types}")
                seen = len(server.envelopes)


if __name__ == "__main__":
    main()
