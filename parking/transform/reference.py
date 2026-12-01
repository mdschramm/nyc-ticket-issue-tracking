"""NYC reference data (street centerlines and address points), kept in the same DuckDB file."""

from collections.abc import Callable
from dataclasses import dataclass, replace

import duckdb
import pyarrow as pa

from ..config import Settings
from ..source import SocrataSource
from .streetmap import StreetMap, parse_wkt


class ReferenceDataError(Exception):
    """The reference data could not be downloaded completely."""


@dataclass(frozen=True)
class ReferenceTable:
    table: str
    dataset_id: str
    columns: tuple[str, ...]


CENTERLINE = ReferenceTable(
    "ref_centerline",
    "inkn-q76z",
    (
        "physicalid", "b5sc", "full_street_name", "stname_label",
        "l_low_hn", "l_high_hn", "r_low_hn", "r_high_hn", "the_geom",
    ),
)  # fmt: skip
ADDRESS_POINTS = ReferenceTable(
    "ref_address_point",
    "uf93-f8nk",
    (
        "addresspointid", "b7sc_actual", "b7sc_vanity", "house_number", "house_number_suffix",
        "full_street_name", "the_geom",
    ),
)  # fmt: skip
TABLES = (CENTERLINE, ADDRESS_POINTS)

SourceFactory = Callable[[ReferenceTable], SocrataSource]


def _default_source(settings: Settings, report: Callable[[str], None]) -> SourceFactory:
    return lambda table: SocrataSource(replace(settings, dataset_id=table.dataset_id), report=report)


def ensure(
    con: duckdb.DuckDBPyConnection,
    settings: Settings,
    refresh: bool = False,
    report: Callable[[str], None] = print,
    source_for: SourceFactory | None = None,
) -> str:
    """Download any missing reference table (all of them with refresh). Returns a snapshot ID."""
    source_for = source_for or _default_source(settings, report)
    con.execute(
        "CREATE TABLE IF NOT EXISTS ref_snapshot "
        "(table_name VARCHAR PRIMARY KEY, dataset_id VARCHAR, rows BIGINT, fetched_at TIMESTAMP)"
    )
    have = {name for (name,) in con.execute("SELECT table_name FROM ref_snapshot").fetchall()}
    for table in TABLES:
        if refresh or table.table not in have:
            _download(con, table, source_for(table), settings.page_size, report)
    stamps = con.execute("SELECT fetched_at FROM ref_snapshot ORDER BY table_name").fetchall()
    return "+".join(stamp.strftime("%Y%m%dT%H%M%S%f") for (stamp,) in stamps)


def _download(con, table: ReferenceTable, source, page_size: int, report) -> None:
    expected = source.count()
    report(f"downloading {table.table} ({table.dataset_id}): {expected:,} rows")
    rows: list[list[str | None]] = []
    while len(rows) < expected:
        page = source.fetch_slice(table.columns, len(rows))
        if not page:
            break
        rows.extend(page)
        report(f"  {len(rows):>9,} / {expected:,} rows")
    if not rows or len(rows) != expected:
        raise ReferenceDataError(f"{table.table}: expected {expected:,} rows, received {len(rows):,}. Try again.")

    incoming = pa.table(
        {name: pa.array([row[i] for row in rows], type=pa.string()) for i, name in enumerate(table.columns)}
    )
    con.register("incoming_reference", incoming)
    try:
        con.execute("BEGIN TRANSACTION")
        try:
            con.execute(f"CREATE OR REPLACE TABLE {table.table} AS SELECT * FROM incoming_reference")
            con.execute(
                "INSERT OR REPLACE INTO ref_snapshot VALUES (?, ?, ?, current_timestamp::TIMESTAMP)",
                [table.table, table.dataset_id, len(rows)],
            )
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
    finally:
        con.unregister("incoming_reference")


def _rows(con, sql: str):
    cursor = con.execute(sql)
    while batch := cursor.fetchmany(50_000):
        yield from batch


def load_street_map(con: duckdb.DuckDBPyConnection) -> StreetMap:
    streets = StreetMap()
    for code, full, label, l_low, l_high, r_low, r_high, geometry in _rows(
        con,
        "SELECT b5sc, full_street_name, stname_label, l_low_hn, l_high_hn, r_low_hn, r_high_hn, the_geom "
        "FROM ref_centerline WHERE b5sc IS NOT NULL ORDER BY b5sc, physicalid",
    ):
        streets.add_name(code, full)
        streets.add_name(code, label)
        streets.add_segment(code, parse_wkt(geometry), (l_low, l_high), (r_low, r_high))

    for actual, vanity, house, suffix, geometry in _rows(
        con,
        "SELECT b7sc_actual, b7sc_vanity, house_number, house_number_suffix, the_geom "
        "FROM ref_address_point ORDER BY addresspointid",
    ):
        points = parse_wkt(geometry)
        if not points:
            continue
        written = f"{house or ''} {suffix or ''}".strip()
        codes = {value[:6] for value in (actual, vanity) if value}
        for code in sorted(codes):
            streets.add_address(code, written, points[0])

    # Other spellings seen on address points. Some records carry another street's name, so a spelling
    # is used only if it appears repeatedly, and the most frequent street for it wins.
    for code, name, _ in _rows(
        con,
        "SELECT substr(b7sc_actual, 1, 6) AS code, full_street_name, count(*) AS n FROM ref_address_point "
        "WHERE b7sc_actual IS NOT NULL AND full_street_name IS NOT NULL "
        "GROUP BY ALL HAVING n >= 5 ORDER BY n DESC, code, full_street_name",
    ):
        streets.add_alias(code, name)
    return streets
