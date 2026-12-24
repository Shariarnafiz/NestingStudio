from copy import deepcopy

from nestingstudio.geometry import polygon_to_shapely, rectangle
from nestingstudio.models import Part, Sheet
from nestingstudio.nesting import SolverConfig, nest_parts
from nestingstudio.progressive import candidate_signature, validate_candidate
from nestingstudio.project_io import load_project, nest_result_to_dict, nest_result_from_dict, save_project
from nestingstudio.repeated import (
    REPEAT_MODES,
    RepeatedSearchOptions,
    analyze_repeated_layouts,
    layout_fingerprint,
    optimize_repeated_layouts,
    repeated_rank,
    _make_repeated_pattern_candidate,
    _canonical_loop,
)


def _repeatable_job():
    parts = [Part(name="Housing", outer=rectangle(32, 24), quantity=4, allow_rotation=False, material="Steel", thickness=2)]
    sheets = [Sheet(
        name="Stock",
        outer=rectangle(40, 30),
        exclusions=[[(35, 25), (39, 25), (39, 29), (35, 29)]],
        quantity=4,
        material="Steel",
        thickness=2,
    )]
    config = SolverConfig(candidate_grid=4, max_candidates=120, max_rotation_candidates=4)
    return parts, sheets, config


def test_identical_cutting_patterns_are_counted_as_real_reusable_layouts():
    parts, sheets, config = _repeatable_job()
    expanded = [sheet for sheet in sheets for _ in range(sheet.quantity)]
    replicated = _make_repeated_pattern_candidate(
        parts, expanded, config, list(range(4)), "bottom_left", "nfp", 17, None, None
    )
    assert replicated is not None
    assert validate_candidate(parts, sheets, replicated, config)
    assert replicated.parameters["cancelled"] is False
    assert analyze_repeated_layouts(replicated, parts, sheets, config)["groups"][0]["repeat_count"] == 4
    result = optimize_repeated_layouts(
        parts, sheets, config,
        RepeatedSearchOptions(mode="balanced_repeats", repeat_preference=65, max_iterations=4, random_seed=17),
    )
    assert validate_candidate(parts, sheets, result, config)
    analysis = result.parameters["repeat_analysis"]
    assert result.placed_count == 4
    assert len(result.layouts) == 4
    assert analysis["distinct_layout_count"] == 1
    assert analysis["repeat_instances"] == 3
    assert analysis["estimated_setup_reduction_percent"] == 75.0
    assert analysis["groups"][0]["repeat_count"] == 4
    assert analysis["groups"][0]["part_counts"] == {parts[0].id: 1}
    assert result.parameters["repeat_optimization"]["valid_candidates"] > result.parameters["repeat_optimization"]["completed_passes"]


def test_fingerprint_distinguishes_positions_and_manufacturing_constraints():
    parts, sheets, config = _repeatable_job()
    result = nest_parts(parts, sheets, config)
    original = layout_fingerprint(result, 0, parts, sheets, config)
    moved = deepcopy(result)
    placement = moved.placements[0]
    placement.translation = (placement.translation[0] + 1, placement.translation[1])
    placement.outer = [(x + 1, y) for x, y in placement.outer]
    assert layout_fingerprint(moved, 0, parts, sheets, config) != original
    assert layout_fingerprint(result, 1, parts, sheets, config) == original
    assert layout_fingerprint(result, 0, parts, sheets, SolverConfig(spacing=0.5)) != original


def test_canonical_polygon_ring_ignores_start_vertex_and_winding():
    ring = [(0, 0), (5, 0), (5, 4), (2, 6), (0, 4)]
    expected = _canonical_loop(ring, 0, 0)
    assert _canonical_loop(ring[2:] + ring[:2], 0, 0) == expected
    assert _canonical_loop(list(reversed(ring)), 0, 0) == expected


def test_repeat_modes_rank_equal_yield_by_layout_reuse_and_are_deterministic():
    parts, sheets, config = _repeatable_job()
    repeated = nest_parts(parts, sheets, config)
    unique = deepcopy(repeated)
    for offset, placement in enumerate(unique.placements):
        dx = float(offset + 1)
        placement.translation = (placement.translation[0] + dx, placement.translation[1])
        placement.outer = [(x + dx, y) for x, y in placement.outer]
    assert validate_candidate(parts, sheets, repeated, config)
    assert validate_candidate(parts, sheets, unique, config)
    assert analyze_repeated_layouts(repeated, parts, sheets, config)["distinct_layout_count"] == 1
    assert analyze_repeated_layouts(unique, parts, sheets, config)["distinct_layout_count"] == 4
    for mode in REPEAT_MODES:
        assert repeated_rank(repeated, parts, sheets, config, mode, 70) < repeated_rank(
            unique, parts, sheets, config, mode, 70
        )
        first = optimize_repeated_layouts(
            parts, sheets, config,
            RepeatedSearchOptions(mode=mode, repeat_preference=70, max_iterations=4, random_seed=22),
        )
        second = optimize_repeated_layouts(
            parts, sheets, config,
            RepeatedSearchOptions(mode=mode, repeat_preference=70, max_iterations=4, random_seed=22),
        )
        assert validate_candidate(parts, sheets, first, config)
        assert candidate_signature(first) == candidate_signature(second)
        assert first.parameters["repeat_optimization"]["mode"] == mode
        assert first.parameters["repeat_optimization"]["completed_passes"] == 4


def test_translation_equivalent_sheet_origins_can_reuse_the_same_pattern():
    parts = [Part(name="Housing", outer=rectangle(32, 24), quantity=2, allow_rotation=False, material="Steel")]
    sheets = [
        Sheet(name="Stock A", outer=rectangle(40, 30), material="Steel"),
        Sheet(name="Stock B", outer=[(100, 50), (140, 50), (140, 80), (100, 80)], material="steel"),
    ]
    config = SolverConfig(candidate_grid=4, max_candidates=120)
    result = nest_parts(parts, sheets, config)
    assert validate_candidate(parts, sheets, result, config)
    analysis = analyze_repeated_layouts(result, parts, sheets, config)
    assert analysis["distinct_layout_count"] == 1
    assert analysis["groups"][0]["repeat_count"] == 2


def test_mixed_quantities_multiple_sheets_are_preserved_and_validated():
    parts = [
        Part(name="Main panel", outer=rectangle(30, 18), quantity=3, allow_rotation=False, material="Steel"),
        Part(name="Clip", outer=rectangle(8, 7), quantity=5, allow_rotation=False, material="Steel"),
    ]
    sheets = [
        Sheet(name="Stock A", outer=rectangle(45, 30), quantity=3, material="Steel"),
        Sheet(name="Stock B", outer=rectangle(45, 30), quantity=2, material="Steel"),
    ]
    config = SolverConfig(candidate_grid=4, max_candidates=120, parts_in_parts=False)
    result = optimize_repeated_layouts(
        parts, sheets, config,
        RepeatedSearchOptions(mode="prefer_repeats", repeat_preference=85, max_iterations=2, random_seed=5),
    )
    assert validate_candidate(parts, sheets, result, config)
    assert result.placed_count + len(result.unplaced) == sum(part.quantity for part in parts)
    for part in parts:
        assert sum(item.part_id == part.id for item in result.placements) <= part.quantity
    assert sum(group["repeat_count"] for group in result.parameters["repeat_analysis"]["groups"]) == len(result.layouts)
    assert len(result.layouts) <= sum(sheet.quantity for sheet in sheets)


def test_expired_search_budget_returns_a_valid_baseline_layout():
    parts, sheets, config = _repeatable_job()
    result = optimize_repeated_layouts(
        parts, sheets, config,
        RepeatedSearchOptions(mode="prefer_repeats", max_iterations=4,
                              time_limit_seconds=0, random_seed=17),
    )

    assert validate_candidate(parts, sheets, result, config)
    assert result.placed_count == 4
    assert result.unplaced == []
    assert result.parameters["repeat_optimization"]["baseline_fallback"] is True
    assert result.parameters["repeat_optimization"]["valid_candidates"] == 0


def test_repeated_pattern_decrements_quantities_and_nests_remainder():
    parts = [
        Part(name="Housing", outer=rectangle(32, 24), quantity=5, allow_rotation=False, material="Steel"),
        Part(name="Clip", outer=rectangle(8, 7), quantity=5, allow_rotation=False, material="Steel"),
    ]
    sheets = [Sheet(name="Stock", outer=rectangle(40, 30), quantity=4, material="Steel")]
    expanded = [sheets[0] for _ in range(4)]
    config = SolverConfig(candidate_grid=4, max_candidates=120, parts_in_parts=False)
    result = _make_repeated_pattern_candidate(
        parts, expanded, config, [0, 1, 2, 3], "bottom_left", "nfp", 1, None, None
    )
    assert result is not None
    assert validate_candidate(parts, sheets, result, config)
    assert result.placed_count == 9
    assert len(result.unplaced) == 1
    counts = {part.id: sum(item.part_id == part.id for item in result.placements) for part in parts}
    assert counts == {parts[0].id: 4, parts[1].id: 5}
    assert sorted(item.copy_index for item in result.placements if item.part_id == parts[0].id) == [1, 2, 3, 4]
    assert any(group["repeat_count"] == 2 for group in analyze_repeated_layouts(result, parts, sheets, config)["groups"])


def test_repeat_pattern_does_not_clone_mixed_priorities():
    parts = [
        Part(name="Urgent", outer=rectangle(20, 20), quantity=1, priority=10, allow_rotation=False),
        Part(name="Standard", outer=rectangle(20, 20), quantity=1, priority=0, allow_rotation=False),
    ]
    sheets = [Sheet(name="Stock", outer=rectangle(45, 25), quantity=2)]
    config = SolverConfig(candidate_grid=4, max_candidates=120, parts_in_parts=False)
    candidate = _make_repeated_pattern_candidate(
        parts, [sheets[0], sheets[0]], config, [0, 1], "bottom_left", "nfp", 0, None, None
    )
    assert candidate is None


def test_rotated_concave_parts_keep_rotation_and_geometry_constraints():
    l_shape = [(0, 0), (27, 0), (27, 9), (11, 9), (11, 23), (0, 23)]
    parts = [Part(
        name="Rotated bracket",
        outer=l_shape,
        quantity=2,
        rotation_step=90,
        rotation_angles=[90, 270],
        grain_angle=90,
        tilt_tolerance=0,
    )]
    sheets = [Sheet(name="Irregular stock", outer=[(0, 0), (24, 0), (24, 30), (2, 28)], quantity=2)]
    config = SolverConfig(candidate_grid=5, max_candidates=180, max_rotation_candidates=4)
    result = optimize_repeated_layouts(
        parts, sheets, config,
        RepeatedSearchOptions(mode="balanced_repeats", repeat_preference=60, max_iterations=2, random_seed=12),
    )
    assert validate_candidate(parts, sheets, result, config)
    assert all(round(item.rotation) % 90 == 0 for item in result.placements)
    assert all(round(item.rotation) % 180 == 90 for item in result.placements)
    assert result.placed_count == 2
    assert all(polygon_to_shapely(item.outer, item.holes).is_valid for item in result.placements)


def test_incompatible_material_stock_catalog_is_rejected_for_a_job():
    parts = [Part(name="Panel", outer=rectangle(35, 25), quantity=2, allow_rotation=False, material="Steel")]
    sheets = [
        Sheet(name="Steel", outer=rectangle(40, 30), material="Steel"),
        Sheet(name="Aluminum", outer=rectangle(40, 30), material="Aluminum"),
    ]
    config = SolverConfig(candidate_grid=4, max_candidates=120)
    import pytest
    with pytest.raises(ValueError, match="Aluminum"):
        optimize_repeated_layouts(
            parts, sheets, config,
            RepeatedSearchOptions(mode="prefer_repeats", repeat_preference=100, max_iterations=1),
        )


def test_repeated_metadata_and_settings_round_trip_in_project(tmp_path):
    parts, sheets, config = _repeatable_job()
    result = optimize_repeated_layouts(
        parts, sheets, config,
        RepeatedSearchOptions(mode="prefer_repeats", repeat_preference=80, max_iterations=1),
    )
    settings = {
        "progressive": {"repeated_mode": "prefer_repeats", "repeat_preference": 80},
        "repeat_analysis": result.parameters["repeat_analysis"],
    }
    path = tmp_path / "repeated.nestproj"
    save_project(path, parts, sheets, settings, result)
    loaded_parts, loaded_sheets, loaded_settings, loaded_result = load_project(path)
    assert loaded_result is not None
    assert loaded_settings["progressive"]["repeated_mode"] == "prefer_repeats"
    restored = nest_result_from_dict(nest_result_to_dict(loaded_result))
    assert restored is not None
    assert validate_candidate(loaded_parts, loaded_sheets, restored, config)
    assert restored.parameters["repeat_analysis"]["distinct_layout_count"] == 1
