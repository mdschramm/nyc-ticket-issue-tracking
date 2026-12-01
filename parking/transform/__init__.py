"""Post-processing of downloaded rows, run after `sync` has saved them in DuckDB.

Each transformation reads violations_raw and writes its own table; none of them changes raw rows.
To add one, write a module like location.py and call it from `run`.
"""

from collections.abc import Callable

import duckdb

from ..config import Settings
from . import location, reference


class TransformError(Exception):
    """The transformation could not run."""


def run(
    settings: Settings,
    full: bool = False,
    refresh_reference: bool = False,
    report_only: bool = False,
    report: Callable[[str], None] = print,
    source_for: reference.SourceFactory | None = None,
) -> None:
    if not settings.db_path.exists():
        raise TransformError(f"no database at {settings.db_path}; run sync first")
    con = duckdb.connect(str(settings.db_path))
    try:
        if not con.execute("SELECT 1 FROM duckdb_tables() WHERE table_name = 'violations_raw'").fetchall():
            raise TransformError("the database has no violations_raw table; run sync first")
        if not report_only:
            try:
                snapshot = reference.ensure(con, settings, refresh_reference, report, source_for)
            except reference.ReferenceDataError as error:
                raise TransformError(str(error)) from error
            location.run(con, lambda: reference.load_street_map(con), snapshot, full=full, report=report)
        report(location.format_summary(location.summary(con)))
    finally:
        con.close()
