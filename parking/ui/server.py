"""A small local web server: JSON endpoints over the DuckDB file plus the static map page.

It listens on the loopback address only and never sends plate or vehicle fields. Each request opens the
database read-only and closes it again, so `sync` and `transform` can run between requests.
"""

import json
import mimetypes
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import duckdb

from ..config import Settings
from . import queries

STATIC = Path(__file__).resolve().parent / "static"
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


def _hostname(header: str | None) -> str:
    """The name part of a Host header: 'localhost:8765' -> 'localhost', '[::1]:8765' -> '[::1]'."""
    host = header or ""
    if host.startswith("["):
        return host.partition("]")[0] + "]"
    return host.partition(":")[0]


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        super().__init__(message)
        self.status, self.message = status, message


class MapServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, settings: Settings, host: str | None = None, port: int | None = None):
        self.settings = settings
        super().__init__((host or settings.ui_host, settings.ui_port if port is None else port), _Handler)


class _Handler(BaseHTTPRequestHandler):
    server: MapServer

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - signature set by the base class
        print(f"{self.address_string()} {format % args}", file=sys.stderr)

    # Routing ---------------------------------------------------------------

    def do_GET(self) -> None:
        try:
            self._check_host()
            url = urlsplit(self.path)
            if url.path.startswith("/api/"):
                self._send_json(self._api(url.path[len("/api/") :], parse_qs(url.query)))
            else:
                self._send_static(url.path)
        except ApiError as error:
            self._send_json({"error": error.message}, error.status)
        except Exception as error:  # a bug must not leave the browser hanging or leak internals
            print(f"error: {error!r}", file=sys.stderr)
            self._send_json({"error": "internal error"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _check_host(self) -> None:
        # Refuses requests that reached this server under another name (DNS rebinding from a web page).
        if _hostname(self.headers.get("Host")) not in _LOCAL_HOSTS:
            raise ApiError(HTTPStatus.FORBIDDEN, "this server only answers on localhost")

    # API -------------------------------------------------------------------

    def _api(self, name: str, query: dict[str, list[str]]) -> dict | list:
        settings = self.server.settings

        def one(key: str) -> str | None:
            return query[key][0] if query.get(key) else None

        def codes() -> list[str] | None:
            return None if one("codes") == "all" else list(settings.default_violation_codes)

        try:
            if name == "config":
                return {
                    "default_violation_codes": list(settings.default_violation_codes),
                    "tile_url": settings.map_tile_url,
                    "attribution": settings.map_attribution,
                }
            with self._connect() as con:
                if name == "days":
                    return queries.days(con, settings.min_day_tickets)
                if name == "precincts":
                    return queries.precincts(con, one("day"), codes())
                start = queries.parse_minute(one("from"), 0)
                end = queries.parse_minute(one("to"), queries.LAST_MINUTE)
                if name == "issuers":
                    return queries.issuers(con, one("day"), one("precinct"), start, end, codes())
                if name == "tickets":
                    return queries.tickets(
                        con, one("day"), one("issuer"), one("precinct"), start, end, codes(), one("other") == "1"
                    )
        except queries.BadRequest as error:
            raise ApiError(HTTPStatus.BAD_REQUEST, str(error)) from error
        except duckdb.CatalogException as error:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "no locations yet: run `python -m parking transform`") from error
        raise ApiError(HTTPStatus.NOT_FOUND, f"no such endpoint: {name}")

    def _connect(self) -> duckdb.DuckDBPyConnection:
        path = self.server.settings.db_path
        try:
            return duckdb.connect(str(path), read_only=True)
        except (duckdb.IOException, duckdb.ConnectionException) as error:
            raise ApiError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"database busy or missing ({path.name}): if sync or transform is running, wait and try again",
            ) from error

    # Responses -------------------------------------------------------------

    def _send_json(self, body: dict | list, status: HTTPStatus = HTTPStatus.OK) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _send_static(self, url_path: str) -> None:
        relative = "index.html" if url_path in ("", "/") else url_path.lstrip("/")
        target = (STATIC / relative).resolve()
        if not target.is_relative_to(STATIC) or not target.is_file():
            raise ApiError(HTTPStatus.NOT_FOUND, "not found")
        data = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mimetypes.guess_type(target.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)
