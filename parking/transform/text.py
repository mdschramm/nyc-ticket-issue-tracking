"""Clean the free-text location fields. Pure functions: no database, no network."""

import re
from dataclasses import dataclass

# NYC borough codes: 1 Manhattan, 2 Bronx, 3 Brooklyn, 4 Queens, 5 Staten Island.
_COUNTIES = {
    "NY": 1, "MN": 1,
    "BX": 2, "BRONX": 2,
    "K": 3, "BK": 3, "KINGS": 3,
    "Q": 4, "QN": 4, "QNS": 4, "QUEENS": 4,
    "R": 5, "ST": 5, "RICH": 5, "RICHMOND": 5,
}  # fmt: skip
_PRECINCTS = ((1, 34, 1), (40, 52, 2), (60, 94, 3), (100, 116, 4), (120, 123, 5))

# Values of street_code1-3 that do not identify a street. 40404 is undocumented; it appears where
# the address was evidently not matched.
_MISSING_CODES = {"", "0", "40404"}


def borough(county: str | None, precinct: str | None) -> int | None:
    found = _COUNTIES.get((county or "").strip().upper())
    if found:
        return found
    number = int(precinct) if precinct and precinct.strip().isdigit() else 0
    return next((boro for low, high, boro in _PRECINCTS if low <= number <= high), None)


def b5sc(boro: int, street_code: str | None) -> str | None:
    """Borough digit plus zero-padded street code: the street ID used in NYC reference data."""
    code = (street_code or "").strip()
    if code in _MISSING_CODES or not code.isdigit() or len(code) > 5:
        return None
    return f"{boro}{code.zfill(5)}"


@dataclass(frozen=True)
class HouseNumber:
    major: int
    minor: int | None = None  # the part after the hyphen, as in Queens "37-15"
    suffix: str = ""

    @property
    def number(self) -> int:
        """A sortable integer. Its odd/even parity is that of the last part."""
        return self.major if self.minor is None else self.major * 1000 + self.minor

    @property
    def label(self) -> str:
        base = str(self.major) if self.minor is None else f"{self.major}-{self.minor:02d}"
        return base + self.suffix


_HOUSE = re.compile(r"(\d{1,6})(?:(?:\s*-+\s*|\s+)(\d{1,4}))?\s*(1/2|[A-Z]{1,2})?")


def house_number(value: str | None) -> HouseNumber | None:
    match = _HOUSE.fullmatch((value or "").strip().upper())
    if not match or int(match[1]) == 0:
        return None
    return HouseNumber(int(match[1]), None if match[2] is None else int(match[2]), match[3] or "")


_WORDS = {
    "STREET": "ST", "STR": "ST", "AVENUE": "AVE", "AV": "AVE", "BOULEVARD": "BLVD", "BOULVARD": "BLVD",
    "ROAD": "RD", "PLACE": "PL", "DRIVE": "DR", "PARKWAY": "PKWY", "PKY": "PKWY", "PKW": "PKWY",
    "HIGHWAY": "HWY", "LANE": "LN", "COURT": "CT", "TERRACE": "TER", "TERR": "TER", "EXPRESSWAY": "EXPY",
    "EXPWY": "EXPY", "TURNPIKE": "TPKE", "SQUARE": "SQ", "WEST": "W", "EAST": "E", "NORTH": "N",
    "SOUTH": "S", "BEACH": "B", "SAINT": "ST", "FIRST": "1", "SECOND": "2", "THIRD": "3", "FOURTH": "4",
    "FIFTH": "5", "SIXTH": "6", "SEVENTH": "7", "EIGHTH": "8", "NINTH": "9", "TENTH": "10",
    "ELEVENTH": "11", "TWELFTH": "12", "BRIDGE": "BRG", "BRDG": "BRG", "THRUWAY": "THWY",
    "THRWY": "THWY", "CONCOURSE": "CONC", "BCH": "B", "BLV": "BLVD", "GUNHILL": "GUN HILL",
}  # fmt: skip


def street_name(value: str | None) -> str:
    """One spelling for comparison: 'West 90th Street' and 'W  90 ST' both become 'W 90 ST'."""
    text = re.sub(r"['`]", "", (value or "").upper()).replace(".", " ").replace(",", " ")
    text = re.sub(r"(\d+)(?:ST|ND|RD|TH)\b", r"\1", text)
    return " ".join(_WORDS.get(word, word) for word in text.split())


@dataclass(frozen=True)
class Description:
    """A location written as text rather than as a house number."""

    on: str
    cross: str
    side: str | None = None  # N, S, E or W side of the street
    feet: int | None = None  # distance from the cross street
    direction: str | None = None  # which way from the cross street
    cross_truncated: bool = False
    # The other possible reading when the text was split between fields and a space may have been lost.
    cross_alternative: str | None = None


FIELD_WIDTH = 20  # street_name and intersecting_street are cut off at this many characters
_OFFSET = r"(?:(\d+)\s*(?:FT|F|')?\s*)?([NSEW])\s*/\s*(?:OF|O)\b\s*"
_SIDE_PREFIX = re.compile(r"^([NSEW])\s*/\s*S\b(?:\s*OF\b)?\s*")


def describe(house: str | None, street: str | None, cross: str | None) -> Description | None:
    """Parse the text formats that name a cross street. Returns None if there is no cross street.

    Handled:
      house 'N', street 'Queens Blvd', cross '45ft E/of 71st Rd'     (side, distance, direction)
      street 'N/S 212 ST', cross 'W/O 10TH AVE'
      street 'WB E 149TH ST @ BERG', cross 'EN AVE'                  (one string split in two)
      street 'N/S of DELANCEY ST S', cross 'OUTH 100' E/O RIDGE'     (one string split in two)
      street '94TH STREET', cross 'NORTHERN BLVD'
    """
    street = (street or "").upper()
    cross = (cross or "").upper()
    letter = (house or "").strip().upper()
    side = letter if letter in ("N", "S", "E", "W") else None

    # Some systems write one long description across the two fields.
    joined = street + (" " if len(street) < FIELD_WIDTH else "") + cross
    truncated = len(cross) >= FIELD_WIDTH - 1
    feet = direction = None

    alternative = None
    if "@" in joined:
        left, _, right = joined.partition("@")
        left = re.sub(r"^\s*[NSEW]B\b\s*", "", left)
        left = re.sub(r"\([NSEW]/B\)", "", left)
        on, other = left, right
        if "@" in street and cross and len(street) >= FIELD_WIDTH:
            # "@ SANFORD" + "AVE" lost a space, while "@ BERG" + "EN AVE" did not.
            alternative = f"{street} {cross}".partition("@")[2].strip()
    else:
        offset = re.match(r"\s*" + _OFFSET + r"(.*)", cross)
        if offset:
            on, other = street, offset[3]
            feet, direction = offset[1], offset[2]
        else:
            split = re.match(r"(.*?)\s+" + _OFFSET + r"(.*)", joined)
            if split:
                on, other = split[1], split[4]
                feet, direction = split[2], split[3]
            else:
                on, other = street, re.sub(r"^\s*(?:C/O|CO|OPP)\b\s*", "", cross)

    prefix = _SIDE_PREFIX.match(on.strip())
    if prefix:
        side = side or prefix[1]
        on = on.strip()[prefix.end() :]
    on = re.sub(r"^\s*(?:[NSEW]/[NSEW]\s+)?C/O\b\s*", "", on).strip()
    other = other.strip()
    if not on or not other:
        return None
    return Description(on, other, side, None if feet is None else int(feet), direction, truncated, alternative)
