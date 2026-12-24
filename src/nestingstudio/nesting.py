"""Deterministic true-shape nesting with NFP-derived contact candidates.

The solver uses actual polygon containment and intersection operations,
clearance buffers, per-part discrete rotation, interior-hole placement, and
multiple rectangular or irregular sheet instances. It is not presented as an
industrial optimization engine. The NFP mode builds polygon configuration-space
obstacles from triangulated Minkowski sums, then validates every placement with
the source Shapely geometry. It remains a bounded heuristic; a wall-clock
timeout restarts the complete job with deterministic legacy candidates.
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass, field, replace
from functools import lru_cache

from shapely import affinity
from shapely.geometry import Polygon as ShapelyPolygon
from shapely.ops import triangulate, unary_union
from shapely.strtree import STRtree

from .geometry import centroid, polygon_to_shapely
from .models import (
    CancelCallback, LayoutSheet, NestResult, Part, Placement, ProductionJob,
    ProgressCallback, Sheet, validate_job_compatibility,
)


@dataclass
class SolverConfig:
    spacing: float = 0.0
    edge_margin: float = 0.0
    geometry_tolerance: float = 1e-7
    common_line_enabled: bool = False
    common_line_tolerance: float = 0.01
    common_line_optimization: bool = False
    common_line_objective: str = "balanced"
    common_line_weight: float = 0.5
    rotation_step: float = 15.0
    candidate_grid: int = 24
    max_candidates: int = 1800
    max_rotation_candidates: int = 3600
    nfp_time_budget_seconds: float = 0.5
    nfp_vertex_limit: int = 64
    nfp_contact_limit: int = 512
    nfp_max_candidates: int = 256
    nfp_max_convex_pairs: int = 128
    parts_in_parts: bool = True
    candidate_strategy: str = "nfp"
    search_strategy: str = "bottom_left"
    random_seed: int = 0
    continuous_rotation: bool = False
    rotation_refinement_tolerance_deg: float = 0.25
    rotation_refinement_max_evaluations: int = 24
    rotation_refinement_time_budget_seconds: float = 0.15


@dataclass
class _SheetState:
    sheet: Sheet
    index: int
    usable: object
    tolerance_usable: object | None = None
    placed_geometries: list[object] = field(default_factory=list)
    placed_safety_geometries: list[object] = field(default_factory=list)
    placed_metadata: list[tuple[str, str, int | None]] = field(default_factory=list)
    placed_tree: object | None = None
    placed_tree_ids: dict[int, int] = field(default_factory=dict)
    nfp_cache: dict[tuple[bytes, bytes], object] = field(default_factory=dict)
    placed_count: int = 0


class _NFPBudgetExceeded(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason


def _covers_with_tolerance(candidate, usable, tolerance: float, exclusions=(), tolerance_usable=None) -> bool:
    """Check usable-region coverage with bounded numeric tolerance.

    Exclusions are checked topologically first, so boundary contact is legal
    while any interior intersection remains forbidden.
    """

    if candidate.is_empty or not candidate.is_valid:
        return False
    if any(not candidate.relate_pattern(exclusion, "F********") for exclusion in exclusions):
        return False
    if usable.covers(candidate):
        return True
    tolerance = max(0.0, float(tolerance))
    if tolerance == 0.0 or candidate.distance(usable) > tolerance:
        return False
    expanded = tolerance_usable
    if expanded is None:
        expanded = usable.buffer(tolerance, join_style=2)
    return expanded.covers(candidate)


@lru_cache(maxsize=8192)
def _sheet_geometry_cached(outer_key, exclusions_key, edge_margin: float):
    usable = polygon_to_shapely(list(outer_key))
    for loop in exclusions_key:
        exclusion = list(loop)
        usable = usable.difference(polygon_to_shapely(exclusion))
    if edge_margin > 0:
        usable = usable.buffer(-edge_margin, join_style=2)
    return usable


def _sheet_geometry(sheet: Sheet, edge_margin: float):
    outer_key = tuple((float(x), float(y)) for x, y in sheet.outer)
    exclusions_key = tuple(tuple((float(x), float(y)) for x, y in loop) for loop in sheet.exclusions)
    return _sheet_geometry_cached(outer_key, exclusions_key, float(edge_margin))


def _rotations(part: Part, fallback_step: float, max_candidates: int = 3600) -> list[float]:
    if not part.allow_rotation:
        angles = [0.0]
    elif part.rotation_angles:
        angles = [round(float(angle) % 360.0, 6) for angle in part.rotation_angles]
        angles = list(dict.fromkeys(angles)) or [0.0]
    else:
        step = part.rotation_step if part.rotation_step > 0 else fallback_step
        step = max(0.1, min(360.0, step))
        cap = max(1, int(max_candidates))
        count = max(1, min(cap, int(math.ceil(360.0 / step))))
        # If the requested grid exceeds the cap, distribute the capped samples
        # around the full circle instead of silently omitting later orientations.
        effective_step = 360.0 / count if math.ceil(360.0 / step) > cap else step
        angles = [round((index * effective_step) % 360.0, 6) for index in range(count)]
    if part.rotation_intervals:
        def in_interval(angle: float, interval) -> bool:
            start, end = float(interval[0]) % 360.0, float(interval[1]) % 360.0
            value = angle % 360.0
            return start - 1e-7 <= value <= end + 1e-7 if start <= end else value >= start - 1e-7 or value <= end + 1e-7
        angles = [angle for angle in angles if any(in_interval(angle, span) for span in part.rotation_intervals)]
    if part.grain_angle is not None:
        base_angles = (float(part.grain_angle) % 360.0, (float(part.grain_angle) + 180.0) % 360.0)
        tolerance = max(0.0, float(part.tilt_tolerance))

        def within_grain(angle: float) -> bool:
            return any(abs(((angle - base + 180.0) % 360.0) - 180.0) <= tolerance + 1e-7 for base in base_angles)

        angles = [angle for angle in angles if within_grain(angle)]
    return angles[:max(1, int(max_candidates))]


def _rotation_allowed(part: Part, angle: float, config: SolverConfig) -> bool:
    """Check a proposed continuous angle against explicit and grain bounds."""
    value = float(angle) % 360.0
    if not part.allow_rotation and abs(((value + 180.0) % 360.0) - 180.0) > 1e-6:
        return False
    if part.rotation_angles:
        if not any(abs(((value - item + 180.0) % 360.0) - 180.0) <= 1e-5
                   for item in part.rotation_angles):
            return False
    if part.rotation_intervals:
        matched = False
        for start, end in part.rotation_intervals:
            start, end = float(start) % 360.0, float(end) % 360.0
            matched |= (start - 1e-8 <= value <= end + 1e-8 if start <= end
                        else value >= start - 1e-8 or value <= end + 1e-8)
        if not matched:
            return False
    if part.grain_angle is not None:
        tolerance = max(0.0, float(part.tilt_tolerance))
        if not any(abs(((value - base + 180.0) % 360.0) - 180.0) <= tolerance + 1e-7
                   for base in (float(part.grain_angle) % 360.0, (float(part.grain_angle) + 180.0) % 360.0)):
            return False
    return True


def _boundary_points(geometry, limit: int = 48):
    if geometry.is_empty:
        return []
    if geometry.geom_type == "Polygon":
        points = list(geometry.exterior.coords[:-1])
        for interior in geometry.interiors:
            points.extend(interior.coords[:-1])
    elif geometry.geom_type == "MultiPolygon":
        points = []
        for polygon in geometry.geoms:
            points.extend(polygon.exterior.coords[:-1])
            for interior in polygon.interiors:
                points.extend(interior.coords[:-1])
    else:
        points = list(geometry.boundary.coords) if hasattr(geometry.boundary, "coords") else []
    if len(points) <= limit:
        return points
    stride = max(1, len(points) // limit)
    return points[::stride][:limit]


def _polygon_components(geometry):
    if geometry.is_empty:
        return []
    if geometry.geom_type == "Polygon":
        return [geometry]
    if geometry.geom_type == "MultiPolygon":
        return list(geometry.geoms)
    return [item for item in getattr(geometry, "geoms", []) if item.geom_type == "Polygon"]


@lru_cache(maxsize=128)
def _convex_decomposition_cached(geometry_wkb: bytes):
    """Return cached non-overlapping convex polygon cells for one geometry."""
    from shapely.wkb import loads

    geometry = loads(geometry_wkb)

    cells = []
    for polygon in _polygon_components(geometry):
        hull = polygon.convex_hull
        if not polygon.interiors and hull.area - polygon.area <= max(1e-9, polygon.area * 1e-10):
            cells.append(hull)
            continue
        cells.extend(
            triangle
            for triangle in triangulate(polygon)
            if polygon.covers(triangle) and triangle.area > 1e-12
        )
    return tuple(cells)


def _convex_decomposition(geometry):
    # Reuse triangulation for repeated copies and angle/search strategies.
    # WKB keys work on both Shapely 1.x and 2.x geometry implementations.
    return _convex_decomposition_cached(bytes(geometry.wkb))


@lru_cache(maxsize=8192)
def _minkowski_sum_convex(first_vertices: tuple[tuple[float, float], ...], second_vertices: tuple[tuple[float, float], ...]):
    """Minkowski sum of two convex vertex sets, cached by stable coordinates."""

    from shapely.geometry import MultiPoint

    return MultiPoint(
        [(ax + bx, ay + by) for ax, ay in first_vertices for bx, by in second_vertices]
    ).convex_hull


def _minkowski_sum(first, second, checkpoint=None):
    """Build polygonal Minkowski sum through convex decomposition cells."""

    first_cells = _convex_decomposition(first)
    second_cells = _convex_decomposition(second)
    if not first_cells or not second_cells:
        return ShapelyPolygon()
    sums = []
    for first_cell in first_cells:
        if checkpoint is not None and not checkpoint():
            return ShapelyPolygon()
        first_vertices = tuple((float(x), float(y)) for x, y in list(first_cell.exterior.coords)[:-1])
        for second_cell in second_cells:
            if checkpoint is not None and not checkpoint():
                return ShapelyPolygon()
            second_vertices = tuple((float(x), float(y)) for x, y in list(second_cell.exterior.coords)[:-1])
            sums.append(_minkowski_sum_convex(first_vertices, second_vertices))
    return unary_union(sums)


def _nfp_forbidden_translations(obstacle, moving, checkpoint=None):
    """Return the no-fit polygon of translations that make interiors collide.

    If `moving` is translated by a vector in this geometry, it intersects the
    stationary obstacle. Its boundary supplies exact vertex/edge contact
    candidates; final acceptance still uses the unapproximated source shapes.
    """

    reflected = affinity.scale(moving, xfact=-1.0, yfact=-1.0, origin=(0.0, 0.0))
    return _minkowski_sum(obstacle, reflected, checkpoint)


def _sample_boundary_points(geometry, limit: int):
    points = _boundary_points(geometry, limit=max(1, int(limit)))
    if len(points) <= limit:
        return points
    stride = (len(points) - 1) / max(1, limit - 1)
    return [points[round(index * stride)] for index in range(limit)]


def _nfp_contact_translations(base, usable, state: _SheetState, config: SolverConfig, checkpoint=None):
    """Candidate translations from usable-boundary and obstacle NFP vertices."""

    minx, miny, maxx, maxy = base.bounds
    usable_minx, usable_miny, usable_maxx, usable_maxy = usable.bounds
    base_points = _sample_boundary_points(base, config.nfp_vertex_limit)
    contact_cap = max(1, int(config.nfp_contact_limit))
    contact_pool: dict[tuple[int, int], tuple[float, float]] = {}

    def add_contact(x: float, y: float):
        if not (usable_minx - maxx - 1e-7 <= x <= usable_maxx - minx + 1e-7):
            return
        if not (usable_miny - maxy - 1e-7 <= y <= usable_maxy - miny + 1e-7):
            return
        key = (round(x * 100_000), round(y * 100_000))
        contact_pool.setdefault(key, (float(x), float(y)))
        # Keep memory proportional to the configured budget while preserving
        # the earliest bottom-left contact candidates.
        if len(contact_pool) > 2 * contact_cap:
            keep = sorted(contact_pool.values(), key=lambda point: (point[1], point[0]))[:contact_cap]
            contact_pool.clear()
            contact_pool.update({(round(px * 100_000), round(py * 100_000)): (px, py)
                                 for px, py in keep})

    # Align each moving vertex with each sheet/exclusion boundary vertex. Invalid
    # placements are filtered by exact sheet coverage and collision checks.
    checkpoint_counter = 0
    for anchor_x, anchor_y in _sample_boundary_points(usable, config.nfp_vertex_limit):
        if checkpoint is not None and not checkpoint():
            return []
        for point_x, point_y in base_points:
            add_contact(anchor_x - point_x, anchor_y - point_y)
            checkpoint_counter += 1
            if checkpoint is not None and checkpoint_counter % 256 == 0 and not checkpoint():
                return []

    for existing in (state.placed_safety_geometries or state.placed_geometries):
        if checkpoint is not None and not checkpoint():
            return []
        obstacle = existing.buffer(config.spacing, join_style=2) if config.spacing > 0 else existing
        obstacle_minx, obstacle_miny, _obstacle_maxx, _obstacle_maxy = obstacle.bounds
        base_minx, base_miny, _base_maxx, _base_maxy = base.bounds
        normalized_obstacle = affinity.translate(obstacle, xoff=-obstacle_minx, yoff=-obstacle_miny)
        normalized_base = affinity.translate(base, xoff=-base_minx, yoff=-base_miny)
        cache_key = (bytes(normalized_obstacle.wkb), bytes(normalized_base.wkb))
        normalized_nfp = state.nfp_cache.get(cache_key)
        if normalized_nfp is None:
            obstacle_cells = _convex_decomposition(normalized_obstacle)
            moving_cells = _convex_decomposition(normalized_base)
            pair_count = len(obstacle_cells) * len(moving_cells)
            if pair_count > max(0, int(config.nfp_max_convex_pairs)):
                raise _NFPBudgetExceeded(
                    f"convex decomposition pair budget exceeded ({pair_count} > {config.nfp_max_convex_pairs})"
                )
            normalized_nfp = _nfp_forbidden_translations(normalized_obstacle, normalized_base, checkpoint)
            if not normalized_nfp.is_empty and len(state.nfp_cache) < 64:
                state.nfp_cache[cache_key] = normalized_nfp
        nfp = affinity.translate(normalized_nfp,
                                 xoff=obstacle_minx - base_minx,
                                 yoff=obstacle_miny - base_miny)
        if checkpoint is not None and not checkpoint():
            return []
        for x, y in _sample_boundary_points(nfp, config.nfp_vertex_limit * 2):
            add_contact(float(x), float(y))
            checkpoint_counter += 1
            if checkpoint is not None and checkpoint_counter % 256 == 0 and not checkpoint():
                return []

    # Keep deterministic bottom-left order and coalesce near-identical contacts.
    return sorted(contact_pool.values(), key=lambda point: (point[1], point[0]))[:contact_cap]


def _candidate_translations(base, usable, state: _SheetState, config: SolverConfig, checkpoint=None):
    minx, miny, maxx, maxy = base.bounds
    usable_minx, usable_miny, usable_maxx, usable_maxy = usable.bounds
    candidates: list[tuple[float, float]] = [
        (usable_minx - minx, usable_miny - miny),
        (usable_minx - minx, usable_maxy - maxy),
        (usable_maxx - maxx, usable_miny - miny),
        (usable_maxx - maxx, usable_maxy - maxy),
    ]
    if config.candidate_strategy == "nfp":
        candidates.extend(_nfp_contact_translations(base, usable, state, config, checkpoint))
    else:
        anchors = _boundary_points(usable)
        for existing in (state.placed_safety_geometries or state.placed_geometries):
            anchors.extend(_boundary_points(existing, 24))
        base_points = _boundary_points(base, 32)
        for anchor_x, anchor_y in anchors[:96]:
            for point_x, point_y in base_points[:32]:
                candidates.append((anchor_x - point_x, anchor_y - point_y))
    for existing in (state.placed_safety_geometries or state.placed_geometries):
        geometries = existing.geoms if existing.geom_type == "MultiPolygon" else (existing,)
        for polygon in geometries:
            for interior in getattr(polygon, "interiors", []):
                hole = ShapelyPolygon(interior)
                point = hole.representative_point()
                base_center = base.representative_point()
                candidates.append((point.x - base_center.x, point.y - base_center.y))

    contacts_end = len(candidates)
    width = max(usable_maxx - usable_minx, 0.0)
    height = max(usable_maxy - usable_miny, 0.0)
    grid = max(4, min(48, config.candidate_grid))
    if width > 0 and height > 0:
        for row in range(grid + 1):
            y = usable_miny + height * row / grid
            for column in range(grid + 1):
                x = usable_minx + width * column / grid
                candidates.append((x - minx, y - miny))

    # Preserve the four bounding-box corners first. NFP contacts follow in
    # bottom-left order, then deterministic grid points act as fallback.
    corners = candidates[:4]
    contact_candidates = candidates[4:contacts_end]
    if config.candidate_strategy == "nfp":
        contact_candidates.sort(key=lambda candidate: (candidate[1], candidate[0]))
    priority = corners + contact_candidates
    fallback = candidates[contacts_end:]
    unique: dict[tuple[float, float], tuple[float, float]] = {}
    ordered = []
    for x, y in priority:
        key = (round(x, 5), round(y, 5))
        if key not in unique:
            unique[key] = (x, y)
            ordered.append((x, y))
    priority_count = len(ordered)
    for x, y in fallback:
        key = (round(x, 5), round(y, 5))
        if key not in unique:
            unique[key] = (x, y)
            ordered.append((x, y))
    max_candidates = max(1, int(config.max_candidates))
    if config.candidate_strategy == "nfp":
        max_candidates = min(max_candidates, max(1, int(config.nfp_max_candidates)))
    # Keep a deterministic fraction for grid fallback: a finite NFP contact
    # sample can miss feasible contacts on high-vertex concave boundaries.
    reserve = (
        min(len(fallback), max(1, max_candidates // 4))
        if fallback and config.candidate_strategy == "nfp" else 0
    )
    priority_limit = max(1, max_candidates - reserve)
    selected = ordered[:min(priority_count, priority_limit)]
    selected.extend(ordered[priority_count:priority_count + max_candidates - len(selected)])
    return selected


def _has_clearance(candidate, existing, spacing: float, tolerance: float = 1e-7) -> bool:
    """Permit exact boundary contact, but never positive-area overlap."""

    if not candidate.relate_pattern(existing, "F********"):
        return False
    spacing = max(0.0, float(spacing))
    if spacing == 0.0:
        return True
    return candidate.distance(existing) + max(0.0, float(tolerance)) >= spacing


def _index_placed(state: _SheetState):
    # Tree rebuild cost exceeds a direct scan for small nests.
    indexed = state.placed_safety_geometries or state.placed_geometries
    state.placed_tree = STRtree(indexed) if len(indexed) >= 16 else None
    state.placed_tree_ids = {id(geometry): index for index, geometry in enumerate(indexed)}


def _nearby_placed(state: _SheetState, candidate, spacing: float):
    """Spatially prefilter exact tests without dropping possible contacts."""
    geometries = state.placed_safety_geometries or state.placed_geometries
    if state.placed_tree is None:
        return geometries
    minx, miny, maxx, maxy = candidate.bounds
    radius = max(0.0, float(spacing))
    query = ShapelyPolygon([
        (minx - radius, miny - radius), (maxx + radius, miny - radius),
        (maxx + radius, maxy + radius), (minx - radius, maxy + radius),
    ])
    hits = state.placed_tree.query(query)
    nearby = []
    for hit in hits:
        if isinstance(hit, int) or type(hit).__module__.startswith("numpy"):
            index = int(hit)
            if 0 <= index < len(geometries):
                nearby.append(geometries[index])
        else:  # Shapely 1.x returns geometry objects from STRtree.query.
            index = state.placed_tree_ids.get(id(hit))
            if index is not None:
                nearby.append(geometries[index])
    return nearby


def _best_for_sheet(part: Part, state: _SheetState, config: SolverConfig, rng=None, checkpoint=None):
    if state.usable.is_empty:
        return None
    origin = centroid(part.outer)
    source_shape = polygon_to_shapely(part.outer, part.holes)
    from .common_line import shared_outer_edge_length
    exclusions = [polygon_to_shapely(loop) for loop in state.sheet.exclusions]
    best = None
    evaluated: set[float] = set()
    angle_scores: dict[float, tuple | None] = {}
    refinement_started = 0.0
    refinement_evaluations = 0
    refining = False

    def evaluate_angle(angle: float):
        nonlocal best, refinement_evaluations
        angle = float(angle) % 360.0
        angle_key = round(angle, 8)
        if angle_key in evaluated or not _rotation_allowed(part, angle, config):
            return None
        evaluated.add(angle_key)
        if refining:
            refinement_evaluations += 1
        if checkpoint is not None and not checkpoint():
            return None
        rotated = affinity.rotate(source_shape, angle, origin=origin, use_radians=False)
        local_best = None
        for tx, ty in _candidate_translations(rotated, state.usable, state, config, checkpoint):
            if checkpoint is not None and not checkpoint():
                return None
            candidate = affinity.translate(rotated, xoff=tx, yoff=ty)
            curve_error = max(0.0, float(part.curve_error_bound))
            safety_candidate = (candidate.buffer(curve_error * 1.01 + 1e-9, quad_segs=32)
                                if curve_error > 0 else candidate)
            if not _covers_with_tolerance(
                safety_candidate, state.usable, config.geometry_tolerance, exclusions,
                state.tolerance_usable,
            ):
                continue
            nested = False
            nearby = _nearby_placed(state, candidate, config.spacing + curve_error)
            if config.parts_in_parts:
                for existing in nearby:
                    existing_polygons = existing.geoms if existing.geom_type == "MultiPolygon" else (existing,)
                    if any(ShapelyPolygon(interior).covers(safety_candidate)
                           for polygon in existing_polygons for interior in getattr(polygon, "interiors", [])):
                        nested = True
                        break
            if not config.parts_in_parts:
                # A part placed inside an existing polygon's interior ring is
                # intentionally disallowed when hole filling is disabled.
                inside_existing_hole = any(
                    any(ShapelyPolygon(interior).intersects(safety_candidate)
                        for interior in getattr(polygon, "interiors", []))
                    for existing in nearby
                    for polygon in (existing.geoms if existing.geom_type == "MultiPolygon" else (existing,))
                )
                if inside_existing_hole or any(existing.contains(safety_candidate.representative_point())
                                                for existing in (state.placed_safety_geometries or state.placed_geometries)):
                    continue
            if any(
                not _has_clearance(safety_candidate, existing, config.spacing, config.geometry_tolerance)
                for existing in nearby
            ):
                continue
            if config.search_strategy == "randomized":
                position_score = (rng.random() if rng is not None else 0.0, candidate.bounds[1], candidate.bounds[0])
            elif config.search_strategy == "compact" and state.placed_geometries:
                bounds = [geometry.bounds for geometry in state.placed_geometries] + [candidate.bounds]
                span_x = max(item[2] for item in bounds) - min(item[0] for item in bounds)
                span_y = max(item[3] for item in bounds) - min(item[1] for item in bounds)
                position_score = (span_x * span_y, candidate.bounds[1], candidate.bounds[0])
            elif config.search_strategy == "top_left":
                position_score = (-candidate.bounds[3], candidate.bounds[0], candidate.bounds[1])
            else:
                position_score = (candidate.bounds[1], candidate.bounds[0], 0.0)
            score = (0 if nested else 1, *position_score, -candidate.area, angle)
            if config.common_line_optimization:
                metadata = (part.layer, part.color, part.dxf_color)
                shared_length = sum(
                    shared_outer_edge_length(candidate, existing, config.common_line_tolerance)
                    for existing, existing_metadata in zip(state.placed_geometries, state.placed_metadata)
                    if metadata == existing_metadata
                )
                if config.common_line_objective == "shared_cut":
                    score = (score[0], -shared_length, *score[1:])
                elif config.common_line_objective == "balanced":
                    minx, miny, maxx, maxy = state.usable.bounds
                    pos_cost = ((candidate.bounds[1] - miny) / max(1.0, maxy - miny)
                                + (candidate.bounds[0] - minx) / max(1.0, maxx - minx))
                    perimeter_scale = max(1.0, float(part.metrics()["cut_length"]))
                    weight = max(0.0, min(1.0, float(config.common_line_weight)))
                    blended = (1.0 - weight) * pos_cost - weight * shared_length / perimeter_scale
                    score = (score[0], blended, *score[1:])
                else:
                    score = (score[0], *position_score, -shared_length, -candidate.area, angle)
            if local_best is None or score < local_best[0]:
                local_best = (score, angle, tx, ty, candidate)
            if best is None or score < best[0]:
                best = (score, angle, tx, ty, candidate)
        angle_scores[angle_key] = local_best[0] if local_best is not None else None
        return angle_scores[angle_key]

    base_angles = _rotations(part, config.rotation_step, config.max_rotation_candidates)
    if config.continuous_rotation and not part.rotation_angles:
        # Add interval endpoints and midpoints so narrow user-permitted bands
        # are represented even when the legacy coarse increment is large.
        if part.rotation_intervals:
            for start, end in part.rotation_intervals:
                start, end = float(start) % 360.0, float(end) % 360.0
                span = (end - start) % 360.0
                base_angles.extend((start, (start + span / 2.0) % 360.0, end))
        if part.grain_angle is not None:
            grain, tol = float(part.grain_angle) % 360.0, max(0.0, float(part.tilt_tolerance))
            base_angles.extend((grain, (grain + 180.0) % 360.0,
                                (grain - tol) % 360.0, (grain + tol) % 360.0,
                                (grain + 180.0 - tol) % 360.0, (grain + 180.0 + tol) % 360.0))
        base_angles = list(dict.fromkeys(round(a % 360.0, 8) for a in base_angles))
    for angle in base_angles:
        evaluate_angle(angle)
    refinement_started = time.perf_counter()

    # Bounded golden-section local refinement around the best coarse angle.
    # Placement score is discontinuous, so retain the best exactly validated
    # sample seen and stop at both angular and work/time budgets.
    if (config.continuous_rotation and best is not None and not part.rotation_angles
            and config.rotation_refinement_max_evaluations > 0):
        step = max(0.1, min(360.0, part.rotation_step if part.rotation_step > 0 else config.rotation_step))
        center = best[1]
        half_span = step / 2.0
        if part.rotation_intervals:
            for start, end in part.rotation_intervals:
                start, end = float(start) % 360.0, float(end) % 360.0
                span = (end - start) % 360.0
                relative = (center - start) % 360.0
                if relative <= span + 1e-8:
                    half_span = min(half_span, span / 2.0)
                    break
        if part.grain_angle is not None:
            half_span = min(half_span, max(0.0, float(part.tilt_tolerance)))
        left, right = center - half_span, center + half_span
        phi = (math.sqrt(5.0) - 1.0) / 2.0
        x1, x2 = right - phi * (right - left), left + phi * (right - left)
        extra = 0
        refining = True
        if config.rotation_refinement_max_evaluations < 2:
            refining = False
            s1 = s2 = None
        else:
            s1, s2 = evaluate_angle(x1), evaluate_angle(x2)
        extra = refinement_evaluations
        while (s1 is not None or s2 is not None) and (right - left > max(1e-4, config.rotation_refinement_tolerance_deg)
               and extra < max(0, int(config.rotation_refinement_max_evaluations))
               and time.perf_counter() - refinement_started < max(0.0, config.rotation_refinement_time_budget_seconds)
               and (checkpoint is None or checkpoint())):
            def objective(value):
                return value if value is not None else (float("inf"),)
            if objective(s1) <= objective(s2):
                right, x2, s2 = x2, x1, s1
                x1 = right - phi * (right - left)
                s1 = evaluate_angle(x1)
            else:
                left, x1, s1 = x1, x2, s2
                x2 = left + phi * (right - left)
                s2 = evaluate_angle(x2)
            extra = refinement_evaluations
    if checkpoint is not None and not checkpoint():
        return None
    return best


def _nest_parts_once(
    parts: list[Part],
    sheets: list[Sheet],
    config: SolverConfig | None = None,
    progress: ProgressCallback | None = None,
    cancel: CancelCallback | None = None,
    checkpoint: CancelCallback | None = None,
    job: ProductionJob | None = None,
    nfp_deadline: float | None = None,
) -> NestResult:
    """Place part copies on available sheets using actual polygon geometry."""

    config = config or SolverConfig()
    job = validate_job_compatibility(parts, sheets, job)
    started = time.perf_counter()
    states: list[_SheetState] = []
    for sheet in sheets:
        for _ in range(max(0, sheet.quantity)):
            try:
                usable = _sheet_geometry(sheet, config.edge_margin)
            except (ValueError, TypeError):
                continue
            tolerance_usable = (
                usable.buffer(max(0.0, config.geometry_tolerance), join_style=2)
                if config.geometry_tolerance > 0 else usable
            )
            states.append(_SheetState(
                sheet=sheet, index=len(states), usable=usable,
                tolerance_usable=tolerance_usable,
            ))

    rng = random.Random(config.random_seed)
    work: list[tuple[Part, int]] = []
    priorities = sorted({part.priority for part in parts}, reverse=True)
    for priority in priorities:
        group = [
            (part, copy_index)
            for part in parts if part.priority == priority
            for copy_index in range(max(0, part.quantity))
        ]
        if config.search_strategy == "randomized":
            rng.shuffle(group)
        elif config.search_strategy == "small_first":
            group.sort(key=lambda item: (float(item[0].metrics()["area"]), item[0].name))
        else:
            group.sort(key=lambda item: (-float(item[0].metrics()["area"]), item[0].name))
        work.extend(group)

    result = NestResult(parameters={
        "spacing": config.spacing,
        "geometry_tolerance": config.geometry_tolerance,
        "edge_margin": config.edge_margin,
        "rotation_step": config.rotation_step,
        "common_line_optimization": config.common_line_optimization,
        "common_line_objective": config.common_line_objective,
        "common_line_weight": config.common_line_weight,
        "max_rotation_candidates": config.max_rotation_candidates,
        "parts_in_parts": config.parts_in_parts,
        "candidate_strategy": config.candidate_strategy,
        "nfp_time_budget_seconds": config.nfp_time_budget_seconds,
        "nfp_vertex_limit": config.nfp_vertex_limit,
        "nfp_contact_limit": config.nfp_contact_limit,
        "nfp_max_candidates": config.nfp_max_candidates,
        "nfp_max_convex_pairs": config.nfp_max_convex_pairs,
        "search_strategy": config.search_strategy,
        "random_seed": config.random_seed,
        "job_material": job.material,
        "job_thickness": job.thickness,
        "algorithm": "triangulated Minkowski NFP contact candidates with exact Shapely placement validation"
        if config.candidate_strategy == "nfp"
        else "legacy boundary and grid candidates with exact Shapely placement validation",
    })
    total = len(work)
    was_cancelled = False

    def guarded_checkpoint():
        if checkpoint is not None and not checkpoint():
            return False
        if nfp_deadline is not None and time.perf_counter() >= nfp_deadline:
            raise _NFPBudgetExceeded("wall-clock NFP budget exceeded")
        return True

    for work_index, (part, copy_index) in enumerate(work, start=1):
        if (cancel and cancel()) or (checkpoint and not checkpoint()):
            was_cancelled = True
            result.unplaced.extend(item.name for item, _ in work[work_index - 1 :])
            break
        candidates: list[tuple[tuple, _SheetState, tuple]] = []
        try:
            for state in states:
                candidate = _best_for_sheet(part, state, config, rng, guarded_checkpoint)
                if (cancel and cancel()) or (checkpoint and not checkpoint()):
                    was_cancelled = True
                    break
                if candidate is not None:
                    score, angle, tx, ty, _shape = candidate
                    candidates.append(((state.index, *score), state, candidate))
        except _NFPBudgetExceeded:
            # Do not retain a prefix produced by a wall-clock-limited search:
            # host load can otherwise move the fallback boundary between
            # copies and make the same seed produce different layouts. The
            # outer wrapper restarts the complete job with the deterministic
            # legacy strategy.
            raise
        if was_cancelled:
            result.unplaced.extend(item.name for item, _ in work[work_index - 1 :])
            break
        if not candidates:
            result.unplaced.append(part.name)
        else:
            _state_score, state, candidate = min(candidates, key=lambda item: item[0])
            _score, angle, tx, ty, candidate_shape = candidate
            state.placed_geometries.append(candidate_shape)
            curve_error = max(0.0, float(part.curve_error_bound))
            state.placed_safety_geometries.append(
                candidate_shape.buffer(curve_error * 1.01 + 1e-9, quad_segs=32)
                if curve_error > 0 else candidate_shape
            )
            state.placed_metadata.append((part.layer, part.color, part.dxf_color))
            _index_placed(state)
            state.placed_count += 1
            # Publish the same vertices that passed collision and boundary
            # checks. Recomputing the transform in Python trigonometry can
            # round a zero-gap shared boundary into a tiny positive overlap.
            placed_outer = [(float(x), float(y)) for x, y in candidate_shape.exterior.coords[:-1]]
            placed_holes = [
                [(float(x), float(y)) for x, y in ring.coords[:-1]]
                for ring in candidate_shape.interiors
            ]
            result.placements.append(
                Placement(
                    part_id=part.id,
                    part_name=part.name,
                    sheet_id=state.sheet.id,
                    sheet_index=state.index,
                    copy_index=copy_index + 1,
                    rotation=angle,
                    translation=(tx, ty),
                    outer=placed_outer,
                    holes=placed_holes,
                    layer=part.layer,
                    color=part.color,
                    dxf_color=part.dxf_color,
                    hole_layers=list(part.hole_layers),
                    hole_colors=list(part.hole_colors),
                )
            )
        if progress:
            progress(work_index, total, f"Placed {len(result.placements)} of {total} copies")

    result.parameters["cancelled"] = was_cancelled
    if config.common_line_enabled or config.common_line_optimization:
        from .common_line import analyze_common_lines

        result.parameters["common_line_analysis"] = analyze_common_lines(
            result.placements, config.common_line_tolerance, {part.id: part for part in parts}
        )

    for state in states:
        if state.placed_count:
            result.layouts.append(
                LayoutSheet(
                    index=state.index,
                    sheet_id=state.sheet.id,
                    name=state.sheet.name,
                    outer=state.sheet.outer,
                    exclusions=state.sheet.exclusions,
                    material=state.sheet.material,
                    thickness=state.sheet.thickness,
                    unit_cost=state.sheet.unit_cost,
                    currency=state.sheet.currency,
                    additional_cost=state.sheet.additional_cost,
                )
            )
    usable_area = sum(state.usable.area for state in states if state.placed_count)
    parts_by_id = {part.id: part for part in parts}
    placed_area = sum(float(parts_by_id[placement.part_id].metrics()["area"])
                      for placement in result.placements if placement.part_id in parts_by_id)
    result.utilization = placed_area / usable_area if usable_area > 0 else 0.0
    result.elapsed_seconds = time.perf_counter() - started
    return result


def _nest_with_nfp(
    parts: list[Part],
    sheets: list[Sheet],
    config: SolverConfig | None = None,
    progress: ProgressCallback | None = None,
    cancel: CancelCallback | None = None,
    checkpoint: CancelCallback | None = None,
    job: ProductionJob | None = None,
) -> NestResult:
    """Run bounded NFP search with a deterministic legacy restart on timeout.

    Every completed NFP placement has the same exact Shapely acceptance checks
    as the legacy solver. If the configured NFP wall-clock budget expires, the
    incomplete candidate search and all NFP prefix placements are discarded,
    then the complete job is rerun with legacy candidates. Restarting the
    complete job prevents host-load-dependent fallback boundaries from making
    a fixed seed produce different layouts.
    """
    config = config or SolverConfig()
    budget = max(0.0, float(config.nfp_time_budget_seconds))
    if config.candidate_strategy != "nfp":
        return _nest_parts_once(parts, sheets, config, progress, cancel, checkpoint, job)
    if budget <= 0:
        fallback = replace(config, candidate_strategy="legacy")
        result = _nest_parts_once(parts, sheets, fallback, progress, cancel, checkpoint, job)
        result.parameters.update({"nfp_fallback": "zero time budget", "nfp_elapsed_seconds": 0.0})
        return result
    started = time.perf_counter()
    try:
        return _nest_parts_once(
            parts, sheets, config, progress, cancel, checkpoint, job,
            nfp_deadline=started + budget,
        )
    except _NFPBudgetExceeded as budget_error:
        elapsed = time.perf_counter() - started
        fallback = replace(config, candidate_strategy="legacy")
        result = _nest_parts_once(parts, sheets, fallback, progress, cancel, checkpoint, job)
        result.parameters.update({
            "candidate_strategy": "legacy",
            "requested_candidate_strategy": "nfp",
            "nfp_fallback": f"{budget_error.reason}; complete legacy restart",
            "nfp_elapsed_seconds": elapsed,
            "nfp_time_budget_seconds": budget,
        })
        return result


def nest_parts(
    parts: list[Part],
    sheets: list[Sheet],
    config: SolverConfig | None = None,
    progress: ProgressCallback | None = None,
    cancel: CancelCallback | None = None,
    checkpoint: CancelCallback | None = None,
    job: ProductionJob | None = None,
) -> NestResult:
    """Run baseline placement, or compare it with actively aligned layouts.

    The active mode performs two independently validated solver runs. It
    returns the best according to the selected objective, retaining the
    conventional layout whenever common-line search brings no objective gain.
    Shared paths remain estimates; this does not build machine toolpaths.
    """
    config = config or SolverConfig()
    if not config.common_line_optimization:
        return _nest_with_nfp(parts, sheets, config, progress, cancel, checkpoint, job)
    if config.common_line_objective not in {"utilization", "shared_cut", "balanced"}:
        raise ValueError("common-line objective must be utilization, shared_cut, or balanced")
    weight = max(0.0, min(1.0, float(config.common_line_weight)))
    common = replace(config, common_line_enabled=True, common_line_optimization=True,
                     common_line_weight=weight)
    baseline_config = replace(common, common_line_optimization=False)
    baseline = _nest_with_nfp(parts, sheets, baseline_config, None, cancel, checkpoint, job)
    if cancel and cancel():
        return baseline
    optimized = _nest_with_nfp(parts, sheets, common, progress, cancel, checkpoint, job)
    opt_util, opt_sheets = optimized.utilization, len(optimized.layouts)
    from .progressive import validate_candidate

    if not validate_candidate(parts, sheets, baseline, baseline_config, job):
        raise RuntimeError("Conventional common-line comparison layout failed independent geometry validation")
    optimized_valid = validate_candidate(parts, sheets, optimized, common, job)
    if not optimized_valid:
        optimized = baseline
        selected = "conventional_fallback_invalid_candidate"
    else:
        def metrics(result):
            analysis = result.parameters.get("common_line_analysis", {})
            return (float(analysis.get("shared_length", 0.0)),
                    float(analysis.get("baseline_cut_length", 0.0)),
                    float(analysis.get("estimated_cut_length", 0.0)))

        base_shared, base_raw_cut, base_cut = metrics(baseline)
        opt_shared, opt_raw_cut, opt_cut = metrics(optimized)

        def rank(result):
            shared, raw_cut, _after_cut = metrics(result)
            placed, sheets_used, utilization = result.placed_count, len(result.layouts), result.utilization
            shared_ratio = min(1.0, shared / max(1.0, raw_cut))
            if config.common_line_objective == "shared_cut":
                return (-placed, -shared, -utilization, sheets_used)
            if config.common_line_objective == "balanced":
                return (-placed, -((1.0 - weight) * utilization + weight * shared_ratio),
                        sheets_used, -shared)
            return (-placed, -utilization, sheets_used, -shared)

        selected_result, selected = min(
            ((baseline, "conventional"), (optimized, "common_line_optimized")),
            key=lambda item: rank(item[0]),
        )
        optimized = selected_result
    optimized.parameters["common_line_optimization_result"] = {
        "enabled": True,
        "objective": config.common_line_objective,
        "weight": weight,
        "selected_layout": selected,
        "baseline_shared_length": base_shared if optimized_valid else 0.0,
        "optimized_candidate_shared_length": opt_shared if optimized_valid else 0.0,
        "baseline_cut_length": base_cut if optimized_valid else 0.0,
        "optimized_candidate_cut_length": opt_cut if optimized_valid else 0.0,
        "baseline_raw_cut_length": base_raw_cut if optimized_valid else 0.0,
        "optimized_candidate_raw_cut_length": opt_raw_cut if optimized_valid else 0.0,
        "baseline_utilization": baseline.utilization,
        "optimized_candidate_utilization": opt_util if optimized_valid else 0.0,
        "baseline_sheet_count": len(baseline.layouts),
        "optimized_candidate_sheet_count": opt_sheets if optimized_valid else 0,
        "estimated_distance_savings": max(0.0, base_cut - opt_cut) if optimized_valid else 0.0,
        "estimate_only": True,
        "validation_passed": optimized_valid,
        "minimum_spacing_mm": config.spacing,
        "shared_edge_contact_requires_zero_spacing": config.spacing == 0,
        "toolpath_generated": False,
    }
    return optimized

