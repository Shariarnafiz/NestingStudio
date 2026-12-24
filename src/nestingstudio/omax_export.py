"""Conservative OMAX IntelliMAX exchange through documented ASCII R12 DXF.

This module prepares 2D drawing geometry for operator import into LAYOUT. It
does not assign machine quality semantics, generate ORD/toolpaths, or control a
machine. The official OMAX guidance recommends text Release 12 DXF composed of
simple lines and arcs; model curves are already tessellated, so output here is
linear segments only.
"""

from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
import shutil

from shapely.errors import GEOSException
from shapely.geometry import LineString, Polygon as ShapelyPolygon
from shapely.strtree import STRtree

from .cad_export import DXF_UNITS, _dxf_document, _fmt, _text
from .models import LayoutSheet, Part, Placement


@dataclass
class OmaxLayerMap:
    """Explicit user override; omitted mappings retain source layer and ACI."""

    source_layer: str
    output_layer: str
    aci_color: int | None = None

    def __post_init__(self):
        self.source_layer = _text(self.source_layer)
        self.output_layer = _text(self.output_layer)
        if self.aci_color is not None:
            color = int(self.aci_color)
            if float(self.aci_color) != color or not 1 <= color <= 255:
                raise ValueError("ACI color override must be a whole number from 1 to 255")
            self.aci_color = color


@dataclass
class OmaxExportSettings:
    profile: str = "OMAX IntelliMAX (generic DXF)"
    drawing_units: str = "Millimeters"
    include_sheet_outline: bool = False
    tolerance: float = 0.01
    layer_mappings: list[OmaxLayerMap] = field(default_factory=list)

    def __post_init__(self):
        if self.profile not in {"OMAX IntelliMAX (generic DXF)", "Generic R12 ASCII DXF"}:
            raise ValueError("Choose a supported DXF exchange profile")
        if self.drawing_units not in DXF_UNITS:
            raise ValueError("Unsupported drawing unit")
        self.tolerance = float(self.tolerance)
        if not math.isfinite(self.tolerance) or not 0 < self.tolerance <= 10:
            raise ValueError("Geometry tolerance must be finite and greater than 0 up to 10 mm")
        self.layer_mappings = [m if isinstance(m, OmaxLayerMap) else OmaxLayerMap(**m)
                               for m in self.layer_mappings]
        if len({mapping.source_layer for mapping in self.layer_mappings}) != len(self.layer_mappings):
            raise ValueError("Each source CAD layer may have only one output mapping")

    def to_dict(self):
        values = asdict(self)
        return values


@dataclass
class OmaxValidationIssue:
    severity: str
    code: str
    message: str
    sheet_index: int | None = None
    part_id: str | None = None


@dataclass
class OmaxValidationReport:
    issues: list[OmaxValidationIssue] = field(default_factory=list)
    contour_count: int = 0
    line_count: int = 0
    common_line_length_mm: float = 0.0
    layers: list[str] = field(default_factory=list)
    units: str = "Millimeters"

    @property
    def valid(self) -> bool:
        return not any(issue.severity == "error" for issue in self.issues)

    @property
    def requires_operator_review(self) -> bool:
        return any(issue.severity in {"warning", "review"} for issue in self.issues)

    def summary(self) -> str:
        errors = sum(issue.severity == "error" for issue in self.issues)
        warnings = sum(issue.severity in {"warning", "review"} for issue in self.issues)
        return (f"{'Valid' if self.valid else 'Invalid'} drawing: {self.contour_count} contours, "
                f"{self.line_count} line entities, {len(self.layers)} layers, units {self.units}; "
                f"{errors} error(s), {warnings} review warning(s). "
                "Contours are closed using the polygon model's implicit last-to-first edge. CAM must validate "
                "imported scale, contours and process settings before production.")


def _r12_layer_problem(name: str) -> str | None:
    if not isinstance(name, str) or not name:
        return "Layer names must not be empty."
    if not name.isascii():
        return "R12 ASCII DXF cannot encode this layer name."
    if len(name) > 31:
        return "R12 layer names are limited to 31 characters."
    if any(char in name for char in '<>/\\\":;?*|=,') or any(ord(char) < 32 for char in name):
        return "Layer name contains characters that are not valid in R12 DXF."
    return None


def _valid_aci(value) -> bool:
    if isinstance(value, bool):
        return False
    try:
        integer = int(value)
        return float(value) == integer and -255 <= integer <= 256
    except (TypeError, ValueError, OverflowError):
        return False


def _contours(placements: list[Placement]):
    for placement in placements:
        yield placement, "outer", placement.outer
        for index, hole in enumerate(placement.holes):
            yield placement, f"hole {index + 1}", hole


def _coincident_segment_length(first: LineString, second: LineString, tolerance: float) -> float:
    (ax, ay), (bx, by) = list(first.coords)[:2]
    (cx, cy), (dx, dy) = list(second.coords)[:2]
    first_length, second_length = first.length, second.length
    if min(first_length, second_length) <= tolerance:
        return 0.0
    ux, uy = (bx - ax) / first_length, (by - ay) / first_length
    cross = ux * ((dy - cy) / second_length) - uy * ((dx - cx) / second_length)
    offsets = [abs((px - ax) * uy - (py - ay) * ux) for px, py in ((cx, cy), (dx, dy))]
    if abs(cross) > min(1.0, 2 * tolerance / min(first_length, second_length)) or max(offsets) > tolerance:
        return 0.0
    projections = [((px - ax) * ux + (py - ay) * uy) for px, py in ((cx, cy), (dx, dy))]
    return max(0.0, min(first_length, max(projections)) - max(0.0, min(projections)))


def validate_omax_geometry(layouts: list[LayoutSheet], placements: list[Placement],
                           parts: list[Part], settings: OmaxExportSettings | None = None) -> OmaxValidationReport:
    settings = settings or OmaxExportSettings()
    report = OmaxValidationReport(units=settings.drawing_units)
    parts_by_id = {part.id: part for part in parts}
    contour_keys: dict[tuple, tuple[str, int, str]] = {}
    segment_records: list[tuple[LineString, str, str, int]] = []
    layer_names: set[str] = set()
    sheet_shapes: dict[int, ShapelyPolygon | None] = {}
    layouts_by_index = {layout.index: layout for layout in layouts}
    if len(layouts_by_index) != len(layouts):
        report.issues.append(OmaxValidationIssue("error", "duplicate_sheet_index",
            "Output sheet indices must be unique."))
    if len({layout.sheet_id for layout in layouts}) != len(layouts):
        report.issues.append(OmaxValidationIssue("error", "duplicate_sheet_id",
            "Output sheet identifiers must be unique."))

    for layout in layouts:
        try:
            if len(layout.outer) < 3 or any(
                not (math.isfinite(float(x)) and math.isfinite(float(y))) for x, y in layout.outer
            ):
                raise ValueError("sheet boundary has too few or non-finite vertices")
            boundary = ShapelyPolygon(layout.outer)
        except (TypeError, ValueError, GEOSException):
            boundary = None
        sheet_shapes[layout.index] = boundary
        invalid = boundary is None or boundary.is_empty or not boundary.is_valid or boundary.area <= settings.tolerance ** 2
        invalid_exclusion = False
        for exclusion in layout.exclusions:
            try:
                if len(exclusion) < 3 or any(
                    not (math.isfinite(float(x)) and math.isfinite(float(y))) for x, y in exclusion
                ):
                    raise ValueError("exclusion boundary has too few or non-finite vertices")
                region = ShapelyPolygon(exclusion)
                invalid_exclusion = invalid_exclusion or region.is_empty or not region.is_valid \
                    or region.area <= settings.tolerance ** 2 or boundary is None or not boundary.covers(region)
            except (TypeError, ValueError, GEOSException):
                invalid_exclusion = True
        if invalid or invalid_exclusion:
            report.issues.append(OmaxValidationIssue("error", "invalid_sheet", 
                "Sheet boundary or an exclusion polygon is degenerate, invalid, or outside the sheet.", layout.index))

    placed_shapes: dict[int, list[tuple[Placement, ShapelyPolygon]]] = {}
    for placement, kind, points in _contours(placements):
        report.contour_count += 1
        part = parts_by_id.get(placement.part_id)
        if part is None:
            report.issues.append(OmaxValidationIssue("error", "unknown_part",
                "Placement refers to a part ID that is not present in the project.",
                placement.sheet_index, placement.part_id))
            continue
        try:
            point_count = len(points)
        except (TypeError, ValueError):
            point_count = 0
        if point_count < 3:
            report.issues.append(OmaxValidationIssue("error", "open_or_short_contour",
                f"{kind} has fewer than three vertices and cannot form a closed cut contour.",
                placement.sheet_index, placement.part_id))
            continue
        try:
            finite_points = all(math.isfinite(float(x)) and math.isfinite(float(y)) for x, y in points)
        except (TypeError, ValueError, OverflowError):
            finite_points = False
        if not finite_points:
            report.issues.append(OmaxValidationIssue("error", "non_finite_coordinate",
                f"{kind} contains a non-finite coordinate.", placement.sheet_index, placement.part_id))
            continue
        try:
            polygon = ShapelyPolygon(points)
        except (TypeError, ValueError, GEOSException):
            polygon = None
        if polygon is None or polygon.is_empty or polygon.area <= settings.tolerance ** 2 or not polygon.is_valid:
            report.issues.append(OmaxValidationIssue("error", "invalid_contour",
                f"{kind} is degenerate or self-intersecting.", placement.sheet_index, placement.part_id))
            continue
        ring = list(points)
        if len(set((round(float(x) / settings.tolerance), round(float(y) / settings.tolerance))
                   for x, y in ring)) < 3:
            report.issues.append(OmaxValidationIssue("error", "duplicate_vertices",
                f"{kind} has fewer than three distinct vertices at the selected tolerance.",
                placement.sheet_index, placement.part_id))
            continue
        canonical = tuple(sorted((round(float(x) / settings.tolerance), round(float(y) / settings.tolerance))
                                 for x, y in ring))
        prior = contour_keys.get(canonical)
        if prior:
            report.issues.append(OmaxValidationIssue("error", "duplicate_contour",
                f"{kind} duplicates {prior[2]} from part {prior[0]} within tolerance.",
                placement.sheet_index, placement.part_id))
        else:
            contour_keys[canonical] = (placement.part_id, placement.sheet_index, kind)

        layer = placement.layer or (part.layer if part else "CUT")
        mapping = next((m for m in settings.layer_mappings if m.source_layer == layer), None)
        output_layer_name = mapping.output_layer if mapping else layer
        layer_names.add(output_layer_name)
        layer_problem = _r12_layer_problem(output_layer_name)
        if layer_problem:
            report.issues.append(OmaxValidationIssue("error", "invalid_r12_layer",
                f"Output layer {output_layer_name!r} is invalid for R12 ASCII DXF: {layer_problem} Add a valid output-layer mapping.",
                placement.sheet_index, placement.part_id))
        entity_color = placement.dxf_color if placement.dxf_color is not None else part.dxf_color
        if entity_color is not None and not _valid_aci(entity_color):
            report.issues.append(OmaxValidationIssue("error", "invalid_aci_color",
                f"Part contour has invalid DXF color index {entity_color!r}.",
                placement.sheet_index, placement.part_id))
        for index, _hole in enumerate(placement.holes):
            hole_layer = placement.hole_layers[index] if index < len(placement.hole_layers) else (
                part.hole_layers[index] if part and index < len(part.hole_layers) else layer)
            hole_map = next((m for m in settings.layer_mappings if m.source_layer == hole_layer), None)
            output_hole_layer = hole_map.output_layer if hole_map else hole_layer
            layer_names.add(output_hole_layer)
            hole_problem = _r12_layer_problem(output_hole_layer)
            if hole_problem:
                report.issues.append(OmaxValidationIssue("error", "invalid_r12_layer",
                    f"Output layer {output_hole_layer!r} is invalid for R12 ASCII DXF: {hole_problem} Add a valid output-layer mapping.",
                    placement.sheet_index, placement.part_id))
            hole_color = (placement.hole_colors[index] if index < len(placement.hole_colors) else
                          part.hole_colors[index] if index < len(part.hole_colors) else None)
            if hole_color is not None and not _valid_aci(hole_color):
                report.issues.append(OmaxValidationIssue("error", "invalid_aci_color",
                    f"Hole {index + 1} has invalid DXF color index {hole_color!r}.",
                    placement.sheet_index, placement.part_id))
        report.line_count += len(ring)
        seen_segments: set[tuple] = set()
        for first, second in zip(ring, ring[1:] + ring[:1]):
            ax, ay = map(float, first)
            bx, by = map(float, second)
            if math.hypot(bx - ax, by - ay) <= settings.tolerance:
                report.issues.append(OmaxValidationIssue("error", "zero_length_line",
                    f"{kind} contains a zero/near-zero length segment.", placement.sheet_index, placement.part_id))
                continue
            a = (round(ax / settings.tolerance), round(ay / settings.tolerance))
            b = (round(bx / settings.tolerance), round(by / settings.tolerance))
            key = tuple(sorted((a, b)))
            if key in seen_segments:
                report.issues.append(OmaxValidationIssue("error", "duplicate_segment",
                    f"{kind} contains a duplicate line segment.", placement.sheet_index, placement.part_id))
            seen_segments.add(key)
            segment_records.append((LineString([first, second]), placement.part_id, kind, placement.sheet_index))
        if kind == "outer":
            try:
                full_shape = ShapelyPolygon(placement.outer, placement.holes)
                outer_shape = ShapelyPolygon(placement.outer)
                holes_valid = all(outer_shape.contains(ShapelyPolygon(hole)) for hole in placement.holes)
                shape_valid = full_shape.is_valid and holes_valid
            except (TypeError, ValueError, GEOSException):
                full_shape, shape_valid = None, False
            if not shape_valid:
                report.issues.append(OmaxValidationIssue("error", "invalid_part_geometry",
                    "Part outer contour or interior hole geometry is invalid or a hole is outside the outer contour.",
                    placement.sheet_index, placement.part_id))
            else:
                boundary = sheet_shapes.get(placement.sheet_index)
                if boundary is None:
                    report.issues.append(OmaxValidationIssue("error", "missing_sheet",
                        "Placement refers to a sheet not included in this export.",
                        placement.sheet_index, placement.part_id))
                else:
                    assert full_shape is not None
                    layout = layouts_by_index.get(placement.sheet_index)
                    if layout is not None and placement.sheet_id != layout.sheet_id:
                        report.issues.append(OmaxValidationIssue("error", "sheet_identity_mismatch",
                            "Placement sheet ID does not match the exported sheet index.",
                            placement.sheet_index, placement.part_id))
                    if full_shape.difference(boundary).area > settings.tolerance ** 2:
                        report.issues.append(OmaxValidationIssue("error", "outside_sheet",
                            "Part material extends outside its output sheet boundary.",
                            placement.sheet_index, placement.part_id))
                    for layout in layouts:
                        if layout.index == placement.sheet_index:
                            for exclusion in layout.exclusions:
                                if full_shape.intersection(ShapelyPolygon(exclusion)).area > settings.tolerance ** 2:
                                    report.issues.append(OmaxValidationIssue("error", "sheet_exclusion_overlap",
                                        "Part material intersects a sheet hole, defect or clamp exclusion.",
                                        placement.sheet_index, placement.part_id))
                            break
                    placed_shapes.setdefault(placement.sheet_index, []).append((placement, full_shape))

    report.layers = sorted(layer_names)
    if settings.include_sheet_outline:
        report.line_count += sum(len(layout.outer) for layout in layouts)
        report.layers = sorted({*report.layers, "SHEET_OUTLINE"})
    for sheet_index, entries in placed_shapes.items():
        geometries = [shape for _placement, shape in entries]
        tree = STRtree(geometries)
        for i, (placement, shape) in enumerate(entries):
            for j in tree.query(shape, predicate="intersects"):
                j = int(j)
                if j <= i:
                    continue
                if shape.intersection(geometries[j]).area > settings.tolerance ** 2:
                    report.issues.append(OmaxValidationIssue("error", "part_collision",
                        "Two part material regions overlap with positive area.", sheet_index,
                        f"{placement.part_id}, {entries[j][0].part_id}"))
    # Partial coincident lines are not automatically merged: flag them for CAM
    # review. Entire identical contours were already rejected above.
    for sheet_a in sheet_shapes:
        current = [record for record in segment_records if record[3] == sheet_a]
        current.sort(key=lambda record: record[0].bounds[0])
        active: list[tuple[LineString, str, str, int]] = []
        for first, part_a, _kind_a, _ in current:
            minx, miny, maxx, maxy = first.bounds
            active = [record for record in active if record[0].bounds[2] + settings.tolerance >= minx]
            for second, part_b, _kind_b, _ in active:
                if part_a == part_b:
                    continue
                sx0, sy0, sx1, sy1 = second.bounds
                if sy1 + settings.tolerance < miny or maxy + settings.tolerance < sy0:
                    continue
                shared_length = _coincident_segment_length(first, second, settings.tolerance)
                if shared_length > settings.tolerance:
                    report.common_line_length_mm += shared_length
                    report.issues.append(OmaxValidationIssue("review", "overlapping_lines",
                        "Contours share or overlap a line segment; verify intended common-line behavior and CAM operation.",
                        sheet_a, part_a))
            active.append((first, part_a, _kind_a, sheet_a))
    if report.common_line_length_mm:
        report.issues.append(OmaxValidationIssue("warning", "common_line_review",
            f"Detected approximately {report.common_line_length_mm:g} mm of coincident line geometry. This is analysis only; no shared toolpath was generated."))
    if settings.include_sheet_outline:
        report.issues.append(OmaxValidationIssue("warning", "sheet_outline_included",
            "A SHEET_OUTLINE helper contour is included; ensure it is not selected as a cut contour in CAM."))
    report.issues.append(OmaxValidationIssue("warning", "line_only_geometry",
        "Export contains individual LINE entities only. Curves are tessellated into straight segments; inspect curve accuracy and contour shape in CAM."))
    report.issues.append(OmaxValidationIssue("warning", "generic_cad_metadata",
        "Layer names and ACI colors are retained or explicitly overridden as generic CAD metadata. No OMAX cutting-quality or process meaning is assigned."))
    report.issues.append(OmaxValidationIssue("review", "operator_cam_review",
        "Loops are closed by linking the final polygon vertex to the first; this does not verify the original entity before repair. Verify scale, all contours, material/process settings and lead-ins in IntelliMAX LAYOUT/MAKE before cutting."))
    return report


def export_omax_dxf(path, layouts: list[LayoutSheet], placements: list[Placement], parts: list[Part],
                    settings: OmaxExportSettings | None = None) -> tuple[Path, OmaxValidationReport]:
    settings = settings or OmaxExportSettings()
    report = validate_omax_geometry(layouts, placements, parts, settings)
    if not report.valid:
        errors = "; ".join(issue.message for issue in report.issues if issue.severity == "error")
        raise ValueError(f"OMAX DXF export blocked by geometry validation: {errors}")
    factor = DXF_UNITS[settings.drawing_units][1]
    layers: dict[str, int] = {"0": 7}
    entities: list[str] = []

    def add_loop(points, layer: str, color: int | None):
        if not layer.isascii() or not layer:
            raise ValueError(f"R12 ASCII DXF does not support this layer name: {layer!r}")
        layers.setdefault(layer, int(color or 7))
        for first, second in zip(points, list(points[1:]) + [points[0]]):
            entities.extend(["0", "LINE", "8", _text(layer)])
            if color is not None:
                entities.extend(["62", str(int(color))])
            entities.extend(["10", _fmt(first[0] * factor), "20", _fmt(first[1] * factor), "30", "0",
                             "11", _fmt(second[0] * factor), "21", _fmt(second[1] * factor), "31", "0"])

    if settings.include_sheet_outline:
        for layout in layouts:
            add_loop(layout.outer, "SHEET_OUTLINE", 8)
    parts_by_id = {part.id: part for part in parts}
    for placement in placements:
        part = parts_by_id.get(placement.part_id)
        source = placement.layer or (part.layer if part else "CUT")
        mapping = next((m for m in settings.layer_mappings if m.source_layer == source), None)
        layer = mapping.output_layer if mapping else source
        color = mapping.aci_color if mapping and mapping.aci_color is not None else (
            placement.dxf_color if placement.dxf_color is not None else part.dxf_color if part else None)
        add_loop(placement.outer, layer, color)
        for index, hole in enumerate(placement.holes):
            hole_layer = placement.hole_layers[index] if index < len(placement.hole_layers) else (
                part.hole_layers[index] if part and index < len(part.hole_layers) else source)
            hole_map = next((m for m in settings.layer_mappings if m.source_layer == hole_layer), None)
            hole_color = hole_map.aci_color if hole_map and hole_map.aci_color is not None else (
                placement.hole_colors[index] if index < len(placement.hole_colors) and placement.hole_colors[index] is not None
                else part.hole_colors[index] if part and index < len(part.hole_colors) else color)
            add_loop(hole, hole_map.output_layer if hole_map else hole_layer, hole_color)
    # This is intentionally an ASCII text file and uses only R12-supported LINE entities.
    from .cad_export import CadExportSettings
    dxf_settings = CadExportSettings(dxf_version="R12", drawing_units=settings.drawing_units)
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        output.write_bytes(_dxf_document(entities, layers, dxf_settings).encode("ascii"))
    except UnicodeEncodeError as exc:
        raise ValueError("R12 ASCII DXF contains non-ASCII metadata; use ASCII layer names.") from exc
    return output, report


class OmaxLayoutAdapter:
    """Detect LAYOUT for guided manual exchange; never starts machine software."""

    def __init__(self, executable: str | Path | None = None):
        configured = executable or os.environ.get("OMAX_LAYOUT_EXE")
        candidates = [Path(configured)] if configured else []
        for variable in ("ProgramFiles", "ProgramFiles(x86)"):
            root = os.environ.get(variable)
            if root:
                base = Path(root) / "OMAX Corporation" / "OMAX"
                candidates.extend([base / "_LAYOUT_" / "LAYOUT.exe", base / "LAYOUT" / "LAYOUT.exe",
                                   base / "LAYOUT.exe"])
        on_path = shutil.which("LAYOUT.exe") or shutil.which("LAYOUT")
        if on_path:
            candidates.append(Path(on_path))
        self.executable = next((candidate for candidate in candidates if candidate.is_file()), None)

    @property
    def available(self) -> bool:
        return self.executable is not None

    def status(self) -> str:
        if self.available:
            return f"IntelliMAX LAYOUT executable detected at {self.executable}. Export DXF and open it manually to review."
        return ("IntelliMAX LAYOUT was not detected. Install OMAX software through OMAX's official channel; "
                "you can still export a standard R12 ASCII DXF for manual import.")

    @staticmethod
    def import_instructions() -> str:
        return ("In IntelliMAX LAYOUT, use Import from Other CAD and choose the exported text R12 DXF. "
                "Select the same drawing units configured here, verify scale and every feature, and review "
                "all cutting settings in OMAX software. The export contains contours only, not toolpaths or "
                "cut-quality definitions. Do not start a job until the machine operator completes OMAX's checks.")
