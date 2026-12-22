# SPDX-License-Identifier: MIT

"""LOG-to-JSONL normalization helpers for conservative record-family outputs."""

from __future__ import annotations

from contextlib import ExitStack
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Iterable

from .assemble_log_sources import PreparedLog
from .format_datetime import format_utc_datetime, utc_now
from .write_records import (
    LOG_RECORD_FILENAMES,
    write_jsonl_line,
    record_filenames,
    with_record_metadata,
)
from .models import OperationalLogEntry
from .parse_log import LogEpisode, iter_log_source_units, parse_iridium_event, parse_tagged_log_line, rollover_target
from .parse_instrument_name import fallback_instrument_id, resolve_output_instrument_serial
from .hash_sources import source_provenance_fields

type _SourceLineKey = tuple[int, int]

# Keep docs/log-record-family-schemas.md in sync when LOG family
# filenames, fields, grouping, classifier rules, or exclusivity change.


_PRESS_TEMP_RE = re.compile(
    r"\bP\s*(?P<pressure_mbar>[+-]?\d+)mbar,\s*T\s*(?P<temperature_mdegc>[+-]?\d+)mdegC\b"
)
_STANDALONE_PRESSURE_MBAR_RE = re.compile(r"^P\s*(?P<pressure_mbar>[+-]?\d+)mbar$")
_DBAR_DEGC_RE = re.compile(
    r"\b(?P<pressure_dbar>[+-]?\d+)dbar,\s*(?P<temperature_degc>[+-]?\d+)degC\b"
)
_INTERNAL_PRESSURE_RE = re.compile(
    r"\binternal pressure\s+(?P<internal_pressure_pa>[+-]?\d+)Pa\b"
)
_PINT_RE = re.compile(r"\bPint\s+(?P<internal_pressure_pa>[+-]?\d+)Pa\b")
_PEXT_RE = re.compile(
    r"\bPext\s+(?P<external_pressure_mbar>[+-]?\d+)mbar\s+"
    r"\(rng\s+(?P<external_pressure_range_mbar>[+-]?\d+)mbar\)"
)
_BATTERY_RE = re.compile(
    r"\bbattery\s+(?P<mv>[+-]?\d+)mV,\s+(?P<ua>[+-]?\d+)uA\b",
    re.IGNORECASE,
)
_VBAT_RE = re.compile(
    r"\bVbat\s+(?P<mv>[+-]?\d+)mV\s+\(min\s+(?P<minimum_mv>[+-]?\d+)mV\)",
    re.IGNORECASE,
)
_GPS_POSITION_RE = re.compile(
    r"(?:Latitude\s*:\s*)?"
    r"(?P<latitude>[NS]\d+deg\d+(?:\.\d+)?mn)\s*,\s*"
    r"(?:Longitude\s*:\s*)?"
    r"(?P<longitude>[EW]\d+deg\d+(?:\.\d+)?mn)",
    re.IGNORECASE,
)
_HDOP_RE = re.compile(r"\bhdop\s+(?P<hdop>[+-]?\d+(?:\.\d+)?)", re.IGNORECASE)
_VDOP_RE = re.compile(r"\bvdop\s+(?P<vdop>[+-]?\d+(?:\.\d+)?)", re.IGNORECASE)
_GPSACK_RE = re.compile(r"\$?GPSACK:(?P<payload>[^;]+)")
_GPSOFF_RE = re.compile(r"\$?GPSOFF:(?P<offset>[+-]?\d+)")
_CTD_SAMPLE_RE = re.compile(
    r"\bP\s*(?P<pressure>[+-]?\d+)\s*,\s*"
    r"T\s*(?P<temperature>[+-]?\d+)\s*,\s*"
    r"S\s*(?P<salinity>[+-]?\d+)\b"
)


@dataclass(slots=True)
class LogJsonlSummary:
    """Summary of generated LOG-derived JSONL streams."""

    total_records: int
    acquisition_records: int
    ascent_request_records: int
    gps_records: int
    pressure_temperature_records: int
    battery_records: int
    parameter_records: int
    testmode_records: int
    ctd_records: int
    iridium_records: int
    unclassified_records: int
    ordinary_log_lines_examined: int
    source_line_assignments: int
    duplicate_assignments: int
    missing_assignments: int
    family_record_counts: dict[str, int]
    family_source_line_counts: dict[str, int]
    acquisition_state_counts: dict[str, int]
    acquisition_evidence_kind_counts: dict[str, int]
    ascent_request_state_counts: dict[str, int]
    gps_record_kind_counts: dict[str, int]

    @property
    def transmission_records(self) -> int:
        """Backward-compatible alias for the renamed Iridium family count."""

        return self.iridium_records

@dataclass(slots=True)
class _FamilyAssignment:
    family: str
    record: dict[str, object]


def output_filenames(instrument_serial: str) -> dict[str, str]:
    """Return LOG-derived output filenames for one instrument serial."""

    return record_filenames(LOG_RECORD_FILENAMES, instrument_serial)


def _common_log_record_fields(
    entry: OperationalLogEntry,
    *,
    instrument_id: str,
) -> dict[str, object]:
    """Return shared provenance and source fields for LOG-derived records."""

    fields: dict[str, object] = {
        "instrument_id": instrument_id,
        **source_provenance_fields(entry.source_file),
        "source_container": "log",
        "record_time": format_utc_datetime(entry.time),
        "log_epoch_time": _log_epoch_time(entry),
        "subsystem": entry.subsystem,
        "code": entry.code,
        "message": entry.message,
    }
    if entry.line_number is not None:
        fields["source_line_number"] = entry.line_number
    return fields


def write_log_jsonl_families(
    log_paths: Iterable[Path | PreparedLog],
    output_dir: Path,
    *,
    instrument_id: str | None = None,
    instrument_serial: str | None = None,
    run_id: str | None = None,
    fail_on_malformed: bool = False,
    malformed_log_lines: list[dict[str, object]] | None = None,
    skipped_log_files: list[dict[str, object]] | None = None,
) -> LogJsonlSummary:
    """Write normalized LOG families from native or prepared source text."""

    output_dir.mkdir(parents=True, exist_ok=True)
    sources = sorted(
        (item if isinstance(item, PreparedLog) else PreparedLog(Path(item), Path(item)) for item in log_paths),
        key=lambda source: source.read_path,
    )
    sorted_paths = [source.read_path for source in sources]
    output_instrument_serial = resolve_output_instrument_serial(
        sorted_paths,
        instrument_serial=instrument_serial, source_kind="LOG",
    )
    rendered_output_filenames = output_filenames(output_instrument_serial)
    output_paths = {
        name: output_dir / filename
        for name, filename in rendered_output_filenames.items()
    }

    family_counts: Counter[str] = Counter()
    source_file_indexes = {path: index for index, path in enumerate(sorted_paths)}
    ordinary_line_keys: set[_SourceLineKey] = set()
    assignment_counts: Counter[_SourceLineKey] = Counter()
    family_source_line_counter: Counter[str] = Counter()
    acquisition_state_counter: Counter[str] = Counter()
    acquisition_evidence_kind_counter: Counter[str] = Counter()
    ascent_request_state_counter: Counter[str] = Counter()
    gps_record_kind_counter: Counter[str] = Counter()

    with ExitStack() as stack:
        handles = {
            family: stack.enter_context(path.open("w", encoding="utf-8"))
            for family, path in output_paths.items()
        }
        for source in sources:
            path = source.read_path
            authoritative_source = source.raw_path
            path_instrument_id = instrument_id or fallback_instrument_id(
                authoritative_source
            )
            path_instrument_serial = output_instrument_serial
            provenance = source.provenance or {}

            def _record_malformed_line(
                line_number: int,
                raw_line: str,
                error: str,
            ) -> None:
                if fail_on_malformed:
                    raise ValueError(
                        f"Malformed LOG line {line_number} in {authoritative_source}: {error}"
                    )
                if malformed_log_lines is None or run_id is None:
                    return
                malformed_log_lines.append(
                    {
                        "run_id": run_id,
                        "instrument_id": path_instrument_id,
                        "instrument_serial": path_instrument_serial,
                        "source_file": authoritative_source.as_posix(),
                        "line_number": line_number,
                        "raw_line": raw_line,
                        "error": error,
                    }
                )
            try:
                for item in iter_log_source_units(
                    path,
                    on_malformed_line=_record_malformed_line,
                ):
                    if isinstance(item, OperationalLogEntry):
                        source_keys = _source_line_keys_for_entry(
                            item, source_file_indexes=source_file_indexes,
                        )
                        item.source_file = authoritative_source
                        assignment = _classify_log_line(item, instrument_id=path_instrument_id)
                    else:
                        source_keys = _source_line_keys_for_episode(
                            item, source_file=path, source_file_indexes=source_file_indexes,
                        )
                        assignment = _FamilyAssignment(
                            item.family, _build_grouped_episode_record(
                                item, instrument_id=path_instrument_id, source_file=authoritative_source,
                            ),
                        )
                    family = assignment.family
                    record = with_record_metadata(assignment.record, path_instrument_serial)
                    record.update(provenance)
                    write_jsonl_line(handles[family], record)
                    family_counts[family] += 1
                    ordinary_line_keys.update(source_keys)
                    _record_source_line_assignments(
                        assignment_counts, family_source_line_counter,
                        family=family, source_keys=source_keys,
                    )
                    if family == "acquisition":
                        acquisition_state_counter[record["acquisition_state"]] += 1
                        acquisition_evidence_kind_counter[record["acquisition_evidence_kind"]] += 1
                    elif family == "ascent_request":
                        ascent_request_state_counter[record["ascent_request_state"]] += 1
                    elif family == "gps":
                        gps_record_kind_counter[record["gps_record_kind"]] += 1
            except OSError as exc:
                if skipped_log_files is None or run_id is None:
                    raise
                skipped_log_files.append(
                    {
                        "run_id": run_id,
                        "instrument_id": path_instrument_id,
                        "instrument_serial": path_instrument_serial,
                        "source_file": authoritative_source.as_posix(),
                        "error": str(exc),
                        "skipped_at": utc_now(),
                    }
                )
                continue
            except Exception as exc:
                raise ValueError(f"Error while normalizing LOG file {path}: {exc}") from exc

    duplicate_assignments = sum(
        count - 1 for count in assignment_counts.values() if count > 1
    )
    missing_assignments = sum(
        1 for key in ordinary_line_keys if assignment_counts.get(key, 0) == 0
    )
    if duplicate_assignments or missing_assignments:
        duplicate_examples = [
            f"{_source_line_key_example(source_key, source_paths=sorted_paths)} -> {count}"
            for source_key, count in assignment_counts.items()
            if count > 1
        ][:3]
        missing_examples = [
            _source_line_key_example(source_key, source_paths=sorted_paths)
            for source_key in ordinary_line_keys
            if assignment_counts.get(source_key, 0) == 0
        ][:3]
        example_parts = []
        examples_text = " " + " ".join(example_parts) if example_parts else ""
        raise ValueError(
            "LOG source-line assignment invariant failed: "
            f"ordinary_lines={len(ordinary_line_keys)} "
            f"assignments={sum(assignment_counts.values())} "
            f"duplicates={duplicate_assignments} missing={missing_assignments}"
            f"{examples_text}"
        )
    family_record_counts = {
        rendered_output_filenames[family]: family_counts[family]
        for family in LOG_RECORD_FILENAMES
    }
    family_source_line_counts = {
        rendered_output_filenames[family]: family_source_line_counter[family]
        for family in LOG_RECORD_FILENAMES
    }

    return LogJsonlSummary(
        total_records=sum(family_counts.values()),
        acquisition_records=family_counts["acquisition"],
        ascent_request_records=family_counts["ascent_request"],
        gps_records=family_counts["gps"],
        pressure_temperature_records=family_counts["pressure_temperature"],
        battery_records=family_counts["battery"],
        parameter_records=family_counts["parameter"],
        testmode_records=family_counts["testmode"],
        ctd_records=family_counts["ctd"],
        iridium_records=family_counts["iridium"],
        unclassified_records=family_counts["unclassified"],
        ordinary_log_lines_examined=len(ordinary_line_keys),
        source_line_assignments=sum(assignment_counts.values()),
        duplicate_assignments=duplicate_assignments,
        missing_assignments=missing_assignments,
        family_record_counts=family_record_counts,
        family_source_line_counts=family_source_line_counts,
        acquisition_state_counts=dict(acquisition_state_counter),
        acquisition_evidence_kind_counts=dict(acquisition_evidence_kind_counter),
        ascent_request_state_counts=dict(ascent_request_state_counter),
        gps_record_kind_counts=dict(gps_record_kind_counter),
    )


def _build_grouped_episode_record(
    episode: LogEpisode,
    *,
    instrument_id: str,
    source_file: Path,
) -> dict[str, object]:
    """Build the record for a complete grouped episode, preserving its consumed lines."""
    if episode.family == "iridium":
        return _build_iridium_session_record(
            episode,
            instrument_id=instrument_id,
            source_file=source_file,
        )

    timestamped_lines = [line for line in episode.lines if line.time is not None and line.log_epoch_time is not None]
    if not timestamped_lines:
        raise ValueError(f"{episode.family} episode has no timestamped lines")
    first_line = timestamped_lines[0]
    last_line = timestamped_lines[-1]
    record: dict[str, object] = {
        "instrument_id": instrument_id,
        **source_provenance_fields(source_file),
        "episode_index": episode.episode_index,
        "line_start_index": first_line.line_number,
        "line_end_index": last_line.line_number,
        "source_line_numbers": [line.line_number for line in episode.lines],
        "start_record_time": format_utc_datetime(first_line.time),
        "end_record_time": format_utc_datetime(last_line.time),
        "start_log_epoch_time": first_line.log_epoch_time,
        "end_log_epoch_time": last_line.log_epoch_time,
        "raw_lines": [line.raw_line for line in episode.lines],
    }
    if episode.family == "ctd":
        ctd_samples = _ctd_samples_for_episode(episode)
        record["ctd_sample_count"] = len(ctd_samples)
        record["ctd_samples"] = ctd_samples
    return record


def _build_iridium_session_record(
    episode: LogEpisode,
    *,
    instrument_id: str,
    source_file: Path,
) -> dict[str, object]:
    """Preserve a session and its literal events in one record."""
    timestamped_lines = [
        line
        for line in episode.lines
        if line.time is not None and line.log_epoch_time is not None
    ]
    if not timestamped_lines:
        raise ValueError("iridium episode has no timestamped lines")
    first_line = timestamped_lines[0]
    last_line = timestamped_lines[-1]
    events = _iridium_events_for_episode(episode)
    return {
        "instrument_id": instrument_id,
        **source_provenance_fields(source_file),
        "source_container": "log",
        "session_index": episode.episode_index,
        "session_kind": episode.group_kind or "event_sequence",
        "line_start_index": first_line.line_number,
        "line_end_index": last_line.line_number,
        "source_line_numbers": [line.line_number for line in episode.lines],
        "start_record_time": format_utc_datetime(first_line.time),
        "end_record_time": format_utc_datetime(last_line.time),
        "start_log_epoch_time": first_line.log_epoch_time,
        "end_log_epoch_time": last_line.log_epoch_time,
        "iridium_event_count": len(events),
        "iridium_events": events,
        "raw_lines": [line.raw_line for line in episode.lines],
    }


def _iridium_events_for_episode(episode: LogEpisode) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for line in episode.lines:
        tagged_line = parse_tagged_log_line(line.raw_line)
        if tagged_line is None:
            continue
        event: dict[str, object] = {
            "source_line_number": line.line_number,
            "record_time": (
                format_utc_datetime(line.time) if line.time is not None else None
            ),
            "log_epoch_time": line.log_epoch_time,
            "subsystem": tagged_line.subsystem,
            "code": tagged_line.code,
            "message": tagged_line.message,
            **parse_iridium_event(tagged_line.message),
            "raw_line": line.raw_line,
        }
        events.append(event)
    return events


def _ctd_samples_for_episode(episode: LogEpisode) -> list[dict[str, object]]:
    samples: list[dict[str, object]] = []
    for line in episode.lines:
        tagged_line = parse_tagged_log_line(line.raw_line)
        if tagged_line is None:
            continue
        match = _CTD_SAMPLE_RE.search(tagged_line.message)
        if match is None:
            continue
        pressure = match.group("pressure")
        temperature = match.group("temperature")
        salinity = match.group("salinity")
        samples.append(
            {
                "source_line_number": line.line_number,
                "raw_values": {
                    "P": pressure,
                    "T": temperature,
                    "S": salinity,
                },
                "pressure_cbar_tenths": int(pressure),
                "temperature_mdegc_tenths": int(temperature),
                "salinity_psu_thousandths": int(salinity),
            }
        )
    return samples


def _source_line_keys_for_entry(
    entry: OperationalLogEntry,
    *,
    source_file_indexes: dict[Path, int],
) -> set[_SourceLineKey]:
    if entry.line_number is None:
        raise ValueError(f"Parsed LOG entry is missing source line number: {entry.raw_line!r}")
    return {(source_file_indexes[entry.source_file], entry.line_number)}


def _source_line_keys_for_episode(
    episode: LogEpisode,
    *,
    source_file: Path,
    source_file_indexes: dict[Path, int],
) -> set[_SourceLineKey]:
    return {
        (source_file_indexes[source_file], line.line_number)
        for line in episode.lines
        if line.raw_line.strip()
    }


def _record_source_line_assignments(
    assignment_counts: Counter[_SourceLineKey],
    family_source_line_counter: Counter[str],
    *,
    family: str,
    source_keys: set[_SourceLineKey],
) -> None:
    """Track each consumed source line and its destination family."""
    for source_key in source_keys:
        assignment_counts[source_key] += 1
        family_source_line_counter[family] += 1


def _source_line_key_example(
    source_key: _SourceLineKey,
    *,
    source_paths: list[Path],
) -> str:
    source_file_index, line_number = source_key
    source_path = source_paths[source_file_index]
    raw_line = _read_source_line(source_path, line_number)
    return f"{source_path.as_posix()}:{line_number} {raw_line!r}"


def _read_source_line(source_path: Path, line_number: int) -> str:
    with source_path.open("r", encoding="utf-8", errors="replace") as handle:
        for current_line_number, raw_line in enumerate(handle, start=1):
            if current_line_number == line_number:
                return raw_line.rstrip("\r\n")
    return "<line unavailable>"


def _severity(message: str) -> str | None:
    if "<ERR>" in message:
        return "err"
    if "<WARN>" in message or "<WRN>" in message:
        return "warn"
    return None


def _classify_log_line(
    entry: OperationalLogEntry,
    *,
    instrument_id: str,
) -> _FamilyAssignment:
    """Assign one ordinary entry to a specific family or the unclassified family."""
    match = _single_specific_family_match(entry, instrument_id=instrument_id)
    if match is not None:
        return match

    return _FamilyAssignment(
        family="unclassified",
        record={
            **_common_log_record_fields(entry, instrument_id=instrument_id),
            **_rollover_fields(entry),
            "severity": _severity(entry.message),
            "unclassified_reason": "no_family_match",
            "raw_line": entry.raw_line,
        },
    )


def _collect_specific_family_matches(
    entry: OperationalLogEntry,
    *,
    instrument_id: str,
) -> list[_FamilyAssignment]:
    matches: list[_FamilyAssignment] = []
    for family, record in (
        ("acquisition", _classify_acquisition(entry, instrument_id=instrument_id)),
        ("ascent_request", _classify_ascent_request(entry, instrument_id=instrument_id)),
        ("gps", _classify_gps(entry, instrument_id=instrument_id)),
        (
            "pressure_temperature",
            _classify_pressure_temperature(entry, instrument_id=instrument_id),
        ),
        ("battery", _classify_battery(entry, instrument_id=instrument_id)),
    ):
        if record is not None:
            matches.append(_FamilyAssignment(family=family, record=record))
    return matches


def _single_specific_family_match(
    entry: OperationalLogEntry,
    *,
    instrument_id: str,
) -> _FamilyAssignment | None:
    """Reject overlapping classifications so a source line can only be routed once."""
    matches = _collect_specific_family_matches(entry, instrument_id=instrument_id)
    if len(matches) <= 1:
        return matches[0] if matches else None

    families = ", ".join(match.family for match in matches)
    raise ValueError(
        "Operational derived-family multi-match: "
        f"{families} for line {entry.raw_line!r}"
    )


def _classify_acquisition(
    entry: OperationalLogEntry,
    *,
    instrument_id: str,
) -> dict[str, object] | None:
    normalized_message = " ".join(entry.message.lower().split())
    mapping = {
        "acq started": ("started", "transition"),
        "acq stopped": ("stopped", "transition"),
        "acq already started": ("started", "assertion"),
        "acq already stopped": ("stopped", "assertion"),
    }
    details = mapping.get(normalized_message)
    if details is None:
        return None

    acquisition_state, acquisition_evidence_kind = details
    return {
        **_common_log_record_fields(entry, instrument_id=instrument_id),
        "acquisition_state": acquisition_state,
        "acquisition_evidence_kind": acquisition_evidence_kind,
        "raw_line": entry.raw_line,
    }


def _classify_ascent_request(
    entry: OperationalLogEntry,
    *,
    instrument_id: str,
) -> dict[str, object] | None:
    normalized_message = " ".join(entry.message.lower().split())
    mapping = {
        "ascent request accepted": "accepted",
        "ascent request rejected": "rejected",
    }
    ascent_request_state = mapping.get(normalized_message)
    if ascent_request_state is None:
        return None

    return {
        **_common_log_record_fields(entry, instrument_id=instrument_id),
        "ascent_request_state": ascent_request_state,
        "raw_line": entry.raw_line,
    }


def _classify_gps(entry: OperationalLogEntry, *, instrument_id: str) -> dict[str, object] | None:
    message = entry.message.strip()
    gps_record_kind: str | None = None
    raw_values: dict[str, str] | None = None

    if "GPS fix..." in message:
        gps_record_kind = "fix_attempt"
    else:
        position_match = _GPS_POSITION_RE.search(message)
        hdop_match = _HDOP_RE.search(message)
        vdop_match = _VDOP_RE.search(message)
        gpsack_match = _GPSACK_RE.search(message)
        gpsoff_match = _GPSOFF_RE.search(message)

        if position_match is not None:
            gps_record_kind = "fix_position"
            raw_values = {
                "latitude": position_match.group("latitude"),
                "longitude": position_match.group("longitude"),
            }
        elif hdop_match is not None or vdop_match is not None:
            gps_record_kind = "dop"
            raw_values = {}
            if hdop_match is not None:
                raw_values["hdop"] = hdop_match.group("hdop")
            if vdop_match is not None:
                raw_values["vdop"] = vdop_match.group("vdop")
        elif gpsack_match is not None:
            gps_record_kind = "gps_ack"
            raw_values = {"gpsack": gpsack_match.group("payload")}
        elif gpsoff_match is not None:
            gps_record_kind = "gps_off"
            raw_values = {"gpsoff": gpsoff_match.group("offset")}

    if gps_record_kind is None:
        return None

    return {
        **_common_log_record_fields(entry, instrument_id=instrument_id),
        "gps_record_kind": gps_record_kind,
        "raw_values": raw_values,
        "raw_line": entry.raw_line,
    }


def _classify_pressure_temperature(
    entry: OperationalLogEntry,
    *,
    instrument_id: str,
) -> dict[str, object] | None:
    common_fields = _common_log_record_fields(entry, instrument_id=instrument_id)

    match = _PRESS_TEMP_RE.search(entry.message)
    if match is not None:
        return {
            **common_fields,
            "pressure_mbar": int(match.group("pressure_mbar")),
            "temperature_mdegc": int(match.group("temperature_mdegc")),
            "raw_line": entry.raw_line,
        }

    match = _STANDALONE_PRESSURE_MBAR_RE.search(entry.message)
    if match is not None:
        return {
            **common_fields,
            "pressure_mbar": int(match.group("pressure_mbar")),
            "raw_line": entry.raw_line,
        }

    match = _DBAR_DEGC_RE.search(entry.message)
    if match is not None:
        return {
            **common_fields,
            "pressure_dbar": int(match.group("pressure_dbar")),
            "temperature_degc": int(match.group("temperature_degc")),
            "raw_line": entry.raw_line,
        }

    for pressure_re in (_INTERNAL_PRESSURE_RE, _PINT_RE):
        match = pressure_re.search(entry.message)
        if match is not None:
            return {
                **common_fields,
                "internal_pressure_pa": int(match.group("internal_pressure_pa")),
                "raw_line": entry.raw_line,
            }

    match = _PEXT_RE.search(entry.message)
    if match is not None:
        return {
            **common_fields,
            "external_pressure_mbar": int(match.group("external_pressure_mbar")),
            "external_pressure_range_mbar": int(
                match.group("external_pressure_range_mbar")
            ),
            "raw_line": entry.raw_line,
        }

    return None


def _classify_battery(
    entry: OperationalLogEntry,
    *,
    instrument_id: str,
) -> dict[str, object] | None:
    match = _BATTERY_RE.search(entry.message)
    if match is not None:
        return {
            **_common_log_record_fields(entry, instrument_id=instrument_id),
            "battery_record_kind": "voltage_current",
            "voltage_mv": int(match.group("mv")),
            "current_ua": int(match.group("ua")),
            "minimum_voltage_mv": None,
            "raw_line": entry.raw_line,
        }

    match = _VBAT_RE.search(entry.message)
    if match is not None:
        return {
            **_common_log_record_fields(entry, instrument_id=instrument_id),
            "battery_record_kind": "vbat_summary",
            "voltage_mv": int(match.group("mv")),
            "current_ua": None,
            "minimum_voltage_mv": int(match.group("minimum_mv")),
            "raw_line": entry.raw_line,
        }

    return None


def _rollover_fields(entry: OperationalLogEntry) -> dict[str, object]:
    target = rollover_target(entry.message)
    return {"switched_to_log_file": target} if target is not None else {}


def _log_epoch_time(entry: OperationalLogEntry) -> str:
    return entry.raw_line.split(":", maxsplit=1)[0]
