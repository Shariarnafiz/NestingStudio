from math import isclose

from nestingstudio.geometry import polygon_to_shapely, rectangle
from nestingstudio.models import Part, Sheet
from nestingstudio.nesting import SolverConfig, nest_parts


def test_two_rectangles_are_placed_by_polygon_collision_checks():
    part = Part(name="Bracket", outer=rectangle(20, 10), quantity=2, allow_rotation=False)
    sheet = Sheet(name="Stock", outer=rectangle(100, 50))
    result = nest_parts([part], [sheet], SolverConfig(spacing=0.0))
    assert result.placed_count == 2
    assert result.unplaced == []
    assert len(result.layouts) == 1
    assert 0.0 < result.utilization <= 1.0
    first = polygon_to_shapely(result.placements[0].outer)
    second = polygon_to_shapely(result.placements[1].outer)
    assert first.intersection(second).area == 0.0


def test_spacing_is_enforced_between_actual_polygons():
    part = Part(name="Part", outer=rectangle(20, 10), quantity=2, allow_rotation=False)
    sheet = Sheet(name="Stock", outer=rectangle(100, 50))
    result = nest_parts([part], [sheet], SolverConfig(spacing=3.0))
    assert result.placed_count == 2
    first = polygon_to_shapely(result.placements[0].outer)
    second = polygon_to_shapely(result.placements[1].outer)
    assert first.distance(second) >= 2.99


def test_unplaceable_part_is_reported_instead_of_faked():
    part = Part(name="Too large", outer=rectangle(80, 80))
    sheet = Sheet(name="Small stock", outer=rectangle(50, 50))
    result = nest_parts([part], [sheet])
    assert result.placed_count == 0
    assert result.unplaced == ["Too large"]
    assert result.layouts == []


def test_higher_priority_part_is_placed_on_earlier_sheet():
    urgent = Part(name="Urgent", outer=rectangle(15, 15), allow_rotation=False, priority=20)
    routine = Part(name="Routine", outer=rectangle(15, 15), allow_rotation=False, priority=2)
    stock = [Sheet(name=f"Stock {index}", outer=rectangle(20, 20)) for index in range(2)]

    result = nest_parts([routine, urgent], stock, SolverConfig(spacing=0.0))

    assert [placement.part_name for placement in result.placements] == ["Urgent", "Routine"]
    assert [placement.sheet_index for placement in result.placements] == [0, 1]


def test_unplaceable_high_priority_part_does_not_hide_lower_priority_parts():
    urgent = Part(name="Urgent oversized", outer=rectangle(30, 30), allow_rotation=False, priority=20)
    routine = Part(name="Routine", outer=rectangle(10, 10), allow_rotation=False, priority=2)
    stock = [Sheet(name="Stock", outer=rectangle(20, 20))]

    result = nest_parts([routine, urgent], stock, SolverConfig(spacing=0.0))

    assert [placement.part_name for placement in result.placements] == ["Routine"]
    assert result.unplaced == ["Urgent oversized"]

