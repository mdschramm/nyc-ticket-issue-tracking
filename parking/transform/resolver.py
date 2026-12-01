"""Turn one ticket's location fields into a standardised location. No database, no network.

Methods are tried from most to least precise; `precision` records which one succeeded.
"""

from dataclasses import dataclass

from . import text
from .streetmap import FEET, Block, Point, Segment, StreetMap, along, centre, distance_to_line, spread, to_lonlat
from .text import Description, HouseNumber

# Bump when a change here, in text.py or in streetmap.py can alter results: stored rows are then redone.
VERSION = 1

# Most precise first.
ADDRESS = "address"  # official address point for this house number on this street
OFFSET = "cross_street_offset"  # recorded distance and direction from a cross street
INTERPOLATED = "interpolated"  # estimated from the street's house number range
INTERSECTION = "intersection"  # corner of two streets
BLOCK = "block"  # middle of the block between two cross streets
STREET = "street"  # street known, position unknown (no coordinates)
UNRESOLVED = "unresolved"
PRECISIONS = (ADDRESS, OFFSET, INTERPOLATED, INTERSECTION, BLOCK, STREET, UNRESOLVED)

_SAME_PLACE_METRES = 120.0  # candidate points closer than this are treated as one place
_ADDRESS_NEAR_BLOCK_METRES = 120.0
_MAX_OFFSET_FEET = 3000

INPUT_FIELDS = (
    "violation_county",
    "violation_precinct",
    "street_code1",
    "street_code2",
    "street_code3",
    "house_number",
    "street_name",
    "intersecting_street",
    "violation_in_front_of_or_opposite",
)


@dataclass(frozen=True)
class Location:
    precision: str
    method: str
    borough: int | None = None
    b5sc: str | None = None
    cross_b5sc_1: str | None = None
    cross_b5sc_2: str | None = None
    house_number: str | None = None
    side_of_street: str | None = None
    offset_feet: int | None = None
    offset_direction: str | None = None
    latitude: float | None = None
    longitude: float | None = None


class Resolver:
    def __init__(self, streets: StreetMap):
        self.map = streets

    def resolve(self, row: dict[str, str | None]) -> Location:
        boro = text.borough(row.get("violation_county"), row.get("violation_precinct"))
        if boro is None:
            return Location(UNRESOLVED, "no_borough")

        raw_house, raw_street = row.get("house_number"), row.get("street_name")
        described = text.describe(raw_house, raw_street, row.get("intersecting_street"))
        house = text.house_number(raw_house)

        codes = [text.b5sc(boro, row.get(f"street_code{i}")) for i in (1, 2, 3)]
        on, named = codes[0], False
        name = described.on if described else raw_street
        if on and self.map.has_street(on) and "40404" in (row.get("street_code2"), row.get("street_code3")):
            # The match behind these codes failed, so a street name that clearly disagrees wins.
            other = self._street_by_name(boro, name, house, described)
            if other and on not in self.map.streets_named(boro, name or ""):
                on, named = other, True
        if on is None or not self.map.has_street(on):
            on = self._street_by_name(boro, name, house, described)
            named = on is not None
        if on is None:
            return Location(UNRESOLVED, "street_not_found", boro, house_number=house.label if house else None)

        cross = [c for c in codes[1:] if c and c != on and self.map.has_street(c)]
        block = self.map.block(on, cross[0], cross[1]) if len(cross) == 2 else None
        found = dict(
            borough=boro,
            b5sc=on,
            cross_b5sc_1=cross[0] if cross else None,
            cross_b5sc_2=cross[1] if len(cross) > 1 else None,
            house_number=house.label if house else None,
        )
        prefix = "name+" if named else ""
        opposite = (row.get("violation_in_front_of_or_opposite") or "").strip().upper() == "O"

        def at(precision: str, method: str, point: Point | None, **extra) -> Location:
            values = {**found, **extra}
            if point is not None:
                longitude, latitude = to_lonlat(point)
                values.update(latitude=round(latitude, 6), longitude=round(longitude, 6))
            return Location(precision, prefix + method, **values)

        if house:
            for candidate, queens in self._house_readings(boro, house):
                tag = "queens_hyphen_added+" if queens else ""
                points = self._address(on, candidate, block)
                if points:
                    return at(
                        ADDRESS,
                        tag + ("address_point_in_block" if block else "address_point"),
                        centre(points),
                        house_number=candidate.label,
                        side_of_street=self._side(on, candidate, block, opposite),
                    )
            for candidate, queens in self._house_readings(boro, house):
                tag = "queens_hyphen_added+" if queens else ""
                estimate = self._interpolate(on, candidate, block)
                if estimate:
                    return at(
                        INTERPOLATED,
                        tag + "house_range",
                        estimate,
                        house_number=candidate.label,
                        side_of_street=self._side(on, candidate, block, opposite),
                    )

        if described:
            located = self._from_description(on, cross, described)
            if located:
                precision, method, point, other, side = located
                extra = {"cross_b5sc_1": other, "cross_b5sc_2": None, "side_of_street": side}
                if precision == OFFSET:
                    extra.update(offset_feet=described.feet, offset_direction=described.direction)
                return at(precision, method, point, **extra)

        if block:
            # A house number that matched nothing is not trusted, including for the side of street.
            return at(BLOCK, "block_from_codes", block.midpoint)

        if len(cross) >= 1 and not house:
            for other in cross:
                corner = self._corner(on, other)
                if corner:
                    return at(INTERSECTION, "intersection_from_codes", corner, cross_b5sc_1=other, cross_b5sc_2=None)

        return at(STREET, "street_only", None)

    # ------------------------------------------------------------------------

    def _street_by_name(
        self, boro: int, name: str | None, house: HouseNumber | None, described: Description | None = None
    ) -> str | None:
        """The one street with this name; the house number or cross street chooses between namesakes."""
        name = name or ""
        matches = {c for c in self.map.streets_named(boro, name) if self.map.has_street(c)}
        if not matches and len(name) >= text.FIELD_WIDTH - 1:
            matches = {c for c in self.map.streets_starting(boro, name) if self.map.has_street(c)}
        if len(matches) > 1 and house:
            matches = {c for c in matches if self.map.address_points(c, house)}
        if len(matches) > 1 and described:
            matches = {c for c in matches if self._cross_by_name(c, described)}
        return next(iter(matches)) if len(matches) == 1 else None

    @staticmethod
    def _house_readings(boro: int, house: HouseNumber):
        """The number as written, then for Queens '9709' also '97-09'."""
        yield house, False
        if boro == 4 and house.minor is None and house.major >= 100:
            yield HouseNumber(house.major // 100, house.major % 100, house.suffix), True

    def _address(self, on: str, house: HouseNumber, block: Block | None) -> list[Point]:
        points = self.map.address_points(on, house)
        if block:
            # An address away from the block named by the codes is contradictory, so it is rejected.
            points = [p for p in points if distance_to_line(p, block.line) <= _ADDRESS_NEAR_BLOCK_METRES]
        if points and spread(points) > _SAME_PLACE_METRES:
            return []  # the same number exists in separate places
        return points

    def _matching_segments(self, on: str, house: HouseNumber, block: Block | None) -> list[Segment]:
        pool = block.segments if block else self.map.segments.get(on, [])
        return [s for s in pool if s.side_range(house.number)]

    def _interpolate(self, on: str, house: HouseNumber, block: Block | None) -> Point | None:
        points = []
        for segment in self._matching_segments(on, house, block):
            low, high = getattr(segment, segment.side_range(house.number))
            fraction = 0.5 if high == low else (house.number - low) / (high - low)
            points.append(along(segment.line, fraction * segment.metres))
        if not points or spread(points) > _SAME_PLACE_METRES:
            return None
        return centre(points)

    def _side(self, on: str, house: HouseNumber, block: Block | None, opposite: bool) -> str | None:
        sides = {
            self.map.compass_side(s, s.side_range(house.number))
            for s in self._matching_segments(on, house, block)
        }
        if len(sides) != 1:
            return None
        side = sides.pop()
        return {"N": "S", "S": "N", "E": "W", "W": "E"}[side] if opposite else side

    def _corner(self, on: str, other: str) -> Point | None:
        points = [self.map.node_point(n) for n in self.map.corners(on, other)]
        if not points or spread(points) > _SAME_PLACE_METRES:
            return None
        return centre(points)

    def _cross_by_name(self, on: str, described: Description) -> list[str]:
        """Streets meeting `on` whose name matches the (possibly cut off) cross street text."""
        found = self._match_crossing(on, described.cross, described)
        if not found and described.cross_alternative:
            found = self._match_crossing(on, described.cross_alternative, described)
        return found

    def _match_crossing(self, on: str, written: str, described: Description) -> list[str]:
        wanted = text.street_name(written)
        if described.cross_truncated:
            wanted = _drop_partial_ordinal(wanted)
        if not wanted:
            return []
        candidates = sorted(self.map.crossing_streets(on))
        names = {c: self.map.names.get(c, set()) for c in candidates}
        exact = [c for c in candidates if wanted in names[c]]
        if exact:
            return exact
        prefixed = [c for c in candidates if any(n.startswith(wanted) for n in names[c])]
        if prefixed or not described.cross_truncated:
            return prefixed
        head = wanted.rpartition(" ")[0]  # the last word may be an unrecognisable fragment
        if len(head) < 4:
            return []
        return [c for c in candidates if any(n.startswith(head + " ") for n in names[c])]

    def _from_description(self, on: str, cross: list[str], described: Description):
        """(precision, method, point, cross street, side) from a written cross street, or None."""
        matches = self._cross_by_name(on, described)
        method = "cross_name"
        if not matches:
            matches = [c for c in cross if self.map.corners(on, c)][:1]
            method = "cross_code"
        corners = [n for m in matches for n in self.map.corners(on, m)]
        if not corners:
            return None
        points = [self.map.node_point(n) for n in corners]
        if spread(points) > _SAME_PLACE_METRES:
            return None  # ambiguous: several different corners fit
        if described.feet is not None and described.direction and described.feet <= _MAX_OFFSET_FEET:
            walked = self.map.walk(on, corners, described.direction, described.feet * FEET)
            if walked:
                return OFFSET, f"offset_from_{method}", walked[0], matches[0], described.side
        return INTERSECTION, f"intersection_from_{method}", centre(points), matches[0], described.side


def _drop_partial_ordinal(name: str) -> str:
    """'B 121S' (cut off from 'B 121ST') becomes 'B 121'."""
    if len(name) > 1 and name[-1] in "SNRT" and name[-2].isdigit():
        return name[:-1]
    return name
