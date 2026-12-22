# LOG Record Family Backlog

The current parser was reviewed against 535 tracked fixture LOG files. The
counts below describe matching lines in those fixtures, including tracked
manufacturer-decoded LOGs. They are indicative of fixture coverage and are
not fleet-wide prevalence estimates. The [LOG record schemas](../log-record-family-schemas.md)
describe implemented routing.

## GPS diagnostics

Possible additions to `log_gps_records` based on explicit source messages.

| Example | Fixture matches | Current routing | Open decision |
| --- | ---: | --- | --- |
| `fix 3D, 8 satellites` | 0 | Not observed | Obtain a real source example and verify its tag and syntax. |
| `<WARN>GPRMC ms=500 #1` | 169 | 164 unclassified, 5 testmode | Preserve the literal milliseconds and diagnostic number if useful; establish their meaning before assigning more specific field names. |
| `last almanac : 70809` | 95 | 89 unclassified, 6 testmode | Establish the meaning and units of the reported value. |
| `-1s diff` | 1,217 | 1,207 unclassified, 10 testmode | Confirm the two clocks being compared before defining a time-offset field. |

The diagnostic and time-difference examples occur under `GPSFIX`; almanac
messages occur under `SURF`. Existing GPS fix, latitude/longitude, DOP,
`GPSACK`, and `GPSOFF` routing is implemented. Any extension must respect
existing grouped testmode routing and preserve the source text.

## Buoyancy-control telemetry

The checked message patterns yielded 32,794 lines across the tracked fixtures,
of which 32,689 were unclassified and 105 belonged to testmode. Examples span
`PUMP`, `VALVE`, `BYPASS`, `BUOY` and `SURFIN` tags.

Representative messages include `pump during 30000ms`, `valve opening 172ms`,
`need to transfer +44mL (pump during 53140ms)`, and `filling external bladder`.
The earlier corpus review also identified literal pressure rates, calculated
outflow values, and bypass counts.

A dedicated `log_buoyancy_records` family is a possible extension if a downstream
consumer needs structured control telemetry. Its scope would be explicit action
messages and reported values. Deriving pump or valve intervals, buoyancy state,
or mission-stage progression belongs downstream.

## Communications and operational milestones

- `1st complete transfer` occurs 84 times in the fixtures and remains
  unclassified. Representative `SURF` lines follow an explicit Iridium
  disconnect and precede `Go dive`. It is a candidate surface-operation
  milestone if a downstream consumer needs it. Existing Iridium sessions
  should retain their explicit disconnect boundary.
- `emergency call` occurs three times, under `SOS` following reboot errors.
  Preserve it as an unclassified explicit emergency message pending a defined
  diagnostics or emergency schema. An Iridium association is unsupported by
  that message alone.

`$REQUEST:...;` and `$TRIG:...;` already have command routing. Of 74 REQUEST
matches, 73 belong to Iridium and one belongs to testmode; all 660 TRIG matches
belong to Iridium. Acquisition and ascent request rows remain based on explicit
transition and acceptance/rejection evidence. No additional classification is
required for the command syntax itself.

## Acquisition diagnostics and configuration

`$MEASFS,` text appears in 15,382 fixture lines, including prefixed variants;
15,187 are unclassified and 195 belong to Iridium. One representative native
message follows an explicit `acq stopped` line. The meaning of the individual
fields and message variants requires source documentation before assigning
structured field names. This remains a candidate only if a downstream consumer
needs the literal reported fields.

All six fixture matches for `acq not started` remain unclassified. This is
explicit diagnostic evidence and does not establish an acquisition transition.

Routine boot banners, parser noise, and mission-state breadcrumbs remain
preserved as raw unclassified messages, except where existing grouped routes
consume them. They need no separate family without a concrete downstream need.
