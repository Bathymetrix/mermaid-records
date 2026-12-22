# SPDX-License-Identifier: MIT

"""Plan per-instrument normalization from the current and saved source inventories."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import shutil
from typing import Literal, TypedDict

from . import __version__
from .assemble_log_sources import LogSource, source_key
from .decode_bin import BinDecodeConfig
from .discover_inputs import resolve_instrument_name, source_instrument_key, source_kind
from .parse_instrument_name import InstrumentName, validate_instrument_serial
from .store_manifests import SourceState, build_source_state, latest_source_state


type ExecutionMode = Literal["stateful", "stateless"]
type FamilyAction = Literal["append", "rewrite", "noop"]


class FileDiff(TypedDict):
    """One physical raw-file change and its internal original path."""

    source_file: str
    _source_path: str
    source_kind: str
    instrument_id: str
    instrument_serial: str
    previous_exists: bool
    current_exists: bool
    previous_size_bytes: int
    current_size_bytes: int
    previous_hash: str | None
    current_hash: str | None
    change_kind: Literal["new", "removed", "changed", "unchanged"]
    decoder_state_changed: bool
    run_id: str | None


class FamilyDiff(TypedDict):
    added: list[FileDiff]
    removed: list[FileDiff]
    changed: list[FileDiff]


@dataclass(slots=True)
class InstrumentRunSummary:
    """Per-instrument execution summary for one normalization run."""

    instrument_id: str
    instrument_serial: str
    mode: ExecutionMode
    output_dir: str
    bin_count: int
    log_count: int
    mer_count: int
    log_action: FamilyAction
    mer_action: FamilyAction
    decoder_state_invalidated: bool
    fragment_count: int = 0


@dataclass(slots=True)
class PlannedInstrumentRun:
    """Shared per-instrument plan used for real runs and dry runs."""

    summary: InstrumentRunSummary
    current_sources: list[Path]
    instrument_output_dir: Path
    log_diff: FamilyDiff
    mer_diff: FamilyDiff
    input_file_diffs: list[FileDiff]
    missing_fragment_paths: dict[Path, list[Path]] = field(default_factory=dict)

    def paths_to_process(self, kind: str) -> list[Path]:
        """Return the physical paths selected for this family's action."""
        action = self.summary.mer_action if kind == "mer" else self.summary.log_action
        diff = self.mer_diff if kind == "mer" else self.log_diff
        if action == "rewrite":
            return [path for path in self.current_sources if source_kind(path) == kind]
        if action == "append":
            return [Path(row["_source_path"]) for row in diff["added"] if row["source_kind"] == kind]
        return []


def plan_instrument(
    *,
    group_key: str,
    current_sources: list[Path],
    previous_output_dir: Path | None,
    serial_map: dict[str, InstrumentName],
    input_root: Path | None,
    output_dir: Path,
    config: BinDecodeConfig | None,
    dry_run: bool,
    force_rewrite: bool,
) -> PlannedInstrumentRun:
    """Resolve instrument identity, compare source state, and choose family actions."""
    stateful = input_root is not None
    has_bin = has_kind(current_sources, "bin")
    if has_bin and config is None:
        raise ValueError("decoder config is required when BIN inputs are present")
    name = resolve_instrument_name(
        group_key=group_key,
        paths=current_sources,
        input_root=input_root,
        previous_output_dir=previous_output_dir,
        serial_map=serial_map,
    )
    instrument_id = name.instrument_id if name else group_key
    output_name = name.serial if name else (previous_output_dir.name if previous_output_dir else group_key)
    serial = validate_instrument_serial(output_name)
    instrument_output_dir = output_dir / output_name
    if stateful and not dry_run:
        _migrate_output_dir(previous_output_dir, instrument_output_dir)
    previous_state = latest_source_state(instrument_output_dir) if stateful else None
    current_state = build_source_state(
        raw_source_paths=current_sources,
        config=config if has_bin else None,
        input_root=input_root or Path("."),
        normalization_version=__version__,
        instrument_serial=serial,
    )
    decoder_invalidated = _decoder_state_invalidated(previous_state, current_state)
    diffs = _diff_sources(
        previous_state, current_state,
        instrument_id=instrument_id, instrument_serial=serial,
        decoder_state_changed=decoder_invalidated,
    )
    log_diff = _select_diff_rows(diffs, {"bin", "log", "fragment"})
    mer_diff = _select_diff_rows(diffs, {"mer"})
    if stateful:
        invalidate = _general_invalidation(previous_state, current_state)
        retry_logs = bool(previous_state and (
            previous_state.get("incomplete_log_sources")
            or _existing_source_gained_fragment(previous_state, log_diff)
        ))
        decoder_changed = decoder_invalidated and _bin_dependent(previous_state, current_state)
        log_action = _determine_action(
            diff=log_diff, force_rewrite=force_rewrite,
            invalidate=invalidate or retry_logs or decoder_changed,
        )
        mer_action = _determine_action(diff=mer_diff, force_rewrite=force_rewrite, invalidate=invalidate)
    else:
        log_action = "rewrite" if log_diff["added"] else "noop"
        mer_action = "rewrite" if mer_diff["added"] else "noop"
    summary = InstrumentRunSummary(
        instrument_id=instrument_id,
        instrument_serial=serial,
        mode="stateful" if stateful else "stateless",
        output_dir=instrument_output_dir.as_posix(),
        bin_count=_count_kind(current_sources, "bin"),
        log_count=_count_kind(current_sources, "log"),
        mer_count=_count_kind(current_sources, "mer"),
        log_action=log_action,
        mer_action=mer_action,
        decoder_state_invalidated=decoder_invalidated,
        fragment_count=_count_kind(current_sources, "fragment"),
    )
    return PlannedInstrumentRun(
        summary, current_sources, instrument_output_dir, log_diff, mer_diff,
        diffs, _known_missing_fragments(previous_state, current_state),
    )


def previous_outputs_by_instrument_id(
    output_dir: Path, *, serial_map: dict[str, InstrumentName],
) -> dict[str, Path]:
    """Index saved instrument directories using the current source identity rules."""
    previous: dict[str, Path] = {}
    for latest_path in output_dir.glob("*/manifests/latest.json"):
        instrument_output_dir = latest_path.parent.parent
        state = latest_source_state(instrument_output_dir)
        if state is None:
            continue
        raw_sources = state.get("raw_sources", [])
        if not raw_sources:
            continue
        key = source_instrument_key(Path(raw_sources[0]["source_file"]), serial_map)
        previous[key] = instrument_output_dir
    return previous


def _migrate_output_dir(previous_output_dir: Path | None, instrument_output_dir: Path) -> None:
    if previous_output_dir is None or previous_output_dir == instrument_output_dir:
        return
    if not previous_output_dir.exists() or instrument_output_dir.exists():
        return
    instrument_output_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(previous_output_dir.as_posix(), instrument_output_dir.as_posix())


def has_kind(paths: list[Path], kind: str) -> bool:
    return any(source_kind(path) == kind for path in paths)


def _count_kind(paths: list[Path], kind: str) -> int:
    return sum(1 for path in paths if source_kind(path) == kind)


def _diff_sources(
    previous_state: SourceState | None,
    current_state: SourceState,
    *,
    instrument_id: str,
    instrument_serial: str,
    decoder_state_changed: bool,
) -> list[FileDiff]:
    """Compare inventories by physical path and SHA-256 hash."""
    previous_sources = {
        item["source_file"]: item
        for item in (previous_state or {}).get("raw_sources", [])
    }
    current_sources = {
        item["source_file"]: item
        for item in current_state["raw_sources"]
    }
    rows: list[FileDiff] = []
    for source_file in sorted(set(previous_sources) | set(current_sources)):
        previous = previous_sources.get(source_file)
        current = current_sources.get(source_file)
        previous_exists = previous is not None
        current_exists = current is not None
        previous_size = int(previous["size_bytes"]) if previous is not None else 0
        current_size = int(current["size_bytes"]) if current is not None else 0
        previous_hash = str(previous["content_hash"]) if previous is not None else None
        current_hash = str(current["content_hash"]) if current is not None else None
        source = current or previous
        assert source is not None
        if not previous_exists:
            change_kind = "new"
        elif not current_exists:
            change_kind = "removed"
        elif previous_hash != current_hash:
            change_kind = "changed"
        else:
            change_kind = "unchanged"
        rows.append(
            {
                "source_file": Path(source_file).name,
                "_source_path": source_file,
                "source_kind": source["source_kind"],
                "instrument_id": instrument_id,
                "instrument_serial": instrument_serial,
                "previous_exists": previous_exists,
                "current_exists": current_exists,
                "previous_size_bytes": previous_size,
                "current_size_bytes": current_size,
                "previous_hash": previous_hash,
                "current_hash": current_hash,
                "change_kind": change_kind,
                "decoder_state_changed": bool(decoder_state_changed and source["source_kind"] == "bin"),
                "run_id": None,
            }
        )
    return rows


def _select_diff_rows(
    rows: list[FileDiff],
    kinds: set[str],
) -> FamilyDiff:
    selected = [row for row in rows if row["source_kind"] in kinds]
    return {
        "added": [row for row in selected if row["change_kind"] == "new"],
        "removed": [row for row in selected if row["change_kind"] == "removed"],
        "changed": [row for row in selected if row["change_kind"] == "changed"],
    }


def _existing_source_gained_fragment(
    previous_state: SourceState, log_diff: FamilyDiff,
) -> bool:
    """Detect a new fragment that requires rewriting an existing logical source."""
    existing_terminals = {
        source_key(Path(source["source_file"]))
        for source in previous_state["raw_sources"] if source["source_kind"] in {"log", "bin"}
    }
    return any(
        source_key(Path(row["_source_path"])) in existing_terminals
        for row in log_diff["added"] if row["source_kind"] == "fragment"
    )


def _known_missing_fragments(
    previous_state: SourceState | None, current_state: SourceState,
) -> dict[Path, list[Path]]:
    """An unchanged terminal cannot replace a previously observed missing part."""
    if previous_state is None:
        return {}
    previous_hashes = {item["source_file"]: item["content_hash"] for item in previous_state["raw_sources"]}
    current_hashes = {item["source_file"]: item["content_hash"] for item in current_state["raw_sources"]}
    expected: dict[str, set[str]] = {}
    for group in previous_state.get("logical_log_sources", []):
        terminal = group["source_file"]
        if terminal is not None:
            expected.setdefault(terminal, set()).update(group["parts"][:-1])
    for issue in previous_state.get("incomplete_log_sources", []):
        if issue.get("missing_parts"):
            expected.setdefault(issue["source_file"], set()).update(issue["missing_parts"])
    missing = {}
    for terminal, parts in expected.items():
        if terminal in current_hashes and current_hashes[terminal] == previous_hashes.get(terminal):
            absent = sorted(Path(part) for part in parts if part not in current_hashes)
            if absent:
                missing[Path(terminal)] = absent
    return missing


def source_problem(source: LogSource, missing_fragment_paths: dict[Path, list[Path]]) -> str | None:
    if source.path in missing_fragment_paths:
        names = ", ".join(part.name for part in missing_fragment_paths[source.path])
        return f"Previously observed numbered fragments missing from unchanged terminal: {names}"
    return source.problem


def _determine_action(
    *,
    diff: FamilyDiff,
    invalidate: bool,
    force_rewrite: bool,
) -> FamilyAction:
    """Choose the least extensive safe update for a record family."""
    if force_rewrite or invalidate or diff["removed"] or diff["changed"]:
        return "rewrite"
    if diff["added"]:
        return "append"
    return "noop"


def _general_invalidation(
    previous_state: SourceState | None,
    current_state: SourceState,
) -> bool:
    if previous_state is None:
        return False
    return (
        previous_state.get("input_root") != current_state.get("input_root")
        or previous_state.get("instrument_serial") != current_state.get("instrument_serial")
        or previous_state.get("normalization_version") != current_state.get("normalization_version")
        or bool(previous_state.get("run_failed"))
    )


def _decoder_state_invalidated(
    previous_state: SourceState | None,
    current_state: SourceState,
) -> bool:
    if previous_state is None:
        return False
    if _bin_dependent(previous_state, current_state):
        decoder_state = current_state.get("decoder_state")
        if not isinstance(decoder_state, dict) or not decoder_state.get(
            "decoder_environment_fingerprint"
        ):
            return True
    return previous_state.get("decoder_state") != current_state.get("decoder_state")


def _bin_dependent(
    previous_state: SourceState | None,
    current_state: SourceState,
) -> bool:
    previous_has_bin = any(
        item["source_kind"] == "bin"
        for item in (previous_state or {}).get("raw_sources", [])
    )
    current_has_bin = any(item["source_kind"] == "bin" for item in current_state["raw_sources"])
    return previous_has_bin or current_has_bin
