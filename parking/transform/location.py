"""The location transformation: reads violations_raw, writes violation_location.

violations_raw is only read. A row is (re)processed when it has no result yet, when its location
fields changed, or when the resolver or the reference data changed. Work is committed in chunks, so
an interrupted run continues where it stopped.
"""

from collections.abc import Callable

import duckdb
import pyarrow as pa

from . import resolver
from .resolver import INPUT_FIELDS, PRECISIONS, Resolver
from .streetmap import StreetMap

CHUNK_KEYS = 50_000

# Result columns and their types, in table order.
_RESULT = (
    ("location", "VARCHAR", pa.string()),
    ("location_precision", "VARCHAR", pa.string()),
    ("location_method", "VARCHAR", pa.string()),
    ("latitude", "DOUBLE", pa.float64()),
    ("longitude", "DOUBLE", pa.float64()),
    ("borough", "VARCHAR", pa.string()),
    ("house_number_std", "VARCHAR", pa.string()),
    ("street", "VARCHAR", pa.string()),
    ("cross_street_1", "VARCHAR", pa.string()),
    ("cross_street_2", "VARCHAR", pa.string()),
    ("side_of_street", "VARCHAR", pa.string()),
    ("offset_feet", "INTEGER", pa.int32()),
    ("offset_direction", "VARCHAR", pa.string()),
    ("b5sc", "VARCHAR", pa.string()),
    ("cross_b5sc_1", "VARCHAR", pa.string()),
    ("cross_b5sc_2", "VARCHAR", pa.string()),
)
_NAMES = [name for name, _, _ in _RESULT]
BOROUGHS = {1: "Manhattan", 2: "Bronx", 3: "Brooklyn", 4: "Queens", 5: "Staten Island"}

_CREATE = f"""
CREATE TABLE IF NOT EXISTS violation_location (
    summons_number BIGINT PRIMARY KEY,
    {", ".join(f"{name} {kind}" for name, kind, _ in _RESULT)},
    input_hash VARCHAR NOT NULL,
    run_signature VARCHAR NOT NULL,
    transformed_at TIMESTAMP
)
"""

_VIEW = f"""
CREATE OR REPLACE VIEW violations_located AS
SELECT r.*, {", ".join(f"l.{name}" for name in _NAMES)}
FROM violations_raw r LEFT JOIN violation_location l USING (summons_number)
"""

# NULL and empty text must hash differently from each other and from the separator.
_HASH = "md5(concat_ws(chr(31), " + ", ".join(f"coalesce(r.{f}, chr(30))" for f in INPUT_FIELDS) + "))"

_PENDING = f"""
CREATE OR REPLACE TEMP TABLE pending AS
SELECT r.summons_number, {_HASH} AS input_hash, {", ".join(f"r.{f}" for f in INPUT_FIELDS)}
FROM violations_raw r
LEFT JOIN violation_location l USING (summons_number)
WHERE l.summons_number IS NULL OR l.run_signature <> ? OR l.input_hash <> {_HASH}
"""

_SAVE = f"""
INSERT INTO violation_location
SELECT p.summons_number, {", ".join(f"c.{name}" for name in _NAMES)}, p.input_hash, ?, current_timestamp::TIMESTAMP
FROM pending p JOIN resolved_chunk c USING (input_hash)
ON CONFLICT (summons_number) DO UPDATE SET
    {", ".join(f"{c} = excluded.{c}" for c in _NAMES + ["input_hash", "run_signature", "transformed_at"])}
"""


def describe(result: resolver.Location, streets: StreetMap) -> str | None:
    """The standardised text form, e.g. '203 W 90 ST, between AMSTERDAM AVE and BROADWAY, Manhattan'."""
    street = streets.label(result.b5sc)
    if not street:
        return None
    first, second = streets.label(result.cross_b5sc_1), streets.label(result.cross_b5sc_2)
    parts = [street]
    if result.precision in (resolver.ADDRESS, resolver.INTERPOLATED) and result.house_number:
        parts = [f"{result.house_number} {street}"]
    if result.precision == resolver.OFFSET:
        parts.append(f"{result.offset_feet} ft {result.offset_direction} of {first}")
    elif result.precision == resolver.INTERSECTION:
        parts = [f"{street} at {first}"]
    elif first and second:
        parts.append(f"between {first} and {second}")
    if result.side_of_street:
        parts.append(f"{result.side_of_street} side")
    parts.append(BOROUGHS[result.borough])
    return ", ".join(parts)


def _record(result: resolver.Location, streets: StreetMap) -> dict:
    return {
        "location": describe(result, streets),
        "location_precision": result.precision,
        "location_method": result.method,
        "latitude": result.latitude,
        "longitude": result.longitude,
        "borough": BOROUGHS.get(result.borough),
        "house_number_std": result.house_number,
        "street": streets.label(result.b5sc),
        "cross_street_1": streets.label(result.cross_b5sc_1),
        "cross_street_2": streets.label(result.cross_b5sc_2),
        "side_of_street": result.side_of_street,
        "offset_feet": result.offset_feet,
        "offset_direction": result.offset_direction,
        "b5sc": result.b5sc,
        "cross_b5sc_1": result.cross_b5sc_1,
        "cross_b5sc_2": result.cross_b5sc_2,
    }


def ensure_schema(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(_CREATE)
    con.execute(_VIEW)


def run(
    con: duckdb.DuckDBPyConnection,
    load_streets: Callable[[], StreetMap],
    snapshot: str,
    full: bool = False,
    report: Callable[[str], None] = print,
    chunk_keys: int = CHUNK_KEYS,
) -> int:
    """Resolve every pending row. Returns the number of rows written."""
    ensure_schema(con)
    signature = f"v{resolver.VERSION}/{snapshot}"
    if full:
        # An impossible signature marks every row as pending, and survives an interrupted run.
        con.execute("UPDATE violation_location SET run_signature = 'redo'")
    con.execute(_PENDING, [signature])
    total = con.execute("SELECT count(*) FROM pending").fetchone()[0]
    if not total:
        report("locations: every row is already up to date")
        return 0

    # Many tickets share the same location fields, so each distinct combination is resolved once.
    keys = con.execute(
        f"SELECT DISTINCT input_hash, {', '.join(INPUT_FIELDS)} FROM pending ORDER BY input_hash"
    ).fetchall()
    report(f"locations: {total:,} rows to process ({len(keys):,} distinct locations)")
    report("loading street and address data")
    streets = load_streets()
    finder = Resolver(streets)

    done = 0
    for start in range(0, len(keys), chunk_keys):
        records = []
        for input_hash, *values in keys[start : start + chunk_keys]:
            result = finder.resolve(dict(zip(INPUT_FIELDS, values)))
            records.append({"input_hash": input_hash, **_record(result, streets)})
        schema = pa.schema([("input_hash", pa.string())] + [(name, kind) for name, _, kind in _RESULT])
        con.register("resolved_chunk", pa.Table.from_pylist(records, schema=schema))
        try:
            con.execute("BEGIN TRANSACTION")
            try:
                done += con.execute(_SAVE, [signature]).fetchone()[0]
                con.execute("COMMIT")
            except BaseException:
                con.execute("ROLLBACK")
                raise
        finally:
            con.unregister("resolved_chunk")
        report(f"  {done:>9,} / {total:,} rows")
    return done


# Report ----------------------------------------------------------------------

# Camera tickets have no officer: issuer code, precinct and command are all zero or empty. The code
# alone is not enough, because some sanitation tickets have code 0 but a real command.
CAMERA_CONDITION = " AND ".join(
    f"coalesce(trim(r.{c}, '0'), '') = ''" for c in ("issuer_code", "issuer_precinct", "issuer_command")
)
_GROUPS = (
    ("All rows", "TRUE"),
    ("Non-camera", f"NOT ({CAMERA_CONDITION})"),
    ("Traffic agents (agency T)", f"r.issuing_agency = 'T' AND NOT ({CAMERA_CONDITION})"),
    ("Non-camera, codes 14/15/20/21", f"r.violation_code IN ('14','15','20','21') AND NOT ({CAMERA_CONDITION})"),
    ("Camera", CAMERA_CONDITION),
)


def summary(con: duckdb.DuckDBPyConnection) -> list[tuple[str, int, dict[str, int]]]:
    """(group, rows, rows per precision) for each group. Rows not yet processed count as 'pending'."""
    ensure_schema(con)
    result = []
    for title, condition in _GROUPS:
        counts = dict(
            con.execute(
                "SELECT coalesce(l.location_precision, 'pending'), count(*) FROM violations_raw r "
                f"LEFT JOIN violation_location l USING (summons_number) WHERE {condition} GROUP BY 1"
            ).fetchall()
        )
        result.append((title, sum(counts.values()), counts))
    return result


def format_summary(groups: list[tuple[str, int, dict[str, int]]]) -> str:
    lines = ["", "Location results ('address' = exact: an official address point was matched)"]
    for title, total, counts in groups:
        lines.append(f"\n{title}: {total:,} rows")
        for precision in PRECISIONS + ("pending",):
            if precision == "pending" and not counts.get(precision):
                continue
            rows = counts.get(precision, 0)
            share = 100 * rows / total if total else 0.0
            lines.append(f"  {precision:<22}{rows:>12,}  {share:5.1f}%")
    return "\n".join(lines)
