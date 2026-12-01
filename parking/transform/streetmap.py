"""NYC streets and addresses held in memory, with the geometry questions asked of them.

Positions are (x, y) in metres on a flat local grid, which is accurate enough at city scale.
"""

import heapq
import math
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from .text import HouseNumber, house_number, street_name

Point = tuple[float, float]

_LON0, _LAT0 = -74.0, 40.7
_M_PER_LON, _M_PER_LAT = 84_400.0, 111_050.0
_COMPASS = {"N": (0.0, 1.0), "S": (0.0, -1.0), "E": (1.0, 0.0), "W": (-1.0, 0.0)}
_SNAP_METRES = 1.5  # segment ends closer than this are the same corner
MAX_BLOCK_METRES = 1500.0
FEET = 0.3048


def to_xy(lon: float, lat: float) -> Point:
    return ((lon - _LON0) * _M_PER_LON, (lat - _LAT0) * _M_PER_LAT)


def to_lonlat(point: Point) -> tuple[float, float]:
    return (point[0] / _M_PER_LON + _LON0, point[1] / _M_PER_LAT + _LAT0)


def distance(a: Point, b: Point) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def length(line: list[Point]) -> float:
    return sum(distance(a, b) for a, b in zip(line, line[1:]))


def along(line: list[Point], metres: float) -> Point:
    """The point this far from the start of the line, held to its two ends."""
    for a, b in zip(line, line[1:]):
        step = distance(a, b)
        if metres <= step and step > 0:
            t = max(metres, 0.0) / step
            return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
        metres -= step
    return line[-1]


def distance_to_line(point: Point, line: list[Point]) -> float:
    best = distance(point, line[0])
    for a, b in zip(line, line[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        squared = dx * dx + dy * dy
        t = 0.0 if squared == 0 else max(0.0, min(1.0, ((point[0] - a[0]) * dx + (point[1] - a[1]) * dy) / squared))
        best = min(best, distance(point, (a[0] + t * dx, a[1] + t * dy)))
    return best


def centre(points: list[Point]) -> Point:
    return (sum(p[0] for p in points) / len(points), sum(p[1] for p in points) / len(points))


def spread(points: list[Point]) -> float:
    middle = centre(points)
    return max(distance(middle, p) for p in points)


def parse_wkt(text: str) -> list[Point]:
    """Points of a WKT LINESTRING, MULTILINESTRING or POINT, in order."""
    pairs = re.findall(r"(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)", text or "")
    return [to_xy(float(lon), float(lat)) for lon, lat in pairs]


@dataclass(frozen=True)
class Segment:
    b5sc: str
    line: list[Point]
    start: int  # node ids
    end: int
    metres: float
    # (low, high) house numbers on the left and right when walking from start to end
    left: tuple[int, int] | None
    right: tuple[int, int] | None

    def side_range(self, number: int) -> str | None:
        """'left' or 'right' if this house number belongs to that side."""
        for side, found in (("left", self.left), ("right", self.right)):
            if found and found[0] <= number <= found[1] and number % 2 in (found[0] % 2, found[1] % 2):
                return side
        return None


@dataclass(frozen=True)
class Block:
    segments: tuple[Segment, ...]
    line: list[Point]  # from the first cross street to the second

    @property
    def midpoint(self) -> Point:
        return along(self.line, length(self.line) / 2)


class StreetMap:
    def __init__(self) -> None:
        self.segments: dict[str, list[Segment]] = defaultdict(list)
        self._node_points: list[Point] = []
        self._node_grid: dict[tuple[int, int], list[int]] = defaultdict(list)
        self._node_streets: list[set[str]] = []
        self._links: dict[str, dict[int, list[Segment]]] = defaultdict(lambda: defaultdict(list))
        self._addresses: dict[tuple[str, int], list[tuple[str, Point]]] = defaultdict(list)
        self.names: dict[str, set[str]] = defaultdict(set)  # b5sc -> normalised names
        self._labels: dict[str, str] = {}  # b5sc -> one display name
        self._by_name: dict[tuple[int, str], set[str]] = defaultdict(set)
        self._blocks: dict[tuple[str, str, str], Block | None] = {}
        self._prefixes: dict[tuple[int, str], set[str]] = {}

    # Building ---------------------------------------------------------------

    def _node(self, point: Point) -> int:
        cell = (int(point[0] // _SNAP_METRES), int(point[1] // _SNAP_METRES))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for node in self._node_grid.get((cell[0] + dx, cell[1] + dy), ()):
                    if distance(point, self._node_points[node]) <= _SNAP_METRES:
                        return node
        node = len(self._node_points)
        self._node_points.append(point)
        self._node_streets.append(set())
        self._node_grid[cell].append(node)
        return node

    def label(self, code: str | None) -> str | None:
        return self._labels.get(code) if code else None

    def add_name(self, code: str, name: str | None) -> None:
        """The first name added for a street becomes its display name."""
        if name and name.strip():
            self._labels.setdefault(code, " ".join(name.split()))
        normalised = street_name(name)
        if normalised:
            self.names[code].add(normalised)
            self._by_name[(int(code[0]), normalised)].add(code)

    def add_segment(
        self,
        code: str,
        line: list[Point],
        left: tuple[str | None, str | None] = (None, None),
        right: tuple[str | None, str | None] = (None, None),
    ) -> None:
        if len(line) < 2:
            return

        def numbers(pair: tuple[str | None, str | None]) -> tuple[int, int] | None:
            low, high = house_number(pair[0]), house_number(pair[1])
            if low is None or high is None:
                return None
            return (min(low.number, high.number), max(low.number, high.number))

        segment = Segment(
            code, line, self._node(line[0]), self._node(line[-1]), length(line), numbers(left), numbers(right)
        )
        self.segments[code].append(segment)
        for node in (segment.start, segment.end):
            self._node_streets[node].add(code)
            self._links[code][node].append(segment)

    def add_address(self, code: str, house: str | None, point: Point) -> None:
        parsed = house_number(house)
        if parsed:
            self._addresses[(code, parsed.number)].append((parsed.suffix, point))

    def add_alias(self, code: str, name: str | None) -> None:
        """A secondary spelling. Ignored if some street in the borough already goes by that name."""
        if self.has_street(code) and not self._by_name.get((int(code[0]), street_name(name))):
            self.add_name(code, name)

    # Questions --------------------------------------------------------------

    def has_street(self, code: str) -> bool:
        return code in self.segments

    def streets_named(self, boro: int, name: str) -> set[str]:
        return set(self._by_name.get((boro, street_name(name)), ()))

    def streets_starting(self, boro: int, prefix: str) -> set[str]:
        """Streets with a name beginning with this text, for names that were cut off."""
        wanted = street_name(prefix)
        if len(wanted) < 8:  # too short to identify a street
            return set()
        key = (boro, wanted)
        if key not in self._prefixes:
            self._prefixes[key] = {
                code
                for (b, name), codes in self._by_name.items()
                if b == boro and name.startswith(wanted)
                for code in codes
            }
        return set(self._prefixes[key])

    def address_points(self, code: str, house: HouseNumber) -> list[Point]:
        found = self._addresses.get((code, house.number), [])
        # Prefer the same suffix ("12A"); otherwise any entry for the number.
        exact = [point for suffix, point in found if suffix == house.suffix]
        return exact or [point for _, point in found]

    def block(self, on: str, first: str, second: str) -> Block | None:
        """The shortest stretch of `on` that runs from cross street `first` to cross street `second`."""
        key = (on, first, second)
        if key not in self._blocks:
            self._blocks[key] = self._find_block(*key)
        return self._blocks[key]

    def _find_block(self, on: str, first: str, second: str) -> Block | None:
        links = self._links.get(on)
        if not links:
            return None
        starts = [n for n in links if first in self._node_streets[n]]
        goals = {n for n in links if second in self._node_streets[n]}
        # (distance, tie-breaker, node, start node, path)
        queue = [(0.0, i, node, node, ()) for i, node in enumerate(starts)]
        heapq.heapify(queue)
        counter = len(queue)
        seen: set[int] = set()
        while queue:
            metres, _, node, origin, path = heapq.heappop(queue)
            if node in seen or metres > MAX_BLOCK_METRES:
                continue
            seen.add(node)
            if path and node in goals and node != origin:
                return self._as_block(origin, path)
            for segment in links[node]:
                counter += 1
                other = segment.end if segment.start == node else segment.start
                heapq.heappush(queue, (metres + segment.metres, counter, other, origin, path + (segment,)))
        return None

    def _as_block(self, origin: int, path: tuple[Segment, ...]) -> Block:
        line: list[Point] = []
        node = origin
        for segment in path:
            forward = segment.start == node
            piece = segment.line if forward else segment.line[::-1]
            line.extend(piece if not line else piece[1:])
            node = segment.end if forward else segment.start
        return Block(path, line)

    def corners(self, on: str, cross: str) -> list[int]:
        return [n for n in self._links.get(on, ()) if cross in self._node_streets[n]]

    def node_point(self, node: int) -> Point:
        return self._node_points[node]

    def crossing_streets(self, on: str) -> set[str]:
        found: set[str] = set()
        for node in self._links.get(on, ()):
            found |= self._node_streets[node]
        found.discard(on)
        return found

    def walk(self, on: str, corners: Iterable[int], direction: str, metres: float) -> tuple[Point, Segment] | None:
        """Travel along `on` from a cross street in a compass direction."""
        aim = _COMPASS[direction]
        # A divided road has several corners; start from the one furthest in the travel direction.
        node = max(corners, key=lambda n: self._node_points[n][0] * aim[0] + self._node_points[n][1] * aim[1])
        heading = aim
        previous: Segment | None = None
        for _ in range(40):
            choices = []
            for segment in self._links[on][node]:
                if segment is previous:
                    continue
                line = segment.line if segment.start == node else segment.line[::-1]
                reach = along(line, min(segment.metres, 30.0))
                dx, dy = reach[0] - line[0][0], reach[1] - line[0][1]
                size = math.hypot(dx, dy) or 1.0
                score = (dx * heading[0] + dy * heading[1]) / size
                choices.append((score, segment, line, (dx / size, dy / size)))
            if not choices:
                return None
            score, segment, line, unit = max(choices, key=lambda c: c[0])
            if score < 0.25:  # nothing leads that way
                return None
            if metres <= segment.metres:
                return along(line, metres), segment
            metres -= segment.metres
            node = segment.end if segment.start == node else segment.start
            heading, previous = unit, segment
        return None

    @staticmethod
    def compass_side(segment: Segment, side: str) -> str:
        """The compass direction ('N', 'S', 'E', 'W') of a segment's left or right side."""
        dx = segment.line[-1][0] - segment.line[0][0]
        dy = segment.line[-1][1] - segment.line[0][1]
        normal = (-dy, dx) if side == "left" else (dy, -dx)
        return max(_COMPASS, key=lambda c: normal[0] * _COMPASS[c][0] + normal[1] * _COMPASS[c][1])
