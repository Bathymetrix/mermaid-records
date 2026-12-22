# SPDX-License-Identifier: MIT

"""Low-level interfaces for parsing raw MER files."""

from __future__ import annotations

from datetime import datetime
import math
from pathlib import Path
import re
from typing import Callable, Iterator

from .format_datetime import parse_source_datetime
from .models import MerEventBlock, MerFileMetadata

_SECTION_RE = re.compile(
    rb"<(?P<name>ENVIRONMENT|PARAMETERS)>(?P<body>.*?)</(?P=name)>",
    re.DOTALL,
)
_INFO_RE = re.compile(rb"<INFO (?P<body>[^>]+)/>")
_FORMAT_RE = re.compile(rb"<FORMAT (?P<body>[^>]+)/>")
_ATTR_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_\[\]]*)=([^\s>]+)")
_BARE_TAG_RE = re.compile(r"^<(?P<tag>[A-Z0-9_]+)\s+(?P<value>[^>]+?)\s*/>$")

_DATA_OPEN_TAG = b"<DATA>"
_DATA_CLOSE_TAG = b"</DATA>"
_DATA_LEADING_FRAME = b"\n\r"
_DATA_TRAILING_FRAME = b"\n\r\t"

type MalformedMerBlockCallback = Callable[[int | None, str, str, str], None]


def parse_mer_file(path: Path) -> tuple[MerFileMetadata, list[MerEventBlock]]:
    """Parse the metadata and events, raising on malformed structure."""
    return _parse_file(path, recoverable=False, on_malformed_block=None)


def parse_mer_file_recoverable(
    path: Path,
    *,
    on_malformed_block: MalformedMerBlockCallback | None = None,
) -> tuple[MerFileMetadata, list[MerEventBlock]]:
    """Parse recoverable metadata and events, reporting malformed sections."""
    return _parse_file(path, recoverable=True, on_malformed_block=on_malformed_block)


def _parse_file(
    path: Path,
    *,
    recoverable: bool,
    on_malformed_block: MalformedMerBlockCallback | None,
) -> tuple[MerFileMetadata, list[MerEventBlock]]:
    data = path.read_bytes()
    metadata = _parse_metadata(
        path, data, recoverable=recoverable, on_malformed_block=on_malformed_block,
    )
    blocks = list(_iter_events(
        path, data, recoverable=recoverable, on_malformed_block=on_malformed_block,
    ))
    if recoverable and data.strip() and not (
        metadata.raw_environment_lines or metadata.raw_parameter_lines or blocks
    ):
        raise OSError("MER structure unreadable: no recoverable ENVIRONMENT, PARAMETERS, or EVENT content")
    return metadata, blocks


def iter_mer_event_blocks(path: Path, data: bytes | None = None) -> Iterator[MerEventBlock]:
    """Yield length-aware MER event blocks, raising on malformed structure."""
    yield from _iter_events(
        path, data if data is not None else path.read_bytes(),
        recoverable=False, on_malformed_block=None,
    )


def iter_mer_event_blocks_recoverable(
    path: Path, data: bytes | None = None,
    *,
    on_malformed_block: MalformedMerBlockCallback | None = None,
) -> Iterator[MerEventBlock]:
    """Yield valid events and report malformed blocks before resuming at a later event."""
    yield from _iter_events(
        path, data if data is not None else path.read_bytes(),
        recoverable=True, on_malformed_block=on_malformed_block,
    )


def _iter_events(
    path: Path, data: bytes,
    *,
    recoverable: bool,
    on_malformed_block: MalformedMerBlockCallback | None,
) -> Iterator[MerEventBlock]:
    """Scan once, advancing past the complete payload before searching for another EVENT."""
    cursor = 0
    block_index = -1
    while (event_start := data.find(b"<EVENT>", cursor)) != -1:
        block_index += 1
        next_start = data.find(b"<EVENT>", event_start + len(b"<EVENT>"))
        boundary = next_start if next_start != -1 else len(data)
        try:
            body, payload, cursor = _read_event(data, event_start, boundary)
        except ValueError as exc:
            if not recoverable:
                raise
            _report_malformed_block(
                on_malformed_block,
                block_index=block_index,
                block_kind="event_data",
                raw_block=data[event_start:boundary].decode("ascii", "backslashreplace"),
                error=str(exc),
            )
            cursor = boundary
            continue

        header = body.split(_DATA_OPEN_TAG, 1)[0]
        info_line = _extract_tag_line(header, _INFO_RE)
        format_line = _extract_tag_line(header, _FORMAT_RE)
        if info_line is None:
            if not recoverable:
                raise ValueError("EVENT block missing INFO tag")
            _report_malformed_block(
                on_malformed_block,
                block_index=block_index,
                block_kind="event_info",
                raw_block=body.decode("ascii", "backslashreplace"),
                error="missing INFO tag",
            )
            continue
        info_attrs = parse_attributes(info_line)
        format_attrs = parse_attributes(format_line)
        block_kind = "event_info"
        raw_block = info_line
        try:
            date = _parse_datetime(info_attrs.get("DATE"))
            pressure_mbar = _parse_float(info_attrs.get("PRESSURE"))
            temperature_c = _parse_float(info_attrs.get("TEMPERATURE"))
            criterion = _parse_float(info_attrs.get("CRITERION"))
            snr = _parse_float(info_attrs.get("SNR"))
            trig = _parse_int(info_attrs.get("TRIG"))
            detrig = _parse_int(info_attrs.get("DETRIG"))
            block_kind = "event_format"
            raw_block = format_line
            bytes_per_sample = _parse_int(format_attrs.get("BYTES_PER_SAMPLE"))
            sampling_rate_hz = _parse_float(format_attrs.get("SAMPLING_RATE"))
            stages = _parse_int(format_attrs.get("STAGES"))
            normalized = _parse_bool(format_attrs.get("NORMALIZED"))
            length_samples = _parse_int(format_attrs.get("LENGTH"))
        except (ValueError, OverflowError) as exc:
            if not recoverable:
                raise
            _report_malformed_block(
                on_malformed_block, block_index=block_index,
                block_kind=block_kind, raw_block=raw_block, error=str(exc),
            )
            continue

        yield MerEventBlock(
            date=date,
            pressure_mbar=pressure_mbar,
            temperature_c=temperature_c,
            criterion=criterion,
            snr=snr,
            trig=trig,
            detrig=detrig,
            endianness=format_attrs.get("ENDIANNESS"),
            bytes_per_sample=bytes_per_sample,
            sampling_rate_hz=sampling_rate_hz,
            stages=stages,
            normalized=normalized,
            length_samples=length_samples,
            raw_info_line=info_line,
            raw_format_line=format_line,
            data_payload=payload,
            source_file=path,
        )


def _parse_metadata(
    path: Path, data: bytes,
    *,
    recoverable: bool,
    on_malformed_block: MalformedMerBlockCallback | None,
) -> MerFileMetadata:
    """Preserve metadata lines and apply their literal fields under the chosen policy."""
    metadata = MerFileMetadata(
        board=None, software_version=None, dive_id=None, dive_event_count=None,
        pool_event_count=None, pool_size_bytes=None, source_file=path,
    )
    for section_name, block_kind, raw_lines, apply_line in (
        ("ENVIRONMENT", "environment", metadata.raw_environment_lines, _apply_environment_metadata_line),
        ("PARAMETERS", "parameter", metadata.raw_parameter_lines, _apply_parameter_metadata_line),
    ):
        sections = _extract_sections(data, section_name.encode())
        if recoverable:
            for section_index, section in enumerate(sections[1:], start=1):
                _report_malformed_block(
                    on_malformed_block,
                    block_index=section_index,
                    block_kind="repeated_metadata_section",
                    raw_block=section.decode("ascii", "backslashreplace"),
                    error=f"repeated complete {section_name} section preserved in normalized records",
                )
        for line in _split_tag_lines(b"\n".join(sections)):
            try:
                if recoverable and not _looks_like_tag_line(line.strip()):
                    raise ValueError(f"malformed {section_name} tag line")
                apply_line(metadata, line.strip())
            except (ValueError, OverflowError) as exc:
                if not recoverable:
                    raise
                _report_malformed_block(
                    on_malformed_block, block_index=None,
                    block_kind=block_kind, raw_block=line, error=str(exc),
                )
                continue
            raw_lines.append(line)
    return metadata


def _apply_environment_metadata_line(metadata: MerFileMetadata, stripped_line: str) -> None:
    if stripped_line.startswith("<BOARD "):
        metadata.board = parse_bare_tag_value(stripped_line, "BOARD")
    elif stripped_line.startswith("<SOFTWARE "):
        metadata.software_version = parse_bare_tag_value(stripped_line, "SOFTWARE")
        metadata.software = metadata.software_version
    elif stripped_line.startswith("<DIVE "):
        attrs = parse_attributes(stripped_line)
        metadata.dive_id = _parse_int(attrs.get("ID"))
        metadata.dive_event_count = _parse_int(attrs.get("EVENTS"))
        metadata.dive_declared_event_count = metadata.dive_event_count
    elif stripped_line.startswith("<POOL "):
        attrs = parse_attributes(stripped_line)
        metadata.pool_event_count = _parse_int(attrs.get("EVENTS"))
        metadata.pool_size_bytes = _parse_int(attrs.get("SIZE"))
        metadata.pool_declared_event_count = metadata.pool_event_count
        metadata.pool_declared_size_bytes = metadata.pool_size_bytes
    elif stripped_line.startswith("<GPSINFO "):
        attrs = parse_attributes(stripped_line)
        metadata.gps_fixes.append(
            {
                "date": attrs.get("DATE", ""),
                "lat": attrs.get("LAT", ""),
                "lon": attrs.get("LON", ""),
            }
        )
    elif stripped_line.startswith("<DRIFT "):
        attrs = parse_attributes(stripped_line)
        metadata.drifts.append(
            {
                "sec": _parse_int(attrs.get("SEC")),
                "usec": _parse_int(attrs.get("USEC")),
            }
        )
    elif stripped_line.startswith("<CLOCK "):
        attrs = parse_attributes(stripped_line)
        hz = _parse_int(attrs.get("Hz"))
        if hz is not None:
            metadata.clock_frequencies_hz.append(hz)
    elif stripped_line.startswith("<SAMPLE "):
        attrs = parse_attributes(stripped_line)
        metadata.sample_min = _parse_int(attrs.get("MIN"))
        metadata.sample_max = _parse_int(attrs.get("MAX"))
    elif stripped_line.startswith("<TRUE_SAMPLE_FREQ "):
        attrs = parse_attributes(stripped_line)
        metadata.true_sample_freq_hz = _parse_float(attrs.get("FS_Hz"))


def _apply_parameter_metadata_line(metadata: MerFileMetadata, stripped_line: str) -> None:
    if stripped_line.startswith("<ADC "):
        attrs = parse_attributes(stripped_line)
        metadata.adc_gain = _parse_int(attrs.get("GAIN"))
        metadata.adc_buffer = attrs.get("BUFFER")
    elif stripped_line.startswith("<STANFORD_PROCESS "):
        attrs = parse_attributes(stripped_line)
        metadata.stanford_process_duration_h = _parse_int(
            attrs.get("DURATION_h") or attrs.get("DURATION_H")
        )
        metadata.stanford_process_period_h = _parse_int(
            attrs.get("PROCESS_PERIOD_h") or attrs.get("PROCESS_PERIOD_H")
        )
        metadata.stanford_process_window_len = _parse_int(attrs.get("WINDOW_LEN"))
        metadata.stanford_process_window_type = attrs.get("WINDOW_TYPE")
        metadata.stanford_process_overlap_percent = _parse_int(
            attrs.get("OVERLAP_PERCENT")
        )
        metadata.stanford_process_db_offset = _parse_float(
            attrs.get("dB_OFFSET") or attrs.get("DB_OFFSET")
        )
    elif stripped_line.startswith("<MISC "):
        attrs = parse_attributes(stripped_line)
        metadata.upload_max = attrs.get("UPLOAD_MAX")


def _extract_sections(data: bytes, section_name: bytes) -> list[bytes]:
    """Extract all complete named top-level section bodies in source order."""

    return [
        match.group("body")
        for match in _SECTION_RE.finditer(data)
        if match.group("name") == section_name
    ]


def _split_tag_lines(section: bytes) -> list[str]:
    """Split a decoded section into non-empty raw tag lines."""

    text = section.decode("ascii", "ignore")
    return [line for line in text.splitlines() if line.strip()]


def _extract_tag_line(event_body: bytes, pattern: re.Pattern[bytes]) -> str | None:
    """Extract a single INFO or FORMAT tag line from an event body."""

    match = pattern.search(event_body)
    if match is None:
        return None
    return match.group(0).decode("ascii", "ignore")


def _read_event(data: bytes, event_start: int, next_start: int) -> tuple[bytes, bytes, int]:
    """Read one EVENT body and DATA bytes, trusting a valid declared payload length."""
    body_start = event_start + len(b"<EVENT>")
    data_start = data.find(_DATA_OPEN_TAG, body_start, next_start)
    if data_start == -1:
        raise ValueError("EVENT block missing DATA tag")
    prefix = data[body_start:data_start]
    expected = expected_payload_nbytes(parse_attributes(_extract_tag_line(prefix, _FORMAT_RE)))
    payload_start = data_start + len(_DATA_OPEN_TAG)
    if data.startswith(_DATA_LEADING_FRAME, payload_start):
        payload_start += len(_DATA_LEADING_FRAME)

    if expected is not None:
        if expected < 0:
            raise ValueError("negative expected DATA byte count")
        payload_end = payload_start + expected
        close_start = payload_end
        if data.startswith(_DATA_TRAILING_FRAME, close_start):
            close_start += len(_DATA_TRAILING_FRAME)
        if data.startswith(_DATA_CLOSE_TAG, close_start):
            after_data = close_start + len(_DATA_CLOSE_TAG)
            event_end = data.find(b"</EVENT>", after_data)
            following_event = data.find(b"<EVENT>", after_data)
            if event_end == -1 or (following_event != -1 and following_event < event_end):
                raise ValueError("incomplete EVENT block: missing </EVENT>")
            return data[body_start:event_end], data[payload_start:payload_end], event_end + len(b"</EVENT>")

    # Without a usable length, the next EVENT start bounds recovery. It cannot
    # terminate a valid length-framed payload, which was handled above.
    close_start, event_end = _find_event_data_close(data, payload_start, next_start)
    if expected is None and data.find(_DATA_CLOSE_TAG, payload_start, close_start) != -1:
        raise ValueError("ambiguous FORMAT-less DATA block: multiple </DATA> delimiters")
    payload_end = close_start
    if data[payload_end-len(_DATA_TRAILING_FRAME):payload_end] == _DATA_TRAILING_FRAME:
        payload_end -= len(_DATA_TRAILING_FRAME)
    return data[body_start:event_end], data[payload_start:payload_end], event_end + len(b"</EVENT>")


def _find_event_data_close(data: bytes, payload_start: int, boundary: int) -> tuple[int, int]:
    """Find the DATA close tag followed by EVENT framing within the recovery boundary."""
    cursor = payload_start
    while True:
        close_start = data.find(_DATA_CLOSE_TAG, cursor, boundary)
        if close_start == -1:
            raise ValueError("incomplete DATA block: missing </DATA>")
        event_end = data.find(b"</EVENT>", close_start + len(_DATA_CLOSE_TAG), boundary)
        if event_end == -1:
            raise ValueError("incomplete EVENT block: missing </EVENT>")
        if not data[close_start+len(_DATA_CLOSE_TAG):event_end].strip(b" \t\r\n"):
            return close_start, event_end
        cursor = close_start + len(_DATA_CLOSE_TAG)


def expected_payload_nbytes(format_attrs: dict[str, str]) -> int | None:
    """Return the declared DATA byte count when FORMAT supplies both length and sample width."""
    length = format_attrs.get("LENGTH")
    bytes_per_sample = format_attrs.get("BYTES_PER_SAMPLE")
    if length is None or bytes_per_sample is None:
        return None
    return int(length) * int(bytes_per_sample)


def parse_attributes(line: str | None) -> dict[str, str]:
    """Parse XML-like KEY=value attributes from a line."""

    if line is None:
        return {}
    return {key: value for key, value in _ATTR_RE.findall(line)}


def parse_bare_tag_value(line: str, tag_name: str) -> str | None:
    """Parse a single bare value from a tag like <BOARD value />."""

    match = _BARE_TAG_RE.match(line)
    if match is None or match.group("tag") != tag_name:
        return None
    return match.group("value")


def _parse_datetime(value: str | None) -> datetime | None:
    """Parse an ISO-like datetime string conservatively."""

    if value is None:
        return None
    return parse_source_datetime(value)


def _parse_int(value: str | None) -> int | None:
    """Parse an integer value conservatively."""

    if value is None:
        return None
    return int(value)


def _parse_float(value: str | None) -> float | None:
    """Parse a float value conservatively."""

    if value is None:
        return None
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"Non-finite numeric value: {value!r}")
    return parsed


def _parse_bool(value: str | None) -> bool | None:
    """Parse a simple YES/NO boolean value."""

    if value is None:
        return None
    if value == "YES":
        return True
    if value == "NO":
        return False
    return None


def _looks_like_tag_line(line: str) -> bool:
    return line.startswith("<") and line.endswith("/>")


def _report_malformed_block(
    callback: MalformedMerBlockCallback | None,
    *,
    block_index: int | None,
    block_kind: str,
    raw_block: str,
    error: str,
) -> None:
    if callback is not None:
        callback(block_index, block_kind, raw_block, error)
