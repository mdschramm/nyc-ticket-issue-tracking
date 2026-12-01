"""A made-up street grid: MAIN ST runs east from 1 AVE through 2, 3, 4 and 5 AVE, 100 m apart.

Odd house numbers are on the north (left) side. Block n holds numbers n00 to n99, from 100.
"""

from parking.transform.resolver import INPUT_FIELDS
from parking.transform.streetmap import StreetMap, to_lonlat

MAIN = "100100"
QUEENS = "400100"
AVENUES = {"100200": "1 AVE", "100300": "2 AVE", "100400": "3 AVE", "100500": "4 AVE", "100600": "5 AVE"}


def lonlat_wkt(*points) -> str:
    pairs = ", ".join("{:.7f} {:.7f}".format(*to_lonlat(p)) for p in points)
    return f"MULTILINESTRING (({pairs}))"


def centerline_rows() -> list[list[str | None]]:
    """Rows in the column order of reference.CENTERLINE."""
    rows = []

    def add(code, name, line, left=(None, None), right=(None, None)):
        rows.append([str(len(rows) + 1), code, name, name, *left, *right, lonlat_wkt(*line)])

    for block in range(4):
        low = 100 * (block + 1)
        add(MAIN, "MAIN ST", [(block * 100, 0), (block * 100 + 100, 0)],
            (str(low + 1), str(low + 99)), (str(low), str(low + 98)))  # fmt: skip
    for index, (code, name) in enumerate(AVENUES.items()):
        add(code, name, [(index * 100, -80), (index * 100, 0)])
        add(code, name, [(index * 100, 0), (index * 100, 80)])
    add(QUEENS, "QUEENS ROW", [(0, 5000), (200, 5000)], ("37-01", "37-99"), ("37-00", "37-98"))
    return rows


def address_rows() -> list[list[str | None]]:
    """Rows in the column order of reference.ADDRESS_POINTS."""

    def row(index, code, house, name, point):
        longitude, latitude = to_lonlat(point)
        return [str(index), code + "01", None, house, None, name, f"POINT ({longitude:.7f} {latitude:.7f})"]

    return [row(1, MAIN, "103", "MAIN ST", (3, 10)), row(2, QUEENS, "37-15", "QUEENS ROW", (30, 5010))]


def build_streets() -> StreetMap:
    from parking.transform.streetmap import parse_wkt

    streets = StreetMap()
    for _, code, name, _, l_low, l_high, r_low, r_high, geometry in centerline_rows():
        streets.add_name(code, name)
        streets.add_segment(code, parse_wkt(geometry), (l_low, l_high), (r_low, r_high))
    for _, b7sc, _, house, _, _, geometry in address_rows():
        streets.add_address(b7sc[:6], house, parse_wkt(geometry)[0])
    return streets


def ticket(**values) -> dict[str, str | None]:
    row: dict[str, str | None] = {field: None for field in INPUT_FIELDS}
    row.update(violation_county="NY", street_code1="100", street_name="MAIN ST")
    row.update(values)
    return row
