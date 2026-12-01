"""Location parsing and resolution on a small made-up Manhattan grid."""

import pytest
from grid import MAIN, QUEENS, build_streets, ticket

from parking.transform import resolver, text
from parking.transform.resolver import Resolver


@pytest.fixture(scope="module")
def finder():
    return Resolver(build_streets())


@pytest.mark.parametrize(
    "county, precinct, expected",
    [("NY", "0", 1), ("Bronx", "0", 2), ("K", None, 3), ("Qns", "0", 4), ("Rich", "0", 5), (None, "24", 1),
     (None, "114", 4), (None, "0", None), (None, None, None)],
)  # fmt: skip
def test_borough(county, precinct, expected):
    assert text.borough(county, precinct) == expected


def test_street_codes_become_padded_ids():
    assert text.b5sc(1, "35570") == "135570"
    assert text.b5sc(4, "171") == "400171"
    for missing in ("0", "40404", None, ""):
        assert text.b5sc(1, missing) is None


@pytest.mark.parametrize(
    "written, label",
    [("203", "203"), ("37-15", "37-15"), ("71--11", "71-11"), ("104 24", "104-24"), ("12 A", "12A"),
     ("32-25 1/2", "32-251/2"), ("37-05", "37-05")],
)  # fmt: skip
def test_house_numbers(written, label):
    assert text.house_number(written).label == label


@pytest.mark.parametrize("written", [None, "", "N", "ONE", "0", "FMCP"])
def test_unusable_house_numbers(written):
    assert text.house_number(written) is None


def test_street_names_are_comparable():
    assert text.street_name("West 90th Street") == text.street_name("W  90 ST") == "W 90 ST"
    assert text.street_name("N.CONDUIT AVE") == "N CONDUIT AVE"


@pytest.mark.parametrize(
    "house, street, cross, on, other, side, feet, direction",
    [
        ("N", "Queens Blvd", "45ft E/of 71st Rd", "QUEENS BLVD", "71ST RD", "N", 45, "E"),
        (None, "N/S 212 ST", "W/O 10TH AVE", "212 ST", "10TH AVE", "N", None, "W"),
        (None, "WB E 149TH ST @ BERG", "EN AVE", "E 149TH ST", "BERGEN AVE", None, None, None),
        (None, "SB FRANCIS LEWIS BLV", "D @ STATION RD", "FRANCIS LEWIS BLVD", "STATION RD", None, None, None),
        (None, "N/S of DELANCEY ST S", "OUTH 100' E/O RIDGE", "DELANCEY ST SOUTH", "RIDGE", "N", 100, "E"),
        (None, "C/O GERARD AVE", "E 153RD ST", "GERARD AVE", "E 153RD ST", None, None, None),
    ],
)
def test_describe(house, street, cross, on, other, side, feet, direction):
    found = text.describe(house, street, cross)
    assert (found.on, found.cross, found.side, found.feet, found.direction) == (on, other, side, feet, direction)


def test_describe_offers_both_readings_of_split_text():
    found = text.describe(None, "NB MAIN ST @ SANFORD", "AVE")
    assert found.cross_alternative == "SANFORD AVE"


def test_no_cross_street_is_not_a_description():
    assert text.describe("203", "W 90 ST", None) is None


def test_address_in_the_block_named_by_the_codes(finder):
    found = finder.resolve(ticket(house_number="103", street_code2="200", street_code3="300"))
    assert found.precision == resolver.ADDRESS
    assert found.method == "address_point_in_block"
    assert (found.b5sc, found.cross_b5sc_1, found.cross_b5sc_2) == (MAIN, "100200", "100300")
    assert found.side_of_street == "N"
    assert found.latitude and found.longitude


def test_opposite_flips_the_side(finder):
    found = finder.resolve(ticket(house_number="103", violation_in_front_of_or_opposite="O"))
    assert found.side_of_street == "S"


def test_address_without_cross_codes(finder):
    found = finder.resolve(ticket(house_number="103", street_code2="0", street_code3="0"))
    assert (found.precision, found.method) == (resolver.ADDRESS, "address_point")


def test_address_contradicting_the_block_is_rejected(finder):
    # 103 is in the first block, but the codes name the third.
    found = finder.resolve(ticket(house_number="103", street_code2="400", street_code3="500"))
    assert (found.precision, found.method) == (resolver.BLOCK, "block_from_codes")


def test_house_number_without_address_point_is_interpolated(finder):
    found = finder.resolve(ticket(house_number="151", street_code2="200", street_code3="300"))
    assert found.precision == resolver.INTERPOLATED


def test_impossible_house_number_leaves_only_the_street(finder):
    found = finder.resolve(ticket(house_number="2023", street_code2="40404", street_code3="40404"))
    assert (found.precision, found.latitude) == (resolver.STREET, None)


def test_block_when_there_is_no_house_number(finder):
    found = finder.resolve(ticket(street_code2="200", street_code3="300"))
    assert found.precision == resolver.BLOCK


@pytest.mark.parametrize("direction, east_of_corner", [("E", True), ("W", False)])
def test_offset_from_cross_street(finder, direction, east_of_corner):
    described = ticket(
        house_number="N", intersecting_street=f"100ft {direction}/of Second Av", street_code2="0", street_code3="0"
    )
    found = finder.resolve(described)
    corner = finder.resolve(ticket(intersecting_street="SECOND AVE", street_code2="0", street_code3="0"))
    assert found.precision == resolver.OFFSET
    assert (found.offset_feet, found.offset_direction, found.side_of_street) == (100, direction, "N")
    assert corner.precision == resolver.INTERSECTION
    assert (found.longitude > corner.longitude) is east_of_corner
    assert abs(found.longitude - corner.longitude) * 84_400 == pytest.approx(30.48, abs=0.5)


def test_cut_off_cross_street_name(finder):
    # "100ft E/of Third Ave" cut to 20 characters.
    found = finder.resolve(
        ticket(house_number="S", intersecting_street="100ft E/of Third Ave"[:19], street_code2="0", street_code3="0")
    )
    assert (found.precision, found.cross_b5sc_1) == (resolver.OFFSET, "100400")


def test_street_found_by_name_when_codes_are_missing(finder):
    found = finder.resolve(ticket(house_number="103", street_code1="0", street_code2="0", street_code3="0"))
    assert (found.precision, found.method, found.b5sc) == (resolver.ADDRESS, "name+address_point", MAIN)


def test_camera_style_intersection(finder):
    found = finder.resolve(
        ticket(street_name="EB MAIN STREET @ 2ND", intersecting_street="AVE", street_code1="0",
               street_code2="0", street_code3="0")
    )  # fmt: skip
    assert (found.precision, found.cross_b5sc_1) == (resolver.INTERSECTION, "100300")


def test_queens_number_written_without_hyphen(finder):
    found = finder.resolve(
        ticket(violation_county="Q", house_number="3715", street_name="QUEENS ROW", street_code1="100",
               street_code2="0", street_code3="0")
    )  # fmt: skip
    assert (found.precision, found.house_number, found.b5sc) == (resolver.ADDRESS, "37-15", QUEENS)


def test_unresolved(finder):
    assert finder.resolve(ticket(violation_county=None)).method == "no_borough"
    unknown = ticket(street_code1="0", street_name="PARKING LOT 4")
    assert finder.resolve(unknown).precision == resolver.UNRESOLVED
