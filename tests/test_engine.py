from dataclasses import replace

import pytest
from helpers import NEW, OLD, FakeSource, make_row

from parking import engine
from parking.config import Settings
from parking.sinks.duckdb_sink import DuckDBSink

SETTINGS = replace(Settings(), page_size=2)


@pytest.fixture
def sink(tmp_path):
    sink = DuckDBSink(tmp_path / "test.duckdb")
    yield sink
    sink.close()


@pytest.fixture
def source():
    return FakeSource([make_row(n) for n in range(1, 6)] + [make_row(n, NEW) for n in range(6, 9)])


def run(source, sink, selector="earliest", **options):
    messages = []
    ok = engine.sync(source, sink, SETTINGS, selector, report=messages.append, **options)
    return ok, "\n".join(messages)


def states(source, sink):
    return {s.batch_ts: (s.state, s.local_rows) for s in engine.status(source, sink, SETTINGS)}


def test_earliest_downloads_only_the_oldest_batch(source, sink):
    ok, _ = run(source, sink)
    assert ok
    assert source.page_calls == [(OLD, None, 2), (OLD, 2, 2), (OLD, 4, 1)]
    assert source.manifest_calls == 2
    assert states(source, sink) == {OLD: ("up to date", 5), NEW: ("not downloaded", 0)}


def test_rerun_makes_one_request(source, sink):
    run(source, sink)
    source.page_calls.clear()
    source.manifest_calls = 0
    ok, _ = run(source, sink)
    assert ok
    assert (source.manifest_calls, source.page_calls) == (1, [])


def test_later_batch_by_timestamp_then_all(source, sink):
    run(source, sink, NEW.removesuffix("Z"))
    assert states(source, sink)[OLD] == ("not downloaded", 0)
    source.page_calls.clear()
    run(source, sink, "all")
    assert {call[0] for call in source.page_calls} == {OLD}


def test_unknown_batch_is_an_error(source, sink):
    with pytest.raises(engine.SyncError, match="no published batch"):
        run(source, sink, "2020-01-01T00:00:00.000Z")


def test_dry_run_downloads_nothing(source, sink):
    ok, output = run(source, sink, dry_run=True)
    assert ok
    assert source.page_calls == []
    assert "3 page request(s); 5 requests in total" in output


def test_max_pages_then_resume(source, sink):
    run(source, sink, max_pages=1)
    assert states(source, sink)[OLD] == ("partial", 2)
    assert source.manifest_calls == 2  # one for the sync, one for status: no verification
    source.page_calls.clear()
    run(source, sink)
    assert source.page_calls == [(OLD, 2, 2), (OLD, 4, 1)]
    assert states(source, sink)[OLD] == ("up to date", 5)


def test_interrupted_run_resumes(source, sink):
    source.fail_after_pages = 2
    with pytest.raises(KeyboardInterrupt):
        run(source, sink)
    source.fail_after_pages = None
    source.page_calls.clear()
    run(source, sink)
    assert source.page_calls == [(OLD, 4, 1)]
    assert states(source, sink)[OLD] == ("up to date", 5)


def test_unexpected_fiscal_year_changes_nothing(source, sink):
    run(source, sink)
    rolled_over = FakeSource([make_row(100, NEW, fiscal_year="2028")])
    with pytest.raises(engine.SyncError, match="2028"):
        run(rolled_over, sink, "all")
    assert rolled_over.page_calls == []
    assert states(source, sink)[OLD] == ("up to date", 5)


def test_missing_local_rows_are_refetched(source, sink):
    run(source, sink)
    sink._con.execute("DELETE FROM violations_raw WHERE summons_number = 2").fetchall()  # simulate damage
    assert states(source, sink)[OLD] == ("behind", 4)
    source.page_calls.clear()
    ok, _ = run(source, sink)
    assert ok
    assert source.page_calls[0] == (OLD, None, 2)
    assert states(source, sink)[OLD] == ("up to date", 5)


def test_local_above_remote_is_reported_and_kept(source, sink):
    run(source, sink)
    del source.rows[3]
    source.page_calls.clear()
    ok, output = run(source, sink)
    assert not ok
    assert "Nothing was deleted" in output
    assert source.page_calls == []
    assert states(source, sink)[OLD] == ("local exceeds remote", 5)


def test_rows_moved_to_a_newer_batch(source, sink):
    run(source, sink)
    source.put(make_row(1, NEW, vehicle_color="BLUE"))
    assert states(source, sink)[OLD] == ("local exceeds remote", 5)
    ok, _ = run(source, sink, NEW)
    assert ok
    assert states(source, sink) == {OLD: ("up to date", 4), NEW: ("up to date", 4)}


def test_vanished_batch_stays_visible(source, sink):
    run(source, sink)
    for n in range(1, 6):
        source.put(make_row(n, NEW))
    assert states(source, sink)[OLD] == ("no longer published", 5)


def test_change_during_download_is_not_marked_complete(source, sink):
    original = source.fetch_page

    def fetch_then_change(batch, after, expected):
        rows = original(batch, after, expected)
        if after == 4:
            source.put(make_row(9))  # the batch grows before verification
        return rows

    source.fetch_page = fetch_then_change
    ok, output = run(source, sink)
    assert not ok
    assert "NOT verified" in output
    source.fetch_page = original
    ok, _ = run(source, sink)
    assert ok
    assert states(source, sink)[OLD] == ("up to date", 6)
