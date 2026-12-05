"""Downloading single files from the dataset's published location."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Protocol

import httpx


class DownloadError(Exception):
    """A file could not be downloaded completely."""


class Downloader(Protocol):
    """Anything that can stream one URL into a local part file."""

    def fetch(self, url: str, part_path: Path) -> None: ...


class HttpDownloader:
    """Streams a URL to ``part_path``, resuming when the server allows it.

    If ``part_path`` already holds bytes from an interrupted attempt, a Range
    request asks for the rest. A server that ignores Range answers 200 with the
    whole body, and the part file is then written from scratch. Transient
    failures are retried with exponential backoff, resuming where possible.
    """

    def __init__(self, retries: int = 3, timeout: float = 60.0, backoff: float = 2.0) -> None:
        self._retries = retries
        self._timeout = timeout
        self._backoff = backoff  # seconds to wait after the first failure, doubled each time

    def fetch(self, url: str, part_path: Path) -> None:
        error: Exception | None = None
        for attempt in range(1, self._retries + 1):
            try:
                self._fetch_once(url, part_path)
                return
            except (httpx.HTTPError, OSError) as exc:
                error = exc
                if attempt < self._retries:
                    time.sleep(min(self._backoff * 2.0 ** (attempt - 1), 10.0))
        raise DownloadError(f"could not download {url} after {self._retries} attempts: {error}") from error

    def _fetch_once(self, url: str, part_path: Path) -> None:
        offset = part_path.stat().st_size if part_path.exists() else 0
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        with (
            httpx.Client(timeout=self._timeout, follow_redirects=True) as client,
            client.stream("GET", url, headers=headers) as response,
        ):
            if response.status_code == httpx.codes.REQUESTED_RANGE_NOT_SATISFIABLE:
                return  # the part file already holds the whole body; the caller verifies it
            response.raise_for_status()
            append = offset > 0 and response.status_code == httpx.codes.PARTIAL_CONTENT
            content_range = response.headers.get("Content-Range", "")
            if append and not content_range.startswith(f"bytes {offset}-"):
                append = False  # resumed somewhere unexpected: start over instead
            with part_path.open("ab" if append else "wb") as handle:
                # No chunk_size: write each piece as it arrives, so a dropped
                # connection keeps what was already received for the resume.
                for chunk in response.iter_bytes():
                    handle.write(chunk)
