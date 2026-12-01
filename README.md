# Parking violations sync

Copies NYC parking violations (`pvqr-7yc4`) from the Socrata API into a local DuckDB file, one load batch at a time.

## Setup

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
brew install duckdb        # command-line tool and browser UI
source .venv/bin/activate  # then `python -m parking ...` works
```

An optional Socrata app token raises the API's request limits. Put it in a `.env` file in the project folder
(`cp .env.example .env`, then edit the line `SOCRATA_APP_TOKEN=`). The file is read on every command and is
listed in `.gitignore`. A `SOCRATA_APP_TOKEN` already exported in the shell takes priority. A wrong token stops
the sync with `HTTP 403`; leave the line empty to run without one.

## Sync

| Command | Effect |
|---|---|
| `python -m parking status` | Show published batches and what is stored locally |
| `python -m parking sync --batch earliest` | Download or resume the oldest published batch |
| `python -m parking sync --batch <timestamp>` | Download or resume one batch, using a timestamp from `status` |
| `python -m parking sync --all` | Download everything missing or incomplete |
| add `--dry-run` | Show the plan and request count without downloading |
| add `--max-pages N` | Stop after N pages; run again to resume |

`sync` downloads nothing unless you give it `--batch` or `--all`. An interrupted run resumes from the last saved
page. Rows are never deleted.

If the API starts publishing another fiscal year, the sync stops. Check what the dataset now holds before changing
`fiscal_year` in `parking/config.py`.

## Transform

Post-processing that runs after `sync`, on the data already in DuckDB. It never changes `violations_raw`.

| Command | Effect |
|---|---|
| `python -m parking transform` | Add locations to new or changed rows, then print the summary |
| add `--full` | Redo every row |
| add `--refresh-reference` | Download the NYC street and address data again (this also redoes every row) |
| add `--report-only` | Print the summary without processing |

After each new batch, run `sync` and then `transform`. The first run downloads two NYC Open Data reference
tables, [Centerline](https://data.cityofnewyork.us/d/inkn-q76z) and
[AddressPoint](https://data.cityofnewyork.us/d/uf93-f8nk), into the same file. Later runs need no network.

### Location columns

Results are in `violation_location`. The view `violations_located` joins them to the raw columns.

| `location_precision` | Meaning | Coordinates |
|---|---|---|
| `address` | Official address point for the house number on that street (exact) | the address point |
| `cross_street_offset` | Ticket records feet and direction from a cross street | measured along the centerline |
| `interpolated` | No address point; estimated from the street's house number range | on the centerline |
| `intersection` | Two streets named, no distance | the corner |
| `block` | Cross streets known, house number missing or contradictory | middle of the block |
| `street` | Only the street is known | none |
| `unresolved` | No street identified, for example a parking lot | none |

`location` is the standardised text, `location_method` says how the row was matched (`address_point_in_block`
means the cross street codes agree with the address; `name+` means the street was found by name), and
`side_of_street` is a compass letter where it can be told. `b5sc` and `cross_b5sc_*` are NYC street IDs.

Things to know:

- Street codes 2 and 3 are treated as the cross streets, and `40404` as missing. Both were inferred from the data.
- Coordinates other than `address` lie on the street centerline, not at the curb.
- The reference data is NYC's current version, not a copy from the day the ticket was written.
- Raise `VERSION` in `parking/transform/resolver.py` after changing matching rules, so stored rows are redone.

## Map

```sh
.venv/bin/python -m parking transform   # once, so tickets have coordinates
.venv/bin/python -m parking serve       # opens http://127.0.0.1:8765
```

Pick a day, a precinct, a time range and an issuer, and the page replays that issuer's tickets across a zoomable map:
a dot per ticket, joined by a dashed trail, with a clock and a scrubber. Each dot has a pulsing ring (the newest is
larger and pulses faster) and is coloured by violation code from a pool of high-visibility colours (`PALETTE` in
`parking/ui/static/app.js`); the default codes get the first colours so they look the same every time. Hover a dot for
its violation code, address and precision. Solid dots are exact address matches, fainter dots are estimates, hollow
dots are an intersection or block middle. With the system's "reduce motion" setting on, the rings stop pulsing.

- Only the violation codes in `Settings.default_violation_codes` (14, 15, 20, 21; `parking/config.py`) are shown unless
  you tick "Include all violation codes".
- The precinct and time range filter the issuer's tickets. Tick "Include this issuer's tickets in other precincts" to
  see their whole day: about half of issuer-days span more than one precinct.
- An issuer is an agency plus an issuer code, because codes repeat across agencies. Camera tickets and tickets with
  issuer code 0 (shared by many people, for example sanitation) are not listed.
- The page lists days with at least `min_day_tickets` located tickets, so stray dates in the data are hidden.
  Times only have minute resolution; tickets in the same minute are ordered by summons number.
- The page says how many of the issuer's tickets could not be placed (no usable address) or had no usable time.
- The server listens on localhost only and sends no plate or vehicle fields. Each request opens the database
  read-only, so stop the server (Ctrl+C) before `sync` or `transform`, or expect a "database busy" message.
- Map tiles come from OpenStreetMap by default (`Settings.map_tile_url`); the browser requests tiles from there, and
  ticket data never leaves your machine. Their policy is for light use; change the setting to use another provider.

## Explore

```sh
duckdb -ui data/parking.duckdb
```

This opens a browser interface at http://localhost:4213. The interface itself loads from the internet; queries run
on this machine. Leave the terminal open while you use it, and type `.quit` when finished. **Quit before syncing**,
because only one program can write to the file.

Tables:

- `violations_raw`: one row per summons. `summons_number` is the key and every API value is stored as text.
  `src_updated_at` is the load batch.
- `sync_ledger`: progress of each batch you have requested.
- `violation_location` and the view `violations_located`: see Transform above.
- `ref_centerline`, `ref_address_point`, `ref_snapshot`: NYC reference data used by the transform.

## Layout

```
parking/source.py              API requests, page validation, retries
parking/engine.py              what to download, cursors, verification
parking/sinks/base.py          the interface a database must implement
parking/sinks/duckdb_sink.py   DuckDB implementation
parking/schema.py              column list
parking/transform/__init__.py  runs the post-processing steps
parking/transform/location.py  reads raw rows, writes violation_location, prints the summary
parking/transform/resolver.py  matching rules, from most to least precise
parking/transform/text.py      cleans county, house number and street text
parking/transform/streetmap.py blocks, corners and distances on the street network
parking/transform/reference.py downloads and loads NYC reference data
parking/ui/queries.py          the map's read-only queries (days, precincts, issuers, one issuer's tickets)
parking/ui/server.py           local web server: JSON endpoints and the static page
parking/ui/static/             the page (Leaflet is vendored in vendor/, version 1.9.4, BSD-2-Clause)
```

To add another database, write a sink in `parking/sinks/`, add it to the `make_sink` fixture in
`tests/test_sinks.py`, and add a choice in `parking/__main__.py`.

## Tests

```sh
.venv/bin/python -m pytest
```
