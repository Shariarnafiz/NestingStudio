"""ASCII DXF import/repair and polygon conversion for the geometry boundary.

The solver consumes polygons. Supported source curves and exact metrics are
retained as side metadata where possible; any path that cannot safely preserve
native curve entities remains explicitly tessellated.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .geometry import bounds, layout_export_offsets, polygon_area, signed_area, shapely_exterior, shapely_interiors, polygon_to_shapely, validate_polygon
from .models import LayoutSheet, Part, Point, Polygon, Placement, Sheet


@dataclass
class DxfLoop:
    points: Polygon
    layer: str = "CUT"
    color: int | None = None
    source_type: str = "POLYLINE"
    curve_source: dict | None = None
    exact_metrics: dict[str, float] | None = None
    error_bound: float = 0.0
    source_units: str = "Unitless (assumed mm)"
    original_curves: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class RepairIssue:
    kind: str
    message: str
    layer: str = ""
    points: Polygon = field(default_factory=list)
    ambiguous: bool = False


@dataclass
class DxfRepairPreview:
    source: str
    tolerance: float
    curve_tolerance: float = 0.01
    source_units: str = "Unitless (assumed mm)"
    loops: list[DxfLoop] = field(default_factory=list)
    issues: list[RepairIssue] = field(default_factory=list)
    duplicate_entities_removed: int = 0
    endpoints_snapped: int = 0
    closed_contours: int = 0
    open_contours: int = 0

    @property
    def ambiguous(self) -> bool:
        return any(issue.ambiguous for issue in self.issues)


def _pairs(path: Path) -> list[tuple[int, str]]:
    raw = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    result: list[tuple[int, str]] = []
    index = 0
    while index + 1 < len(raw):
        try:
            code = int(raw[index].strip())
        except ValueError:
            index += 2
            continue
        result.append((code, raw[index + 1].strip()))
        index += 2
    return result


def _entities(path: Path) -> Iterable[tuple[str, list[tuple[int, str]]]]:
    pairs = _pairs(path)
    index = 0
    in_entities = False
    while index < len(pairs):
        code, value = pairs[index]
        upper = value.upper()
        if code == 0 and upper == "SECTION" and index + 1 < len(pairs) and pairs[index + 1] == (2, "ENTITIES"):
            in_entities = True
            index += 2
            continue
        if in_entities and code == 0 and upper == "ENDSEC":
            break
        if not in_entities:
            index += 1
            continue
        if code != 0:
            index += 1
            continue

        entity_type = upper
        index += 1
        data: list[tuple[int, str]] = []
        while index < len(pairs) and pairs[index][0] != 0:
            data.append(pairs[index])
            index += 1

        if entity_type == "POLYLINE":
            # The POLYLINE header carries a dummy 10/20/30 origin. Exclude it
            # from the contour's vertex coordinate list before appending VERTEX
            # records so R12 export can round-trip through the same importer.
            data = [(code, value) for code, value in data if code not in {10, 20, 30}]
            vertices: list[tuple[int, str]] = []
            while index < len(pairs) and pairs[index][0] == 0:
                child_type = pairs[index][1].upper()
                if child_type == "VERTEX":
                    index += 1
                    while index < len(pairs) and pairs[index][0] != 0:
                        vertices.append(pairs[index])
                        index += 1
                elif child_type == "SEQEND":
                    index += 1
                    while index < len(pairs) and pairs[index][0] != 0:
                        index += 1
                    break
                else:
                    break
            data.extend(vertices)
        yield entity_type, data


def _values(data: list[tuple[int, str]], code: int) -> list[str]:
    return [value for item_code, value in data if item_code == code]


def _float(data: list[tuple[int, str]], code: int, default: float = 0.0) -> float:
    values = _values(data, code)
    try:
        return float(values[0]) if values else default
    except ValueError:
        return default


def _int(data: list[tuple[int, str]], code: int, default: int = 0) -> int:
    values = _values(data, code)
    try:
        return int(float(values[0])) if values else default
    except ValueError:
        return default


def _layer(data: list[tuple[int, str]]) -> str:
    values = _values(data, 8)
    return values[0] if values and values[0] else "CUT"


def _require_xy_planar(data: list[tuple[int, str]], entity_type: str) -> None:
    elevations = [float(value) for code, value in data if code in {30, 31, 38}]
    if any(abs(value) > 1e-9 for value in elevations):
        raise ValueError(f"3D/elevated {entity_type} is outside the supported XY plane")
    normal = [_float(data, code, default) for code, default in ((210, 0.0), (220, 0.0), (230, 1.0))]
    if (abs(normal[0]) > 1e-9 or abs(normal[1]) > 1e-9 or abs(normal[2] - 1.0) > 1e-9):
        raise ValueError(f"Non-XY {entity_type} extrusion directions are not supported")


def _point_pairs(data: list[tuple[int, str]]) -> list[Point]:
    xs = _values(data, 10)
    ys = _values(data, 20)
    return [(float(x), float(y)) for x, y in zip(xs, ys)]


def _arc_segment_count(radius: float, sweep: float, tolerance: float, minimum: int = 1) -> int:
    """Choose a chord count from the maximum circle sagitta bound."""
    if radius <= 0 or not math.isfinite(radius) or not math.isfinite(sweep):
        raise ValueError("Curve radius and sweep must be finite; radius must be positive")
    tolerance = float(tolerance)
    if not math.isfinite(tolerance) or tolerance <= 0:
        raise ValueError("Curve tessellation tolerance must be finite and positive")
    if sweep <= 0:
        return 1
    ratio = min(1.0, tolerance / radius)
    max_step = 2.0 * math.acos(max(-1.0, min(1.0, 1.0 - ratio)))
    if max_step <= 1e-12:
        max_step = math.sqrt(8.0 * tolerance / radius)
    required = max(minimum, int(math.ceil(sweep / max_step)))
    if required > 65536:
        raise ValueError("Requested curve tolerance requires more than 65,536 segments; use a larger tolerance")
    return required


def _bulge_arc(start: Point, end: Point, bulge: float, tolerance: float = 0.01) -> Polygon:
    if abs(bulge) < 1e-10:
        return [start, end]
    chord = math.dist(start, end)
    if chord < 1e-10:
        return [start]
    theta = 4.0 * math.atan(bulge)
    sine = math.sin(abs(theta) / 2.0)
    if abs(sine) < 1e-10:
        return [start, end]
    radius = chord / (2.0 * sine)
    midpoint = ((start[0] + end[0]) / 2.0, (start[1] + end[1]) / 2.0)
    left_normal = (-(end[1] - start[1]) / chord, (end[0] - start[0]) / chord)
    offset = radius * math.cos(theta / 2.0) * (1.0 if theta >= 0 else -1.0)
    center = (midpoint[0] + left_normal[0] * offset, midpoint[1] + left_normal[1] * offset)
    start_angle = math.atan2(start[1] - center[1], start[0] - center[0])
    count = _arc_segment_count(radius, abs(theta), tolerance, minimum=1)
    return [
        (center[0] + radius * math.cos(start_angle + theta * step / count), center[1] + radius * math.sin(start_angle + theta * step / count))
        for step in range(count + 1)
    ]


def _polyline_vertices(data: list[tuple[int, str]]) -> list[tuple[float, float, float]]:
    vertices = []
    x = y = 0.0
    for code, value in data:
        if code == 10:
            x = float(value)
            y = 0.0
            bulge = 0.0
        elif code == 20:
            y = float(value)
            vertices.append((x, y, 0.0))
        elif code == 42 and vertices:
            px, py, _ = vertices[-1]
            vertices[-1] = (px, py, float(value))
    return vertices


def _bulge_loop_metrics(vertices: list[tuple[float, float, float]]) -> dict[str, float]:
    points = [(x, y) for x, y, _bulge in vertices]
    area = signed_area(points)
    length = 0.0
    for index, (x1, y1, bulge) in enumerate(vertices):
        x2, y2, _ = vertices[(index + 1) % len(vertices)]
        chord = math.hypot(x2 - x1, y2 - y1)
        if abs(bulge) <= 1e-15:
            length += chord
            continue
        theta = 4.0 * math.atan(bulge)
        radius = chord * (1.0 + bulge * bulge) / (4.0 * abs(bulge))
        length += radius * abs(theta)
        area += 0.5 * radius * radius * (theta - math.sin(theta))
    return {"area": abs(area), "perimeter": length}


def _unit_info(path: Path) -> tuple[float, str]:
    pairs = _pairs(path)
    unit_info = {0: (1.0, "Unitless (assumed mm)"), 1: (25.4, "Inches"),
                 2: (304.8, "Feet"), 3: (1_609_344.0, "Miles"), 4: (1.0, "Millimeters"),
                 5: (10.0, "Centimeters"), 6: (1000.0, "Meters"),
                 7: (1_000_000.0, "Kilometers"), 8: (0.0000254, "Microinches"),
                 9: (0.0254, "Mils"), 10: (914.4, "Yards"), 11: (1e-7, "Angstroms"),
                 12: (1e-6, "Nanometers"), 13: (0.001, "Microns"), 14: (100.0, "Decimeters"),
                 15: (10_000.0, "Decameters"), 16: (100_000.0, "Hectometers"),
                 17: (1e12, "Gigameters"), 18: (1.495978707e14, "Astronomical units"),
                 19: (9.4607304725808e18, "Light years"), 20: (3.0856775814913673e19, "Parsecs")}
    for index, pair in enumerate(pairs[:-1]):
        if pair == (9, "$INSUNITS") and pairs[index + 1][0] == 70:
            try:
                code = int(pairs[index + 1][1])
            except ValueError:
                break
            return unit_info.get(code, (1.0, f"Unknown unit code {code} (assumed mm)"))
    return 1.0, "Unitless (assumed mm)"


def _polyline_points(data: list[tuple[int, str]], closed: bool, curve_tolerance: float = 0.01) -> Polygon:
    points = _point_pairs(data)
    if len(points) < 2:
        return points
    vertices = _polyline_vertices(data)
    bulges = [vertex[2] for vertex in vertices]
    if not bulges:
        return points
    expanded: Polygon = []
    count = len(points)
    edge_count = count if closed else count - 1
    for index in range(edge_count):
        end_index = (index + 1) % count
        bulge = bulges[index] if index < len(bulges) else 0.0
        arc = _bulge_arc(points[index], points[end_index], bulge, curve_tolerance)
        expanded.extend(arc[:-1])
    if not closed:
        expanded.append(points[-1])
    return expanded


def _spline_points(data: list[tuple[int, str]], closed: bool, curve_tolerance: float = 0.01) -> Polygon:
    """Evaluate a planar rational/non-rational DXF B-spline and adaptively tessellate it."""
    degree = _int(data, 71, 3)
    xs, ys = _values(data, 10), _values(data, 20)
    points = [(float(x), float(y)) for x, y in zip(xs, ys)]
    if len(points) < 2:
        return points
    knots = [float(value) for value in _values(data, 40)]
    weights = [float(value) for value in _values(data, 41)]
    if (degree < 1 or degree >= len(points) or len(knots) != len(points) + degree + 1
            or any(not math.isfinite(value) for value in knots + weights)
            or any(knots[i] > knots[i + 1] for i in range(len(knots) - 1))
            or (weights and len(weights) != len(points))):
        raise ValueError("Malformed or unsupported DXF SPLINE degree, knots, or weights")
    if not weights:
        weights = [1.0] * len(points)
    start, end = knots[degree], knots[len(points)]
    if not end > start:
        raise ValueError("DXF SPLINE has an empty parameter range")

    def evaluate(parameter: float) -> Point:
        t = min(end, max(start, parameter))
        span = len(points) - 1 if t >= end else degree
        if t < end:
            for index in range(degree, len(points)):
                if knots[index] <= t < knots[index + 1]:
                    span = index
                    break
        work = [[points[j][0] * weights[j], points[j][1] * weights[j], weights[j]]
                for j in range(span - degree, span + 1)]
        for level in range(1, degree + 1):
            for j in range(degree, level - 1, -1):
                index = span - degree + j
                denominator = knots[index + degree - level + 1] - knots[index]
                alpha = 0.0 if denominator == 0 else (t - knots[index]) / denominator
                work[j] = [(1 - alpha) * work[j - 1][axis] + alpha * work[j][axis]
                           for axis in range(3)]
        x, y, weight = work[degree]
        if abs(weight) <= 1e-15:
            raise ValueError("DXF SPLINE evaluates to a zero rational weight")
        return x / weight, y / weight

    def point_chord_distance(point, left, right):
        dx, dy = right[0] - left[0], right[1] - left[1]
        length = math.hypot(dx, dy)
        if length <= 1e-30:
            return math.dist(point, left)
        return abs(dx * (left[1] - point[1]) - (left[0] - point[0]) * dy) / length

    result = [evaluate(start)]
    unresolved_error = 0.0
    max_depth = 24
    def subdivide(t0, p0, t1, p1, depth):
        nonlocal unresolved_error
        samples = [(t0 + (t1 - t0) * f, evaluate(t0 + (t1 - t0) * f)) for f in (0.25, 0.5, 0.75)]
        error = max(point_chord_distance(point, p0, p1) for _t, point in samples)
        if error > curve_tolerance and depth < max_depth and len(result) < 65535:
            tm, pm = samples[1]
            subdivide(t0, p0, tm, pm, depth + 1)
            subdivide(tm, pm, t1, p1, depth + 1)
        else:
            unresolved_error = max(unresolved_error, error)
            result.append(p1)
    # Split at nonzero knot spans so a cusp cannot hide inside a long interval.
    breaks = sorted({start, end, *(value for value in knots if start < value < end)})
    for t0, t1 in zip(breaks, breaks[1:]):
        subdivide(t0, evaluate(t0), t1, evaluate(t1), 0)
    if unresolved_error > curve_tolerance:
        raise ValueError("Requested spline tolerance exceeds subdivision limits; use a larger tolerance")
    if closed and len(result) > 2 and math.dist(result[0], result[-1]) <= 1e-12:
        result.pop()
    return result


def _close_loop(points: Polygon, tolerance: float = 1e-6) -> Polygon | None:
    # Removing a duplicated closing vertex is a numerical cleanup only. Using
    # the user endpoint-repair tolerance here can erase the last sample of a
    # tiny circle whose neighboring vertices are legitimately close together.
    if len(points) > 1 and math.dist(points[0], points[-1]) <= 1e-12:
        points = points[:-1]
    if len(points) < 3 or not math.isfinite(polygon_area(points)) or polygon_area(points) <= 1e-24:
        return None
    return points


def _snap_and_deduplicate_segments(
    segments: list[tuple[Point, Point, str, int | None]], tolerance: float,
) -> tuple[list[tuple[Point, Point, str, int | None]], int, int]:
    """Snap nearby endpoints and remove duplicate segments per CAD layer."""

    tolerance = max(float(tolerance), 1e-9)
    representatives: list[tuple[float, float, str, int]] = []
    snapped = 0

    def snap(point: Point, layer: str) -> Point:
        nonlocal snapped
        for index, (x, y, representative_layer, count) in enumerate(representatives):
            if representative_layer == layer and math.dist(point, (x, y)) <= tolerance:
                representatives[index] = ((x * count + point[0]) / (count + 1), (y * count + point[1]) / (count + 1), representative_layer, count + 1)
                snapped += int(math.dist(point, (x, y)) > 1e-12)
                return representatives[index][0], representatives[index][1]
        representatives.append((point[0], point[1], layer, 1))
        return point

    normalized: list[tuple[Point, Point, str, int | None]] = []
    seen: set[tuple[str, tuple[int, int], tuple[int, int]]] = set()
    removed = 0
    for left, right, layer, color in segments:
        snapped_left = snap(left, layer)
        snapped_right = snap(right, layer)
        if math.dist(snapped_left, snapped_right) <= tolerance:
            continue
        left_key = (round(snapped_left[0] / tolerance), round(snapped_left[1] / tolerance))
        right_key = (round(snapped_right[0] / tolerance), round(snapped_right[1] / tolerance))
        key = (layer, *sorted((left_key, right_key)))
        if key in seen:
            removed += 1
            continue
        seen.add(key)
        normalized.append((snapped_left, snapped_right, layer, color))
    return normalized, removed, snapped


def _join_segments_report(
    segments: list[tuple[Point, Point, str, int | None]], tolerance: float = 1e-5,
    curve_error_bound: float = 0.0,
) -> tuple[list[DxfLoop], list[RepairIssue], int, int]:
    normalized, duplicates, snapped = _snap_and_deduplicate_segments(segments, tolerance)
    remaining = normalized[:]
    loops: list[DxfLoop] = []
    issues: list[RepairIssue] = []
    while remaining:
        start, end, layer, color = remaining.pop(0)
        points: Polygon = [start, end]
        for _ in range(len(normalized) + 1):
            if math.dist(points[-1], points[0]) <= tolerance:
                points[-1] = points[0]
                break
            matches: list[tuple[int, Point]] = []
            for index, (left, right, candidate_layer, _candidate_color) in enumerate(remaining):
                if candidate_layer != layer:
                    continue
                if math.dist(points[-1], left) <= tolerance:
                    matches.append((index, right))
                elif math.dist(points[-1], right) <= tolerance:
                    matches.append((index, left))
            if not matches:
                break
            if len(matches) > 1:
                issues.append(RepairIssue(
                    "ambiguous-join",
                    f"Multiple nearby segments could continue a contour on layer '{layer}'.",
                    layer=layer,
                    points=points[:],
                    ambiguous=True,
                ))
            match_index, next_point = matches[0]
            _left, _right, next_layer, next_color = remaining.pop(match_index)
            points.append(next_point)
            layer = layer or next_layer
            color = color if color is not None else next_color
        if math.dist(points[-1], points[0]) <= tolerance:
            points[-1] = points[0]
            loop = _close_loop(points, tolerance)
            if loop:
                validity = validate_polygon(loop, tolerance=1e-12)
                if validity.valid:
                    loops.append(DxfLoop(loop, layer, color, "SEGMENTS",
                                         error_bound=curve_error_bound))
                else:
                    issues.append(RepairIssue(
                        "invalid-contour",
                        f"Joined contour on layer '{layer}' is invalid: {'; '.join(validity.issues)}",
                        layer=layer,
                        points=loop,
                    ))
        else:
            issues.append(RepairIssue(
                "open-contour",
                f"Open contour detected on layer '{layer}' ({len(points)} points).",
                layer=layer,
                points=points[:],
            ))
    return loops, issues, duplicates, snapped


def _join_segments(segments: list[tuple[Point, Point, str, int | None]], tolerance: float = 1e-5) -> list[DxfLoop]:
    return _join_segments_report(segments, tolerance)[0]


def _deduplicate_loops(loops: list[DxfLoop], tolerance: float) -> tuple[list[DxfLoop], int]:
    unique: list[DxfLoop] = []
    removed = 0
    for loop in loops:
        try:
            shape = polygon_to_shapely(loop.points)
        except ValueError:
            continue
        duplicate = False
        for other in unique:
            try:
                other_shape = polygon_to_shapely(other.points)
            except ValueError:
                continue
            # Repair snapping tolerance is a distance, not a license to merge
            # distinct nested contours whose separation is smaller than that
            # tolerance. Bound duplicate area comparison relative to contour
            # area so small holes/features remain distinct.
            area_tol = max(1e-24, min(tolerance * tolerance,
                                      min(shape.area, other_shape.area) * 1e-8))
            if abs(shape.area - other_shape.area) <= area_tol and shape.symmetric_difference(other_shape).area <= area_tol:
                duplicate = True
                break
        if duplicate:
            removed += 1
        else:
            unique.append(loop)
    return unique, removed


def _extract_loops_report(path: str | Path, tolerance: float = 1e-5,
                          curve_tolerance: float = 0.01) -> DxfRepairPreview:
    source = Path(path)
    if not math.isfinite(float(curve_tolerance)) or float(curve_tolerance) <= 0:
        raise ValueError("Curve reconstruction tolerance must be finite and greater than zero")
    curve_tolerance = float(curve_tolerance)
    unit_scale, source_units = _unit_info(source)
    direct: list[DxfLoop] = []
    segments: list[tuple[Point, Point, str, int | None]] = []
    issues: list[RepairIssue] = []
    has_segment_curves = False
    original_curves: list[dict] = []

    def add_direct_loop(points: Polygon, layer: str, color: int | None, source_type: str,
                        curve_source=None, exact_metrics=None, error_bound=0.0) -> None:
        points = [(x * unit_scale, y * unit_scale) for x, y in points]
        loop = _close_loop(points, tolerance)
        if loop is None:
            issues.append(RepairIssue(
                "invalid-contour",
                f"{source_type} on layer '{layer}' could not form a usable closed contour.",
                layer=layer,
                points=points,
            ))
            return
        # Endpoint repair tolerance is not a minimum feature size.
        validity = validate_polygon(loop, tolerance=1e-12)
        if validity.valid:
            metrics = None if exact_metrics is None else {
                "area": float(exact_metrics["area"]) * unit_scale * unit_scale,
                "perimeter": float(exact_metrics["perimeter"]) * unit_scale,
            }
            direct.append(DxfLoop(loop, layer, color, source_type, curve_source, metrics,
                                  float(error_bound), source_units))
        else:
            issues.append(RepairIssue(
                "invalid-contour",
                f"{source_type} on layer '{layer}' is invalid: {'; '.join(validity.issues)}",
                layer=layer,
                points=loop,
            ))

    for entity_type, data in _entities(source):
        layer = _layer(data)
        color = _int(data, 62, 0) or None
        if entity_type in {"LWPOLYLINE", "POLYLINE"}:
            _require_xy_planar(data, entity_type)
            closed = bool(_int(data, 70, 0) & 1)
            points = _polyline_points(data, closed, curve_tolerance / unit_scale)
            if closed:
                vertices = _polyline_vertices(data)
                source_geometry = {"type": "LWPOLYLINE", "closed": True,
                                   "groups": [[int(code), value] for code, value in data],
                                   "vertices": [[x * unit_scale, y * unit_scale, bulge]
                                                for x, y, bulge in vertices]}
                add_direct_loop(points, layer, color, entity_type, source_geometry,
                                _bulge_loop_metrics(vertices) if vertices else None,
                                curve_tolerance if any(abs(vertex[2]) > 1e-15 for vertex in vertices) else 0.0)
            else:
                for left, right in zip(points, points[1:]):
                    segments.append(((left[0] * unit_scale, left[1] * unit_scale),
                                     (right[0] * unit_scale, right[1] * unit_scale), layer, color))
        elif entity_type == "SPLINE":
            _require_xy_planar(data, entity_type)
            closed = bool(_int(data, 70, 0) & 1)
            points = _spline_points(data, closed, curve_tolerance / unit_scale)
            has_segment_curves = True
            original_curves.append({"type": "SPLINE", "groups": [[int(code), value] for code, value in data],
                                    "midpoint": [points[len(points) // 2][0] * unit_scale,
                                                 points[len(points) // 2][1] * unit_scale],
                                    "layer": layer, "color": color, "source_units": source_units})
            if closed:
                source_geometry = {"type": "SPLINE", "groups": [[int(code), value] for code, value in data]}
                add_direct_loop(points, layer, color, entity_type, source_geometry,
                                error_bound=curve_tolerance)
            else:
                for left, right in zip(points, points[1:]):
                    segments.append(((left[0] * unit_scale, left[1] * unit_scale),
                                     (right[0] * unit_scale, right[1] * unit_scale), layer, color))
        elif entity_type == "LINE":
            start = (_float(data, 10) * unit_scale, _float(data, 20) * unit_scale)
            end = (_float(data, 11) * unit_scale, _float(data, 21) * unit_scale)
            segments.append((start, end, layer, color))
        elif entity_type == "CIRCLE":
            _require_xy_planar(data, entity_type)
            center = (_float(data, 10), _float(data, 20))
            radius = _float(data, 40)
            # Retain the historical 96-point floor while allowing tighter
            # tolerances to add samples; coarse user settings cannot silently
            # make a full circle less detailed than the previous importer.
            count = _arc_segment_count(radius * unit_scale, 2.0 * math.pi, curve_tolerance, minimum=96)
            points = [(center[0] + radius * math.cos(2 * math.pi * index / count),
                       center[1] + radius * math.sin(2 * math.pi * index / count)) for index in range(count)]
            add_direct_loop(points, layer, color, entity_type,
                            {"type": "CIRCLE", "center": [center[0] * unit_scale, center[1] * unit_scale],
                             "radius": radius * unit_scale,
                             "groups": [[int(code), value] for code, value in data]},
                            {"area": math.pi * radius * radius, "perimeter": 2 * math.pi * radius},
                            curve_tolerance)
        elif entity_type == "ARC":
            _require_xy_planar(data, entity_type)
            has_segment_curves = True
            center = (_float(data, 10), _float(data, 20))
            radius = _float(data, 40)
            start_angle = math.radians(_float(data, 50))
            end_angle = math.radians(_float(data, 51))
            while end_angle <= start_angle:
                end_angle += 2.0 * math.pi
            middle_angle = (start_angle + end_angle) / 2.0
            original_curves.append({"type": "ARC",
                                    "center": [center[0] * unit_scale, center[1] * unit_scale],
                                    "radius": radius * unit_scale,
                                    "start_degrees": math.degrees(start_angle),
                                    "end_degrees": math.degrees(end_angle),
                                    "midpoint": [(center[0] + radius * math.cos(middle_angle)) * unit_scale,
                                                 (center[1] + radius * math.sin(middle_angle)) * unit_scale],
                                    "layer": layer, "color": color, "source_units": source_units,
                                    "groups": [[int(code), value] for code, value in data]})
            count = _arc_segment_count(radius * unit_scale, end_angle - start_angle, curve_tolerance, minimum=1)
            arc = [
                ((center[0] + radius * math.cos(start_angle + (end_angle - start_angle) * step / count)) * unit_scale,
                 (center[1] + radius * math.sin(start_angle + (end_angle - start_angle) * step / count)) * unit_scale)
                for step in range(count + 1)
            ]
            segments.extend((left, right, layer, color) for left, right in zip(arc, arc[1:]))
    joined, join_issues, segment_duplicates, snapped = _join_segments_report(
        segments, tolerance, curve_tolerance if has_segment_curves else 0.0
    )
    for joined_loop in joined:
        joined_loop.source_units = source_units
        if joined_loop.source_type == "SEGMENTS" and original_curves:
            shape = polygon_to_shapely(joined_loop.points)
            from shapely.geometry import Point as ShapelyPoint
            joined_loop.original_curves = [curve for curve in original_curves
                                           if curve.get("layer") == joined_loop.layer
                                           and shape.buffer(curve_tolerance).covers(
                                               ShapelyPoint(*curve.get("midpoint", (math.inf, math.inf))))]
    issues.extend(join_issues)
    unique, direct_duplicates = _deduplicate_loops(direct + joined, tolerance)
    duplicate_count = segment_duplicates + direct_duplicates
    unsupported = unsupported_geometry_entities(source)
    if unsupported:
        issues.append(RepairIssue(
            "unsupported-entity",
            "These geometry entity types are not imported as parts and will be omitted: "
            + ", ".join(unsupported) + ". Review the original drawing and supply supported closed contours.",
        ))
    return DxfRepairPreview(
        source=str(source),
        tolerance=tolerance,
        curve_tolerance=curve_tolerance,
        source_units=source_units,
        loops=unique,
        issues=issues,
        duplicate_entities_removed=duplicate_count,
        endpoints_snapped=snapped,
        closed_contours=len(unique),
        open_contours=sum(1 for issue in issues if issue.kind == "open-contour"),
    )


def analyze_dxf(path: str | Path, tolerance: float = 1e-5,
                curve_tolerance: float = 0.01) -> DxfRepairPreview:
    """Inspect and repair common DXF contour defects for user confirmation."""

    return _extract_loops_report(path, max(float(tolerance), 1e-12), curve_tolerance)


def unsupported_geometry_entities(path: str | Path) -> list[str]:
    """List recognized 2D/3D geometry entities this polygon importer cannot use.

    Annotation and table entities are intentionally ignored. This is intended
    for unattended import validation where silent geometry omission is unsafe.
    """
    unsupported = {"ELLIPSE", "INSERT", "3DFACE", "3DPOLYLINE", "SOLID", "TRACE", "HATCH", "REGION"}
    return sorted({kind for kind, _data in _entities(Path(path)) if kind in unsupported})


def extract_loops(path: str | Path, tolerance: float = 1e-5,
                  curve_tolerance: float = 0.01) -> list[DxfLoop]:
    return analyze_dxf(path, tolerance, curve_tolerance).loops


def _contour_parents(shapes) -> list[int | None]:
    """Choose the nearest enclosing contour and reject intersecting interiors."""

    from shapely import STRtree

    tree = STRtree(shapes)
    parents: list[int | None] = [None] * len(shapes)
    for index, shape in enumerate(shapes):
        for raw_index in tree.query(shape, predicate="intersects"):
            other_index = int(raw_index)
            if other_index <= index:
                continue
            other = shapes[other_index]
            if shape.contains_properly(other):
                child, parent = other_index, index
            elif other.contains_properly(shape):
                child, parent = index, other_index
            elif shape.relate_pattern(other, "T********"):
                raise ValueError(f"DXF contours {index + 1} and {other_index + 1} overlap")
            else:
                # Adjacent stock or parts may share a boundary without overlapping.
                continue
            current = parents[child]
            if current is None or shapes[parent].area < shapes[current].area:
                parents[child] = parent
    return parents


def loops_to_parts(loops: list[DxfLoop], source_name: str = "DXF") -> list[Part]:
    if not loops:
        return []
    shapes = [polygon_to_shapely(loop.points) for loop in loops]
    parents = _contour_parents(shapes)
    outer_indexes = [index for index, parent in enumerate(parents) if parent is None]
    parts: list[Part] = []
    for part_index, outer_index in enumerate(outer_indexes, start=1):
        outer_shape = shapes[outer_index]
        hole_indexes = [index for index, parent in enumerate(parents) if parent == outer_index]
        loop = loops[outer_index]
        hole_loops = [loops[index] for index in hole_indexes]
        parts.append(
            Part(
                name=f"{source_name}-{part_index}",
                outer=shapely_exterior(outer_shape),
                holes=[shapely_exterior(shapes[index]) for index in hole_indexes],
                layer=loop.layer,
                dxf_color=loop.color,
                hole_layers=[hole.layer for hole in hole_loops],
                hole_colors=[hole.color for hole in hole_loops],
                curve_sources=[(item.curve_source or
                                ({"type": "TESSSELLATED_LOOP", "original_curves": item.original_curves}
                                 if item.original_curves else None))
                               for item in [loop, *hole_loops]],
                curve_metrics=[item.exact_metrics for item in [loop, *hole_loops]],
                curve_error_bound=max(item.error_bound for item in [loop, *hole_loops]),
                source_units=loop.source_units,
                source=f"dxf:{source_name}",
            )
        )
    return parts


def import_dxf(path: str | Path, tolerance: float = 1e-5,
               curve_tolerance: float = 0.01) -> list[Part]:
    source = Path(path)
    return loops_to_parts(extract_loops(source, tolerance, curve_tolerance), source.stem)


def loops_to_sheets(loops: list[DxfLoop], source_name: str = "DXF") -> list[Sheet]:
    """Classify top-level closed loops as reusable sheet boundaries."""

    sheet_layers = {"REMNANT", "REMNANT_EXCLUSION", "SHEETS", "SHEET", "SHEET_EXCLUSION", "DEFECT", "CLAMP"}
    candidate_loops = [loop for loop in loops if loop.layer.upper() in sheet_layers] or loops
    shapes = [polygon_to_shapely(loop.points) for loop in candidate_loops]
    parents = _contour_parents(shapes)
    sheets: list[Sheet] = []
    for outer_index, outer_shape in enumerate(shapes):
        if parents[outer_index] is not None:
            continue
        exclusion_indexes = [index for index, parent in enumerate(parents) if parent == outer_index]
        sheets.append(
            Sheet(
                name=f"{source_name}-{len(sheets) + 1}",
                outer=shapely_exterior(outer_shape),
                exclusions=[shapely_exterior(shapes[index]) for index in exclusion_indexes],
                source="remnant-dxf",
            )
        )
    return sheets


def import_remnant_dxf(path: str | Path, tolerance: float = 1e-5):
    source = Path(path)
    return loops_to_sheets(extract_loops(source, tolerance), source.stem)


def _number(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"


def _write_loop(lines: list[str], points: Iterable[Point], layer: str, color: int | None = None) -> None:
    polygon = list(points)
    if len(polygon) < 3:
        return
    lines.extend(["0", "LWPOLYLINE", "8", layer or "CUT"])
    if color is not None:
        lines.extend(["62", str(int(color))])
    lines.extend(["90", str(len(polygon)), "70", "1"])
    for x, y in polygon:
        lines.extend(["10", _number(x), "20", _number(y)])


def _dxf_document(loops: Iterable[tuple[Polygon, str, int | None]]) -> str:
    lines = ["0", "SECTION", "2", "HEADER", "0", "ENDSEC", "0", "SECTION", "2", "ENTITIES"]
    for points, layer, color in loops:
        _write_loop(lines, points, layer, color)
    lines.extend(["0", "ENDSEC", "0", "EOF", ""])
    return "\n".join(lines)


def export_parts_dxf(path: str | Path, parts: Iterable[Part], single_layer: bool = False) -> Path:
    loops: list[tuple[Polygon, str, int | None]] = []
    for part in parts:
        layer = "PARTS" if single_layer else part.layer
        loops.append((part.outer, layer, part.dxf_color))
        loops.extend(
            (
                hole,
                "PARTS" if single_layer else (part.hole_layers[index] if index < len(part.hole_layers) else layer),
                part.hole_colors[index] if index < len(part.hole_colors) else None,
            )
            for index, hole in enumerate(part.holes)
        )
    output = Path(path)
    output.write_text(_dxf_document(loops), encoding="ascii")
    return output


def export_layout_dxf(path: str | Path, layouts: Iterable[LayoutSheet], placements: Iterable[Placement], single_layer: bool = False, output_sheets: bool = True) -> Path:
    layouts = list(layouts)
    placements = list(placements)
    offsets = layout_export_offsets(layouts)
    loops: list[tuple[Polygon, str, int | None]] = []
    if output_sheets:
        for layout in layouts:
            dx, dy = offsets.get(layout.index, (0.0, 0.0))
            shift = lambda points: [(x + dx, y + dy) for x, y in points]
            loops.append((shift(layout.outer), "SHEETS", None))
            loops.extend((shift(hole), "SHEETS", None) for hole in layout.exclusions)
    for placement in placements:
        dx, dy = offsets.get(placement.sheet_index, (0.0, 0.0))
        shift = lambda points: [(x + dx, y + dy) for x, y in points]
        layer = "PARTS" if single_layer else placement.layer
        loops.append((shift(placement.outer), layer, placement.dxf_color))
        loops.extend(
            (
                shift(hole),
                "PARTS" if single_layer else (placement.hole_layers[index] if index < len(placement.hole_layers) else layer),
                placement.hole_colors[index] if index < len(placement.hole_colors) else None,
            )
            for index, hole in enumerate(placement.holes)
        )
    output = Path(path)
    output.write_text(_dxf_document(loops), encoding="ascii")
    return output


def export_remnant_dxf(path: str | Path, sheets: Iterable[Sheet]) -> Path:
    loops: list[tuple[Polygon, str, int | None]] = []
    cursor: float | None = None
    for sheet in sheets:
        min_x, _min_y, max_x, _max_y = bounds(sheet.outer)
        offset_x = 0.0 if cursor is None else cursor + 20.0 - min_x
        cursor = max_x + offset_x
        shift = lambda points: [(x + offset_x, y) for x, y in points]
        loops.append((shift(sheet.outer), "REMNANT", None))
        loops.extend((shift(exclusion), "REMNANT_EXCLUSION", None) for exclusion in sheet.exclusions)
    output = Path(path)
    output.write_text(_dxf_document(loops), encoding="ascii")
    return output

