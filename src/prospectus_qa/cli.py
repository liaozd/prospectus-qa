"""Command-line interfaces.

``run.py`` is the entry point required by the assignment::

    python run.py --input questions.jsonl --output answers.jsonl

Management commands run as ``python -m prospectus_qa <command>``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path

from prospectus_qa.agent import (
    AnswerError,
    answer_batch,
    build_roles,
    check_discipline,
    read_answers,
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
from prospectus_qa.agent.roles import (
    BOOLEAN_VARIANTS,
    DEFAULT_VARIANTS,
    RETRIEVAL_MODES,
    VARIANT_NAMES,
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
from prospectus_qa.eval.gold import DATABASE_ROUTES, GoldError, GoldItem, load_gold
from prospectus_qa.eval.metrics import Report, compare_reports, evaluate, format_comparison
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
from prospectus_qa.runinfo import (
    GoldFileInfo,
    KnowledgeBaseInfo,
    RunMetadataError,
    build_run_metadata,
    evaluation_record,
    file_digest,
    load_run_metadata,
    run_metadata_path,
    utc_now,
    write_run_metadata,
)
from prospectus_qa.storage import KnowledgeBase

# Everything a command reports as one readable error line instead of a traceback.
DATA_ERRORS = (ManifestError, DataError, DownloadError)
MANAGEMENT_ERRORS = (*DATA_ERRORS, ModelConfigError, GoldError, AnswerError, RunMetadataError)
"""What ``python -m prospectus_qa`` reports on one line: data, model configuration,
a broken gold line, a broken answers line, a broken run metadata file."""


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
    parser.add_argument(
        "--variant",
        action="append",
        metavar="NAME=VALUE",
        help=(
            "turn an ablation switch for this run, repeatable: "
            f"{'/'.join(BOOLEAN_VARIANTS)}=on|off, retrieval={'|'.join(RETRIEVAL_MODES)}"
        ),
    )
    parser.add_argument(
        "--traces",
        type=Path,
        help="directory for the per-question traces (default: next to the ingest report)",
    )
    return parser


# The QA pipeline answers from the knowledge base, which is built from the PDFs,
# so it needs only this component of the dataset. With routing enabled it also
# reads the dataset database (read-only) for the sql and hybrid routes.
QA_COMPONENTS = ["docs"]


def main(argv: list[str] | None = None) -> int:
    """Run the QA pipeline. Entry point for ``run.py`` and the ``prospectus-qa`` script.

    The answers are followed by their run metadata (``answers.run.json``): the
    profile, the models, the configuration digests and the code version, so a
    report on these answers can say what produced them.
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        variants = parse_variants(args.variant)
    except ValueError as exc:
        parser.error(str(exc))
    load_env_file()
    started_at = utc_now()
    config_dir = resolve_config_dir()
    settings = load_settings(config_dir)
    kb_path = settings.ingest.kb_path
    traces = Path(args.traces) if args.traces else settings.ingest.report_path.parent / "traces"
    try:
        components = list(QA_COMPONENTS)
        if args.routing == "auto":
            components.append("db")
        ensure_from_settings(settings, config_dir, components)
        if not kb_path.exists():
            raise DataError(f"no knowledge base at {kb_path}; run `python -m prospectus_qa ingest run` first")
        models = ModelsConfig.load(config_dir / MODELS_FILENAME)
        profile_name = models.selected(args.profile)
        profile = models.profile(profile_name)
        registry = Registry([])
        registry_path = config_dir / REGISTRY_FILENAME
        if registry_path.exists():
            registry = load_registry(registry_path)
        clients = ModelClients(profile, models.decode)
        roles = build_roles(clients, routing=args.routing, variants=variants)
        questions = read_questions(Path(args.input))
        dataset_db = settings.dataset.dir / DATASET_DB_RELATIVE
        links_path = config_dir / ENTITY_LINKS_FILENAME
        links = load_entity_links(links_path) if links_path.exists() else None
        # A run that is interrupted must not leave its old answers described by
        # an old record: the sidecar goes first and comes back with the answers.
        run_metadata_path(Path(args.output)).unlink(missing_ok=True)
        with KnowledgeBase(kb_path) as kb:
            answers = asyncio.run(
                answer_batch(kb, registry, roles, questions, traces_dir=traces, dataset_db=dataset_db, links=links)
            )
            kb_counts = kb.counts()
        for answer in answers:
            try:
                check_discipline(answer)
            except AnswerError as exc:
                answer.answer_type = "refusal"
                answer.answer = f"回答未通过输出纪律检查（{exc}），为避免误导拒绝作答。"
                answer.citations = []
        write_answers(Path(args.output), answers)
        sidecar = run_metadata_path(Path(args.output))
        write_run_metadata(
            sidecar,
            build_run_metadata(
                profile_name=profile_name,
                models=models,
                routing=args.routing,
                variants={**DEFAULT_VARIANTS, **variants},
                questions_path=Path(args.input),
                question_count=len(questions),
                output_path=Path(args.output),
                traces_dir=traces,
                config_dir=config_dir,
                knowledge_base=kb_path,
                kb_counts=kb_counts,
                answer_types=dict(Counter(answer.answer_type for answer in answers)),
                routes=dict(Counter(answer.route for answer in answers)),
                started_at=started_at,
            ),
        )
        refused = sum(a.answer_type == "refusal" for a in answers)
        print(
            f"answered {len(answers)} question(s) ({refused} refusals); "
            f"traces: {traces}; run metadata: {sidecar}"
        )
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
    ingest_run.add_argument(
        "--chunk-pages",
        type=int,
        metavar="N",
        help=(
            "parse in page ranges of N instead of one run per document; each range is cached, "
            "so a rerun only re-parses missing ranges (default size: ingest.chunk_pages)"
        ),
    )
    ingest_run.add_argument(
        "--timeout",
        type=float,
        metavar="SECONDS",
        help="how long one mineru-kit run gets before the document is retried in chunks",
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

    evaluate = commands.add_parser(
        "evaluate", help="score an answers JSONL against the gold set and print the report"
    )
    evaluate.add_argument("--config-dir", type=Path, help="directory holding settings.yaml (default: config)")
    evaluate.add_argument("--answers", required=True, type=Path, help="the answers JSONL to score")
    evaluate.add_argument(
        "--gold-dir", type=Path, help="directory of gold subsets, one <subset>.jsonl each (default: questions/gold)"
    )
    evaluate.add_argument(
        "--subset", help="comma-separated gold subsets to score (default: every *.jsonl of the gold directory)"
    )
    evaluate.add_argument("--kb", type=Path, help="knowledge base for the citation check (default: ingest.kb_path)")
    evaluate.add_argument(
        "--dataset-db", type=Path, help="dataset database for the SQL provenance replay (default: dataset.dir)"
    )
    evaluate.add_argument(
        "--prices", type=Path, help="price table YAML for the cost metric (default: <config-dir>/prices.yaml)"
    )
    evaluate.add_argument(
        "--model",
        help="model whose price row bills the tokens (default: the chat model of the run metadata)",
    )
    evaluate.add_argument("-o", "--output", type=Path, help="write the report JSON here instead of stdout only")

    compare = commands.add_parser(
        "compare", help="score named variants side by side and print them in one table"
    )
    compare.add_argument("--config-dir", type=Path, help="directory holding settings.yaml (default: config)")
    compare.add_argument(
        "--variant",
        action="append",
        required=True,
        metavar="NAME=ANSWERS_JSONL",
        help="a variant and the answers file it produced, repeatable (at least two)",
    )
    compare.add_argument(
        "--gold-dir", type=Path, help="directory of gold subsets, one <subset>.jsonl each (default: questions/gold)"
    )
    compare.add_argument(
        "--subset", help="comma-separated gold subsets to score (default: every *.jsonl of the gold directory)"
    )
    compare.add_argument("--kb", type=Path, help="knowledge base for the citation check (default: ingest.kb_path)")
    compare.add_argument(
        "--dataset-db", type=Path, help="dataset database for the SQL provenance replay (default: dataset.dir)"
    )
    compare.add_argument(
        "--prices", type=Path, help="price table YAML for the cost metric (default: <config-dir>/prices.yaml)"
    )
    compare.add_argument(
        "--model",
        help="model whose price row bills the tokens (default: each run's chat model)",
    )
    compare.add_argument(
        "-o", "--output", type=Path, help="write the comparison JSON (and a .md table) here instead of stdout only"
    )

    questions = commands.add_parser(
        "questions", help="write the gold set's questions as the input run.py takes"
    )
    questions.add_argument(
        "--gold-dir", type=Path, help="directory of gold subsets, one <subset>.jsonl each (default: questions/gold)"
    )
    questions.add_argument(
        "--subset", help="comma-separated gold subsets to export (default: every *.jsonl of the gold directory)"
    )
    questions.add_argument(
        "--ids",
        help="comma-separated question_id values to export, e.g. s31,s37 (default: every question of the subsets)",
    )
    questions.add_argument("--config-dir", type=Path, help="directory holding settings.yaml (default: config)")
    questions.add_argument("-o", "--output", type=Path, help="write here instead of stdout")

    profile = commands.add_parser("profile", help="print the model profile in effect")
    profile.add_argument("--config-dir", type=Path, help="directory holding settings.yaml (default: config)")
    profile.add_argument("--profile", help="override the active model profile in config/models.yaml")
    return parser


def manage_main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m prospectus_qa``."""
    args = build_management_parser().parse_args(argv)
    load_env_file()
    # Every command may take --config-dir; one that does not declare it still works.
    config_dir = resolve_config_dir(getattr(args, "config_dir", None))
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
        if args.command == "evaluate":
            settings = load_settings(config_dir)
            return _evaluate(args, config_dir, settings)
        if args.command == "compare":
            settings = load_settings(config_dir)
            return _compare(args, config_dir, settings)
        if args.command == "questions":
            return _questions(args)
        if args.command == "profile":
            return _profile(args, config_dir)
    except MANAGEMENT_ERRORS as exc:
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
        chunk_pages=args.chunk_pages,
        timeout=args.timeout,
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


def parse_variants(values: list[str] | None) -> dict[str, bool | str]:
    """``NAME=VALUE`` flags as ``build_roles`` takes them.

    The two switches take on/off (true/false too); ``retrieval`` takes the
    name of a search channel, and a channel that does not exist yet is
    refused here, before the dataset is touched.
    """
    switches = {"on": True, "off": False, "true": True, "false": False}
    variants: dict[str, bool | str] = {}
    for value in values or []:
        name, separator, setting = value.partition("=")
        name, setting = name.strip(), setting.strip()
        if not separator or not name or not setting:
            raise ValueError(f"--variant expects NAME=VALUE, got {value!r}")
        if name not in VARIANT_NAMES:
            raise ValueError(f"unknown variant {name!r}; known: {', '.join(VARIANT_NAMES)}")
        if name in BOOLEAN_VARIANTS:
            if setting.lower() not in switches:
                raise ValueError(f"variant {name} is a switch: use on or off, got {setting!r}")
            variants[name] = switches[setting.lower()]
        elif setting not in RETRIEVAL_MODES:
            raise ValueError(
                f"retrieval={setting} needs the vector index (task 4.11, deferred); "
                f"available: {', '.join(RETRIEVAL_MODES)}"
            )
        else:
            variants[name] = setting
    return variants


def _profile(args: argparse.Namespace, config_dir: Path) -> int:
    """Print the profile in effect: --profile, then $PROSPECTUS_QA_LLM_PROFILE, then models.yaml."""
    print(ModelsConfig.load(config_dir / MODELS_FILENAME).selected(args.profile))
    return 0


def _questions(args: argparse.Namespace) -> int:
    """The gold set's questions as ``run.py`` input.

    The gold files are the one source of evaluation questions: deriving the
    input from them leaves no second copy to drift. ``--ids`` narrows the
    export to a focused smoke without touching the gold files.
    """
    gold_dir = args.gold_dir or Path("questions/gold")
    items, _ = _load_gold(gold_dir, _parse_subsets(args.subset))
    wanted = _parse_subsets(getattr(args, "ids", None))
    if wanted is not None:
        known = {item.question_id for item in items}
        unknown = [name for name in wanted if name not in known]
        if unknown:
            raise ManifestError(f"no gold question with id: {', '.join(unknown)}")
        items = [item for item in items if item.question_id in set(wanted)]
    lines = [
        json.dumps({"question_id": item.question_id, "question": item.question}, ensure_ascii=False) + "\n"
        for item in items
    ]
    if not args.output:
        sys.stdout.writelines(lines)
        return 0
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("".join(lines), encoding="utf-8")
    print(f"wrote {len(lines)} question(s) from {gold_dir} to {output}")
    return 0


def _evaluate(args: argparse.Namespace, config_dir: Path, settings: Settings) -> int:
    """Score answers against the gold set; the report goes to stdout and --output."""
    gold_dir = args.gold_dir or Path("questions/gold")
    gold, files = _load_gold(gold_dir, _parse_subsets(args.subset))
    answers_path = Path(args.answers)
    if not answers_path.is_file():
        raise ManifestError(f"no answers file at {answers_path}")
    kb_path = args.kb or settings.ingest.kb_path
    kb = _open_kb(kb_path)
    try:
        prices_path = args.prices or config_dir / "prices.yaml"
        database = _dataset_db(args, settings, gold)
        report = _score(answers_path, gold, kb, prices_path, args.model, database)
        report.evaluation = _evaluation_record(files, gold, kb, kb_path, prices_path, args.model, database)
        payload = json.dumps(report.as_dict(), ensure_ascii=False, indent=2, default=str)
    finally:
        if kb is not None:
            kb.close()
    print(payload)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")
        print(f"report: {args.output}", file=sys.stderr)
    overall = report.overall
    print(
        f"{overall.count} question(s) scored; "
        f"number {overall.number_correct}/{overall.number_total}, "
        f"list f1 {overall.list_f1}, "
        f"citations {overall.citations_correct}/{overall.citations_total}, "
        f"refusals {overall.refused}",
        file=sys.stderr,
    )
    return 0


def _compare(args: argparse.Namespace, config_dir: Path, settings: Settings) -> int:
    """Score named variants against one gold set and print them side by side."""
    variants = _named_answers(args.variant)
    gold_dir = args.gold_dir or Path("questions/gold")
    gold, files = _load_gold(gold_dir, _parse_subsets(args.subset))
    kb_path = args.kb or settings.ingest.kb_path
    kb = _open_kb(kb_path)
    try:
        prices_path = args.prices or config_dir / "prices.yaml"
        database = _dataset_db(args, settings, gold)
        record = _evaluation_record(files, gold, kb, kb_path, prices_path, args.model, database)
        reports: dict[str, Report] = {}
        for name, answers_path in variants:
            reports[name] = _score(answers_path, gold, kb, prices_path, args.model, database)
            reports[name].evaluation = record
        rows = compare_reports(reports)
    finally:
        if kb is not None:
            kb.close()
    table = format_comparison(rows)
    print(table, end="")
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"evaluation": record, "variants": rows}, ensure_ascii=False, indent=2)
        args.output.write_text(payload + "\n", encoding="utf-8")
        markdown = args.output.with_suffix(".md")
        markdown.write_text(table, encoding="utf-8")
        print(f"comparison: {args.output} and {markdown}", file=sys.stderr)
    print(f"compared {len(variants)} variant(s) against {len(gold)} gold question(s)", file=sys.stderr)
    for name, row in rows.items():
        if row["unmatched_gold"] or row["unmatched_answers"]:
            print(
                f"variant {name}: {row['unmatched_gold']} gold question(s) unanswered, "
                f"{row['unmatched_answers']} answer(s) without gold",
                file=sys.stderr,
            )
    return 0


def _load_gold(gold_dir: Path, subsets: list[str] | None) -> tuple[list[GoldItem], list[tuple[str, Path]]]:
    """The gold of the chosen subsets, with the ``(subset, path)`` files it came from."""
    files = _gold_files(Path(gold_dir), subsets)
    items: list[GoldItem] = []
    origin: dict[str, Path] = {}
    for name, path in files:
        for item in load_gold(path, subset=name):
            if item.question_id in origin:
                raise GoldError(
                    f"{path}: question_id {item.question_id!r} is already in {origin[item.question_id]}"
                )
            origin[item.question_id] = path
            items.append(item)
    return items, files


def _gold_files(gold_dir: Path, subsets: list[str] | None) -> list[tuple[str, Path]]:
    """``(subset, path)`` of the gold: the named subsets, else every ``*.jsonl`` of the directory.

    A gold directory is a set of subsets, one file each named by its stem, so a
    new subset is picked up without a code change.
    """
    if subsets:
        files = [(name, gold_dir / f"{name}.jsonl") for name in subsets]
        missing = [str(path) for _, path in files if not path.is_file()]
        if missing:
            raise ManifestError(f"no gold file for subset: {', '.join(missing)}")
        return files
    files = [(path.stem, path) for path in sorted(gold_dir.glob("*.jsonl"))]
    if not files:
        raise ManifestError(f"no gold files under {gold_dir}")
    return files


def _parse_subsets(value: str | None) -> list[str] | None:
    """``a,b`` → ``["a", "b"]``; nothing given → None, meaning every subset."""
    if not value or not value.strip():
        return None
    return [name.strip() for name in value.split(",") if name.strip()]


def _named_answers(values: list[str]) -> list[tuple[str, Path]]:
    """``NAME=ANSWERS_JSONL`` flags → ``(variant, answers path)``: names unique, files present."""
    named: list[tuple[str, Path]] = []
    for value in values:
        name, separator, raw = value.partition("=")
        name, path = name.strip(), Path(raw.strip())
        if not separator or not name or not path.name:
            raise ManifestError(f"--variant expects NAME=ANSWERS_JSONL, got {value!r}")
        if not path.is_file():
            raise ManifestError(f"no answers file at {path}")
        named.append((name, path))
    names = [name for name, _ in named]
    duplicated = sorted({name for name in names if names.count(name) > 1})
    if duplicated:
        raise ManifestError(f"a variant is named twice: {', '.join(duplicated)}")
    if len(named) < 2:
        raise ManifestError("compare needs at least two --variant NAME=ANSWERS_JSONL")
    return named


def _open_kb(kb_path: Path):
    """The knowledge base for the citation check, or None (with a note) when there is none."""
    if not Path(kb_path).exists():
        print(f"note: no knowledge base at {kb_path}; the citation check is skipped", file=sys.stderr)
        return None
    return KnowledgeBase(kb_path)


def _dataset_db(args: argparse.Namespace, settings: Settings, gold: list[GoldItem]) -> Path | None:
    """The dataset database for the SQL provenance replay, or None with a note.

    Only gold on a database route needs it: a document-only gold set is scored
    in full without any database.
    """
    path = Path(args.dataset_db) if getattr(args, "dataset_db", None) else settings.dataset.dir / DATASET_DB_RELATIVE
    if path.is_file():
        return path
    if not any(item.route in DATABASE_ROUTES for item in gold):
        return None
    print(
        f"note: no dataset database at {path}; the SQL provenance of database questions is not judged",
        file=sys.stderr,
    )
    return None


def _score(
    answers_path: Path, gold: list[GoldItem], kb, prices_path: Path, model: str | None, dataset_db: Path | None
) -> Report:
    """Score one answers file, attaching the run metadata found next to it."""
    run = _run_metadata_of(answers_path)
    # Without a named model the tokens are billed at the chat model the run says it used.
    priced_model = model or (run["chat"]["model"] if run else None)
    report = evaluate(
        read_answers(answers_path), gold, kb=kb, prices=prices_path, model=priced_model, dataset_db=dataset_db
    )
    report.run = run
    return report


def _run_metadata_of(answers_path: Path) -> dict | None:
    """The run metadata beside an answers file as a dict; absent is a note, not an error."""
    sidecar = run_metadata_path(answers_path)
    if not sidecar.is_file():
        print(
            f"note: no run metadata at {sidecar}; the report cannot say which profile, "
            "models and code produced these answers",
            file=sys.stderr,
        )
        return None
    return load_run_metadata(sidecar).model_dump(mode="json")


def _evaluation_record(
    files, gold: list[GoldItem], kb, kb_path: Path, prices_path: Path, model, dataset_db: Path | None = None
) -> dict:
    """How this scoring pass was done, with each gold file's digest and reviewed share."""
    infos = []
    for name, path in files:
        of_file = [item for item in gold if item.subset == name]
        infos.append(
            GoldFileInfo(
                path=str(path),
                sha256=file_digest(path),
                items=len(of_file),
                reviewed=sum(item.reviewed for item in of_file),
            )
        )
    record = evaluation_record(
        gold=infos,
        knowledge_base=KnowledgeBaseInfo.of(kb_path, kb.counts()) if kb is not None else None,
        prices_path=prices_path if Path(prices_path).is_file() else None,
        priced_model=model,
        dataset_db_path=str(dataset_db) if dataset_db else None,
    )
    return record.model_dump(mode="json")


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
