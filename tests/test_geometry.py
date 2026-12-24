from math import isclose

from nestingstudio.geometry import circle, loops_metrics, rectangle, ring, transform_polygon, validate_polygon


def test_rectangle_metrics():
    metrics = loops_metrics(rectangle(20, 10))
    assert isclose(metrics["area"], 200.0)
    assert isclose(metrics["cut_length"], 60.0)
    assert metrics["pierces"] == 1


def test_ring_subtracts_hole_area_and_counts_two_loops():
    outer, holes = ring(10, 5, segments=96)
    metrics = loops_metrics(outer, holes)
    assert isclose(metrics["area"], 75 * 3.141592653589793, rel_tol=0.01)
    assert metrics["pierces"] == 2


def test_transform_preserves_polygon_area():
    original = rectangle(30, 12)
    transformed = transform_polygon(original, 90, 40, 8)
    assert isclose(loops_metrics(original)["area"], loops_metrics(transformed)["area"])


def test_circle_is_a_closed_polygon_approximation():
    metrics = loops_metrics(circle(10, 96))
    assert isclose(metrics["area"], 100 * 3.141592653589793, rel_tol=0.01)


def test_geometry_validity_rejects_self_intersection_and_external_hole():
    bow_tie = [(0, 0), (10, 10), (0, 10), (10, 0)]
    result = validate_polygon(bow_tie)
    assert not result.valid
    assert any("invalid" in issue for issue in result.issues)

    external_hole = [(20, 20), (25, 20), (25, 25), (20, 25)]
    result = validate_polygon(rectangle(10, 10), [external_hole])
    assert not result.valid
    assert any("outside" in issue for issue in result.issues)

