"""Dataset management: the manifest, integrity checks and on-demand download."""

from prospectus_qa.data.download import Downloader, DownloadError, HttpDownloader
from prospectus_qa.data.ensure import DataError, EnsureReport, ensure_data
from prospectus_qa.data.manifest import (
    COMPONENT_NAMES,
    COMPONENT_SPECS,
    DatasetManifest,
    FileProblem,
    ManifestError,
    ManifestFile,
    build_manifest,
    check_file,
    find_problems,
)

__all__ = [
    "COMPONENT_NAMES",
    "COMPONENT_SPECS",
    "DataError",
    "DatasetManifest",
    "DownloadError",
    "Downloader",
    "EnsureReport",
    "FileProblem",
    "HttpDownloader",
    "ManifestError",
    "ManifestFile",
    "build_manifest",
    "check_file",
    "ensure_data",
    "find_problems",
]
