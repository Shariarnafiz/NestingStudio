from __future__ import annotations

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QBrush, QPen, QPolygonF
from PySide6.QtWidgets import QGraphicsPolygonItem, QGraphicsScene, QGraphicsSimpleTextItem, QGraphicsView

from ..models import LayoutSheet, NestResult, Placement


def _polygon(points, offset_x: float = 0.0, offset_y: float = 0.0) -> QPolygonF:
    return QPolygonF([QPointF(float(x) + offset_x, float(y) + offset_y) for x, y in points])


class NestCanvas(QGraphicsView):
    """Interactive vector canvas: wheel zoom, middle-button pan, and tooltips."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHints(self.renderHints())
        self.setBackgroundBrush(QColor("#0b1220"))
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setMinimumSize(520, 420)

    def wheelEvent(self, event) -> None:
        factor = 1.18 if event.angleDelta().y() > 0 else 1 / 1.18
        self.scale(factor, factor)
        event.accept()

    def _draw_loop(self, points, offset_x: float, offset_y: float, pen: QPen, brush: QBrush | None = None) -> QGraphicsPolygonItem:
        item = QGraphicsPolygonItem(_polygon(points, offset_x, offset_y))
        item.setPen(pen)
        if brush:
            item.setBrush(brush)
        self._scene.addItem(item)
        return item

    def set_result(self, result: NestResult | None) -> None:
        self._scene.clear()
        if result is None or not result.layouts:
            text = self._scene.addSimpleText("Run nesting to view a layout")
            text.setBrush(QBrush(QColor("#94a3b8")))
            text.setPos(24, 24)
            self._scene.setSceneRect(0, 0, 760, 520)
            self.resetTransform()
            return

        layout_offsets: dict[int, tuple[float, float]] = {}
        x_cursor = 0.0
        gap = 80.0
        for layout in result.layouts:
            min_x = min(point[0] for point in layout.outer)
            min_y = min(point[1] for point in layout.outer)
            max_x = max(point[0] for point in layout.outer)
            max_y = max(point[1] for point in layout.outer)
            layout_offsets[layout.index] = (x_cursor - min_x, -min_y)
            x_cursor += (max_x - min_x) + gap

        sheet_pen = QPen(QColor("#64748b"), 1.5)
        sheet_brush = QBrush(QColor("#162033"))
        exclusion_pen = QPen(QColor("#ef4444"), 1.0, Qt.PenStyle.DashLine)
        for layout in result.layouts:
            offset_x, offset_y = layout_offsets[layout.index]
            sheet = self._draw_loop(layout.outer, offset_x, offset_y, sheet_pen, sheet_brush)
            sheet.setToolTip(f"{layout.name} • {layout.material}")
            for exclusion in layout.exclusions:
                self._draw_loop(exclusion, offset_x, offset_y, exclusion_pen)
            label = self._scene.addSimpleText(f"{layout.name}  •  {layout.material}")
            label.setBrush(QBrush(QColor("#cbd5e1")))
            label.setPos(offset_x + min(point[0] for point in layout.outer), offset_y + max(point[1] for point in layout.outer) + 8)

        for placement in result.placements:
            if placement.sheet_index not in layout_offsets:
                continue
            offset_x, offset_y = layout_offsets[placement.sheet_index]
            fill = QColor(placement.color)
            fill.setAlpha(175)
            pen = QPen(QColor(placement.color), 1.2)
            item = self._draw_loop(placement.outer, offset_x, offset_y, pen, QBrush(fill))
            item.setToolTip(f"{placement.part_name} • copy {placement.copy_index} • rotation {placement.rotation:g}°")
            for hole in placement.holes:
                self._draw_loop(hole, offset_x, offset_y, pen, QBrush(QColor("#0b1220")))
            center_x = sum(point[0] for point in placement.outer) / len(placement.outer)
            center_y = sum(point[1] for point in placement.outer) / len(placement.outer)
            label = self._scene.addSimpleText(placement.part_name)
            label.setBrush(QBrush(QColor("#f8fafc")))
            label.setPos(offset_x + center_x, offset_y + center_y)

        analysis = result.parameters.get("common_line_analysis", {})
        if analysis.get("enabled"):
            for lines, color, pen_style, description in (
                (analysis.get("lines", []), "#fbbf24", Qt.PenStyle.SolidLine, "Verified coincident shared edge"),
                (analysis.get("near_collinear_candidates", []), "#fb923c", Qt.PenStyle.DotLine, "Near-collinear candidate; not included in savings"),
            ):
                common_pen = QPen(QColor(color), 2.5, pen_style)
                for shared in lines:
                    sheet_index = int(shared["sheet_index"])
                    if sheet_index not in layout_offsets:
                        continue
                    offset_x, offset_y = layout_offsets[sheet_index]
                    (x1, y1), (x2, y2) = shared["coordinates"]
                    item = self._scene.addLine(
                        x1 + offset_x, y1 + offset_y, x2 + offset_x, y2 + offset_y, common_pen
                    )
                    item.setToolTip(f"{description} • {float(shared['length']):.3f} mm")

        rect = self._scene.itemsBoundingRect().adjusted(-30, -30, 30, 30)
        self._scene.setSceneRect(rect)
        self.resetTransform()
        self.fitInView(rect, Qt.AspectRatioMode.KeepAspectRatio)

