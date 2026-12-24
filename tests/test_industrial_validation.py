"""Deterministic synthetic manufacturing geometry/output integrity scenarios."""

from collections import Counter
from copy import deepcopy
import math

import pytest

from benchmarks.industrial_scenarios import scenarios
from nestingstudio.cad_export import CadExportSettings, export_layout_dxf
from nestingstudio.dxf import analyze_dxf
from nestingstudio.geometry import polygon_to_shapely
from nestingstudio.models import ProductionJob
from nestingstudio.nesting import SolverConfig, nest_parts
from nestingstudio.progressive import validate_candidate
from nestingstudio.remnants import extract_remnant_sheets
from nestingstudio.geometry import rectangle
from nestingstudio.models import Part, Sheet


@pytest.mark.parametrize("scenario_name", list(scenarios()))
def test_synthetic_manufacturing_layout_geometry_metrics_and_dxf_round_trip(tmp_path, scenario_name):
    case = scenarios()[scenario_name]
    parts, sheets = case["parts"], case["sheets"]
    config = SolverConfig(
        spacing=case["spacing"], rotation_step=case["rotation_step"],
        max_rotation_candidates=case["max_rotation_candidates"], candidate_grid=5,
        max_candidates=80, candidate_strategy="legacy", random_seed=73191,
        geometry_tolerance=1e-7,
    )
    job = ProductionJob(material=case["material"], thickness=case["thickness"])
    result = nest_parts(parts, sheets, config, job=job)

    assert validate_candidate(parts, sheets, result, config, job)
    demand = Counter({part.name: part.quantity for part in parts})
    demand.subtract(Counter(item.part_name for item in result.placements))
    assert Counter(result.unplaced) == +demand
    assert all(placement.part_id in {part.id for part in parts} for placement in result.placements)
    assert len({(placement.part_id, placement.copy_index) for placement in result.placements}) == len(result.placements)

    expanded_sheets = [sheet for sheet in sheets for _ in range(sheet.quantity)]
    sheet_shapes = [polygon_to_shapely(sheet.outer) for sheet in expanded_sheets]
    exclusion_shapes = [
        [polygon_to_shapely(loop) for loop in sheet.exclusions]
        for sheet in expanded_sheets
    ]
    part_by_id = {part.id: part for part in parts}
    placed_shapes = []
    for placement in result.placements:
        shape = polygon_to_shapely(placement.outer, placement.holes)
        assert shape.is_valid and shape.area > 0
        usable = sheet_shapes[placement.sheet_index]
        for defect in exclusion_shapes[placement.sheet_index]:
            usable = usable.difference(defect)
        assert usable.buffer(config.geometry_tolerance).covers(shape)
        assert expanded_sheets[placement.sheet_index].material.casefold() == job.material.casefold()
        assert expanded_sheets[placement.sheet_index].thickness == pytest.approx(job.thickness)
        placed_shapes.append((placement.sheet_index, shape))
    for index, (sheet_index, first) in enumerate(placed_shapes):
        for other_sheet_index, second in placed_shapes[index + 1:]:
            if sheet_index == other_sheet_index:
                assert first.distance(second) >= config.spacing - 1e-7

    used_indices = {placement.sheet_index for placement in result.placements}
    usable_area = sum(
        sheet_shapes[index].area - sum(item.area for item in exclusion_shapes[index])
        for index in used_indices
    )
    net_area = sum(polygon_to_shapely(part_by_id[item.part_id].outer,
                                      part_by_id[item.part_id].holes).area
                   for item in result.placements)
    gross_sheet_area = sum(sheet_shapes[index].area for index in used_indices)
    assert result.utilization == pytest.approx(net_area / usable_area if usable_area else 0.0, abs=1e-6)
    assert gross_sheet_area - net_area >= -1e-7
    cutting_length = sum(shape.length for _sheet_index, shape in placed_shapes)
    assert math.isfinite(cutting_length) and cutting_length > 0

    remnants = extract_remnant_sheets(result, sheets)
    assert all(polygon_to_shapely(remnant.outer, remnant.exclusions).is_valid
               and remnant.metrics()["area"] > 0 for remnant in remnants)

    output = tmp_path / f"{scenario_name}.dxf"
    export_layout_dxf(output, result.layouts, result.placements, parts,
                      CadExportSettings(include_sheet_boundaries=False,
                                        include_part_ids=False, include_part_names=False))
    loops = analyze_dxf(output).loops
    expected_loops = sum(1 + len(placement.holes) for placement in result.placements)
    expected_contour_area = sum(
        polygon_to_shapely(loop).area
        for placement in result.placements for loop in [placement.outer, *placement.holes]
    )
    expected_contour_length = sum(
        polygon_to_shapely(loop).length
        for placement in result.placements for loop in [placement.outer, *placement.holes]
    )
    assert len(loops) == expected_loops
    assert sum(polygon_to_shapely(loop.points).area for loop in loops) == pytest.approx(
        expected_contour_area, abs=max(1e-5, expected_contour_area * 1e-8))
    assert sum(polygon_to_shapely(loop.points).length for loop in loops) == pytest.approx(
        expected_contour_length, abs=max(1e-5, expected_contour_length * 1e-8))


def test_independent_validator_rejects_overlapping_and_out_of_bounds_layouts():
    parts = [
        Part(id="P-A", name="A", outer=rectangle(20, 10), material="Steel", thickness=2,
             allow_rotation=False),
        Part(id="P-B", name="B", outer=rectangle(20, 10), material="Steel", thickness=2,
             allow_rotation=False),
    ]
    sheets = [Sheet(id="S-A", name="Stock", outer=rectangle(50, 30), material="Steel", thickness=2)]
    config = SolverConfig(candidate_strategy="legacy", candidate_grid=2, max_candidates=30,
                          rotation_step=90, random_seed=73191)
    job = ProductionJob(material="Steel", thickness=2)
    valid = nest_parts(parts, sheets, config, job=job)
    assert validate_candidate(parts, sheets, valid, config, job)
    assert len(valid.placements) == 2

    overlap = deepcopy(valid)
    overlap.placements[1].outer = deepcopy(overlap.placements[0].outer)
    overlap.placements[1].translation = overlap.placements[0].translation
    assert not validate_candidate(parts, sheets, overlap, config, job)

    outside = deepcopy(valid)
    moved = outside.placements[0]
    moved.translation = (moved.translation[0] + 40.0, moved.translation[1])
    moved.outer = [(x + 40.0, y) for x, y in moved.outer]
    assert not validate_candidate(parts, sheets, outside, config, job)


def test_priority_order_places_high_priority_copies_before_lower_priority_copies():
    urgent = Part(id="P-URGENT", name="Urgent", outer=rectangle(20, 10), quantity=1,
                  material="Steel", thickness=2, allow_rotation=False, priority=100)
    routine = Part(id="P-ROUTINE", name="Routine", outer=rectangle(20, 10), quantity=1,
                   material="Steel", thickness=2, allow_rotation=False, priority=1)
    sheets = [Sheet(id="S-FIRST", name="First", outer=rectangle(25, 15), quantity=2,
                    material="Steel", thickness=2)]
    config = SolverConfig(candidate_strategy="legacy", candidate_grid=2, max_candidates=30,
                          rotation_step=90, random_seed=73191)
    result = nest_parts([routine, urgent], sheets, config,
                        job=ProductionJob(material="Steel", thickness=2))
    assert result.placements[0].part_id == urgent.id
    assert result.placements[0].sheet_index <= result.placements[1].sheet_index
    assert validate_candidate([routine, urgent], sheets, result, config,
                              ProductionJob(material="Steel", thickness=2))

