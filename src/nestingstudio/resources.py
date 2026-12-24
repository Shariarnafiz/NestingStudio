"""Resolve packaged and development resource paths."""
from __future__ import annotations

import sys
from pathlib import Path


def resource_path(*parts: str) -> Path:
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    if getattr(sys, "_MEIPASS", None):
        root /= "nestingstudio"
    return root.joinpath("resources", *parts)
