"""The post-processing step against a real DuckDB file, with the reference API faked."""

from dataclasses import replace

import duckdb
import pytest
from grid import address_rows, centerline_rows, ticket
from helpers import NEW, make_row

from parking import transform
from parking.config import Settings
from parking.sinks.base import BatchKey, Checkpoint
from parking.sinks.duckdb_sink import DuckDBSink
from parking.source import InvalidPage, parse_slice
from parking.transform import location, reference, resolver

KEY = BatchKey("pvqr-7yc4", "all", NEW, "2027")


class FakeReference:
    def __init__(self, rows, page_size=3):
        self.rows, self.page_size = rows, page_size
        self.claimed = len(rows)

    def count(self):
        return self.claimed

    def fetch_slice(self, columns, offset):
        return self.rows[offset : offset + self.page_size]


def sources(table):
    return FakeReference(centerline_rows() if table is reference.CENTERLINE else address_rows())


@pytest.fixture
def settings(tmp_path):
    return replace(Settings(), db_path=tmp_path / "test.duckdb")


def load(settings, *rows):
    sink = DuckDBSink(settings.db_path)
    sink.ensure_schema()
    sink.commit_page(KEY, list(rows), Checkpoint(len(rows), int(rows[-1]["summons_number"]), len(rows)))
    sink.close()


def row(summons, **values):
    return make_row(summons, NEW, **ticket(**values))


def run(settings, **options):
    messages = []
    transform.run(settings, report=messages.append, source_for=sources, **options)
    return "\n".join(messages)


def query(settings, sql):
    with duckdb.connect(str(settings.db_path)) as con:
        return con.execute(sql).fetchall()


def test_writes_locations_and_leaves_raw_rows_alone(settings):
    load(settings, row(1, house_number="103", street_code2="200", street_code3="300"), row(2, violation_county=None))
    before = query(settings, "SELECT * FROM violations_raw ORDER BY summons_number")

    output = run(settings)

    assert query(settings, "SELECT * FROM violations_raw ORDER BY summons_number") == before
    assert query(
        settings, "SELECT location, location_precision FROM violations_located ORDER BY summons_number"
    ) == [
        ("103 MAIN ST, between 1 AVE and 2 AVE, N side, Manhattan", resolver.ADDRESS),
        (None, resolver.UNRESOLVED),
    ]
    assert "All rows: 2 rows" in output
    assert "address" in output and "50.0%" in output


def test_only_new_or_changed_rows_are_processed(settings):
    load(settings, row(1, house_number="103"), row(2, house_number="103"))
    assert "2 rows to process (1 distinct locations)" in run(settings)
    assert "already up to date" in run(settings)

    load(settings, row(2, house_number="151"), row(3))
    assert "2 rows to process" in run(settings)
    assert query(settings, "SELECT count(*) FROM violation_location") == [(3,)]
    assert query(settings, "SELECT location_precision FROM violation_location WHERE summons_number = 2") == [
        (resolver.INTERPOLATED,)
    ]


def test_full_and_new_reference_data_redo_every_row(settings, monkeypatch):
    load(settings, row(1), row(2, house_number="103"))
    run(settings)
    assert "2 rows to process" in run(settings, full=True)
    assert "2 rows to process" in run(settings, refresh_reference=True)
    monkeypatch.setattr(resolver, "VERSION", resolver.VERSION + 1)
    assert "2 rows to process" in run(settings)


def test_interrupted_run_resumes(settings):
    load(settings, row(1, house_number="103"), row(2, house_number="151"), row(3))
    run(settings, report_only=True)  # creates the result table
    with duckdb.connect(str(settings.db_path)) as con:
        snapshot = reference.ensure(con, settings, report=lambda _: None, source_for=sources)

        def stop_after_first_chunk(message):
            if message.strip().startswith("1 /"):
                raise KeyboardInterrupt

        def streets():
            return reference.load_street_map(con)

        with pytest.raises(KeyboardInterrupt):
            location.run(con, streets, snapshot, report=stop_after_first_chunk, chunk_keys=1)
        assert location.run(con, streets, snapshot, report=lambda _: None) == 2


def test_report_only_counts_unprocessed_rows(settings):
    load(settings, row(1))
    assert "pending" in run(settings, report_only=True)


def test_incomplete_reference_download_keeps_the_old_copy(settings):
    load(settings, row(1))
    run(settings)

    def short(table):
        source = sources(table)
        source.claimed += 5
        return source

    with pytest.raises(transform.TransformError, match="received"):
        transform.run(settings, refresh_reference=True, report=lambda _: None, source_for=short)
    assert query(settings, "SELECT count(*) FROM ref_centerline") == [(len(centerline_rows()),)]


def test_missing_database(settings):
    with pytest.raises(transform.TransformError, match="run sync first"):
        run(settings)
    assert not settings.db_path.exists()


def test_parse_slice():
    assert parse_slice(b'"a","b"\n"1",""\n', ("a", "b")) == [["1", None]]
    with pytest.raises(InvalidPage):
        parse_slice(b'"a","b"\n"1","2', ("a", "b"))
