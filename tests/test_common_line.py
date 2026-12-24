import math

import pytest
from shapely import affinity
from shapely.geometry import Polygon

from nestingstudio.costing import calculate_quote
from nestingstudio.common_line import analyze_common_lines, shared_outer_edge_length
from nestingstudio.geometry import rectangle
from nestingstudio.models import NestResult, Part, Placement, ProductionJob, Sheet
from nestingstudio.nesting import SolverConfig, nest_parts
from nestingstudio.project_io import load_project, save_project
from nestingstudio.reports import result_summary


def placement(name, outer, *, layer="CUT", color="#45B7D1", dxf_color=7, sheet=0, holes=None):
    return Placement(
        part_id=name,
        part_name=name,
        sheet_id=f"sheet-{sheet}",
        sheet_index=sheet,
        copy_index=1,
        rotation=0.0,
        translation=(0.0, 0.0),
        outer=outer,
        holes=holes or [],
        layer=layer,
        color=color,
        dxf_color=dxf_color,
    )


def test_exact_full_shared_edge_reports_unique_length_and_eligible_pierce_estimate():
    first = placement("A", rectangle(10, 10))
    second = placement("B", [(10, 0), (20, 0), (20, 10), (10, 10)])

    analysis = analyze_common_lines([first, second], tolerance=1e-6)

    assert math.isclose(analysis["shared_length"], 10.0, abs_tol=1e-9)
    assert len(analysis["lines"]) == 1
    assert math.isclose(analysis["estimated_cut_length_savings"], 10.0, abs_tol=1e-9)
    assert analysis["estimated_pierce_savings"] == 1
    assert math.isclose(analysis["estimated_cut_length"], 70.0, abs_tol=1e-9)


def test_shared_edge_scorer_counts_partial_contact_once_and_rejects_overlap():
    first = Polygon(rectangle(10, 10))
    partial = Polygon([(10, 2), (16, 2), (16, 8), (10, 8)])
    overlapping = Polygon([(9, 2), (15, 2), (15, 8), (9, 8)])
    assert math.isclose(shared_outer_edge_length(first, partial, 1e-6), 6.0, abs_tol=1e-9)
    assert shared_outer_edge_length(first, overlapping, 1e-6) == 0.0


def test_shared_edge_scorer_does_not_use_an_interior_hole_boundary():
    parent = Polygon(rectangle(20, 20), [[(6, 6), (14, 6), (14, 14), (6, 14)]])
    # Place a small shape in the void; it is disjoint from material but its
    # boundary is not an external contour shared-cut candidate.
    child = Polygon([(6, 6), (14, 6), (14, 14), (6, 14)])
    assert shared_outer_edge_length(parent, child, 1e-6) == 0.0


def test_partial_collinear_overlap_counts_only_the_shared_segment():
    first = placement("A", rectangle(10, 10))
    second = placement("B", [(10, 2), (16, 2), (16, 8), (10, 8)])

    analysis = analyze_common_lines([first, second], tolerance=1e-6)

    assert math.isclose(analysis["shared_length"], 6.0, abs_tol=1e-9)
    assert analysis["estimated_pierce_savings"] == 0


def test_near_collinear_rotated_irregular_edges_use_configured_tolerance():
    concave = [(0, 0), (10, 0), (10, 6), (6, 6), (6, 10), (0, 10)]
    adjacent = [(10.00005, 0), (16, 0), (16, 6), (10.00005, 6)]
    rotated = []
    for part in (placement("A", concave), placement("B", adjacent)):
        shape = affinity.rotate(Polygon(part.outer), 37, origin=(0, 0))
        rotated.append(placement(part.part_name, list(shape.exterior.coords)[:-1]))

    analysis = analyze_common_lines(rotated, tolerance=1e-4)
    too_strict = analyze_common_lines(rotated, tolerance=1e-6)

    assert analysis["shared_length"] == 0.0
    assert math.isclose(sum(line["length"] for line in analysis["near_collinear_candidates"]), 6.0, abs_tol=1e-3)
    assert analysis["estimated_cut_length_savings"] == 0.0
    assert too_strict["shared_length"] == 0.0


def test_exact_rotated_full_edge_is_counted_once():
    source = [rectangle(10, 10), [(10, 0), (20, 0), (20, 10), (10, 10)]]
    rotated = [
        list(affinity.rotate(Polygon(loop), 31, origin=(0, 0)).exterior.coords)[:-1]
        for loop in source
    ]
    analysis = analyze_common_lines(
        [placement("A", rotated[0]), placement("B", rotated[1])], tolerance=1e-6
    )
    assert math.isclose(analysis["shared_length"], 10.0, abs_tol=1e-8)
    assert len(analysis["lines"]) == 1


def test_incompatible_layer_color_sheet_or_overlapping_geometry_is_ignored():
    base = placement("A", rectangle(10, 10))
    other_layer = placement("B", [(10, 0), (20, 0), (20, 10), (10, 10)], layer="ETCH")
    other_color = placement("C", [(10, 0), (20, 0), (20, 10), (10, 10)], dxf_color=3)
    other_sheet = placement("D", [(10, 0), (20, 0), (20, 10), (10, 10)], sheet=1)
    overlapping = placement("E", [(9.5, 0), (19.5, 0), (19.5, 10), (9.5, 10)])

    analysis = analyze_common_lines([base, other_layer, other_color, other_sheet, overlapping], tolerance=1e-6)

    assert analysis["shared_length"] == 0.0
    assert analysis["lines"] == []


def test_common_line_tolerance_must_be_finite():
    with pytest.raises(ValueError, match="finite"):
        analyze_common_lines([], tolerance=float("inf"))


def test_opt_in_common_line_metrics_reach_reports_and_do_not_change_placements():
    parts = [
        Part(name="A", outer=rectangle(20, 10), quantity=1, allow_rotation=False),
        Part(name="B", outer=rectangle(20, 10), quantity=1, allow_rotation=False),
    ]
    config = SolverConfig(common_line_enabled=True, common_line_tolerance=0.01, candidate_grid=8)
    result = nest_parts(parts, [Sheet(name="Tight", outer=rectangle(40, 10))], config)

    assert result.placed_count == 2
    analysis = result.parameters["common_line_analysis"]
    assert math.isclose(analysis["shared_length"], 10.0, abs_tol=1e-7)
    summary = result_summary(parts, result)
    assert math.isclose(summary["estimated_cut_length_savings"], 10.0, abs_tol=1e-7)
    assert summary["estimated_pierce_savings"] == 1

    disabled = nest_parts(parts, [Sheet(name="Tight", outer=rectangle(40, 10))], SolverConfig(candidate_grid=8))
    assert "common_line_analysis" not in disabled.parameters


def test_active_optimizer_changes_concave_placement_and_beats_analysis_only(tmp_path):
    concave = [(0, 0), (24, 0), (24, 5), (10, 5), (10, 20), (0, 20)]
    parts = [Part(name="L bracket", outer=concave, allow_rotation=False),
             Part(name="Patch", outer=rectangle(8, 8), allow_rotation=False)]
    stock = [Sheet(outer=rectangle(60, 40))]
    analysis_config = SolverConfig(candidate_grid=10, common_line_enabled=True)
    active_config = SolverConfig(candidate_grid=10, common_line_optimization=True,
                                 common_line_objective="shared_cut")
    conventional = nest_parts(parts, stock, analysis_config)
    optimized = nest_parts(parts, stock, active_config)
    assert optimized.placed_count == conventional.placed_count == 2
    assert optimized.parameters["common_line_optimization_result"]["validation_passed"] is True
    assert optimized.parameters["common_line_optimization_result"]["selected_layout"] == "common_line_optimized"
    assert optimized.parameters["common_line_analysis"]["shared_length"] > conventional.parameters["common_line_analysis"]["shared_length"]
    from nestingstudio.progressive import validate_candidate
    assert validate_candidate(parts, stock, optimized, active_config)
    summary = result_summary(parts, optimized)
    comparison = summary["common_line_optimization"]
    assert comparison["baseline_cut_length"] > comparison["optimized_candidate_cut_length"]
    assert comparison["estimated_distance_savings"] > 0
    quote = calculate_quote(parts, optimized, job=ProductionJob(material="Generic", thickness=1), stock_catalog=stock)
    assert quote["common_line_optimization"]["enabled"] is True
    project = tmp_path / "active-common-line.nestproj"
    save_project(project, parts, stock, {"solver": active_config.__dict__}, optimized)
    _parts, _sheets, settings, restored = load_project(project)
    assert settings["solver"]["common_line_optimization"] is True
    assert restored.parameters["common_line_optimization_result"]["estimated_distance_savings"] == 11.0


def test_optimizer_keeps_conventional_layout_when_spacing_prevents_shared_contact():
    concave = [(0, 0), (24, 0), (24, 5), (10, 5), (10, 20), (0, 20)]
    parts = [Part(name="L bracket", outer=concave, allow_rotation=False, layer="CUT"),
             Part(name="Patch", outer=rectangle(8, 8), allow_rotation=False, layer="ETCH")]
    stock = [Sheet(outer=rectangle(60, 40))]
    conventional = nest_parts(parts, stock, SolverConfig(candidate_grid=10, spacing=0.5,
                                common_line_enabled=True))
    active = nest_parts(parts, stock, SolverConfig(candidate_grid=10, spacing=0.5,
                          common_line_optimization=True, common_line_objective="shared_cut"))
    signature = lambda result: [(p.rotation, p.translation, p.outer) for p in result.placements]
    assert active.parameters["common_line_optimization_result"]["selected_layout"] == "conventional"
    assert active.parameters["common_line_analysis"]["shared_length"] == 0.0
    assert signature(active) == signature(conventional)


def test_active_optimizer_handles_rotated_concave_parts_with_exact_validation():
    from nestingstudio.progressive import validate_candidate
    concave = [(0, 0), (24, 0), (24, 5), (10, 5), (10, 20), (0, 20)]
    parts = [Part(name="Rotated L", outer=concave, rotation_angles=[37]),
             Part(name="Rotated patch", outer=rectangle(8, 8), rotation_angles=[37])]
    stock = [Sheet(outer=rectangle(80, 60))]
    config = SolverConfig(candidate_grid=12, rotation_step=37,
                          common_line_optimization=True, common_line_objective="shared_cut")
    result = nest_parts(parts, stock, config)
    assert result.placed_count == 2
    assert all(placement.rotation == 37 for placement in result.placements)
    assert result.parameters["common_line_analysis"]["shared_length"] > 0
    assert validate_candidate(parts, stock, result, config)
