import math

from shapely.geometry import Point as ShapelyPoint

from nestingstudio.geometry import polygon_to_shapely, rectangle
from nestingstudio.models import Part, Sheet
from nestingstudio.nesting import (
    SolverConfig, _convex_decomposition_cached, _nfp_contact_translations,
    _nfp_forbidden_translations, _nearby_placed, _index_placed,
    _SheetState, nest_parts,
)
from nestingstudio.progressive import validate_candidate


def test_rectangle_nfp_contains_exact_collision_translation_region():
    fixed = polygon_to_shapely(rectangle(20, 10))
    moving = polygon_to_shapely(rectangle(6, 4))

    forbidden = _nfp_forbidden_translations(fixed, moving)

    assert forbidden.geom_type == "Polygon"
    assert forbidden.bounds == (-6.0, -4.0, 20.0, 10.0)
    # Interior translations overlap; the boundary represents exact contact.
    assert forbidden.contains(ShapelyPoint(-5.999, 0))
    assert forbidden.boundary.distance(ShapelyPoint(-6.0, 0)) <= 1e-9
    assert not forbidden.contains(ShapelyPoint(-6.001, 0))


def test_translating_both_polygons_shifts_forbidden_translation_region_by_difference():
    fixed = polygon_to_shapely([(x + 70, y + 25) for x, y in rectangle(20, 10)])
    moving = polygon_to_shapely([(x + 13, y + 6) for x, y in rectangle(6, 4)])
    forbidden = _nfp_forbidden_translations(fixed, moving)
    assert forbidden.bounds == (-6 + 70 - 13, -4 + 25 - 6, 20 + 70 - 13, 10 + 25 - 6)


def test_nfp_cache_reuses_identical_shapes_at_different_sheet_positions():
    sheet = Sheet(name="Stock", outer=rectangle(120, 80))
    usable = polygon_to_shapely(sheet.outer)
    state = _SheetState(sheet=sheet, index=0, usable=usable)
    base = polygon_to_shapely(rectangle(8, 6))
    config = SolverConfig(nfp_time_budget_seconds=10)
    state.placed_geometries = [polygon_to_shapely([(x + 10, y + 10) for x, y in rectangle(20, 12)])]
    first = _nfp_contact_translations(base, usable, state, config)
    assert first and len(state.nfp_cache) == 1
    state.placed_geometries = [polygon_to_shapely([(x + 60, y + 25) for x, y in rectangle(20, 12)])]
    second = _nfp_contact_translations(base, usable, state, config)
    assert second and len(state.nfp_cache) == 1


def test_nfp_contact_collection_stays_within_configured_memory_budget():
    sheet = Sheet(name="Stock", outer=rectangle(100, 80))
    usable = polygon_to_shapely(sheet.outer)
    state = _SheetState(sheet=sheet, index=0, usable=usable)
    contacts = _nfp_contact_translations(
        polygon_to_shapely(rectangle(20, 10)), usable, state,
        SolverConfig(nfp_contact_limit=3),
    )
    assert 0 < len(contacts) <= 3
    assert contacts == sorted(contacts, key=lambda point: (point[1], point[0]))


def test_nfp_search_places_concave_parts_without_overlap_or_exclusion_collision():
    concave = [(0, 0), (30, 0), (30, 10), (12, 10), (12, 30), (0, 30)]
    part = Part(name="L bracket", outer=concave, quantity=3, allow_rotation=False)
    sheet = Sheet(
        name="Stock",
        outer=rectangle(100, 60),
        exclusions=[[(44, 0), (56, 0), (56, 60), (44, 60)]],
    )

    result = nest_parts([part], [sheet], SolverConfig(candidate_strategy="nfp", spacing=1.0))

    assert result.placed_count >= 2
    assert result.parameters["candidate_strategy"] == "nfp"
    usable = polygon_to_shapely(sheet.outer).difference(polygon_to_shapely(sheet.exclusions[0]))
    placements = [polygon_to_shapely(item.outer, item.holes) for item in result.placements]
    assert all(usable.buffer(1e-7).covers(placed) for placed in placements)
    for index, first in enumerate(placements):
        for second in placements[index + 1 :]:
            assert first.intersection(second).area <= 1e-7
            assert first.distance(second) >= 1.0 - 1e-7


def test_nfp_search_is_repeatable_for_fixed_inputs():
    part = Part(name="Plate", outer=rectangle(20, 10), quantity=4, allow_rotation=False)
    sheet = Sheet(name="Stock", outer=rectangle(60, 40))

    first = nest_parts([part], [sheet], SolverConfig(candidate_strategy="nfp"))
    second = nest_parts([part], [sheet], SolverConfig(candidate_strategy="nfp"))

    first_geometry = [(item.rotation, item.outer) for item in first.placements]
    second_geometry = [(item.rotation, item.outer) for item in second.placements]
    assert first_geometry == second_geometry
    assert first.utilization == second.utilization


def test_nfp_budget_timeout_continues_current_and_remaining_parts_with_legacy():
    part = Part(name="Concave", outer=[(0, 0), (30, 0), (30, 10), (12, 10), (12, 30), (0, 30)], quantity=4)
    sheet = Sheet(name="Stock", outer=rectangle(100, 60))
    limited = nest_parts([part], [sheet], SolverConfig(nfp_time_budget_seconds=1e-12))
    legacy = nest_parts([part], [sheet], SolverConfig(candidate_strategy="legacy"))

    assert limited.parameters["requested_candidate_strategy"] == "nfp"
    assert limited.parameters["candidate_strategy"] == "legacy"
    assert "budget exceeded" in limited.parameters["nfp_fallback"]
    assert limited.placed_count == legacy.placed_count
    assert limited.unplaced == legacy.unplaced
    assert [(p.sheet_index, p.rotation, p.outer) for p in limited.placements] == [
        (p.sheet_index, p.rotation, p.outer) for p in legacy.placements
    ]


def test_zero_nfp_budget_uses_legacy_without_running_nfp():
    part = Part(name="Plate", outer=rectangle(20, 10), quantity=2, allow_rotation=False)
    sheet = Sheet(name="Stock", outer=rectangle(60, 40))
    result = nest_parts([part], [sheet], SolverConfig(nfp_time_budget_seconds=0))
    assert result.parameters["candidate_strategy"] == "legacy"
    assert result.parameters["nfp_fallback"] == "zero time budget"
    assert result.placed_count == 2


def test_convex_pair_budget_falls_back_before_configuration_space_explosion():
    part = Part(name="Concave", outer=[(0, 0), (30, 0), (30, 10), (12, 10), (12, 30), (0, 30)], quantity=2)
    sheet = Sheet(name="Stock", outer=rectangle(100, 60))
    result = nest_parts([part], [sheet], SolverConfig(nfp_max_convex_pairs=0, nfp_time_budget_seconds=10))
    assert result.parameters["candidate_strategy"] == "legacy"
    assert "pair budget exceeded" in result.parameters["nfp_fallback"]
    assert result.placed_count == 2


def test_convex_decomposition_cache_reuses_triangulation():
    concave = polygon_to_shapely([(0, 0), (30, 0), (30, 10), (12, 10), (12, 30), (0, 30)])
    _convex_decomposition_cached.cache_clear()
    first = _convex_decomposition_cached(bytes(concave.wkb))
    second = _convex_decomposition_cached(bytes(concave.wkb))
    assert len(first) > 1
    assert first is second
    assert _convex_decomposition_cached.cache_info().hits == 1


def test_spatial_index_keeps_only_geometries_whose_bounds_can_conflict():
    geometries = [polygon_to_shapely([(x + tx, y) for x, y in rectangle(10, 10)])
                  for tx in range(0, 500, 20)]
    state = _SheetState(sheet=Sheet(name="Stock", outer=rectangle(600, 100)), index=0,
                        usable=polygon_to_shapely(rectangle(600, 100)), placed_geometries=geometries)
    _index_placed(state)
    candidate = polygon_to_shapely([(x + 19, y + 1) for x, y in rectangle(8, 8)])
    nearby = _nearby_placed(state, candidate, spacing=2)
    assert len(nearby) == 1
    assert nearby[0].equals(geometries[1])


def test_small_placement_sets_use_full_exact_collision_scan():
    existing = polygon_to_shapely(rectangle(10, 10))
    state = _SheetState(sheet=Sheet(name="Stock", outer=rectangle(100, 100)), index=0,
                        usable=polygon_to_shapely(rectangle(100, 100)), placed_geometries=[existing])
    _index_placed(state)
    assert _nearby_placed(state, polygon_to_shapely(rectangle(5, 5)), 0) == [existing]


def test_high_vertex_scalloped_parts_trigger_bounded_fallback_and_remain_valid():
    outer = [
        (30 + (30 if index % 2 == 0 else 25) * math.cos(2 * math.pi * index / 40),
         30 + (30 if index % 2 == 0 else 25) * math.sin(2 * math.pi * index / 40))
        for index in range(40)
    ]
    part = Part(name="Scalloped flange", outer=outer, quantity=2, allow_rotation=False)
    sheet = Sheet(name="Sheet stock", outer=rectangle(150, 80))
    config = SolverConfig(candidate_strategy="nfp", max_candidates=240, candidate_grid=12,
                         nfp_time_budget_seconds=10)
    result = nest_parts([part], [sheet], config)

    assert result.placed_count == 2
    assert result.parameters["candidate_strategy"] == "legacy"
    assert "pair budget exceeded" in result.parameters["nfp_fallback"]
    assert validate_candidate([part], [sheet], result, config)


def test_spatial_index_path_preserves_exact_validation_for_many_copies():
    part = Part(name="Small tab", outer=rectangle(8, 8), quantity=24, allow_rotation=False)
    sheet = Sheet(name="Large stock", outer=rectangle(100, 60))
    config = SolverConfig(candidate_strategy="nfp", candidate_grid=12, max_candidates=240,
                         nfp_max_candidates=128, nfp_time_budget_seconds=10)
    result = nest_parts([part], [sheet], config)
    assert result.placed_count == 24
    assert validate_candidate([part], [sheet], result, config)

