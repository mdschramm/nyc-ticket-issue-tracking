from pathlib import Path

import duckdb
import pyarrow as pa

from ..schema import COLUMNS, KEY, Row
from .base import BatchKey, Checkpoint

_NON_KEY = [c for c in COLUMNS if c != KEY]

_CREATE_ROWS = f"""
CREATE TABLE IF NOT EXISTS violations_raw (
    {KEY} BIGINT PRIMARY KEY,
    {", ".join(f"{c} VARCHAR" for c in _NON_KEY)},
    fetched_at TIMESTAMP
)
"""

_CREATE_LEDGER = """
CREATE TABLE IF NOT EXISTS sync_ledger (
    dataset_id VARCHAR,
    scope VARCHAR,
    batch_ts VARCHAR,
    fiscal_year VARCHAR NOT NULL,
    expected_rows BIGINT NOT NULL,
    last_summons BIGINT,
    rows_fetched BIGINT NOT NULL,
    status VARCHAR NOT NULL,
    updated_at TIMESTAMP,
    PRIMARY KEY (dataset_id, scope, batch_ts)
)
"""

_UPSERT_ROWS = f"""
INSERT INTO violations_raw ({KEY}, {", ".join(_NON_KEY)}, fetched_at)
SELECT CAST({KEY} AS BIGINT), {", ".join(_NON_KEY)}, current_timestamp::TIMESTAMP
FROM incoming_page
ON CONFLICT ({KEY}) DO UPDATE SET
    {", ".join(f"{c} = excluded.{c}" for c in _NON_KEY + ["fetched_at"])}
WHERE excluded.src_updated_at >= violations_raw.src_updated_at
"""

_UPSERT_LEDGER = """
INSERT INTO sync_ledger
VALUES (?, ?, ?, ?, ?, ?, ?, ?, current_timestamp::TIMESTAMP)
ON CONFLICT (dataset_id, scope, batch_ts) DO UPDATE SET
    fiscal_year = excluded.fiscal_year,
    expected_rows = excluded.expected_rows,
    last_summons = excluded.last_summons,
    rows_fetched = excluded.rows_fetched,
    status = excluded.status,
    updated_at = excluded.updated_at
"""

_WHERE_BATCH = "WHERE dataset_id = ? AND scope = ? AND batch_ts = ?"


def _ledger_key(batch: BatchKey) -> list[str]:
    return [batch.dataset_id, batch.scope, batch.batch_ts]


class DuckDBSink:
    def __init__(self, path: Path | str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._con = duckdb.connect(str(path))

    def _run(self, sql: str, params: list | None = None) -> list[tuple]:
        # DuckDB refuses further work on a connection until the previous result is fully read.
        return self._con.execute(sql, params).fetchall()

    def ensure_schema(self) -> None:
        self._run(_CREATE_ROWS)
        self._run(_CREATE_LEDGER)

    def get_checkpoint(self, batch: BatchKey) -> Checkpoint | None:
        found = self._run(
            f"SELECT expected_rows, last_summons, rows_fetched, status FROM sync_ledger {_WHERE_BATCH}",
            _ledger_key(batch),
        )
        if not found:
            return None
        expected, last, fetched, status = found[0]
        return Checkpoint(expected, last, fetched, status == "complete")

    def commit_page(self, batch: BatchKey, rows: list[Row], checkpoint: Checkpoint) -> None:
        page = pa.table({c: pa.array([r[c] for r in rows], type=pa.string()) for c in COLUMNS})
        self._con.register("incoming_page", page)
        try:
            self._run("BEGIN TRANSACTION")
            try:
                self._run(_UPSERT_ROWS)
                self._run(
                    _UPSERT_LEDGER,
                    _ledger_key(batch)
                    + [
                        batch.fiscal_year,
                        checkpoint.expected_rows,
                        checkpoint.last_summons,
                        checkpoint.rows_fetched,
                        "complete" if checkpoint.complete else "in_progress",
                    ],
                )
                self._run("COMMIT")
            except BaseException:
                self._run("ROLLBACK")
                raise
        finally:
            self._con.unregister("incoming_page")

    def count_rows(self, batch: BatchKey) -> int:
        return self._run(
            "SELECT count(*) FROM violations_raw WHERE src_updated_at = ? AND fiscal_year = ?",
            [batch.batch_ts, batch.fiscal_year],
        )[0][0]

    def mark_complete(self, batch: BatchKey) -> None:
        self._run(
            f"UPDATE sync_ledger SET status = 'complete', updated_at = current_timestamp::TIMESTAMP {_WHERE_BATCH}",
            _ledger_key(batch),
        )

    def reset(self, batch: BatchKey) -> None:
        self._run(
            "UPDATE sync_ledger SET last_summons = NULL, rows_fetched = 0, status = 'in_progress', "
            f"updated_at = current_timestamp::TIMESTAMP {_WHERE_BATCH}",
            _ledger_key(batch),
        )

    def list_batches(self, dataset_id: str, scope: str) -> list[BatchKey]:
        found = self._run(
            "SELECT batch_ts, fiscal_year FROM sync_ledger WHERE dataset_id = ? AND scope = ? ORDER BY batch_ts",
            [dataset_id, scope],
        )
        return [BatchKey(dataset_id, scope, ts, year) for ts, year in found]

    def close(self) -> None:
        self._con.close()
