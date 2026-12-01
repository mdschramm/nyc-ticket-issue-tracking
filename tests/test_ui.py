"""The map's queries and local server, on a small database with hand-made located tickets."""

import http.client
import json
import subprocess
import sys
import threading
from dataclasses import replace

import duckdb
import pytest
from helpers import NEW, make_row

from parking.config import Settings
from parking.sinks.base import BatchKey, Checkpoint
from parking.sinks.duckdb_sink import DuckDBSink
from parking.transform import location
from parking.ui import queries
from parking.ui.server import MapServer

KEY = BatchKey("pvqr-7yc4", "all", NEW, "2027")
DAY = "2026-06-15"
LAT, LON = 40.78, -73.97


def ticket(summons, time="1015A", code="21", precinct="24", agency="T", issuer="111", day=DAY, command="T740"):
    return make_row(
        summons, NEW,
        issue_date=f"{day}T00:00:00.000", violation_time=time, violation_code=code, violation_precinct=precinct,
        issuing_agency=agency, issuer_code=issuer, issuer_command=command, issuer_precinct=precinct,
        violation_description=f"description of {code}",
    )  # fmt: skip


def build(path, rows, unplaced=(), camera=()):
    """Raw rows plus a location for each. `unplaced` summons numbers get no coordinates."""
    sink = DuckDBSink(path)
    sink.ensure_schema()
    sink.commit_page(KEY, rows, Checkpoint(len(rows), int(rows[-1]["summons_number"]), len(rows)))
    sink.close()
    with duckdb.connect(str(path)) as con:
        location.ensure_schema(con)
        for row in rows:
            summons = int(row["summons_number"])
            placed = summons not in unplaced
            con.execute(
                "INSERT INTO violation_location (summons_number, location, location_precision, latitude, longitude,"
                " input_hash, run_signature) VALUES (?, ?, ?, ?, ?, 'h', 's')",
                [summons, f"place {summons}" if placed else None, "address" if placed else "unresolved",
                 LAT + summons / 10_000 if placed else None, LON if placed else None],
            )  # fmt: skip


@pytest.fixture
def db(tmp_path):
    rows = [
        ticket(1, "1215A"),                      # just after midnight
        ticket(2, "0900A"),
        ticket(3, "1015A", code="38"),           # not a default code
        ticket(4, "1230P", precinct="25"),       # just after noon, another precinct
        ticket(5, "0230P"),
        ticket(6, "2530A"),                      # impossible time
        ticket(7, "0800A"),                      # will have no coordinates
        ticket(8, "0900A", agency="P"),          # same issuer code, different agency
        ticket(9, "0900A", issuer="0", precinct="0", command="0"),  # camera
        ticket(10, "0900A", day="2026-06-16"),
        ticket(11, "0900A", agency="S", issuer="0", command="QE12"),  # shared code 0: not a person
    ]
    path = tmp_path / "ui.duckdb"
    build(path, rows, unplaced={7})
    with duckdb.connect(str(path), read_only=True) as con:
        yield con


def get(con, **options):
    args = dict(day=DAY, issuer="T:111", precinct=None, start=0, end=queries.LAST_MINUTE, codes=None, other_precincts=False)
    args.update(options)
    return queries.tickets(con, **args)


def test_times_become_minutes_after_midnight(db):
    minutes = {t["summons"]: t["minute"] for t in get(db)["tickets"]}
    assert minutes == {1: 15, 2: 540, 3: 615, 4: 750, 5: 870}  # 12:15 AM is minute 15, 12:30 PM is 750


def test_tickets_come_back_in_time_order_and_unusable_ones_are_counted(db):
    result = get(db)
    assert [t["summons"] for t in result["tickets"]] == [1, 2, 3, 4, 5]
    assert (result["unplaced"], result["bad_time"]) == (1, 1)  # summons 7 has no point, summons 6 has no clock time


def test_only_the_wanted_violation_codes(db):
    assert [t["summons"] for t in get(db, codes=["21"])["tickets"]] == [1, 2, 4, 5]
    assert 3 in [t["summons"] for t in get(db, codes=None)["tickets"]]


def test_precinct_and_other_precincts(db):
    assert [t["summons"] for t in get(db, precinct="24")["tickets"]] == [1, 2, 3, 5]
    assert 4 in [t["summons"] for t in get(db, precinct="24", other_precincts=True)["tickets"]]


def test_time_range_is_inclusive(db):
    assert [t["summons"] for t in get(db, start=540, end=615)["tickets"]] == [2, 3]


def test_issuer_codes_repeat_across_agencies(db):
    assert [t["summons"] for t in get(db, issuer="P:111")["tickets"]] == [8]


def test_camera_tickets_and_shared_issuer_code_zero_are_not_issuers(db):
    assert [i["issuer"] for i in queries.issuers(db, DAY, None, 0, queries.LAST_MINUTE, None)] == ["T:111", "P:111"]
    assert queries.precincts(db, DAY, None)[0]["tickets"] == 5  # tickets 9 and 11 are in no count at all


def test_issuers_are_counted_busiest_first(db):
    found = queries.issuers(db, DAY, "24", 0, queries.LAST_MINUTE, ["21"])
    assert [(i["issuer"], i["tickets"]) for i in found] == [("T:111", 3), ("P:111", 1)]


def test_precincts_for_a_day(db):
    assert queries.precincts(db, DAY, None) == [{"precinct": "24", "tickets": 5}, {"precinct": "25", "tickets": 1}]
    assert queries.precincts(db, DAY, ["38"]) == [{"precinct": "24", "tickets": 1}]


def test_days_below_the_limit_are_hidden(db):
    assert queries.days(db, 1) == [{"day": DAY, "tickets": 6}, {"day": "2026-06-16", "tickets": 1}]
    assert queries.days(db, 3) == [{"day": DAY, "tickets": 6}]


@pytest.mark.parametrize("bad", [None, "", "15 June", "2026-6-1"])
def test_bad_days(bad):
    with pytest.raises(queries.BadRequest):
        queries.parse_day(bad)


@pytest.mark.parametrize("bad", [None, "111", "T:", ":111"])
def test_bad_issuers(bad):
    with pytest.raises(queries.BadRequest):
        queries.parse_issuer(bad)


def test_minutes_from_the_page():
    assert queries.parse_minute("08:30", 0) == 510
    assert queries.parse_minute("", 7) == 7
    with pytest.raises(queries.BadRequest):
        queries.parse_minute("25:00", 0)


# Server ----------------------------------------------------------------------


@pytest.fixture
def server(tmp_path):
    path = tmp_path / "ui.duckdb"
    build(path, [ticket(1, "0900A"), ticket(2, "1000A", code="38")])
    settings = replace(Settings(), db_path=path, min_day_tickets=1)
    running = MapServer(settings, port=0)
    thread = threading.Thread(target=running.serve_forever, daemon=True)
    thread.start()
    yield running
    running.shutdown()
    running.server_close()


def fetch(server, path, host=None):
    connection = http.client.HTTPConnection(*server.server_address[:2])
    connection.putrequest("GET", path, skip_host=host is not None)
    if host is not None:
        connection.putheader("Host", host)
    connection.endheaders()
    response = connection.getresponse()
    body = response.read()
    connection.close()
    return response.status, response.getheader("Content-Type"), body


def api(server, path, **kwargs):
    status, _, body = fetch(server, path, **kwargs)
    return status, json.loads(body)


def test_config_lists_the_default_codes_and_map_tiles(server):
    status, body = api(server, "/api/config")
    assert status == 200
    assert body["default_violation_codes"] == ["14", "15", "20", "21"]
    assert "{z}" in body["tile_url"] and "OpenStreetMap" in body["attribution"]


def test_tickets_use_the_default_codes_unless_all_are_asked_for(server):
    path = f"/api/tickets?day={DAY}&issuer=T:111"
    assert [t["summons"] for t in api(server, path)[1]["tickets"]] == [1]
    assert [t["summons"] for t in api(server, path + "&codes=all")[1]["tickets"]] == [1, 2]


def test_no_plate_or_vehicle_fields_are_sent(server):
    sent = set(api(server, f"/api/tickets?day={DAY}&issuer=T:111")[1]["tickets"][0])
    assert sent == {"summons", "minute", "lat", "lon", "code", "description", "precinct", "location", "precision"}


def test_bad_request_is_explained(server):
    status, body = api(server, "/api/tickets?day=soon&issuer=T:111")
    assert status == 400 and "day" in body["error"]


def test_unknown_endpoint(server):
    assert api(server, "/api/nothing")[0] == 404


def test_requests_under_another_host_name_are_refused(server):
    assert api(server, "/api/config", host="evil.example")[0] == 403
    assert api(server, "/api/config", host="localhost:1234")[0] == 200


def test_page_is_served_and_paths_cannot_escape(server):
    status, kind, body = fetch(server, "/")
    assert (status, kind) == (200, "text/html") and b"<title>" in body
    assert fetch(server, "/../server.py")[0] == 404
    assert fetch(server, "/%2e%2e/server.py")[0] == 404


def test_database_without_locations_says_what_to_run(tmp_path):
    path = tmp_path / "raw.duckdb"
    sink = DuckDBSink(path)
    sink.ensure_schema()
    sink.close()
    running = MapServer(replace(Settings(), db_path=path), port=0)
    threading.Thread(target=running.serve_forever, daemon=True).start()
    try:
        status, body = api(running, "/api/days")
        assert status == 503 and "transform" in body["error"]
    finally:
        running.shutdown()
        running.server_close()


def test_database_locked_by_another_program(tmp_path):
    path = tmp_path / "locked.duckdb"
    build(path, [ticket(1)])
    holder = subprocess.Popen(
        [sys.executable, "-I", "-c",
         "import duckdb,sys; c = duckdb.connect(sys.argv[1]); print('ready', flush=True); sys.stdin.read()", str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        assert holder.stdout.readline().strip() == "ready"
        running = MapServer(replace(Settings(), db_path=path), port=0)
        threading.Thread(target=running.serve_forever, daemon=True).start()
        try:
            status, body = api(running, "/api/days")
            assert status == 503 and "busy" in body["error"]
        finally:
            running.shutdown()
            running.server_close()
    finally:
        holder.stdin.close()
        holder.wait(timeout=10)
