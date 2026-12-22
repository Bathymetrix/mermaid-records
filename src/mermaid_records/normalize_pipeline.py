# SPDX-License-Identifier: MIT

"""End-to-end normalization pipeline helpers."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Callable

from . import __version__
from .assemble_log_sources import LogSource, PreparedLog, group_log_sources
from .decode_bin import BinDecodeConfig, decode_bin_sources
from .discover_inputs import (
    discover_explicit_inputs,
    group_paths,
    instrument_names_from_vit,
    iter_raw_inputs,
    select_authoritative_sources,
    select_instrument_sources,
)
from .format_datetime import utc_now
from .hash_sources import source_sha256
from .store_manifests import (
    IncompleteLogState,
    begin_instrument_run,
    build_outputs_manifest,
    finalize_instrument_run,
    latest_outputs_manifest,
    latest_source_state,
    output_dir_contains_manifests,
    record_pruned_sources,
    write_normalization_manifest,
)
from .normalize_log import output_filenames as log_output_filenames
from .normalize_log import LogJsonlSummary
from .normalize_log import write_log_jsonl_families
from .normalize_mer import output_filenames as mer_output_filenames
from .normalize_mer import write_mer_jsonl_families
from .parse_instrument_name import (
    InstrumentName,
    maybe_parse_instrument_name,
    parse_instrument_name,
)
from .plan_normalization import (
    ExecutionMode,
    FileDiff,
    InstrumentRunSummary,
    PlannedInstrumentRun,
    has_kind,
    plan_instrument,
    previous_outputs_by_instrument_id,
    source_problem,
)

type ProgressCallback = Callable[[str], None]


@dataclass(slots=True)
class NormalizationPipelineSummary:
    """Aggregate summary for one normalization pipeline run."""

    mode: ExecutionMode
    input_root: str | None
    input_files: list[str]
    output_dir: str
    processed_instruments: list[InstrumentRunSummary]
    metrics: RunMetrics

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-serializable summary payload."""

        return asdict(self)


@dataclass(slots=True)
class DryRunSummary:
    """Aggregate dry-run planning summary."""

    mode: ExecutionMode
    input_root: str | None
    input_files: list[str]
    output_dir: str
    instruments: list[dict[str, object]]
    metrics: RunMetrics

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-serializable summary payload."""

        return asdict(self)


@dataclass(slots=True)
class RunMetrics:
    """Aggregate counts for CLI end-of-run summaries."""

    raw_files_processed: int = 0
    raw_files_new: int = 0
    raw_files_changed: int = 0
    raw_files_removed: int = 0
    instruments_append: int = 0
    instruments_rewrite: int = 0
    instruments_noop: int = 0
    log_instruments_append: int = 0
    log_instruments_rewrite: int = 0
    log_instruments_noop: int = 0
    mer_instruments_append: int = 0
    mer_instruments_rewrite: int = 0
    mer_instruments_noop: int = 0
    log_records_written: int = 0
    log_records_removed: int = 0
    mer_records_written: int = 0
    mer_records_removed: int = 0
    malformed_log_lines: int = 0
    skipped_log_files: int = 0
    malformed_mer_blocks: int = 0
    skipped_mer_files: int = 0
    bin_files_decoded: int = 0
    preflight_mode: str | None = None
    log_family_source_line_counts: dict[str, int] = field(default_factory=dict)
    log_ordinary_lines_examined: int = 0
    log_source_line_assignments: int = 0
    log_duplicate_assignments: int = 0
    log_missing_assignments: int = 0
    empty_bin_files: int = 0
    incomplete_log_sources: int = 0


def run_normalization_pipeline(
    input_root: Path | None = None,
    *,
    output_dir: Path,
    config: BinDecodeConfig | None = None,
    input_files: list[Path] | None = None,
    instrument_serial: str | None = None,
    dry_run: bool = False,
    force_rewrite: bool = False,
    progress: ProgressCallback | None = None,
    generation_command: str | None = None,
) -> NormalizationPipelineSummary | DryRunSummary:
    """Run the normalization pipeline in stateful or stateless mode."""

    _emit_progress(progress, "Starting normalization")
    # Cached row digests must not outlive a normalization run when sources change.
    source_sha256.cache_clear()
    mode = _detect_mode(input_root=input_root, input_files=input_files)
    if instrument_serial is not None and mode != "stateful":
        raise ValueError("instrument_serial requires stateful input_root mode")
    if mode == "stateful":
        assert input_root is not None
        target = parse_instrument_name(instrument_serial) if instrument_serial is not None else None
        grouped_sources, previous_outputs, serial_map = _discover_stateful(
            input_root, output_dir, target, progress,
        )
    else:
        assert input_files is not None
        if output_dir_contains_manifests(output_dir):
            raise ValueError(
                "stateless mode cannot write into an output directory that already contains manifests"
            )
        _emit_progress(progress, f"Discovering explicit input files ({len(input_files)})")
        grouped_sources = discover_explicit_inputs(input_files)
        previous_outputs = {}
        serial_map = {}

    if not dry_run:
        output_dir.mkdir(parents=True, exist_ok=True)
    metrics = RunMetrics(preflight_mode=config.preflight_mode if config else None)
    plans: list[PlannedInstrumentRun] = []
    for group_key in sorted(grouped_sources.keys() | previous_outputs.keys()):
        plan = plan_instrument(
            group_key=group_key,
            current_sources=grouped_sources.get(group_key, []),
            previous_output_dir=previous_outputs.get(group_key),
            serial_map=serial_map,
            input_root=input_root,
            output_dir=output_dir,
            config=config,
            dry_run=dry_run,
            force_rewrite=force_rewrite,
        )
        plans.append(plan)
        _accumulate_diff_metrics(metrics, plan.input_file_diffs)
        _accumulate_action_metrics(metrics, plan.summary)

    input_root_text = input_root.as_posix() if input_root is not None else None
    input_file_names = [path.as_posix() for path in sorted(input_files or [])]
    if dry_run:
        for plan in plans:
            _accumulate_planned_log_metrics(metrics, plan)
        _emit_progress(progress, "Dry-run planning complete")
        return DryRunSummary(
            mode=mode,
            input_root=input_root_text,
            input_files=input_file_names,
            output_dir=output_dir.as_posix(),
            instruments=[_dry_run_instrument_payload(plan) for plan in plans],
            metrics=metrics,
        )

    for plan in plans:
        _execute_instrument(
            plan, input_root=input_root, config=config,
            force_rewrite=force_rewrite, progress=progress, metrics=metrics,
        )
    write_normalization_manifest(
        output_root=output_dir, input_root=input_root, generation_command=generation_command,
    )
    return NormalizationPipelineSummary(
        mode=mode,
        input_root=input_root_text,
        input_files=input_file_names,
        output_dir=output_dir.as_posix(),
        processed_instruments=[plan.summary for plan in plans],
        metrics=metrics,
    )


def _discover_stateful(
    input_root: Path, output_dir: Path, target: InstrumentName | None,
    progress: ProgressCallback | None,
) -> tuple[dict[str, list[Path]], dict[str, Path], dict[str, InstrumentName]]:
    """Select authoritative current inputs and matching prior instrument outputs."""
    _emit_progress(progress, f"Discovering inputs under {input_root}")
    serial_map = instrument_names_from_vit(input_root)
    discovered = list(iter_raw_inputs(input_root, sort=True))
    if target is not None:
        _emit_progress(progress, f"Selecting instrument serial {target.serial}")
        discovered = select_instrument_sources(
            discovered, target=target, input_root=input_root, serial_map=serial_map,
        )
        serial_map[target.raw_file_prefix] = target
    grouped = {
        key: select_authoritative_sources(paths)
        for key, paths in group_paths(discovered, serial_map=serial_map).items()
    }
    if not grouped and target is None:
        _emit_progress(
            progress,
            f"WARNING: no expected source files found under {input_root} (expected .BIN, .LOG, or .MER)",
        )
    previous = (
        previous_outputs_by_instrument_id(output_dir, serial_map=serial_map)
        if output_dir.exists() else {}
    )
    if target is not None:
        canonical = output_dir / target.serial
        previous_dir = canonical if latest_source_state(canonical) is not None else (
            previous.get(target.serial) or previous.get(target.raw_file_prefix)
        )
        if previous_dir is not None and previous_dir.name != target.serial:
            previous_name = maybe_parse_instrument_name(previous_dir.name)
            if previous_name is not None and previous_name.serial != target.serial:
                previous_dir = None
        previous = {target.serial: previous_dir} if previous_dir is not None else {}
        if not grouped and not previous:
            raise ValueError(f"Instrument serial not found under input root: {target.serial}")
    return grouped, previous, serial_map


@dataclass(slots=True)
class RunIssues:
    """Recoverable issues for one instrument, written with the stateful manifest."""

    run_id: str | None = None
    malformed_log_lines: list[dict[str, object]] = field(default_factory=list)
    skipped_log_files: list[dict[str, object]] = field(default_factory=list)
    incomplete_log_sources: list[IncompleteLogState] = field(default_factory=list)
    malformed_mer_blocks: list[dict[str, object]] = field(default_factory=list)
    skipped_mer_files: list[dict[str, object]] = field(default_factory=list)


def _execute_instrument(
    plan: PlannedInstrumentRun,
    *,
    input_root: Path | None,
    config: BinDecodeConfig | None,
    force_rewrite: bool,
    progress: ProgressCallback | None,
    metrics: RunMetrics,
) -> None:
    """Execute one plan and persist run diagnostics in stateful mode."""
    stateful = input_root is not None
    summary = plan.summary
    output_dir = plan.instrument_output_dir
    _emit_progress(progress, f"Processing instrument {summary.instrument_id}")
    previous_outputs = latest_outputs_manifest(output_dir) if stateful else None
    if force_rewrite or (not stateful and _overall_instrument_action(summary) == "rewrite"):
        _remove_package_owned_outputs(output_dir)
    _ensure_canonical_instrument_layout(
        instrument_output_dir=output_dir,
        include_state_files=stateful,
        instrument_serial=summary.instrument_serial,
    )
    _reset_preflight_status(output_dir)
    issues = RunIssues()
    context = None
    if stateful:
        record_pruned_sources(
            instrument_output_dir=output_dir,
            instrument_id=summary.instrument_id,
            instrument_serial=summary.instrument_serial,
            removed_sources=plan.log_diff["removed"] + plan.mer_diff["removed"],
        )
        context = begin_instrument_run(
            instrument_output_dir=output_dir,
            input_root=input_root,
            raw_source_paths=plan.current_sources,
            config=config if has_kind(plan.current_sources, "bin") else None,
            normalization_version=__version__,
            instrument_serial=summary.instrument_serial,
        )
        issues.run_id = context.run_id
    error = None
    try:
        log_summary = _execute_log_family(
            plan, config=config, progress=progress, issues=issues, metrics=metrics,
        )
        _execute_mer_family(plan, progress=progress, issues=issues)
    except BaseException as exc:
        error = exc
        raise
    finally:
        if stateful or error is None:
            _ensure_canonical_instrument_layout(
                instrument_output_dir=output_dir,
                include_state_files=stateful,
                instrument_serial=summary.instrument_serial,
            )
        if context is not None:
            _emit_progress(progress, f"Writing manifests for instrument {summary.instrument_id}")
            for row in plan.input_file_diffs:
                row["run_id"] = issues.run_id
            finalize_instrument_run(
                context=context,
                preflight_mode=config.preflight_mode if config and has_kind(plan.current_sources, "bin") else None,
                error=error,
                input_file_diffs=_public_diff_rows(plan.input_file_diffs),
                malformed_log_lines=issues.malformed_log_lines,
                skipped_log_files=issues.skipped_log_files,
                incomplete_log_sources=issues.incomplete_log_sources,
                malformed_mer_blocks=issues.malformed_mer_blocks,
                skipped_mer_files=issues.skipped_mer_files,
            )
    _accumulate_issue_metrics(
        metrics,
        malformed_log_lines=issues.malformed_log_lines,
        skipped_log_files=issues.skipped_log_files,
        malformed_mer_blocks=issues.malformed_mer_blocks,
        skipped_mer_files=issues.skipped_mer_files,
    )
    _accumulate_output_metrics(
        metrics,
        previous_outputs=previous_outputs,
        current_outputs=build_outputs_manifest(output_dir),
        log_action=summary.log_action,
        mer_action=summary.mer_action,
        log_summary=log_summary,
    )


def _execute_log_family(
    plan: PlannedInstrumentRun, *, config: BinDecodeConfig | None,
    progress: ProgressCallback | None, issues: RunIssues, metrics: RunMetrics,
) -> LogJsonlSummary | None:
    """Prepare authoritative LOG sources, write the families, and publish the staged files."""
    summary = plan.summary
    instrument_output_dir = plan.instrument_output_dir
    instrument_id = summary.instrument_id
    instrument_serial = summary.instrument_serial
    action = summary.log_action
    fail_on_malformed = summary.mode == "stateless"
    log_paths, bin_paths, fragment_paths = (
        plan.paths_to_process(kind)
        for kind in ("log", "bin", "fragment")
    )
    missing_fragment_paths = plan.missing_fragment_paths
    output_filenames = log_output_filenames(instrument_serial)
    destinations = [instrument_output_dir / filename for filename in output_filenames.values()]
    if action == "noop":
        return None
    sources = group_log_sources(log_paths + bin_paths + fragment_paths)
    if action == "rewrite" and not sources:
        _remove_paths(destinations)
        return None
    if not sources:
        return None
    if bin_paths and config is None:
        raise ValueError("decoder config is required when BIN inputs are present")

    _emit_progress(progress, f"Normalizing LOG for instrument {instrument_id}")
    instrument_output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mermaid-log-family-") as tmpdir:
        temp_dir = Path(tmpdir)
        prepared_logs: list[PreparedLog] = []
        bin_sources: list[LogSource] = []

        def report_incomplete(source: LogSource, error: str) -> None:
            message = f"Incomplete LOG/BIN source {source.path}: {error}"
            if fail_on_malformed:
                raise ValueError(message)
            issue: IncompleteLogState = {
                "source_file": source.path.as_posix(),
                "parts": [part.as_posix() for part in source.parts],
                "error": error,
            }
            if source.path in missing_fragment_paths:
                issue["missing_parts"] = [part.as_posix() for part in missing_fragment_paths[source.path]]
            issues.incomplete_log_sources.append(issue)
            issues.skipped_log_files.append({
                **issue,
                "run_id": issues.run_id,
                "instrument_id": instrument_id,
                "instrument_serial": instrument_serial,
                "skipped_at": utc_now(),
            })
            metrics.incomplete_log_sources += 1
            print(f"WARNING: {message}", file=sys.stderr)

        for index, source in enumerate(sources):
            problem = source_problem(source, missing_fragment_paths)
            if problem:
                report_incomplete(source, problem)
                continue
            if source.path.suffix.upper() == ".BIN":
                if not any(part.stat().st_size for part in source.parts):
                    metrics.empty_bin_files += 1
                    print(f"WARNING: Empty BIN source {source.path}", file=sys.stderr)
                    continue
                bin_sources.append(source)
                continue
            if source.fragments:
                readable = temp_dir / f"native-{index}" / source.path.name
                readable.parent.mkdir()
                prepared_logs.append(PreparedLog(readable, source.path, source.assemble(readable)))
            else:
                prepared_logs.append(PreparedLog(source.path, source.path))

        if bin_sources:
            assert config is not None
            _emit_progress(progress, f"Running BIN decode for instrument {instrument_id}")
            decode_config = BinDecodeConfig(
                python_executable=config.python_executable, decoder_script=config.decoder_script,
                preflight_mode=config.preflight_mode, preflight_status_dir=instrument_output_dir,
                environment_fingerprint=config.environment_fingerprint,
            )
            decoded, omissions = decode_bin_sources(bin_sources, temp_dir, config=decode_config)
            prepared_logs.extend(decoded)
            metrics.bin_files_decoded += len(decoded)
            for source, error in omissions:
                report_incomplete(source, error)
        log_summary = write_log_jsonl_families(
            prepared_logs,
            temp_dir,
            instrument_id=instrument_id,
            instrument_serial=instrument_serial,
            run_id=issues.run_id,
            malformed_log_lines=issues.malformed_log_lines if not fail_on_malformed else None,
            skipped_log_files=issues.skipped_log_files if not fail_on_malformed else None,
            fail_on_malformed=fail_on_malformed,
        )
        if action == "append":
            _append_rendered_outputs(
                temp_dir=temp_dir,
                destination_dir=instrument_output_dir,
                filenames=list(output_filenames.values()),
            )
        else:
            _replace_rendered_outputs(
                temp_dir=temp_dir,
                destination_dir=instrument_output_dir,
                filenames=list(output_filenames.values()),
            )
        return log_summary


def _execute_mer_family(plan: PlannedInstrumentRun, *, progress: ProgressCallback | None, issues: RunIssues) -> None:
    """Write MER families into temporary storage before publishing the selected update."""
    summary = plan.summary
    instrument_output_dir = plan.instrument_output_dir
    instrument_id = summary.instrument_id
    instrument_serial = summary.instrument_serial
    action = summary.mer_action
    mer_paths = plan.paths_to_process("mer")
    fail_on_malformed = summary.mode == "stateless"
    output_filenames = mer_output_filenames(instrument_serial)
    destinations = [instrument_output_dir / filename for filename in output_filenames.values()]
    if action == "noop":
        return
    if action == "rewrite" and not mer_paths:
        _remove_paths(destinations)
        return
    if not mer_paths:
        return

    _emit_progress(progress, f"Normalizing MER for instrument {instrument_id}")
    instrument_output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mermaid-mer-family-") as tmpdir:
        temp_dir = Path(tmpdir)
        write_mer_jsonl_families(
            mer_paths,
            temp_dir,
            instrument_id=instrument_id,
            instrument_serial=instrument_serial,
            run_id=issues.run_id,
            malformed_mer_blocks=issues.malformed_mer_blocks if not fail_on_malformed else None,
            skipped_mer_files=issues.skipped_mer_files if not fail_on_malformed else None,
            fail_on_malformed=fail_on_malformed,
        )
        if action == "append":
            _append_rendered_outputs(
                temp_dir=temp_dir,
                destination_dir=instrument_output_dir,
                filenames=list(output_filenames.values()),
            )
        else:
            _replace_rendered_outputs(
                temp_dir=temp_dir,
                destination_dir=instrument_output_dir,
                filenames=list(output_filenames.values()),
            )


def _append_rendered_outputs(
    *,
    temp_dir: Path,
    destination_dir: Path,
    filenames: list[str],
) -> None:
    """Append complete staged JSONL records to the existing family files."""
    for filename in filenames:
        source = temp_dir / filename
        if not source.exists() or source.stat().st_size == 0:
            continue
        destination = destination_dir / filename
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("a", encoding="utf-8") as dst_handle:
            dst_handle.write(source.read_text(encoding="utf-8"))


def _replace_rendered_outputs(
    *,
    temp_dir: Path,
    destination_dir: Path,
    filenames: list[str],
) -> None:
    """Replace each selected family with its newly rendered output."""
    destination_dir.mkdir(parents=True, exist_ok=True)
    for filename in filenames:
        source = temp_dir / filename
        destination = destination_dir / filename
        if not source.exists():
            if destination.exists():
                destination.unlink()
            continue
        shutil.copyfile(source, destination)


def _remove_paths(paths: list[Path]) -> None:
    for path in paths:
        if path.exists():
            path.unlink()


def _reset_preflight_status(instrument_output_dir: Path) -> None:
    preflight_status_path = instrument_output_dir / "preflight_status.json"
    if preflight_status_path.exists():
        preflight_status_path.unlink()


def _remove_package_owned_outputs(instrument_output_dir: Path) -> None:
    """Remove generated family files and state before an explicit clean rewrite."""
    if not instrument_output_dir.exists():
        return

    for path in sorted(instrument_output_dir.glob("log_*.jsonl")):
        if path.is_file():
            path.unlink()
    for path in sorted(instrument_output_dir.glob("mer_*.jsonl")):
        if path.is_file():
            path.unlink()

    for dirname in ("manifests", "state"):
        path = instrument_output_dir / dirname
        if path.is_dir():
            shutil.rmtree(path)


def _ensure_canonical_instrument_layout(
    *,
    instrument_output_dir: Path,
    include_state_files: bool,
    instrument_serial: str,
) -> None:
    instrument_output_dir.mkdir(parents=True, exist_ok=True)
    _ensure_files(
        instrument_output_dir / filename
        for filename in _canonical_instrument_jsonl_filenames(instrument_serial)
    )
    if include_state_files:
        _ensure_files([instrument_output_dir / "state" / "pruned_records.jsonl"])


def _ensure_files(paths) -> None:
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)


def _detect_mode(
    *,
    input_root: Path | None,
    input_files: list[Path] | None,
) -> ExecutionMode:
    has_root = input_root is not None
    has_files = bool(input_files)
    if has_root == has_files:
        raise ValueError("provide exactly one of input_root or input_files")
    return "stateful" if has_root else "stateless"


def _canonical_instrument_jsonl_filenames(instrument_serial: str) -> tuple[str, ...]:
    return tuple(
        [
            *log_output_filenames(instrument_serial).values(),
            *mer_output_filenames(instrument_serial).values(),
        ]
    )


def _accumulate_diff_metrics(metrics: RunMetrics, rows: list[FileDiff]) -> None:
    metrics.raw_files_processed += len(rows)
    for row in rows:
        if row["change_kind"] == "new":
            metrics.raw_files_new += 1
        elif row["change_kind"] == "changed":
            metrics.raw_files_changed += 1
        elif row["change_kind"] == "removed":
            metrics.raw_files_removed += 1


def _accumulate_planned_log_metrics(metrics: RunMetrics, plan: PlannedInstrumentRun) -> None:
    selected = [
        path for kind in ("log", "bin", "fragment")
        for path in plan.paths_to_process(kind)
    ]
    for source in group_log_sources(selected):
        if source_problem(source, plan.missing_fragment_paths):
            metrics.incomplete_log_sources += 1
        elif source.path.suffix.upper() == ".BIN":
            if any(part.stat().st_size for part in source.parts):
                metrics.bin_files_decoded += 1
            else:
                metrics.empty_bin_files += 1


def _accumulate_action_metrics(metrics: RunMetrics, summary: InstrumentRunSummary) -> None:
    overall_action = _overall_instrument_action(summary)
    if overall_action == "append":
        metrics.instruments_append += 1
    elif overall_action == "rewrite":
        metrics.instruments_rewrite += 1
    else:
        metrics.instruments_noop += 1

    if summary.log_action == "append":
        metrics.log_instruments_append += 1
    elif summary.log_action == "rewrite":
        metrics.log_instruments_rewrite += 1
    else:
        metrics.log_instruments_noop += 1

    if summary.mer_action == "append":
        metrics.mer_instruments_append += 1
    elif summary.mer_action == "rewrite":
        metrics.mer_instruments_rewrite += 1
    else:
        metrics.mer_instruments_noop += 1


def _accumulate_issue_metrics(
    metrics: RunMetrics,
    *,
    malformed_log_lines: list[dict[str, object]],
    skipped_log_files: list[dict[str, object]],
    malformed_mer_blocks: list[dict[str, object]],
    skipped_mer_files: list[dict[str, object]],
) -> None:
    metrics.malformed_log_lines += len(malformed_log_lines)
    metrics.skipped_log_files += len(skipped_log_files)
    metrics.malformed_mer_blocks += len(malformed_mer_blocks)
    metrics.skipped_mer_files += len(skipped_mer_files)


def _accumulate_output_metrics(
    metrics: RunMetrics,
    *,
    previous_outputs: dict[str, object] | None,
    current_outputs: dict[str, object],
    log_action: str,
    mer_action: str,
    log_summary: LogJsonlSummary | None,
) -> None:
    previous_counts = previous_outputs.get("counts", {}) if previous_outputs is not None else {}
    current_counts = current_outputs.get("counts", {})

    if log_action == "append":
        metrics.log_records_written += max(
            0,
            _sum_counts(current_counts, "log_") - _sum_counts(previous_counts, "log_"),
        )
    elif log_action == "rewrite":
        metrics.log_records_written += _sum_counts(current_counts, "log_")
        metrics.log_records_removed += _sum_counts(previous_counts, "log_")

    if mer_action == "append":
        metrics.mer_records_written += max(
            0,
            _sum_counts(current_counts, "mer_") - _sum_counts(previous_counts, "mer_"),
        )
    elif mer_action == "rewrite":
        metrics.mer_records_written += _sum_counts(current_counts, "mer_")
        metrics.mer_records_removed += _sum_counts(previous_counts, "mer_")

    _accumulate_log_assignment_metrics(metrics, log_summary)


def _sum_counts(counts: dict[str, object], prefix: str) -> int:
    return sum(int(value) for key, value in counts.items() if key.startswith(prefix))


def _accumulate_log_assignment_metrics(
    metrics: RunMetrics,
    log_summary: LogJsonlSummary | None,
) -> None:
    if log_summary is None:
        return
    for family, count in log_summary.family_source_line_counts.items():
        metrics.log_family_source_line_counts[family] = (
            metrics.log_family_source_line_counts.get(family, 0) + count
        )
    metrics.log_ordinary_lines_examined += log_summary.ordinary_log_lines_examined
    metrics.log_source_line_assignments += log_summary.source_line_assignments
    metrics.log_duplicate_assignments += log_summary.duplicate_assignments
    metrics.log_missing_assignments += log_summary.missing_assignments


def _overall_instrument_action(summary: InstrumentRunSummary) -> str:
    if "rewrite" in {summary.log_action, summary.mer_action}:
        return "rewrite"
    if "append" in {summary.log_action, summary.mer_action}:
        return "append"
    return "noop"


def _dry_run_instrument_payload(plan: PlannedInstrumentRun) -> dict[str, object]:
    counts = {
        "total": len(plan.input_file_diffs),
        "new": sum(1 for row in plan.input_file_diffs if row["change_kind"] == "new"),
        "changed": sum(1 for row in plan.input_file_diffs if row["change_kind"] == "changed"),
        "removed": sum(1 for row in plan.input_file_diffs if row["change_kind"] == "removed"),
        "unchanged": sum(1 for row in plan.input_file_diffs if row["change_kind"] == "unchanged"),
    }
    return {
        "instrument_id": plan.summary.instrument_id,
        "instrument_serial": plan.summary.instrument_serial,
        "output_dir": plan.summary.output_dir,
        "counts": counts,
        "families": {
            "log": {
                "action": plan.summary.log_action,
                "file_diffs": _changed_file_rows(plan.input_file_diffs, {"bin", "log", "fragment"}),
                "decoder_invalidated": _decoder_invalidated_rows(plan.input_file_diffs, {"bin", "log", "fragment"}),
                "incomplete_sources": [
                    {"source_file": source.path.as_posix(), "error": problem,
                     "parts": [part.as_posix() for part in source.parts]}
                    for source in group_log_sources(plan.current_sources)
                    if (problem := source_problem(source, plan.missing_fragment_paths))
                ],
            },
            "mer": {
                "action": plan.summary.mer_action,
                "file_diffs": _changed_file_rows(plan.input_file_diffs, {"mer"}),
                "decoder_invalidated": [],
            },
        },
    }


def _changed_file_rows(
    rows: list[FileDiff],
    kinds: set[str],
) -> list[dict[str, object]]:
    return [
        _public_diff_row(row)
        for row in rows
        if row["source_kind"] in kinds and row["change_kind"] in {"new", "changed", "removed"}
    ]


def _decoder_invalidated_rows(
    rows: list[FileDiff],
    kinds: set[str],
) -> list[dict[str, object]]:
    return [
        _public_diff_row(row)
        for row in rows
        if row["source_kind"] in kinds
        and row["decoder_state_changed"]
        and row["change_kind"] == "unchanged"
    ]


def _public_diff_rows(rows: list[FileDiff]) -> list[dict[str, object]]:
    return [_public_diff_row(row) for row in rows]


def _public_diff_row(row: FileDiff) -> dict[str, object]:
    return {key: value for key, value in row.items() if key != "_source_path"}


def _emit_progress(progress: ProgressCallback | None, message: str) -> None:
    if progress is not None:
        progress(message)
