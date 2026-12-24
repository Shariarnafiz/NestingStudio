"""Configurable geometry export and optional ODA File Converter bridge.

All source geometry is stored in millimetres. DXF drawing units convert those
coordinates on write; vector/raster image exports retain millimetre geometry.
Nested layouts use polygon tessellation; standalone part export preserves
supported CIRCLE and closed bulge-polyline entities when every loop qualifies.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontDatabase, QFontMetricsF, QPainter, QPainterPath, QPen, QPdfWriter, QPolygonF,
)
from PySide6.QtSvg import QSvgGenerator
from PySide6.QtGui import QImage
from shapely.geometry import Polygon as ShapelyPolygon
from shapely.ops import polylabel

from .geometry import layout_export_offsets
from .models import LayoutSheet, Part, Placement

DXF_VERSIONS = {
    "R12": ("AC1009", "ACAD12"),
    "R2000": ("AC1015", "ACAD2000"),
    "R2007": ("AC1021", "ACAD2007"),
    "R2010": ("AC1024", "ACAD2010"),
    "R2013": ("AC1027", "ACAD2013"),
    "R2018": ("AC1032", "ACAD2018"),
}
DXF_UNITS = {
    "Unitless": (0, 1.0), "Inches": (1, 1 / 25.4), "Feet": (2, 1 / 304.8),
    "Millimeters": (4, 1.0), "Centimeters": (5, 0.1), "Meters": (6, 0.001),
}
# Output names accepted by the ODA File Converter CLI. This list describes
# requested output targets, not every DWG revision the installed converter can
# read; input support depends on the separately installed ODA release.
ODA_OUTPUT_VERSIONS = {
    "R12": "ACAD12",
    "R2000": "ACAD2000",
    "R2004": "ACAD2004",
    "R2007": "ACAD2007",
    "R2010": "ACAD2010",
    "R2013": "ACAD2013",
    "R2018": "ACAD2018",
}
_FONT_FAMILY: str | None = None


def _font_family() -> str:
    global _FONT_FAMILY
    if _FONT_FAMILY:
        return _FONT_FAMILY
    font_dir = Path("C:/Windows/Fonts")
    regular = font_dir / "segoeui.ttf"
    if regular.is_file():
        font_id = QFontDatabase.addApplicationFont(str(regular))
        families = QFontDatabase.applicationFontFamilies(font_id) if font_id >= 0 else []
        bold = font_dir / "segoeuib.ttf"
        if bold.is_file():
            QFontDatabase.addApplicationFont(str(bold))
        if families:
            _FONT_FAMILY = families[0]
            return _FONT_FAMILY
    _FONT_FAMILY = QFont().defaultFamily()
    return _FONT_FAMILY


@dataclass
class CadExportSettings:
    dxf_version: str = "R2013"
    drawing_units: str = "Millimeters"
    single_layer: bool = False
    include_sheet_boundaries: bool = True
    include_part_ids: bool = True
    include_part_names: bool = False
    page_size: str = "A3"
    orientation: str = "Landscape"
    print_scale: float = 0.0  # 0 means fit to printable page; otherwise scale ratio, e.g. 0.1 = 1:10.
    raster_dpi: int = 300
    selected_sheet_index: int | None = None

    def __post_init__(self):
        if self.dxf_version not in DXF_VERSIONS:
            raise ValueError(f"Unsupported DXF version: {self.dxf_version}")
        if self.drawing_units not in DXF_UNITS:
            raise ValueError(f"Unsupported drawing unit: {self.drawing_units}")
        if self.page_size not in {"A4", "A3", "A2"}:
            raise ValueError("PDF page size must be A4, A3 or A2")
        if self.orientation not in {"Portrait", "Landscape"}:
            raise ValueError("Page orientation must be Portrait or Landscape")
        if not math.isfinite(float(self.print_scale)) or self.print_scale < 0 or self.print_scale > 1000:
            raise ValueError("Print scale must be zero (fit) or a finite value up to 1000")
        if int(self.raster_dpi) != self.raster_dpi or not 36 <= self.raster_dpi <= 1200:
            raise ValueError("Raster resolution must be a whole number from 36 to 1200 DPI")
        self.raster_dpi = int(self.raster_dpi)

    def to_dict(self):
        return asdict(self)


def _text(value: str) -> str:
    value = str(value).replace("\r", " ").replace("\n", " ")
    if not value or any(ord(char) < 32 for char in value):
        raise ValueError("DXF layer and label values must not be empty or contain control characters")
    return value


def _fmt(value: float) -> str:
    if not math.isfinite(float(value)):
        raise ValueError("CAD export geometry contains a non-finite coordinate")
    return f"{float(value):.15f}".rstrip("0").rstrip(".") or "0"


def _entity_polyline(lines: list[str], points, layer: str, color: int | None,
                     version: str, factor: float):
    polygon = list(points)
    if len(polygon) < 3:
        raise ValueError("DXF export requires closed contours with at least three points")
    layer = _text(layer)
    color_pairs = ["62", str(int(color))] if color is not None else []
    if version == "R12":
        lines.extend(["0", "POLYLINE", "8", layer, *color_pairs, "66", "1", "70", "1",
                      "10", "0", "20", "0", "30", "0"])
        for x, y in polygon:
            lines.extend(["0", "VERTEX", "8", layer, *color_pairs,
                          "10", _fmt(x * factor), "20", _fmt(y * factor), "30", "0", "70", "0"])
        lines.extend(["0", "SEQEND", "8", layer])
    else:
        lines.extend(["0", "LWPOLYLINE", "8", layer, *color_pairs,
                      "90", str(len(polygon)), "70", "1"])
        for x, y in polygon:
            lines.extend(["10", _fmt(x * factor), "20", _fmt(y * factor)])


def _entity_text(lines: list[str], point, value: str, layer: str, height: float, factor: float):
    lines.extend(["0", "TEXT", "8", _text(layer), "10", _fmt(point[0] * factor),
                  "20", _fmt(point[1] * factor), "30", "0", "40", _fmt(height * factor),
                  "1", _text(value), "50", "0"])


def _dxf_document(entity_lines: list[str], layers: dict[str, int], settings: CadExportSettings) -> str:
    acadver, _oda_version = DXF_VERSIONS[settings.dxf_version]
    unit_code, _factor = DXF_UNITS[settings.drawing_units]
    lines = [
        "0", "SECTION", "2", "HEADER", "9", "$ACADVER", "1", acadver,
        "9", "$INSUNITS", "70", str(unit_code),
        "9", "$MEASUREMENT", "70", "1" if settings.drawing_units in {"Millimeters", "Centimeters", "Meters"} else "0",
        "0", "ENDSEC", "0", "SECTION", "2", "TABLES", "0", "TABLE", "2", "LTYPE",
        "70", "1", "0", "LTYPE", "2", "CONTINUOUS", "70", "0", "3", "Solid line",
        "72", "65", "73", "0", "40", "0", "0", "ENDTAB", "0", "TABLE", "2", "LAYER",
        "70", str(len(layers)),
    ]
    for name, color in sorted(layers.items()):
        lines.extend(["0", "LAYER", "2", _text(name), "70", "0", "62", str(color), "6", "CONTINUOUS"])
    lines.extend(["0", "ENDTAB", "0", "ENDSEC", "0", "SECTION", "2", "ENTITIES"])
    lines.extend(entity_lines)
    lines.extend(["0", "ENDSEC", "0", "EOF", ""])
    return "\n".join(lines)


def export_layout_dxf(path, layouts: Iterable[LayoutSheet], placements: Iterable[Placement],
                      parts: Iterable[Part], settings: CadExportSettings | None = None) -> Path:
    settings = settings or CadExportSettings()
    layout_list, placement_list, part_list = list(layouts), list(placements), list(parts)
    layout_offsets = layout_export_offsets(layout_list)
    unit_code, factor = DXF_UNITS[settings.drawing_units]
    del unit_code
    parts_by_id = {part.id: part for part in part_list}
    layers: dict[str, int] = {"0": 7}
    entities: list[str] = []
    if settings.include_sheet_boundaries:
        for layout in layout_list:
            dx, dy = layout_offsets.get(layout.index, (0.0, 0.0))
            layers.setdefault("SHEETS", 8)
            _entity_polyline(entities, [(x + dx, y + dy) for x, y in layout.outer],
                             "SHEETS", None, settings.dxf_version, factor)
            for exclusion in layout.exclusions:
                layers.setdefault("SHEET_EXCLUSIONS", 1)
                _entity_polyline(entities, [(x + dx, y + dy) for x, y in exclusion],
                                 "SHEET_EXCLUSIONS", 1, settings.dxf_version, factor)
    for placement in placement_list:
        part = parts_by_id.get(placement.part_id)
        dx, dy = layout_offsets.get(placement.sheet_index, (0.0, 0.0))
        target_layer = "PARTS" if settings.single_layer else (placement.layer or (part.layer if part else "CUT"))
        layer_color = int(placement.dxf_color or (part.dxf_color if part else 0) or 7)
        layers.setdefault(target_layer, layer_color)
        outer_color = placement.dxf_color or (part.dxf_color if part else None)
        _entity_polyline(entities, [(x + dx, y + dy) for x, y in placement.outer], target_layer,
                         (outer_color if outer_color is not None else 7) if settings.single_layer else outer_color,
                         settings.dxf_version, factor)
        for index, hole in enumerate(placement.holes):
            hole_layer = "PARTS" if settings.single_layer else (
                placement.hole_layers[index] if index < len(placement.hole_layers) else
                part.hole_layers[index] if part and index < len(part.hole_layers) else target_layer)
            hole_color = (placement.hole_colors[index] if index < len(placement.hole_colors) else
                          part.hole_colors[index] if part and index < len(part.hole_colors) else None)
            layers.setdefault(hole_layer, int(hole_color or 7))
            _entity_polyline(entities, [(x + dx, y + dy) for x, y in hole], hole_layer,
                             (hole_color if hole_color is not None else 7) if settings.single_layer else hole_color,
                             settings.dxf_version, factor)
        if settings.include_part_ids or settings.include_part_names:
            shape = ShapelyPolygon(placement.outer, placement.holes)
            anchor = shape.representative_point()
            if settings.include_part_ids:
                layers.setdefault("PART_IDS", 7)
                _entity_text(entities, (anchor.x + dx, anchor.y + dy), placement.part_id, "PART_IDS", 3.0, factor)
            if settings.include_part_names and part:
                layers.setdefault("PART_LABELS", 7)
                _entity_text(entities, (anchor.x + dx, anchor.y + dy - 3.5), part.name, "PART_LABELS", 2.5, factor)
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(_dxf_document(entities, layers, settings), encoding="utf-8", newline="\n")
    return output


def export_part_dxf(path, part: Part, settings: CadExportSettings | None = None) -> Path:
    """Export one cleaned part, including its holes and layer/color metadata."""
    from .models import Placement

    settings = settings or CadExportSettings()
    sources = list(part.curve_sources or [])
    if (len(sources) == 1 + len(part.holes) and all(source and source.get("type") in {"CIRCLE", "LWPOLYLINE"}
                                                     for source in sources)):
        _unit_code, factor = DXF_UNITS[settings.drawing_units]
        entities: list[str] = []
        layers: dict[str, int] = {"0": 7}
        contours = [(sources[0], part.layer, part.dxf_color)]
        contours.extend((source, part.hole_layers[i] if i < len(part.hole_layers) else part.layer,
                         part.hole_colors[i] if i < len(part.hole_colors) else None)
                        for i, source in enumerate(sources[1:]))
        for source, layer, color in contours:
            layer = "PARTS" if settings.single_layer else layer
            color = color if color is not None else (7 if settings.single_layer else None)
            layers.setdefault(layer, int(color or 7))
            color_pairs = ["62", str(int(color))] if color is not None else []
            if source["type"] == "CIRCLE":
                x, y = source["center"]
                entities.extend(["0", "CIRCLE", "8", _text(layer), *color_pairs,
                                 "10", _fmt(x * factor), "20", _fmt(y * factor), "30", "0",
                                 "40", _fmt(source["radius"] * factor)])
            else:
                vertices = source["vertices"]
                if settings.dxf_version == "R12":
                    entities.extend(["0", "POLYLINE", "8", _text(layer), *color_pairs,
                                     "66", "1", "70", "1", "10", "0", "20", "0", "30", "0"])
                    for x, y, bulge in vertices:
                        entities.extend(["0", "VERTEX", "8", _text(layer), *color_pairs,
                                         "10", _fmt(x * factor), "20", _fmt(y * factor), "30", "0",
                                         "42", _fmt(bulge), "70", "0"])
                    entities.extend(["0", "SEQEND", "8", _text(layer)])
                else:
                    entities.extend(["0", "LWPOLYLINE", "8", _text(layer), *color_pairs,
                                     "90", str(len(vertices)), "70", "1"])
                    for x, y, bulge in vertices:
                        entities.extend(["10", _fmt(x * factor), "20", _fmt(y * factor)])
                        if abs(float(bulge)) > 1e-15:
                            entities.extend(["42", _fmt(bulge)])
        output = Path(path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(_dxf_document(entities, layers, settings), encoding="utf-8", newline="\n")
        return output
    synthetic = Placement(part.id, part.name, "", 0, 0, 0, (0, 0), part.outer,
                         part.holes, part.layer, part.color, part.dxf_color,
                         part.hole_layers, part.hole_colors)
    export_layout_dxf(path, [], [synthetic], [part], settings)
    return Path(path)


def _sheet_extents(layout: LayoutSheet, margin: float = 5.0):
    min_x, min_y, max_x, max_y = ShapelyPolygon(layout.outer).bounds
    return min_x - margin, min_y - margin, max_x + margin, max_y + margin


def _map_point(x, y, extents, target, scale):
    min_x, min_y, max_x, max_y = extents
    x0, y0, width, height = target
    used_w, used_h = (max_x - min_x) * scale, (max_y - min_y) * scale
    return QPointF(x0 + (width - used_w) / 2 + (x - min_x) * scale,
                   y0 + (height - used_h) / 2 + (max_y - y) * scale)


def _aci_color(index: int | None, fallback: str) -> QColor:
    palette = {
        1: "#ff0000", 2: "#ffff00", 3: "#00ff00", 4: "#00ffff",
        5: "#0000ff", 6: "#ff00ff", 7: "#111827", 8: "#808080", 9: "#c0c0c0",
    }
    return QColor(palette.get(index, fallback))


def paint_sheet(painter: QPainter, layout: LayoutSheet, placements: list[Placement],
                parts_by_id: dict[str, Part], settings: CadExportSettings,
                target: tuple[float, float, float, float], scale: float):
    extents = _sheet_extents(layout)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    if settings.include_sheet_boundaries:
        path = QPainterPath()
        path.addPolygon(QPolygonF([_map_point(x, y, extents, target, scale) for x, y in layout.outer]))
        path.closeSubpath()
        painter.setPen(QPen(QColor("#334155"), 1.0))
        painter.setBrush(QBrush(QColor("#f8fafc")))
        painter.drawPath(path)
        for exclusion in layout.exclusions:
            polygon = QPolygonF([_map_point(x, y, extents, target, scale) for x, y in exclusion])
            painter.setPen(QPen(QColor("#dc2626"), 0.8, Qt.PenStyle.DashLine))
            painter.setBrush(QBrush(QColor(220, 38, 38, 65)))
            painter.drawPolygon(polygon)
    for placement in placements:
        part = parts_by_id.get(placement.part_id)
        color = _aci_color(placement.dxf_color or (part.dxf_color if part else None), placement.color or (part.color if part else "#2563eb"))
        path = QPainterPath()
        path.setFillRule(Qt.FillRule.OddEvenFill)
        path.addPolygon(QPolygonF([_map_point(x, y, extents, target, scale) for x, y in placement.outer]))
        path.closeSubpath()
        for hole in placement.holes:
            path.addPolygon(QPolygonF([_map_point(x, y, extents, target, scale) for x, y in hole]))
            path.closeSubpath()
        color.setAlpha(220)
        painter.setPen(QPen(color.darker(150), 0.9))
        painter.setBrush(QBrush(color))
        painter.drawPath(path)
        shape = ShapelyPolygon(placement.outer, placement.holes)
        anchor = polylabel(shape, tolerance=max(1e-4, shape.length / 1000)) if not shape.is_empty else shape.representative_point()
        if settings.include_part_ids or settings.include_part_names:
            labels = []
            if settings.include_part_ids:
                labels.append(placement.part_id)
            if settings.include_part_names and part:
                labels.append(part.name)
            point = _map_point(anchor.x, anchor.y, extents, target, scale)
            max_text_width = max(2.0, 2 * shape.boundary.distance(anchor) * scale * .78)
            font = QFont(_font_family())
            font_size = max(3, min(24, int(scale * 1.5)))
            font.setPixelSize(font_size)
            font.setBold(True)
            metrics = QFontMetricsF(font)
            while font_size > 3 and any(metrics.horizontalAdvance(label) > max_text_width for label in labels):
                font_size -= 1
                font.setPixelSize(font_size)
                metrics = QFontMetricsF(font)
            line_height = metrics.height()
            if len(labels) * line_height > 2 * shape.boundary.distance(anchor) * scale * .82:
                labels = labels[:1]
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor("#111827")))
            line_height = metrics.height()
            for line_index, original_label in enumerate(labels):
                label = original_label
                if metrics.horizontalAdvance(label) > max_text_width:
                    while len(label) > 2 and metrics.horizontalAdvance(label + "…") > max_text_width:
                        label = label[:-1]
                    if label != original_label:
                        label += "…"
                baseline_y = point.y() + (line_index - (len(labels) - 1) / 2) * line_height + metrics.ascent() / 2
                text_path = QPainterPath()
                text_path.addText(QPointF(point.x() - metrics.horizontalAdvance(label) / 2,
                                          baseline_y), font, label)
                painter.drawPath(text_path)
    painter.restore()


def export_layout_svg(path, layout: LayoutSheet, placements: list[Placement], parts: list[Part],
                      settings: CadExportSettings | None = None) -> Path:
    settings = settings or CadExportSettings()
    min_x, min_y, max_x, max_y = _sheet_extents(layout)
    width, height = max_x - min_x, max_y - min_y
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    generator = QSvgGenerator()
    generator.setFileName(str(output))
    generator.setResolution(96)
    generator.setSize(QSize(max(1, round(width * 96 / 25.4)), max(1, round(height * 96 / 25.4))))
    generator.setViewBox(QRectF(min_x, -max_y, width, height))
    generator.setTitle(f"NestingStudio — {layout.name}")
    ids = ", ".join(sorted({placement.part_id for placement in placements}))
    generator.setDescription("Vector layout geometry in model millimetres; imported curves remain tessellated polygons. Part IDs: " + ids)
    painter = QPainter(generator)
    if not painter.isActive():
        raise RuntimeError("Could not initialize SVG vector writer")
    painter.fillRect(QRectF(min_x, -max_y, width, height), QColor("white"))
    # SVG viewBox uses a downward-positive Y axis, while model coordinates are upward-positive.
    paint_sheet(painter, layout, placements, {part.id: part for part in parts}, settings,
                (min_x, -max_y, width, height), 1.0)
    painter.end()
    return output


def _page_size(name: str):
    from PySide6.QtGui import QPageSize
    return {"A4": QPageSize.PageSizeId.A4, "A3": QPageSize.PageSizeId.A3,
            "A2": QPageSize.PageSizeId.A2}[name]


def export_layout_pdf(path, layouts: list[LayoutSheet], placements: list[Placement], parts: list[Part],
                      settings: CadExportSettings | None = None) -> Path:
    from PySide6.QtCore import QMarginsF
    from PySide6.QtGui import QPageLayout, QPageSize

    settings = settings or CadExportSettings()
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    writer = QPdfWriter(str(output))
    writer.setTitle("NestingStudio CAD Layout")
    writer.setCreator("NestingStudio")
    writer.setResolution(300)
    orientation = QPageLayout.Orientation.Landscape if settings.orientation == "Landscape" else QPageLayout.Orientation.Portrait
    writer.setPageLayout(QPageLayout(QPageSize(_page_size(settings.page_size)), orientation,
                                    QMarginsF(10, 10, 10, 10)))
    painter = QPainter(writer)
    if not painter.isActive():
        raise RuntimeError("Could not initialize PDF layout painter")
    font_family = _font_family()
    parts_by_id = {part.id: part for part in parts}
    for page_index, layout in enumerate(layouts):
        if page_index and not writer.newPage():
            painter.end()
            raise RuntimeError("Could not create next PDF layout page")
        painter.fillRect(QRect(0, 0, writer.width(), writer.height()), QColor("white"))
        margin = int(min(writer.width(), writer.height()) * .05)
        title_h = int(writer.resolution() * .25)
        target = (margin, margin + title_h, writer.width() - 2 * margin,
                  writer.height() - 2 * margin - title_h)
        painter.setPen(QColor("#111827"))
        painter.setFont(QFont(font_family, 12, QFont.Weight.Bold))
        painter.drawText(QRect(margin, margin, writer.width() - 2 * margin, title_h),
                         Qt.AlignmentFlag.AlignVCenter,
                         f"Sheet {page_index + 1} of {len(layouts)}  |  {layout.name}  |  {layout.material} {layout.thickness:g} mm")
        bounds = _sheet_extents(layout, 0)
        fit = min(target[2] / max(1e-9, bounds[2] - bounds[0]),
                  target[3] / max(1e-9, bounds[3] - bounds[1]))
        scale = fit if settings.print_scale == 0 else writer.resolution() / 25.4 * settings.print_scale
        paint_sheet(painter, layout, [p for p in placements if p.sheet_index == layout.index],
                    parts_by_id, settings, target, scale)
        painter.setPen(QColor("#475569"))
        painter.setFont(QFont(font_family, 8))
        painter.drawText(QRect(margin, writer.height() - margin - 24, writer.width() - 2 * margin, 20),
                         Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                         f"Scale {settings.print_scale:g}" if settings.print_scale else "Fit to page")
    painter.end()
    return output


def export_layout_raster(path, layout: LayoutSheet, placements: list[Placement], parts: list[Part],
                         settings: CadExportSettings | None = None, image_format: str = "PNG") -> Path:
    settings = settings or CadExportSettings()
    image_format = image_format.upper()
    if image_format not in {"PNG", "JPEG", "JPG"}:
        raise ValueError("Raster export format must be PNG or JPEG")
    min_x, min_y, max_x, max_y = _sheet_extents(layout)
    dpi = settings.raster_dpi
    pixel_w = max(1, math.ceil((max_x - min_x) * dpi / 25.4))
    pixel_h = max(1, math.ceil((max_y - min_y) * dpi / 25.4))
    if pixel_w * pixel_h > 100_000_000:
        raise ValueError(f"Raster export would require {pixel_w * pixel_h:,} pixels; reduce resolution or export a smaller sheet")
    image = QImage(pixel_w, pixel_h, QImage.Format.Format_RGB32)
    image.setDotsPerMeterX(round(dpi / .0254))
    image.setDotsPerMeterY(round(dpi / .0254))
    image.fill(QColor("white"))
    painter = QPainter(image)
    if not painter.isActive():
        raise RuntimeError("Could not initialize raster image painter")
    paint_sheet(painter, layout, placements, {part.id: part for part in parts}, settings,
                (0, 0, pixel_w, pixel_h), dpi / 25.4)
    painter.end()
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    fmt = "JPG" if image_format in {"JPEG", "JPG"} else "PNG"
    if not image.save(str(output), fmt, quality=95 if fmt == "JPG" else -1):
        raise OSError(f"Could not write {fmt} image to {output}")
    return output


class OdaFileConverterAdapter:
    """Optional ODA converter bridge. It does not install or bundle ODA software."""

    def __init__(self, executable: str | Path | None = None):
        self.executable = self._detect(executable)

    @staticmethod
    def _detect(explicit=None):
        candidates = [str(explicit)] if explicit else []
        env_path = os.environ.get("ODA_FILE_CONVERTER")
        if env_path:
            candidates.append(env_path)
        found = shutil.which("ODAFileConverter.exe") or shutil.which("ODAFileConverter")
        if found:
            candidates.append(found)
        program_files = [os.environ.get("ProgramFiles", r"C:\Program Files"),
                         os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")]
        for root in program_files:
            candidates.extend([
                str(Path(root) / "ODA" / "ODAFileConverter" / "ODAFileConverter.exe"),
                str(Path(root) / "ODAFileConverter" / "ODAFileConverter.exe"),
            ])
        for candidate in candidates:
            path = Path(candidate).expanduser()
            if path.is_file():
                return path.resolve()
        return None

    @property
    def available(self) -> bool:
        return self.executable is not None

    @property
    def status(self) -> str:
        if not self.executable:
            return ("ODA File Converter not detected. DWG conversion is unavailable. "
                    "Download only from https://www.opendesign.com/guestfiles/oda_file_converter; "
                    "check ODA terms for commercial use before using it with NestingStudio.")
        return (f"ODA File Converter detected at {self.executable}. Its installed release's "
                "input-version support has not been independently verified.")

    def _convert(self, source: str | Path, output_folder: str | Path, target_format: str,
                 version: str = "ACAD2018", timeout: int = 120) -> Path:
        target_format = str(target_format).upper()
        if target_format not in {"DXF", "DWG"}:
            raise ValueError("ODA conversion target must be DXF or DWG")
        if version not in set(ODA_OUTPUT_VERSIONS.values()):
            raise ValueError(f"Unsupported ODA output version: {version}")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("Conversion timeout must be a positive number of seconds")
        if not self.executable:
            raise RuntimeError(
                "DWG interoperability is unavailable: ODA File Converter was not detected. "
                "Download it from https://www.opendesign.com/guestfiles/oda_file_converter "
                "under ODA's current license terms, then set ODA_FILE_CONVERTER to its executable "
                "or add it to PATH. ODA states its free example converter is for non-commercial "
                "applications only; confirm appropriate commercial rights before use."
            )
        source_path = Path(source).resolve()
        if not source_path.is_file():
            raise FileNotFoundError(f"CAD conversion input does not exist: {source_path}")
        output_dir = Path(output_folder).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        input_dir = output_dir / "source"
        input_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, input_dir / source_path.name)
        args = [str(self.executable), str(input_dir), str(output_dir), version,
                target_format.upper(), "0", "1"]
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=float(timeout), check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"ODA File Converter could not complete conversion: {exc}") from exc
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "No diagnostic output").strip()
            raise RuntimeError(f"ODA File Converter failed (exit {result.returncode}): {detail}")
        converted = output_dir / f"{source_path.stem}.{target_format.lower()}"
        if not converted.is_file():
            candidates = [item for item in output_dir.glob(f"{source_path.stem}.*")
                          if item.suffix.casefold() == f".{target_format.casefold()}"]
            if candidates:
                converted = candidates[0]
        if not converted.is_file():
            candidates = list(output_dir.glob(f"{source_path.stem}.*"))
            raise RuntimeError("ODA File Converter returned success but produced no expected file: "
                               + (", ".join(str(item.name) for item in candidates) or "output folder is empty"))
        return converted

    def import_dwg(self, source: str | Path, tolerance: float = 1e-5) -> list[Part]:
        from .dxf import import_dxf

        with tempfile.TemporaryDirectory(prefix="nestingstudio-oda-") as temp:
            converted = self._convert(source, temp, "DXF")
            return import_dxf(converted, tolerance)

    def convert_to_dxf(self, source: str | Path, output_folder: str | Path,
                       version: str = "ACAD2018") -> Path:
        return self._convert(source, output_folder, "DXF", version)

    def export_dwg(self, dxf_source: str | Path, output_path: str | Path,
                   version: str = "ACAD2018") -> Path:
        output_path = Path(output_path)
        with tempfile.TemporaryDirectory(prefix="nestingstudio-oda-") as temp:
            converted = self._convert(dxf_source, temp, "DWG", version)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(converted, output_path)
        return output_path
