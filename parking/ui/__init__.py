"""The map: a local page that replays one issuer's tickets across New York City."""

import webbrowser
from collections.abc import Callable

from ..config import Settings
from .server import MapServer


class UiError(Exception):
    """Something the user must fix before the map can start."""


def serve(
    settings: Settings,
    port: int | None = None,
    open_browser: bool = True,
    report: Callable[[str], None] = print,
) -> None:
    """Run the map server until interrupted."""
    if not settings.db_path.exists():
        raise UiError(f"{settings.db_path} does not exist: run sync first")
    server = MapServer(settings, port=port)
    host, bound_port = server.server_address[:2]
    url = f"http://{host}:{bound_port}/"
    report(f"map running at {url} (Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    finally:
        server.server_close()
