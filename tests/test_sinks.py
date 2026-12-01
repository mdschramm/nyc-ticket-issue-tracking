"""Behaviour every sink must have. Add new sinks to the `make_sink` fixture."""

import pytest
from helpers import NEW, OLD, make_row

from parking.sinks.base import BatchKey, Checkpoint
from parking.sinks.duckdb_sink import DuckDBSink

KEY_OLD = BatchKey("pvqr-7yc4", "all", OLD, "2027")
KEY_NEW = BatchKey("pvqr-7yc4", "all", NEW, "2027")


@pytest.fixture(params=["duckdb"])
def make_sink(request, tmp_path):
    opened = []

    def factory():
        sink = DuckDBSink(tmp_path / "test.duckdb")
        sink.ensure_schema()
        opened.append(sink)
        return sink

    yield factory
    for sink in opened:
        sink.close()


def stored(sink, summons, column):
    return sink._con.execute(
        f"SELECT {column} FROM violations_raw WHERE summons_number = ?", [summons]
    ).fetchall()[0][0]


def test_commit_saves_rows_and_checkpoint_across_reopen(make_sink):
    sink = make_sink()
    sink.commit_page(KEY_OLD, [make_row(1, house_number="12-34"), make_row(2)], Checkpoint(5, 2, 2))
    sink.close()

    reopened = make_sink()
    assert reopened.count_rows(KEY_OLD) == 2
    assert reopened.get_checkpoint(KEY_OLD) == Checkpoint(5, 2, 2, False)
    assert stored(reopened, 1, "house_number") == "12-34"
    assert stored(reopened, 2, "house_number") is None


def test_repeated_page_does_not_duplicate(make_sink):
    sink = make_sink()
    page = [make_row(1), make_row(2)]
    sink.commit_page(KEY_OLD, page, Checkpoint(2, 2, 2))
    sink.commit_page(KEY_OLD, page, Checkpoint(2, 2, 2))
    assert sink.count_rows(KEY_OLD) == 2


def test_failed_commit_saves_nothing(make_sink):
    sink = make_sink()
    sink.commit_page(KEY_OLD, [make_row(1)], Checkpoint(3, 1, 1))
    broken = Checkpoint(None, 2, 2)  # the ledger rejects a null expected_rows
    with pytest.raises(Exception):
        sink.commit_page(KEY_OLD, [make_row(2)], broken)
    assert sink.count_rows(KEY_OLD) == 1
    assert sink.get_checkpoint(KEY_OLD) == Checkpoint(3, 1, 1)
    # The sink is still usable afterwards.
    sink.commit_page(KEY_OLD, [make_row(2)], Checkpoint(3, 2, 2))
    assert sink.count_rows(KEY_OLD) == 2


def test_newer_version_replaces_older(make_sink):
    sink = make_sink()
    sink.commit_page(KEY_OLD, [make_row(1, vehicle_color="RED")], Checkpoint(1, 1, 1))
    sink.commit_page(KEY_NEW, [make_row(1, NEW, vehicle_color="BLUE")], Checkpoint(1, 1, 1))
    assert stored(sink, 1, "vehicle_color") == "BLUE"
    assert (sink.count_rows(KEY_OLD), sink.count_rows(KEY_NEW)) == (0, 1)


def test_older_version_never_overwrites_newer(make_sink):
    sink = make_sink()
    sink.commit_page(KEY_NEW, [make_row(1, NEW, vehicle_color="BLUE")], Checkpoint(1, 1, 1))
    sink.commit_page(KEY_OLD, [make_row(1, vehicle_color="RED")], Checkpoint(1, 1, 1))
    assert stored(sink, 1, "vehicle_color") == "BLUE"
    assert (sink.count_rows(KEY_OLD), sink.count_rows(KEY_NEW)) == (0, 1)


def test_complete_and_reset_keep_rows(make_sink):
    sink = make_sink()
    sink.commit_page(KEY_OLD, [make_row(1)], Checkpoint(1, 1, 1))
    sink.mark_complete(KEY_OLD)
    assert sink.get_checkpoint(KEY_OLD).complete
    sink.reset(KEY_OLD)
    assert sink.get_checkpoint(KEY_OLD) == Checkpoint(1, None, 0, False)
    assert sink.count_rows(KEY_OLD) == 1


def test_list_batches_is_oldest_first(make_sink):
    sink = make_sink()
    sink.commit_page(KEY_NEW, [make_row(2, NEW)], Checkpoint(1, 2, 1))
    sink.commit_page(KEY_OLD, [make_row(1)], Checkpoint(1, 1, 1))
    assert sink.list_batches("pvqr-7yc4", "all") == [KEY_OLD, KEY_NEW]
    assert sink.get_checkpoint(BatchKey("other", "all", OLD, "2027")) is None
