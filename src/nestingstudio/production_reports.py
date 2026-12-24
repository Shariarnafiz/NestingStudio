"""Shop-floor production report data and vector PDF rendering."""

from __future__ import annotations

import hashlib
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PySide6.QtCore import QMarginsF, QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontDatabase, QPageLayout, QPageSize,
    QPainter, QPainterPath, QPen, QPdfWriter, QPolygonF,
)
from PySide6.QtWidgets import QGraphicsPathItem, QGraphicsPolygonItem, QGraphicsScene, QGraphicsSimpleTextItem, QGraphicsView
from shapely.geometry import Polygon as ShapelyPolygon

from .costing import CostingSettings, calculate_quote
from .models import LayoutSheet, NestResult, Part, ProductionJob, Sheet

COMPLETION_STATES = ("Not recorded", "Not started", "In progress", "Completed", "On hold")


@dataclass
class ProductionReportSettings:
    customer: str = ""
    job_number: str = ""
    production_order: str = ""
    operator: str = ""
    mode: str = "pre_cut"
    instructions: str = ""
    production_notes: str = ""
    completion_status: str = "Not recorded"
    actual_data_recorded: bool = False
    actual_quantities: dict[str, int] = field(default_factory=dict)
    actual_material_consumed_mm2: float | None = None
    actual_scrap_area_mm2: float | None = None
    actual_remnant_area_mm2: float | None = None
    page_size: str = "A4"
    orientation: str = "Portrait"
    include_all_sheets: bool = True
    selected_sheet_indices: list[int] = field(default_factory=list)

    def __post_init__(self):
        if self.mode not in {"pre_cut", "post_cut"}:
            raise ValueError("Report mode must be pre_cut or post_cut")
        if self.completion_status not in COMPLETION_STATES:
            raise ValueError("Unknown production completion status")
        if self.page_size not in {"A4", "A3"}:
            raise ValueError("Report page size must be A4 or A3")
        if self.orientation not in {"Portrait", "Landscape"}:
            raise ValueError("Report orientation must be Portrait or Landscape")
        self.actual_quantities = {
            str(key): _whole_nonnegative(value, f"Actual quantity for {key}")
            for key, value in self.actual_quantities.items()
        }
        for name in ("actual_material_consumed_mm2", "actual_scrap_area_mm2", "actual_remnant_area_mm2"):
            value = getattr(self, name)
            if value is not None:
                number = float(value)
                if not math.isfinite(number) or number < 0:
                    raise ValueError(f"{name.replace('_', ' ').capitalize()} must be finite and non-negative")
                setattr(self, name, number)
        self.selected_sheet_indices = sorted(set(int(i) for i in self.selected_sheet_indices if int(i) >= 0))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _whole_nonnegative(value: Any, label: str) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{label} must be a non-negative whole number") from exc
    if result != value or result < 0:
        raise ValueError(f"{label} must be a non-negative whole number")
    return result


def part_map_colors(parts: list[Part]) -> dict[str, QColor]:
    """Stable vivid map color by part identity, independent of Python hash seed."""
    result = {}
    for part in parts:
        digest = hashlib.sha256(part.id.encode("utf-8")).digest()
        hue = int.from_bytes(digest[:2], "big") % 360
        saturation = 155 + digest[2] % 70
        value = 190 + digest[3] % 55
        result[part.id] = QColor.fromHsv(hue, saturation, value)
    return result


def _selected_result(result: NestResult | None, selected_indices: set[int] | None) -> NestResult | None:
    if result is None or selected_indices is None:
        return result
    layouts = [layout for layout in result.layouts if layout.index in selected_indices]
    placements = [placement for placement in result.placements if placement.sheet_index in selected_indices]
    parameters = dict(result.parameters)
    repeat = parameters.get("repeat_analysis")
    if isinstance(repeat, dict):
        filtered_groups = []
        for group in repeat.get("groups", []):
            indices = [index for index in group.get("sheet_indices", []) if index in selected_indices]
            if indices:
                filtered_groups.append({**group, "sheet_indices": indices, "repeat_count": len(indices)})
        parameters["repeat_analysis"] = {
            **repeat, "groups": filtered_groups,
            "distinct_layout_count": len(filtered_groups),
            "estimated_setup_reductions": max(0, len(layouts) - len(filtered_groups)),
        }
    return NestResult(
        placements=placements, layouts=layouts,
        unplaced=list(result.unplaced), utilization=result.utilization,
        parameters=parameters, elapsed_seconds=result.elapsed_seconds,
        created_at=result.created_at,
    )


def build_production_report(
    *,
    project_name: str,
    parts: list[Part],
    sheets: list[Sheet],
    result: NestResult | None,
    job: ProductionJob,
    settings: ProductionReportSettings,
    costing_settings: CostingSettings | dict[str, Any] | None = None,
    selected_sheet_indices: list[int] | None = None,
) -> dict[str, Any]:
    """Build report records exclusively from current project/result inputs."""
    selected_set = None if selected_sheet_indices is None else set(selected_sheet_indices)
    selected_result = _selected_result(result, selected_set)
    part_by_id = {part.id: part for part in parts}
    unknown_actual_ids = set(settings.actual_quantities) - set(part_by_id)
    if settings.actual_data_recorded and unknown_actual_ids:
        raise ValueError("Actual quantities reference part IDs absent from this project: "
                         + ", ".join(sorted(unknown_actual_ids)))
    stock_by_id = {sheet.id: sheet for sheet in sheets}
    placed_by_part: dict[str, int] = {}
    for placement in selected_result.placements if selected_result else []:
        placed_by_part[placement.part_id] = placed_by_part.get(placement.part_id, 0) + 1
    stock_quantities: dict[str, int] = {}
    report_sheets = []
    total_stock_area = total_usable_area = total_part_area = total_waste_area = 0.0
    if selected_result:
        for layout in selected_result.layouts:
            stock_quantities[layout.sheet_id] = stock_quantities.get(layout.sheet_id, 0) + 1
            outer = ShapelyPolygon(layout.outer)
            usable = outer
            for exclusion in layout.exclusions:
                usable = usable.difference(ShapelyPolygon(exclusion))
            min_x, min_y, max_x, max_y = outer.bounds
            placements = [p for p in selected_result.placements if p.sheet_index == layout.index]
            parts_by_id = {part.id: part for part in parts}
            part_area = sum(float(parts_by_id[p.part_id].metrics()["area"])
                            if p.part_id in parts_by_id else ShapelyPolygon(p.outer, p.holes).area
                            for p in placements)
            waste = max(0.0, outer.area - part_area)
            total_stock_area += outer.area
            total_usable_area += usable.area
            total_part_area += part_area
            total_waste_area += waste
            source_stock = stock_by_id.get(layout.sheet_id)
            report_sheets.append({
                "index": layout.index,
                "sheet_number": len(report_sheets) + 1,
                "sheet_id": layout.sheet_id,
                "name": layout.name,
                "material": layout.material,
                "thickness_mm": layout.thickness,
                "width_mm": max_x - min_x,
                "height_mm": max_y - min_y,
                "gross_area_mm2": outer.area,
                "usable_area_mm2": usable.area,
                "part_area_mm2": part_area,
                "waste_area_mm2": waste,
                "utilization_percent": 100.0 * part_area / usable.area if usable.area else 0.0,
                "stock_quantity_used": stock_quantities[layout.sheet_id],
                "available_quantity": source_stock.quantity if source_stock else None,
                "placements": placements,
                "exclusions": layout.exclusions,
                "outer": layout.outer,
            })
    quote = calculate_quote(
        parts, selected_result, costing_settings, job=job, stock_catalog=sheets,
    )
    part_rows = []
    for part in parts:
        actual_quantity = settings.actual_quantities.get(part.id) if settings.actual_data_recorded else None
        part_rows.append({
            "id": part.id,
            "name": part.name,
            "required_quantity": part.quantity,
            "planned_quantity": placed_by_part.get(part.id, 0),
            "unplaced_quantity": max(0, part.quantity - placed_by_part.get(part.id, 0)),
            "actual_quantity": actual_quantity,
            "layer": part.layer,
            "color": part.color,
            "area_mm2": float(part.metrics()["area"]),
        })
    mode = settings.mode
    actual = None
    if mode == "post_cut":
        actual = {
            "recorded": settings.actual_data_recorded,
            "completion_status": settings.completion_status,
            "quantities": dict(settings.actual_quantities) if settings.actual_data_recorded else None,
            "material_consumed_mm2": settings.actual_material_consumed_mm2 if settings.actual_data_recorded else None,
            "scrap_area_mm2": settings.actual_scrap_area_mm2 if settings.actual_data_recorded else None,
            "remnant_area_mm2": settings.actual_remnant_area_mm2 if settings.actual_data_recorded else None,
            "notes": settings.production_notes,
        }
    return {
        "report_mode": mode,
        "report_label": "Pre-Cut Production Packet" if mode == "pre_cut" else "Post-Cut Production Record",
        "project_name": project_name,
        "customer": settings.customer,
        "job_number": settings.job_number,
        "production_order": settings.production_order,
        "operator": settings.operator,
        "instructions": settings.instructions if mode == "pre_cut" else "",
        "production_notes": settings.production_notes,
        "completion_status": settings.completion_status if mode == "post_cut" else None,
        "actual": actual,
        "material": job.material,
        "thickness_mm": job.thickness,
        "currency": job.currency,
        "parts": part_rows,
        "_source_parts": list(parts),
        "sheets": report_sheets,
        "totals": {
            "sheet_count": len(report_sheets),
            "part_area_mm2": total_part_area,
            "gross_material_area_mm2": total_stock_area,
            "usable_material_area_mm2": total_usable_area,
            "waste_area_mm2": total_waste_area,
            "utilization_percent": 100.0 * total_part_area / total_usable_area if total_usable_area else 0.0,
            "planned_part_copies": sum(placed_by_part.values()),
            "required_part_copies": sum(part.quantity for part in parts),
            "cutting_distance_mm": quote["cutting_distance_mm"],
            "pierces": quote["pierces"],
            "common_line_optimization": quote.get("common_line_optimization", {}),
            "estimated_cutting_minutes": quote["cutting_minutes"] + quote["piercing_minutes"],
            "estimated_production_minutes": quote["estimated_production_minutes"],
            "estimated_cost": quote["quoted_total"],
            "estimated_cost_currency": quote["currency"],
        },
        "quote": quote,
        "page_size": settings.page_size,
        "orientation": settings.orientation,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _polygon(points, min_x, max_y, scale, left, top) -> QPolygonF:
    return QPolygonF([QPointF(left + (float(x) - min_x) * scale,
                              top + (max_y - float(y)) * scale) for x, y in points])


class PickingMapView(QGraphicsView):
    """Zoomable vector map of one actual nested sheet and its placed parts."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setBackgroundBrush(QColor("#0b1220"))
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setMinimumSize(620, 420)

    def wheelEvent(self, event):
        factor = 1.18 if event.angleDelta().y() > 0 else 1 / 1.18
        self.scale(factor, factor)
        event.accept()

    def set_sheet(self, sheet: dict[str, Any] | None, parts: list[Part]):
        self._scene.clear()
        if sheet is None:
            label = self._scene.addSimpleText("Run nesting to create sheet picking maps")
            label.setBrush(QBrush(QColor("#94a3b8")))
            label.setPos(20, 20)
            self._scene.setSceneRect(0, 0, 760, 520)
            self.resetTransform()
            return
        outer = sheet["outer"]
        min_x, min_y, max_x, max_y = ShapelyPolygon(outer).bounds
        colors = part_map_colors(parts)
        outer_item = QGraphicsPolygonItem(QPolygonF([QPointF(x, -y) for x, y in outer]))
        outer_item.setPen(QPen(QColor("#94a3b8"), 1.4))
        outer_item.setBrush(QBrush(QColor("#f8fafc")))
        self._scene.addItem(outer_item)
        for exclusion in sheet["exclusions"]:
            item = QGraphicsPolygonItem(QPolygonF([QPointF(x, -y) for x, y in exclusion]))
            item.setPen(QPen(QColor("#dc2626"), 1.1, Qt.PenStyle.DashLine))
            item.setBrush(QBrush(QColor(220, 38, 38, 105)))
            item.setToolTip("Sheet defect or exclusion zone")
            self._scene.addItem(item)
        part_by_id = {part.id: part for part in parts}
        identifiers = {part.id: f"P{i:03d}" for i, part in enumerate(sorted(parts, key=lambda x: x.id), 1)}
        counts: dict[str, int] = {}
        for placement in sheet["placements"]:
            counts[placement.part_id] = counts.get(placement.part_id, 0) + 1
            path = QPainterPath()
            path.setFillRule(Qt.FillRule.OddEvenFill)
            path.addPolygon(QPolygonF([QPointF(x, -y) for x, y in placement.outer]))
            path.closeSubpath()
            for hole in placement.holes:
                path.addPolygon(QPolygonF([QPointF(x, -y) for x, y in hole]))
                path.closeSubpath()
            color = colors.get(placement.part_id, QColor("#64748b"))
            item = QGraphicsPathItem(path)
            item.setPen(QPen(color.darker(145), 0.8))
            fill = QColor(color)
            fill.setAlpha(230)
            item.setBrush(QBrush(fill))
            item.setToolTip(f"{identifiers.get(placement.part_id, placement.part_id)} • {placement.part_name} • copy {placement.copy_index} • ID {placement.part_id}")
            self._scene.addItem(item)
            shape = ShapelyPolygon(placement.outer, placement.holes)
            label_point = shape.representative_point()
            if shape.bounds[2] - shape.bounds[0] >= 8 and shape.bounds[3] - shape.bounds[1] >= 5:
                label = QGraphicsSimpleTextItem(identifiers.get(placement.part_id, placement.part_id))
                label.setBrush(QBrush(QColor("#101827")))
                label.setPos(label_point.x, -label_point.y)
                label.setToolTip(f"{placement.part_name} • {counts[placement.part_id]} instance(s) on this sheet")
                self._scene.addItem(label)
        legend_y = -max_y - max(10.0, (max_y - min_y) * .035)
        legend_x = min_x
        for part_id in sorted(counts):
            color = colors.get(part_id, QColor("#64748b"))
            swatch = QGraphicsPolygonItem(QPolygonF([
                QPointF(legend_x, legend_y), QPointF(legend_x + 6, legend_y),
                QPointF(legend_x + 6, legend_y + 3), QPointF(legend_x, legend_y + 3),
            ]))
            swatch.setPen(QPen(color.darker(145), .4))
            swatch.setBrush(QBrush(color))
            self._scene.addItem(swatch)
            part = part_by_id.get(part_id)
            legend = self._scene.addSimpleText(
                f"{identifiers.get(part_id, part_id)}  {part.name if part else part_id} × {counts[part_id]}"
            )
            legend.setBrush(QBrush(QColor("#e2e8f0")))
            legend.setPos(legend_x + 8, legend_y - 1)
            legend_y -= max(5.0, (max_y - min_y) * .035)
        self._scene.setSceneRect(self._scene.itemsBoundingRect().adjusted(-10, -10, 10, 10))
        self.resetTransform()
        self.fitInView(self._scene.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)


def _pdf_font_family() -> str:
    font_dir = Path("C:/Windows/Fonts")
    regular = font_dir / "segoeui.ttf"
    if regular.is_file():
        font_id = QFontDatabase.addApplicationFont(str(regular))
        families = QFontDatabase.applicationFontFamilies(font_id) if font_id >= 0 else []
        bold = font_dir / "segoeuib.ttf"
        if bold.is_file():
            QFontDatabase.addApplicationFont(str(bold))
        if families:
            return families[0]
    return "Segoe UI"


def _report_page_size(name: str) -> QPageSize:
    page_id = QPageSize.PageSizeId.A3 if name == "A3" else QPageSize.PageSizeId.A4
    return QPageSize(page_id)


def export_production_report_pdf(path: str | Path, report: dict[str, Any]) -> Path:
    output = Path(path)
    writer = QPdfWriter(str(output))
    writer.setTitle(f"NestingStudio {report['report_label']}")
    writer.setCreator("NestingStudio")
    writer.setResolution(144)
    page = _report_page_size(report["page_size"])
    orientation = QPageLayout.Orientation.Landscape if report["orientation"] == "Landscape" else QPageLayout.Orientation.Portrait
    writer.setPageSize(page)
    writer.setPageLayout(QPageLayout(page, orientation, QMarginsF(14, 14, 14, 14)))
    paint_production_report(writer, report)
    return output


def paint_production_report(device, report: dict[str, Any]) -> None:
    """Render a report to QPdfWriter or QPrinter with shared page geometry."""
    painter = QPainter(device)
    if not painter.isActive():
        raise RuntimeError("Could not initialize production report painter")
    if hasattr(device, "width") and hasattr(device, "height"):
        painter.fillRect(QRect(0, 0, device.width(), device.height()), QColor("white"))
    # Use the active paint-device coordinate system directly. QPdfWriter and
    # QPrinter expose device dimensions in these coordinates; mixing those
    # with a separately DPI-converted page-layout rectangle caused clipping
    # on the right and bottom edges on some Windows printer drivers.
    device_width, device_height = device.width(), device.height()
    left, top = int(device_width * 0.05), int(device_height * 0.05)
    width, height = int(device_width * 0.90), int(device_height * 0.90)
    font_family = _pdf_font_family()
    parts = report["parts"]
    first_capacity = max(1, (height - 370) // 22)
    later_capacity = max(1, (height - 190) // 22)
    rest = max(0, len(parts) - first_capacity)
    summary_pages = 1 + math.ceil(rest / later_capacity)
    page_total = summary_pages + len(report["sheets"])
    page_number = 1

    def set_font(size=9, bold=False):
        font = QFont(font_family, size)
        font.setBold(bold)
        painter.setFont(font)

    def footer():
        painter.setPen(QColor("#64748b"))
        set_font(8)
        painter.drawLine(left, top + height - 20, left + width, top + height - 20)
        painter.drawText(QRect(left, top + height - 18, width, 18),
                         Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                         f"{report['report_label']}  •  Page {page_number} of {page_total}  •  {report['project_name']}")

    def next_page(map_header: bool = False):
        nonlocal page_number
        footer()
        if not device.newPage():
            raise RuntimeError("Could not create next production report page")
        page_number += 1
        painter.fillRect(QRect(0, 0, device.width(), device.height()), QColor("white"))
        if map_header:
            painter.fillRect(QRect(left, top, width, 48), QColor("#11233d"))
            painter.setPen(QColor("white"))
            set_font(14, True)
            painter.drawText(QRect(left + 14, top, width - 28, 48), Qt.AlignmentFlag.AlignVCenter,
                             f"{report['report_label']}  |  {report['project_name']}")

    def draw_text(value: str, x: int, y: int, w: int = width, size=9, bold=False, color="#17243a", h=22):
        painter.setPen(QColor(color))
        set_font(size, bold)
        painter.drawText(QRect(x, y, w, h), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, value)

    def draw_paragraph(value: str, y: int, size=9, color="#334155", maximum=95) -> int:
        if not value:
            return y
        painter.setPen(QColor(color))
        set_font(size)
        rect_text = QRect(left, y, width, maximum)
        flags = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap
        bounds = painter.fontMetrics().boundingRect(rect_text, int(flags), value)
        painter.drawText(rect_text, flags, value)
        return y + max(20, bounds.height()) + 4

    # Summary page: project/job metadata and genuine planned/recorded quantities.
    painter.fillRect(QRect(left, top, width, 84), QColor("#11233d"))
    painter.setPen(QColor("white"))
    set_font(18, True)
    painter.drawText(QRect(left + 18, top + 8, width - 36, 34), Qt.AlignmentFlag.AlignVCenter,
                     f"NestingStudio  |  {report['report_label']}")
    set_font(10)
    subtitle = f"{report['material']}  •  {report['thickness_mm']:g} mm  •  {report['project_name']}"
    painter.drawText(QRect(left + 18, top + 45, width - 36, 26), Qt.AlignmentFlag.AlignVCenter, subtitle)
    y = top + 100
    metadata = [
        f"Customer: {report['customer'] or 'Not specified'}",
        f"Job number: {report['job_number'] or 'Not specified'}    Production order: {report['production_order'] or 'Not specified'}",
        f"Operator: {report['operator'] or 'Not specified'}",
    ]
    for value in metadata:
        draw_text(value, left, y, size=9)
        y += 20
    if report["report_mode"] == "pre_cut":
        y = draw_paragraph("Operator instructions: " + (report["instructions"] or "None provided"), y)
    else:
        actual = report["actual"]
        status = report["completion_status"] or "Not recorded"
        draw_text(f"Completion status: {status}", left, y, size=9, bold=True)
        y += 20
        if actual and actual["recorded"]:
            for label, key in (("Actual material consumed", "material_consumed_mm2"),
                               ("Actual scrap area", "scrap_area_mm2"),
                               ("Usable remnant area", "remnant_area_mm2")):
                value = actual[key]
                draw_text(f"{label}: {value:,.2f} mm²" if value is not None else f"{label}: Not recorded", left, y, size=9)
                y += 18
            y = draw_paragraph("Production notes: " + (actual["notes"] or "None recorded"), y)
        else:
            draw_text("Actual production data: Not recorded", left, y, size=9, color="#b45309", bold=True)
            y += 20

    totals = report["totals"]
    estimate_label = "Estimated" if report["report_mode"] == "pre_cut" else "Estimated process values (not actual measurements)"
    draw_text(
        f"{estimate_label}: {totals['sheet_count']} sheet(s)  •  utilization {totals['utilization_percent']:.1f}%  •  "
        f"material {totals['gross_material_area_mm2']:,.1f} mm²  •  waste {totals['waste_area_mm2']:,.1f} mm²",
        left, y, size=9, bold=True, color="#1d4ed8", h=24,
    )
    y += 25
    price = "Not fully priced" if totals["estimated_cost"] is None else f"{totals['estimated_cost_currency']} {totals['estimated_cost']:,.2f}"
    common_line = totals.get("common_line_optimization", {})
    draw_text(
        f"Estimated cut {totals['cutting_distance_mm']:,.1f} mm  •  {totals['pierces']} pierces  •  "
        f"time {totals['estimated_production_minutes']:.1f} min  •  cost {price}",
        left, y, size=9,
    )
    y += 24
    if common_line.get("enabled"):
        draw_text(
            f"Common-line estimate: {common_line['estimated_distance_savings']:,.1f} mm saved vs conventional; CAM validation required.",
            left, y, size=7, color="#92400e",
        )
    y += 30
    draw_text("Part quantities", left, y, size=11, bold=True, color="#2563eb", h=24)
    y += 25
    draw_text("Part ID | Name | Required | Planned | Unplaced | Actual (post-cut only)", left, y, size=8, bold=True, color="#475569", h=19)
    y += 19
    row_height = 22
    start_index = 0
    capacity = first_capacity
    while start_index < len(parts):
        end_index = min(len(parts), start_index + capacity)
        for item in parts[start_index:end_index]:
            actual_qty = "Not recorded" if item["actual_quantity"] is None else str(item["actual_quantity"])
            draw_text(
                f"{item['id'][:16]} | {item['name'][:26]} | {item['required_quantity']} | "
                f"{item['planned_quantity']} | {item['unplaced_quantity']} | {actual_qty}",
                left, y, size=8, h=row_height,
            )
            y += row_height
        start_index = end_index
        if start_index < len(parts):
            next_page(map_header=True)
            y = top + 70
            draw_text("Part quantities (continued)", left, y, size=11, bold=True, color="#2563eb", h=24)
            y += 25
            draw_text("Part ID | Name | Required | Planned | Unplaced | Actual", left, y, size=8, bold=True, color="#475569", h=19)
            y += 19
            capacity = later_capacity

    if report["report_mode"] == "post_cut" and report["actual"] and report["actual"]["recorded"]:
        actual_quantities = report["actual"]["quantities"] or {}
        # Any part omitted from entered production records remains explicitly unknown.
        if actual_quantities:
            draw_text(f"Actual quantity records entered: {sum(actual_quantities.values())}", left, y + 3, size=8, color="#15803d")
    for sheet in report["sheets"]:
        next_page(map_header=True)
        draw_sheet_map(painter, device, report, sheet, report.get("_source_parts", []), left, top + 66, width, height - 100, font_family)
    footer()
    painter.end()


def draw_sheet_map(painter, device, report, sheet, parts, left, top, width, height, font_family):
    """Paint a true-scale vector sheet polygon with placements, holes and legend."""
    landscape = report["orientation"] == "Landscape"
    legend_width = int(width * (0.27 if landscape else 0.0))
    map_width = width - legend_width - (16 if landscape else 0)
    map_height = height - (int(height * 0.25) if not landscape else 8)
    x0, y0, x1, y1 = ShapelyPolygon(sheet["outer"]).bounds
    shape_w, shape_h = max(1e-9, x1 - x0), max(1e-9, y1 - y0)
    scale = min(map_width / shape_w, map_height / shape_h)
    drawn_width, drawn_height = shape_w * scale, shape_h * scale
    map_left = left + max(0, int((map_width - drawn_width) / 2))
    map_top = top + max(0, int((map_height - drawn_height) / 2))
    draw_text_local = lambda value, x, y, w=width, size=9, bold=False, color="#17243a", h=20: _draw_local_text(
        painter, font_family, value, x, y, w, size, bold, color, h
    )
    draw_text_local(
        f"Sheet {sheet['sheet_number']} of {len(report['sheets'])}  •  {sheet['name']}  •  ID {sheet['sheet_id']}  •  "
        f"{sheet['material']} {sheet['thickness_mm']:g} mm",
        left, top - 5, width, 11, True, "#17243a", 25,
    )
    draw_text_local(
        f"{sheet['width_mm']:,.1f} × {sheet['height_mm']:,.1f} mm  •  used {sheet['stock_quantity_used']} of "
        f"{sheet['available_quantity'] if sheet['available_quantity'] is not None else 'unknown'} available  •  "
        f"utilization {sheet['utilization_percent']:.1f}%  •  waste {sheet['waste_area_mm2']:,.1f} mm²",
        left, top + 20, width, 8, False, "#475569", 18,
    )
    painter.save()
    painter.setPen(QPen(QColor("#64748b"), 1.2))
    painter.setBrush(QBrush(QColor("#f8fafc")))
    painter.drawPolygon(_polygon(sheet["outer"], x0, y1, scale, map_left, map_top))
    for exclusion in sheet["exclusions"]:
        painter.setPen(QPen(QColor("#dc2626"), 1.0, Qt.PenStyle.DashLine))
        painter.setBrush(QBrush(QColor(220, 38, 38, 75)))
        painter.drawPolygon(_polygon(exclusion, x0, y1, scale, map_left, map_top))
    source_parts = report.get("_source_parts", [])
    colors = part_map_colors(source_parts)
    part_by_id = {part.id: part for part in source_parts}
    codes = {part.id: f"P{i:03d}" for i, part in enumerate(sorted(parts, key=lambda value: value.id), 1)}
    counts: dict[str, int] = {}
    for placement in sheet["placements"]:
        counts[placement.part_id] = counts.get(placement.part_id, 0) + 1
        path = QPainterPath()
        path.setFillRule(Qt.FillRule.OddEvenFill)
        path.addPolygon(_polygon(placement.outer, x0, y1, scale, map_left, map_top))
        path.closeSubpath()
        for hole in placement.holes:
            path.addPolygon(_polygon(hole, x0, y1, scale, map_left, map_top))
            path.closeSubpath()
        color = colors.get(placement.part_id, QColor("#64748b"))
        fill = QColor(color)
        fill.setAlpha(225)
        painter.setPen(QPen(color.darker(150), 0.9))
        painter.setBrush(QBrush(fill))
        painter.drawPath(path)
        point = ShapelyPolygon(placement.outer, placement.holes).representative_point()
        px = map_left + (point.x - x0) * scale
        py = map_top + (y1 - point.y) * scale
        if scale > 1.5:
            painter.setPen(QColor("#101827"))
            set_font = QFont(font_family, 8, QFont.Weight.Bold)
            painter.setFont(set_font)
            painter.drawText(QRect(int(px - 30), int(py - 8), 60, 16), Qt.AlignmentFlag.AlignCenter,
                             codes.get(placement.part_id, placement.part_id))
    painter.restore()
    legend_x = left + map_width + 18 if landscape else left
    legend_y = top + 48 + (map_height if not landscape else 0)
    if not landscape:
        legend_y = top + map_height + 38
    draw_text_local("Part identification", legend_x, legend_y, legend_width or width, 9, True, "#2563eb", 20)
    legend_y += 22
    for part_id in sorted(counts):
        color = colors.get(part_id, QColor("#64748b"))
        painter.save()
        painter.setPen(QPen(color.darker(150), .6))
        painter.setBrush(QBrush(color))
        painter.drawRect(QRectF(legend_x, legend_y + 3, 11, 11))
        painter.restore()
        part = part_by_id.get(part_id)
        label = f"{codes.get(part_id, part_id)}  {part.name if part else part_id} × {counts[part_id]}  [{part_id[:10]}]"
        draw_text_local(label, legend_x + 17, legend_y, legend_width or width - 17, 8, False, "#17243a", 19)
        legend_y += 21


def _draw_local_text(painter, font_family, value, x, y, w, size, bold, color, h):
    painter.setPen(QColor(color))
    font = QFont(font_family, size)
    font.setBold(bold)
    painter.setFont(font)
    painter.drawText(QRect(int(x), int(y), int(w), int(h)), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, value)
