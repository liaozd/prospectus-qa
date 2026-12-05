"""A downloader for tests: serves in-memory files and can simulate failures."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import unquote

from prospectus_qa.data.download import DownloadError


class FakeDownloader:
    """Serves ``files`` keyed by path relative to ``base_url``; records every URL.

    ``wrong`` maps a path to bytes served instead of the real ones. While
    ``interruptions_left`` is positive, ``fetch`` writes half of the body to the
    part file and then raises, like a dropped connection.
    """

    def __init__(self, files: dict[str, bytes], base_url: str) -> None:
        self.files = files
        self.base_url = base_url.rstrip("/")
        self.wrong: dict[str, bytes] = {}
        self.interruptions_left = 0
        self.urls: list[str] = []

    def fetch(self, url: str, part_path: Path) -> None:
        self.urls.append(url)
        path = unquote(url).removeprefix(self.base_url + "/")
        data = self.wrong.get(path, self.files[path])
        if self.interruptions_left:
            self.interruptions_left -= 1
            part_path.write_bytes(data[: len(data) // 2])
            raise DownloadError(f"connection dropped while fetching {url}")
        part_path.write_bytes(data)
