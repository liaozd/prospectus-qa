"""Make the local dataset satisfy the manifest, downloading whatever is missing."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from prospectus_qa.data.download import Downloader
from prospectus_qa.data.manifest import (
    DatasetManifest,
    FileProblem,
    ManifestFile,
    check_file,
    find_problems,
)

Log = Callable[[str], None]


class DataError(Exception):
    """The dataset cannot be brought in line with the manifest."""


@dataclass
class EnsureReport:
    dataset_dir: Path
    checked: int  # files that already satisfied the manifest
    downloaded: list[str] = field(default_factory=list)


def ensure_data(
    manifest: DatasetManifest,
    dataset_dir: Path,
    components: list[str] | None = None,
    *,
    downloader: Downloader,
    base_url: str,
    repair: bool = False,
    log: Log | None = None,
) -> EnsureReport:
    """Download every file of ``components`` that is missing; verify all of them.

    Files that exist but differ from the manifest are reported, not overwritten,
    unless ``repair`` is set. Each download lands in a ``.part`` file and is only
    renamed to its final name after it matches the manifest, so an interrupted
    download never leaves a file that looks complete.
    """
    say = log or (lambda message: None)
    dataset_dir = Path(dataset_dir)
    problems = find_problems(manifest, dataset_dir, components)
    to_fetch = [p for p in problems if p.kind == "missing" or repair]
    blockers = [p for p in problems if p not in to_fetch]
    if blockers:
        raise DataError(
            _format("local files differ from the manifest", blockers)
            + "\nrun again with --repair to re-download them"
        )

    entries = {(name, entry.path): entry for name, entry in manifest.select(components)}
    for problem in to_fetch:
        _download_one(manifest, dataset_dir, problem.component, entries[(problem.component, problem.path)], downloader, base_url, say)

    remaining = find_problems(manifest, dataset_dir, components)
    if remaining:
        raise DataError(_format("files still do not match the manifest after download", remaining))
    return EnsureReport(
        dataset_dir=dataset_dir,
        checked=len(entries) - len(problems),
        downloaded=[p.path for p in to_fetch],
    )


def _download_one(
    manifest: DatasetManifest,
    dataset_dir: Path,
    component: str,
    entry: ManifestFile,
    downloader: Downloader,
    base_url: str,
    say: Log,
) -> None:
    target = dataset_dir / entry.path
    part = target.with_name(target.name + ".part")
    part.parent.mkdir(parents=True, exist_ok=True)
    url = f"{base_url.rstrip('/')}/{quote(entry.path, safe='/')}"
    say(f"downloading {entry.path}")
    part_entry = ManifestFile(path=part.name, size=entry.size, sha256=entry.sha256)
    for _ in range(2):
        downloader.fetch(url, part)
        problem = check_file(part.parent, component, part_entry)
        if problem is None:
            break
        # A part that does not match (bad resume, broken source) is discarded and
        # fetched once more from scratch before giving up.
        part.unlink()
        say(f"discarding {part.name}: {problem.kind} ({problem.detail})")
    else:
        raise DataError(f"downloaded {entry.path} does not match the manifest: {problem.detail}")
    part.replace(target)


def _format(title: str, problems: list[FileProblem]) -> str:
    lines = [f"{title} ({len(problems)} file(s)):"]
    lines += [f"  {p.kind}: [{p.component}] {p.path} ({p.detail})" for p in problems]
    return "\n".join(lines)
