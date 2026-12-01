"""Decide what to download, advance cursors and verify counts. No SQL and no HTTP here."""

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from .config import Settings
from .schema import KEY, Batch, Row
from .sinks.base import BatchKey, Checkpoint, Sink

ALL = "all"
EARLIEST = "earliest"


class Source(Protocol):
    def manifest(self) -> list[Batch]: ...

    def fetch_page(self, batch: Batch, after: int | None, expected_rows: int) -> list[Row]: ...


class SyncError(Exception):
    """The sync stopped without changing anything further."""


@dataclass(frozen=True)
class Plan:
    batch: Batch
    key: BatchKey
    # "up_to_date", "excess" (local > remote), "fetch", "resume", "refetch" or "verify"
    action: str
    local_rows: int
    start: Checkpoint

    @property
    def rows_remaining(self) -> int:
        if self.action in ("fetch", "resume", "refetch"):
            return self.batch.rows - self.start.rows_fetched
        return 0


@dataclass(frozen=True)
class BatchStatus:
    batch_ts: str
    remote_rows: int
    local_rows: int
    state: str


def _read_manifest(source: Source, settings: Settings) -> list[Batch]:
    manifest = sorted(source.manifest(), key=lambda b: b.batch_ts)
    if not manifest:
        raise SyncError("the API lists no batches")
    unexpected = sorted({b.fiscal_year for b in manifest} - {settings.fiscal_year})
    if unexpected:
        raise SyncError(
            f"the API is publishing fiscal year(s) {', '.join(unexpected)}, but this sync is configured for "
            f"{settings.fiscal_year}. Nothing was changed. Local rows are kept; check the dataset before "
            "editing parking/config.py."
        )
    return manifest


def _key(settings: Settings, batch: Batch) -> BatchKey:
    return BatchKey(settings.dataset_id, settings.scope, batch.batch_ts, batch.fiscal_year)


def _select(manifest: list[Batch], selector: str) -> list[Batch]:
    if selector == ALL:
        return manifest
    if selector == EARLIEST:
        return manifest[:1]
    wanted = selector.removesuffix("Z")
    found = [b for b in manifest if b.batch_ts.removesuffix("Z") == wanted]
    if not found:
        available = ", ".join(b.batch_ts for b in manifest)
        raise SyncError(f"no published batch '{selector}'. Available: {available}")
    return found


def _plan(sink: Sink, key: BatchKey, batch: Batch) -> Plan:
    local = sink.count_rows(key)
    saved = sink.get_checkpoint(key)
    fresh = Checkpoint(expected_rows=batch.rows)

    if local > batch.rows:
        action, start = "excess", saved or fresh
    elif saved is None:
        # A batch can already have all its rows without a ledger entry only if the ledger was lost;
        # fetching again is safe and restores it.
        action, start = "fetch", fresh
    elif saved.complete:
        if local == batch.rows:
            action, start = "up_to_date", saved
        else:
            action, start = "refetch", fresh
    elif saved.expected_rows != batch.rows or local < saved.rows_fetched:
        # The batch changed, or rows went missing: the saved cursor can no longer be trusted.
        action, start = "refetch", fresh
    elif saved.rows_fetched >= batch.rows:
        if local == batch.rows:
            action, start = "verify", saved
        else:
            action, start = "refetch", fresh
    else:
        action, start = "resume", saved
    return Plan(batch, key, action, local, start)


def status(source: Source, sink: Sink, settings: Settings) -> list[BatchStatus]:
    sink.ensure_schema()
    manifest = _read_manifest(source, settings)
    result = []
    for batch in manifest:
        key = _key(settings, batch)
        local = sink.count_rows(key)
        saved = sink.get_checkpoint(key)
        if local > batch.rows:
            state = "local exceeds remote"
        elif saved is None:
            state = "not downloaded"
        elif saved.complete and local == batch.rows:
            state = "up to date"
        elif saved.complete:
            state = "behind"
        else:
            state = "partial"
        result.append(BatchStatus(batch.batch_ts, batch.rows, local, state))

    # Batches we downloaded that the API no longer lists.
    published = {b.batch_ts for b in manifest}
    for key in sink.list_batches(settings.dataset_id, settings.scope):
        if key.batch_ts not in published:
            result.append(BatchStatus(key.batch_ts, 0, sink.count_rows(key), "no longer published"))
    return result


def sync(
    source: Source,
    sink: Sink,
    settings: Settings,
    selector: str,
    dry_run: bool = False,
    max_pages: int | None = None,
    report: Callable[[str], None] = print,
) -> bool:
    """Sync the selected batches. Returns False if any batch could not be verified."""
    sink.ensure_schema()
    manifest = _read_manifest(source, settings)
    plans = [_plan(sink, _key(settings, b), b) for b in _select(manifest, selector)]

    for plan in plans:
        report(
            f"batch {plan.batch.batch_ts}: remote {plan.batch.rows:,}, local {plan.local_rows:,} -> "
            f"{plan.action.replace('_', ' ')}"
        )

    if dry_run:
        pages = sum(math.ceil(p.rows_remaining / settings.page_size) for p in plans)
        needs_verify = any(p.action in ("fetch", "resume", "refetch", "verify") for p in plans)
        report(
            f"dry run: {pages} page request(s); {1 + pages + int(needs_verify)} requests in total, "
            "including the batch list" + (" and verification" if needs_verify else "")
        )
        return True

    pages_used = 0
    to_verify: list[Plan] = []
    stopped_early = False
    for plan in plans:
        if plan.action in ("up_to_date", "excess"):
            continue
        if plan.action == "verify":
            to_verify.append(plan)
            continue
        if plan.action == "refetch":
            sink.reset(plan.key)

        total = plan.batch.rows
        after = plan.start.last_summons
        fetched = plan.start.rows_fetched
        while fetched < total:
            if max_pages is not None and pages_used >= max_pages:
                stopped_early = True
                break
            expected = min(settings.page_size, total - fetched)
            started = time.monotonic()
            rows = source.fetch_page(plan.batch, after, expected)
            downloaded = time.monotonic()
            after = int(rows[-1][KEY])
            fetched += len(rows)
            sink.commit_page(plan.key, rows, Checkpoint(total, after, fetched))
            pages_used += 1
            report(
                f"  {fetched:>9,} / {total:,} rows  (download {downloaded - started:.1f}s, "
                f"save {time.monotonic() - downloaded:.1f}s)"
            )
        if fetched >= total:
            to_verify.append(plan)
        if stopped_early:
            report(f"stopped after {max_pages} page(s); run again to resume")
            break

    ok = True
    if to_verify:
        latest = {b.batch_ts: b.rows for b in _read_manifest(source, settings)}
        for plan in to_verify:
            remote = latest.get(plan.batch.batch_ts, 0)
            local = sink.count_rows(plan.key)
            if local == remote == plan.batch.rows:
                sink.mark_complete(plan.key)
                report(f"batch {plan.batch.batch_ts}: verified, {local:,} rows")
            else:
                ok = False
                report(
                    f"batch {plan.batch.batch_ts}: NOT verified (local {local:,}, remote {remote:,}). "
                    "Run sync again."
                )

    for plan in plans:
        if plan.action == "excess":
            ok = False
            report(
                f"batch {plan.batch.batch_ts}: local rows ({plan.local_rows:,}) exceed remote "
                f"({plan.batch.rows:,}). Nothing was deleted; check this by hand."
            )
    return ok
