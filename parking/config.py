from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def load_env(path: Path = PROJECT_ROOT / ".env") -> None:
    """Load settings such as SOCRATA_APP_TOKEN from the project's .env file, if there is one.

    The file is found from the project folder, not the current directory. A variable that is
    already set in the shell wins over the file.
    """
    load_dotenv(path, override=False)


@dataclass(frozen=True)
class Settings:
    domain: str = "data.cityofnewyork.us"
    dataset_id: str = "pvqr-7yc4"
    # The only fiscal year this sync accepts. The dataset ID appears to be reused each year,
    # so change this deliberately after checking what the API is publishing.
    fiscal_year: str = "2027"
    # Filtered scopes are not supported yet.
    scope: str = "all"
    page_size: int = 50_000
    db_path: Path = PROJECT_ROOT / "data" / "parking.duckdb"

    # The map shows only these violation codes unless the user asks for all of them (the codes notes.md tracks).
    default_violation_codes: tuple[str, ...] = ("14", "15", "20", "21")
    # Map background. These are OpenStreetMap's own tiles, which need no key but are meant for light use
    # (https://operations.osmfoundation.org/policies/tiles/). For heavier use, point this at a provider you have an account with.
    map_tile_url: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    map_attribution: str = '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
    ui_host: str = "127.0.0.1"
    ui_port: int = 8765
    # Days with fewer located tickets than this are hidden from the map's day list (stray or mistyped dates).
    min_day_tickets: int = 100
