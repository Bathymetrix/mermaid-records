# SPDX-License-Identifier: MIT

"""External adapter layer for upstream BIN-to-LOG decoding."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Literal
from typing import Iterator

from .format_datetime import format_utc_datetime
from .assemble_log_sources import LogSource, PreparedLog, sibling_fragments

type BinDecodePreflightMode = Literal["strict", "cached"]


@dataclass(slots=True)
class BinDecodeConfig:
    """Configuration for invoking the external manufacturer decoder."""

    python_executable: Path
    decoder_script: Path
    preflight_mode: BinDecodePreflightMode = "strict"
    preflight_status_dir: Path | None = None
    environment_fingerprint: str | None = None

    def __post_init__(self) -> None:
        """Validate the configured preflight mode."""

        if self.preflight_mode not in {"strict", "cached"}:
            raise ValueError(
                "preflight_mode must be one of: 'strict', 'cached'"
            )
        if self.environment_fingerprint is not None and not self.environment_fingerprint.strip():
            raise ValueError("environment_fingerprint must be non-empty when provided")


class BinDecodeError(RuntimeError):
    """Raised when external BIN-to-LOG decoding fails."""


def update_decoder_database(config: BinDecodeConfig) -> None:
    """Refresh the manufacturer database for a batch workflow."""
    _invoke_decoder(config, operation="update", refresh_database=True)


def prepare_decode_workspace(
    workdir: Path, *, config: BinDecodeConfig, refresh_database: bool = False,
) -> None:
    """Run manufacturer preprocessing on a temporary workspace."""
    _validate_workspace(workdir)
    _invoke_decoder(config, operation="prepare", workdir=workdir, refresh_database=refresh_database)


def decode_workspace_logs(workdir: Path, *, config: BinDecodeConfig) -> list[Path]:
    """Decode all BIN files currently present in a prepared workspace into LOG files."""

    _validate_workspace(workdir)
    _invoke_decoder(config, operation="decode", workdir=workdir)
    return sorted(workdir.glob("*.LOG"))


def decode_bin_sources(
    sources: list[LogSource], workdir: Path, *, config: BinDecodeConfig,
) -> tuple[list[PreparedLog], list[tuple[LogSource, str]]]:
    """Assemble and decode complete BINs, refreshing the database once per instrument."""
    batches: list[list[LogSource]] = []
    stem_counts: dict[str, int] = {}
    for source in sources:
        # Manufacturer workspaces are flat, so duplicate basenames need separate batches.
        stem = source.path.stem.casefold()
        batch_index = stem_counts.get(stem, 0)
        stem_counts[stem] = batch_index + 1
        if batch_index == len(batches):
            batches.append([])
        batches[batch_index].append(source)

    decoded = []
    omissions = []
    for index, batch in enumerate(batches):
        batch_dir = workdir / f"decoded-{index}"
        batch_dir.mkdir()
        provenance = {}
        try:
            for source in batch:
                provenance[source.path] = source.assemble(batch_dir / source.path.name)
            prepare_decode_workspace(batch_dir, config=config, refresh_database=index == 0)
            logs = decode_workspace_logs(batch_dir, config=config)
            bins_by_stem = {source.path.stem.casefold(): source.path for source in batch}
            logs_by_source: dict[Path, list[Path]] = {}
            for log_path in logs:
                original = bins_by_stem.get(log_path.stem.casefold())
                if original is None and len(batch) == 1:
                    original = batch[0].path
                if original is None:
                    raise ValueError(f"Cannot resolve authoritative BIN source for decoded LOG {log_path.name}; matching BIN inputs: none")
                if log_path.stat().st_size:
                    logs_by_source.setdefault(original, []).append(log_path)
        except Exception as exc:
            names = ", ".join(source.path.as_posix() for source in batch)
            raise ValueError(f"Error while decoding BIN source(s) {names}: {exc}") from exc

        for source in batch:
            logs = logs_by_source.get(source.path, [])
            if not logs:
                omissions.append((source, "Nonempty BIN produced no nonempty decoded LOG"))
            elif len(logs) != 1:
                omissions.append((source, "BIN produced multiple nonempty decoded LOGs"))
            else:
                decoded.append(PreparedLog(logs[0], source.path, provenance[source.path]))
    return decoded, omissions


def iter_decoded_log_lines(path: Path, *, config: BinDecodeConfig) -> Iterator[str]:
    """Yield decoded LOG text lines for one raw .BIN file.

    Observed manufacturer decoder I/O contract:

    - `preprocess.py` decodes `.BIN` files into `.LOG` files via `decrypt_all(...)`
    - database refresh and concatenate steps are separate upstream preflight work
      and should be run once per copied batch workspace, not once per BIN
    - the manufacturer workflow may delete the working-copy `.BIN`

    The adapter therefore:

    - assembles the requested `.BIN` and any numbered siblings in a temporary directory
    - invokes only the actual BIN->LOG decode step for one copied BIN
    - reads emitted `.LOG` artifact(s)
    - leaves the original source `.BIN` untouched
    """

    _validate_inputs(path, config)

    source = LogSource(path, tuple(sibling_fragments(path)))
    if source.problem:
        raise BinDecodeError(f"Incomplete BIN source {path}: {source.problem}")
    with tempfile.TemporaryDirectory(prefix="mermaid-decode-bin-") as directory:
        workdir = Path(directory)
        source.assemble(workdir / path.name)
        _invoke_decoder(config, operation="decode", workdir=workdir)
        log_paths = sorted(path for path in workdir.glob("*.LOG") if path.stat().st_size)
        if not log_paths:
            raise BinDecodeError(
                f"External decoder did not emit any .LOG files for {path}."
            )

        for log_path in log_paths:
            with log_path.open("r", encoding="utf-8") as handle:
                for raw_line in handle:
                    yield raw_line.rstrip("\r\n")


def _validate_inputs(path: Path, config: BinDecodeConfig) -> None:
    """Validate adapter inputs before subprocess invocation."""

    if not path.exists():
        raise FileNotFoundError(path)
    if not path.is_file():
        raise BinDecodeError(f"BIN input is not a file: {path}")
    _validate_decoder_paths(config)


def _validate_decoder_paths(config: BinDecodeConfig) -> None:
    """Validate configured decoder executable and script paths."""

    if not config.python_executable.exists():
        raise FileNotFoundError(config.python_executable)
    if not config.decoder_script.exists():
        raise FileNotFoundError(config.decoder_script)


def _validate_workspace(workdir: Path) -> None:
    if not workdir.exists():
        raise FileNotFoundError(workdir)
    if not workdir.is_dir():
        raise BinDecodeError(f"Decode workspace is not a directory: {workdir}")


def _invoke_decoder(
    config: BinDecodeConfig, *, operation: Literal["update", "prepare", "decode"],
    workdir: Path | None = None, refresh_database: bool = False,
) -> None:
    """Run the manufacturer functions in their own Python environment."""
    _validate_decoder_paths(config)
    harness = """
from pathlib import Path
import os
import runpy
import sys

decoder_script = Path(sys.argv[1]).resolve()
operation = sys.argv[2]
workdir = str(Path(sys.argv[3]).resolve()) + os.sep if sys.argv[3] else None
refresh_database = sys.argv[4] == "1"
sys.path.insert(0, str(decoder_script.parent))
namespace = runpy.run_path(str(decoder_script))

if refresh_database:
    database_update = namespace.get("database_update")
    if callable(database_update):
        database_update(None)
if operation == "prepare":
    for name in ("concatenate_files", "concatenate_rbr_files"):
        function = namespace.get(name)
        if callable(function):
            function(workdir)
elif operation == "decode":
    namespace["decrypt_all"](workdir)
"""
    result = subprocess.run(
        [str(config.python_executable), "-c", harness, str(config.decoder_script),
         operation, str(workdir) if workdir is not None else "", "1" if refresh_database else "0"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        detail = _format_subprocess_failure(result.returncode, result.stdout, result.stderr)
        if refresh_database:
            _write_preflight_status(
                config, effective_mode=config.preflight_mode, database_update_succeeded=False,
                continued_after_failure=False, failure_detail=detail,
            )
        raise BinDecodeError(detail)
    if refresh_database:
        _handle_database_update_result(config, stdout=result.stdout, stderr=result.stderr)


def _handle_database_update_result(
    config: BinDecodeConfig,
    *,
    stdout: str,
    stderr: str,
) -> None:
    """Apply the configured preflight policy to database update output."""

    problem_detail = _database_update_problem_detail(stdout, stderr)
    if problem_detail is None:
        _write_preflight_status(
            config,
            effective_mode=config.preflight_mode,
            database_update_succeeded=True,
            continued_after_failure=False,
            failure_detail=None,
        )
        return
    if config.preflight_mode == "strict":
        _write_preflight_status(
            config,
            effective_mode="strict",
            database_update_succeeded=False,
            continued_after_failure=False,
            failure_detail=problem_detail,
        )
        raise BinDecodeError(
            f"External decoder database update failed: {problem_detail}"
        )
    _write_preflight_status(
        config,
        effective_mode="cached_degraded",
        database_update_succeeded=False,
        continued_after_failure=True,
        failure_detail=problem_detail,
    )
    _warn_cached_preflight(problem_detail)


def _write_preflight_status(
    config: BinDecodeConfig,
    *,
    effective_mode: Literal["strict", "cached", "cached_degraded"],
    database_update_succeeded: bool,
    continued_after_failure: bool,
    failure_detail: str | None,
) -> None:
    """Persist database update status when a durable output directory is configured."""

    status_dir = config.preflight_status_dir
    if status_dir is None:
        return

    status_dir.mkdir(parents=True, exist_ok=True)
    status_path = status_dir / "preflight_status.json"
    payload = {
        "requested_mode": config.preflight_mode,
        "effective_mode": effective_mode,
        "database_update_attempted": True,
        "database_update_succeeded": database_update_succeeded,
        "continued_after_failure": continued_after_failure,
        "failure_detail": failure_detail,
        "decoder_python": str(config.python_executable),
        "decoder_script": str(config.decoder_script),
        "written_at": format_utc_datetime(datetime.now(timezone.utc)),
    }
    status_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _database_update_problem_detail(stdout: str, stderr: str) -> str | None:
    """Extract preprocess-reported database update problems from subprocess output."""

    combined = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
    problem_lines = [
        line.strip()
        for line in combined.splitlines()
        if line.strip().startswith("Error ") or line.strip().startswith('Exception:')
    ]
    if not problem_lines:
        return None
    return "; ".join(problem_lines)


def _warn_cached_preflight(detail: str) -> None:
    """Emit an explicit warning when cached preflight mode continues after refresh failure."""

    print(
        "WARNING: database_update failed; continuing in cached preflight mode: "
        f"{detail}",
        file=sys.stderr,
    )


def _format_subprocess_failure(returncode: int, stdout: str, stderr: str) -> str:
    """Format a subprocess failure message consistently."""

    stderr_text = stderr.strip()
    stdout_text = stdout.strip()
    detail = stderr_text or stdout_text or f"exit code {returncode}"
    return f"External decoder failed: {detail}"
