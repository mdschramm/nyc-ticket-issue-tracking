"""Command line: connects the API source and a database sink to the sync engine."""

import argparse
import sys
from dataclasses import replace
from pathlib import Path

import duckdb

from . import engine, transform, ui
from .config import Settings, load_env
from .sinks.duckdb_sink import DuckDBSink
from .source import SocrataSource, SourceError


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _cannot_open(path: Path, error: Exception) -> str:
    return (
        f"cannot open {path}. If the DuckDB UI or another program has it open, close it and try again.\n{error}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m parking", description=__doc__)
    parser.add_argument("--db", type=Path, help="DuckDB file (default: data/parking.duckdb)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="show published batches and what is stored locally")
    sync_parser = commands.add_parser("sync", help="download batches")
    which = sync_parser.add_mutually_exclusive_group()
    which.add_argument("--batch", metavar="earliest|TIMESTAMP", help="download or resume one batch")
    which.add_argument("--all", action="store_true", help="download everything missing or incomplete")
    sync_parser.add_argument("--dry-run", action="store_true", help="show the plan without downloading")
    sync_parser.add_argument("--max-pages", type=_positive, help="stop after this many pages")
    transform_parser = commands.add_parser(
        "transform", help="post-process downloaded rows (adds standardised locations)"
    )
    transform_parser.add_argument("--full", action="store_true", help="redo every row, not only new or changed ones")
    transform_parser.add_argument(
        "--refresh-reference", action="store_true", help="download the NYC street and address data again"
    )
    transform_parser.add_argument("--report-only", action="store_true", help="print the summary without processing")
    serve_parser = commands.add_parser("serve", help="open the map that replays an issuer's tickets")
    serve_parser.add_argument("--port", type=int, help="port to listen on (default: 8765)")
    serve_parser.add_argument("--no-browser", action="store_true", help="do not open the page automatically")
    args = parser.parse_args(argv)
    load_env()

    if args.command == "sync" and not (args.batch or args.all):
        sync_parser.print_usage(sys.stderr)
        print("choose what to download: --batch earliest, --batch TIMESTAMP, or --all", file=sys.stderr)
        return 2

    settings = Settings()
    if args.db:
        settings = replace(settings, db_path=args.db)

    def report(message: str) -> None:
        print(message, flush=True)

    if args.command == "serve":
        try:
            ui.serve(settings, port=args.port, open_browser=not args.no_browser, report=report)
            return 0
        except ui.UiError as error:
            print(f"stopped: {error}", file=sys.stderr)
            return 1
        except OSError as error:  # for example the port is already in use
            print(f"cannot start the map: {error}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("\nstopped", file=sys.stderr)
            return 0

    if args.command == "transform":
        try:
            transform.run(
                settings,
                full=args.full,
                refresh_reference=args.refresh_reference,
                report_only=args.report_only,
                report=report,
            )
            return 0
        except duckdb.IOException as error:
            print(_cannot_open(settings.db_path, error), file=sys.stderr)
            return 1
        except (transform.TransformError, SourceError) as error:
            print(f"stopped: {error}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("\ninterrupted; run the same command again to resume", file=sys.stderr)
            return 130

    try:
        sink = DuckDBSink(settings.db_path)
    except duckdb.IOException as error:
        print(_cannot_open(settings.db_path, error), file=sys.stderr)
        return 1

    source = SocrataSource(settings, report=report)
    try:
        if args.command == "status":
            report(f"{'batch (load time, UTC)':<28}{'remote':>12}{'local':>12}  state")
            for item in engine.status(source, sink, settings):
                report(f"{item.batch_ts:<28}{item.remote_rows:>12,}{item.local_rows:>12,}  {item.state}")
            ok = True
        else:
            ok = engine.sync(
                source,
                sink,
                settings,
                engine.ALL if args.all else args.batch,
                dry_run=args.dry_run,
                max_pages=args.max_pages,
                report=report,
            )
        report(f"API requests made: {source.request_count}")
        return 0 if ok else 1
    except (engine.SyncError, SourceError) as error:
        print(f"stopped: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted; run the same command again to resume", file=sys.stderr)
        return 130
    finally:
        sink.close()


if __name__ == "__main__":
    sys.exit(main())
