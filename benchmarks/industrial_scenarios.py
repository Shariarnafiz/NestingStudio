"""Reproducible synthetic manufacturing workload audit.

The fixtures are CAD-like polygons authored for this project, not customer or
production datasets. Geometry is checked by the same independent candidate
validator and DXF round-tripped through NestingStudio's own importer. Traced
memory reports Python allocations only and excludes native GEOS allocations.
"""
from __future__ import annotations

import json
import statistics
import tempfile
import time
import tracemalloc
from pathlib import Path

from nestingstudio.cad_export import CadExportSettings, export_layout_dxf
from nestingstudio.dxf import analyze_dxf
from nestingstudio.geometry import circle, polygon_to_shapely, rectangle, ring
from nestingstudio.models import Part, ProductionJob, Sheet
from nestingstudio.nesting import SolverConfig, nest_parts
from nestingstudio.progressive import candidate_signature, validate_candidate

SEED = 73191
REPEATS = 3


def _part(material, thickness, name, outer, **kwargs):
    return Part(material=material, thickness=thickness, name=name, outer=outer, **kwargs)


def scenarios():
    l_plate = [(0, 0), (72, 0), (72, 22), (28, 22), (28, 58), (0, 58)]
    hide = [(0, 0), (390, 0), (420, 85), (398, 230), (350, 280), (28, 265), (0, 190)]
    hide_part = [(0, 0), (66, 0), (66, 18), (35, 18), (35, 48), (0, 48)]
    remnant = [(0, 0), (250, 0), (245, 160), (195, 178), (20, 170), (0, 120)]
    ring_outer, ring_holes = ring(28, 11, segments=48)
    return {
        "sheet_metal": {
            "material": "Steel", "thickness": 3.0, "spacing": 1.0,
            "parts": [
                _part("Steel", 3.0, "Bracket", l_plate, holes=[[(6, 33), (19, 33), (19, 46), (6, 46)]], quantity=4, rotation_angles=[0, 90, 180, 270], priority=5),
                _part("Steel", 3.0, "Tab", rectangle(34, 18), quantity=5, rotation_step=90),
            ],
            "sheets": [Sheet(name="Steel-1", outer=rectangle(220, 145), exclusions=[[(100, 0), (120, 0), (120, 36), (100, 36)]], quantity=2, material="Steel", thickness=3.0)],
            "rotation_step": 90, "max_rotation_candidates": 8,
        },
        "wood_grain": {
            "material": "Birch plywood", "thickness": 12.0, "spacing": 2.0,
            "parts": [
                _part("Birch plywood", 12.0, "Panel", rectangle(92, 46), quantity=4, grain_angle=0, tilt_tolerance=2.0, rotation_step=15),
                _part("Birch plywood", 12.0, "Brace", [(0, 0), (58, 0), (58, 15), (24, 15), (24, 44), (0, 44)], quantity=4, grain_angle=0, tilt_tolerance=2.0, rotation_step=15),
            ],
            "sheets": [Sheet(name="Plywood stock", outer=rectangle(220, 150), quantity=2, material="Birch plywood", thickness=12.0)],
            "rotation_step": 15, "max_rotation_candidates": 24,
        },
        "glass_clearance": {
            "material": "Float glass", "thickness": 6.0, "spacing": 5.0,
            "parts": [
                _part("Float glass", 6.0, "Pane", rectangle(68, 38), quantity=5, allow_rotation=False),
                _part("Float glass", 6.0, "Rounded template", circle(18, 48), quantity=3, rotation_angles=[0, 90, 180, 270]),
            ],
            "sheets": [Sheet(name="Glass stock", outer=rectangle(190, 132), quantity=3, material="Float glass", thickness=6.0)],
            "rotation_step": 90, "max_rotation_candidates": 8,
        },
        "leather_irregular_hide": {
            "material": "Leather", "thickness": 1.8, "spacing": 1.5,
            "parts": [
                _part("Leather", 1.8, "Gusset", hide_part, quantity=5, rotation_step=30),
                _part("Leather", 1.8, "Patch", [(0, 0), (50, 0), (44, 24), (19, 30), (0, 20)], quantity=7, rotation_step=30),
            ],
            "sheets": [Sheet(name="Synthetic hide outline", outer=hide, quantity=2, material="Leather", thickness=1.8)],
            "rotation_step": 30, "max_rotation_candidates": 12,
        },
        "textile_grain": {
            "material": "Woven textile", "thickness": 0.8, "spacing": 1.0,
            "parts": [
                _part("Woven textile", 0.8, "Sleeve", [(0, 0), (70, 0), (76, 35), (61, 78), (12, 78), (0, 36)], quantity=6, grain_angle=0, tilt_tolerance=3.0, rotation_step=1),
                _part("Woven textile", 0.8, "Pocket", rectangle(32, 24), quantity=8, grain_angle=0, tilt_tolerance=3.0, rotation_step=1),
            ],
            "sheets": [Sheet(name="Textile roll section A", outer=rectangle(230, 165), quantity=2, material="Woven textile", thickness=0.8)],
            "rotation_step": 1, "max_rotation_candidates": 8,
        },
        "mixed_stock_remnant": {
            "material": "Aluminum", "thickness": 2.0, "spacing": 1.0,
            "parts": [
                _part("Aluminum", 2.0, "Cover", rectangle(72, 48), quantity=3, rotation_step=90),
                _part("Aluminum", 2.0, "Ring", ring_outer, holes=ring_holes, quantity=2, rotation_step=90),
            ],
            "sheets": [
                Sheet(name="Irregular remnant", outer=remnant, exclusions=[[(95, 60), (138, 60), (138, 104), (95, 104)]], quantity=1, material="Aluminum", thickness=2.0, source="remnant_reused"),
                Sheet(name="Standard stock", outer=rectangle(170, 115), quantity=2, material="Aluminum", thickness=2.0),
            ],
            "rotation_step": 90, "max_rotation_candidates": 8,
        },
        "composite_laminate": {
            "material": "Carbon-fiber composite", "thickness": 4.0, "spacing": 3.0,
            "parts": [
                _part("Carbon-fiber composite", 4.0, "Mounting plate",
                      [(0, 0), (84, 0), (84, 28), (63, 28), (63, 54), (0, 54)],
                      holes=[[(12, 12), (20, 12), (20, 20), (12, 20)]], quantity=5,
                      grain_angle=0, tilt_tolerance=1, rotation_step=15),
                _part("Carbon-fiber composite", 4.0, "Circular spacer", circle(14, 64), quantity=6,
                      rotation_step=90),
            ],
            "sheets": [Sheet(name="Composite panel A", outer=rectangle(240, 155),
                              exclusions=[[(0, 70), (24, 70), (24, 100), (0, 100)]],
                              quantity=1, material="Carbon-fiber composite", thickness=4.0),
                       Sheet(name="Composite panel B", outer=[(0, 0), (210, 0), (205, 140), (18, 150), (0, 115)],
                             quantity=1, material="Carbon-fiber composite", thickness=4.0)],
            "rotation_step": 15, "max_rotation_candidates": 16,
        },
        "large_production_batch_mixed_stock": {
            "material": "Steel", "thickness": 2.0, "spacing": 1.0,
            "parts": [
                _part("Steel", 2.0, "Cover panel", rectangle(34, 22), quantity=48,
                      allow_rotation=False, priority=8),
                _part("Steel", 2.0, "Mounting tab", rectangle(18, 12), quantity=36,
                      rotation_step=90, priority=4),
                _part("Steel", 2.0, "Cable clip", [(0, 0), (16, 0), (16, 6), (8, 10), (0, 6)],
                      quantity=24, rotation_step=90, priority=2),
            ],
            "sheets": [Sheet(name="600x400 production stock", outer=rectangle(600, 400),
                              quantity=5, material="Steel", thickness=2.0),
                       Sheet(name="300x200 inventory stock", outer=rectangle(300, 200),
                             quantity=4, material="Steel", thickness=2.0)],
            "rotation_step": 90, "max_rotation_candidates": 8,
        },
    }


def _case_run(case, strategy, output_dir):
    config = SolverConfig(
        spacing=case["spacing"], rotation_step=case["rotation_step"],
        max_rotation_candidates=case["max_rotation_candidates"], candidate_grid=5,
        max_candidates=60, candidate_strategy=strategy, random_seed=SEED,
        geometry_tolerance=1e-7,
        # Keep this comparative algorithm benchmark deterministic under host
        # load; the convex-pair cap remains active. The application default
        # wall-clock budget is separately exercised by fallback regressions.
        # Leave ample deterministic headroom for the largest synthetic case;
        # the short application guard is exercised separately by regression
        # tests. A budget close to the workload runtime would make fallback
        # boundaries host-load dependent.
        nfp_time_budget_seconds=30.0,
    )
    job = ProductionJob(material=case["material"], thickness=case["thickness"])
    elapsed = []
    results = []
    traced_peaks = []
    for repeat in range(REPEATS):
        started = time.perf_counter()
        result = nest_parts(case["parts"], case["sheets"], config, job=job)
        elapsed.append(time.perf_counter() - started)
        if not validate_candidate(case["parts"], case["sheets"], result, config, job):
            raise AssertionError(f"{strategy} candidate failed independent geometry/quantity validation")
        results.append(result)
    # Measure Python allocator peak separately so tracemalloc instrumentation
    # does not distort the reported solver wall-clock benchmark.
    tracemalloc.start()
    memory_result = nest_parts(case["parts"], case["sheets"], config, job=job)
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    if not validate_candidate(case["parts"], case["sheets"], memory_result, config, job):
        raise AssertionError(f"{strategy} memory-measurement candidate failed independent validation")
    traced_peaks.append(peak)
    deterministic = len({candidate_signature(result) for result in results}) == 1
    # A wall-clock NFP guard can switch a run to legacy fallback at a
    # different part boundary under host load. Preserve the observation in
    # the report instead of aborting the full audit; non-repeatability is a
    # reliability finding that must remain visible to the release gate.
    result = results[-1]
    area = sum(polygon_to_shapely(p.outer, p.holes).area for p in result.placements)
    cut = sum(
        sum(polygon_to_shapely(loop).length for loop in [placement.outer, *placement.holes])
        for placement in result.placements
    )
    pierces = sum(1 + len(placement.holes) for placement in result.placements)
    gross_stock = sum(polygon_to_shapely(layout.outer).area for layout in result.layouts)
    waste = max(0.0, gross_stock - area)
    # Internal DXF writer/importer round-trip checks emitted cutting geometry.
    dxf_path = output_dir / f"{strategy}.dxf"
    export_layout_dxf(dxf_path, result.layouts, result.placements, case["parts"],
                      CadExportSettings(include_sheet_boundaries=False,
                                        include_part_ids=False, include_part_names=False))
    restored_loops = analyze_dxf(dxf_path).loops
    expected_loop_count = sum(1 + len(placement.holes) for placement in result.placements)
    raw_contour_area = sum(
        polygon_to_shapely(loop).area
        for placement in result.placements for loop in [placement.outer, *placement.holes]
    )
    restored_contour_area = sum(polygon_to_shapely(loop.points).area for loop in restored_loops)
    restored_cut = sum(polygon_to_shapely(loop.points).length for loop in restored_loops)
    tolerance = max(1e-5, raw_contour_area * 1e-8)
    roundtrip = (
        len(restored_loops) == expected_loop_count
        and abs(restored_contour_area - raw_contour_area) <= tolerance
        and abs(restored_cut - cut) <= max(1e-5, cut * 1e-8)
    )
    if not roundtrip:
        raise AssertionError(
            f"DXF contour round-trip differs: imported_loops={len(restored_loops)} "
            f"expected_loops={expected_loop_count} imported_contour_area={restored_contour_area} "
            f"expected_contour_area={raw_contour_area} imported_cut_length={restored_cut} expected_cut_length={cut}"
        )
    return {
        "strategy": strategy,
        "candidate_strategy_used": result.parameters.get("candidate_strategy"),
        "nfp_fallback": result.parameters.get("nfp_fallback"),
        "nfp_elapsed_seconds": result.parameters.get("nfp_elapsed_seconds"),
        "median_seconds": statistics.median(elapsed),
        "runs_seconds": elapsed,
        "peak_traced_python_bytes": max(traced_peaks),
        "placed": result.placed_count,
        "demand": sum(part.quantity for part in case["parts"]),
        "unplaced_count": len(result.unplaced),
        "used_sheets": len(result.layouts),
        "material_utilization_usable_area": result.utilization,
        "gross_stock_area_mm2": gross_stock,
        "placed_net_area_mm2": area,
        "gross_stock_waste_area_mm2": waste,
        "gross_waste_percent": (100 * waste / gross_stock) if gross_stock else None,
        "cut_length_mm": cut,
        "pierce_loop_count": pierces,
        "repeatability_identical_seed": deterministic,
        "repeatability_note": None if deterministic else (
            "same seed produced different accepted layouts; investigate wall-clock NFP fallback"
        ),
        "independent_geometry_valid": True,
        "internal_dxf_roundtrip_metrics_match": roundtrip,
    }


def run():
    records = []
    with tempfile.TemporaryDirectory(prefix="nestingstudio-industrial-audit-") as temporary:
        root = Path(temporary)
        for name, case in scenarios().items():
            case_dir = root / name
            case_dir.mkdir(exist_ok=True)
            baseline = _case_run(case, "legacy", case_dir)
            advanced = _case_run(case, "nfp", root / name)
            records.append({"scenario": name, "material": case["material"], "thickness_mm": case["thickness"],
                            "baseline": baseline, "nfp": advanced,
                            "utilization_delta_pp": 100 * (advanced["material_utilization_usable_area"] - baseline["material_utilization_usable_area"]),
                            "runtime_ratio_nfp_over_legacy": advanced["median_seconds"] / baseline["median_seconds"] if baseline["median_seconds"] else None})
    return {"fixture_type": "synthetic CAD-like polygons; not production datasets", "seed": SEED,
            "repeats_per_strategy": REPEATS,
            "memory_note": "tracemalloc peak measures Python allocations; native Shapely/GEOS memory is excluded",
            "records": records}


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
