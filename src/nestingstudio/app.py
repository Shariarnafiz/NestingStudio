from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import sys
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from . import __version__
from .paths import diagnostics_directory
from .resources import resource_path
from .ui.main_window import MainWindow


def _configure_diagnostics() -> Path:
    folder = diagnostics_directory()
    handler = RotatingFileHandler(folder / "nestingstudio.log", maxBytes=2_000_000,
                                  backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    previous_hook = sys.excepthook

    def report_uncaught(exc_type, exc_value, exc_traceback):
        if issubclass(exc_type, KeyboardInterrupt):
            previous_hook(exc_type, exc_value, exc_traceback)
            return
        logging.getLogger("nestingstudio").critical(
            "Unhandled application exception", exc_info=(exc_type, exc_value, exc_traceback))
        previous_hook(exc_type, exc_value, exc_traceback)

    sys.excepthook = report_uncaught
    logging.getLogger("nestingstudio").info("Starting NestingStudio %s", __version__)
    return folder


def main() -> int:
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv)
    app.setApplicationName("NestingStudio Community")
    app.setOrganizationName("NestingStudio")
    app.setApplicationVersion(__version__)
    app.setWindowIcon(QIcon(str(resource_path("icon.ico"))))
    _configure_diagnostics()
    window = MainWindow()
    window.show()
    return app.exec()

