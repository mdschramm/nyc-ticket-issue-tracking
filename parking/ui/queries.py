"""Read-only queries behind the map: which days, precincts and issuers exist, and one issuer's tickets in order.

Everything comes from violations_raw joined to violation_location. Only the columns the map needs are
selected, so plate and vehicle fields never leave the database. Camera tickets have no issuer and are left out.
"""

import re
from typing import Any

import duckdb

from ..transform.location import CAMERA_CONDITION

# Minutes since midnight from text like '1015A'. 12:xxA is just after midnight, 12:xxP just after noon.
# Anything else (null, '2530A', free text) gives NULL and is counted as an unusable time.
_MINUTE = """
CASE WHEN regexp_matches(r.violation_time, '^(0[0-9]|1[0-2])[0-5][0-9][AP]$')
     THEN ((CAST(substr(r.violation_time, 1, 2) AS INTEGER) % 12) + CASE WHEN right(r.violation_time, 1) = 'P' THEN 12 ELSE 0 END) * 60
          + CAST(substr(r.violation_time, 3, 2) AS INTEGER)
END
"""

# One row per non-camera ticket with what the map needs. Used as a subquery by every query below.
_TICKETS = f"""
SELECT r.summons_number, left(r.issue_date, 10) AS day, r.violation_code, r.violation_description,
       r.violation_precinct AS precinct, r.issuing_agency AS agency, r.issuer_code, r.issuer_command,
       {_MINUTE} AS minute,
       l.latitude, l.longitude, l.location, l.location_precision
FROM violations_raw r
LEFT JOIN violation_location l USING (summons_number)
WHERE NOT ({CAMERA_CONDITION})
  -- Issuer code 0 is shared by many people (for example sanitation tickets), so it names nobody.
  AND coalesce(trim(r.issuer_code, '0'), '') <> ''
  AND r.issue_date IS NOT NULL
"""

_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
LAST_MINUTE = 24 * 60 - 1


class BadRequest(ValueError):
    """The request names something that cannot be queried (a malformed day, an unknown issuer key)."""


def parse_day(day: str | None) -> str:
    if not day or not _DAY.fullmatch(day):
        raise BadRequest("day must look like 2026-06-15")
    return day


def parse_issuer(key: str | None) -> tuple[str, str]:
    """An issuer is identified by agency and code: 'T:355667'. Codes alone repeat across agencies."""
    agency, separator, code = (key or "").partition(":")
    if not separator or not agency or not code:
        raise BadRequest("issuer must look like T:355667")
    return agency, code


def parse_minute(text: str | None, default: int) -> int:
    """'HH:MM' from the page, as minutes since midnight."""
    if text in (None, ""):
        return default
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", text)
    if not match:
        raise BadRequest("times must look like 08:30")
    return int(match[1]) * 60 + int(match[2])


def _in_codes(codes: list[str] | None, params: list[Any]) -> str:
    """A filter on violation code. None means every code."""
    if codes is None:
        return "TRUE"
    params.append(list(codes))
    return "list_contains(?, t.violation_code)"


def days(con: duckdb.DuckDBPyConnection, min_tickets: int) -> list[dict]:
    """Days with enough tickets on the map to be worth showing. Stray or mistyped dates fall below the limit."""
    rows = con.execute(
        f"""
        SELECT t.day, count(*) FROM ({_TICKETS}) t
        WHERE t.latitude IS NOT NULL AND t.minute IS NOT NULL
        GROUP BY 1 HAVING count(*) >= ? ORDER BY 1
        """,
        [min_tickets],
    ).fetchall()
    return [{"day": day, "tickets": count} for day, count in rows]


def precincts(con: duckdb.DuckDBPyConnection, day: str, codes: list[str] | None) -> list[dict]:
    params: list[Any] = [parse_day(day)]
    wanted = _in_codes(codes, params)
    rows = con.execute(
        f"""
        SELECT t.precinct, count(*) FROM ({_TICKETS}) t
        WHERE t.day = ? AND {wanted} AND t.latitude IS NOT NULL AND t.minute IS NOT NULL
          AND coalesce(trim(t.precinct, '0'), '') <> ''
        GROUP BY 1 ORDER BY try_cast(t.precinct AS INTEGER), 1
        """,
        params,
    ).fetchall()
    return [{"precinct": precinct, "tickets": count} for precinct, count in rows]


def issuers(
    con: duckdb.DuckDBPyConnection,
    day: str,
    precinct: str | None,
    start: int,
    end: int,
    codes: list[str] | None,
) -> list[dict]:
    """Issuers with at least one placed ticket in the selection, busiest first."""
    params: list[Any] = [parse_day(day), start, end]
    wanted = _in_codes(codes, params)
    where_precinct = ""
    if precinct:
        where_precinct = "AND t.precinct = ?"
        params.append(precinct)
    rows = con.execute(
        f"""
        SELECT t.agency, t.issuer_code, any_value(t.issuer_command), count(*) AS n
        FROM ({_TICKETS}) t
        WHERE t.day = ? AND t.minute BETWEEN ? AND ? AND {wanted} {where_precinct}
          AND t.latitude IS NOT NULL
        GROUP BY 1, 2 ORDER BY n DESC, 1, 2
        """,
        params,
    ).fetchall()
    return [
        {"issuer": f"{agency}:{code}", "agency": agency, "code": code, "command": command, "tickets": count}
        for agency, code, command, count in rows
    ]


def tickets(
    con: duckdb.DuckDBPyConnection,
    day: str,
    issuer: str,
    precinct: str | None,
    start: int,
    end: int,
    codes: list[str] | None,
    other_precincts: bool,
) -> dict:
    """One issuer's tickets on a day in time order, plus how many could not be shown."""
    agency, code = parse_issuer(issuer)
    params: list[Any] = [parse_day(day), agency, code]
    wanted = _in_codes(codes, params)
    where_precinct = ""
    if precinct and not other_precincts:
        where_precinct = "AND t.precinct = ?"
        params.append(precinct)
    rows = con.execute(
        f"""
        SELECT t.summons_number, t.minute, t.latitude, t.longitude, t.violation_code, t.violation_description,
               t.precinct, t.location, t.location_precision
        FROM ({_TICKETS}) t
        WHERE t.day = ? AND t.agency = ? AND t.issuer_code = ? AND {wanted} {where_precinct}
        ORDER BY t.minute NULLS LAST, t.summons_number
        """,
        params,
    ).fetchall()

    result = []
    unplaced = bad_time = 0
    for summons, minute, lat, lon, violation_code, description, ticket_precinct, location, precision in rows:
        if minute is None:
            bad_time += 1  # cannot be put on a clock
        elif not start <= minute <= end:
            continue
        elif lat is None:
            unplaced += 1
        else:
            result.append(
                {
                    "summons": summons,
                    "minute": minute,
                    "lat": lat,
                    "lon": lon,
                    "code": violation_code,
                    "description": description,
                    "precinct": ticket_precinct,
                    "location": location,
                    "precision": precision,
                }
            )
    return {"tickets": result, "unplaced": unplaced, "bad_time": bad_time}
