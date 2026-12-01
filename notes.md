# Resources
Parking Violations: https://data.cityofnewyork.us/City-Government/Parking-Violations-Issued-Fiscal-Year-2027/pvqr-7yc4/about_data
Parking Violations API: https://dev.socrata.com/foundry/data.cityofnewyork.us/pvqr-7yc4
Socrata API docs: https://dev.socrata.com/docs/queries/
Street Codes: https://nycplanning.github.io/Geosupport-UPG/chapters/chapterIV/section03/

# Location

Data was created 4 months ago (july 22, 2026) and has ~6M rows, with ~1.5 mil added every month. Before doing anything else,
I need to reliably create a standardized location data column from the existing location columns which are:
- Street Code 1,2, and 3 (most exact and granular)
- House Number (granular but maybe less complete, needs to be combined with next 2 columns)
- Street Name
- Intersection Street
- Violation location = Violation code = Violation precinct (more general)

# Time

Issue Date
Violation Time (e.g. 0945a or 1000p)

# Types of violations
Because goal is to track parking agents actvity interested in following violation codes
- 21 no parking street cleaning 
- 14 No standing day/time limits
- 15 No standing off street lot
- 20 No parking day/tyime limits

These are the most common ones but there may be others. Eventually I'd like to capture all non-camera
violations (can be determined if issuer code = issuer command = issuer precinct = 0 or empty issuer squad


# Metadata

These determine when parking rules are in effect.

From Hours in effect
To Hours in effect


## First Goal

# Geocoding (tabled)

- Goal: very precise locations, ideally address-level coordinates.
- Plan: use NYC geocoding tools later, combining street codes 1-3, house number, street name and intersecting street.
  These columns are individually incomplete.
- To check: which tool to use (e.g. Geosupport or Geoclient), whether the dataset's street codes map directly onto it,
  and what fallback precision to use when fields are missing (block face, segment, precinct).
- For now: keep the raw location columns unchanged so this can be built on top without re-downloading.
