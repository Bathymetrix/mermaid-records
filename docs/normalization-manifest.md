# SPDX-License-Identifier: MIT

# Normalization Manifest

Every successful non-dry-run normalization writes
`normalization_manifest.json` at the normalized output root. The manifest
content-addresses the complete normalized JSONL corpus currently present
under that root, across all instrument directories.

Stateful run bookkeeping under instrument `manifests/` and `state/`
directories is not normalized corpus data and is not inventoried.
`preflight_status.json` and `normalization_manifest.json` are also excluded.

## Schema

The manifest is a UTF-8 JSON object with these fields:

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | integer | Manifest schema version; currently `1`. |
| `mermaid_records_version` | string | Canonical package version that generated the manifest. |
| `git_commit` | string or null | Source repository commit when a Git checkout is available. |
| `git_dirty` | boolean or null | Whether that checkout had tracked or untracked changes; null when unavailable. |
| `generation_command` | string or null | CLI spelling when invoked through the CLI; null for callers that do not provide it. |
| `generated_at` | string | UTC generation time in ISO 8601 form with six fractional digits and `Z`. |
| `input_root` | string or null | Stateful input root as supplied to the pipeline; null for stateless explicit-file runs. |
| `checksum_algorithm` | string | `sha256`. |
| `snapshot_id` | string | Corpus digest as `sha256:<lowercase hexadecimal digest>`. |
| `file_count` | integer | Number of entries in `files`. |
| `files` | array | Normalized file inventory, sorted by `path`. |

Each `files` entry has:

| Field | Type | Meaning |
| --- | --- | --- |
| `path` | string | POSIX-style path relative to the normalized output root. |
| `byte_size` | integer | Raw file size in bytes. |
| `sha256` | string | SHA-256 of the raw file bytes as lowercase hexadecimal. |

The Git, command, timestamp, input-root, and package-version fields are useful
provenance but do not participate in `snapshot_id`.

## Stateful physical and logical source inventories

Instrument-level `manifests/runs/<run_id>/source_state.json` retains one
`raw_sources` row per authoritative physical file, including numbered
fragments with `source_kind: "fragment"`. Each row has the original path,
physical byte size and physical SHA-256 (`content_hash`). The
`logical_log_sources` array records each fragmented source's `source_file`
(terminal path, or null for an orphan) and `parts` (ordered original paths,
terminal last when present). Together these fields associate each constituent
hash with its logical source and assembly order. Shadowed LOGs and their local
fragments are excluded when an authoritative BIN exists.

File diffs and prune records remain physical and include fragment changes.
Adding a fragment to a previously known terminal, modifying or removing one,
or repairing an incomplete source requires a LOG-family rewrite. A wholly new
complete group may be appended. The state-level package version invalidates
pre-fix snapshots so an ordinary stateful rerun rebuilds affected outputs.
A BIN decoder environment fingerprint is required for a conservative no-op decision.

Numbered fragments must start at `.000`, be contiguous, and have a terminal
in the same directory. If a previously observed part disappears while its
terminal is byte-identical, the group remains incomplete even when the
remaining sequence appears contiguous. A changed terminal is evaluated
against its currently observed siblings. The filename convention alone cannot
establish whether an unobserved trailing part, or every unobserved numbered
part, is missing on a first encounter.

Incomplete groups and nonempty BINs that emit no nonempty LOG are recorded in
`skipped_log_files.jsonl` and in `source_state.json` under
`incomplete_log_sources`. These entries contain a source path, `parts`, an
error, and `missing_parts` when previously observed constituents are absent.
The instrument's run status is `partial`. Subsequent stateful runs retry the
LOG family while incomplete sources remain, so a decoder omission or late
fragment cannot be permanently accepted as a no-op. Other valid sources
continue to produce records. Stateless runs reject these incomplete sources.
A wholly empty BIN is permitted and counted separately. A BIN whose terminal
is empty but whose numbered constituents contain data is decoded normally.

The normalized-output audit examines latest stateful completeness diagnostics
and checks existing terminal files for numbered siblings absent from their
saved inventory, including pre-fix inventories. It also checks the saved
physical hashes and presence of fragments when their original directories are
available. This complements its sampled record checks. The CLI matrix audit inventories physical fragments and flags
successful-exit runs with incomplete-source warnings as audit failures.

### Historical fragment regression evidence

The December 18, 2026 read-only source audit found 418 preceding numbered
fragments belonging to 147 native LOG and nine BIN sources. The November 4,
2026 records snapshot had normalized the terminal text LOGs alone and emitted
no records from the nine fragmented BINs. Joining the sources recovered
891,345 native LOG lines and 545,798 decoder LOG lines. The updated source
inventory audit identified all 156 omitted fragment groups in that snapshot.

Historical checks of the repaired pipeline used temporary copies of the
physical files, the local manufacturer decoder, and cached database files
with the online refresh deliberately disabled. The three decoded BIN outputs
matched the independently reconstructed survey outputs byte for byte. Every
line in these four logical LOGs was assigned to exactly one normalized record.

| Terminal | Lines after assembly and decoding (if applicable) | Normalized rows |
| --- | ---: | ---: |
| `0043_5EAF9182.LOG` | 4,953 | 4,932 |
| `0058_61363CEC.BIN` | 7,784 | 7,766 |
| `0061_67F591AF.BIN` | 145,540 | 111,282 |
| `0101_6A7261E3.BIN` | 52,713 | 52,600 |

Grouped episodes explain the difference between line and row counts. The
4,953-line native LOG contained only 2,353 lines in its terminal file. The
validation covered 210,990 source lines without missing or duplicate line
assignments, and verified the original physical-part SHA-256 values in every
normalized row. The live records archive was not regenerated.

### Parser and pipeline refactor verification

The `2.1.0-rc7` refactor was checked against saved output from `2.1.0-rc6`
using all three fixture instrument families and the manufacturer decoder with
the cached database. Each execution mode produced 39 canonical JSONL files
containing 246,617 records from 1,033 authoritative physical source files,
including 104 decoded BINs. The normalized JSONL content and reported run
metrics matched after accounting for the package version field. A repeat
stateful dry run selected noop for both record families of every instrument.

## Per-instrument state and run manifests

`run_id` values use UTC ISO8601-style timestamps with separators plus a short random suffix, for example `2026-04-21T22:17:31.000000Z-11a3ef`.

`manifests/latest.json`

- `run_id`
- `instrument_serial`
- `status`
- `started_at`
- `completed_at`
- `run_manifest`
- `outputs_manifest`
- `source_state_manifest`
- `preflight_status` when the current run produced `preflight_status.json`

`manifests/runs/<run_id>/run.json`

- `run_id`
- `instrument_serial`
- `started_at`
- `completed_at`
- `input_root`
- `output_root`
- `normalization_version`
- `preflight_mode`
- `status`

`manifests/runs/<run_id>/outputs.json`

- `instrument_serial`
- `jsonl_outputs`
  - each row contains `path` and `size_bytes`
- `counts`
  - object keyed by JSONL basename without `.jsonl`

`manifests/runs/<run_id>/source_state.json`

- `input_root`
- `instrument_serial`
- `normalization_version`
- `raw_sources`
  - each row contains `source_file`, `source_kind`, `size_bytes`, and `content_hash`
  - numbered physical LOG/BIN fragments have `source_kind` equal to `fragment`
- `logical_log_sources`
  - fragmented logical sources with their terminal `source_file` and ordered physical `parts`; orphan groups have a null terminal
- `run_failed` (present when execution raised an error)
- `incomplete_log_sources` (present when applicable)
  - unresolved LOG/BIN completeness issues, including missing parts or decoder omissions, requiring a LOG-family retry
- `decoder_state`
  - `null` when no BIN-dependent decoder state applies
  - otherwise contains `decoder_python`, `decoder_python_version`, `decoder_script`, `decoder_script_hash`, `preflight_mode`, `database_bundle_hash`, `database_files`, `decoder_git_commit`, and `decoder_environment_fingerprint`
  - supply that fingerprint with `--decoder-environment-fingerprint` (or
    `MERMAID_RECORDS_DECODER_FINGERPRINT`) to permit incremental BIN no-op
    decisions; without it, BIN-dependent stateful runs conservatively rewrite

`manifests/runs/<run_id>/input_file_diffs.jsonl`

- one row per raw source file
- fields:
  - `source_file`
  - `source_kind`
  - `instrument_id`
  - `instrument_serial`
  - `previous_exists`
  - `current_exists`
  - `previous_size_bytes`
  - `current_size_bytes`
  - `previous_hash`
  - `current_hash`
  - `change_kind`
  - `decoder_state_changed`
  - `run_id`

This file is strictly file-level. It does not store append/rewrite/noop decisions and does not contain standalone non-file invalidation rows.

`manifests/runs/<run_id>/malformed_log_lines.jsonl`

- one row per recoverably malformed LOG line recorded during a stateful run, including `instrument_id` and `instrument_serial`

`manifests/runs/<run_id>/skipped_log_files.jsonl`

- one row per skipped LOG file recorded during a stateful run, including `instrument_id` and `instrument_serial`
- incomplete LOG/BIN logical sources also record ordered physical `parts` and previously observed `missing_parts` when applicable, and mark the instrument run `partial`

`manifests/runs/<run_id>/malformed_mer_blocks.jsonl`

- one row per recoverably malformed MER block or metadata line recorded during a stateful run, including `instrument_id` and `instrument_serial`

`manifests/runs/<run_id>/skipped_mer_files.jsonl`

- one row per skipped MER file recorded during a stateful run, including `instrument_id` and `instrument_serial`

`preflight_status.json`

- `requested_mode`
- `effective_mode`
- `database_update_attempted`
- `database_update_succeeded`
- `continued_after_failure`
- `failure_detail`
- `decoder_python`
- `decoder_script`
- `written_at`

`preflight_status.json` remains decoder-run status, not a normalized record stream; instrument identity for that artifact is provided by its containing instrument directory and the run/latest manifests.

`state/pruned_records.jsonl`

- `source_file`
- `source_kind`
- `instrument_id`
- `instrument_serial`
- `removed_at`

`removed_at` is the UTC timestamp when the pipeline detected and recorded the removal, not the underlying filesystem deletion time.

## Snapshot Digest Algorithm

An independent verifier can reproduce `snapshot_id` exactly:

1. Recursively inventory canonical record-family `*.jsonl` files, excluding files below
   directories named `manifests` or `state`.
2. For every file, compute its relative POSIX path, raw byte size, and SHA-256
   of its raw bytes.
3. Sort entries in ascending relative-path order.
4. For every sorted entry, encode this exact text as UTF-8:

   ```text
   relative_path<TAB>byte_size<TAB>file_sha256<LF>
   ```

   `<TAB>` is one byte `0x09`; `<LF>` is one byte `0x0a`. `byte_size` is
   base-10 ASCII without padding, and `file_sha256` is the 64-character
   lowercase hexadecimal digest.
5. Concatenate those encoded lines without any additional framing and
   SHA-256 hash the resulting bytes.
6. Prefix the lowercase hexadecimal digest with `sha256:`.

The empty corpus therefore has the SHA-256 digest of the empty byte string.
Absolute paths, modification times, traversal order, generation metadata,
command spelling, and the manifest's own bytes never enter this recipe.

## Example

```json
{
  "checksum_algorithm": "sha256",
  "file_count": 2,
  "files": [
    {
      "byte_size": 421,
      "path": "452.020-P-06/log_gps_records.452.020-P-06.jsonl",
      "sha256": "83135e4a33c6472a5c93255b9dc09c9f4ec06e3f970f523b723c60c4c042ecdb"
    },
    {
      "byte_size": 0,
      "path": "452.020-P-06/mer_event_records.452.020-P-06.jsonl",
      "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    }
  ],
  "generated_at": "2026-07-02T17:30:00.000000Z",
  "generation_command": "mermaid-records normalize -i inputs -o records",
  "git_commit": "0123456789abcdef0123456789abcdef01234567",
  "git_dirty": false,
  "input_root": "inputs",
  "mermaid_records_version": "2.1.0-rc1",
  "schema_version": 1,
  "snapshot_id": "sha256:345780c93bb2b95ca143e477151ae6630de71bb96715692a4fd9501828b7bc63"
}
```
