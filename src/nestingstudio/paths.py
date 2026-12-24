"""Per-user writable paths used by the desktop application."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QStandardPaths


def diagnostics_directory() -> Path:
    """Return a writable per-user directory for application diagnostics."""
    location = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    path = Path(location or (Path.home() / "AppData" / "Local" / "NestingStudio")) / "logs"
    path.mkdir(parents=True, exist_ok=True)
    return path
