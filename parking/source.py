"""Read batches and pages from the Socrata API. Knows nothing about databases."""

import csv
import io
import os
import time
from collections.abc import Callable

import requests

from .config import Settings
from .schema import COLUMNS, KEY, SYSTEM_COLUMNS, Batch, Row

RETRY_DELAYS = (5, 15, 45)
TIMEOUT = (30, 300)  # connect, read (seconds)


class SourceError(Exception):
    """The API could not give a usable response."""


class InvalidPage(SourceError):
    """A response arrived but is incomplete or not what was asked for."""


class SchemaMismatch(SourceError):
    """The API's columns differ from parking/schema.py. Retrying will not help."""


def parse_page(body: bytes, batch: Batch, after: int | None, expected_rows: int) -> list[Row]:
    """Turn a CSV response into rows, rejecting anything cut off or unexpected."""
    if not body.endswith(b"\n"):
        raise InvalidPage("response does not end with a newline (cut off?)")
    try:
        records = list(csv.reader(io.StringIO(body.decode("utf-8"), newline=""), strict=True))
    except (UnicodeDecodeError, csv.Error) as error:
        raise InvalidPage(f"unreadable CSV: {error}") from error
    if not records:
        raise InvalidPage("empty response")

    names = [SYSTEM_COLUMNS.get(name, name) for name in records[0]]
    if len(names) != len(set(names)) or set(names) != set(COLUMNS):
        unknown = sorted(set(names) - set(COLUMNS))
        missing = sorted(set(COLUMNS) - set(names))
        raise SchemaMismatch(f"unexpected columns: unknown={unknown} missing={missing}")

    data = records[1:]
    if len(data) != expected_rows:
        raise InvalidPage(f"expected {expected_rows} rows, received {len(data)}")

    rows: list[Row] = []
    previous = after if after is not None else -1
    for number, record in enumerate(data, start=1):
        if len(record) != len(names):
            raise InvalidPage(f"row {number} has {len(record)} fields, expected {len(names)}")
        row = {name: value if value != "" else None for name, value in zip(names, record)}
        if row["src_updated_at"] != batch.batch_ts:
            raise InvalidPage(f"row {number} belongs to batch {row['src_updated_at']}")
        if row["fiscal_year"] != batch.fiscal_year:
            raise InvalidPage(f"row {number} has fiscal_year {row['fiscal_year']}")
        key = row[KEY]
        if key is None or not key.isdigit() or int(key) <= previous:
            raise InvalidPage(f"row {number} has an invalid or out-of-order {KEY}: {key}")
        previous = int(key)
        rows.append(row)
    return rows


def parse_slice(body: bytes, columns: tuple[str, ...]) -> list[list[str | None]]:
    if not body.endswith(b"\n"):
        raise InvalidPage("response does not end with a newline (cut off?)")
    csv.field_size_limit(10_000_000)  # street geometries are long
    try:
        records = list(csv.reader(io.StringIO(body.decode("utf-8"), newline=""), strict=True))
    except (UnicodeDecodeError, csv.Error) as error:
        raise InvalidPage(f"unreadable CSV: {error}") from error
    if not records or tuple(records[0]) != columns:
        raise SchemaMismatch(f"unexpected columns: {records[0] if records else None}")
    if any(len(record) != len(columns) for record in records[1:]):
        raise InvalidPage("a row has the wrong number of fields")
    return [[value if value != "" else None for value in record] for record in records[1:]]


class SocrataSource:
    def __init__(
        self,
        settings: Settings,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        report: Callable[[str], None] = print,
    ):
        self._base = f"https://{settings.domain}/resource/{settings.dataset_id}"
        self._page_size = settings.page_size
        self._session = session or requests.Session()
        token = os.environ.get("SOCRATA_APP_TOKEN")
        if token:
            self._session.headers["X-App-Token"] = token
        self._sleep = sleep
        self._report = report
        self.request_count = 0

    def manifest(self) -> list[Batch]:
        params = {
            "$select": ":updated_at AS batch_ts, fiscal_year, count(*) AS n",
            "$group": ":updated_at, fiscal_year",
            "$order": ":updated_at, fiscal_year",
            "$limit": "50000",
        }

        def parse(response: requests.Response) -> list[Batch]:
            try:
                return [Batch(r["batch_ts"], r["fiscal_year"], int(r["n"])) for r in response.json()]
            except (ValueError, KeyError, TypeError) as error:
                raise InvalidPage(f"unreadable batch list: {error!r}") from error

        return self._get(f"{self._base}.json", params, parse)

    def fetch_page(self, batch: Batch, after: int | None, expected_rows: int) -> list[Row]:
        where = f":updated_at = '{batch.batch_ts.removesuffix('Z')}'"
        if after is not None:
            where += f" AND {KEY} > {int(after)}"
        params = {
            "$select": ":*, *",
            "$where": where,
            "$order": KEY,
            "$limit": str(self._page_size),
        }
        return self._get(
            f"{self._base}.csv",
            params,
            lambda response: parse_page(response.content, batch, after, expected_rows),
        )

    def count(self) -> int:
        def parse(response: requests.Response) -> int:
            try:
                return int(response.json()[0]["n"])
            except (ValueError, KeyError, IndexError, TypeError) as error:
                raise InvalidPage(f"unreadable row count: {error!r}") from error

        return self._get(f"{self._base}.json", {"$select": "count(*) AS n"}, parse)

    def fetch_slice(self, columns: tuple[str, ...], offset: int) -> list[list[str | None]]:
        """One page of the named columns in a stable order, for whole-table downloads."""
        params = {
            "$select": ", ".join(columns),
            "$order": ":id",
            "$limit": str(self._page_size),
            "$offset": str(offset),
        }
        return self._get(f"{self._base}.csv", params, lambda r: parse_slice(r.content, columns))

    def _get(self, url, params, parse):
        """GET with retries for network errors, throttling, server errors and bad responses."""
        for attempt in range(len(RETRY_DELAYS) + 1):
            self.request_count += 1
            try:
                response = self._session.get(url, params=params, timeout=TIMEOUT)
                if response.status_code == 429 or response.status_code >= 500:
                    problem = f"HTTP {response.status_code}"
                elif response.status_code != 200:
                    raise SourceError(f"HTTP {response.status_code}: {response.text[:500]}")
                else:
                    return parse(response)
            except (requests.RequestException, InvalidPage) as error:
                problem = str(error)
            if attempt < len(RETRY_DELAYS):
                delay = RETRY_DELAYS[attempt]
                self._report(f"  request failed ({problem}); retrying in {delay}s")
                self._sleep(delay)
        raise SourceError(f"giving up after {len(RETRY_DELAYS) + 1} attempts: {problem}")
