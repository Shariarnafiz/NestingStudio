import struct
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PySide6.QtWidgets import QApplication, QLabel

from nestingstudio import __version__
from nestingstudio.cli import main as cli_main
from nestingstudio.paths import diagnostics_directory
from nestingstudio.resources import resource_path
from nestingstudio.ui.main_window import MainWindow


def test_gui_diagnostic_logging_rotates_and_records_uncaught_exception(tmp_path, monkeypatch):
    import nestingstudio.app as app_module

    monkeypatch.setattr(app_module, "diagnostics_directory", lambda: tmp_path)
    previous_hook = app_module.sys.excepthook
    try:
        app_module._configure_diagnostics()
        logger = logging.getLogger("nestingstudio.release-test")
        logger.info("release diagnostic probe")
        try:
            raise RuntimeError("release exception probe")
        except RuntimeError as exc:
            app_module.sys.excepthook(type(exc), exc, exc.__traceback__)
        handler = next(h for h in logging.getLogger().handlers
                       if isinstance(h, RotatingFileHandler)
                       and Path(h.baseFilename).parent == tmp_path)
        handler.flush()
        contents = (tmp_path / "nestingstudio.log").read_text(encoding="utf-8")
        assert "release diagnostic probe" in contents
        assert "Unhandled application exception" in contents
        assert "release exception probe" in contents
        assert handler.maxBytes == 2_000_000
        assert handler.backupCount == 3
    finally:
        root = logging.getLogger()
        for handler in tuple(root.handlers):
            if isinstance(handler, RotatingFileHandler) and Path(handler.baseFilename).parent == tmp_path:
                root.removeHandler(handler)
                handler.close()
        app_module.sys.excepthook = previous_hook


def test_packaged_resources_and_multi_resolution_windows_icon():
    icon = resource_path("icon.ico")
    svg = resource_path("nestingstudio.svg")
    assert icon.is_file() and svg.is_file()
    payload = icon.read_bytes()
    reserved, kind, frames = struct.unpack_from("<HHH", payload)
    assert (reserved, kind, frames) == (0, 1, 7)
    entries = [struct.unpack_from("<BBBBHHII", payload, 6 + i * 16) for i in range(frames)]
    assert [0 if entry[0] == 0 else entry[0] for entry in entries] == [16, 24, 32, 48, 64, 128, 0]
    assert all(payload[offset:offset + 8] == b"\x89PNG\r\n\x1a\n" for *_, size, offset in entries)


def test_diagnostics_path_is_user_writable_and_outside_install_resource_tree():
    app = QApplication.instance() or QApplication([])
    app.setOrganizationName("NestingStudio")
    app.setApplicationName("NestingStudio-Test")
    folder = diagnostics_directory()
    assert folder.is_dir()
    assert "logs" == folder.name
    assert not str(folder).startswith(str(Path(__file__).resolve().parents[1] / "src"))


def test_cli_version_reports_application_package_version(capsys):
    try:
        cli_main(["--version"])
    except SystemExit as exc:
        assert exc.code == 0
    assert capsys.readouterr().out.strip() == f"NestingStudio {__version__}"


def test_gui_sidebar_metadata_matches_product_version_without_stale_phase_label():
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    version_labels = [label.text() for label in window.findChildren(QLabel)
                      if "Windows desktop" in label.text()]
    assert version_labels == [f"v{__version__} • Windows desktop"]
    assert not any("Phase 4" in label.text() for label in window.findChildren(QLabel))
    window.close()
    app.processEvents()
