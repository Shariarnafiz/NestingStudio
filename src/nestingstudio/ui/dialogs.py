from __future__ import annotations

import math

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QBrush, QPen, QPolygonF
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QComboBox,
    QGraphicsPolygonItem,
    QGraphicsScene,
    QGraphicsView,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QSpinBox,
    QVBoxLayout,
)

from ..dxf import DxfRepairPreview
from ..geometry import circle, parse_polygon_list, parse_polygon_text, polygon_to_shapely, rectangle, ring, validate_polygon
from ..models import Part, Sheet


def _length_spin(value: float = 100.0) -> QDoubleSpinBox:
    spin = QDoubleSpinBox()
    spin.setRange(0.001, 1_000_000.0)
    spin.setDecimals(3)
    spin.setValue(value)
    spin.setSuffix(" mm")
    return spin


def _integer_spin(value: int = 1) -> QSpinBox:
    spin = QSpinBox()
    spin.setRange(1, 1_000_000)
    spin.setValue(value)
    return spin


class ShapeDialog(QDialog):
    def __init__(self, kind: str, parent=None, default_rotation_step: float = 15.0,
                 material: str = "Generic", thickness: float = 1.0):
        super().__init__(parent)
        self.kind = kind
        self.setWindowTitle(f"Add {kind}")
        self.setModal(True)
        self.name = QLineEdit(kind)
        self.material = QLineEdit(material)
        self.thickness = _length_spin(thickness)
        self.quantity = _integer_spin()
        self.rotation = _length_spin(15.0)
        self.rotation.setValue(max(0.1, min(360.0, float(default_rotation_step))))
        self.rotation.setRange(0.1, 360.0)
        self.rotation.setDecimals(2)
        self.rotation.setSuffix("°")
        self.allow_rotation = QCheckBox("Allow rotation")
        self.allow_rotation.setChecked(True)
        self.allowed_angles = QLineEdit()
        self.allowed_angles.setPlaceholderText("Optional: 0, 90, 180")
        self.allowed_angles.setToolTip("Leave blank to use the rotation step. Enter explicit degrees to restrict this part.")
        self.grain_enabled = QCheckBox("Constrain to grain direction")
        self.grain_enabled.setChecked(False)
        self.grain_angle = QDoubleSpinBox()
        self.grain_angle.setRange(0.0, 359.99)
        self.grain_angle.setDecimals(2)
        self.grain_angle.setSuffix("°")
        self.grain_tolerance = QDoubleSpinBox()
        self.grain_tolerance.setRange(0.0, 180.0)
        self.grain_tolerance.setDecimals(2)
        self.grain_tolerance.setSuffix("°")
        self.priority = QSpinBox()
        self.priority.setRange(0, 1000)
        self.layer = QLineEdit("CUT")
        form = QFormLayout()
        form.addRow("Name", self.name)
        form.addRow("Material type", self.material)
        form.addRow("Thickness", self.thickness)
        if kind == "Rectangle":
            self.width = _length_spin(100.0)
            self.height = _length_spin(50.0)
            form.addRow("Width", self.width)
            form.addRow("Height", self.height)
        elif kind == "Circle":
            self.diameter = _length_spin(50.0)
            form.addRow("Diameter", self.diameter)
        else:
            self.outer_diameter = _length_spin(80.0)
            self.inner_diameter = _length_spin(40.0)
            form.addRow("Outer diameter", self.outer_diameter)
            form.addRow("Inner diameter", self.inner_diameter)
        form.addRow("Quantity", self.quantity)
        form.addRow("Rotation", self.allow_rotation)
        form.addRow("Rotation step", self.rotation)
        form.addRow("Allowed angles", self.allowed_angles)
        form.addRow("Grain constraint", self.grain_enabled)
        form.addRow("Grain axis", self.grain_angle)
        form.addRow("Grain tolerance", self.grain_tolerance)
        form.addRow("Priority", self.priority)
        form.addRow("Layer", self.layer)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def build_part(self) -> Part:
        if self.kind == "Rectangle":
            outer = rectangle(self.width.value(), self.height.value())
            holes = []
        elif self.kind == "Circle":
            outer = circle(self.diameter.value() / 2.0)
            holes = []
        else:
            outer, holes = ring(self.outer_diameter.value() / 2.0, self.inner_diameter.value() / 2.0)
        rotation_angles = None
        raw_angles = self.allowed_angles.text().strip()
        if raw_angles:
            rotation_angles = []
            for token in raw_angles.replace(";", ",").split(","):
                token = token.strip()
                if not token:
                    continue
                try:
                    angle = float(token)
                except ValueError as exc:
                    raise ValueError(f"Invalid rotation angle '{token}'. Use comma-separated degrees.") from exc
                if not math.isfinite(angle):
                    raise ValueError("Rotation angles must be finite numbers.")
                normalized = round(angle % 360.0, 6)
                if normalized not in rotation_angles:
                    rotation_angles.append(normalized)
            if not rotation_angles:
                raise ValueError("Enter at least one allowed rotation angle.")
        return Part(
            name=self.name.text().strip() or self.kind,
            material=self.material.text(),
            thickness=self.thickness.value(),
            outer=outer,
            holes=holes,
            quantity=self.quantity.value(),
            rotation_step=self.rotation.value(),
            allow_rotation=self.allow_rotation.isChecked(),
            rotation_angles=rotation_angles,
            grain_angle=self.grain_angle.value() if self.grain_enabled.isChecked() else None,
            tilt_tolerance=self.grain_tolerance.value(),
            priority=self.priority.value(),
            layer=self.layer.text().strip() or "CUT",
            source="basic",
        )


class RepairPreviewDialog(QDialog):
    """Interactive visual confirmation for repaired CAD contours."""

    def __init__(self, preview: DxfRepairPreview, parent=None):
        super().__init__(parent)
        self.preview = preview
        self.setWindowTitle("CAD repair preview")
        self.setModal(True)
        summary = QLabel(
            f"{len(preview.loops)} closed contour(s) • "
            f"{preview.duplicate_entities_removed} duplicate(s) removed • "
            f"{preview.endpoints_snapped} endpoint(s) snapped • "
            f"{preview.open_contours} open contour(s) • "
            f"source units: {preview.source_units} • curve tolerance: {preview.curve_tolerance:g} mm"
        )
        summary.setWordWrap(True)
        self.canvas = QGraphicsView()
        self.canvas.setMinimumSize(640, 360)
        self.canvas.setRenderHints(self.canvas.renderHints())
        self.canvas.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.canvas.setBackgroundBrush(QColor("#0b1220"))
        self._draw_preview()
        self.issues = QListWidget()
        if preview.issues:
            for issue in preview.issues:
                prefix = "Ambiguous: " if issue.ambiguous else ""
                self.issues.addItem(f"{prefix}{issue.kind}: {issue.message}")
        else:
            self.issues.addItem("No unresolved contour issues detected.")
        self.confirm_ambiguous = QCheckBox("I confirm the proposed ambiguous joins")
        self.confirm_ambiguous.setVisible(preview.ambiguous)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self._accept_repairs)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(summary)
        layout.addWidget(self.canvas)
        layout.addWidget(QLabel("Repair notes"))
        layout.addWidget(self.issues)
        layout.addWidget(self.confirm_ambiguous)
        layout.addWidget(buttons)

    def _draw_preview(self) -> None:
        scene = QGraphicsScene(self.canvas)
        for loop in self.preview.loops:
            polygon = QPolygonF([QPointF(float(x), float(y)) for x, y in loop.points])
            item = QGraphicsPolygonItem(polygon)
            item.setPen(QPen(QColor("#38bdf8"), 1.5))
            item.setBrush(QBrush(QColor(14, 116, 144, 80)))
            item.setToolTip(f"{loop.source_type} • layer {loop.layer}")
            scene.addItem(item)
        if self.preview.issues:
            for issue in self.preview.issues:
                if issue.points:
                    polygon = QPolygonF([QPointF(float(x), float(y)) for x, y in issue.points])
                    item = QGraphicsPolygonItem(polygon)
                    item.setPen(QPen(QColor("#f97316"), 1.0, Qt.PenStyle.DashLine))
                    scene.addItem(item)
        self.canvas.setScene(scene)
        rect = scene.itemsBoundingRect().adjusted(-20, -20, 20, 20)
        if rect.isValid() and not rect.isNull():
            scene.setSceneRect(rect)
            self.canvas.fitInView(rect, Qt.AspectRatioMode.KeepAspectRatio)

    def _accept_repairs(self) -> None:
        if self.preview.ambiguous and not self.confirm_ambiguous.isChecked():
            self.issues.setStyleSheet("QListWidget { border: 1px solid #f97316; }")
            return
        self.accept()


class SheetDialog(QDialog):
    def __init__(self, parent=None, material: str = "Generic", thickness: float = 1.0,
                 currency: str = "USD"):
        super().__init__(parent)
        self.setWindowTitle("Add sheet")
        self.setModal(True)
        self.name = QLineEdit("Sheet 1")
        self.width = _length_spin(600.0)
        self.height = _length_spin(300.0)
        self.quantity = _integer_spin()
        self.material = QLineEdit(material)
        self.thickness = _length_spin(thickness)
        self.currency = QComboBox()
        self.currency.setEditable(True)
        self.currency.addItems(["USD", "EUR", "GBP", "BDT", "CAD", "AUD"])
        self.currency.setCurrentText(currency)
        self.unit_cost = QDoubleSpinBox()
        self.unit_cost.setRange(0.0, 1_000_000.0)
        self.unit_cost.setDecimals(4)
        self.additional_cost = QDoubleSpinBox()
        self.additional_cost.setRange(0.0, 1_000_000.0)
        self.additional_cost.setDecimals(4)
        form = QFormLayout()
        form.addRow("Name", self.name)
        form.addRow("Width", self.width)
        form.addRow("Height", self.height)
        form.addRow("Quantity", self.quantity)
        form.addRow("Material", self.material)
        form.addRow("Thickness", self.thickness)
        form.addRow("Currency", self.currency)
        form.addRow("Unit cost", self.unit_cost)
        form.addRow("Additional purchase cost per sheet", self.additional_cost)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def build_sheet(self) -> Sheet:
        return Sheet(
            name=self.name.text().strip() or "Sheet",
            outer=rectangle(self.width.value(), self.height.value()),
            quantity=self.quantity.value(),
            material=self.material.text(),
            thickness=self.thickness.value(),
            currency=self.currency.currentText(),
            unit_cost=self.unit_cost.value(),
            additional_cost=self.additional_cost.value(),
        )


class IrregularSheetDialog(QDialog):
    """Dialog for arbitrary stock boundaries and defect/clamp exclusions."""

    def __init__(self, parent=None, material: str = "Generic", thickness: float = 1.0,
                 currency: str = "USD"):
        super().__init__(parent)
        self.setWindowTitle("Add irregular sheet")
        self.setModal(True)
        self.name = QLineEdit("Irregular sheet")
        self.points = QLineEdit("0,0; 200,0; 180,120; 0,100")
        self.exclusions = QPlainTextEdit()
        self.exclusions.setPlaceholderText("One exclusion polygon per line, for example: 40,20; 70,20; 70,45; 40,45")
        self.exclusions.setMaximumHeight(90)
        self.quantity = _integer_spin()
        self.material = QLineEdit(material)
        self.thickness = _length_spin(thickness)
        self.currency = QComboBox()
        self.currency.setEditable(True)
        self.currency.addItems(["USD", "EUR", "GBP", "BDT", "CAD", "AUD"])
        self.currency.setCurrentText(currency)
        self.unit_cost = QDoubleSpinBox()
        self.unit_cost.setRange(0.0, 1_000_000.0)
        self.unit_cost.setDecimals(4)
        self.additional_cost = QDoubleSpinBox()
        self.additional_cost.setRange(0.0, 1_000_000.0)
        self.additional_cost.setDecimals(4)
        form = QFormLayout()
        form.addRow("Name", self.name)
        form.addRow("Boundary points", self.points)
        form.addRow("Defect / clamp exclusions", self.exclusions)
        form.addRow("Quantity", self.quantity)
        form.addRow("Material", self.material)
        form.addRow("Thickness", self.thickness)
        form.addRow("Currency", self.currency)
        form.addRow("Unit cost", self.unit_cost)
        form.addRow("Additional purchase cost per sheet", self.additional_cost)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Enter closed polygons as x,y pairs separated by semicolons."))
        layout.addLayout(form)
        layout.addWidget(buttons)

    def build_sheet(self) -> Sheet:
        outer = parse_polygon_text(self.points.text())
        exclusions = parse_polygon_list(self.exclusions.toPlainText())
        outer_validity = validate_polygon(outer)
        if not outer_validity.valid:
            raise ValueError("Invalid sheet boundary: " + "; ".join(outer_validity.issues))
        outer_shape = polygon_to_shapely(outer)
        for exclusion in exclusions:
            exclusion_validity = validate_polygon(exclusion)
            if not exclusion_validity.valid:
                raise ValueError("Invalid exclusion polygon: " + "; ".join(exclusion_validity.issues))
            if not outer_shape.covers(polygon_to_shapely(exclusion)):
                raise ValueError("Every exclusion must be fully inside the sheet boundary.")
        return Sheet(
            name=self.name.text().strip() or "Irregular sheet",
            outer=outer,
            exclusions=exclusions,
            quantity=self.quantity.value(),
            material=self.material.text(),
            thickness=self.thickness.value(),
            currency=self.currency.currentText(),
            unit_cost=self.unit_cost.value(),
            additional_cost=self.additional_cost.value(),
            source="irregular",
        )

