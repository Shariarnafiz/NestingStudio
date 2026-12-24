from math import isclose

from shapely.geometry import Polygon as ShapelyPolygon

from nestingstudio.geometry import centroid, polygon_to_shapely, rectangle, ring, transform_polygon
from nestingstudio.models import Part, Sheet
from nestingstudio.nesting import SolverConfig, _rotations, nest_parts
from nestingstudio.progressive import validate_candidate
from nestingstudio.remnants import extract_remnant_sheets


def test_rotation_constraints_support_presets_and_sub_degree_steps():
    assert _rotations(Part(outer=rectangle(20, 10), rotation_step=90), 15) == [0.0, 90.0, 180.0, 270.0]
    fine = _rotations(Part(outer=rectangle(20, 10), rotation_step=0.5), 15)
    assert len(fine) == 720
    assert fine[1] == 0.5
    assert _rotations(Part(outer=rectangle(20, 10), rotation_angles=[0, 180]), 15) == [0.0, 180.0]
    constrained = Part(outer=rectangle(20, 10), rotation_angles=[0, 45, 90], grain_angle=0, tilt_tolerance=1)
    assert _rotations(constrained, 15) == [0.0]


def test_grain_tolerance_wraparound_and_allowed_angles_intersection():
    part = Part(
        outer=rectangle(20, 10),
        rotation_angles=[0, 1, 45, 179, 180, 359],
        grain_angle=0,
        tilt_tolerance=1,
    )
    assert _rotations(part, 15) == [0.0, 1.0, 179.0, 180.0, 359.0]

    impossible = Part(outer=rectangle(20, 10), rotation_angles=[45], grain_angle=0, tilt_tolerance=0)
    assert _rotations(impossible, 15) == []
    assert nest_parts([impossible], [Sheet(outer=rectangle(100, 100))]).placed_count == 0


def test_rotation_candidate_cap_preserves_full_circle_and_grain_band():
    dense = Part(outer=rectangle(20, 10), rotation_step=0.05)
    samples = _rotations(dense, 15, max_candidates=1800)
    assert len(samples) == 1800
    assert samples[0] == 0.0
    assert isclose(samples[-1], 359.8, abs_tol=1e-7)

    grain_limited = Part(outer=rectangle(20, 10), rotation_step=0.1, grain_angle=270, tilt_tolerance=0.2)
    limited = _rotations(grain_limited, 15, max_candidates=1800)
    assert limited
    assert all(min(abs(angle - 270), abs(angle - 90)) <= 0.2 + 1e-7 for angle in limited)


def test_grain_constraint_applies_when_rotation_is_disabled():
    aligned = Part(outer=rectangle(20, 10), allow_rotation=False, grain_angle=0, tilt_tolerance=0)
    misaligned = Part(outer=rectangle(20, 10), allow_rotation=False, grain_angle=90, tilt_tolerance=0)
    assert _rotations(aligned, 15) == [0.0]
    assert _rotations(misaligned, 15) == []


def test_fine_sampled_rotations_are_checked_against_defects_and_spacing():
    part = Part(name="Fine plate", outer=rectangle(21, 9), quantity=2, rotation_step=7.0)
    sheet = Sheet(
        outer=rectangle(70, 45),
        exclusions=[[(32, 0), (38, 0), (38, 45), (32, 45)]],
    )
    result = nest_parts([part], [sheet], SolverConfig(rotation_step=7.0, spacing=1.5, candidate_grid=12))
    usable = polygon_to_shapely(sheet.outer).difference(polygon_to_shapely(sheet.exclusions[0]))
    placed = [polygon_to_shapely(item.outer, item.holes) for item in result.placements]
    assert result.placed_count == 2
    assert all(usable.buffer(1e-7).covers(shape) for shape in placed)
    assert all(shape.is_valid for shape in placed)
    assert placed[0].distance(placed[1]) >= 1.5 - 1e-7


def test_bounded_angle_refinement_places_at_non_grid_angle_and_is_deterministic():
    part = Part(name="Concave tessellated arc", outer=[(0, 0), (24, 0), (24, 5), (13, 15), (7, 12), (0, 5)],
                rotation_step=90)
    sheet = Sheet(outer=rectangle(42, 30), exclusions=[[(0, 0), (42, 0), (42, 8), (0, 8)]])
    config = SolverConfig(rotation_step=90, candidate_grid=8, continuous_rotation=True,
                          rotation_refinement_tolerance_deg=0.5,
                          rotation_refinement_max_evaluations=30,
                          rotation_refinement_time_budget_seconds=1.0)
    first = nest_parts([part], [sheet], config)
    second = nest_parts([part], [sheet], config)
    assert first.placed_count == 1
    assert first.placements[0].rotation == second.placements[0].rotation
    assert first.placements[0].rotation % 90 != 0
    shape = polygon_to_shapely(first.placements[0].outer, first.placements[0].holes)
    usable = polygon_to_shapely(sheet.outer).difference(polygon_to_shapely(sheet.exclusions[0]))
    assert shape.is_valid and usable.buffer(config.geometry_tolerance).covers(shape)
    assert validate_candidate([part], [sheet], first, config)


def test_fine_angle_refinement_respects_narrow_intervals_grain_and_exclusions():
    part = Part(name="Narrow-fit part", outer=rectangle(23, 11), rotation_step=90,
                rotation_intervals=[(13.0, 13.2)], grain_angle=13.1, tilt_tolerance=0.15)
    sheet = Sheet(outer=rectangle(42, 34), exclusions=[[(0, 0), (42, 0), (42, 9), (0, 9)]])
    result = nest_parts([part], [sheet], SolverConfig(rotation_step=90, candidate_grid=8,
                           continuous_rotation=True, rotation_refinement_tolerance_deg=0.02,
                           rotation_refinement_time_budget_seconds=1.0))
    assert result.placed_count == 1
    assert 13 <= result.placements[0].rotation <= 13.2
    assert abs(result.placements[0].rotation - 13.1) <= 0.15


def test_discrete_mode_does_not_emit_non_sampled_angles_even_when_continuous_supported():
    part = Part(name="Discrete", outer=rectangle(12, 6), rotation_step=90)
    result = nest_parts([part], [Sheet(outer=rectangle(40, 30))],
                        SolverConfig(rotation_step=90, continuous_rotation=False))
    assert result.placements[0].rotation in {0.0, 90.0, 180.0, 270.0}


def test_refined_rotations_keep_holes_clearance_and_defect_constraints():
    ring_outer, ring_holes = ring(20, 8, segments=48)
    part = Part(name="Grained ring", outer=ring_outer, holes=ring_holes, quantity=2,
                rotation_step=45, grain_angle=22.0, tilt_tolerance=5.0)
    sheet = Sheet(outer=rectangle(100, 48), exclusions=[[(48, 0), (52, 0), (52, 48), (48, 48)]])
    config = SolverConfig(rotation_step=45, candidate_grid=10, spacing=1.25,
                          continuous_rotation=True, rotation_refinement_tolerance_deg=0.5,
                          rotation_refinement_time_budget_seconds=0.5)
    result = nest_parts([part], [sheet], config)
    assert result.placed_count == 2
    shapes = [polygon_to_shapely(item.outer, item.holes) for item in result.placements]
    usable = polygon_to_shapely(sheet.outer).difference(polygon_to_shapely(sheet.exclusions[0]))
    assert all(shape.is_valid and usable.buffer(config.geometry_tolerance).covers(shape) for shape in shapes)
    assert shapes[0].distance(shapes[1]) >= config.spacing - config.geometry_tolerance
    for placement in result.placements:
        angle = placement.rotation
        assert abs(((angle - 22.0 + 180) % 360) - 180) <= 5.0 + 1e-7 or abs(((angle - 202.0 + 180) % 360) - 180) <= 5.0 + 1e-7


def test_concave_part_fits_irregular_sheet_while_avoiding_exclusion():
    concave = [(0, 0), (30, 0), (30, 10), (12, 10), (12, 30), (0, 30)]
    irregular_sheet = [(0, 0), (100, 0), (100, 60), (70, 60), (55, 48), (0, 48)]
    exclusion = [(42, 8), (62, 8), (62, 28), (42, 28)]
    part = Part(name="Concave", outer=concave, allow_rotation=False)
    sheet = Sheet(name="Irregular", outer=irregular_sheet, exclusions=[exclusion])

    result = nest_parts([part], [sheet], SolverConfig(spacing=1.0, candidate_grid=30))

    assert result.placed_count == 1
    placed = polygon_to_shapely(result.placements[0].outer)
    usable = polygon_to_shapely(irregular_sheet).difference(polygon_to_shapely(exclusion))
    assert usable.covers(placed)
    assert placed.intersection(polygon_to_shapely(exclusion)).area == 0.0


def test_parts_in_parts_uses_a_real_interior_hole():
    outer, holes = ring(30, 15, segments=64)
    parent = Part(name="Parent", outer=outer, holes=holes, priority=10, allow_rotation=False)
    child = Part(name="Child", outer=rectangle(10, 10), priority=0, allow_rotation=False)
    sheet = Sheet(name="Stock", outer=rectangle(100, 100))

    result = nest_parts([parent, child], [sheet], SolverConfig(candidate_grid=36, spacing=0.0))

    assert result.placed_count == 2
    parent_placement = next(item for item in result.placements if item.part_name == "Parent")
    child_placement = next(item for item in result.placements if item.part_name == "Child")
    parent_shape = polygon_to_shapely(parent_placement.outer, parent_placement.holes)
    child_shape = polygon_to_shapely(child_placement.outer)
    assert parent_shape.intersection(child_shape).area == 0.0
    parent_hole = ShapelyPolygon(parent_placement.holes[0])
    assert parent_hole.covers(child_shape)


def test_parts_in_parts_can_be_disabled_when_only_a_hole_is_available():
    outer, holes = ring(30, 15, segments=64)
    parent = Part(name="Parent", outer=outer, holes=holes, priority=10, allow_rotation=False)
    child = Part(name="Child", outer=rectangle(10, 10), priority=0, allow_rotation=False)
    sheet = Sheet(name="Tight stock", outer=outer)

    result = nest_parts([parent, child], [sheet], SolverConfig(parts_in_parts=False, candidate_grid=36))

    assert result.placed_count == 1
    assert result.unplaced == ["Child"]


def test_holes_rotate_with_their_parent_outer_contour():
    hole = [(5, 1), (8, 1), (8, 4), (5, 4)]
    part = Part(
        name="Offset hole",
        outer=rectangle(40, 20),
        holes=[hole],
        rotation_angles=[90],
        allow_rotation=True,
    )
    result = nest_parts([part], [Sheet(outer=rectangle(100, 100))], SolverConfig())

    placement = result.placements[0]
    expected = transform_polygon(hole, 90, *placement.translation, origin=centroid(part.outer))
    assert all(
        all(isclose(actual, wanted, rel_tol=1e-8, abs_tol=1e-8) for actual, wanted in zip(actual_point, wanted_point))
        for actual_point, wanted_point in zip(placement.holes[0], expected)
    )


def test_placement_preserves_hole_layer_metadata():
    part = Part(
        name="Marked washer",
        outer=rectangle(40, 40),
        holes=[[(15, 15), (25, 15), (25, 25), (15, 25)]],
        hole_layers=["MARK"],
        hole_colors=[3],
        allow_rotation=False,
    )
    result = nest_parts([part], [Sheet(outer=rectangle(100, 100))], SolverConfig())

    assert result.placements[0].hole_layers == ["MARK"]
    assert result.placements[0].hole_colors == [3]


def test_remnant_extraction_returns_valid_reusable_irregular_sheets():
    part = Part(name="Cut", outer=rectangle(20, 10), allow_rotation=False)
    sheet = Sheet(name="Stock", outer=rectangle(100, 50))
    result = nest_parts([part], [sheet], SolverConfig(spacing=2.0))

    remnants = extract_remnant_sheets(result, [sheet])

    assert remnants
    remaining_area = sum(polygon_to_shapely(remnant.outer, remnant.exclusions).area for remnant in remnants)
    placed_area = polygon_to_shapely(result.placements[0].outer, result.placements[0].holes).area
    assert isclose(remaining_area + placed_area, polygon_to_shapely(sheet.outer).area, rel_tol=0.01)
    assert all(remnant.source == "remnant" for remnant in remnants)
