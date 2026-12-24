import os
import json

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QGraphicsLineItem, QPushButton, QTableWidgetItem
from PySide6.QtCore import Qt

from nestingstudio.dxf import DxfLoop, DxfRepairPreview
from nestingstudio.geometry import rectangle
from nestingstudio.models import Part, Sheet
from nestingstudio.nesting import SolverConfig, nest_parts
from nestingstudio.ui.dialogs import IrregularSheetDialog, RepairPreviewDialog, ShapeDialog
from nestingstudio.ui.main_window import MainWindow
from nestingstudio.project_io import save_project


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_phase2_ui_exposes_separate_repair_and_curve_tolerances(qapp):
    window = MainWindow()
    assert window.parts_page.tolerance.value() == pytest.approx(0.01)
    assert window.parts_page.curve_tolerance.value() == pytest.approx(0.01)
    assert "sagitta" in window.parts_page.curve_tolerance.suffix()
    preview = DxfRepairPreview(source="sample.dxf", tolerance=0.01, loops=[DxfLoop(rectangle(20, 10))])
    dialog = RepairPreviewDialog(preview, window)
    assert dialog.windowTitle() == "CAD repair preview"
    assert dialog.issues.count() == 1
    dialog.close()
    window.close()


def test_malformed_project_settings_are_rejected_without_replacing_open_project(qapp, tmp_path, monkeypatch):
    bad_project = tmp_path / "invalid-settings.nestproj"
    save_project(bad_project, [Part(name="Incoming", outer=rectangle(8, 8))],
                 [Sheet(name="Incoming stock", outer=rectangle(40, 40))],
                 {"solver": {"spacing": "not-a-number"}})
    window = MainWindow()
    original_parts = [Part(name="Keep this", outer=rectangle(12, 10))]
    original_sheets = [Sheet(name="Keep stock", outer=rectangle(60, 40))]
    window.parts = original_parts
    window.sheets = original_sheets
    window.project_path = tmp_path / "existing.nestproj"
    messages = []
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args, **kwargs: (str(bad_project), ""))
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: messages.append(args[2]))

    window.load_project()

    assert len(messages) == 1 and "spacing" in messages[0]
    assert window.parts == original_parts
    assert window.sheets == original_sheets
    assert window.project_path == tmp_path / "existing.nestproj"
    window.close()


def test_missing_project_file_is_reported_without_replacing_open_project(qapp, tmp_path, monkeypatch):
    window = MainWindow()
    original_parts = [Part(name="Keep this", outer=rectangle(12, 10))]
    original_sheets = [Sheet(name="Keep stock", outer=rectangle(60, 40))]
    window.parts = original_parts
    window.sheets = original_sheets
    window.project_path = tmp_path / "existing.nestproj"
    messages = []
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args, **kwargs: (str(tmp_path / "missing.nestproj"), ""))
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: messages.append(args[2]))

    window.load_project()

    assert len(messages) == 1
    assert window.parts == original_parts
    assert window.sheets == original_sheets
    assert window.project_path == tmp_path / "existing.nestproj"
    window.close()


def test_phase2_ui_exposes_irregular_sheets_remnants_and_rotation_controls(qapp):
    window = MainWindow()
    assert window.sheets_page.table.columnCount() == 11
    assert window.nesting_page.config().parts_in_parts is True
    assert window.nesting_page.config().candidate_strategy == "nfp"
    assert window.nesting_page.config().spacing == 1.0
    assert window.nesting_page.clearance_mode.currentData() == "minimum_clearance"
    window.nesting_page.clearance_mode.setCurrentIndex(1)
    window.nesting_page.spacing.setValue(2.0)
    assert window.nesting_page.config().spacing == pytest.approx(2.0)
    window.nesting_page.clearance_mode.setCurrentIndex(0)
    assert window.nesting_page.config().spacing == 0.0
    assert window.nesting_page.rotation_step.minimum() == pytest.approx(0.1)
    window.nesting_page.continuous_rotation.setChecked(True)
    window.nesting_page.rotation_refinement_tolerance.setValue(0.1)
    window.nesting_page.rotation_refinement_budget.setValue(0.4)
    assert window.nesting_page.config().continuous_rotation is True
    assert window.nesting_page.config().rotation_refinement_tolerance_deg == pytest.approx(0.1)
    assert window.nesting_page.config().rotation_refinement_time_budget_seconds == pytest.approx(0.4)
    window.nesting_page.common_line_optimization.setChecked(True)
    window.nesting_page.common_line_objective.setCurrentIndex(
        window.nesting_page.common_line_objective.findData("shared_cut")
    )
    window.nesting_page.common_line_weight.setValue(70)
    assert window.nesting_page.config().common_line_optimization is True
    assert window.nesting_page.config().common_line_objective == "shared_cut"
    assert window.nesting_page.config().common_line_weight == pytest.approx(0.7)
    assert window.nesting_page.common_line_weight_label.text() == "Shared-cut preference: 70%"
    assert {"+ Irregular", "Import remnant DXF", "Extract remnants", "Export remnants DXF"}.issubset(
        {button.text() for button in window.sheets_page.findChildren(QPushButton)}
    )

    window.nesting_page.rotation_step.setValue(7.5)
    shape = ShapeDialog("Rectangle", window, default_rotation_step=window.nesting_page.rotation_step.value())
    assert shape.rotation.value() == pytest.approx(7.5)
    shape.allow_rotation.setChecked(True)
    shape.allowed_angles.setText("0, 90, 180")
    part = shape.build_part()
    assert part.rotation_angles == [0.0, 90.0, 180.0]
    assert part.rotation_step == pytest.approx(7.5)
    shape.material.setText("Steel")
    shape.thickness.setValue(2.5)
    assert shape.build_part().material == "Steel"
    assert shape.build_part().thickness == pytest.approx(2.5)
    shape.material.setText("Steel")
    shape.thickness.setValue(2.5)
    assert shape.build_part().material == "Steel"
    assert shape.build_part().thickness == pytest.approx(2.5)
    shape.grain_enabled.setChecked(True)
    shape.grain_angle.setValue(30)
    shape.grain_tolerance.setValue(4)
    grained = shape.build_part()
    assert grained.grain_angle == 30
    assert grained.tilt_tolerance == 4

    sheet_dialog = IrregularSheetDialog(window)
    sheet_dialog.material.setText("Steel")
    sheet_dialog.thickness.setValue(2.5)
    sheet_dialog.currency.setCurrentText("EUR")
    sheet_dialog.unit_cost.setValue(42)
    sheet_dialog.additional_cost.setValue(3.5)
    sheet_dialog.material.setText("Steel")
    sheet_dialog.thickness.setValue(2.5)
    sheet_dialog.currency.setCurrentText("EUR")
    sheet_dialog.unit_cost.setValue(42)
    sheet_dialog.additional_cost.setValue(3.5)
    sheet_dialog.points.setText("0,0; 100,0; 80,60; 0,50")
    sheet_dialog.exclusions.setPlainText("20,20; 30,20; 30,30; 20,30")
    sheet = sheet_dialog.build_sheet()
    assert sheet.source == "irregular"
    assert len(sheet.exclusions) == 1
    assert sheet.material == "Steel" and sheet.thickness == pytest.approx(2.5)
    assert sheet.currency == "EUR" and sheet.unit_cost == pytest.approx(42)
    assert sheet.additional_cost == pytest.approx(3.5)
    assert sheet.material == "Steel" and sheet.thickness == pytest.approx(2.5)
    assert sheet.currency == "EUR" and sheet.unit_cost == pytest.approx(42)
    assert sheet.additional_cost == pytest.approx(3.5)

    window.parts = [Part(name="Cut", outer=rectangle(20, 10), allow_rotation=False, material="Steel")]
    window.sheets = [Sheet(name="Stock", outer=rectangle(100, 50), material="Steel")]
    window.result = nest_parts(window.parts, window.sheets, SolverConfig(spacing=1.0))
    window._refresh()
    window.extract_remnants()
    assert any(item.source == "remnant" for item in window.sheets)

    window.close()


def test_stock_selection_controls_and_inventory_bounded_manual_accept(qapp, monkeypatch):
    window = MainWindow()
    assert [window.nesting_page.stock_objective.itemData(i)
            for i in range(window.nesting_page.stock_objective.count())] == [
                "minimum_waste", "minimum_cost", "balanced"
            ]
    window.sheets = [Sheet(name="A", outer=rectangle(100, 60), quantity=2)]
    table = window.nesting_page.stock_table
    table.setRowCount(1)
    use = QTableWidgetItem("")
    use.setCheckState(Qt.CheckState.Checked)
    table.setItem(0, 0, use)
    table.setItem(0, 3, QTableWidgetItem("2"))
    window.accept_stock_selection()
    assert window.selected_stock == {window.sheets[0].id: 2}
    assert [sheet.quantity for sheet in window._active_stock()] == [2]
    window._display_selected_stock()
    assert table.item(0, 0).checkState() == Qt.CheckState.Checked
    assert table.item(0, 3).text() == "2"
    table.item(0, 3).setText("3")
    monkeypatch.setattr("nestingstudio.ui.main_window.QMessageBox.warning", lambda *args: None)
    window.accept_stock_selection()
    assert window.selected_stock == {window.sheets[0].id: 2}
    window.close()


def test_common_line_mode_is_opt_in_and_draws_verified_shared_lines(qapp):
    window = MainWindow()
    assert window.nesting_page.common_line_enabled.isChecked() is False
    window.nesting_page.clearance_mode.setCurrentIndex(0)
    window.nesting_page.common_line_enabled.setChecked(True)
    parts = [
        Part(name="Left", outer=rectangle(20, 10), quantity=1, allow_rotation=False),
        Part(name="Right", outer=rectangle(20, 10), quantity=1, allow_rotation=False),
    ]
    sheets = [Sheet(name="Tight", outer=rectangle(40, 10))]
    result = nest_parts(parts, sheets, window.nesting_page.config())
    window.nesting_page.set_result(result)
    assert result.parameters["common_line_analysis"]["shared_length"] == pytest.approx(10.0)
    assert any(isinstance(item, QGraphicsLineItem) for item in window.nesting_page.canvas.scene().items())
    window.close()


def test_progressive_optimizer_controls_and_candidate_preview_are_wired(qapp):
    window = MainWindow()
    page = window.nesting_page
    assert page.progressive_start_button.text() == "Start optimization"
    assert page.progressive_pause_button.isEnabled() is False
    assert page.progressive_resume_button.isEnabled() is False
    assert page.progressive_stop_button.isEnabled() is False
    assert page.optimization_time.minimum() == 1
    assert page.target_utilization.value() == pytest.approx(90.0)
    assert page.random_seed.value() == 0

    window.parts = [Part(name="Preview", outer=rectangle(20, 10), allow_rotation=False)]
    window.sheets = [Sheet(name="Stock", outer=rectangle(60, 40))]
    first = nest_parts(window.parts, window.sheets, SolverConfig())
    second = nest_parts(window.parts, window.sheets, SolverConfig())
    window.candidate_history = [first, second]
    page.set_candidate_history(window.candidate_history)
    page.candidate_history.setCurrentIndex(1)
    assert window.result is second
    assert "candidate" in page.progress_metrics.text().lower() or "idle" in page.progress_metrics.text().lower()
    window.close()


def test_repeated_layout_controls_and_reports_show_real_groups(qapp):
    window = MainWindow()
    page = window.nesting_page
    assert [page.repeat_mode.itemData(i) for i in range(page.repeat_mode.count())] == [
        "maximum_efficiency", "balanced_repeats", "prefer_repeats"
    ]
    page.repeat_mode.setCurrentIndex(2)
    page.repeat_preference.setValue(85)
    assert page.repeated_options().mode == "prefer_repeats"
    assert page.repeated_options().repeat_preference == 85

    window.parts = [Part(name="Large panel", outer=rectangle(32, 24), quantity=4, allow_rotation=False, material="Steel")]
    window.sheets = [Sheet(name="Stock", outer=rectangle(40, 30), quantity=4, material="Steel")]
    window.result = nest_parts(window.parts, window.sheets, SolverConfig())
    from nestingstudio.repeated import analyze_repeated_layouts

    window.result.parameters["repeat_analysis"] = analyze_repeated_layouts(
        window.result, window.parts, window.sheets, page.config()
    )
    window._refresh()
    assert window.reports_page.repeat_table.rowCount() == 1
    assert window.reports_page.repeat_table.item(0, 2).text() == "4"
    assert "Distinct cutting layouts: 1" in window.reports_page.cards.text()
    assert "repeat counts 4" in page.status.text()
    window.close()


def test_run_nesting_uses_selected_repeat_strategy(qapp):
    window = MainWindow()
    window.parts = [Part(name="Housing", outer=rectangle(32, 24), quantity=2, allow_rotation=False, material="Steel")]
    window.nesting_page.job_material.setText("Steel")
    window.sheets = [Sheet(name="Stock", outer=rectangle(40, 30), quantity=2, material="Steel")]
    window.nesting_page.repeat_mode.setCurrentIndex(2)
    window.nesting_page.repeat_preference.setValue(90)
    window.run_nesting()
    worker = window.worker
    assert worker is not None
    assert worker.repeat_options.mode == "prefer_repeats"
    assert worker.repeat_options.repeat_preference == 90
    assert worker.wait(10000)
    qapp.processEvents()
    assert window.result is not None
    assert window.result.parameters["repeat_optimization"]["mode"] == "prefer_repeats"
    assert window.result.parameters["repeat_analysis"]["distinct_layout_count"] == 1
    window.close()
