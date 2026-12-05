import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from prospectus_qa.data.download import DownloadError, HttpDownloader

BODY = bytes(range(256)) * 64  # 16 KiB


class _ServerState:
    def __init__(self):
        self.honor_range = True
        self.truncate_first = 0  # number of leading requests to cut off half-way
        self.status = 200
        self.ranges_seen: list[str | None] = []


@pytest.fixture
def server():
    """A local HTTP server serving one 16 KiB file; returns ``(url, state)``."""
    state = _ServerState()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            range_header = self.headers.get("Range")
            state.ranges_seen.append(range_header)
            if state.status != 200:
                self.send_response(state.status)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = BODY
            if range_header and state.honor_range:
                start = int(range_header.split("=", 1)[1].split("-", 1)[0])
                body = BODY[start:]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(BODY) - 1}/{len(BODY)}")
            else:
                self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if state.truncate_first:
                state.truncate_first -= 1
                body = body[: len(body) // 2]  # fewer bytes than announced ...
                self.close_connection = True  # ... then hang up
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}/file.bin", state
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_downloads_whole_file(server, tmp_path):
    url, state = server
    part = tmp_path / "file.part"
    HttpDownloader(retries=1, backoff=0).fetch(url, part)
    assert part.read_bytes() == BODY
    assert state.ranges_seen == [None]  # nothing to resume, so no Range header


def test_resumes_from_existing_part_when_server_honours_range(server, tmp_path):
    url, state = server
    part = tmp_path / "file.part"
    part.write_bytes(BODY[:1000])  # left over from an interrupted attempt
    HttpDownloader(retries=1, backoff=0).fetch(url, part)
    assert part.read_bytes() == BODY
    assert state.ranges_seen == ["bytes=1000-"]


def test_starts_over_when_server_ignores_range(server, tmp_path):
    url, state = server
    state.honor_range = False
    part = tmp_path / "file.part"
    part.write_bytes(BODY[:1000])
    HttpDownloader(retries=1, backoff=0).fetch(url, part)
    assert part.read_bytes() == BODY  # the stale prefix is not kept


def test_retries_and_resumes_after_connection_drop(server, tmp_path):
    url, state = server
    state.truncate_first = 1
    part = tmp_path / "file.part"
    HttpDownloader(retries=2, backoff=0).fetch(url, part)
    assert part.read_bytes() == BODY
    assert state.ranges_seen[1] == f"bytes={len(BODY) // 2}-"


def test_gives_up_after_repeated_failures(server, tmp_path):
    url, state = server
    state.truncate_first = 99
    part = tmp_path / "file.part"
    with pytest.raises(DownloadError, match="after 2 attempts"):
        HttpDownloader(retries=2, backoff=0).fetch(url, part)


def test_http_error_status_is_retried_then_reported(server, tmp_path):
    url, state = server
    state.status = 404
    part = tmp_path / "file.part"
    with pytest.raises(DownloadError, match="404"):
        HttpDownloader(retries=2, backoff=0).fetch(url, part)
    assert len(state.ranges_seen) == 2
