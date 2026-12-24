from nestingstudio.geometry import rectangle
from nestingstudio.models import Part, Sheet
from nestingstudio.nesting import SolverConfig
from nestingstudio.progressive import validate_candidate
from nestingstudio.project_io import load_project, save_project
from nestingstudio.stock_selection import StockSelectionOptions, _combination_counts, select_stock


def _job():
    parts = [Part(name="plate", outer=rectangle(45, 35), quantity=2, allow_rotation=False)]
    config = SolverConfig(candidate_grid=3, max_candidates=80, max_rotation_candidates=1)
    return parts, config


def test_selection_mixes_stock_sizes_and_never_exceeds_available_quantities():
    parts = [
        Part(name="large plate", outer=rectangle(60, 30), quantity=1, allow_rotation=False),
        Part(name="small plate", outer=rectangle(45, 30), quantity=1, allow_rotation=False),
    ]
    config = SolverConfig(candidate_grid=3, max_candidates=80, max_rotation_candidates=1)
    catalog = [
        Sheet(name="small", outer=rectangle(50, 35), quantity=1, unit_cost=30),
        Sheet(name="large", outer=rectangle(65, 35), quantity=1, unit_cost=55),
    ]
    result = select_stock(parts, catalog, config, StockSelectionOptions(max_combinations=8, iterations_per_combination=1))
    assert not result.unplaced
    used = result.parameters["stock_selection"]["used_quantities"]
    selected = [Sheet(**{**sheet.__dict__, "quantity": used[sheet.id]}) for sheet in catalog if used.get(sheet.id, 0)]
    assert validate_candidate(parts, selected, result, config)
    assert used == {catalog[0].id: 1, catalog[1].id: 1}
    assert all(used[sheet.id] <= sheet.quantity for sheet in catalog)
    assert result.parameters["stock_selection"]["cost"] == 85


def test_minimum_cost_uses_less_expensive_feasible_stock():
    parts, config = _job()
    catalog = [
        Sheet(name="cheap", outer=rectangle(50, 40), quantity=2, unit_cost=10),
        Sheet(name="premium", outer=rectangle(100, 45), quantity=2, unit_cost=50),
    ]
    result = select_stock(parts, catalog, config, StockSelectionOptions(
        objective="minimum_cost", max_combinations=20, iterations_per_combination=1,
    ))
    assert not result.unplaced
    assert result.parameters["stock_selection"]["cost"] == 20
    assert result.parameters["stock_selection"]["used_quantities"] == {catalog[0].id: 2}


def test_inventory_limits_and_unpriced_stock_are_reported_honestly():
    parts, config = _job()
    catalog = [Sheet(name="only one", outer=rectangle(50, 40), quantity=1)]
    result = select_stock(parts, catalog, config, StockSelectionOptions(max_combinations=4, iterations_per_combination=1))
    assert len(result.placements) == 1
    assert len(result.unplaced) == 1
    assert result.parameters["stock_selection"]["cost"] is None
    assert result.parameters["stock_selection"]["complete"] is False
    assert validate_candidate(parts, catalog, result, config)


def test_irregular_remnant_with_exclusion_is_nested_and_prioritized():
    parts = [Part(name="small", outer=rectangle(12, 10), quantity=1, allow_rotation=False)]
    remnant = Sheet(name="offcut", outer=[(0, 0), (30, 0), (28, 20), (0, 18)],
                    exclusions=[[(0, 0), (5, 0), (5, 5), (0, 5)]], quantity=1,
                    source="remnant:dxf")
    raw = Sheet(name="raw", outer=rectangle(40, 30), quantity=1, unit_cost=20)
    config = SolverConfig(candidate_grid=3, max_candidates=80, max_rotation_candidates=1)
    result = select_stock(parts, [remnant, raw], config, StockSelectionOptions(
        prefer_remnants=True, max_combinations=8, iterations_per_combination=1,
    ))
    assert not result.unplaced
    assert result.parameters["stock_selection"]["used_quantities"] == {remnant.id: 1}
    assert result.parameters["stock_selection"]["remnant_sheets"] == 1
    assert validate_candidate(parts, [remnant, raw], result, config)


def test_impossible_job_is_explicit_and_deterministic():
    parts, config = _job()
    catalog = [Sheet(name="too small", outer=rectangle(10, 10), quantity=3)]
    options = StockSelectionOptions(max_combinations=8, iterations_per_combination=1, random_seed=31)
    first = select_stock(parts, catalog, config, options)
    second = select_stock(parts, catalog, config, options)
    assert first.unplaced and not first.parameters["stock_selection"]["complete"]
    assert first.parameters["stock_selection"]["used_quantities"] == {}
    assert [(p.sheet_id, p.rotation, p.outer) for p in first.placements] == [(p.sheet_id, p.rotation, p.outer) for p in second.placements]


def test_incompatible_material_stock_is_not_mixed():
    parts = [
        Part(name="wide", outer=rectangle(60, 30), quantity=1, allow_rotation=False),
        Part(name="short", outer=rectangle(45, 30), quantity=1, allow_rotation=False),
    ]
    catalog = [
        Sheet(name="steel-small", outer=rectangle(50, 35), quantity=1, material="Steel", unit_cost=10),
        Sheet(name="aluminum-large", outer=rectangle(65, 35), quantity=1, material="Aluminum", unit_cost=10),
    ]
    result = select_stock(parts, catalog, SolverConfig(candidate_grid=2, max_candidates=50, max_rotation_candidates=1),
                          StockSelectionOptions(max_combinations=8, iterations_per_combination=1))
    assert result.unplaced  # selection cannot manufacture a cross-material combination


def test_accepted_stock_settings_round_trip_in_project(tmp_path):
    parts, _config = _job()
    sheets = [Sheet(name="stock", outer=rectangle(60, 50), quantity=3)]
    settings = {"selected_stock": {sheets[0].id: 2},
                "stock_selection": {"objective": "balanced", "prefer_remnants": True}}
    path = tmp_path / "stock-selection.nestproj"
    save_project(path, parts, sheets, settings)
    loaded_parts, loaded_sheets, loaded_settings, loaded_result = load_project(path)
    assert loaded_settings["selected_stock"] == settings["selected_stock"]
    assert loaded_settings["stock_selection"] == settings["stock_selection"]
    assert loaded_settings["job"]["material"] == "Generic"
    assert loaded_settings["job"]["thickness"] == 1.0
    assert loaded_sheets[0].quantity == 3
    assert loaded_parts[0].id == parts[0].id
    assert loaded_result is None


def test_repeated_layout_mode_is_applied_inside_stock_selection():
    parts = [Part(name="repeat", outer=rectangle(20, 12), quantity=4, allow_rotation=False, material="Steel")]
    sheet = Sheet(name="repeat-stock", outer=rectangle(50, 30), quantity=4, material="Steel", thickness=1)
    config = SolverConfig(candidate_grid=2, max_candidates=50, max_rotation_candidates=1)
    for mode in ("maximum_efficiency", "balanced_repeats", "prefer_repeats"):
        result = select_stock(parts, [sheet], config, StockSelectionOptions(
            max_combinations=1, iterations_per_combination=1, repeated_mode=mode,
            repeat_preference=75, random_seed=23,
        ))
        selected = [Sheet(**{**sheet.__dict__, "quantity": result.parameters["stock_selection"]["used_quantities"][sheet.id]})]
        assert not result.unplaced
        assert validate_candidate(parts, selected, result, config)
        assert result.parameters["repeat_analysis"]["distinct_layout_count"] >= 1


def test_bounded_enumerator_visits_stock_entries_before_multi_sheet_combinations():
    catalog = [Sheet(name=f"stock-{i}", outer=rectangle(20 + i, 10), quantity=1) for i in range(70)]
    combinations = list(_combination_counts(catalog, 64))
    assert len(combinations) == 64
    assert all(sum(vector) == 1 for vector in combinations)
    assert len({next(i for i, count in enumerate(vector) if count) for vector in combinations}) == 64
