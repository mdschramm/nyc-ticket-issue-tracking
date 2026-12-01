"""The one place that lists the columns. Sources produce rows keyed by these names."""

from dataclasses import dataclass

KEY = "summons_number"

# API system field -> stored column name.
SYSTEM_COLUMNS = {
    ":id": "src_id",
    ":created_at": "src_created_at",
    ":updated_at": "src_updated_at",
    ":version": "src_version",
}

API_COLUMNS = (
    "summons_number",
    "plate_id",
    "registration_state",
    "plate_type",
    "issue_date",
    "violation_code",
    "vehicle_body_type",
    "vehicle_make",
    "issuing_agency",
    "street_code1",
    "street_code2",
    "street_code3",
    "vehicle_expiration_date",
    "violation_location",
    "violation_precinct",
    "issuer_precinct",
    "issuer_code",
    "issuer_command",
    "issuer_squad",
    "violation_time",
    "time_first_observed",
    "violation_county",
    "violation_in_front_of_or_opposite",
    "house_number",
    "street_name",
    "intersecting_street",
    "date_first_observed",
    "law_section",
    "sub_division",
    "violation_legal_code",
    "days_parking_in_effect",
    "from_hours_in_effect",
    "to_hours_in_effect",
    "vehicle_color",
    "unregistered_vehicle",
    "vehicle_year",
    "meter_number",
    "feet_from_curb",
    "violation_post_code",
    "violation_description",
    "no_standing_or_stopping_violation",
    "hydrant_violation",
    "double_parking_violation",
    "fiscal_year",
)

# Every stored column that comes from the API. All are text except KEY.
COLUMNS = API_COLUMNS + tuple(SYSTEM_COLUMNS.values())

# A row maps each name in COLUMNS to text, or None when the API has no value.
Row = dict[str, str | None]


@dataclass(frozen=True)
class Batch:
    """One load published by the API: all rows sharing an :updated_at value."""

    batch_ts: str
    fiscal_year: str
    rows: int
