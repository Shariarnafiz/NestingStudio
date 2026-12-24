"""Common-line geometry metrics for placement scoring and layout analysis.

Only straight exterior edges are considered for shared cut scoring. The module
does not generate, merge, order, offset, or certify machine toolpaths.
"""

from __future__ import annotations

import math

from shapely.geometry import LineString, Polygon as ShapelyPolygon
from shapely.ops import unary_union

from .geometry import loops_metrics, polygon_to_shapely
from .models import Placement


def shared_outer_edge_length(first_shape, second_shape, tolerance: float = 0.01) -> float:
    """Return exact unique coincident length between two valid polygon exteriors.

    This scorer intentionally ignores near-collinear lines, holes, and interior
    ring edges. Callers must establish metadata compatibility and clearance.
    """
    tolerance = max(1e-9, float(tolerance))
    if (first_shape.geom_type != "Polygon" or second_shape.geom_type != "Polygon"
            or not first_shape.is_valid or not second_shape.is_valid
            or not first_shape.relate_pattern(second_shape, "F********")):
        return 0.0
    first_points = list(first_shape.exterior.coords[:-1])
    second_points = list(second_shape.exterior.coords[:-1])
    lines = []
    for first in zip(first_points, first_points[1:] + first_points[:1]):
        for second in zip(second_points, second_points[1:] + second_points[:1]):
            shared = _shared_edge(first, second, tolerance,
                                  first_shape.exterior.is_ccw,
                                  second_shape.exterior.is_ccw)
            if shared is not None and shared[4]:
                lines.append(LineString([shared[0], shared[1]]))
    return float(unary_union(lines).length) if lines else 0.0


def _compatible(first: Placement, second: Placement) -> bool:
    """Require matching modeled layer and color metadata for shared cuts."""

    return (
        first.layer == second.layer
        and first.color == second.color
        and first.dxf_color == second.dxf_color
    )


def _shared_edge(first, second, tolerance: float, first_ccw: bool, second_ccw: bool):
    ax, ay = first[0]
    bx, by = first[1]
    cx, cy = second[0]
    dx, dy = second[1]
    first_length = math.hypot(bx - ax, by - ay)
    second_length = math.hypot(dx - cx, dy - cy)
    if first_length <= tolerance or second_length <= tolerance:
        return None
    ux, uy = (bx - ax) / first_length, (by - ay) / first_length
    vx, vy = (dx - cx) / second_length, (dy - cy) / second_length
    # Both ends of the second segment must remain within the linear tolerance
    # of the first segment's supporting line, including angular drift.
    offsets = [abs((px - ax) * uy - (py - ay) * ux) for px, py in (second[0], second[1])]
    if max(offsets) > tolerance:
        return None
    coincident = max(offsets) <= min(tolerance, 1e-8)
    direction_dot = ux * vx + uy * vy
    # For an exterior ring, material lies left of a CCW edge and right of a CW edge.
    first_side = 1.0 if first_ccw else -1.0
    second_side = (1.0 if second_ccw else -1.0) * direction_dot
    if first_side * second_side >= 0.0:
        return None

    second_projections = [((px - ax) * ux + (py - ay) * uy) for px, py in second[:2]]
    start = max(0.0, min(second_projections))
    end = min(first_length, max(second_projections))
    shared_length = end - start
    if shared_length <= tolerance:
        return None

    # Use the midpoint between the two near-collinear contours for the preview.
    p0 = (ax + ux * start, ay + uy * start)
    p1 = (ax + ux * end, ay + uy * end)
    normal_b = (-vy, vx)
    signed_offset = (cx - ax) * normal_b[0] + (cy - ay) * normal_b[1]
    return (
        (p0[0] + normal_b[0] * signed_offset / 2, p0[1] + normal_b[1] * signed_offset / 2),
        (p1[0] + normal_b[0] * signed_offset / 2, p1[1] + normal_b[1] * signed_offset / 2),
        shared_length,
        shared_length >= first_length - tolerance and shared_length >= second_length - tolerance,
        coincident,
    )


def analyze_common_lines(placements: list[Placement], tolerance: float = 0.01,
                         parts_by_id=None) -> dict[str, object]:
    """Find compatible opposing outer-edge overlaps and estimate geometric savings."""

    tolerance = float(tolerance)
    if not math.isfinite(tolerance):
        raise ValueError("Common-line tolerance must be finite")
    tolerance = max(1e-9, tolerance)
    raw: dict[int, list[tuple[int, int, LineString, bool]]] = {}
    approximate: dict[int, list[tuple[int, int, LineString]]] = {}
    pierce_graph: dict[int, set[int]] = {}
    for first_index, first_placement in enumerate(placements):
        first_shape = polygon_to_shapely(first_placement.outer, first_placement.holes)
        for second_index in range(first_index + 1, len(placements)):
            second_placement = placements[second_index]
            if first_placement.sheet_index != second_placement.sheet_index or not _compatible(first_placement, second_placement):
                continue
            second_shape = polygon_to_shapely(second_placement.outer, second_placement.holes)
            if first_shape.geom_type != "Polygon" or second_shape.geom_type != "Polygon":
                continue
            # Shared-cut analysis is only considered for boundary-adjacent parts;
            # it must not legitimize any positive-area part intersection.
            if not first_shape.relate_pattern(second_shape, "F********"):
                continue
            first_edges = [
                (a, b)
                for a, b in zip(first_placement.outer, first_placement.outer[1:] + first_placement.outer[:1])
            ]
            second_edges = [
                (a, b)
                for a, b in zip(second_placement.outer, second_placement.outer[1:] + second_placement.outer[:1])
            ]
            for edge_a in first_edges:
                for edge_b in second_edges:
                    shared = _shared_edge(
                        edge_a, edge_b, tolerance,
                        first_shape.exterior.is_ccw, second_shape.exterior.is_ccw,
                    )
                    if shared is None:
                        continue
                    p0, p1, length, full_edge, coincident = shared
                    record = (first_index, second_index, LineString([p0, p1]), full_edge)
                    if coincident:
                        raw.setdefault(first_placement.sheet_index, []).append(record)
                    else:
                        approximate.setdefault(first_placement.sheet_index, []).append(record[:3])
                    if coincident and full_edge and not first_placement.holes and not second_placement.holes:
                        pierce_graph.setdefault(first_index, set()).add(second_index)
                        pierce_graph.setdefault(second_index, set()).add(first_index)

    lines = []
    shared_length = 0.0
    for sheet_index, records in sorted(raw.items()):
        merged = unary_union([record[2] for record in records])
        geometries = list(merged.geoms) if merged.geom_type == "MultiLineString" else [merged]
        for geometry in geometries:
            if geometry.geom_type != "LineString" or geometry.length <= tolerance:
                continue
            shared_length += geometry.length
            owners = sorted({
                owner
                for first_index, second_index, source_line, _full in records
                if geometry.distance(source_line) <= tolerance
                for owner in (first_index, second_index)
            })
            lines.append({
                "sheet_index": sheet_index,
                "coordinates": [(float(x), float(y)) for x, y in geometry.coords],
                "length": float(geometry.length),
                "placement_indices": owners,
            })

    near_collinear_lines = []
    for sheet_index, records in sorted(approximate.items()):
        merged = unary_union([record[2] for record in records])
        geometries = list(merged.geoms) if merged.geom_type == "MultiLineString" else [merged]
        for geometry in geometries:
            if geometry.geom_type != "LineString" or geometry.length <= tolerance:
                continue
            owners = sorted({
                owner
                for first_index, second_index, source_line in records
                if geometry.distance(source_line) <= tolerance
                for owner in (first_index, second_index)
            })
            near_collinear_lines.append({
                "sheet_index": sheet_index,
                "coordinates": [(float(x), float(y)) for x, y in geometry.coords],
                "length": float(geometry.length),
                "placement_indices": owners,
            })

    # Estimate a pierce reduction only for connected components joined by full
    # matching edges on simple outer contours. This is an estimate, not CAM data.
    visited: set[int] = set()
    estimated_pierce_savings = 0
    for root in pierce_graph:
        if root in visited:
            continue
        stack, component = [root], set()
        while stack:
            current = stack.pop()
            if current in component:
                continue
            component.add(current)
            visited.add(current)
            stack.extend(pierce_graph.get(current, ()))
        if len(component) > 1:
            estimated_pierce_savings += len(component) - 1

    parts_by_id = parts_by_id or {}
    baseline_cut_length = sum(
        float(parts_by_id[placement.part_id].metrics()["cut_length"])
        if placement.part_id in parts_by_id else
        float(loops_metrics(placement.outer, placement.holes)["cut_length"])
        for placement in placements
    )
    return {
        "enabled": True,
        "tolerance": tolerance,
        "lines": lines,
        "near_collinear_candidates": near_collinear_lines,
        "shared_length": shared_length,
        "baseline_cut_length": baseline_cut_length,
        "estimated_cut_length": max(0.0, baseline_cut_length - shared_length),
        "estimated_cut_length_savings": shared_length,
        "estimated_pierce_savings": estimated_pierce_savings,
        "pierce_savings_basis": "Full shared outer edges between simple no-hole contours only; topology is not CAM-validated.",
    }
