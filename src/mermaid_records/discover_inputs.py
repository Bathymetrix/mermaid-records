# SPDX-License-Identifier: MIT

"""Recursive discovery of MERMAID source artifact files."""

from __future__ import annotations

from pathlib import Path
from typing import Iterator

from .assemble_log_sources import fragments_in_directory, is_fragment, source_key
from .parse_instrument_name import (
    InstrumentName, instrument_name_from_vit_path, maybe_parse_instrument_name, parse_instrument_name,
)

RAW_PATTERNS = {
    "bin": "*.BIN",
    "log": "*.LOG",
    "mer": "*.MER",
    "fragment": "*.[0-9][0-9][0-9]",
}


def iter_bin_files(root: Path) -> Iterator[Path]:
    """Recursively yield all upstream raw .BIN files under root."""

    yield from iter_raw_inputs(root, kinds=("bin",))


def iter_log_files(root: Path) -> Iterator[Path]:
    """Recursively yield all native operational .LOG files under root."""

    yield from iter_raw_inputs(root, kinds=("log",))


def iter_mer_files(root: Path) -> Iterator[Path]:
    """Recursively yield all .MER files under root."""

    yield from iter_raw_inputs(root, kinds=("mer",))


def iter_server_mer(root: Path) -> Iterator[Path]:
    """Semantic alias for iterating raw .MER files from a server corpus."""

    yield from iter_mer_files(root)


def iter_raw_inputs(
    root: Path,
    *,
    kinds: tuple[str, ...] = ("bin", "log", "mer", "fragment"),
    sort: bool = False,
) -> Iterator[Path]:
    """Recursively yield selected physical artifacts, including numbered fragments."""

    _validate_root(root)
    patterns = [RAW_PATTERNS[kind] for kind in kinds]
    paths = _iter_matches(root, patterns)

    if sort:
        yield from sorted(paths)
    else:
        yield from paths


def _validate_root(root: Path) -> None:
    """Validate that root exists and is a directory."""

    if not root.exists():
        raise FileNotFoundError(root)
    if not root.is_dir():
        raise NotADirectoryError(root)


def _iter_matches(root: Path, patterns: list[str]) -> Iterator[Path]:
    """Yield all recursive matches for the given glob patterns."""

    for pattern in patterns:
        yield from (path for path in root.rglob(pattern) if path.is_file())


def instrument_has_bin_inputs(
    input_root: Path,
    *,
    instrument_serial: str,
) -> bool:
    """Return whether one selected instrument has authoritative BIN inputs."""

    target = parse_instrument_name(instrument_serial)
    serial_map = instrument_names_from_vit(input_root)
    selected = select_instrument_sources(
        list(iter_bin_files(input_root)),
        target=target,
        input_root=input_root,
        serial_map=serial_map,
    )
    return bool(selected)


def discover_explicit_inputs(input_files: list[Path]) -> dict[str, list[Path]]:
    """Include numbered siblings of selected terminals, then apply source precedence."""
    paths = list(input_files)
    directory_fragments: dict[Path, dict[str, list[Path]]] = {}
    for path in input_files:
        if path.suffix.upper() in {".LOG", ".BIN"}:
            if path.parent not in directory_fragments:
                directory_fragments[path.parent] = fragments_in_directory(path.parent)
            paths.extend(directory_fragments[path.parent].get(path.stem.casefold(), []))
    return {key: select_authoritative_sources(group) for key, group in group_paths(paths).items()}


def group_paths(
    paths: list[Path], *, serial_map: dict[str, InstrumentName] | None = None,
) -> dict[str, list[Path]]:
    """Group physical sources by full serial when available, otherwise raw prefix."""
    grouped: dict[str, list[Path]] = {}
    seen: set[Path] = set()
    for path in sorted(paths):
        if path.resolve() in seen:
            continue
        seen.add(path.resolve())
        grouped.setdefault(source_instrument_key(path, serial_map or {}), []).append(path)
    return grouped


def source_instrument_key(path: Path, serial_map: dict[str, InstrumentName]) -> str:
    """Resolve the grouping key from directory context or the VIT inventory."""
    prefix = _raw_file_prefix(path)
    for ancestor in path.parents:
        name = maybe_parse_instrument_name(ancestor.name)
        if name is not None:
            return name.serial
    mapped = serial_map.get(prefix)
    return mapped.serial if mapped is not None else prefix


def select_instrument_sources(
    paths: list[Path],
    *,
    target: InstrumentName,
    input_root: Path,
    serial_map: dict[str, InstrumentName],
) -> list[Path]:
    """Select raw sources belonging to one explicitly requested serial."""

    selected: list[Path] = []
    paths = [path for path in paths if _raw_file_prefix(path) == target.raw_file_prefix]
    mapped_name = serial_map.get(target.raw_file_prefix)
    local_bins = {source_key(path) for path in paths if path.suffix.upper() == ".BIN"}
    log_serials = {
        source_key(path): _serial_from_log(path)
        for path in paths if path.suffix.upper() == ".LOG"
        and source_key(path) not in local_bins
    }
    for path in paths:
        contextual_name = _instrument_name_from_path_context(path, input_root=input_root)
        if contextual_name is not None:
            if contextual_name.serial == target.serial:
                selected.append(path)
            continue

        if path.suffix.upper() == ".LOG" or is_fragment(path):
            log_serial = log_serials.get(source_key(path))
            if log_serial is not None:
                if log_serial == target.serial:
                    selected.append(path)
                continue

        if mapped_name is None or mapped_name.serial == target.serial:
            selected.append(path)
    return selected


def _instrument_name_from_path_context(
    path: Path,
    *,
    input_root: Path,
) -> InstrumentName | None:
    """Return the nearest full instrument serial encoded in a source path."""

    for ancestor in path.parents:
        if ancestor == input_root.parent:
            break
        parsed = maybe_parse_instrument_name(ancestor.name)
        if parsed is not None:
            return parsed
    return None


def select_authoritative_sources(paths: list[Path]) -> list[Path]:
    """Discard native LOG inputs shadowed by same-stem BIN inputs."""

    bin_stems = {
        path.stem.casefold()
        for path in paths
        if path.suffix.upper() == ".BIN"
    }
    local_bins = {source_key(path) for path in paths if path.suffix.upper() == ".BIN"}
    shadowed_log_groups = {
        source_key(path) for path in paths
        if path.suffix.upper() == ".LOG" and path.stem.casefold() in bin_stems
        and source_key(path) not in local_bins
    }
    return [
        path
        for path in paths
        if not (
            path.suffix.upper() == ".LOG"
            and path.stem.casefold() in bin_stems
        )
        and not (is_fragment(path) and source_key(path) in shadowed_log_groups)
    ]


def _raw_file_prefix(path: Path) -> str:
    return path.stem.split("_", maxsplit=1)[0]


def instrument_names_from_vit(input_root: Path) -> dict[str, InstrumentName]:
    """Read instrument identities from the root-level VIT filenames."""
    serial_map: dict[str, InstrumentName] = {}
    for path in sorted(input_root.glob("*.vit")) + sorted(input_root.glob("*.VIT")):
        instrument_name = instrument_name_from_vit_path(path)
        if instrument_name is None:
            continue
        serial_map[instrument_name.raw_file_prefix] = instrument_name
    return serial_map


def resolve_instrument_name(
    *,
    group_key: str,
    paths: list[Path],
    input_root: Path | None,
    previous_output_dir: Path | None,
    serial_map: dict[str, InstrumentName],
) -> InstrumentName | None:
    """Resolve the serial from path context, prior state, VIT data or an explicit LOG header."""
    explicit_name = maybe_parse_instrument_name(group_key)
    if explicit_name is not None:
        return explicit_name
    if group_key in serial_map:
        return serial_map[group_key]
    if input_root is not None:
        candidate = maybe_parse_instrument_name(input_root.name)
        if candidate is not None and candidate.raw_file_prefix == group_key:
            return candidate
    if previous_output_dir is not None:
        candidate = maybe_parse_instrument_name(previous_output_dir.name)
        if candidate is not None:
            return candidate
    for path in paths:
        for ancestor in path.parents:
            if input_root is not None and ancestor == input_root.parent:
                break
            candidate = maybe_parse_instrument_name(ancestor.name)
            if candidate is not None:
                return candidate
    for path in paths:
        serial = _serial_from_log(path)
        if serial is not None:
            candidate = maybe_parse_instrument_name(serial)
            if candidate is not None:
                return candidate
    return None


def _looks_like_full_serial(name: str) -> bool:
    return maybe_parse_instrument_name(name) is not None


def _serial_from_log(path: Path) -> str | None:
    if path.suffix.upper() != ".LOG" or not path.exists():
        return None
    first_fragment = path.with_suffix(".000")
    if first_fragment.is_file():
        path = first_fragment
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for _ in range(32):
                line = handle.readline()
                if not line:
                    break
                if "]buoy " in line:
                    candidate = line.split("]buoy ", maxsplit=1)[1].strip()
                    if _looks_like_full_serial(candidate):
                        return candidate
                if "]board " in line:
                    candidate = line.split("]board ", maxsplit=1)[1].strip()
                    if _looks_like_full_serial(candidate):
                        return candidate
    except OSError:
        return None
    return None


def source_kind(path: Path) -> str:
    """Identify supported terminal files and manufacturer-numbered fragments."""
    if is_fragment(path):
        return "fragment"
    suffix = path.suffix.upper()
    if suffix == ".BIN":
        return "bin"
    if suffix == ".LOG":
        return "log"
    if suffix == ".MER":
        return "mer"
    raise ValueError(f"Unsupported input file type for the current normalization contract: {path}")
