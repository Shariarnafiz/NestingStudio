import json

import pytest

from nestingstudio.geometry import rectangle
from nestingstudio.models import Part, ProductionJob, Sheet, validate_job_compatibility
from nestingstudio.nesting import SolverConfig, nest_parts
from nestingstudio.project_io import load_project, save_project
from nestingstudio.stock_selection import StockSelectionOptions, select_stock


def test_job_enforces_material_and_thickness_for_parts_and_stock():
    parts = [Part(name="steel plate", outer=rectangle(20, 10), material="steel", thickness=2)]
    job = ProductionJob(material="Steel", thickness=2)
    assert validate_job_compatibility(parts, [Sheet(outer=rectangle(50, 30), material="STEEL", thickness=2.0000001)], job)
    with pytest.raises(ValueError, match="Aluminum"):
        nest_parts(parts, [Sheet(outer=rectangle(50, 30), material="Aluminum", thickness=2)], job=job)
    with pytest.raises(ValueError, match="thickness"):
        nest_parts(parts, [Sheet(outer=rectangle(50, 30), material="Steel", thickness=1)], job=job)
    with pytest.raises(ValueError, match="thickness"):
        validate_job_compatibility([Part(outer=rectangle(10, 10), material="Steel", thickness=1)], [], job)


def test_stock_selection_filters_material_and_thickness_before_search():
    parts = [Part(name="plate", outer=rectangle(20, 10), material="Steel", thickness=2)]
    catalog = [
        Sheet(name="wrong metal", outer=rectangle(50, 30), material="Aluminum", thickness=2, unit_cost=1),
        Sheet(name="wrong gauge", outer=rectangle(50, 30), material="Steel", thickness=1, unit_cost=1),
        Sheet(name="correct stock", outer=rectangle(50, 30), material="Steel", thickness=2, quantity=2, unit_cost=12),
    ]
    job = ProductionJob(material="Steel", thickness=2)
    result = select_stock(parts, catalog, SolverConfig(candidate_grid=3, max_candidates=80),
                          StockSelectionOptions(max_combinations=8, iterations_per_combination=1), job=job)
    assert not result.unplaced
    assert result.parameters["stock_selection"]["used_quantities"] == {catalog[2].id: 1}
    assert result.layouts[0].material == job.material
    assert result.layouts[0].thickness == job.thickness


def test_stock_selection_prunes_stock_type_that_fits_no_part_without_search_cap():
    parts = [Part(name="panel", outer=rectangle(80, 50), quantity=1, material="Steel", thickness=2)]
    catalog = [
        Sheet(name="tiny", outer=rectangle(20, 15), quantity=200, material="Steel", thickness=2),
        Sheet(name="usable", outer=rectangle(100, 60), quantity=1, material="Steel", thickness=2, unit_cost=12),
    ]
    result = select_stock(parts, catalog, SolverConfig(candidate_grid=2, max_candidates=50),
                          StockSelectionOptions(time_limit_seconds=5, iterations_per_combination=1),
                          job=ProductionJob(material="Steel", thickness=2))
    metrics = result.parameters["stock_selection"]
    assert not result.unplaced
    assert metrics["used_quantities"] == {catalog[1].id: 1}
    assert metrics["pruned_stock_types"] == 1
    assert metrics["explored_combinations"] > 0


def test_currency_conversion_additional_purchase_cost_and_overhead_are_included():
    part = Part(name="plate", outer=rectangle(20, 10), material="Steel", thickness=2)
    sheet = Sheet(name="EUR stock", outer=rectangle(50, 30), material="Steel", thickness=2,
                  unit_cost=100, currency="EUR", additional_cost=5)
    job = ProductionJob(material="Steel", thickness=2, currency="USD",
                        exchange_rates={"EUR": 1.1}, purchasing_overhead_percent=10)
    result = select_stock([part], [sheet], SolverConfig(candidate_grid=2, max_candidates=50),
                          StockSelectionOptions(max_combinations=2, iterations_per_combination=1), job=job)
    metrics = result.parameters["stock_selection"]
    assert metrics["material_cost"] == pytest.approx(110)
    assert metrics["additional_cost"] == pytest.approx(5.5)
    assert metrics["purchasing_overhead"] == pytest.approx(11.55)
    assert metrics["cost"] == pytest.approx(127.05)
    assert metrics["currency"] == "USD"


def test_missing_exchange_rate_does_not_publish_a_false_cost():
    part = Part(name="plate", outer=rectangle(20, 10), material="Steel", thickness=2)
    sheet = Sheet(name="JPY stock", outer=rectangle(50, 30), material="Steel", thickness=2,
                  unit_cost=100, currency="JPY")
    job = ProductionJob(material="Steel", thickness=2, currency="USD")
    result = select_stock([part], [sheet], SolverConfig(candidate_grid=2, max_candidates=50),
                          StockSelectionOptions(objective="minimum_cost", max_combinations=1,
                                                iterations_per_combination=1), job=job)
    assert result.parameters["stock_selection"]["cost"] is None
    assert result.parameters["stock_selection"]["all_stock_priced"] is False


def test_project_v2_migrates_material_and_thickness_from_stock(tmp_path):
    path = tmp_path / "legacy-v2.nestproj"
    path.write_text(json.dumps({
        "format": "nestingstudio-project", "version": 2,
        "parts": [{"id": "p1", "name": "legacy", "outer": rectangle(20, 10), "quantity": 1}],
        "sheets": [{"id": "s1", "name": "steel sheet", "outer": rectangle(100, 50),
                    "quantity": 2, "material": "Steel", "thickness": 3}],
        "settings": {}, "result": None,
    }), encoding="utf-8")
    parts, sheets, settings, result = load_project(path)
    assert parts[0].material == "Steel" and parts[0].thickness == 3
    assert sheets[0].currency == "USD" and sheets[0].additional_cost == 0
    assert settings["job"]["material"] == "Steel"
    assert settings["job"]["thickness"] == 3
    assert settings["migration"]["from_version"] == 2
    assert settings["migration"]["to_version"] == 3
    assert result is None


def test_migration_fills_missing_fields_in_partial_job_record(tmp_path):
    path = tmp_path / "partial-job-v2.nestproj"
    path.write_text(json.dumps({
        "format": "nestingstudio-project", "version": 2,
        "parts": [{"id": "p1", "name": "legacy", "outer": rectangle(20, 10),
                   "quantity": 1, "material": "Aluminum", "thickness": 4}],
        "sheets": [], "settings": {"job": {"currency": "EUR"}}, "result": None,
    }), encoding="utf-8")
    parts, _sheets, settings, _result = load_project(path)
    migrated_job = ProductionJob(**settings["job"])
    assert migrated_job.material == parts[0].material == "Aluminum"
    assert migrated_job.thickness == parts[0].thickness == 4
    assert migrated_job.currency == "EUR"
    assert migrated_job.exchange_rates["EUR"] == 1.0


def test_project_v3_round_trips_job_and_purchase_cost_fields(tmp_path):
    part = Part(name="plate", outer=rectangle(20, 10), material="Steel", thickness=2)
    sheet = Sheet(name="stock", outer=rectangle(60, 40), material="Steel", thickness=2,
                  currency="EUR", unit_cost=40, additional_cost=2.5)
    job = ProductionJob(material="Steel", thickness=2, currency="USD",
                        exchange_rates={"EUR": 1.08}, purchasing_overhead_percent=4)
    path = tmp_path / "v3.nestproj"
    save_project(path, [part], [sheet], {"job": job.__dict__})
    loaded_parts, loaded_sheets, settings, _ = load_project(path)
    assert loaded_parts[0].material == "Steel" and loaded_parts[0].thickness == 2
    assert loaded_sheets[0].currency == "EUR"
    assert loaded_sheets[0].unit_cost == 40
    assert loaded_sheets[0].additional_cost == pytest.approx(2.5)
    assert ProductionJob(**settings["job"]).exchange_rates["EUR"] == pytest.approx(1.08)
    assert settings["job"]["purchasing_overhead_percent"] == 4


def test_material_type_currency_and_thickness_inputs_are_validated():
    with pytest.raises(ValueError, match="Material"):
        Part(outer=rectangle(10, 10), material=" ")
    with pytest.raises(ValueError, match="thickness"):
        Sheet(outer=rectangle(20, 20), thickness=0)
    with pytest.raises(ValueError, match="Currency"):
        Sheet(outer=rectangle(20, 20), currency="US")
    with pytest.raises(ValueError, match="exchange rate"):
        ProductionJob(exchange_rates={"EUR": -1})
    with pytest.raises(ValueError, match="quantity"):
        Sheet(outer=rectangle(20, 20), quantity=-1)
