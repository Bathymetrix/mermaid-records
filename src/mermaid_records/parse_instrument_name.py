# SPDX-License-Identifier: MIT

"""Canonical parsing helpers for MERMAID instrument serial names."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re


_SERIAL_RE = re.compile(
    r"^(?P<kinst>\d+\.\d+)-(?P<instrument_code>[A-Z]+)-(?P<instrument_number>\d+)$"
)


@dataclass(frozen=True, slots=True)
class InstrumentName:
    """Canonical decomposition of an Osean instrument serial name."""

    serial: str
    kinst: str
    instrument_code: str
    instrument_number: str
    instrument_id: str
    kstnm: str
    raw_file_prefix: str


def parse_instrument_name(serial: str) -> InstrumentName:
    """Parse one canonical instrument serial name."""

    match = _SERIAL_RE.fullmatch(serial)
    if match is None:
        raise ValueError(f"Unsupported instrument serial name: {serial}")

    kinst = match.group("kinst")
    instrument_code = match.group("instrument_code")
    instrument_number = match.group("instrument_number")
    padded_number = instrument_number.zfill(5 - len(instrument_code))
    if len(instrument_code + padded_number) > 5:
        raise ValueError(f"Instrument code and number exceed 5-char station limit: {serial}")

    return InstrumentName(
        serial=serial,
        kinst=kinst,
        instrument_code=instrument_code,
        instrument_number=instrument_number,
        instrument_id=f"{instrument_code}{padded_number}",
        kstnm=f"{instrument_code}{padded_number}",
        raw_file_prefix=instrument_number,
    )


def maybe_parse_instrument_name(serial: str) -> InstrumentName | None:
    """Parse one instrument serial name when possible."""

    try:
        return parse_instrument_name(serial)
    except ValueError:
        return None


def instrument_name_from_vit_path(path: Path) -> InstrumentName | None:
    """Parse an instrument name from one .vit path when possible."""

    return maybe_parse_instrument_name(path.stem)


def validate_instrument_serial(instrument_serial: str) -> str:
    """Return a normalized non-empty serial suitable for JSONL filenames."""

    value = instrument_serial.strip()
    if not value:
        raise ValueError("instrument_serial must be non-empty")
    if "/" in value or "\\" in value:
        raise ValueError(f"instrument_serial must not contain path separators: {instrument_serial!r}")
    return value


def fallback_instrument_id(path: Path) -> str:
    """Use a recognizable serial when possible, otherwise the raw filename prefix."""
    for candidate in (path.parent.name, path.stem):
        parsed = maybe_parse_instrument_name(candidate)
        if parsed is not None:
            return parsed.instrument_id
    return path.stem.split("_", maxsplit=1)[0]


def resolve_output_instrument_serial(
    paths: list[Path],
    *,
    instrument_serial: str | None,
    source_kind: str,
) -> str:
    """Validate an explicit output serial or derive it from the first source."""
    if instrument_serial is not None:
        return validate_instrument_serial(instrument_serial)
    if not paths:
        raise ValueError(f"instrument_serial is required when no {source_kind} paths are supplied")
    return validate_instrument_serial(fallback_instrument_serial(paths[0]))


def fallback_instrument_serial(path: Path) -> str:
    """Resolve a serial from parent directories or the raw filename prefix."""
    for ancestor in path.parents:
        parsed = maybe_parse_instrument_name(ancestor.name)
        if parsed is not None:
            return parsed.serial
    parsed = maybe_parse_instrument_name(path.stem)
    if parsed is not None:
        return parsed.serial
    return path.stem.split("_", maxsplit=1)[0]
