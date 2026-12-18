"""A stand-in for `vllm serve`, for the FTF-1003-P2 controller's isolated lifecycle and fault tests
only (CLAUDE.md: test doubles for isolated unit/fault tests; the real pinned engine is launched by
tests/integration/test_ftf_1003_p2_serving.py and serving on a GPU is owed on real hardware).

Invoked exactly like the engine: `python ftf_1003_stand_in_engine.py <mode> <compiled argv...>`.
It records its argv, environment and working directory to `stand-in-record.json` in its working
directory, then behaves per <mode>:

  serve        /health 200; /v1/models 401 without the key, the served name with it;
               /v1/chat/completions with the key -> one choice (each request is recorded)
  no_auth      as serve, but /v1/models answers 200 without a key
  wrong_model  as serve, but /v1/models lists another name
  never_ready  /health 503 forever
  flap         ready for the first 3 health probes, then /health 503
  exit         exits with status 7 after 0.3 s
  ignore_term  as serve, but ignores SIGTERM (needs SIGKILL)
  orphan_exit  starts a worker in its own process group (like vLLM's EngineCore), then the leader
               exits with status 9 after 0.3 s while the worker keeps running
  worker_ignores_term  as serve, plus a same-group worker that ignores SIGTERM: the leader exits
               on TERM, the worker needs the group's KILL

Adapters (FTF-1004-P2): when the argv carries `--lora-modules name=path ...`, /v1/models lists the
base and each adapter (its `parent` the base) and each adapter route answers with a text derived
from the BYTES of that path's adapter files (so two names on one directory answer alike, and a
route can only answer as the files it was really given). This stands in for the engine's routing
only: it applies no weights, so what an adapter does to the output is real-GPU evidence.
  lora_ignored   adapter routes answer exactly as the base (the adapter is not applied)
  lora_extra     /v1/models lists one adapter more than the argv declares
  lora_orphan    the adapters are listed without a parent

Tool calls (FTF-1006-P2): only when the argv carries `--enable-auto-tool-choice` and
`--tool-call-parser <name>` does a request with `tools` get a structured answer, as on the engine:
a user turn -> one `tool_calls` entry for the first advertised tool whose `order_id` is the order
the user message names (finish `tool_calls`); a `tool` turn -> a plain answer (finish `stop`).
Without those options a request with `tools` is a 400, as the engine answers `tool_choice` it was
not started for. This stands in for the protocol only: what a real parser and template produce is
real-GPU evidence.
  tool_text        the call comes back as `<tool_call>` markup in `content` (the wrong parser)
  tool_text_auto   as tool_text, but only when `tool_choice` is "auto" (a forced call is built
                   by the engine without the parser, so only the auto request shows a wrong one)
  tool_truncated   the call is cut short (finish `length`)
  tool_wrong_name  the call names another function
  tool_bad_args    the call's arguments are not the advertised schema
  tool_no_consume  the tool result is answered with another call
  tool_json_text   the call comes back as bare JSON text in `content` (a text-JSON impersonation of
                   the protocol: what a template that never reaches the parser produces)
  tool_switch      (FTF-1006-P3b) answers as `serve` until a file `tool-mode` exists in its working
                   directory, then as the tool mode that file names, for EVERY caller alike: the
                   engine's tool behaviour changed after the readiness round trip passed (an engine
                   restarted with another parser or template behind the same address)

A chat body may carry `"stand_in": {"hold": s, "chunks": n, "delay": s}` (FTF-1003-P3 front tests):
hold s seconds before answering, or stream n SSE chunks `delay` apart. A request whose client
closed the connection while it was held or streamed is recorded with `"aborted": true`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


def option(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


def lora_modules(argv: list[str]) -> dict[str, str]:
    """`--lora-modules name=path ...` (one occurrence, values up to the next option)."""
    if "--lora-modules" not in argv:
        return {}
    modules: dict[str, str] = {}
    for value in argv[argv.index("--lora-modules") + 1 :]:
        if value.startswith("--"):
            break
        name, _, path = value.partition("=")
        modules[name] = path
    return modules


def adapter_answer(path: str) -> str:
    digest = hashlib.sha256()
    for name in ("adapter_config.json", "adapter_model.safetensors"):
        digest.update(Path(path, name).read_bytes())
    return f"adapter {digest.hexdigest()[:16]}"


def tool_answer(mode: str, body: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """The assistant message and finish reason for a request that advertises tools."""
    messages = body["messages"]
    name = body["tools"][0]["function"]["name"]
    if messages[-1].get("role") == "tool" and mode != "tool_no_consume":
        return {"role": "assistant", "content": "The order has shipped."}, "stop"
    user = next(m["content"] for m in messages if m.get("role") == "user")
    order = re.search(r"order (\S+)\?", user)
    arguments = {"order_id": order.group(1) if order else "", "include_history": True}
    if mode == "tool_bad_args":
        arguments["include_history"] = "yes"
    text = json.dumps({"name": name, "arguments": arguments})
    if mode == "tool_json_text":
        return {"role": "assistant", "content": text}, "stop"
    as_text = mode == "tool_text" or (
        mode == "tool_text_auto" and body.get("tool_choice") == "auto"
    )
    if as_text:
        return {"role": "assistant", "content": f"<tool_call>{text}</tool_call>"}, "stop"
    call = {
        "id": "call-stand-in-1",
        "type": "function",
        "function": {
            "name": "another_tool" if mode == "tool_wrong_name" else name,
            "arguments": json.dumps(arguments),
        },
    }
    finish = "length" if mode == "tool_truncated" else "tool_calls"
    return {"role": "assistant", "content": None, "tool_calls": [call]}, finish


def main() -> None:
    mode, argv = sys.argv[1], sys.argv[2:]
    record: dict[str, Any] = {
        "argv": argv,
        "env": dict(os.environ),
        "cwd": os.getcwd(),
        "requests": [],
    }
    path = Path("stand-in-record.json")

    lock = threading.Lock()

    def save() -> None:
        with lock:
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(record))
            temporary.replace(path)

    save()
    if mode in ("orphan_exit", "worker_ignores_term"):
        import subprocess

        ignore = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); " * (
            mode == "worker_ignores_term"
        )
        worker = subprocess.Popen(  # noqa: S603 -- the test's own interpreter
            [sys.executable, "-c", ignore + "import time; time.sleep(120)"],
            stdin=subprocess.DEVNULL,
        )
        record["workers"] = [worker.pid]
        save()
        if mode == "orphan_exit":
            time.sleep(0.3)
            os._exit(9)
    if mode == "exit":
        time.sleep(0.3)
        sys.exit(7)
    if mode == "ignore_term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    key = os.environ.get("VLLM_API_KEY", "")
    served = option(argv, "--served-model-name")
    adapters = lora_modules(argv)
    tool_options = "--enable-auto-tool-choice" in argv and "--tool-call-parser" in argv
    health_calls = [0]

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, body: object) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self) -> bool:
            return self.headers.get("Authorization") == f"Bearer {key}"

        def do_GET(self) -> None:  # noqa: N802
            record["requests"].append({"method": "GET", "path": self.path,
                                       "auth": self._authorized()})  # fmt: skip
            save()
            if self.path == "/health":
                health_calls[0] += 1
                down = (
                    mode == "never_ready"
                    or (mode == "flap" and health_calls[0] > 3)
                    # toggled from outside (the kind proof execs `touch engine-down` / `rm`)
                    or (mode == "toggle" and Path("engine-down").exists())
                )
                self._send(503 if down else 200, {})
            elif self.path == "/v1/models":
                if not self._authorized() and mode != "no_auth":
                    self._send(401, {"error": "unauthorized"})
                    return
                name = "other-model" if mode == "wrong_model" else served
                listed = [*adapters, *(["unrequested"] if mode == "lora_extra" else [])]
                parent = None if mode == "lora_orphan" else name
                data = [{"id": name}, *({"id": a, "parent": parent} for a in listed)]
                self._send(200, {"object": "list", "data": data})
            else:
                self._send(404, {})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            entry = {"method": "POST", "path": self.path, "auth": self._authorized(), "body": body}
            record["requests"].append(entry)
            save()
            if self.path != "/v1/chat/completions" or not self._authorized():
                self._send(401, {"error": "unauthorized"})
                return
            test = body.get("stand_in", {})
            deadline = time.monotonic() + float(test.get("hold", 0))
            while time.monotonic() < deadline:
                if self._client_closed(0.02):
                    entry["aborted"] = True
                    save()
                    return
            if test.get("chunks"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    for index in range(int(test["chunks"])):
                        self.wfile.write(f'data: {{"index": {index}}}\n\n'.encode())
                        self.wfile.flush()
                        entry["sent"] = index + 1
                        if self._client_closed(float(test.get("delay", 0))):
                            raise BrokenPipeError
                except (BrokenPipeError, ConnectionResetError):
                    entry["aborted"] = True
                save()
                self.close_connection = True
                return
            route = body.get("model")
            if adapters and route not in (served, *adapters):
                self._send(404, {"error": "model_not_found"})
                return
            if "tools" in body:
                if not tool_options:
                    self._send(400, {"error": "tool_choice_requires_a_tool_call_parser"})
                    return
                switched = Path("tool-mode")
                current = (
                    switched.read_text().strip()
                    if mode == "tool_switch" and switched.exists()
                    else mode
                )
                message, finish = tool_answer(current, body)
                self._send(200, {"id": "chatcmpl-stand-in", "model": route,
                                 "choices": [{"index": 0, "finish_reason": finish,
                                              "message": message}],
                                 "usage": {"prompt_tokens": 9, "completion_tokens": 5,
                                           "total_tokens": 14}})  # fmt: skip
                return
            content = (
                adapter_answer(adapters[route])
                if route in adapters and mode != "lora_ignored"
                else "ok"
            )
            # FTF-1008-P2-F1: told so (the tool_switch file), the staging smoke -- and only it --
            # gets an answer without a completion: no choice, or a blank message
            smoke_mode = (
                Path("tool-mode").read_text().strip()
                if mode == "tool_switch" and Path("tool-mode").exists()
                else ""
            )
            if smoke_mode in ("smoke_empty", "smoke_blank") and "Staging smoke" in json.dumps(
                body.get("messages", [])
            ):
                choices = (
                    []
                    if smoke_mode == "smoke_empty"
                    else [{"index": 0, "finish_reason": "stop",
                           "message": {"role": "assistant", "content": " "}}]
                )  # fmt: skip
                self._send(200, {"id": "chatcmpl-stand-in", "model": route, "choices": choices,
                                 "usage": {"prompt_tokens": 9, "completion_tokens": 0,
                                           "total_tokens": 9}})  # fmt: skip
                return
            self._send(200, {"id": "chatcmpl-stand-in", "model": route,
                             "choices": [{"index": 0, "finish_reason": "length",
                                          "message": {"role": "assistant", "content": content}}],
                             "usage": {"prompt_tokens": 9, "completion_tokens": 1,
                                       "total_tokens": 10}})  # fmt: skip

        def _client_closed(self, wait: float) -> bool:
            readable, _, _ = select.select([self.connection], [], [], wait)
            if not readable:
                return False
            try:
                return self.connection.recv(1, socket.MSG_PEEK) == b""
            except OSError:
                return True

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer((option(argv, "--host"), int(option(argv, "--port"))), Handler)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
