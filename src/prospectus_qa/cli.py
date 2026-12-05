"""Command-line interfaces.

``run.py`` is the entry point required by the assignment::

    python run.py --input questions.jsonl --output answers.jsonl

Management commands run as ``python -m prospectus_qa <command>``.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from prospectus_qa.agent import (
    AnswerError,
    answer_batch,
    build_roles,
    check_discipline,
    read_questions,
    write_answers,
)
from prospectus_qa.agent.linking import (
    DATASET_DB_RELATIVE,
    ENTITY_LINKS_FILENAME,
    build_ground_tables,
    draft_links,
    load_entity_links,
    merge_link_draft,
    save_entity_links,
)
from prospectus_qa.config import Settings, load_env_file, load_settings, resolve_config_dir
from prospectus_qa.data.download import Downloader, DownloadError, HttpDownloader
from prospectus_qa.data.ensure import DataError, EnsureReport, ensure_data
from prospectus_qa.data.manifest import (
    COMPONENT_NAMES,
    MANIFEST_FILENAME,
    DatasetManifest,
    ManifestError,
    build_manifest,
    find_problems,
)
from prospectus_qa.ingest.pipeline import run_ingestion
from prospectus_qa.ingest.registry import (
    COVER_PAGES,
    REGISTRY_FILENAME,
    Registry,
    draft_from_dataset,
    load_registry,
    merge_draft,
    save_registry,
)
from prospectus_qa.llm.client import ModelClients
from prospectus_qa.llm.config import MODELS_FILENAME, ModelConfigError, ModelsConfig
from prospectus_qa.storage import KnowledgeBase

# Everything a command reports as one readable error line instead of a traceback.
DATA_ERRORS = (ManifestError, DataError, DownloadError)


def build_parser() -> argparse.ArgumentParser:
    """Build the parser for the assignment entry point."""
    parser = argparse.ArgumentParser(
        prog="run.py",
        description=(
            "Answer prospectus questions with verbatim citations; "
            "reads questions as JSONL and writes one answer object per line."
        ),
    )
    parser.add_argument(
        "--input",
        required=True,
        help="input JSONL with one {question_id, question} object per line",
    )
    parser.add_argument(
        "--output",
        required=True,
        help="output JSONL with one answer object per input line, in the same order",
    )
    parser.add_argument(
        "--profile",
        help="override the active model profile in config/models.yaml",
    )
    parser.add_argument(
        "--routing",
        choices=("auto", "doc_only"),
        default="auto",
        help="auto routes between prospectus and database; doc_only restores P0's document-only behavior",
    )
    return parser


# The QA pipeline answers from the knowledge base, which is built from the PDFs,
# so it needs only this component of the dataset. With routing enabled it also
# reads the dataset database (read-only) for the sql and hybrid routes.
QA_COMPONENTS = ["docs"]


def main(argv: list[str] | None = None) -> int:
    """Run the QA pipeline. Entry point for ``run.py`` and the ``prospectus-qa`` script."""
    args = build_parser().parse_args(argv)
    load_env_file()
    config_dir = resolve_config_dir()
    settings = load_settings(config_dir)
    kb_path = Path(args.kb) if hasattr(args, "kb") and args.kb else settings.ingest.kb_path
    try:
        components = list(QA_COMPONENTS)
        if args.routing == "auto":
            components.append("db")
        ensure_from_settings(settings, config_dir, components)
        if not kb_path.exists():
            raise DataError(f"no knowledge base at {kb_path}; run `python -m prospectus_qa ingest run` first")
        models = ModelsConfig.load(config_dir / MODELS_FILENAME)
        profile = models.profile(args.profile)
        registry = Registry([])
        registry_path = config_dir / REGISTRY_FILENAME
        if registry_path.exists():
            registry = load_registry(registry_path)
        clients = ModelClients(profile, models.decode)
        roles = build_roles(clients, routing=args.routing)
        questions = read_questions(Path(args.input))
        traces = settings.ingest.report_path.parent / "traces"
        dataset_db = settings.dataset.dir / DATASET_DB_RELATIVE
        links_path = config_dir / ENTITY_LINKS_FILENAME
        links = load_entity_links(links_path) if links_path.exists() else None
        with KnowledgeBase(kb_path) as kb:
            answers = asyncio.run(
                answer_batch(kb, registry, roles, questions, traces_dir=traces, dataset_db=dataset_db, links=links)
            )
        for answer in answers:
            try:
                check_discipline(answer)
            except AnswerError as exc:
                answer.answer_type = "refusal"
                answer.answer = f"回答未通过输出纪律检查（{exc}），为避免误导拒绝作答。"
                answer.citations = []
        write_answers(Path(args.output), answers)
        refused = sum(a.answer_type == "refusal" for a in answers)
        print(f"answered {len(answers)} question(s) ({refused} refusals); traces: {traces}")
        return 0
    except DATA_ERRORS as exc:
        return _fail(exc)
    except ModelConfigError as exc:
        return _fail(exc)


def _fail(exc: Exception) -> int:
    """Report a data error on one line and return the exit code."""
    message = f"error: {exc}"
    if isinstance(exc, DownloadError):
        message += (
            "\ncheck the network or the download source (--base-url); "
            "unfinished downloads are kept as .part files and resumed on the next run"
        )
    print(message, file=sys.stderr)
    return 1


def make_downloader() -> Downloader:
    """The downloader used by the command line; replaced with a fake in tests."""
    return HttpDownloader()


def build_management_parser() -> argparse.ArgumentParser:
    """Build the parser for ``python -m prospectus_qa``."""
    parser = argparse.ArgumentParser(
        prog="python -m prospectus_qa",
        description="Management commands for prospectus-qa.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    data = commands.add_parser("data", help="dataset manifest, integrity checks and download")
    data.add_argument("--config-dir", type=Path, help="directory holding settings.yaml (default: config)")
    data_commands = data.add_subparsers(dest="data_command", required=True)

    build = data_commands.add_parser(
        "manifest-build", help="scan a complete, trusted dataset directory and write the manifest"
    )
    _add_location_args(build)
    build.add_argument("-o", "--output", type=Path, help=f"default: <config-dir>/{MANIFEST_FILENAME}")

    verify = data_commands.add_parser("verify", help="check local files against the manifest")
    _add_location_args(verify, components=True)

    ensure = data_commands.add_parser(
        "ensure", help="download whatever is missing, then verify; nothing is re-fetched when complete"
    )
    _add_location_args(ensure, components=True)
    ensure.add_argument("--base-url", help="default: dataset.base_url from settings")
    ensure.add_argument(
        "--repair",
        action="store_true",
        help="also re-download files that exist but differ from the manifest",
    )

    registry = commands.add_parser(
        "registry",
        help="the document registry: issuer names and document types, reviewable in the repo",
    )
    registry.add_argument("--config-dir", type=Path, help="directory holding settings.yaml (default: config)")
    registry_commands = registry.add_subparsers(dest="registry_command", required=True)
    registry_build = registry_commands.add_parser(
        "build",
        help="draft registry entries from the text layer of the first pages of every PDF",
    )
    registry_build.add_argument("--dataset-dir", type=Path, help="default: dataset.dir from settings")
    registry_build.add_argument(
        "-o", "--output", type=Path, help=f"default: <config-dir>/{REGISTRY_FILENAME}"
    )
    registry_build.add_argument(
        "--cover-pages", type=int, default=COVER_PAGES, help=f"default: {COVER_PAGES}"
    )

    ingest = commands.add_parser(
        "ingest", help="parse the prospectus PDFs and build the knowledge base"
    )
    ingest.add_argument("--config-dir", type=Path, help="directory holding settings.yaml (default: config)")
    ingest_run = ingest.add_subparsers(dest="ingest_command", required=True).add_parser(
        "run", help="run ingestion; finished documents are skipped on a rerun"
    )
    _add_location_args(ingest_run)
    ingest_run.add_argument(
        "--docs", help="comma-separated doc ids or unique prefixes for a sample ingest (default: all)"
    )
    ingest_run.add_argument("--kb", type=Path, help="default: ingest.kb_path from settings")
    ingest_run.add_argument("--work-dir", type=Path, help="the parse cache, default: ingest.work_dir from settings")
    ingest_run.add_argument("--report", type=Path, help="default: ingest.report_path from settings")
    ingest_run.add_argument(
        "--force", action="store_true", help="rebuild the knowledge base from scratch instead of resuming"
    )

    linking = commands.add_parser(
        "linking",
        help="entity links from issuer names to dataset stock codes, reviewable in the repo",
    )
    linking.add_argument("--config-dir", type=Path, help="directory holding settings.yaml (default: config)")
    linking_commands = linking.add_subparsers(dest="linking_command", required=True)
    linking_build = linking_commands.add_parser(
        "build",
        help="derive the name ground tables and draft issuer links from the dataset database",
    )
    linking_build.add_argument("--dataset-dir", type=Path, help="default: dataset.dir from settings")
    linking_build.add_argument("--manifest", type=Path, help=f"default: <config-dir>/{MANIFEST_FILENAME}")
    linking_build.add_argument("--registry", type=Path, help=f"default: <config-dir>/{REGISTRY_FILENAME}")
    linking_build.add_argument("-o", "--output", type=Path, help=f"default: <config-dir>/{ENTITY_LINKS_FILENAME}")
    linking_build.add_argument(
        "--links-dir", type=Path, help="default: linking.ground_tables_dir from settings"
    )
    return parser


def manage_main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m prospectus_qa``."""
    args = build_management_parser().parse_args(argv)
    load_env_file()
    config_dir = resolve_config_dir(args.config_dir)
    try:
        if args.command == "data":
            settings = load_settings(config_dir)
            if args.data_command == "manifest-build":
                return _manifest_build(args, config_dir, settings)
            if args.data_command == "verify":
                return _verify(args, config_dir, settings)
            if args.data_command == "ensure":
                return _ensure(args, config_dir, settings)
        if args.command == "registry":
            settings = load_settings(config_dir)
            if args.registry_command == "build":
                return _registry_build(args, config_dir, settings)
        if args.command == "ingest":
            settings = load_settings(config_dir)
            if args.ingest_command == "run":
                return _ingest_run(args, config_dir, settings)
        if args.command == "linking":
            settings = load_settings(config_dir)
            if args.linking_command == "build":
                return _linking_build(args, config_dir, settings)
    except DATA_ERRORS as exc:
        return _fail(exc)
    return 0


def _add_location_args(parser: argparse.ArgumentParser, *, components: bool = False) -> None:
    parser.add_argument("--dataset-dir", type=Path, help="default: dataset.dir from settings")
    parser.add_argument("--manifest", type=Path, help=f"default: <config-dir>/{MANIFEST_FILENAME}")
    if components:
        parser.add_argument(
            "--components",
            help=f"comma-separated subset of {', '.join(COMPONENT_NAMES)} (default: all)",
        )


def _open(args: argparse.Namespace, config_dir: Path, settings: Settings) -> tuple[DatasetManifest, Path, list[str]]:
    """Resolve the manifest, dataset directory and component list from arguments and settings."""
    manifest = DatasetManifest.load(args.manifest or config_dir / MANIFEST_FILENAME)
    dataset_dir = args.dataset_dir or settings.dataset.dir
    components = _parse_components(args.components)
    for name in components:
        manifest.component(name)  # fail early on an unknown name
    return manifest, dataset_dir, components


def _manifest_build(args: argparse.Namespace, config_dir: Path, settings: Settings) -> int:
    manifest = build_manifest(args.dataset_dir or settings.dataset.dir)
    output = args.output or config_dir / MANIFEST_FILENAME
    manifest.dump(output)
    for name in sorted(manifest.components):
        component = manifest.components[name]
        print(f"{name}: {len(component.files)} files, {component.total_size / 1_000_000:.1f} MB")
    print(f"wrote {output}")
    return 0


def _verify(args: argparse.Namespace, config_dir: Path, settings: Settings) -> int:
    manifest, dataset_dir, components = _open(args, config_dir, settings)
    problems = find_problems(manifest, dataset_dir, components)
    if problems:
        for problem in problems:
            print(f"{problem.kind}: [{problem.component}] {problem.path} ({problem.detail})")
        print(f"{len(problems)} file(s) do not match the manifest in {dataset_dir}", file=sys.stderr)
        return 1
    print(f"OK: {len(manifest.select(components))} file(s) match the manifest in {dataset_dir}")
    return 0


def _ensure(args: argparse.Namespace, config_dir: Path, settings: Settings) -> int:
    components = _parse_components(args.components)
    report = ensure_from_settings(
        settings,
        config_dir,
        components,
        dataset_dir=args.dataset_dir,
        manifest_path=args.manifest,
        base_url=args.base_url,
        repair=args.repair,
    )
    where = args.dataset_dir or settings.dataset.dir
    if report.downloaded:
        print(
            f"OK: downloaded {len(report.downloaded)} file(s), "
            f"{report.checked} already present, in {where}"
        )
    else:
        print(f"OK: {report.checked} file(s) already match the manifest in {where}")
    return 0


def _registry_build(args: argparse.Namespace, config_dir: Path, settings: Settings) -> int:
    """Draft registry entries from the cover pages; reviewed entries are kept."""
    ensure_from_settings(settings, config_dir, QA_COMPONENTS, dataset_dir=args.dataset_dir)
    pdf_dir = (args.dataset_dir or settings.dataset.dir) / "pdf"
    if not pdf_dir.is_dir():
        raise ManifestError(f"no pdf directory under {pdf_dir.parent}")
    draft = draft_from_dataset(pdf_dir, cover_pages=args.cover_pages)
    output = args.output or config_dir / REGISTRY_FILENAME
    existing = [] if not output.exists() else load_registry(output).entries
    merged = merge_draft(draft, existing)
    save_registry(merged, output)
    reviewed = sum(entry.reviewed for entry in merged)
    with_type = sum(1 for entry in merged if entry.doc_type)
    print(
        f"{len(draft)} PDF(s) read on their first {args.cover_pages} page(s); "
        f"wrote {len(merged)} entries to {output} "
        f"({with_type} with a document type, {reviewed} reviewed)"
    )
    print("the drafts are not reviewed yet: check config/registry.yaml by hand")
    return 0


def _ingest_run(args: argparse.Namespace, config_dir: Path, settings: Settings) -> int:
    """Run ingestion; the dataset must be present, so ``ensure`` runs first."""
    ensure_from_settings(settings, config_dir, QA_COMPONENTS, dataset_dir=args.dataset_dir)
    doc_ids = [part.strip() for part in args.docs.split(",")] if args.docs else None
    report = run_ingestion(
        settings,
        config_dir,
        doc_ids=doc_ids,
        dataset_dir=args.dataset_dir,
        kb_path=args.kb,
        work_dir=args.work_dir,
        report_path=args.report,
        force=args.force,
    )
    for line in report.summary_lines():
        print(line)
    print(f"report: {args.report or settings.ingest.report_path}")
    return 0 if report.complete else 1


def _linking_build(args: argparse.Namespace, config_dir: Path, settings: Settings) -> int:
    """Derive ground tables and draft issuer links; reviewed links are kept.

    The dataset must be present, so the ``db`` component is ensured first; the
    database is only ever read (``mode=ro``).
    """
    ensure_from_settings(
        settings, config_dir, ["db"], dataset_dir=args.dataset_dir, manifest_path=args.manifest
    )
    db_path = (args.dataset_dir or settings.dataset.dir) / DATASET_DB_RELATIVE
    if not db_path.exists():
        raise ManifestError(f"no dataset database at {db_path}")
    registry_path = args.registry or config_dir / REGISTRY_FILENAME
    registry = load_registry(registry_path) if Path(registry_path).exists() else Registry([])
    links_dir = args.links_dir or settings.linking.ground_tables_dir
    tables = build_ground_tables(db_path, links_dir)
    draft, report = draft_links(registry, tables)
    output = args.output or config_dir / ENTITY_LINKS_FILENAME
    existing = load_entity_links(output).entries if output.exists() else []
    merged = merge_link_draft(draft, existing)
    save_entity_links(merged, output)
    reviewed = sum(entry.reviewed for entry in merged)
    print(
        f"{len(registry.entries)} issuer(s) matched against {len(tables.stocks)} stock code(s): "
        f"{len(report.resolved)} linked, {len(report.ambiguous)} ambiguous, {len(report.not_found)} not found"
    )
    for link in report.ambiguous:
        options = ", ".join(f"{candidate.code} {candidate.name}" for candidate in link.candidates)
        print(f"ambiguous: {link.doc_id} {link.issuer_full} -> {options}")
    for link in report.not_found:
        print(f"not found: {link.doc_id} {link.issuer_full} ({link.note})")
    print(f"wrote {len(merged)} entries to {output} ({reviewed} reviewed); ground tables in {links_dir}")
    if reviewed < len(merged):
        print("the drafts are not reviewed yet: check config/entity_links.yaml by hand")
    return 0


def ensure_from_settings(
    settings: Settings,
    config_dir: Path,
    components: list[str],
    *,
    dataset_dir: Path | None = None,
    manifest_path: Path | None = None,
    base_url: str | None = None,
    repair: bool = False,
) -> EnsureReport:
    """Make ``components`` of the dataset satisfy the manifest, downloading what is missing."""
    manifest = DatasetManifest.load(manifest_path or config_dir / MANIFEST_FILENAME)
    for name in components:
        manifest.component(name)  # fail early on an unknown name
    return ensure_data(
        manifest,
        dataset_dir or settings.dataset.dir,
        components,
        downloader=make_downloader(),
        base_url=base_url or settings.dataset.base_url,
        repair=repair,
        log=lambda message: print(message, file=sys.stderr),
    )


def _parse_components(value: str | None) -> list[str]:
    if not value:
        return list(COMPONENT_NAMES)
    names = [name.strip() for name in value.split(",") if name.strip()]
    if not names:
        raise ManifestError("no dataset component given")
    return names
