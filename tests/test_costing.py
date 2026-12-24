import csv

import pytest
from PySide6.QtWidgets import QApplication

from nestingstudio.costing import (
    CostingSettings,
    calculate_quote,
    export_cost_quote_csv,
    export_cost_quote_pdf,
)
from nestingstudio.geometry import rectangle
from nestingstudio.models import Part, ProductionJob, Sheet
from nestingstudio.nesting import SolverConfig, nest_parts
from nestingstudio.project_io import load_project, save_project
from nestingstudio.ui.main_window import MainWindow


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_quote_geometry_mass_runtime_and_financial_calculations():
    part = Part(
        id="part-A", name="Plate", outer=rectangle(10, 20),
        holes=[[(2.5, 7.5), (7.5, 7.5), (7.5, 12.5), (2.5, 12.5)]],
        quantity=2, material="Steel", thickness=2,
        allow_rotation=False,
    )
    sheet = Sheet(
        id="sheet-A", name="Stock", outer=rectangle(100, 100), quantity=1,
        material="Steel", thickness=2, unit_cost=100,
    )
    result = nest_parts([part], [sheet], SolverConfig(candidate_grid=3, max_candidates=30))
    settings = CostingSettings(
        material_density_kg_m3=7850, cutting_speed_mm_min=100,
        piercing_time_seconds=60, labour_rate_per_hour=120,
        machine_rate_per_hour=60, setup_minutes_per_layout=10,
        setup_cost_per_layout=5, consumable_cost_per_pierce=.5,
        consumable_cost_per_metre=10, markup_percent=10, tax_percent=5,
        baseline_scrap_percent=20,
    )
    quote = calculate_quote([part], result, settings, ProductionJob(material="Steel", thickness=2))
    line = quote["parts"][0]
    assert line["unit_area_mm2"] == pytest.approx(175)
    assert quote["net_part_area_mm2"] == pytest.approx(350)
    assert line["unit_cut_length_mm"] == pytest.approx(80)
    assert quote["cutting_distance_mm"] == pytest.approx(160)
    assert quote["pierces"] == 4
    assert quote["estimated_weight_kg"] == pytest.approx(.005495)
    assert quote["cutting_minutes"] == pytest.approx(1.6)
    assert quote["piercing_minutes"] == pytest.approx(4)
    assert quote["setup_minutes"] == pytest.approx(10)
    assert quote["estimated_production_minutes"] == pytest.approx(15.6)
    assert quote["stock_cost"] == pytest.approx(100)
    assert quote["labour_cost"] == pytest.approx(31.2)
    assert quote["machine_cost"] == pytest.approx(15.6)
    assert quote["setup_cost"] == pytest.approx(5)
    assert quote["consumable_cost"] == pytest.approx(3.6)
    assert quote["direct_cost"] == pytest.approx(155.4)
    assert quote["selling_price_before_tax"] == pytest.approx(170.94)
    assert quote["tax_amount"] == pytest.approx(8.547)
    assert quote["quoted_total"] == pytest.approx(179.487)
    assert quote["scrap_percent"] == pytest.approx(96.5)
    assert quote["estimated_material_savings_per_job"] == pytest.approx(-76.5)
    assert quote["estimate_only"] is True
    assert line["estimated_quote_total"] == pytest.approx(quote["quoted_total"])
    savings_quote = calculate_quote(
        [part], result,
        CostingSettings(material_density_kg_m3=7850, cutting_speed_mm_min=100,
                        baseline_scrap_percent=99, daily_job_volume=4, working_days_per_year=250),
        ProductionJob(material="Steel", thickness=2),
    )
    assert savings_quote["estimated_material_savings_per_job"] == pytest.approx(2.5)
    assert savings_quote["estimated_annual_material_savings"] == pytest.approx(2500)


def test_stock_cost_currency_conversion_and_markup_or_margin_rules():
    part = Part(outer=rectangle(10, 10), material="Steel", thickness=1, allow_rotation=False)
    sheet = Sheet(outer=rectangle(40, 40), material="Steel", thickness=1,
                  unit_cost=100, currency="EUR", additional_cost=5)
    result = nest_parts([part], [sheet], SolverConfig(candidate_grid=2, max_candidates=20))
    quote = calculate_quote(
        [part], result, CostingSettings(setup_minutes_per_layout=0),
        ProductionJob(material="Steel", thickness=1, currency="USD", exchange_rates={"EUR": 1.1}),
    )
    assert quote["stock_cost"] == pytest.approx(115.5)
    assert quote["currency"] == "USD"
    margin_quote = calculate_quote(
        [part], result, CostingSettings(setup_minutes_per_layout=0, profit_margin_percent=20),
        ProductionJob(material="Steel", thickness=1, exchange_rates={"EUR": 1.0}),
    )
    assert margin_quote["selling_price_before_tax"] == pytest.approx(margin_quote["direct_cost"] / .8)
    with pytest.raises(ValueError, match="either markup or profit"):
        CostingSettings(markup_percent=5, profit_margin_percent=10)


def test_unknown_stock_price_keeps_quote_unpriced_but_reports_physical_metrics():
    part = Part(outer=rectangle(20, 10), material="Steel", thickness=2)
    sheet = Sheet(outer=rectangle(50, 30), material="Steel", thickness=2, unit_cost=0)
    result = nest_parts([part], [sheet], SolverConfig(candidate_grid=2, max_candidates=20))
    quote = calculate_quote([part], result, CostingSettings())
    assert quote["net_part_area_mm2"] == pytest.approx(200)
    assert quote["estimated_weight_kg"] == pytest.approx(0.00314)
    assert quote["direct_cost"] is None
    assert quote["quoted_total"] is None
    assert "no complete purchase price" in quote["pricing_note"]


def test_recorded_zero_cost_remnant_is_treated_as_reusable_stock():
    part = Part(outer=rectangle(10, 10), material="Steel", thickness=2, allow_rotation=False)
    remnant = Sheet(outer=rectangle(40, 40), material="Steel", thickness=2,
                    source="remnant:job-1")
    result = nest_parts([part], [remnant], SolverConfig(candidate_grid=2, max_candidates=20))
    quote = calculate_quote([part], result, CostingSettings(), stock_catalog=[remnant])
    assert quote["stock_cost"] == pytest.approx(0)
    assert quote["direct_cost"] is not None


def test_quote_identifies_unplaced_demand_separately_from_quoted_quantity():
    part = Part(name="Large", outer=rectangle(20, 20), quantity=2, allow_rotation=False)
    sheet = Sheet(outer=rectangle(30, 30), unit_cost=50)
    result = nest_parts([part], [sheet], SolverConfig(candidate_grid=2, max_candidates=30))
    assert result.placed_count == 1
    quote = calculate_quote([part], result, CostingSettings())
    assert quote["parts"][0]["quoted_quantity"] == 1
    assert quote["parts"][0]["unplaced_quantity"] == 1
    assert quote["unplaced_count"] == 1


def test_costing_settings_validate_financial_and_operational_inputs():
    with pytest.raises(ValueError, match="density"):
        CostingSettings(material_density_kg_m3=float("nan"))
    with pytest.raises(ValueError, match="less than 100"):
        CostingSettings(profit_margin_percent=100)
    with pytest.raises(ValueError, match="Baseline scrap"):
        CostingSettings(baseline_scrap_percent=100)
    invalid_part = Part(outer=rectangle(10, 10), holes=[rectangle(20, 20)])
    with pytest.raises(ValueError, match="invalid costing geometry"):
        calculate_quote([invalid_part], None, CostingSettings())


def test_cost_quote_csv_contains_job_and_part_lines(tmp_path):
    part = Part(id="p1", name="Panel", outer=rectangle(20, 10), quantity=3)
    quote = calculate_quote([part], None, CostingSettings())
    path = export_cost_quote_csv(tmp_path / "quote.csv", quote)
    with path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert [row["row_type"] for row in rows] == ["job_summary", "part"]
    assert rows[1]["quoted_quantity"] == "3"
    assert rows[1]["line_area_mm2"] == "600.0"
    assert rows[0]["currency"] == "USD"
    assert rows[0]["estimate_only"] == "Yes - configurable estimate"
    assert rows[0]["estimated_production_minutes"] != ""
    assert rows[0]["pricing_note"] == "No nested stock is selected"


def test_cost_quote_pdf_is_valid_and_contains_summary_and_part_lines(tmp_path, qapp):
    part = Part(name="PDF Part", outer=rectangle(20, 10))
    sheet = Sheet(outer=rectangle(100, 100), material="Generic", thickness=1, unit_cost=50)
    result = nest_parts([part], [sheet], SolverConfig(candidate_grid=2, max_candidates=20))
    quote = calculate_quote([part], result, CostingSettings())
    path = export_cost_quote_pdf(tmp_path / "quote.pdf", quote)
    assert path.read_bytes().startswith(b"%PDF-")
    assert path.stat().st_size > 1000


def test_costing_settings_round_trip_in_project_file(tmp_path):
    part = Part(outer=rectangle(10, 10))
    sheet = Sheet(outer=rectangle(50, 50))
    settings = CostingSettings(material_density_kg_m3=2700, tax_percent=7.5,
                               markup_percent=12, daily_job_volume=4)
    path = save_project(tmp_path / "costing.nestproj", [part], [sheet],
                        {"costing": settings.to_dict()})
    _parts, _sheets, loaded, _result = load_project(path)
    restored = CostingSettings(**loaded["costing"])
    assert restored.material_density_kg_m3 == 2700
    assert restored.tax_percent == pytest.approx(7.5)
    assert restored.markup_percent == pytest.approx(12)
    assert restored.daily_job_volume == pytest.approx(4)


def test_costing_workspace_is_integrated_and_recalculates(qapp):
    window = MainWindow()
    assert window.costing_page.csv_button.text() == "Export quotation CSV"
    assert window.costing_page.pdf_button.text() == "Export quotation PDF"
    assert any(button.text() == "Costing & Quote" for button in window.nav_buttons)
    part = Part(name="Quote plate", outer=rectangle(10, 10), allow_rotation=False)
    sheet = Sheet(name="Quote stock", outer=rectangle(50, 50), unit_cost=40)
    window.parts = [part]
    window.sheets = [sheet]
    window.result = nest_parts([part], [sheet], SolverConfig(candidate_grid=2, max_candidates=20))
    window._refresh()
    assert window.costing_page.quote["stock_cost"] == pytest.approx(40)
    window.costing_page.inputs["material_density_kg_m3"].setValue(2700)
    assert window.costing_page.quote["estimated_weight_kg"] == pytest.approx(.00027)
    assert window.costing_page.csv_button.isEnabled()
    window.close()
