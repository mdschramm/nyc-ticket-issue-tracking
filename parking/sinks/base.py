"""What the sync engine needs from a database.

Rules every sink must follow (checked by tests/test_sinks.py):
- commit_page saves the rows and the checkpoint in one transaction.
- Rows are upserted on summons_number. An older src_updated_at never overwrites a newer one.
- Nothing deletes rows. reset only clears the cursor.
"""

from dataclasses import dataclass
from typing import Protocol

from ..schema import Row


@dataclass(frozen=True)
class BatchKey:
    dataset_id: str
    scope: str
    batch_ts: str
    fiscal_year: str


@dataclass(frozen=True)
class Checkpoint:
    expected_rows: int
    last_summons: int | None = None
    rows_fetched: int = 0
    complete: bool = False


class Sink(Protocol):
    def ensure_schema(self) -> None: ...

    def get_checkpoint(self, batch: BatchKey) -> Checkpoint | None: ...

    def commit_page(self, batch: BatchKey, rows: list[Row], checkpoint: Checkpoint) -> None: ...

    def count_rows(self, batch: BatchKey) -> int:
        """Stored rows whose current version belongs to this batch."""
        ...

    def mark_complete(self, batch: BatchKey) -> None: ...

    def reset(self, batch: BatchKey) -> None: ...

    def list_batches(self, dataset_id: str, scope: str) -> list[BatchKey]:
        """Every batch in the ledger, oldest first."""
        ...

    def close(self) -> None: ...
