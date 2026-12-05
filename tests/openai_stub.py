"""A minimal OpenAI-compatible server for tests.

Records every request it receives and can fail a number of chat requests before
answering, so retry and usage handling can be tested without network access.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CHAT_USAGE = {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}


class OpenAIStub:
    def __init__(self) -> None:
        self.failures_left = 0  # chat requests to answer with HTTP 500 before succeeding
        self.requests: list[tuple[str, dict]] = []  # (path, parsed JSON body)
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_port}/v1"

    def chat_requests(self) -> list[dict]:
        return [body for path, body in self.requests if path.endswith("/chat/completions")]

    def start(self) -> OpenAIStub:
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                stub.requests.append((self.path, body))
                if self.path.endswith("/chat/completions"):
                    self._chat(body)
                elif self.path.endswith("/embeddings"):
                    self._embeddings(body)
                else:
                    self._send(404, {"error": {"message": f"unknown path {self.path}"}})

            def _chat(self, body: dict) -> None:
                if stub.failures_left > 0:
                    stub.failures_left -= 1
                    self._send(500, {"error": {"message": "simulated server error", "type": "server_error"}})
                    return
                self._send(
                    200,
                    {
                        "id": "chatcmpl-stub",
                        "object": "chat.completion",
                        "created": 0,
                        "model": body.get("model", ""),
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "pong"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": CHAT_USAGE,
                    },
                )

            def _embeddings(self, body: dict) -> None:
                texts = body["input"]
                tokens = sum(len(text) for text in texts)
                self._send(
                    200,
                    {
                        "object": "list",
                        "model": body.get("model", ""),
                        # One vector per text, deliberately returned out of order.
                        "data": [
                            {"object": "embedding", "index": i, "embedding": [float(len(text)), 1.0]}
                            for i, text in reversed(list(enumerate(texts)))
                        ],
                        "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
                    },
                )

            def _send(self, status: int, payload: dict) -> None:
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args: object) -> None:
                pass

        return Handler
