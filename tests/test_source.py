from pathlib import Path

import pytest
import requests

from parking.config import Settings
from parking.schema import Batch
from parking.source import InvalidPage, SchemaMismatch, SocrataSource, SourceError, parse_page

# A real three-row response from the API.
PAGE = (Path(__file__).parent / "fixtures" / "page.csv").read_bytes()
BATCH = Batch("2026-08-18T23:07:37.446Z", "2027", 3)


def test_parses_real_response():
    rows = parse_page(PAGE, BATCH, None, 3)
    assert [r["summons_number"] for r in rows] == ["1055675255", "1076851186", "1135102170"]
    assert rows[0]["src_updated_at"] == BATCH.batch_ts
    assert rows[0]["intersecting_street"] is None
    assert rows[0]["street_name"] == "ST NICHOLAS AVE"


@pytest.mark.parametrize(
    "body",
    [
        PAGE[:-1],  # lost the final newline
        PAGE[:-4],  # cut inside the last value
        PAGE[: len(PAGE) - 200],  # cut inside the last row
        PAGE[: len(PAGE) - 200] + b"\n",  # short last row that happens to end in a newline
        b"",
    ],
)
def test_rejects_truncated_response(body):
    with pytest.raises(InvalidPage):
        parse_page(body, BATCH, None, 3)


def test_rejects_wrong_row_count():
    with pytest.raises(InvalidPage, match="expected 4 rows"):
        parse_page(PAGE, BATCH, None, 4)


def test_rejects_rows_from_another_batch():
    with pytest.raises(InvalidPage, match="belongs to batch"):
        parse_page(PAGE, Batch("2026-09-17T19:30:50.612Z", "2027", 3), None, 3)


def test_rejects_rows_at_or_before_cursor():
    with pytest.raises(InvalidPage, match="out-of-order"):
        parse_page(PAGE, BATCH, 1055675255, 3)


def test_unknown_column_stops():
    header, rest = PAGE.split(b"\n", 1)
    body = header + b',"new_column"\n' + rest
    with pytest.raises(SchemaMismatch, match="new_column"):
        parse_page(body, BATCH, None, 3)


class FakeResponse:
    def __init__(self, status_code, content=b""):
        self.status_code = status_code
        self.content = content
        self.text = content.decode()


class FakeSession:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = []
        self.headers = {}

    def get(self, url, params, timeout):
        self.calls.append(params)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def make_source(session):
    return SocrataSource(Settings(), session=session, sleep=lambda _: None, report=lambda _: None)


def test_retries_until_a_complete_page_arrives():
    session = FakeSession(
        requests.exceptions.ChunkedEncodingError("connection broken"),
        FakeResponse(503),
        FakeResponse(200, PAGE[:-4]),
        FakeResponse(200, PAGE),
    )
    source = make_source(session)
    assert len(source.fetch_page(BATCH, None, 3)) == 3
    assert source.request_count == 4


def test_gives_up_after_retries():
    session = FakeSession(*[FakeResponse(429)] * 4)
    with pytest.raises(SourceError, match="giving up"):
        make_source(session).fetch_page(BATCH, None, 3)


def test_bad_query_is_not_retried():
    source = make_source(FakeSession(FakeResponse(400, b"bad query")))
    with pytest.raises(SourceError, match="HTTP 400"):
        source.fetch_page(BATCH, None, 3)
    assert source.request_count == 1


def test_page_query_uses_cursor():
    session = FakeSession(FakeResponse(200, PAGE))
    make_source(session).fetch_page(BATCH, 5, 3)
    assert session.calls[0]["$where"] == ":updated_at = '2026-08-18T23:07:37.446' AND summons_number > 5"
    assert session.calls[0]["$order"] == "summons_number"


def test_token_header_is_sent_only_when_set(monkeypatch):
    monkeypatch.setenv("SOCRATA_APP_TOKEN", "abc123")
    assert make_source(FakeSession()).__dict__["_session"].headers == {"X-App-Token": "abc123"}
    monkeypatch.setenv("SOCRATA_APP_TOKEN", "")
    assert make_source(FakeSession()).__dict__["_session"].headers == {}


def test_env_file_is_loaded_but_shell_wins(tmp_path, monkeypatch):
    import os

    from parking.config import load_env

    env_file = tmp_path / ".env"
    env_file.write_text("SOCRATA_APP_TOKEN=from-file\nOTHER_SETTING=from-file\n")
    # Set, then remove, so monkeypatch restores "not set" afterwards and nothing leaks into other tests.
    monkeypatch.setenv("SOCRATA_APP_TOKEN", "placeholder")
    monkeypatch.delenv("SOCRATA_APP_TOKEN")
    monkeypatch.setenv("OTHER_SETTING", "from-shell")
    load_env(env_file)
    assert os.environ["SOCRATA_APP_TOKEN"] == "from-file"
    assert os.environ["OTHER_SETTING"] == "from-shell"
    load_env(tmp_path / "missing.env")  # a missing file is fine
