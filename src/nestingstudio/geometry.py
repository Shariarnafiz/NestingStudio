"""Small, testable polygon utilities used by import, nesting, and reporting."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable

from .models import Point, Polygon


EPSILON = 1e-8


@dataclass(frozen=True)
class GeometryValidity:
    """Structured validity result used by CAD repair and nesting checks."""

    valid: bool
    area: float
    issues: tuple[str, ...] = ()


def _closed_points(points: Iterable[Point]) -> list[Point]:
    result = [(float(x), float(y)) for x, y in points]
    if len(result) > 1 and math.dist(result[0], result[-1]) <= EPSILON:
        result.pop()
    return result


def signed_area(points: Iterable[Point]) -> float:
    polygon = _closed_points(points)
    if len(polygon) < 3:
        return 0.0
    return 0.5 * sum(
        polygon[i][0] * polygon[(i + 1) % len(polygon)][1]
        - polygon[(i + 1) % len(polygon)][0] * polygon[i][1]
        for i in range(len(polygon))
    )


def polygon_area(points: Iterable[Point]) -> float:
    return abs(signed_area(points))


def perimeter(points: Iterable[Point]) -> float:
    polygon = _closed_points(points)
    if len(polygon) < 2:
        return 0.0
    return sum(math.dist(polygon[i], polygon[(i + 1) % len(polygon)]) for i in range(len(polygon)))


def centroid(points: Iterable[Point]) -> Point:
    polygon = _closed_points(points)
    area = signed_area(polygon)
    if abs(area) <= EPSILON:
        if not polygon:
            return 0.0, 0.0
        return (
            sum(point[0] for point in polygon) / len(polygon),
            sum(point[1] for point in polygon) / len(polygon),
        )
    factor = 1.0 / (6.0 * area)
    cx = sum(
        (polygon[i][0] + polygon[(i + 1) % len(polygon)][0])
        * (polygon[i][0] * polygon[(i + 1) % len(polygon)][1] - polygon[(i + 1) % len(polygon)][0] * polygon[i][1])
        for i in range(len(polygon))
    )
    cy = sum(
        (polygon[i][1] + polygon[(i + 1) % len(polygon)][1])
        * (polygon[i][0] * polygon[(i + 1) % len(polygon)][1] - polygon[(i + 1) % len(polygon)][0] * polygon[i][1])
        for i in range(len(polygon))
    )
    return cx * factor, cy * factor


def bounds(points: Iterable[Point]) -> tuple[float, float, float, float]:
    polygon = list(points)
    if not polygon:
        return 0.0, 0.0, 0.0, 0.0
    xs = [point[0] for point in polygon]
    ys = [point[1] for point in polygon]
    return min(xs), min(ys), max(xs), max(ys)


def layout_export_offsets(layouts: Iterable[object], gap: float = 20.0) -> dict[int, Point]:
    """Arrange locally-originated sheets side by side in combined CAD output.

    A single-sheet export preserves its original coordinates. In a combined
    multi-sheet drawing the first sheet remains unchanged and subsequent
    sheets are offset in X so equivalent local coordinates on separate stock
    do not overlap. ``gap`` uses the model's millimetre units.
    """
    if not math.isfinite(gap) or gap < 0:
        raise ValueError("Sheet export gap must be finite and non-negative")
    ordered = sorted(layouts, key=lambda item: item.index)
    offsets: dict[int, Point] = {}
    cursor: float | None = None
    for layout in ordered:
        min_x, _min_y, max_x, _max_y = bounds(layout.outer)
        if cursor is None:
            dx = 0.0
            cursor = max_x
        else:
            dx = cursor + gap - min_x
            cursor = max_x + dx
        offsets[layout.index] = (dx, 0.0)
    return offsets


def transform_polygon(points: Iterable[Point], angle_degrees: float = 0.0, tx: float = 0.0, ty: float = 0.0, origin: Point | None = None) -> Polygon:
    """Rotate around an origin and translate, retaining the original polygon order."""

    polygon = _closed_points(points)
    if origin is None:
        origin = centroid(polygon)
    angle = math.radians(angle_degrees)
    cosine, sine = math.cos(angle), math.sin(angle)
    result: Polygon = []
    for x, y in polygon:
        dx, dy = x - origin[0], y - origin[1]
        result.append((cosine * dx - sine * dy + origin[0] + tx, sine * dx + cosine * dy + origin[1] + ty))
    return result


def rectangle(width: float, height: float) -> Polygon:
    if width <= 0 or height <= 0:
        raise ValueError("Rectangle dimensions must be positive")
    return [(0.0, 0.0), (float(width), 0.0), (float(width), float(height)), (0.0, float(height))]


def circle(radius: float, segments: int = 64) -> Polygon:
    if radius <= 0:
        raise ValueError("Circle radius must be positive")
    if segments < 8:
        raise ValueError("A circle needs at least 8 segments")
    return [
        (radius * math.cos(2.0 * math.pi * index / segments), radius * math.sin(2.0 * math.pi * index / segments))
        for index in range(segments)
    ]


def ring(outer_radius: float, inner_radius: float, segments: int = 64) -> tuple[Polygon, list[Polygon]]:
    if outer_radius <= 0 or inner_radius <= 0 or inner_radius >= outer_radius:
        raise ValueError("Ring radii must satisfy 0 < inner < outer")
    outer = circle(outer_radius, segments)
    inner = list(reversed(circle(inner_radius, segments)))
    return outer, [inner]


def parse_polygon_text(value: str) -> Polygon:
    """Parse ``x,y; x,y; ...`` text into a polygon point list."""

    points: Polygon = []
    for token in value.replace("|", ";").split(";"):
        token = token.strip()
        if not token:
            continue
        parts = [item.strip() for item in token.split(",")]
        if len(parts) != 2:
            raise ValueError(f"Invalid point '{token}'. Use x,y pairs separated by semicolons.")
        try:
            points.append((float(parts[0]), float(parts[1])))
        except ValueError as exc:
            raise ValueError(f"Invalid point '{token}'. Coordinates must be numeric.") from exc
    if len(_closed_points(points)) < 3:
        raise ValueError("A polygon needs at least three distinct points.")
    return _closed_points(points)


def parse_polygon_list(value: str) -> list[Polygon]:
    """Parse one polygon per line for exclusion/defect entry fields."""

    polygons: list[Polygon] = []
    for line in value.splitlines():
        if line.strip():
            polygons.append(parse_polygon_text(line))
    return polygons


def loops_metrics(outer: Polygon, holes: list[Polygon] | None = None) -> dict[str, float | int]:
    holes = holes or []
    return {
        "area": max(0.0, polygon_area(outer) - sum(polygon_area(hole) for hole in holes)),
        "cut_length": perimeter(outer) + sum(perimeter(hole) for hole in holes),
        "pierces": 1 + len(holes),
    }


def polygon_to_shapely(outer: Polygon, holes: list[Polygon] | None = None):
    """Return a valid Shapely polygon, repairing only invalid self-touch artifacts."""

    from shapely.geometry import Polygon as ShapelyPolygon

    holes = holes or []
    polygon = ShapelyPolygon(outer, holes)
    if not polygon.is_valid:
        polygon = polygon.buffer(0)
    if polygon.is_empty:
        raise ValueError("Polygon has no usable area")
    return polygon


def validate_polygon(outer: Polygon, holes: list[Polygon] | None = None, tolerance: float = 1e-6) -> GeometryValidity:
    """Validate original rings before construction; never repair them silently."""

    from shapely.geometry import Polygon as ShapelyPolygon

    def checked_ring(points: Polygon, label: str) -> tuple[list[Point], str | None]:
        try:
            ring = _closed_points(points)
        except (TypeError, ValueError, OverflowError):
            return [], f"{label} has invalid coordinates"
        if any(not math.isfinite(value) for point in ring for value in point):
            return [], f"{label} has non-finite coordinates"
        if len(set(ring)) < 3:
            return [], f"{label} has fewer than three distinct points"
        return ring, None

    shell, error = checked_ring(outer, "outer contour")
    if error:
        return GeometryValidity(False, 0.0, (error,))
    shell_shape = ShapelyPolygon(shell)
    if not shell_shape.is_valid or shell_shape.area <= tolerance * tolerance:
        return GeometryValidity(False, float(shell_shape.area),
                                ("outer contour is invalid or has no usable area",))

    issues: list[str] = []
    valid_rings: list[Polygon] = []
    for index, points in enumerate(holes or [], start=1):
        ring, error = checked_ring(points, f"hole {index}")
        if error:
            issues.append(error)
            continue
        hole_shape = ShapelyPolygon(ring)
        if not hole_shape.is_valid or hole_shape.area <= tolerance * tolerance:
            issues.append(f"hole {index} is invalid or has no usable area")
        elif not shell_shape.contains_properly(hole_shape):
            issues.append(f"hole {index} is outside or touches the outer contour")
        else:
            valid_rings.append(ring)

    shape = ShapelyPolygon(shell, valid_rings)
    if not shape.is_valid:
        issues.append("polygon is self-intersecting or otherwise invalid")
    if shape.area <= tolerance * tolerance:
        issues.append("polygon has no usable area")
    return GeometryValidity(not issues, float(max(0.0, shape.area)), tuple(issues))


def shapely_exterior(polygon) -> Polygon:
    return [(float(x), float(y)) for x, y in polygon.exterior.coords[:-1]]


def shapely_interiors(polygon) -> list[Polygon]:
    return [[(float(x), float(y)) for x, y in interior.coords[:-1]] for interior in polygon.interiors]

