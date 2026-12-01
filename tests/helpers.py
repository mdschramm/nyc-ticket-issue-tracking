from parking.schema import COLUMNS, Batch, Row

OLD = "2026-08-18T23:07:37.446Z"
NEW = "2026-09-17T19:30:50.612Z"


def make_row(summons: int, batch_ts: str = OLD, fiscal_year: str = "2027", **values) -> Row:
    row: Row = {column: None for column in COLUMNS}
    row.update(
        summons_number=str(summons),
        src_updated_at=batch_ts,
        src_created_at=batch_ts,
        fiscal_year=fiscal_year,
    )
    row.update(values)
    return row


class FakeSource:
    """An in-memory stand-in for the API."""

    def __init__(self, rows: list[Row]):
        self.rows = {int(r["summons_number"]): r for r in rows}
        self.page_calls: list[tuple[str, int | None, int]] = []
        self.manifest_calls = 0
        self.fail_after_pages: int | None = None

    def put(self, *rows: Row) -> None:
        self.rows.update({int(r["summons_number"]): r for r in rows})

    def manifest(self) -> list[Batch]:
        self.manifest_calls += 1
        counts: dict[tuple[str, str], int] = {}
        for row in self.rows.values():
            key = (row["src_updated_at"], row["fiscal_year"])
            counts[key] = counts.get(key, 0) + 1
        return [Batch(ts, year, n) for (ts, year), n in sorted(counts.items())]

    def fetch_page(self, batch: Batch, after: int | None, expected_rows: int) -> list[Row]:
        if self.fail_after_pages is not None and len(self.page_calls) >= self.fail_after_pages:
            raise KeyboardInterrupt
        self.page_calls.append((batch.batch_ts, after, expected_rows))
        keys = sorted(
            k
            for k, r in self.rows.items()
            if r["src_updated_at"] == batch.batch_ts and (after is None or k > after)
        )
        return [self.rows[k] for k in keys[:expected_rows]]
