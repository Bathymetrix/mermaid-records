# SPDX-License-Identifier: MIT

"""Parse LOG text and group explicitly related source lines."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Callable, Iterator

from .format_datetime import parse_source_datetime
from .models import OperationalLogEntry

type MalformedLogLineCallback = Callable[[int, str, str], None]

_LOG_LINE_RE = re.compile(r"^(?P<time>.+?):\[(?P<tag>[^\]]+)\](?P<message>.*)$")
_EPOCH_SECONDS_RE = re.compile(r"^[+-]?\d+$")
# Shared structurally parsed LOG line family for wrapped source-literal
# severity prefixes such as timestamp:<WARN>[TAG]... and timestamp:<ERR>[TAG]...
# Keep this narrow and corpus-driven rather than treating arbitrary <PREFIX>
# forms as generic tagged LOG syntax.
_WRAPPED_TAGGED_LOG_LINE_RE = re.compile(
    r"^(?P<time>.+?):(?P<prefix><(?:ERR|WARN|WRN)>)\[(?P<tag>[^\]]+)\](?P<message>.*)$"
)
_TIMESTAMPED_LINE_RE = re.compile(r"^(?P<time>.+?):(?P<content>.*)$")
_ROLLOVER_BANNER_RE = re.compile(
    r"^\*\*\*\s+switching to\s+(?P<target>.+?)\s+\*\*\*$",
    re.IGNORECASE,
)
_PARAMETER_PREFIX_RE = re.compile(
    r"^\s*(?:"
    r"bypass(?:\s|$)|"
    r"valve(?:\s|$)|"
    r"pump(?:\s|$)|"
    r"rate(?:\s|$)|"
    r"surface(?:\s|$)|"
    r"near(?:\s|$)|"
    r"far(?:\s|$)|"
    r"ascent(?:\s|$)|"
    r"dead(?:\s|$)|"
    r"coeff(?:\s|$)|"
    r"stab(?:\s|$)|"
    r"delay(?:\s|$)|"
    r"mmtime(?:\s|$)|"
    r"p2t37:|"
    r"stage\[0\](?:\s|$)|"
    r"stage\[1\](?:\s|$)"
    r")",
    re.IGNORECASE,
)

_ARTIFACT_PATH_PATTERN = r"(?P<artifact>\d{2,4}/[A-Za-z0-9]+\.(?:MER|LOG|BIN))"
_UPLOADED_ARTIFACT_RE = re.compile(
    rf'"{_ARTIFACT_PATH_PATTERN}" uploaded at (?P<rate>\d+)bytes/s',
    re.IGNORECASE,
)
_UPLOAD_PROGRESS_ARTIFACT_RE = re.compile(
    rf"(?P<byte_count>\d+) bytes in {_ARTIFACT_PATH_PATTERN}",
    re.IGNORECASE,
)
_UPLOAD_RESUME_RE = re.compile(
    rf"peer ask to resume {_ARTIFACT_PATH_PATTERN}"
    rf"(?: \((?P<artifact_size_bytes>\d+)bytes\))?"
    rf" from byte (?P<byte_offset>\d+)",
    re.IGNORECASE,
)
_UPLOAD_ERROR_ARTIFACT_RE = re.compile(
    rf"<ERR>\s*upload\b.*?{_ARTIFACT_PATH_PATTERN}",
    re.IGNORECASE,
)
_UPLOAD_RETRY_RE = re.compile(
    r"transfer interrupted\s*,?\s*retry(?: now)?",
    re.IGNORECASE,
)
_UPLOAD_SESSION_SUMMARY_RE = re.compile(
    r"(?P<uploaded_file_count>\d+) file(?:\(s\)|s)? uploaded",
    re.IGNORECASE,
)
_UPLOAD_DISCONNECT_RE = re.compile(
    r"disconnected after (?P<disconnect_duration_s>\d+)s",
    re.IGNORECASE,
)
_UPLOAD_BATCH_RE = re.compile(r"^Upload data files\.\.\.$", re.IGNORECASE)
_IRIDIUM_START_RE = re.compile(r"^Iridium\.\.\.$", re.IGNORECASE)
_IRIDIUM_CONNECT_RE = re.compile(
    r"connected in (?P<connection_duration_s>\d+)s,\s*"
    r"signal quality (?P<signal_quality>[+-]?\d+)",
    re.IGNORECASE,
)
_IRIDIUM_CONNECT_FAILURE_RE = re.compile(
    r"failed to connect #(?P<connect_attempt>\d+),\s*"
    r"code (?P<failure_code>[+-]?\d+),\s*"
    r"net (?P<network>[+-]?\d+),\s*"
    r"qual (?P<signal_quality>[+-]?\d+),\s*"
    r"dial (?P<dial_attempt>[+-]?\d+)",
    re.IGNORECASE,
)
_IRIDIUM_NO_CONNECTION_RE = re.compile(
    r"no connection after (?P<connection_duration_s>\d+)s",
    re.IGNORECASE,
)
_IRIDIUM_COMMAND_RE = re.compile(
    r"^\$(?P<command_name>[A-Za-z0-9_]+)(?::(?P<command_payload>[^;]*))?;$"
)
_IRIDIUM_COMMAND_SUMMARY_RE = re.compile(
    r"(?P<received_command_count>\d+) cmd(?:\(s\)|s)? received",
    re.IGNORECASE,
)
_IRIDIUM_REMOTE_COMMAND_END_RE = re.compile(
    r"prompt received,\s*remote cmd end",
    re.IGNORECASE,
)
_UPLOAD_FAILED_RE = re.compile(r"<ERR>\s*uploading failed", re.IGNORECASE)

@dataclass(slots=True)
class EpisodeLine:
    line_number: int
    raw_line: str
    time: datetime | None
    log_epoch_time: str | None


@dataclass(slots=True)
class LogEpisode:
    family: str
    episode_index: int
    lines: list[EpisodeLine]
    group_kind: str | None = None


@dataclass(slots=True)
class _ParsedTaggedLogLine:
    time_text: str
    subsystem: str
    code: str | None
    message: str


def iter_operational_log_entries(
    path: Path,
    *,
    on_malformed_line: MalformedLogLineCallback | None = None,
) -> Iterator[OperationalLogEntry]:
    """Yield individual tagged LOG entries, without grouping them into episodes."""
    for line_number, line in _read_log_lines(path):
        if not line.strip():
            continue
        tagged = parse_tagged_log_line(line)
        if tagged is not None:
            try:
                yield _make_entry(path, line_number, line, tagged)
            except (ValueError, OverflowError, OSError) as exc:
                _report_malformed_line(on_malformed_line, line_number=line_number,
                                       raw_line=line, error=str(exc))
        else:
            _report_malformed_line(on_malformed_line, line_number=line_number,
                                   raw_line=line, error="line does not match expected LOG pattern")


def iter_log_source_units(
    path: Path,
    *,
    on_malformed_line: MalformedLogLineCallback | None = None,
) -> Iterator[OperationalLogEntry | LogEpisode]:
    """Yield ordinary entries and contiguous parameter, testmode, CTD and Iridium episodes."""
    episode: LogEpisode | None = None
    episode_indexes = {"parameter": 0, "testmode": 0, "ctd": 0, "iridium": 0}

    for line_number, line in _read_log_lines(path):
        tagged = parse_tagged_log_line(line) if line.strip() else None
        family = None
        group_kind = None
        close_after_line = False
        restart = False
        parameter_line = None

        if episode is not None and episode.family == "testmode":
            family = "testmode"
            close_after_line = tagged is not None and _is_testmode_exit_line(tagged)
        elif tagged is not None:
            if episode is not None and episode.family == "iridium" and _is_iridium_session_line(tagged):
                family = "iridium"
                restart = _is_iridium_start_line(tagged)
                group_kind = "explicit_session" if restart else episode.group_kind
                close_after_line = _is_iridium_end_line(tagged)
            elif _is_testmode_start_line(tagged):
                family = "testmode"
                close_after_line = _is_testmode_exit_line(tagged)
            elif _is_ctd_start_or_continue_line(tagged, active_episode=episode):
                family = "ctd"
            elif _is_iridium_start_line(tagged):
                family = "iridium"
                group_kind = "explicit_session"
            elif _is_iridium_event_line(tagged):
                family = "iridium"
                group_kind = "event_sequence"
                close_after_line = _is_iridium_end_line(tagged)
        elif line.strip():
            parameter_line = _parse_parameter_episode_line(line_number=line_number, line=line)
            if parameter_line is not None:
                family = "parameter"

        if episode is not None and (episode.family != family or restart):
            yield episode
            episode = None

        if family is not None:
            if episode is None:
                episode = LogEpisode(family, episode_indexes[family], [], group_kind)
                episode_indexes[family] += 1
            episode.lines.append(parameter_line or _grouped_line(
                line_number=line_number, raw_line=line, tagged_line=tagged,
            ))
            if close_after_line:
                yield episode
                episode = None
            continue

        if not line.strip():
            continue
        if tagged is not None:
            try:
                yield _make_entry(path, line_number, line, tagged)
            except (ValueError, OverflowError, OSError) as exc:
                _report_malformed_line(on_malformed_line, line_number=line_number,
                                       raw_line=line, error=str(exc))
            continue
        rollover = _parse_rollover_banner(path=path, line=line, line_number=line_number)
        if rollover is not None:
            yield rollover
        else:
            _report_malformed_line(on_malformed_line, line_number=line_number,
                                   raw_line=line, error="line does not match expected LOG pattern")

    if episode is not None:
        yield episode


def _read_log_lines(path: Path) -> Iterator[tuple[int, str]]:
    _validate_log_path(path)
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line_number, raw_line in enumerate(handle, start=1):
            yield line_number, raw_line.rstrip("\r\n")


def _make_entry(path: Path, line_number: int, line: str, tagged: _ParsedTaggedLogLine) -> OperationalLogEntry:
    return OperationalLogEntry(
        time=_parse_time_text(tagged.time_text), subsystem=tagged.subsystem,
        code=tagged.code, message=tagged.message, source_kind="log",
        raw_line=line, source_file=path, line_number=line_number,
    )


def rollover_target(message: str) -> str | None:
    """Return the canonical filename from an explicit LOG rollover banner."""
    match = _ROLLOVER_BANNER_RE.match(message)
    if match is None:
        return None
    return _normalize_parsed_artifact_reference(match.group("target"), default_suffix=".LOG")


def _parse_parameter_episode_line(
    *,
    line_number: int,
    line: str,
) -> EpisodeLine | None:
    match = _TIMESTAMPED_LINE_RE.match(line)
    if match is None:
        return None
    content = match.group("content")
    if _PARAMETER_PREFIX_RE.match(content) is None:
        return None
    return _grouped_line(
        line_number=line_number,
        raw_line=line,
        tagged_line=None,
    )


def _grouped_line(
    *,
    line_number: int,
    raw_line: str,
    tagged_line: _ParsedTaggedLogLine | None = None,
) -> EpisodeLine:
    raw_time: str | None
    if tagged_line is None:
        timestamp_match = _TIMESTAMPED_LINE_RE.match(raw_line)
        if timestamp_match is None:
            return EpisodeLine(
                line_number=line_number,
                raw_line=raw_line,
                time=None,
                log_epoch_time=None,
            )
        raw_time = timestamp_match.group("time")
    else:
        raw_time = tagged_line.time_text
    try:
        parsed_time = _parse_time_text(raw_time)
    except ValueError:
        return EpisodeLine(
            line_number=line_number,
            raw_line=raw_line,
            time=None,
            log_epoch_time=None,
        )
    return EpisodeLine(
        line_number=line_number,
        raw_line=raw_line,
        time=parsed_time,
        log_epoch_time=raw_time,
    )


def _is_testmode_start_line(tagged_line: _ParsedTaggedLogLine) -> bool:
    return tagged_line.subsystem == "TESTMD"


def _is_testmode_exit_line(tagged_line: _ParsedTaggedLogLine) -> bool:
    message = tagged_line.message.strip().lower()
    if tagged_line.subsystem == "TESTMD" and message in {'"q"', '"quit"'}:
        return True
    return message in {
        "end of test mode",
        "reboot mermaid board",
        "reboot float",
    } or message.startswith("rebooting with code")


def _is_ctd_start_or_continue_line(
    tagged_line: _ParsedTaggedLogLine,
    *,
    active_episode: LogEpisode | None,
) -> bool:
    if tagged_line.subsystem in {"SBE", "SBE41", "SBE61", "PROFIL"}:
        return True
    if tagged_line.subsystem == "STAGE":
        if "SBE41" in tagged_line.message or "SBE61" in tagged_line.message:
            return True
        return active_episode is not None and active_episode.family == "ctd"
    return False


def _parse_tag(tag: str) -> tuple[str, str | None]:
    if "," not in tag:
        return tag.strip(), None
    subsystem, code = tag.split(",", maxsplit=1)
    return subsystem.strip(), code.strip() or None


def parse_tagged_log_line(line: str) -> _ParsedTaggedLogLine | None:
    """Parse shared tagged LOG line families.

    Supports both the standard timestamp:[TAG]message form and the wrapped
    source-literal severity-prefix form used in corpus lines such as
    timestamp:<WARN>[TAG]message and timestamp:<ERR>[TAG]message.
    """

    standard_match = _LOG_LINE_RE.match(line)
    if standard_match is not None:
        subsystem, code = _parse_tag(standard_match.group("tag"))
        return _ParsedTaggedLogLine(
            time_text=standard_match.group("time"),
            subsystem=subsystem,
            code=code,
            message=standard_match.group("message"),
        )

    wrapped_match = _WRAPPED_TAGGED_LOG_LINE_RE.match(line)
    if wrapped_match is None:
        return None

    subsystem, code = _parse_tag(wrapped_match.group("tag"))
    return _ParsedTaggedLogLine(
        time_text=wrapped_match.group("time"),
        subsystem=subsystem,
        code=code,
        message=f"{wrapped_match.group('prefix')}{wrapped_match.group('message')}",
    )


def _validate_log_path(path: Path) -> None:
    if path.suffix.upper() != ".LOG":
        raise ValueError(f"Unsupported operational log source: {path}")


def _parse_time_text(text: str) -> datetime:
    if _EPOCH_SECONDS_RE.fullmatch(text) is not None:
        return datetime.fromtimestamp(int(text), tz=timezone.utc)
    return parse_source_datetime(text)


def _report_malformed_line(
    callback: MalformedLogLineCallback | None,
    *,
    line_number: int,
    raw_line: str,
    error: str,
) -> None:
    if callback is not None:
        callback(line_number, raw_line, error)


def _is_iridium_start_line(tagged_line: _ParsedTaggedLogLine) -> bool:
    return _IRIDIUM_START_RE.search(tagged_line.message.strip()) is not None


def _is_iridium_end_line(tagged_line: _ParsedTaggedLogLine) -> bool:
    message = tagged_line.message.strip()
    return (
        _UPLOAD_DISCONNECT_RE.search(message) is not None
        or _IRIDIUM_NO_CONNECTION_RE.search(message) is not None
    )


def _is_iridium_event_line(tagged_line: _ParsedTaggedLogLine) -> bool:
    return (
        parse_iridium_event(tagged_line.message)["iridium_event_kind"]
        != "session_line"
    )


def _is_iridium_session_line(tagged_line: _ParsedTaggedLogLine) -> bool:
    """Return whether a tagged line can remain inside an explicit session."""

    if _is_iridium_event_line(tagged_line):
        return True
    return _IRIDIUM_COMMAND_RE.search(tagged_line.message.strip()) is not None


def parse_iridium_event(message: str) -> dict[str, object]:
    """Extract the literal fields of a recognized Iridium or upload message."""
    message = message.strip()

    if _IRIDIUM_START_RE.search(message):
        return {"iridium_event_kind": "session_start"}

    connect_match = _IRIDIUM_CONNECT_RE.search(message)
    if connect_match is not None:
        return {
            "iridium_event_kind": "connection",
            "connection_duration_s": int(connect_match.group("connection_duration_s")),
            "signal_quality": int(connect_match.group("signal_quality")),
        }

    connection_failure_match = _IRIDIUM_CONNECT_FAILURE_RE.search(message)
    if connection_failure_match is not None:
        return {
            "iridium_event_kind": "connection_failure",
            "connect_attempt": int(connection_failure_match.group("connect_attempt")),
            "failure_code": int(connection_failure_match.group("failure_code")),
            "network": int(connection_failure_match.group("network")),
            "signal_quality": int(connection_failure_match.group("signal_quality")),
            "dial_attempt": int(connection_failure_match.group("dial_attempt")),
        }

    no_connection_match = _IRIDIUM_NO_CONNECTION_RE.search(message)
    if no_connection_match is not None:
        return {
            "iridium_event_kind": "no_connection",
            "connection_duration_s": int(
                no_connection_match.group("connection_duration_s")
            ),
        }

    command_match = _IRIDIUM_COMMAND_RE.search(message)
    if command_match is not None:
        command_name = command_match.group("command_name")
        if command_name.upper() in {"GPSACK", "GPSOFF"}:
            return {"iridium_event_kind": "session_line"}
        return {
            "iridium_event_kind": "command",
            "command_name": command_name,
            "command_payload": command_match.group("command_payload"),
        }

    command_summary_match = _IRIDIUM_COMMAND_SUMMARY_RE.search(message)
    if command_summary_match is not None:
        return {
            "iridium_event_kind": "command_summary",
            "received_command_count": int(
                command_summary_match.group("received_command_count")
            ),
        }

    if _IRIDIUM_REMOTE_COMMAND_END_RE.search(message):
        return {"iridium_event_kind": "remote_command_end"}

    uploaded_match = _UPLOADED_ARTIFACT_RE.search(message)
    if uploaded_match is not None:
        return {
            "iridium_event_kind": "upload_artifact",
            "referenced_artifact": _normalize_parsed_artifact_reference(
                uploaded_match.group("artifact")
            ),
            "rate_bytes_per_s": int(uploaded_match.group("rate")),
        }

    resume_match = _UPLOAD_RESUME_RE.search(message)
    if resume_match is not None:
        artifact_size_bytes = resume_match.group("artifact_size_bytes")
        return {
            "iridium_event_kind": "upload_resume",
            "referenced_artifact": _normalize_parsed_artifact_reference(
                resume_match.group("artifact")
            ),
            "byte_offset": int(resume_match.group("byte_offset")),
            "artifact_size_bytes": (
                int(artifact_size_bytes) if artifact_size_bytes is not None else None
            ),
        }

    progress_match = _UPLOAD_PROGRESS_ARTIFACT_RE.search(message)
    if progress_match is not None:
        return {
            "iridium_event_kind": "upload_progress_artifact",
            "referenced_artifact": _normalize_parsed_artifact_reference(
                progress_match.group("artifact")
            ),
            "byte_count": int(progress_match.group("byte_count")),
        }

    error_match = _UPLOAD_ERROR_ARTIFACT_RE.search(message)
    if error_match is not None:
        return {
            "iridium_event_kind": "upload_error_artifact",
            "referenced_artifact": _normalize_parsed_artifact_reference(
                error_match.group("artifact")
            ),
        }

    if _UPLOAD_RETRY_RE.search(message):
        return {
            "iridium_event_kind": "upload_retry",
        }

    if _UPLOAD_FAILED_RE.search(message):
        return {
            "iridium_event_kind": "upload_failed",
        }

    session_summary_match = _UPLOAD_SESSION_SUMMARY_RE.search(message)
    if session_summary_match is not None:
        return {
            "iridium_event_kind": "upload_session_summary",
            "uploaded_file_count": int(
                session_summary_match.group("uploaded_file_count")
            ),
        }

    disconnect_match = _UPLOAD_DISCONNECT_RE.search(message)
    if disconnect_match is not None:
        return {
            "iridium_event_kind": "disconnect",
            "disconnect_duration_s": int(
                disconnect_match.group("disconnect_duration_s")
            ),
        }

    if _UPLOAD_BATCH_RE.search(message):
        return {
            "iridium_event_kind": "upload_batch",
        }

    return {"iridium_event_kind": "session_line"}


def _parse_rollover_banner(
    *,
    path: Path,
    line: str,
    line_number: int,
) -> OperationalLogEntry | None:
    match = _TIMESTAMPED_LINE_RE.match(line)
    if match is None:
        return None
    content = match.group("content")
    banner_match = _ROLLOVER_BANNER_RE.match(content)
    if banner_match is None:
        return None
    return OperationalLogEntry(
        time=_parse_time_text(match.group("time")),
        subsystem="ROLLOVER",
        code=None,
        message=content,
        source_kind="log",
        raw_line=line,
        source_file=path,
        line_number=line_number,
    )


def _normalize_parsed_artifact_reference(
    reference: str,
    *,
    default_suffix: str | None = None,
) -> str:
    normalized = reference.replace("/", "_")
    if default_suffix is not None and "." not in Path(normalized).name:
        normalized = f"{normalized}{default_suffix}"
    return normalized
