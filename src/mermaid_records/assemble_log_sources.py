# SPDX-License-Identifier: MIT

"""Physical membership and assembly of manufacturer LOG/BIN sources."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re


def is_fragment(path: Path) -> bool:
    return re.fullmatch(r"\.[0-9]{3}", path.suffix) is not None


def source_key(path: Path) -> tuple[Path, str]:
    return path.parent.resolve(), path.stem.casefold()


def sibling_fragments(terminal: Path) -> list[Path]:
    return fragments_in_directory(terminal.parent).get(terminal.stem.casefold(), [])


def fragments_in_directory(directory: Path) -> dict[str, list[Path]]:
    """Index numbered siblings with one directory traversal."""
    groups: dict[str, list[Path]] = {}
    for path in sorted(directory.glob("*.[0-9][0-9][0-9]")):
        if path.is_file():
            groups.setdefault(path.stem.casefold(), []).append(path)
    return groups


@dataclass(frozen=True, slots=True)
class PreparedLog:
    """Readable LOG content and the original raw source used for provenance."""

    read_path: Path
    raw_path: Path
    provenance: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class LogSource:
    """One authoritative terminal file and its numbered byte fragments, in assembly order."""
    terminal: Path | None
    fragments: tuple[Path, ...]

    @property
    def path(self) -> Path:
        return self.terminal or self.fragments[0]

    @property
    def parts(self) -> tuple[Path, ...]:
        return self.fragments + ((self.terminal,) if self.terminal is not None else ())

    @property
    def problem(self) -> str | None:
        if self.terminal is None:
            return "Numbered fragments have no terminal .LOG or .BIN"
        if self.fragments:
            numbers = [int(path.suffix[1:]) for path in self.fragments]
            if numbers != list(range(numbers[-1] + 1)):
                return "Numbered fragments must form a contiguous sequence starting at .000"
        return None

    def assemble(self, destination: Path) -> dict[str, object]:
        """Copy and hash the same bytes in manufacturer order, without separators."""
        if self.problem:
            raise ValueError(self.problem)
        logical_hash = hashlib.sha256()
        part_provenance = []
        with destination.open("wb") as output:
            for part in self.parts:
                part_hash = hashlib.sha256()
                size = 0
                with part.open("rb") as source:
                    for chunk in iter(lambda: source.read(65536), b""):
                        output.write(chunk)
                        logical_hash.update(chunk)
                        part_hash.update(chunk)
                        size += len(chunk)
                part_provenance.append({
                    "source_file": part.name,
                    "source_sha256": part_hash.hexdigest(),
                    "size_bytes": size,
                })
        digest = logical_hash.hexdigest()
        fields: dict[str, object] = {
            "source_file": self.path.name,
            "source_id": f"sha256:{digest}",
            "source_sha256": digest,
        }
        if self.fragments:
            fields["source_parts"] = part_provenance
        return fields


def group_log_sources(paths: list[Path]) -> list[LogSource]:
    """Group authoritative terminals and numbered pieces within their own directory."""
    terminals: dict[tuple[Path, str], Path] = {}
    fragments: dict[tuple[Path, str], list[Path]] = {}
    for path in sorted(paths):
        key = source_key(path)
        if is_fragment(path):
            fragments.setdefault(key, []).append(path)
        elif path.suffix.upper() in {".LOG", ".BIN"}:
            if key in terminals:
                raise ValueError(f"Multiple authoritative terminals for {path}")
            terminals[key] = path
    return [
        LogSource(terminals.get(key), tuple(sorted(fragments.get(key, []), key=lambda p: p.suffix)))
        for key in sorted(terminals.keys() | fragments.keys())
    ]
