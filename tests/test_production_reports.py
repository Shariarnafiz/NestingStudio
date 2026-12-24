import os
import re
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt
from pypdf import PdfReader

from nestingstudio.costing import CostingSettings
from nestingstudio.geometry import rectangle
from nestingstudio.nesting import SolverConfig, nest_parts
from nestingstudio.models import LayoutSheet, NestResult, Part, Placement, ProductionJob, Sheet
from nestingstudio.production_reports import (
    PickingMapView,
    ProductionReportSettings,
    build_production_report,
    export_production_report_pdf,
    part_map_colors,
)
from nestingstudio.project_io import load_project, save_project
from nestingstudio.ui.main_window import MainWindow, ReportsPage


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def fixture_job():
    part = Part(id="P-1", name="Plate", outer=rectangle(20, 10), quantity=2,
                material="Steel", thickness=2, allow_rotation=False)
    sheet = Sheet(id="S-1", name="Stock A", outer=rectangle(100, 50), quantity=2,
                  material="Steel", thickness=2, unit_cost=75)
    result = NestResult(
        placements=[Placement(part.id, part.name, sheet.id, 0, 0, 0, (5, 5),
                              [(x + 5, y + 5) for x, y in rectangle(20, 10)])],
        layouts=[LayoutSheet(0, sheet.id, sheet.name, sheet.outer, [], sheet.material,
                             sheet.thickness, sheet.unit_cost, sheet.currency, sheet.additional_cost)],
        utilization=.04,
    )
    return [part], [sheet], result


def report_for(parts, sheets, result, settings=None, selected=None):
    return build_production_report(
        project_name="Job sample", parts=parts, sheets=sheets, result=result,
        job=ProductionJob(material="Steel", thickness=2),
        settings=settings or ProductionReportSettings(),
        costing_settings=CostingSettings(cutting_speed_mm_min=1000),
        selected_sheet_indices=selected,
    )


def test_pre_cut_report_uses_real_nest_and_labels_estimates():
    parts, sheets, result = fixture_job()
    report = report_for(parts, sheets, result)
    assert report["project_name"] == "Job sample"
    assert report["sheets"][0]["sheet_id"] == "S-1"
    assert report["sheets"][0]["placements"] == result.placements
    assert report["totals"]["planned_part_copies"] == 1
    assert report["parts"][0]["required_quantity"] == 2
    assert report["parts"][0]["unplaced_quantity"] == 1
    assert report["totals"]["estimated_cost"] is not None
    assert report["parts"][0]["actual_quantity"] is None


def test_production_packet_carries_active_common_line_estimate(qapp, tmp_path):
    concave = [(0, 0), (24, 0), (24, 5), (10, 5), (10, 20), (0, 20)]
    parts = [Part(name="L bracket", outer=concave, material="Steel", thickness=2, allow_rotation=False),
             Part(name="Patch", outer=rectangle(8, 8), material="Steel", thickness=2, allow_rotation=False)]
    sheets = [Sheet(name="Stock", outer=rectangle(60, 40), material="Steel", thickness=2)]
    result = nest_parts(parts, sheets, SolverConfig(candidate_grid=10,
                        common_line_optimization=True, common_line_objective="shared_cut"))
    report = report_for(parts, sheets, result)
    metrics = report["totals"]["common_line_optimization"]
    assert metrics["enabled"] is True
    assert metrics["estimated_distance_savings"] > 0
    pdf = export_production_report_pdf(tmp_path / "common-line.pdf", report)
    text = re.sub(r"\s+", " ", " ".join(page.extract_text() or "" for page in PdfReader(pdf).pages))
    assert "Common-line estimate" in text
    assert "CAM validation required" in text


def test_post_cut_values_only_appear_when_operator_records_them():
    parts, sheets, result = fixture_job()
    missing = report_for(parts, sheets, result, ProductionReportSettings(mode="post_cut"))
    assert missing["actual"]["recorded"] is False
    assert missing["actual"]["quantities"] is None
    assert missing["parts"][0]["actual_quantity"] is None
    entered = ProductionReportSettings(
        mode="post_cut", actual_data_recorded=True, actual_quantities={"P-1": 1},
        actual_material_consumed_mm2=5000, actual_scrap_area_mm2=800,
        actual_remnant_area_mm2=500, completion_status="Completed",
        production_notes="Operator record",
    )
    report = report_for(parts, sheets, result, entered)
    assert report["actual"]["quantities"] == {"P-1": 1}
    assert report["actual"]["material_consumed_mm2"] == 5000
    assert report["parts"][0]["actual_quantity"] == 1


def test_selected_sheets_and_deterministic_part_colors():
    parts, sheets, result = fixture_job()
    extra = LayoutSheet(1, "S-1", "Stock A", sheets[0].outer, [], "Steel", 2, 75, "USD", 0)
    result.layouts.append(extra)
    selected = report_for(parts, sheets, result, selected=[1])
    assert len(selected["sheets"]) == 1
    assert selected["sheets"][0]["index"] == 1
    colors = part_map_colors(parts)
    assert colors["P-1"].name() == part_map_colors(parts)["P-1"].name()


def test_picking_map_displays_actual_sheet_geometry(qapp):
    parts, sheets, result = fixture_job()
    report = report_for(parts, sheets, result)
    view = PickingMapView()
    view.set_sheet(report["sheets"][0], parts)
    assert view.scene().items()
    assert any("P001" in item.text() for item in view.scene().items()
               if hasattr(item, "text"))
    view.close()


def test_report_workspace_selects_individual_layout_sheet(qapp):
    parts, sheets, result = fixture_job()
    result.layouts.append(LayoutSheet(1, "S-1", "Stock A", sheets[0].outer, [], "Steel", 2, 75, "USD", 0))
    page = ReportsPage()
    page.refresh(parts, result, sheets, ProductionJob(material="Steel", thickness=2), CostingSettings())
    assert page.sheet_list.count() == 2
    page.all_sheets.setChecked(False)
    page.sheet_list.item(0).setCheckState(Qt.CheckState.Unchecked)
    page.sheet_list.item(1).setCheckState(Qt.CheckState.Checked)
    assert page.selected_sheet_indices() == [1]
    assert [row["index"] for row in page.build_report()["sheets"]] == [1]
    page.close()


@pytest.mark.parametrize("page_size,orientation", [("A4", "Portrait"), ("A3", "Landscape")])
def test_pdf_is_structurally_valid_multi_page_and_consistent(tmp_path, page_size, orientation):
    _, sheets, result = fixture_job()
    parts = [Part(id=f"P-{i:03}", name=f"Bracket {i:03}", outer=rectangle(4, 4),
                  material="Steel", thickness=2) for i in range(75)]
    # The one actual placed part remains identifiable; extra requirement rows
    # produce a genuine continuation page without fabricated placements.
    result.placements = [Placement(parts[0].id, parts[0].name, "S-1", 0, 0, 0,
                                   (5, 5), [(x + 5, y + 5) for x, y in rectangle(4, 4)])]
    settings = ProductionReportSettings(page_size=page_size, orientation=orientation,
                                        instructions="Keep job material lot together")
    report = report_for(parts, sheets, result, settings)
    path = export_production_report_pdf(tmp_path / "production.pdf", report)
    reader = PdfReader(path)
    assert len(reader.pages) == 3  # summary continuation plus one picking map
    text = re.sub(r"\s+", " ", " ".join(page.extract_text() or "" for page in reader.pages))
    assert "Pre-Cut Production Packet" in text
    assert "Bracket 000" in text
    assert "Sheet 1 of 1" in text
    assert "ESTIMATED" in text.upper()
    assert "Page 3 of 3" in text


def test_report_settings_persist_with_project(tmp_path):
    parts, sheets, result = fixture_job()
    settings = ProductionReportSettings(
        mode="post_cut", customer="Acme", actual_data_recorded=True,
        actual_quantities={"P-1": 1}, actual_material_consumed_mm2=2500,
        page_size="A3", orientation="Landscape", selected_sheet_indices=[0],
    )
    path = tmp_path / "persist.nestproj"
    save_project(path, parts, sheets, {"production_report": settings.to_dict()}, result)
    _parts, _sheets, loaded_settings, _result = load_project(path)
    restored = ProductionReportSettings(**loaded_settings["production_report"])
    assert restored.to_dict() == settings.to_dict()


def test_reports_workspace_exposes_actual_entry_preview_and_exports(qapp, tmp_path, monkeypatch):
    window = MainWindow()
    parts, sheets, result = fixture_job()
    window.parts, window.sheets, window.result = parts, sheets, result
    window.job = ProductionJob(material="Steel", thickness=2)
    window.nesting_page.job_material.setText("Steel")
    window.nesting_page.job_thickness.setValue(2)
    window._refresh()
    page = window.reports_page
    assert page.mode.findData("pre_cut") >= 0 and page.mode.findData("post_cut") >= 0
    assert page.pdf_button.isEnabled() and page.preview_button.isEnabled()
    assert page.map_view.scene().items()
    page.mode.setCurrentIndex(page.mode.findData("post_cut"))
    page.actual_recorded.setChecked(True)
    page.actual_table.item(0, 2).setText("1")
    assert page.build_report()["actual"]["quantities"] == {parts[0].id: 1}
    page.customer.setText("Persistence Customer")
    serialized = page.report_settings().to_dict()
    page.customer.clear()
    page.apply_settings(serialized)
    assert page.customer.text() == "Persistence Customer"
    project_file = tmp_path / "reports.nestproj"
    from PySide6.QtWidgets import QFileDialog
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(project_file), ""))
    window.save_project()
    page.customer.clear()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args, **kwargs: (str(project_file), ""))
    window.load_project()
    assert window.reports_page.customer.text() == "Persistence Customer"
    assert window.reports_page.mode.currentData() == "post_cut"
    assert window.reports_page.actual_recorded.isChecked()
    assert window.reports_page.actual_table.item(0, 2).text() == "1"
    window.close()
