#!/usr/bin/env python3
"""A local OpenAI-compatible chat-completions server for FTF-0614-P3 proofs. Test-only.

Control-plane ruling (c): the stand-in lives under tests/ and is never importable from production
code (Law 11); the live evaluation path stays model-less. It is started as a separate process
(an in-process server's accepted sockets would be refused by the run's guard, correctly) and
binds loopback only.

    python3 tests/support/openai_compatible_stand_in.py --port-file PATH --log PATH
        [--cert CERT --key KEY] [--redirect-to URL] [--status N] [--raw TEXT]

Answers `POST <any prefix>/v1/chat/completions` with one assistant message (no tool call) and an
`x-litellm-model-id` header, and appends one JSON line per request (path, headers it saw, body)
to --log. With --redirect-to it answers every request with a 307 to that URL instead (to prove
redirects are never followed). With --status it answers that status with an empty JSON object;
with --raw it answers 200 with that text as the body (not JSON).
"""

from __future__ import annotations

import argparse
import json
import ssl
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port-file", required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("--cert")
    parser.add_argument("--key")
    parser.add_argument("--redirect-to")
    parser.add_argument("--status", type=int)
    parser.add_argument("--raw")
    args = parser.parse_args(argv)
    log = Path(args.log)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a: object) -> None:  # quiet
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            with log.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "path": self.path,
                            "authorization": self.headers.get("Authorization"),
                            "body": raw.decode("utf-8", "replace"),
                        }
                    )
                    + "\n"
                )
            if args.redirect_to:
                self.send_response(307)
                self.send_header("Location", args.redirect_to)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            if args.status or args.raw is not None:
                payload = (args.raw if args.raw is not None else "{}").encode()
                self.send_response(args.status or 200)
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(payload)
                return
            if not self.path.endswith("/v1/chat/completions"):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                return
            body = json.dumps(
                {
                    "id": "chatcmpl-stand-in",
                    "object": "chat.completion",
                    "model": "stand-in-model",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "stand-in answer"},
                        }
                    ],
                    "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("x-litellm-model-id", "stand-in-deployment")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if args.cert and args.key:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(args.cert, args.key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    Path(args.port_file).write_text(str(server.server_address[1]), encoding="utf-8")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
