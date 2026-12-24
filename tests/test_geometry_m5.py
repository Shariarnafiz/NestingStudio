import pytest
from nestingstudio.geometry import rectangle, validate_polygon
from nestingstudio.dxf import DxfLoop, loops_to_parts, loops_to_sheets


def test_valid_hole_is_checked_against_shell():
    result = validate_polygon(rectangle(20, 20), [[(5,5),(10,5),(10,10),(5,10)]])
    assert result.valid
    assert result.area == 375


@pytest.mark.parametrize('hole', [[], [(1,1)], [(1,1),(2,2)], [(1,1),(float('nan'),2),(2,1)]])
def test_malformed_holes_return_invalid_result(hole):
    result = validate_polygon(rectangle(20,20), [hole])
    assert not result.valid
    assert result.issues


@pytest.mark.parametrize('convert', [loops_to_parts, loops_to_sheets])
def test_crossing_contours_are_not_classified_by_interior_point(convert):
    loops = [DxfLoop(rectangle(20,20)), DxfLoop([(10,5),(25,5),(25,15),(10,15)])]
    with pytest.raises(ValueError, match='overlap'):
        convert(loops)
