"""Remnant extraction and reuse helpers for partially consumed stock."""

from __future__ import annotations

from shapely.ops import unary_union

from .geometry import polygon_to_shapely, shapely_exterior, shapely_interiors
from .models import NestResult, Sheet


def _polygons(geometry):
    if geometry.is_empty:
        return []
    if geometry.geom_type == "Polygon":
        return [geometry]
    if geometry.geom_type == "MultiPolygon":
        return list(geometry.geoms)
    return [item for item in getattr(geometry, "geoms", []) if item.geom_type == "Polygon"]


def extract_remnant_sheets(
    result: NestResult,
    source_sheets: list[Sheet],
    min_area: float = 1e-6,
) -> list[Sheet]:
    """Return valid irregular Sheet objects for every remaining boundary."""

    by_id = {sheet.id: sheet for sheet in source_sheets}
    remnants: list[Sheet] = []
    for layout in result.layouts:
        source = by_id.get(layout.sheet_id)
        if source is None:
            continue
        usable = polygon_to_shapely(source.outer)
        for exclusion in source.exclusions:
            usable = usable.difference(polygon_to_shapely(exclusion))
        placed = [
            polygon_to_shapely(item.outer, item.holes)
            for item in result.placements
            if item.sheet_index == layout.index
        ]
        if placed:
            occupied = unary_union(placed)
            spacing = max(0.0, float(result.parameters.get("spacing", 0.0)))
            if spacing > 0:
                occupied = occupied.buffer(spacing / 2.0, join_style=2)
            usable = usable.difference(occupied)
        for component_index, component in enumerate(_polygons(usable), start=1):
            if component.area <= min_area:
                continue
            remnants.append(
                Sheet(
                    name=f"{source.name} Remnant {component_index}",
                    outer=shapely_exterior(component),
                    exclusions=shapely_interiors(component),
                    quantity=1,
                    material=source.material,
                    thickness=source.thickness,
                    unit_cost=source.unit_cost,
                    currency=source.currency,
                    additional_cost=source.additional_cost,
                    source="remnant",
                )
            )
    return remnants
