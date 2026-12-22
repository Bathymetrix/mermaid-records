# SPDX-License-Identifier: MIT

import hashlib
import json
from pathlib import Path
import sys

import pytest

from mermaid_records._audit_normalize_cli import discover_inputs, run_audit
from mermaid_records._audit_normalized_outputs import audit_log_source_completeness
from mermaid_records.decode_bin import BinDecodeConfig, BinDecodeError, iter_decoded_log_lines
from mermaid_records.normalize_pipeline import run_normalization_pipeline


def _line(message: str) -> bytes:
    return f"1700000000:[MAIN  ,0007]{message}\n".encode()


def _rows(root: Path, family: str = "log_unclassified_records") -> list[dict]:
    return [json.loads(line) for path in sorted(root.glob(f"*/{family}.*.jsonl"))
            for line in path.read_text().splitlines()]


def _latest(root: Path) -> tuple[Path, dict]:
    instrument = next(root.glob("*/manifests/latest.json"))
    latest = json.loads(instrument.read_text())
    path = instrument.parent.parent / latest["source_state_manifest"]
    return path, json.loads(path.read_text())


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _decoder(tmp_path: Path) -> BinDecodeConfig:
    script = tmp_path / "decoder.py"
    script.write_text('''from pathlib import Path

def database_update(_arg):
    pass

def decrypt_all(directory):
    for path in Path(directory).glob("*.BIN"):
        data = path.read_bytes()
        path.unlink()
        if data.startswith(b"<BDD>"):
            path.with_suffix(".LOG").write_bytes(data[5:])
        elif data == b"empty-output":
            path.with_suffix(".LOG").touch()
''')
    return BinDecodeConfig(Path(sys.executable), script, environment_fingerprint="test")


def test_native_log_assembly_crosses_line_and_group_boundaries(tmp_path: Path) -> None:
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    terminal = inputs / "0100_split.LOG"
    contents = [
        _line("before") + b"1700000001:    bypass 20000ms ",
        b"120000ms (10000ms 200000ms stored)\n1700000001:    valve ",
        b"60000ms 12750 (60000ms 12750 stored)\n" + _line("after"),
    ]
    parts = [terminal.with_suffix(".000"), terminal.with_suffix(".001"), terminal]
    for part, content in reversed(list(zip(parts, contents))):
        part.write_bytes(content)
    other = inputs / "0100_other.LOG"
    other.write_bytes(_line("ordinary"))
    output = tmp_path / "output"
    result = run_normalization_pipeline(inputs, output_dir=output)
    assert result.metrics.raw_files_processed == 4
    assert result.metrics.log_source_line_assignments == 5
    assert result.processed_instruments[0].fragment_count == 2
    rows = _rows(output)
    split_rows = [row for row in rows if row["source_file"] == terminal.name]
    assert [(row["source_line_number"], row["message"]) for row in split_rows] == [(1, "before"), (4, "after")]
    grouped = _rows(output, "log_parameter_records")
    assert grouped[0]["source_line_numbers"] == [2, 3]
    assert len(grouped) == 1
    for row in split_rows + grouped:
        assert row["source_file"] == terminal.name
        assert row["source_sha256"] == _digest(b"".join(contents))
        assert row["source_id"] == "sha256:" + row["source_sha256"]
        assert row["source_parts"] == [
            {"source_file": part.name, "size_bytes": len(content), "source_sha256": _digest(content)}
            for part, content in zip(parts, contents)
        ]
    ordinary = next(row for row in rows if row["source_file"] == other.name)
    assert "source_parts" not in ordinary
    assert ordinary["source_sha256"] == _digest(other.read_bytes())
    _, state = _latest(output)
    assert {Path(item["source_file"]).name for item in state["raw_sources"]} == {p.name for p in parts + [other]}
    assert state["logical_log_sources"] == [{"source_file": str(terminal), "parts": [str(p) for p in parts]}]
    assert [part.read_bytes() for part in parts] == contents


def test_binary_assembly_precedence_duplicate_stems_and_explicit_terminal(tmp_path: Path) -> None:
    config = _decoder(tmp_path)
    terminals = []
    for directory, message in [("a", "first"), ("b", "second")]:
        folder = tmp_path / directory
        folder.mkdir()
        terminal = folder / "0100_split.BIN"
        terminal.with_suffix(".000").write_bytes(b"<B")
        terminal.write_bytes(b"DD>" + _line(message))
        terminal.with_suffix(".LOG").write_bytes(_line("shadowed"))
        terminals.append(terminal)
    output = tmp_path / "output"
    # Explicit terminals automatically include their own numbered siblings.
    result = run_normalization_pipeline(output_dir=output, input_files=terminals + [terminals[0].with_suffix(".LOG")], config=config)
    assert result.metrics.bin_files_decoded == 2
    assert result.metrics.raw_files_processed == 4
    rows = _rows(output)
    assert {row["message"] for row in rows} == {"first", "second"}
    assert len(rows) == 2
    for row in rows:
        assert row["source_file"] == terminals[0].name
        assert row["source_sha256"] == _digest(b"<BDD>" + _line(row["message"]))
        assert [part["source_file"] for part in row["source_parts"]] == ["0100_split.000", "0100_split.BIN"]
    assert list(iter_decoded_log_lines(terminals[0], config=config)) == [_line("first").decode().rstrip()]
    assert terminals[0].read_bytes() == b"DD>" + _line("first")


def test_incremental_repair_and_fragment_changes_keep_other_family(tmp_path: Path) -> None:
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    terminal = inputs / "0100_split.LOG"
    terminal.write_bytes(_line("terminal"))
    mer = inputs / "0100_data.MER"
    mer.write_bytes(b"<ENVIRONMENT>\n<BOARD 452116600-A0 />\n</ENVIRONMENT>\n")
    output = tmp_path / "output"

    def run():
        return run_normalization_pipeline(inputs, output_dir=output)

    run()
    state_path, state = _latest(output)
    state["normalization_version"] = "2.1.0-rc5"
    state.pop("logical_log_sources")
    state_path.write_text(json.dumps(state))
    fragment = terminal.with_suffix(".000")
    fragment.write_bytes(_line("first"))
    assert len(audit_log_source_completeness(output)) == 1
    assert run().processed_instruments[0].log_action == "rewrite"
    assert [row["message"] for row in _rows(output)] == ["first", "terminal"]
    assert audit_log_source_completeness(output) == []
    mer_path = next(output.glob("*/mer_environment_records.*.jsonl"))
    mer_before = mer_path.read_bytes()
    assert mer_before
    assert run().processed_instruments[0].log_action == "noop"

    fragment.write_bytes(_line("altered"))
    assert "hash differs" in audit_log_source_completeness(output)[0]["issues"][0]
    modified = run()
    assert modified.processed_instruments[0].log_action == "rewrite"
    assert modified.processed_instruments[0].mer_action == "noop"
    assert modified.metrics.raw_files_changed == 1
    assert [row["message"] for row in _rows(output)] == ["altered", "terminal"]
    assert mer_path.read_bytes() == mer_before
    second = terminal.with_suffix(".001")
    second.write_bytes(_line("second"))
    assert run().processed_instruments[0].log_action == "rewrite"
    assert len(_rows(output)) == 3

    fragment.unlink()
    removed = run()
    assert removed.metrics.incomplete_log_sources == 1
    assert _rows(output) == []
    state_path, state = _latest(output)
    assert json.loads((state_path.parent / "run.json").read_text())["status"] == "partial"
    diffs = [json.loads(line) for line in (state_path.parent / "input_file_diffs.jsonl").read_text().splitlines()]
    assert [(row["source_file"], row["change_kind"]) for row in diffs if row["change_kind"] != "unchanged"] == [(fragment.name, "removed")]
    pruned = next(output.glob("*/state/pruned_records.jsonl"))
    assert json.loads(pruned.read_text().splitlines()[-1])["source_file"] == str(fragment)
    assert mer_path.read_bytes() == mer_before
    fragment.write_bytes(_line("restored"))
    assert run().metrics.incomplete_log_sources == 0
    assert [row["message"] for row in _rows(output)] == ["restored", "second", "terminal"]
    assert run().processed_instruments[0].log_action == "noop"


def test_incremental_binary_retries_missing_output_and_removed_trailing_part(tmp_path: Path) -> None:
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    terminal = inputs / "0100_split.BIN"
    terminal.write_bytes(_line("tail"))
    config = _decoder(tmp_path)
    output = tmp_path / "output"

    def run():
        return run_normalization_pipeline(inputs, output_dir=output, config=config)

    assert run().metrics.incomplete_log_sources == 1
    first = terminal.with_suffix(".000")
    first.write_bytes(b"<BDD>" + _line("first"))
    second = terminal.with_suffix(".001")
    second.write_bytes(_line("second"))
    assert run().metrics.bin_files_decoded == 1
    assert [row["message"] for row in _rows(output)] == ["first", "second", "tail"]
    assert run().processed_instruments[0].log_action == "noop"
    second.write_bytes(_line("modified"))
    assert run().metrics.raw_files_changed == 1
    assert [row["message"] for row in _rows(output)] == ["first", "modified", "tail"]
    second.unlink()
    assert "fragment is missing" in audit_log_source_completeness(output)[0]["issues"][0]
    assert run().metrics.incomplete_log_sources == 1
    assert _rows(output) == []
    assert run().metrics.incomplete_log_sources == 1  # persisted even without a new diff
    _, state = _latest(output)
    assert state["incomplete_log_sources"][0]["missing_parts"] == [str(second)]
    second.write_bytes(_line("restored"))
    assert run().metrics.incomplete_log_sources == 0
    assert [row["message"] for row in _rows(output)] == ["first", "restored", "tail"]

    # A new complete source and its fragments can use the ordinary append path.
    new = inputs / "0100_new.BIN"
    new.with_suffix(".000").write_bytes(b"<BDD>" + _line("new"))
    new.touch()
    assert run().processed_instruments[0].log_action == "append"
    assert {row["message"] for row in _rows(output)} == {"first", "restored", "tail", "new"}
    assert run().processed_instruments[0].log_action == "noop"
    first.unlink()
    second.unlink()
    terminal.write_bytes(b"<BDD>" + _line("consolidated"))
    assert run().metrics.incomplete_log_sources == 0
    consolidated = next(row for row in _rows(output) if row["message"] == "consolidated")
    assert "source_parts" not in consolidated


def test_incomplete_and_empty_sources_are_explicit_and_recoverable(tmp_path: Path) -> None:
    root = tmp_path / "inputs"
    root.mkdir()
    good = root / "0100_good.LOG"
    good.write_bytes(_line("kept"))
    orphan = root / "0100_orphan.000"
    orphan.write_bytes(_line("orphan"))
    gap = root / "0100_gap.LOG"
    gap.write_bytes(_line("tail"))
    gap.with_suffix(".000").write_bytes(_line("start"))
    gap.with_suffix(".002").write_bytes(_line("end"))
    missing = root / "0100_missing.BIN"
    missing.write_bytes(b"no-header")
    empty_output = root / "0100_zero_output.BIN"
    empty_output.write_bytes(b"empty-output")
    empty = root / "0100_empty.BIN"
    empty.touch()
    config = _decoder(tmp_path)
    output = tmp_path / "output"
    dry = run_normalization_pipeline(root, output_dir=output, config=config, dry_run=True)
    assert len(dry.instruments[0]["families"]["log"]["incomplete_sources"]) == 2
    assert dry.metrics.incomplete_log_sources == 2
    assert dry.metrics.empty_bin_files == 1
    assert not output.exists()
    result = run_normalization_pipeline(root, output_dir=output, config=config)
    assert result.metrics.incomplete_log_sources == result.metrics.skipped_log_files == 4
    assert result.metrics.empty_bin_files == 1
    assert result.metrics.bin_files_decoded == 0
    assert [row["message"] for row in _rows(output)] == ["kept"]
    assert len(audit_log_source_completeness(output)) == 4
    state_path, _ = _latest(output)
    skipped = [json.loads(line) for line in (state_path.parent / "skipped_log_files.jsonl").read_text().splitlines()]
    assert {Path(row["source_file"]) for row in skipped} == {orphan, gap, missing, empty_output}
    assert run_normalization_pipeline(root, output_dir=output, config=config).metrics.incomplete_log_sources == 4
    with pytest.raises(ValueError, match="contiguous sequence"):
        run_normalization_pipeline(output_dir=tmp_path / "stateless", input_files=[gap])
    with pytest.raises(ValueError, match="no nonempty decoded LOG"):
        run_normalization_pipeline(output_dir=tmp_path / "stateless", input_files=[missing], config=config)
    with pytest.raises(BinDecodeError, match="contiguous sequence"):
        iter_source = missing.with_suffix(".001")
        iter_source.write_bytes(b"<BDD>")
        list(iter_decoded_log_lines(missing, config=config))


def test_contextual_instruments_and_shadowed_log_fragments(tmp_path: Path) -> None:
    config = _decoder(tmp_path)
    records = tmp_path / "records"
    root = tmp_path / "inputs"
    older = root / "452.020-P-0030"
    newer = root / "467.174-T-0030"
    older.mkdir(parents=True)
    newer.mkdir()
    native = older / "0030_same.LOG"
    native.write_bytes(_line("older terminal"))
    native.with_suffix(".000").write_bytes(_line("older part"))
    binary = newer / "0030_same.BIN"
    binary.write_bytes(b"<BDD>" + _line("newer"))
    shadow = newer / "shadow"
    shadow.mkdir()
    (shadow / native.name).write_bytes(_line("shadowed terminal"))
    (shadow / native.with_suffix(".000").name).write_bytes(_line("shadowed part"))
    result = run_normalization_pipeline(root, output_dir=records, config=config)
    assert result.metrics.raw_files_processed == 3
    rows = _rows(records)
    assert {(row["instrument_serial"], row["message"]) for row in rows} == {
        ("452.020-P-0030", "older part"), ("452.020-P-0030", "older terminal"),
        ("467.174-T-0030", "newer"),
    }
    (shadow / native.with_suffix(".000").name).write_bytes(_line("changed shadowed part"))
    assert run_normalization_pipeline(root, output_dir=records, config=config).metrics.instruments_noop == 2


def test_cli_audit_includes_fragments_and_flags_quarantined_sources(tmp_path: Path) -> None:
    root = tmp_path / "inputs"
    root.mkdir()
    (root / "0100_orphan.000").write_bytes(_line("lost terminal"))
    discovered = discover_inputs(root)
    assert discovered.counts()["fragment_files"] == 1
    report = run_audit(
        input_root=root, output_root=tmp_path / "audit",
        cli_command=f"{sys.executable} -m mermaid_records.cli", decoder_python=None,
        decoder_script=None, mermaid_root=None, include_invalid=False,
        include_input_file_mode=False, matrix="semantic", arg_max_buffer=0, max_runs=1,
    )
    assert report["unexpected_failure_count"] == 1
    assert "no terminal" in report["unexpected_results"][0]["summary"]
