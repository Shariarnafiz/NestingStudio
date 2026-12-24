from shapely import affinity

from nestingstudio.geometry import polygon_to_shapely, rectangle
from nestingstudio.models import Part, Sheet
from nestingstudio.nesting import SolverConfig, _covers_with_tolerance, _has_clearance, nest_parts


def test_zero_gap_allows_exact_edge_contact_but_rejects_any_positive_overlap():
    fixed = polygon_to_shapely(rectangle(10, 10))
    touching = affinity.translate(fixed, xoff=10)
    tiny_overlap = affinity.translate(fixed, xoff=10 - 1e-9)

    assert _has_clearance(touching, fixed, spacing=0.0)
    assert not _has_clearance(tiny_overlap, fixed, spacing=0.0)


def test_clearance_and_geometric_tolerance_are_distinct():
    fixed = polygon_to_shapely(rectangle(10, 10))
    close = affinity.translate(fixed, xoff=10.99999995)
    too_close = affinity.translate(fixed, xoff=10.9999998)

    assert _has_clearance(close, fixed, spacing=1.0, tolerance=1e-7)
    assert not _has_clearance(too_close, fixed, spacing=1.0, tolerance=1e-7)
    assert _has_clearance(affinity.translate(fixed, xoff=10), fixed, spacing=0.0)


def test_sheet_boundary_tolerance_does_not_allow_defect_overlap():
    sheet = polygon_to_shapely(rectangle(100, 50))
    within_tolerance = affinity.translate(polygon_to_shapely(rectangle(10, 10)), xoff=90.00000005)
    beyond_tolerance = affinity.translate(polygon_to_shapely(rectangle(10, 10)), xoff=90.0000002)
    defect = polygon_to_shapely([(94, 2), (98, 2), (98, 8), (94, 8)])
    near_defect_overlap = affinity.translate(polygon_to_shapely(rectangle(10, 10)), xoff=89.999999999)

    assert _covers_with_tolerance(within_tolerance, sheet, 1e-7)
    assert not _covers_with_tolerance(beyond_tolerance, sheet, 1e-7)
    assert not _covers_with_tolerance(near_defect_overlap, sheet.difference(defect), 1e-7, [defect])


def test_zero_gap_nests_touching_parts_and_sheet_edges_without_overlap():
    part = Part(name="Plate", outer=rectangle(20, 10), quantity=2, allow_rotation=False)
    result = nest_parts(
        [part],
        [Sheet(name="Exact stock", outer=rectangle(40, 10))],
        SolverConfig(spacing=0.0, geometry_tolerance=1e-7),
    )

    assert result.placed_count == 2
    polygons = [polygon_to_shapely(item.outer) for item in result.placements]
    assert all(poly.is_valid for poly in polygons)
    assert polygons[0].intersection(polygons[1]).area == 0.0
    assert polygons[0].distance(polygons[1]) == 0.0
    assert all(poly.bounds[0] >= -1e-7 and poly.bounds[2] <= 40 + 1e-7 for poly in polygons)


def test_zero_gap_concave_rotated_parts_avoid_defects_and_each_other():
    l_shape = [(0, 0), (24, 0), (24, 8), (9, 8), (9, 24), (0, 24)]
    part = Part(name="Rotated L", outer=l_shape, quantity=2, rotation_angles=[90], allow_rotation=True)
    sheet = Sheet(
        name="Defected stock",
        outer=rectangle(90, 60),
        exclusions=[[(40, 15), (50, 15), (50, 45), (40, 45)]],
    )
    result = nest_parts([part], [sheet], SolverConfig(spacing=0.0, geometry_tolerance=1e-7, candidate_grid=20))

    assert result.placed_count == 2
    usable = polygon_to_shapely(sheet.outer).difference(polygon_to_shapely(sheet.exclusions[0]))
    polygons = [polygon_to_shapely(item.outer) for item in result.placements]
    assert all(item.rotation == 90 for item in result.placements)
    assert all(poly.is_valid and usable.buffer(1e-7).covers(poly) for poly in polygons)
    assert all(poly.intersection(polygon_to_shapely(sheet.exclusions[0])).area == 0.0 for poly in polygons)
    assert polygons[0].intersection(polygons[1]).area == 0.0
