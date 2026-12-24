from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import logging
import math
from pathlib import Path
import sys
from html import escape
import tempfile
from typing import Any

from PySide6.QtCore import QSettings, QThread, QUrl, Qt, Signal
from PySide6.QtGui import QAction, QColor, QDesktopServices, QDoubleValidator, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSlider,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtPrintSupport import QPrinter, QPrintPreviewDialog

from .. import __version__
from ..dxf import (
    analyze_dxf,
    export_layout_dxf,
    export_remnant_dxf,
    import_dxf,
    import_remnant_dxf,
)
from ..costing import (
    CostingSettings,
    calculate_quote,
    export_cost_quote_csv,
    export_cost_quote_pdf,
)
from ..cad_export import (
    CadExportSettings,
    ODA_OUTPUT_VERSIONS,
    OdaFileConverterAdapter,
    export_layout_dxf as export_cad_layout_dxf,
    export_layout_pdf,
    export_layout_raster,
    export_layout_svg,
    export_part_dxf,
)
from ..omax_export import OmaxExportSettings, OmaxLayerMap, OmaxLayoutAdapter, export_omax_dxf, validate_omax_geometry
from ..geometry import polygon_to_shapely
from ..models import NestResult, Part, Placement, ProductionJob, Sheet, validate_job_compatibility
from ..paths import diagnostics_directory
from ..nesting import SolverConfig, _sheet_geometry, nest_parts
from ..project_io import load_project, nest_result_from_dict, nest_result_to_dict, save_project
from ..progressive import ProgressiveNestingWorker, ProgressiveOptions, validate_candidate
from ..repeated import (
    RepeatedSearchOptions,
    optimize_repeated_layouts,
    progressive_repeated_rank,
)
from ..remnants import extract_remnant_sheets
from ..reports import export_quote_csv, result_summary
from ..production_reports import (
    COMPLETION_STATES,
    PickingMapView,
    ProductionReportSettings,
    build_production_report,
    export_production_report_pdf,
    paint_production_report,
)
from ..stock_selection import StockSelectionOptions, select_stock
from .canvas import NestCanvas
from .batch import BatchProcessingPage, BatchWorker
from .dialogs import IrregularSheetDialog, RepairPreviewDialog, ShapeDialog, SheetDialog

LOGGER = logging.getLogger("nestingstudio.ui")


def _validate_project_ui_settings(settings: dict[str, Any]) -> None:
    """Reject malformed persisted UI settings before replacing the open job."""
    groups = (
        "solver", "cad_import", "progressive", "stock_selection", "costing",
        "production_report", "cad_export", "omax_export", "migration",
    )
    for name in groups:
        value = settings.get(name, {})
        if not isinstance(value, dict):
            raise ValueError(f"Project setting '{name}' must be an object.")

    numeric_settings = {
        "cad_import": ("repair_tolerance_mm", "curve_tolerance_mm"),
        "solver": (
            "spacing", "geometry_tolerance", "common_line_tolerance", "common_line_weight",
            "edge_margin", "rotation_step", "rotation_refinement_tolerance_deg",
            "rotation_refinement_time_budget_seconds",
        ),
        "progressive": ("time_limit_seconds", "target_utilization", "random_seed", "repeat_preference"),
    }
    for group, keys in numeric_settings.items():
        values = settings.get(group, {})
        for key in keys:
            if key not in values:
                continue
            try:
                number = float(values[key])
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"Project setting '{group}.{key}' must be numeric.") from exc
            if not math.isfinite(number):
                raise ValueError(f"Project setting '{group}.{key}' must be finite.")

    integer_settings = {
        "solver": ("max_rotation_candidates",),
        "progressive": ("time_limit_seconds", "random_seed", "repeat_preference"),
    }
    for group, keys in integer_settings.items():
        values = settings.get(group, {})
        for key in keys:
            if key in values:
                try:
                    int(values[key])
                except (TypeError, ValueError, OverflowError) as exc:
                    raise ValueError(f"Project setting '{group}.{key}' must be a whole number.") from exc

    stock = settings.get("selected_stock")
    if stock is not None:
        if not isinstance(stock, dict):
            raise ValueError("Project setting 'selected_stock' must be an object.")
        for quantity in stock.values():
            try:
                int(quantity)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("Project selected-stock quantities must be whole numbers.") from exc

    history = settings.get("progressive_history", [])
    if not isinstance(history, list) or any(not isinstance(item, dict) for item in history):
        raise ValueError("Project setting 'progressive_history' must be a list of layout objects.")


APP_STYLESHEET = """
QMainWindow, QWidget { background: #0f172a; color: #e2e8f0; }
QFrame#sidebar { background: #111827; border-right: 1px solid #243244; }
QLabel#brand { color: #f8fafc; font-size: 22px; font-weight: 700; }
QLabel#muted { color: #94a3b8; }
QLabel#pageTitle { color: #f8fafc; font-size: 22px; font-weight: 700; }
QPushButton { background: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 6px; padding: 8px 12px; }
QPushButton:hover { background: #273449; border-color: #4f6b8a; }
QPushButton:pressed { background: #334155; }
QPushButton#primary { background: #2563eb; border-color: #3b82f6; color: white; font-weight: 600; }
QPushButton#primary:hover { background: #1d4ed8; }
QPushButton#nav { background: transparent; border: 0; border-radius: 6px; text-align: left; padding: 11px 13px; color: #94a3b8; }
QPushButton#nav:hover { background: #1e293b; color: #e2e8f0; }
QPushButton#nav:checked { background: #1d4ed8; color: white; }
QGroupBox { border: 1px solid #334155; border-radius: 8px; margin-top: 12px; padding: 12px; font-weight: 600; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 5px; color: #cbd5e1; }
QTableWidget { background: #111c2c; alternate-background-color: #142237; border: 1px solid #334155; gridline-color: #26364a; border-radius: 6px; }
QTableWidget::item { padding: 6px; }
QHeaderView::section { background: #1e293b; color: #cbd5e1; border: 0; padding: 7px; font-weight: 600; }
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox { background: #111c2c; border: 1px solid #334155; border-radius: 5px; padding: 6px; color: #e2e8f0; }
QTextEdit, QPlainTextEdit { background: #111c2c; border: 1px solid #334155; color: #e2e8f0; }
QCheckBox { color: #cbd5e1; spacing: 8px; }
QStatusBar { background: #111827; color: #94a3b8; }
"""


def _button(text: str, object_name: str | None = None) -> QPushButton:
    button = QPushButton(text)
    if object_name:
        button.setObjectName(object_name)
    return button


class PartsPage(QWidget):
    add_shape = Signal(str)
    import_requested = Signal()
    remove_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        title = QLabel("Parts")
        title.setObjectName("pageTitle")
        header.addWidget(title)
        header.addStretch()
        for label, kind in (("Rectangle", "Rectangle"), ("Circle", "Circle"), ("Ring", "Ring")):
            button = _button(f"+ {label}")
            button.clicked.connect(lambda _checked=False, value=kind: self.add_shape.emit(value))
            header.addWidget(button)
        import_button = _button("Import DXF")
        import_button.clicked.connect(self.import_requested.emit)
        header.addWidget(import_button)
        header.addWidget(QLabel("Tolerance"))
        self.tolerance = QDoubleSpinBox()
        self.tolerance.setRange(0.0001, 10.0)
        self.tolerance.setDecimals(4)
        self.tolerance.setValue(0.01)
        self.tolerance.setSuffix(" mm")
        self.tolerance.setToolTip("Near-coincident CAD endpoints are snapped within this tolerance.")
        header.addWidget(self.tolerance)
        header.addWidget(QLabel("Curve error"))
        self.curve_tolerance = QDoubleSpinBox()
        self.curve_tolerance.setRange(0.000001, 10.0)
        self.curve_tolerance.setDecimals(6)
        self.curve_tolerance.setValue(0.01)
        self.curve_tolerance.setSuffix(" mm max sagitta")
        self.curve_tolerance.setToolTip("Maximum chord sagitta for imported circular and bulge curves; separate from endpoint repair tolerance, nesting clearance and kerf.")
        header.addWidget(self.curve_tolerance)
        remove_button = _button("Remove selected")
        remove_button.clicked.connect(self.remove_requested.emit)
        header.addWidget(remove_button)
        layout.addLayout(header)
        description = QLabel("Define clean 2D part outlines, quantities, priorities, and rotation constraints. DXF imports open an interactive repair preview before acceptance.")
        description.setObjectName("muted")
        layout.addWidget(description)
        self.table = QTableWidget(0, 10)
        self.table.setHorizontalHeaderLabels(["Name", "Quantity", "Material", "Thickness", "Area", "Cut length", "Pierces", "Layer", "Priority", "Source"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(0, self.table.horizontalHeader().ResizeMode.Stretch)
        layout.addWidget(self.table)

    def refresh(self, parts: list[Part]) -> None:
        self.table.setRowCount(len(parts))
        for row, part in enumerate(parts):
            metrics = part.metrics()
            values = [
                part.name,
                str(part.quantity),
                part.material,
                f"{part.thickness:.3f}",
                f"{float(metrics['area']):.2f}",
                f"{float(metrics['cut_length']):.2f}",
                str(metrics["pierces"]),
                part.layer,
                str(part.priority),
                part.source,
            ]
            for column, value in enumerate(values):
                self.table.setItem(row, column, QTableWidgetItem(value))


class SheetsPage(QWidget):
    add_requested = Signal()
    add_irregular_requested = Signal()
    import_remnant_requested = Signal()
    extract_remnants_requested = Signal()
    export_remnants_requested = Signal()
    remove_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        title = QLabel("Sheets")
        title.setObjectName("pageTitle")
        header.addWidget(title)
        header.addStretch()
        add_button = _button("+ Rectangular", "primary")
        add_button.clicked.connect(self.add_requested.emit)
        header.addWidget(add_button)
        irregular_button = _button("+ Irregular")
        irregular_button.clicked.connect(self.add_irregular_requested.emit)
        header.addWidget(irregular_button)
        import_button = _button("Import remnant DXF")
        import_button.clicked.connect(self.import_remnant_requested.emit)
        header.addWidget(import_button)
        extract_button = _button("Extract remnants")
        extract_button.clicked.connect(self.extract_remnants_requested.emit)
        header.addWidget(extract_button)
        export_button = _button("Export remnants DXF")
        export_button.clicked.connect(self.export_remnants_requested.emit)
        header.addWidget(export_button)
        remove_button = _button("Remove selected")
        remove_button.clicked.connect(self.remove_requested.emit)
        header.addWidget(remove_button)
        layout.addLayout(header)
        description = QLabel("Set rectangular or irregular stock, defect/clamp exclusions, material metadata, and remnant inventory. Extracted remnants are saved with the native project.")
        description.setObjectName("muted")
        layout.addWidget(description)
        self.table = QTableWidget(0, 11)
        self.table.setHorizontalHeaderLabels(["Name", "Width", "Height", "Quantity", "Material", "Thickness", "Unit cost", "Currency", "Additional cost", "Exclusions", "Source"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(0, self.table.horizontalHeader().ResizeMode.Stretch)
        layout.addWidget(self.table)

    def refresh(self, sheets: list[Sheet]) -> None:
        self.table.setRowCount(len(sheets))
        for row, sheet in enumerate(sheets):
            xs = [point[0] for point in sheet.outer]
            ys = [point[1] for point in sheet.outer]
            values = [
                sheet.name,
                f"{max(xs) - min(xs):.2f}",
                f"{max(ys) - min(ys):.2f}",
                str(sheet.quantity),
                sheet.material,
                f"{sheet.thickness:.3f}",
                f"{sheet.unit_cost:.4f}",
                sheet.currency,
                f"{sheet.additional_cost:.4f}",
                str(len(sheet.exclusions)),
                sheet.source,
            ]
            for column, value in enumerate(values):
                self.table.setItem(row, column, QTableWidgetItem(value))


class NestingPage(QWidget):
    run_requested = Signal()
    cancel_requested = Signal()
    progressive_start_requested = Signal()
    progressive_pause_requested = Signal()
    progressive_resume_requested = Signal()
    progressive_stop_requested = Signal()
    history_selected = Signal(int)
    apply_job_requested = Signal()
    stock_select_requested = Signal()
    stock_accept_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        root = QVBoxLayout(self)
        header = QHBoxLayout()
        title = QLabel("Nesting")
        title.setObjectName("pageTitle")
        header.addWidget(title)
        header.addStretch()
        self.run_button = _button("Run true-shape nesting", "primary")
        self.run_button.clicked.connect(self.run_requested.emit)
        header.addWidget(self.run_button)
        self.cancel_button = _button("Cancel")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel_requested.emit)
        header.addWidget(self.cancel_button)
        root.addLayout(header)
        progressive_bar = QHBoxLayout()
        self.progressive_start_button = _button("Start optimization", "primary")
        self.progressive_pause_button = _button("Pause")
        self.progressive_resume_button = _button("Resume")
        self.progressive_stop_button = _button("Stop")
        self.progressive_start_button.clicked.connect(self.progressive_start_requested.emit)
        self.progressive_pause_button.clicked.connect(self.progressive_pause_requested.emit)
        self.progressive_resume_button.clicked.connect(self.progressive_resume_requested.emit)
        self.progressive_stop_button.clicked.connect(self.progressive_stop_requested.emit)
        progressive_bar.addWidget(self.progressive_start_button)
        progressive_bar.addWidget(self.progressive_pause_button)
        progressive_bar.addWidget(self.progressive_resume_button)
        progressive_bar.addWidget(self.progressive_stop_button)
        progressive_bar.addStretch()
        root.addLayout(progressive_bar)
        job_bar = QHBoxLayout()
        self.job_material = QLineEdit("Generic")
        self.job_material.setMaximumWidth(150)
        self.job_thickness = QDoubleSpinBox()
        self.job_thickness.setRange(0.001, 1_000_000.0)
        self.job_thickness.setDecimals(3)
        self.job_thickness.setValue(1.0)
        self.job_currency = QComboBox()
        self.job_currency.setEditable(True)
        self.job_currency.addItems(["USD", "EUR", "GBP", "BDT", "CAD", "AUD"])
        self.job_exchange_rates = QLineEdit("USD=1")
        self.job_exchange_rates.setPlaceholderText("USD=1; EUR=1.08")
        self.job_exchange_rates.setMaximumWidth(180)
        self.job_overhead = QDoubleSpinBox()
        self.job_overhead.setRange(0.0, 1000.0)
        self.job_overhead.setDecimals(2)
        self.job_apply_button = _button("Apply material to parts")
        self.job_apply_button.clicked.connect(self.apply_job_requested.emit)
        job_bar.addWidget(QLabel("Job material"))
        job_bar.addWidget(self.job_material)
        job_bar.addWidget(QLabel("Thickness (mm)"))
        job_bar.addWidget(self.job_thickness)
        job_bar.addWidget(QLabel("Cost currency"))
        job_bar.addWidget(self.job_currency)
        job_bar.addWidget(QLabel("FX to job currency"))
        job_bar.addWidget(self.job_exchange_rates)
        job_bar.addWidget(QLabel("Purchase overhead %"))
        job_bar.addWidget(self.job_overhead)
        job_bar.addWidget(self.job_apply_button)
        root.addLayout(job_bar)
        stock_bar = QHBoxLayout()
        self.stock_objective = QComboBox()
        self.stock_objective.addItem("Minimum Waste", "minimum_waste")
        self.stock_objective.addItem("Minimum Material Cost", "minimum_cost")
        self.stock_objective.addItem("Balanced Optimisation", "balanced")
        self.prefer_remnants = QCheckBox("Prioritise reusable remnants")
        self.select_stock_button = _button("Recommend stock", "primary")
        self.select_stock_button.clicked.connect(self.stock_select_requested.emit)
        self.accept_stock_button = _button("Use table selection")
        self.accept_stock_button.clicked.connect(self.stock_accept_requested.emit)
        stock_bar.addWidget(QLabel("Stock objective"))
        stock_bar.addWidget(self.stock_objective)
        stock_bar.addWidget(self.prefer_remnants)
        stock_bar.addWidget(self.select_stock_button)
        stock_bar.addWidget(self.accept_stock_button)
        stock_bar.addStretch()
        root.addLayout(stock_bar)
        self.stock_table = QTableWidget(0, 7)
        self.stock_table.setHorizontalHeaderLabels(["Use", "Stock", "Available", "Selected", "Utilization", "Waste area", "Cost"])
        self.stock_table.setMaximumHeight(150)
        self.stock_table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked | QAbstractItemView.EditTrigger.EditKeyPressed)
        root.addWidget(self.stock_table)
        self.stock_status = QLabel("Stock catalog not optimized. Recommendation search respects recorded quantities.")
        self.stock_status.setObjectName("muted")
        root.addWidget(self.stock_status)
        self.status = QLabel("Ready. True-shape placement validates polygon boundaries, defects, clearance and zero-gap contact.")
        self.status.setObjectName("muted")
        root.addWidget(self.status)
        body = QHBoxLayout()
        controls = QGroupBox("Solver controls")
        self.controls_group = controls
        controls.setFixedWidth(255)
        controls_layout = QVBoxLayout(controls)
        self.spacing = QDoubleSpinBox()
        self.spacing.setRange(0.001, 1000.0)
        self.spacing.setDecimals(3)
        self.spacing.setSuffix(" mm")
        self.clearance_mode = QComboBox()
        self.clearance_mode.addItem("Zero-gap contact allowed", "zero_gap")
        self.clearance_mode.addItem("Enforce minimum clearance", "minimum_clearance")
        self.clearance_mode.setCurrentIndex(1)
        self.spacing.setValue(1.0)
        self.geometry_tolerance = QDoubleSpinBox()
        self.geometry_tolerance.setRange(0.0, 0.01)
        self.geometry_tolerance.setDecimals(7)
        self.geometry_tolerance.setSingleStep(0.0000001)
        self.geometry_tolerance.setValue(0.0000001)
        self.geometry_tolerance.setSuffix(" mm")
        self.common_line_enabled = QCheckBox("Analyze common-line savings (estimate)")
        self.common_line_tolerance = QDoubleSpinBox()
        self.common_line_tolerance.setRange(0.000001, 10.0)
        self.common_line_tolerance.setDecimals(6)
        self.common_line_tolerance.setValue(0.01)
        self.common_line_tolerance.setSuffix(" mm")
        self.common_line_enabled.toggled.connect(self.common_line_tolerance.setEnabled)
        self.common_line_tolerance.setEnabled(False)
        self.common_line_optimization = QCheckBox("Optimize placements for shared cutting edges")
        self.common_line_objective = QComboBox()
        self.common_line_objective.addItem("Prefer sheet utilization", "utilization")
        self.common_line_objective.addItem("Prioritize shared cutting distance", "shared_cut")
        self.common_line_objective.addItem("Balance utilization and shared cuts", "balanced")
        self.common_line_weight = QSlider(Qt.Orientation.Horizontal)
        self.common_line_weight.setRange(0, 100)
        self.common_line_weight.setValue(50)
        self.common_line_weight_label = QLabel("Shared-cut preference: 50%")
        self.common_line_weight.valueChanged.connect(
            lambda value: self.common_line_weight_label.setText(f"Shared-cut preference: {value}%")
        )
        self.common_line_objective.setEnabled(False)
        self.common_line_weight.setEnabled(False)
        self.common_line_optimization.toggled.connect(self.common_line_objective.setEnabled)
        self.common_line_optimization.toggled.connect(self.common_line_weight.setEnabled)
        self.clearance_mode.currentIndexChanged.connect(self._update_clearance_controls)
        self._update_clearance_controls()
        self.edge_margin = QDoubleSpinBox()
        self.edge_margin.setRange(0.0, 1000.0)
        self.edge_margin.setDecimals(3)
        self.edge_margin.setSuffix(" mm")
        self.rotation_step = QDoubleSpinBox()
        self.rotation_step.setRange(0.1, 360.0)
        self.rotation_step.setDecimals(2)
        self.rotation_step.setValue(15.0)
        self.rotation_step.setSuffix("°")
        self.max_rotation_candidates = QSpinBox()
        self.max_rotation_candidates.setRange(1, 3600)
        self.max_rotation_candidates.setValue(3600)
        self.continuous_rotation = QCheckBox("Enable bounded continuous-angle refinement")
        self.rotation_refinement_tolerance = QDoubleSpinBox()
        self.rotation_refinement_tolerance.setRange(0.01, 5.0)
        self.rotation_refinement_tolerance.setDecimals(2)
        self.rotation_refinement_tolerance.setValue(0.25)
        self.rotation_refinement_tolerance.setSuffix("° accuracy")
        self.rotation_refinement_budget = QDoubleSpinBox()
        self.rotation_refinement_budget.setRange(0.01, 5.0)
        self.rotation_refinement_budget.setDecimals(2)
        self.rotation_refinement_budget.setValue(0.15)
        self.rotation_refinement_budget.setSuffix(" s per part/sheet")
        self.rotation_refinement_tolerance.setEnabled(False)
        self.rotation_refinement_budget.setEnabled(False)
        self.continuous_rotation.toggled.connect(self.rotation_refinement_tolerance.setEnabled)
        self.continuous_rotation.toggled.connect(self.rotation_refinement_budget.setEnabled)
        self.parts_in_parts = QCheckBox("Allow parts in interior holes")
        self.parts_in_parts.setChecked(True)
        self.candidate_strategy = QComboBox()
        self.candidate_strategy.addItem("NFP contact candidates", "nfp")
        self.candidate_strategy.addItem("Legacy boundary + grid", "legacy")
        self.optimization_time = QSpinBox()
        self.optimization_time.setRange(1, 3600)
        self.optimization_time.setValue(30)
        self.optimization_time.setSuffix(" s")
        self.target_utilization = QDoubleSpinBox()
        self.target_utilization.setRange(0.0, 100.0)
        self.target_utilization.setDecimals(1)
        self.target_utilization.setValue(90.0)
        self.target_utilization.setSuffix(" %")
        self.random_seed = QSpinBox()
        self.random_seed.setRange(0, 2_147_483_647)
        self.objective = QComboBox()
        self.objective.addItem("Maximize material utilization", "utilization")
        self.objective.addItem("Use fewer sheets", "fewest_sheets")
        self.objective.addItem("Balanced yield and sheet count", "balanced")
        self.repeat_mode = QComboBox()
        self.repeat_mode.addItem("Maximum Efficiency", "maximum_efficiency")
        self.repeat_mode.addItem("Balanced Repeats", "balanced_repeats")
        self.repeat_mode.addItem("Prefer Repeats", "prefer_repeats")
        self.repeat_preference = QSpinBox()
        self.repeat_preference.setRange(0, 100)
        self.repeat_preference.setValue(50)
        self.repeat_preference.setSuffix(" %")
        self.candidate_history = QComboBox()
        self.candidate_history.addItem("No candidate history")
        self.candidate_history.currentIndexChanged.connect(
            lambda index: self.history_selected.emit(index) if index >= 0 else None
        )
        self.progress_metrics = QLabel("Optimizer idle • 0 candidates • best utilization — • scrap — • sheets — • elapsed 0.0s")
        self.progress_metrics.setWordWrap(True)
        controls_layout.addWidget(QLabel("Clearance policy"))
        controls_layout.addWidget(self.clearance_mode)
        controls_layout.addWidget(QLabel("Minimum part clearance"))
        controls_layout.addWidget(self.spacing)
        controls_layout.addWidget(QLabel("Geometric tolerance"))
        controls_layout.addWidget(self.geometry_tolerance)
        controls_layout.addWidget(QLabel("Sheet edge margin"))
        controls_layout.addWidget(self.edge_margin)
        controls_layout.addWidget(QLabel("Default discrete angle step (0.1° minimum)"))
        controls_layout.addWidget(self.rotation_step)
        controls_layout.addWidget(QLabel("Rotation candidates per part"))
        controls_layout.addWidget(self.max_rotation_candidates)
        controls_layout.addWidget(self.continuous_rotation)
        controls_layout.addWidget(QLabel("Angle refinement accuracy and time budget"))
        controls_layout.addWidget(self.rotation_refinement_tolerance)
        controls_layout.addWidget(self.rotation_refinement_budget)
        controls_layout.addWidget(self.parts_in_parts)
        controls_layout.addWidget(self.common_line_enabled)
        controls_layout.addWidget(QLabel("Common-line edge tolerance"))
        controls_layout.addWidget(self.common_line_tolerance)
        controls_layout.addWidget(self.common_line_optimization)
        controls_layout.addWidget(self.common_line_objective)
        controls_layout.addWidget(self.common_line_weight_label)
        controls_layout.addWidget(self.common_line_weight)
        controls_layout.addWidget(QLabel("Candidate search"))
        controls_layout.addWidget(self.candidate_strategy)
        controls_layout.addWidget(QLabel("Optimization time limit"))
        controls_layout.addWidget(self.optimization_time)
        controls_layout.addWidget(QLabel("Target utilization"))
        controls_layout.addWidget(self.target_utilization)
        controls_layout.addWidget(QLabel("Random seed"))
        controls_layout.addWidget(self.random_seed)
        controls_layout.addWidget(QLabel("Ranking objective"))
        controls_layout.addWidget(self.objective)
        controls_layout.addWidget(QLabel("Repeated layout strategy"))
        controls_layout.addWidget(self.repeat_mode)
        controls_layout.addWidget(QLabel("Repeat preference (yield ↔ reuse)"))
        controls_layout.addWidget(self.repeat_preference)
        note = QLabel("Common-line analysis reports compatible coincident outer edges. Optional active placement search compares conventional and shared-edge layouts, then independently validates the selected result. Shared cuts require geometric contact (zero spacing); clearance is not kerf or toolpath compensation. Distance and pierce savings are estimates only. Verify process, lead-in and machine rules in CAM; no machine toolpaths are generated.")
        note.setWordWrap(True)
        note.setObjectName("muted")
        controls_layout.addSpacing(12)
        controls_layout.addWidget(note)
        controls_layout.addStretch()
        controls_scroll = QScrollArea()
        controls_scroll.setWidgetResizable(True)
        controls_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        controls_scroll.setFixedWidth(275)
        controls_scroll.setWidget(controls)
        body.addWidget(controls_scroll)
        self.canvas = NestCanvas()
        body.addWidget(self.canvas, 1)
        root.addLayout(body, 1)
        root.addWidget(QLabel("Best candidate history"))
        root.addWidget(self.candidate_history)
        root.addWidget(self.progress_metrics)
        self.set_progressive_state("idle")

    def config(self) -> SolverConfig:
        return SolverConfig(
            spacing=0.0 if self.clearance_mode.currentData() == "zero_gap" else self.spacing.value(),
            edge_margin=self.edge_margin.value(),
            geometry_tolerance=self.geometry_tolerance.value(),
            common_line_enabled=self.common_line_enabled.isChecked(),
            common_line_tolerance=self.common_line_tolerance.value(),
            common_line_optimization=self.common_line_optimization.isChecked(),
            common_line_objective=str(self.common_line_objective.currentData()),
            common_line_weight=self.common_line_weight.value() / 100.0,
            rotation_step=self.rotation_step.value(),
            max_rotation_candidates=self.max_rotation_candidates.value(),
            continuous_rotation=self.continuous_rotation.isChecked(),
            rotation_refinement_tolerance_deg=self.rotation_refinement_tolerance.value(),
            rotation_refinement_time_budget_seconds=self.rotation_refinement_budget.value(),
            random_seed=self.random_seed.value(),
            parts_in_parts=self.parts_in_parts.isChecked(),
            candidate_strategy=str(self.candidate_strategy.currentData()),
        )

    def repeated_options(self, max_iterations: int = 4, time_limit: float | None = None) -> RepeatedSearchOptions:
        return RepeatedSearchOptions(
            mode=str(self.repeat_mode.currentData()),
            repeat_preference=float(self.repeat_preference.value()),
            max_iterations=max_iterations,
            time_limit_seconds=time_limit,
            random_seed=self.random_seed.value(),
        )

    def production_job(self) -> ProductionJob:
        rates = {}
        for entry in self.job_exchange_rates.text().split(";"):
            if not entry.strip():
                continue
            try:
                code, value = entry.split("=", 1)
                rates[code.strip().upper()] = float(value.strip())
            except (ValueError, TypeError) as exc:
                raise ValueError("Exchange rates must look like USD=1; EUR=1.08") from exc
        return ProductionJob(
            material=self.job_material.text(),
            thickness=self.job_thickness.value(),
            currency=self.job_currency.currentText(),
            exchange_rates=rates,
            purchasing_overhead_percent=self.job_overhead.value(),
        )

    def _update_clearance_controls(self) -> None:
        self.spacing.setEnabled(self.clearance_mode.currentData() == "minimum_clearance")

    def set_running(self, running: bool) -> None:
        self.run_button.setEnabled(not running)
        self.cancel_button.setEnabled(running)

    def set_progressive_state(self, state: str) -> None:
        running = state in {"running", "paused", "stopping"}
        self.progressive_start_button.setEnabled(not running)
        self.progressive_pause_button.setEnabled(state == "running")
        self.progressive_resume_button.setEnabled(state == "paused")
        self.progressive_stop_button.setEnabled(running)

    def update_progressive_metrics(
        self, candidate_count: int, history_count: int, elapsed: float,
        utilization: float, sheet_count: int, state: str,
    ) -> None:
        scrap = max(0.0, 1.0 - utilization) * 100.0
        best = f"{utilization:.1%}" if history_count else "—"
        scrap_text = f"{scrap:.1f}%" if history_count else "—"
        sheets = str(sheet_count) if history_count else "—"
        self.progress_metrics.setText(
            f"Optimizer {state} • {candidate_count} valid candidates • {history_count} retained • "
            f"best utilization {best} • scrap {scrap_text} • sheets {sheets} • elapsed {elapsed:.1f}s"
        )

    def set_candidate_history(self, history: list[NestResult]) -> None:
        self.candidate_history.blockSignals(True)
        self.candidate_history.clear()
        if not history:
            self.candidate_history.addItem("No candidate history")
        else:
            for index, candidate in enumerate(history):
                self.candidate_history.addItem(
                    f"#{index + 1} • {candidate.utilization:.1%} • {len(candidate.layouts)} sheet(s) • {candidate.placed_count} placed",
                    index,
                )
            self.candidate_history.setCurrentIndex(0)
        self.candidate_history.blockSignals(False)

    def set_result(self, result: NestResult | None) -> None:
        self.canvas.set_result(result)
        if result is None:
            self.status.setText("Ready. Add parts and sheets, then run the solver.")
        else:
            message = f"Placed {result.placed_count} copies on {len(result.layouts)} sheet(s) • utilization {result.utilization:.1%} • {len(result.unplaced)} unplaced • {result.elapsed_seconds:.2f}s"
            repeat = result.parameters.get("repeat_analysis", {})
            if repeat:
                counts = ", ".join(str(group["repeat_count"]) for group in repeat.get("groups", [])) or "none"
                message += (
                    f" • {repeat.get('distinct_layout_count', 0)} distinct layout(s)"
                    f" • repeat counts {counts}"
                    f" • estimated setup reductions {repeat.get('estimated_setup_reductions', 0)}"
                )
            self.status.setText(message)


class ExportPage(QWidget):
    layout_export_requested = Signal(str)
    parts_dxf_requested = Signal(bool)
    single_part_dxf_requested = Signal(str, bool)
    dwg_export_requested = Signal()
    omax_export_requested = Signal()
    omax_validate_requested = Signal()
    csv_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        root = QVBoxLayout(content)
        scroll.setWidget(content)
        outer.addWidget(scroll)
        title = QLabel("Export")
        title.setObjectName("pageTitle")
        root.addWidget(title)
        description = QLabel("Export the active nest as CAD geometry or a scaled vector/raster layout. All source coordinates are millimetres; curves are emitted using the geometry's existing polygonal tessellation.")
        description.setWordWrap(True)
        description.setObjectName("muted")
        root.addWidget(description)
        group = QGroupBox("CAD export settings")
        group_layout = QGridLayout(group)
        self.single_layer = QCheckBox("Put all parts on a single PARTS layer")
        self.output_sheets = QCheckBox("Include output sheet borders")
        self.output_sheets.setChecked(True)
        self.include_ids = QCheckBox("Include part IDs")
        self.include_ids.setChecked(True)
        self.include_names = QCheckBox("Include part names")
        self.dxf_version = QComboBox()
        for value in ("R12", "R2000", "R2007", "R2010", "R2013", "R2018"):
            self.dxf_version.addItem(value, value)
        self.dxf_version.setCurrentText("R2013")
        self.dwg_version = QComboBox()
        for label, target in ODA_OUTPUT_VERSIONS.items():
            self.dwg_version.addItem(label, target)
        self.dwg_version.setCurrentText("R2018")
        self.drawing_units = QComboBox()
        for value in ("Millimeters", "Centimeters", "Meters", "Inches", "Feet", "Unitless"):
            self.drawing_units.addItem(value, value)
        self.page_size = QComboBox()
        self.page_size.addItems(["A4", "A3", "A2"])
        self.page_size.setCurrentText("A3")
        self.orientation = QComboBox()
        self.orientation.addItems(["Portrait", "Landscape"])
        self.orientation.setCurrentText("Landscape")
        self.print_scale = QDoubleSpinBox()
        self.print_scale.setRange(0, 1000)
        self.print_scale.setDecimals(3)
        self.print_scale.setSpecialValueText("Fit to page")
        self.print_scale.setValue(0)
        self.raster_dpi = QSpinBox()
        self.raster_dpi.setRange(36, 1200)
        self.raster_dpi.setValue(300)
        self.raster_dpi.setSuffix(" DPI")
        self.sheet_selector = QComboBox()
        self.sheet_selector.addItem("All nested sheets", None)
        self.sheet_selector.currentIndexChanged.connect(self._refresh_preview)
        controls = [
            ("DXF version", self.dxf_version), ("Drawing units", self.drawing_units),
            ("ODA DWG/DXF target version", self.dwg_version),
            ("PDF page", self.page_size), ("Orientation", self.orientation),
            ("PDF print scale (0 = fit; 0.1 = 1:10)", self.print_scale),
            ("Raster resolution", self.raster_dpi), ("Export sheet(s)", self.sheet_selector),
        ]
        for row, (label, widget) in enumerate(controls):
            group_layout.addWidget(QLabel(label), row // 2, (row % 2) * 2)
            group_layout.addWidget(widget, row // 2, (row % 2) * 2 + 1)
        option_row = len(controls) // 2 + 1
        group_layout.addWidget(self.single_layer, option_row, 0, 1, 2)
        group_layout.addWidget(self.output_sheets, option_row, 2, 1, 2)
        group_layout.addWidget(self.include_ids, option_row + 1, 0, 1, 2)
        group_layout.addWidget(self.include_names, option_row + 1, 2, 1, 2)
        root.addWidget(group)
        buttons = QHBoxLayout()
        self.layout_button = _button("Export DXF", "primary")
        self.svg_button = _button("Export SVG")
        self.pdf_button = _button("Export layout PDF")
        self.png_button = _button("Export PNG")
        self.jpeg_button = _button("Export JPEG")
        self.dwg_button = _button("Export DWG via ODA")
        for button, format_name in ((self.layout_button, "DXF"), (self.svg_button, "SVG"),
                                    (self.pdf_button, "PDF"), (self.png_button, "PNG"),
                                    (self.jpeg_button, "JPEG")):
            button.clicked.connect(lambda _checked=False, value=format_name: self.layout_export_requested.emit(value))
            buttons.addWidget(button)
        self.dwg_button.clicked.connect(self.dwg_export_requested.emit)
        buttons.addWidget(self.dwg_button)
        root.addLayout(buttons)
        self.dwg_status = QLabel()
        self.dwg_status.setWordWrap(True)
        self.dwg_status.setObjectName("muted")
        root.addWidget(self.dwg_status)
        self.adapter = OdaFileConverterAdapter()
        self.dwg_refresh_button = _button("Recheck ODA converter")
        self.dwg_refresh_button.clicked.connect(self.refresh_oda_status)
        root.addWidget(self.dwg_refresh_button)
        self.dwg_button.setEnabled(self.adapter.available)
        self.refresh_oda_status()
        preview_group = QGroupBox("Vector layout preview")
        preview_layout = QVBoxLayout(preview_group)
        self.preview = PickingMapView()
        self.preview.setMinimumSize(560, 330)
        preview_layout.addWidget(self.preview)
        root.addWidget(preview_group, 1)
        part_group = QGroupBox("Individual parts")
        part_layout = QVBoxLayout(part_group)
        self.part_selector = QComboBox()
        part_layout.addWidget(self.part_selector)
        self.part_button = _button("Export all repaired parts to one DXF")
        self.part_button.clicked.connect(lambda: self.parts_dxf_requested.emit(self.single_layer.isChecked()))
        part_layout.addWidget(self.part_button)
        self.single_part_button = _button("Export selected repaired part DXF")
        self.single_part_button.clicked.connect(
            lambda: self.single_part_dxf_requested.emit(str(self.part_selector.currentData()), self.single_layer.isChecked())
        )
        part_layout.addWidget(self.single_part_button)
        root.addWidget(part_group)
        omax_group = QGroupBox("OMAX / CAM exchange — operator-reviewed DXF")
        omax_layout = QVBoxLayout(omax_group)
        omax_controls = QGridLayout()
        self.omax_profile = QComboBox()
        self.omax_profile.addItems(["OMAX IntelliMAX (generic DXF)", "Generic R12 ASCII DXF"])
        self.omax_units = QComboBox()
        self.omax_units.addItems(["Millimeters", "Inches", "Centimeters", "Meters", "Feet", "Unitless"])
        self.omax_tolerance = QDoubleSpinBox()
        self.omax_tolerance.setRange(0.001, 10.0)
        self.omax_tolerance.setDecimals(3)
        self.omax_tolerance.setValue(0.01)
        self.omax_sheet_outline = QCheckBox("Include sheet outline on SHEET_OUTLINE layer")
        self.omax_sheet_outline.setChecked(False)
        omax_controls.addWidget(QLabel("Machine profile"), 0, 0)
        omax_controls.addWidget(self.omax_profile, 0, 1)
        omax_controls.addWidget(QLabel("Drawing units"), 0, 2)
        omax_controls.addWidget(self.omax_units, 0, 3)
        omax_controls.addWidget(QLabel("Validation tolerance (mm)"), 1, 0)
        omax_controls.addWidget(self.omax_tolerance, 1, 1)
        omax_controls.addWidget(self.omax_sheet_outline, 1, 2, 1, 2)
        omax_layout.addLayout(omax_controls)
        omax_layout.addWidget(QLabel("Optional explicit layer/color overrides. No OMAX cut-quality meanings are inferred."))
        self.omax_layers = QTableWidget(0, 3)
        self.omax_layers.setHorizontalHeaderLabels(["Source layer", "DXF output layer", "ACI override (blank=keep)"])
        self.omax_layers.horizontalHeader().setStretchLastSection(True)
        self.omax_layers.setMaximumHeight(145)
        omax_layout.addWidget(self.omax_layers)
        omax_actions = QHBoxLayout()
        self.omax_validate_button = _button("Validate CAM geometry")
        self.omax_export_button = _button("Export OMAX R12 ASCII DXF", "primary")
        self.omax_validate_button.clicked.connect(self.omax_validate_requested.emit)
        self.omax_export_button.clicked.connect(self.omax_export_requested.emit)
        omax_actions.addWidget(self.omax_validate_button)
        omax_actions.addWidget(self.omax_export_button)
        omax_layout.addLayout(omax_actions)
        self.omax_validation = QLabel("No layout to validate yet. Export creates drawing geometry only, never a toolpath.")
        self.omax_validation.setWordWrap(True)
        self.omax_validation.setObjectName("muted")
        omax_layout.addWidget(self.omax_validation)
        self.omax_adapter = OmaxLayoutAdapter()
        self.omax_install_status = QLabel(self.omax_adapter.status())
        self.omax_install_status.setWordWrap(True)
        self.omax_install_status.setObjectName("muted")
        omax_layout.addWidget(self.omax_install_status)
        self.omax_instructions = QLabel(self.omax_adapter.import_instructions())
        self.omax_instructions.setWordWrap(True)
        self.omax_instructions.setObjectName("muted")
        omax_layout.addWidget(self.omax_instructions)
        root.addWidget(omax_group)
        report_group = QGroupBox("Analytics")
        report_layout = QVBoxLayout(report_group)
        self.csv_button = _button("Export quote metrics CSV")
        self.csv_button.clicked.connect(self.csv_requested.emit)
        report_layout.addWidget(self.csv_button)
        root.addWidget(report_group)
        self.status = QLabel("No nesting result available yet.")
        self.status.setObjectName("muted")
        root.addWidget(self.status)
        root.addStretch()
        self.set_result(None)

    def settings(self) -> CadExportSettings:
        return CadExportSettings(
            dxf_version=self.dxf_version.currentData(), drawing_units=self.drawing_units.currentData(),
            single_layer=self.single_layer.isChecked(), include_sheet_boundaries=self.output_sheets.isChecked(),
            include_part_ids=self.include_ids.isChecked(), include_part_names=self.include_names.isChecked(),
            page_size=self.page_size.currentText(), orientation=self.orientation.currentText(),
            print_scale=self.print_scale.value(), raster_dpi=self.raster_dpi.value(),
            selected_sheet_index=self.sheet_selector.currentData(),
        )

    def omax_settings(self) -> OmaxExportSettings:
        mappings = []
        for row in range(self.omax_layers.rowCount()):
            source, target, color_item = (self.omax_layers.item(row, column) for column in range(3))
            if not source or not target or not source.text().strip() or not target.text().strip():
                continue
            color = int(color_item.text()) if color_item and color_item.text().strip() else None
            mappings.append(OmaxLayerMap(source.text().strip(), target.text().strip(), color))
        return OmaxExportSettings(
            profile=self.omax_profile.currentText(), drawing_units=self.omax_units.currentText(),
            include_sheet_outline=self.omax_sheet_outline.isChecked(), tolerance=self.omax_tolerance.value(),
            layer_mappings=mappings,
        )

    def apply_omax_settings(self, values: dict[str, Any] | None):
        if not values:
            return
        try:
            settings = OmaxExportSettings(**values)
        except (TypeError, ValueError):
            return
        self.omax_profile.setCurrentText(settings.profile)
        self.omax_units.setCurrentText(settings.drawing_units)
        self.omax_sheet_outline.setChecked(settings.include_sheet_outline)
        self.omax_tolerance.setValue(settings.tolerance)
        self.omax_layers.setRowCount(0)
        for mapping in settings.layer_mappings:
            row = self.omax_layers.rowCount()
            self.omax_layers.insertRow(row)
            for column, value in enumerate((mapping.source_layer, mapping.output_layer,
                                            "" if mapping.aci_color is None else str(mapping.aci_color))):
                self.omax_layers.setItem(row, column, QTableWidgetItem(value))

    def apply_settings(self, values: dict[str, Any] | None):
        if not values:
            return
        try:
            settings = CadExportSettings(**values)
        except (TypeError, ValueError):
            return
        for combo, value in ((self.dxf_version, settings.dxf_version),
                             (self.drawing_units, settings.drawing_units),
                             (self.page_size, settings.page_size), (self.orientation, settings.orientation)):
            index = combo.findData(value) if combo.itemData(0) is not None else combo.findText(value)
            if index >= 0:
                combo.setCurrentIndex(index)
        self.single_layer.setChecked(settings.single_layer)
        self.output_sheets.setChecked(settings.include_sheet_boundaries)
        self.include_ids.setChecked(settings.include_part_ids)
        self.include_names.setChecked(settings.include_part_names)
        self.print_scale.setValue(settings.print_scale)
        self.raster_dpi.setValue(settings.raster_dpi)
        index = self.sheet_selector.findData(settings.selected_sheet_index)
        if index >= 0:
            self.sheet_selector.setCurrentIndex(index)

    def set_result(self, result: NestResult | None, parts: list[Part] | None = None) -> None:
        self._result, self._parts = result, list(parts or [])
        enabled = result is not None
        self.layout_button.setEnabled(enabled)
        for button in (self.svg_button, self.pdf_button, self.png_button, self.jpeg_button):
            button.setEnabled(enabled)
        self.dwg_button.setEnabled(enabled and self.adapter.available)
        self.omax_export_button.setEnabled(enabled)
        self.omax_validate_button.setEnabled(enabled)
        self.status.setText("Nested layout ready for export." if enabled else "No nesting result available yet.")
        self.sheet_selector.blockSignals(True)
        previous = self.sheet_selector.currentData()
        self.sheet_selector.clear()
        self.sheet_selector.addItem("All nested sheets", None)
        for layout in result.layouts if result else []:
            self.sheet_selector.addItem(f"Sheet {layout.index + 1} • {layout.name}", layout.index)
        selected = self.sheet_selector.findData(previous)
        self.sheet_selector.setCurrentIndex(selected if selected >= 0 else 0)
        self.sheet_selector.blockSignals(False)
        self._refresh_preview()

    def refresh_oda_status(self) -> None:
        self.adapter = OdaFileConverterAdapter()
        self.dwg_button.setEnabled(self.adapter.available)
        self.dwg_status.setText(self.adapter.status)

    def oda_output_version(self) -> str:
        return str(self.dwg_version.currentData())

    def _refresh_preview(self, *_):
        index = self.sheet_selector.currentData()
        layout = next((item for item in (self._result.layouts if self._result else [])
                       if index is None or item.index == index), None)
        if layout is None:
            self.preview.set_sheet(None, self._parts)
            return
        self.preview.set_sheet({
            "outer": layout.outer, "exclusions": layout.exclusions,
            "placements": [p for p in self._result.placements if p.sheet_index == layout.index],
        }, self._parts)

    def set_parts_available(self, parts: list[Part] | bool) -> None:
        part_list = parts if isinstance(parts, list) else []
        self.part_selector.clear()
        for part in part_list:
            self.part_selector.addItem(f"{part.name} • {part.id}", part.id)
        enabled = bool(part_list) if isinstance(parts, list) else bool(parts)
        self.part_button.setEnabled(enabled)
        self.single_part_button.setEnabled(enabled)
        self.csv_button.setEnabled(enabled)
        existing = {self.omax_layers.item(row, 0).text() for row in range(self.omax_layers.rowCount())
                    if self.omax_layers.item(row, 0)}
        for part in part_list:
            for layer in [part.layer, *part.hole_layers]:
                if layer in existing:
                    continue
                row = self.omax_layers.rowCount()
                self.omax_layers.insertRow(row)
                for column, value in enumerate((layer, layer, "")):
                    self.omax_layers.setItem(row, column, QTableWidgetItem(value))
                existing.add(layer)


class ReportsPage(QWidget):
    csv_requested = Signal()
    pdf_requested = Signal()
    print_preview_requested = Signal()
    settings_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        root = QVBoxLayout(content)
        scroll.setWidget(content)
        outer.addWidget(scroll)
        header = QHBoxLayout()
        title = QLabel("Reports")
        title.setObjectName("pageTitle")
        header.addWidget(title)
        header.addStretch()
        button = _button("Export quote CSV")
        button.clicked.connect(self.csv_requested.emit)
        header.addWidget(button)
        root.addLayout(header)
        description = QLabel("Production packets use the active project and nesting result. Process values are estimates unless an operator explicitly records actual production data.")
        description.setObjectName("muted")
        description.setWordWrap(True)
        root.addWidget(description)
        controls = QGroupBox("Production report settings")
        grid = QGridLayout(controls)
        self.mode = QComboBox()
        self.mode.addItem("Pre-Cut Plan", "pre_cut")
        self.mode.addItem("Post-Cut Record", "post_cut")
        self.customer = QLineEdit()
        self.job_number = QLineEdit()
        self.production_order = QLineEdit()
        self.operator = QLineEdit()
        for key, label, widget, row, col in (
            ("mode", "Report mode", self.mode, 0, 0),
            ("customer", "Customer", self.customer, 0, 2),
            ("job", "Job number", self.job_number, 1, 0),
            ("order", "Production order", self.production_order, 1, 2),
            ("operator", "Operator", self.operator, 2, 0),
        ):
            grid.addWidget(QLabel(label), row, col)
            grid.addWidget(widget, row, col + 1)
        self.instructions = QPlainTextEdit()
        self.instructions.setPlaceholderText("Operator instructions for the pre-cut packet")
        self.instructions.setMaximumHeight(72)
        self.production_notes = QPlainTextEdit()
        self.production_notes.setPlaceholderText("Operator-entered production notes")
        self.production_notes.setMaximumHeight(72)
        grid.addWidget(QLabel("Pre-cut instructions"), 2, 2)
        grid.addWidget(self.instructions, 2, 3)
        grid.addWidget(QLabel("Production notes"), 3, 0)
        grid.addWidget(self.production_notes, 3, 1, 1, 3)
        self.status = QComboBox()
        self.status.addItems(COMPLETION_STATES)
        self.actual_recorded = QCheckBox("Operator has entered actual production data")
        grid.addWidget(QLabel("Completion status"), 4, 0)
        grid.addWidget(self.status, 4, 1)
        grid.addWidget(self.actual_recorded, 4, 2, 1, 2)
        self.actual_material = QLineEdit()
        self.actual_scrap = QLineEdit()
        self.actual_remnant = QLineEdit()
        area_validator = QDoubleValidator(0.0, 1e15, 2, self)
        for field in (self.actual_material, self.actual_scrap, self.actual_remnant):
            field.setValidator(area_validator)
            field.setPlaceholderText("Leave blank if unrecorded (mm²)")
        for col, label, field in ((0, "Actual material consumed", self.actual_material),
                                  (2, "Actual scrap area", self.actual_scrap),
                                  (0, "Usable remnant area", self.actual_remnant)):
            row = 5 if label != "Usable remnant area" else 6
            grid.addWidget(QLabel(label), row, col)
            grid.addWidget(field, row, col + 1)
        self.page_size = QComboBox()
        self.page_size.addItems(["A4", "A3"])
        self.orientation = QComboBox()
        self.orientation.addItems(["Portrait", "Landscape"])
        grid.addWidget(QLabel("Paper"), 6, 2)
        paper_row = QHBoxLayout()
        paper_row.addWidget(self.page_size)
        paper_row.addWidget(self.orientation)
        grid.addLayout(paper_row, 6, 3)
        self.all_sheets = QCheckBox("Include all sheets")
        self.all_sheets.setChecked(True)
        self.sheet_list = QListWidget()
        self.sheet_list.setMaximumHeight(90)
        grid.addWidget(self.all_sheets, 7, 0, 1, 2)
        grid.addWidget(self.sheet_list, 7, 2, 2, 2)
        root.addWidget(controls)
        self.actual_table = QTableWidget(0, 3)
        self.actual_table.setMaximumHeight(150)
        self.actual_table.setHorizontalHeaderLabels(["Part ID", "Part", "Actual produced quantity"])
        self.actual_table.horizontalHeader().setStretchLastSection(True)
        self.actual_table.setAlternatingRowColors(True)
        root.addWidget(self.actual_table)
        actions = QHBoxLayout()
        self.preview_button = _button("Print preview")
        self.pdf_button = _button("Export production PDF", "primary")
        self.preview_button.clicked.connect(self.print_preview_requested.emit)
        self.pdf_button.clicked.connect(self.pdf_requested.emit)
        actions.addWidget(self.preview_button)
        actions.addWidget(self.pdf_button)
        actions.addStretch()
        root.addLayout(actions)
        self.report_status = QLabel("Add parts and run nesting to prepare production maps.")
        self.report_status.setObjectName("muted")
        root.addWidget(self.report_status)
        self.map_selector = QComboBox()
        self.map_selector.currentIndexChanged.connect(self._update_map)
        root.addWidget(self.map_selector)
        self.map_view = PickingMapView()
        root.addWidget(self.map_view, 1)
        self.cards = QLabel()
        self.cards.setWordWrap(True)
        root.addWidget(self.cards)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Part", "Quantity", "Area", "Cut length", "Pierces", "Placed"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(0, self.table.horizontalHeader().ResizeMode.Stretch)
        root.addWidget(self.table)
        root.addWidget(QLabel("Repeated cutting layouts"))
        self.repeat_table = QTableWidget(0, 5)
        self.repeat_table.setHorizontalHeaderLabels(
            ["Layout fingerprint", "Stock", "Repeat count", "Parts per sheet", "Sheet indices"]
        )
        self.repeat_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.repeat_table.setAlternatingRowColors(True)
        self.repeat_table.horizontalHeader().setStretchLastSection(True)
        root.addWidget(self.repeat_table)
        self._parts: list[Part] = []
        self._sheets: list[Sheet] = []
        self._result: NestResult | None = None
        self._job = ProductionJob()
        self._costing: CostingSettings | None = None
        self._project_name = "Untitled project"
        for widget in (self.mode, self.customer, self.job_number, self.production_order,
                       self.operator, self.instructions, self.production_notes, self.status,
                       self.actual_recorded, self.page_size, self.orientation, self.all_sheets):
            signal = getattr(widget, "textChanged", None) or getattr(widget, "valueChanged", None) or getattr(widget, "currentIndexChanged", None) or getattr(widget, "toggled", None)
            if signal is not None:
                signal.connect(lambda *_: self.settings_changed.emit())
        for field in (self.actual_material, self.actual_scrap, self.actual_remnant):
            field.textChanged.connect(lambda *_: self.settings_changed.emit())
        self.sheet_list.itemChanged.connect(lambda *_: self.settings_changed.emit())
        self.actual_table.itemChanged.connect(lambda *_: self.settings_changed.emit())
        self.actual_recorded.toggled.connect(self._set_actual_fields_enabled)
        self._set_actual_fields_enabled(self.actual_recorded.isChecked())

    def _set_actual_fields_enabled(self, enabled: bool):
        for widget in (self.actual_material, self.actual_scrap, self.actual_remnant, self.actual_table):
            widget.setEnabled(enabled)

    def refresh(self, parts: list[Part], result: NestResult | None, sheets: list[Sheet] | None = None,
                job: ProductionJob | None = None, costing: CostingSettings | None = None,
                project_name: str = "Untitled project") -> None:
        self._parts, self._result = list(parts), result
        self._sheets = list(sheets or [])
        self._job = job or ProductionJob()
        self._costing = costing
        self._project_name = project_name
        part_ids = [p.id for p in parts]
        old_ids = [self.actual_table.item(i, 0).text() if self.actual_table.item(i, 0) else ""
                   for i in range(self.actual_table.rowCount())]
        if old_ids != part_ids:
            previous = {self.actual_table.item(i, 0).text(): self.actual_table.item(i, 2).text()
                        for i in range(self.actual_table.rowCount()) if self.actual_table.item(i, 0)}
            self.actual_table.blockSignals(True)
            self.actual_table.setRowCount(len(parts))
            for row, part in enumerate(parts):
                for col, value in enumerate((part.id, part.name, previous.get(part.id, ""))):
                    item = QTableWidgetItem(value)
                    if col < 2:
                        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    self.actual_table.setItem(row, col, item)
            self.actual_table.blockSignals(False)
        layouts = self._result.layouts if self._result else []
        sheet_choices = [(layout.index, f"Sheet {layout.index + 1} • {layout.name} • {layout.material} {layout.thickness:g} mm • {layout.sheet_id}")
                         for layout in layouts]
        current_choices = [(item.data(Qt.ItemDataRole.UserRole), item.text()) for item in self._sheet_items()]
        if current_choices != sheet_choices:
            previous_checks = {item.data(Qt.ItemDataRole.UserRole): item.checkState()
                               for item in self._sheet_items()}
            self.sheet_list.blockSignals(True)
            self.sheet_list.clear()
            for index, label in sheet_choices:
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, index)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(previous_checks.get(index, Qt.CheckState.Checked))
                self.sheet_list.addItem(item)
            self.sheet_list.blockSignals(False)
        self._refresh_map_selector()
        self.preview_button.setEnabled(result is not None and bool(parts))
        self.pdf_button.setEnabled(result is not None and bool(parts))
        summary = result_summary(parts, result)
        self.cards.setText(
            f"Part area: {float(summary['part_area']):.2f}  |  Estimated cutting distance: {float(summary['cut_length']):.2f}  |  Estimated pierces: {summary['pierces']}  |  "
            f"Placed copies: {summary['placed_count']}  |  Unplaced: {summary['unplaced_count']}  |  Sheets used: {summary['sheet_count']}  |  Utilization: {float(summary['utilization']):.1%}"
        )
        if summary.get("stock_quantities"):
            cost = summary.get("stock_cost")
            cost_text = "Not fully priced" if cost is None else f"{float(cost):.2f} {summary.get('stock_currency', '')}"
            self.cards.setText(
                self.cards.text()
                + f"\nRecommended stock cost: {cost_text}  |  Additional purchase costs: "
                + ("—" if summary.get("stock_additional_cost") is None else f"{float(summary['stock_additional_cost']):.2f} {summary.get('stock_currency', '')}")
                + f"  |  Purchasing overhead: {float(summary.get('stock_purchasing_overhead') or 0):.2f} {summary.get('stock_currency', '')}"
            )
        if result and result.parameters.get("common_line_analysis", {}).get("enabled"):
            self.cards.setText(
                self.cards.text()
                + f"\nCommon shared length: {float(summary['common_line_length']):.2f} mm  |  Estimated distance savings: {float(summary['estimated_cut_length_savings']):.2f} mm  |  Estimated pierce savings: {summary['estimated_pierce_savings']}"
            )
        optimization = summary.get("common_line_optimization", {})
        if optimization.get("enabled"):
            self.cards.setText(
                self.cards.text()
                + f"\nCommon-line placement objective: {optimization['objective']}  |  Selected: {optimization['selected_layout']}"
                + f"  |  Candidate shared distance: {float(optimization['optimized_candidate_shared_length']):.2f} mm"
                + f"  |  Increment over conventional: {float(optimization['estimated_distance_savings']):.2f} mm (estimate)"
            )
        repeat = result.parameters.get("repeat_analysis", {}) if result else {}
        if repeat:
            self.cards.setText(
                self.cards.text()
                + f"\nDistinct cutting layouts: {repeat.get('distinct_layout_count', 0)}"
                + f"  |  Estimated setup reductions: {repeat.get('estimated_setup_reductions', 0)}"
                + f"  |  Estimated setup reduction: {float(repeat.get('estimated_setup_reduction_percent', 0.0)):.1f}%"
            )
        placed: dict[str, int] = {}
        if result:
            for placement in result.placements:
                placed[placement.part_id] = placed.get(placement.part_id, 0) + 1
        self.table.setRowCount(len(parts))
        for row, part in enumerate(parts):
            metrics = part.metrics()
            values = [part.name, str(part.quantity), f"{float(metrics['area']):.2f}", f"{float(metrics['cut_length']):.2f}", str(metrics['pierces']), str(placed.get(part.id, 0))]
            for column, value in enumerate(values):
                self.table.setItem(row, column, QTableWidgetItem(value))
        groups = repeat.get("groups", [])
        self.repeat_table.setRowCount(len(groups))
        for row, group in enumerate(groups):
            names = group.get("part_names", {})
            part_counts = ", ".join(
                f"{names.get(part_id, part_id)} ×{count}"
                for part_id, count in sorted(group.get("part_counts", {}).items())
            )
            values = [
                str(group.get("fingerprint", ""))[:12],
                f"{group.get('stock', '')} / {group.get('material', '')} {group.get('thickness', '')}",
                str(group.get("repeat_count", 0)),
                part_counts,
                ", ".join(str(index + 1) for index in group.get("sheet_indices", [])),
            ]
            for column, value in enumerate(values):
                self.repeat_table.setItem(row, column, QTableWidgetItem(value))

    def _sheet_items(self):
        return [self.sheet_list.item(i) for i in range(self.sheet_list.count())]

    def _refresh_map_selector(self):
        choices = [(layout.index, layout.name) for layout in (self._result.layouts if self._result else [])]
        current = self.map_selector.currentData()
        if [(self.map_selector.itemData(i), self.map_selector.itemText(i)) for i in range(self.map_selector.count())] != choices:
            self.map_selector.blockSignals(True)
            self.map_selector.clear()
            for index, name in choices:
                self.map_selector.addItem(f"Sheet {index + 1} • {name}", index)
            selected = self.map_selector.findData(current)
            if selected >= 0:
                self.map_selector.setCurrentIndex(selected)
            self.map_selector.blockSignals(False)
        self._update_map()

    def _update_map(self, *_):
        try:
            report = self.build_report()
            selected = self.map_selector.currentData()
            sheet = next((item for item in report["sheets"] if item["index"] == selected), None)
            self.map_view.set_sheet(sheet, self._parts)
            self.report_status.setText(
                f"{report['report_label']} • {len(report['sheets'])} sheet(s) • "
                f"{report['totals']['planned_part_copies']} planned part(s) • estimates clearly identified"
            )
        except (TypeError, ValueError, KeyError) as exc:
            self.map_view.set_sheet(None, self._parts)
            self.report_status.setText(f"Report preview unavailable: {exc}")

    def selected_sheet_indices(self) -> list[int] | None:
        if self.all_sheets.isChecked():
            return None
        selected_indices = {item.data(Qt.ItemDataRole.UserRole) for item in self._sheet_items()
                        if item.checkState() == Qt.CheckState.Checked}
        return [layout.index for layout in (self._result.layouts if self._result else [])
                if layout.index in selected_indices]

    def report_settings(self) -> ProductionReportSettings:
        actual_quantities = {}
        for row, part in enumerate(self._parts):
            item = self.actual_table.item(row, 2)
            if item and item.text().strip():
                try:
                    actual_quantities[part.id] = int(item.text())
                except ValueError as exc:
                    raise ValueError(f"Actual quantity for {part.name} must be a whole number") from exc
        selected = self.selected_sheet_indices()
        def optional_area(field):
            text = field.text().strip()
            if not text:
                return None
            try:
                value = float(text)
            except ValueError as exc:
                raise ValueError("Actual material and scrap measurements must be numeric") from exc
            if value < 0:
                raise ValueError("Actual material and scrap measurements must be non-negative")
            return value
        return ProductionReportSettings(
            customer=self.customer.text(), job_number=self.job_number.text(),
            production_order=self.production_order.text(), operator=self.operator.text(),
            mode=self.mode.currentData(), instructions=self.instructions.toPlainText(),
            production_notes=self.production_notes.toPlainText(),
            completion_status=self.status.currentText(),
            actual_data_recorded=self.actual_recorded.isChecked(), actual_quantities=actual_quantities,
            actual_material_consumed_mm2=optional_area(self.actual_material) if self.actual_recorded.isChecked() else None,
            actual_scrap_area_mm2=optional_area(self.actual_scrap) if self.actual_recorded.isChecked() else None,
            actual_remnant_area_mm2=optional_area(self.actual_remnant) if self.actual_recorded.isChecked() else None,
            page_size=self.page_size.currentText(), orientation=self.orientation.currentText(),
            include_all_sheets=self.all_sheets.isChecked(), selected_sheet_indices=selected or [],
        )

    def build_report(self):
        if self._result is None:
            raise ValueError("Run nesting before creating a production packet")
        selected = self.selected_sheet_indices()
        if selected == []:
            raise ValueError("Select at least one nested sheet for the report")
        return build_production_report(
            project_name=self._project_name, parts=self._parts, sheets=self._sheets,
            result=self._result, job=self._job, settings=self.report_settings(),
            costing_settings=self._costing, selected_sheet_indices=selected,
        )

    def apply_settings(self, values: dict[str, Any] | None):
        if not values:
            return
        try:
            settings = ProductionReportSettings(**values)
        except (TypeError, ValueError):
            return
        self.mode.setCurrentIndex(max(0, self.mode.findData(settings.mode)))
        self.customer.setText(settings.customer)
        self.job_number.setText(settings.job_number)
        self.production_order.setText(settings.production_order)
        self.operator.setText(settings.operator)
        self.instructions.setPlainText(settings.instructions)
        self.production_notes.setPlainText(settings.production_notes)
        self.status.setCurrentText(settings.completion_status)
        self.actual_recorded.setChecked(settings.actual_data_recorded)
        self.actual_material.setText("" if settings.actual_material_consumed_mm2 is None else str(settings.actual_material_consumed_mm2))
        self.actual_scrap.setText("" if settings.actual_scrap_area_mm2 is None else str(settings.actual_scrap_area_mm2))
        self.actual_remnant.setText("" if settings.actual_remnant_area_mm2 is None else str(settings.actual_remnant_area_mm2))
        self.page_size.setCurrentText(settings.page_size)
        self.orientation.setCurrentText(settings.orientation)
        self.all_sheets.setChecked(settings.include_all_sheets)
        for row, part in enumerate(self._parts):
            if part.id in settings.actual_quantities:
                self.actual_table.item(row, 2).setText(str(settings.actual_quantities[part.id]))
        selected_indices = set(settings.selected_sheet_indices)
        self.sheet_list.blockSignals(True)
        for item in self._sheet_items():
            checked = settings.include_all_sheets or item.data(Qt.ItemDataRole.UserRole) in selected_indices
            item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        self.sheet_list.blockSignals(False)
        self._update_map()


class CostingPage(QWidget):
    settings_changed = Signal()
    csv_requested = Signal()
    pdf_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        root = QVBoxLayout(self)
        header = QHBoxLayout()
        title = QLabel("Costing & Quotation")
        title.setObjectName("pageTitle")
        header.addWidget(title)
        header.addStretch()
        self.csv_button = _button("Export quotation CSV")
        self.pdf_button = _button("Export quotation PDF", "primary")
        self.csv_button.clicked.connect(self.csv_requested.emit)
        self.pdf_button.clicked.connect(self.pdf_requested.emit)
        header.addWidget(self.csv_button)
        header.addWidget(self.pdf_button)
        root.addLayout(header)
        description = QLabel(
            "Estimates use configurable rates and the selected nest. They are quotation assumptions, not actual machine or production costs. Geometry units are millimetres."
        )
        description.setObjectName("muted")
        description.setWordWrap(True)
        root.addWidget(description)

        settings_box = QGroupBox("Estimate assumptions")
        grid = QGridLayout(settings_box)
        self.inputs: dict[str, QDoubleSpinBox] = {}
        fields = [
            ("material_density_kg_m3", "Material density (kg/m³)", 7850, 0.001, 1_000_000, 1),
            ("cutting_speed_mm_min", "Cutting speed (mm/min)", 2000, 0.001, 10_000_000, 1),
            ("piercing_time_seconds", "Piercing time (sec/entry)", 1, 0, 100_000, 2),
            ("labour_rate_per_hour", "Labour rate per hour", 35, 0, 1_000_000, 2),
            ("machine_rate_per_hour", "Machine rate per hour", 80, 0, 1_000_000, 2),
            ("setup_minutes_per_layout", "Setup minutes per layout", 10, 0, 1_000_000, 2),
            ("setup_cost_per_layout", "Fixed setup cost per layout", 0, 0, 1_000_000, 2),
            ("consumable_cost_per_pierce", "Consumable cost per pierce", 0.25, 0, 1_000_000, 4),
            ("consumable_cost_per_metre", "Consumables per cutting metre", 0, 0, 1_000_000, 4),
            ("markup_percent", "Markup (%)", 0, 0, 10000, 2),
            ("profit_margin_percent", "Profit margin (%)", 0, 0, 99.99, 2),
            ("tax_percent", "Tax (%)", 0, 0, 1000, 2),
            ("baseline_scrap_percent", "Baseline scrap (%)", 20, 0, 99.99, 2),
            ("daily_job_volume", "Jobs per day (savings projection)", 0, 0, 1_000_000, 2),
        ]
        for index, (key, label, initial, minimum, maximum, decimals) in enumerate(fields):
            spin = QDoubleSpinBox()
            spin.setRange(minimum, maximum)
            spin.setDecimals(decimals)
            spin.setValue(initial)
            spin.valueChanged.connect(lambda _value: self.settings_changed.emit())
            self.inputs[key] = spin
            row, col = divmod(index, 2)
            base = col * 2
            grid.addWidget(QLabel(label), row, base)
            grid.addWidget(spin, row, base + 1)
        self.working_days = QSpinBox()
        self.working_days.setRange(0, 366)
        self.working_days.setValue(250)
        self.working_days.valueChanged.connect(lambda _value: self.settings_changed.emit())
        grid.addWidget(QLabel("Working days per year"), 7, 0)
        grid.addWidget(self.working_days, 7, 1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        root.addWidget(settings_box)
        self.summary = QLabel("Enter assumptions and create a nest to calculate a quotation.")
        self.summary.setWordWrap(True)
        self.summary.setObjectName("muted")
        root.addWidget(self.summary)
        self.table = QTableWidget(0, 10)
        self.table.setHorizontalHeaderLabels([
            "Part", "Qty quoted", "Unplaced", "Area (mm²)", "Cut (mm)", "Pierces", "Weight (kg)",
            "Direct cost", "Unit quote", "Line quote",
        ])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(0, self.table.horizontalHeader().ResizeMode.Stretch)
        root.addWidget(self.table, 1)
        self.quote: dict[str, Any] | None = None

    def settings(self) -> CostingSettings:
        return CostingSettings(**{key: spin.value() for key, spin in self.inputs.items()},
                               working_days_per_year=self.working_days.value())

    def apply_settings(self, values: dict[str, Any] | None) -> None:
        if not values:
            return
        try:
            settings = CostingSettings(**values)
        except (TypeError, ValueError):
            return
        widgets = [*self.inputs.values(), self.working_days]
        previous_states = [widget.blockSignals(True) for widget in widgets]
        try:
            for key, spin in self.inputs.items():
                spin.setValue(getattr(settings, key))
            self.working_days.setValue(settings.working_days_per_year)
        finally:
            for widget, was_blocked in zip(widgets, previous_states):
                widget.blockSignals(was_blocked)

    def set_quote(self, quote: dict[str, Any] | None, error: str | None = None) -> None:
        self.quote = quote
        if quote is None:
            self.summary.setText(error or "Enter assumptions and create a nest to calculate a quotation.")
            self.table.setRowCount(0)
            self.csv_button.setEnabled(False)
            self.pdf_button.setEnabled(False)
            return
        currency = quote["currency"]
        money = lambda value: "Unpriced" if value is None else f"{currency} {value:,.2f}"
        self.summary.setText(
            f"ESTIMATE ONLY  •  {quote['material']} {quote['thickness_mm']:g} mm  •  "
            f"Area {quote['net_part_area_mm2']:,.1f} mm²  •  Cut {quote['cutting_distance_mm']:,.1f} mm  •  "
            f"{quote['pierces']:,} pierces  •  Weight {quote['estimated_weight_kg']:.3f} kg  •  "
            f"Unplaced {quote['unplaced_count']}  •  "
            f"Time {quote['estimated_production_minutes']:.1f} min  •  Waste {quote['waste_area_mm2']:,.1f} mm²  •  "
            f"Stock {money(quote['stock_cost'])}  •  Direct {money(quote['direct_cost'])}  •  "
            f"Tax {money(quote['tax_amount'])}  •  QUOTE {money(quote['quoted_total'])}  •  "
            f"Savings vs {quote['baseline_scrap_percent']:g}% scrap baseline: {money(quote['estimated_material_savings_per_job'])} / job"
        )
        if quote.get("estimated_annual_material_savings") is not None:
            self.summary.setText(
                self.summary.text()
                + f"\nEstimated annual material savings at configured volume: "
                + money(quote["estimated_annual_material_savings"])
            )
        if quote.get("stock_cost") is None:
            self.summary.setText(self.summary.text() + f"\nPricing: {quote['pricing_note']}")
        common_line = quote.get("common_line_optimization", {})
        if common_line.get("enabled"):
            self.summary.setText(
                self.summary.text()
                + f"\nCommon-line active search ({common_line['objective']}): selected {common_line['selected_layout']}; "
                + f"estimated shared-distance change {float(common_line['estimated_distance_savings']):,.2f} mm versus conventional layout."
            )
        self.table.setRowCount(len(quote["parts"]))
        for row, part in enumerate(quote["parts"]):
            values = [
                part["part_name"], str(part["quoted_quantity"]), str(part["unplaced_quantity"]),
                f"{part['line_area_mm2']:,.2f}",
                f"{part['line_cut_length_mm']:,.2f}", str(part["line_pierces"]), f"{part['line_weight_kg']:.4f}",
                money(part["estimated_direct_cost"]), money(part["estimated_unit_quote"]),
                money(part["estimated_quote_total"]),
            ]
            for column, value in enumerate(values):
                self.table.setItem(row, column, QTableWidgetItem(value))
        self.csv_button.setEnabled(True)
        self.pdf_button.setEnabled(True)


class NestingWorker(QThread):
    progress = Signal(int, int, str)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        parts: list[Part],
        sheets: list[Sheet],
        config: SolverConfig,
        repeat_options: RepeatedSearchOptions | None = None,
        parent=None,
        job: ProductionJob | None = None,
    ):
        super().__init__(parent)
        self.parts = parts
        self.sheets = sheets
        self.config = config
        self.repeat_options = repeat_options or RepeatedSearchOptions(max_iterations=1)
        self.job = job
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            result = optimize_repeated_layouts(
                self.parts,
                self.sheets,
                self.config,
                self.repeat_options,
                progress=self.progress.emit,
                cancel=lambda: self._cancelled,
                job=self.job,
            )
            self.completed.emit(result)
        except Exception as exc:  # pragma: no cover - displayed in the UI
            self.failed.emit(str(exc))


class StockSelectionWorker(QThread):
    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, parts, sheets, config, options, parent=None, job=None):
        super().__init__(parent)
        self.parts, self.sheets, self.config, self.options = parts, sheets, config, options
        self.job = job
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        try:
            self.completed.emit(select_stock(self.parts, self.sheets, self.config, self.options,
                                             cancel=lambda: self._cancelled, job=self.job))
        except Exception as exc:
            self.failed.emit(str(exc))


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.parts: list[Part] = []
        self.sheets: list[Sheet] = []
        self.job = ProductionJob()
        self.selected_stock: dict[str, int] | None = None
        self.result: NestResult | None = None
        self.project_path: Path | None = None
        self.worker: NestingWorker | None = None
        self.progressive_worker: ProgressiveNestingWorker | None = None
        self.stock_worker: StockSelectionWorker | None = None
        self.candidate_history: list[NestResult] = []
        self.batch_worker: BatchWorker | None = None
        self.user_settings = QSettings()
        self.setWindowTitle("NestingStudio Community")
        if not self.restoreGeometry(self.user_settings.value("ui/window_geometry", b"")):
            self.resize(1400, 860)
        self.setMinimumSize(1080, 700)
        self._build_menu()
        self._build_layout()
        self._apply_styles()
        self._refresh()

    def _build_menu(self) -> None:
        file_menu = self.menuBar().addMenu("File")
        new_action = QAction("New project", self)
        new_action.triggered.connect(self.new_project)
        file_menu.addAction(new_action)
        open_action = QAction("Open project…", self)
        open_action.triggered.connect(self.load_project)
        file_menu.addAction(open_action)
        save_action = QAction("Save project…", self)
        save_action.triggered.connect(self.save_project)
        file_menu.addAction(save_action)
        file_menu.addSeparator()
        exit_action = QAction("Exit", self)
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)
        help_menu = self.menuBar().addMenu("Help")
        about_action = QAction("About NestingStudio", self)
        about_action.triggered.connect(self.show_about)
        help_menu.addAction(about_action)
        diagnostics_action = QAction("Open diagnostics folder", self)
        diagnostics_action.triggered.connect(self.open_diagnostics_folder)
        help_menu.addAction(diagnostics_action)

    def show_about(self) -> None:
        from PySide6 import __version__ as qt_version
        import shapely
        QMessageBox.about(
            self, "About NestingStudio",
            f"<h2>NestingStudio {__version__}</h2>"
            "<p>Windows desktop true-shape nesting and production workflow software.</p>"
            f"<p>Python {sys.version_info.major}.{sys.version_info.minor} &nbsp;|&nbsp; "
            f"Qt {qt_version} &nbsp;|&nbsp; Shapely {shapely.__version__}</p>"
            "<p>Community edition. No activation required.</p>"
            "<p>Production layouts are geometric planning data. Review CAM imports and machine settings before use.</p>"
            f"<p>Diagnostics: {escape(str(diagnostics_directory()))}</p>"
        )

    def open_diagnostics_folder(self) -> None:
        folder = diagnostics_directory()
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            QMessageBox.information(self, "Diagnostics", f"Diagnostic log folder:\n{folder}")

    def _build_layout(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        outer = QHBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(220)
        nav_layout = QVBoxLayout(sidebar)
        nav_layout.setContentsMargins(18, 22, 18, 18)
        brand = QLabel("NestingStudio")
        brand.setObjectName("brand")
        nav_layout.addWidget(brand)
        tagline = QLabel("Fabrication workspace")
        tagline.setObjectName("muted")
        nav_layout.addWidget(tagline)
        nav_layout.addSpacing(28)
        self.nav_buttons: list[QPushButton] = []
        for index, label in enumerate(("Parts", "Sheets", "Nesting", "Batch Processing", "Export", "Reports", "Costing & Quote")):
            button = _button(label, "nav")
            button.setCheckable(True)
            button.clicked.connect(lambda _checked=False, value=index: self._set_page(value))
            self.nav_buttons.append(button)
            nav_layout.addWidget(button)
        nav_layout.addStretch()
        version = QLabel(f"v{__version__} • Windows desktop")
        version.setObjectName("muted")
        nav_layout.addWidget(version)
        outer.addWidget(sidebar)

        content = QVBoxLayout()
        content.setContentsMargins(24, 18, 24, 18)
        topbar = QHBoxLayout()
        self.page_title = QLabel("Parts")
        self.page_title.setObjectName("pageTitle")
        topbar.addWidget(self.page_title)
        topbar.addStretch()
        self.project_label = QLabel("Untitled project")
        self.project_label.setObjectName("muted")
        topbar.addWidget(self.project_label)
        load_button = _button("Open")
        load_button.clicked.connect(self.load_project)
        topbar.addWidget(load_button)
        save_button = _button("Save", "primary")
        save_button.clicked.connect(self.save_project)
        topbar.addWidget(save_button)
        content.addLayout(topbar)
        self.stack = QStackedWidget()
        self.parts_page = PartsPage()
        self.sheets_page = SheetsPage()
        self.nesting_page = NestingPage()
        self.batch_page = BatchProcessingPage()
        self.export_page = ExportPage()
        self.reports_page = ReportsPage()
        self.costing_page = CostingPage()
        for page in (self.parts_page, self.sheets_page, self.nesting_page, self.batch_page,
                     self.export_page, self.reports_page, self.costing_page):
            self.stack.addWidget(page)
        content.addWidget(self.stack, 1)
        outer.addLayout(content, 1)
        self.statusBar().showMessage("Ready")

        self.parts_page.add_shape.connect(self.add_shape)
        self.parts_page.import_requested.connect(self.import_parts)
        self.parts_page.remove_requested.connect(self.remove_part)
        self.sheets_page.add_requested.connect(self.add_sheet)
        self.sheets_page.add_irregular_requested.connect(self.add_irregular_sheet)
        self.sheets_page.import_remnant_requested.connect(self.import_remnant_sheet)
        self.sheets_page.extract_remnants_requested.connect(self.extract_remnants)
        self.sheets_page.export_remnants_requested.connect(self.export_remnants)
        self.sheets_page.remove_requested.connect(self.remove_sheet)
        self.nesting_page.run_requested.connect(self.run_nesting)
        self.nesting_page.cancel_requested.connect(self.cancel_nesting)
        self.nesting_page.progressive_start_requested.connect(self.start_progressive_optimization)
        self.nesting_page.progressive_pause_requested.connect(self.pause_progressive_optimization)
        self.nesting_page.progressive_resume_requested.connect(self.resume_progressive_optimization)
        self.nesting_page.progressive_stop_requested.connect(self.stop_progressive_optimization)
        self.nesting_page.history_selected.connect(self.select_progressive_candidate)
        self.nesting_page.stock_select_requested.connect(self.start_stock_selection)
        self.nesting_page.stock_accept_requested.connect(self.accept_stock_selection)
        self.nesting_page.apply_job_requested.connect(self.apply_job_to_parts)
        self.batch_page.start_requested.connect(self.start_batch_queue)
        self.batch_page.stop_requested.connect(self.stop_batch_queue)
        self.export_page.layout_export_requested.connect(self.export_cad_layout)
        self.export_page.parts_dxf_requested.connect(self.export_parts)
        self.export_page.single_part_dxf_requested.connect(self.export_single_part)
        self.export_page.dwg_export_requested.connect(self.export_layout_dwg)
        self.export_page.omax_validate_requested.connect(self.validate_omax_export)
        self.export_page.omax_export_requested.connect(self.export_omax_layout)
        self.export_page.csv_requested.connect(self.export_csv)
        self.reports_page.csv_requested.connect(self.export_csv)
        self.reports_page.settings_changed.connect(self._refresh_report_preview)
        self.reports_page.pdf_requested.connect(self.export_production_pdf)
        self.reports_page.print_preview_requested.connect(self.preview_production_report)
        self.costing_page.settings_changed.connect(self._refresh_costing)
        self.costing_page.csv_requested.connect(self.export_cost_quote_csv)
        self.costing_page.pdf_requested.connect(self.export_cost_quote_pdf)
        self.nesting_page.job_material.textChanged.connect(self._refresh_costing)
        self.nesting_page.job_thickness.valueChanged.connect(lambda _value: self._refresh_costing())
        self.nesting_page.job_currency.currentTextChanged.connect(lambda _value: self._refresh_costing())
        self.nesting_page.job_exchange_rates.textChanged.connect(self._refresh_costing)
        self.nesting_page.job_overhead.valueChanged.connect(lambda _value: self._refresh_costing())
        self._set_page(0)

    def _apply_styles(self) -> None:
        self.setStyleSheet(APP_STYLESHEET)
        font = QFont("Segoe UI", 10)
        QApplication.instance().setFont(font)

    def _set_page(self, index: int) -> None:
        self.stack.setCurrentIndex(index)
        titles = ["Parts", "Sheets", "Nesting", "Batch Processing", "Export", "Reports", "Costing & Quote"]
        self.page_title.setText(titles[index])
        for button_index, button in enumerate(self.nav_buttons):
            button.setChecked(button_index == index)

    def start_batch_queue(self, manifests: list[str], output_dir: str, retry_failed: bool) -> None:
        if self.batch_worker is not None and self.batch_worker.isRunning():
            self.batch_page.append_log("A batch worker is already active.")
            return
        stock = deepcopy(self._active_stock())
        self.batch_worker = BatchWorker(manifests, output_dir, stock, retry_failed, self)
        self.batch_worker.progress.connect(self.batch_page.update_record)
        self.batch_worker.log_line.connect(self.batch_page.append_log)
        self.batch_worker.finished_result.connect(self.batch_page.finished)
        self.batch_worker.finished.connect(self._batch_thread_finished)
        self.batch_worker.start()

    def stop_batch_queue(self) -> None:
        if self.batch_worker is not None and self.batch_worker.isRunning():
            self.batch_worker.cancel()
            self.batch_page.stop()

    def _batch_thread_finished(self) -> None:
        worker = self.batch_worker
        self.batch_worker = None
        if worker is not None:
            worker.deleteLater()

    def _refresh(self) -> None:
        self.parts_page.refresh(self.parts)
        self.sheets_page.refresh(self.sheets)
        self.nesting_page.set_result(self.result)
        self.export_page.set_result(self.result, self.parts)
        self.export_page.set_parts_available(self.parts)
        self.reports_page.refresh(
            self.parts, self.result, self._active_stock(), self._current_job(),
            self.costing_page.settings(), self.project_path.name if self.project_path else "Untitled project",
        )
        self._refresh_costing()

    def _refresh_report_preview(self) -> None:
        self.reports_page._update_map()

    def _refresh_costing(self) -> None:
        if not self.parts:
            self.costing_page.set_quote(None, "Add part geometry to prepare an estimate.")
            return
        try:
            quote = calculate_quote(
                self.parts, self.result, self.costing_page.settings(), self._current_job(), self._active_stock()
            )
        except (TypeError, ValueError) as exc:
            self.costing_page.set_quote(None, f"Review costing or production job settings: {exc}")
            return
        self.costing_page.set_quote(quote)

    def _invalidate_result(self) -> None:
        self.result = None
        self.candidate_history = []
        self.selected_stock = None
        self.nesting_page.stock_table.setRowCount(0)
        self.nesting_page.stock_status.setText("Stock selection cleared because the job or stock catalog changed.")
        self.nesting_page.set_candidate_history([])
        self._refresh()

    def _active_stock(self) -> list[Sheet]:
        if self.selected_stock is None:
            return list(self.sheets)
        return [Sheet(**{**sheet.__dict__, "quantity": count})
                for sheet in self.sheets if (count := self.selected_stock.get(sheet.id, 0)) > 0]

    def _current_job(self) -> ProductionJob:
        return self.nesting_page.production_job()

    def _job_from_controls(self) -> ProductionJob | None:
        try:
            return self._current_job()
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid production job", str(exc))
            return None

    def apply_job_to_parts(self) -> None:
        try:
            job = self._current_job()
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid production job", str(exc))
            return
        for part in self.parts:
            part.material = job.material
            part.thickness = job.thickness
        self.job = job
        self._invalidate_result()
        self.statusBar().showMessage("Applied job material and thickness to all parts")

    def _display_selected_stock(self) -> None:
        table = self.nesting_page.stock_table
        table.setRowCount(len(self.sheets))
        selected = self.selected_stock or {}
        for row, sheet in enumerate(self.sheets):
            quantity = selected.get(sheet.id, 0)
            check = QTableWidgetItem("")
            check.setFlags(check.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            check.setCheckState(Qt.CheckState.Checked if quantity else Qt.CheckState.Unchecked)
            table.setItem(row, 0, check)
            min_x, min_y, max_x, max_y = polygon_to_shapely(sheet.outer).bounds
            values = [f"{sheet.name} ({max_x-min_x:g} × {max_y-min_y:g} mm)", str(sheet.quantity),
                      str(quantity), "—", "—", "—"]
            for column, value in enumerate(values, 1):
                table.setItem(row, column, QTableWidgetItem(value))

    def start_stock_selection(self) -> None:
        if not self.parts or not self.sheets:
            QMessageBox.information(self, "Nothing to select", "Add parts and stock catalog entries first.")
            return
        if (self.stock_worker and self.stock_worker.isRunning()) or (self.worker and self.worker.isRunning()) or (self.progressive_worker and self.progressive_worker.isRunning()):
            return
        options = StockSelectionOptions(
            objective=str(self.nesting_page.stock_objective.currentData()),
            prefer_remnants=self.nesting_page.prefer_remnants.isChecked(),
            max_combinations=None,
            time_limit_seconds=float(self.nesting_page.optimization_time.value()),
            random_seed=self.nesting_page.random_seed.value(),
            repeated_mode=str(self.nesting_page.repeat_mode.currentData()),
            repeat_preference=float(self.nesting_page.repeat_preference.value()),
            iterations_per_combination=1,
        )
        try:
            job = self._current_job()
            validate_job_compatibility(self.parts, [], job)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid production job", str(exc))
            return
        self.job = job
        self.stock_worker = StockSelectionWorker(list(self.parts), list(self.sheets), self.nesting_page.config(), options, self, job)
        self.stock_worker.completed.connect(self._stock_selection_completed)
        self.stock_worker.failed.connect(lambda message: QMessageBox.critical(self, "Stock selection failed", message))
        self.stock_worker.finished.connect(self._stock_worker_finished)
        self.nesting_page.select_stock_button.setEnabled(False)
        for widget in (self.nesting_page.job_material, self.nesting_page.job_thickness,
                       self.nesting_page.job_currency, self.nesting_page.job_exchange_rates,
                       self.nesting_page.job_overhead):
            widget.setEnabled(False)
        self.nesting_page.stock_status.setText("Evaluating real nests against bounded catalog combinations…")
        self.stock_worker.start()

    def _stock_selection_completed(self, result: NestResult) -> None:
        job = self.stock_worker.job if self.stock_worker else self._current_job()
        self._stock_recommendation = result
        metrics = result.parameters.get("stock_selection", {})
        used = metrics.get("used_quantities", {})
        self.nesting_page.stock_table.setRowCount(len(self.sheets))
        for row, sheet in enumerate(self.sheets):
            use = QTableWidgetItem("")
            use.setFlags(use.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            use.setCheckState(Qt.CheckState.Checked if used.get(sheet.id, 0) else Qt.CheckState.Unchecked)
            self.nesting_page.stock_table.setItem(row, 0, use)
            area = _sheet_geometry(sheet, self.nesting_page.config().edge_margin).area
            used_count = used.get(sheet.id, 0)
            part_area = sum(polygon_to_shapely(p.outer, p.holes).area for p in result.placements if p.sheet_id == sheet.id)
            min_x, min_y, max_x, max_y = polygon_to_shapely(sheet.outer).bounds
            stock_label = f"{sheet.name} ({max_x - min_x:g} × {max_y - min_y:g} mm)"
            if not used_count:
                price_label = "Not selected"
            elif sheet.source.startswith("remnant") and sheet.unit_cost <= 0:
                fee = sheet.additional_cost * job.exchange_rates[sheet.currency] * used_count if sheet.currency in job.exchange_rates else None
                price_label = "Remnant" if fee in (None, 0) else f"Remnant + fee {fee:.2f} {job.currency}"
            elif sheet.currency not in job.exchange_rates:
                price_label = f"No {sheet.currency} exchange rate"
            elif sheet.unit_cost <= 0:
                fee = sheet.additional_cost * job.exchange_rates[sheet.currency] * used_count
                price_label = f"Material unpriced; fee {fee:.2f} {job.currency}" if fee else "Material unpriced"
            else:
                price_label = f"{(sheet.unit_cost + sheet.additional_cost) * job.exchange_rates[sheet.currency] * used_count:.2f} {job.currency}"
            vals = [stock_label, str(sheet.quantity), str(used_count), f"{part_area / area:.1%}" if area and used_count else "—",
                    f"{max(0, area * used_count - part_area):.3f}" if used_count else "—",
                    price_label]
            for col, value in enumerate(vals, 1):
                self.nesting_page.stock_table.setItem(row, col, QTableWidgetItem(value))
        cost = f"{metrics['cost']:.2f} {metrics.get('currency', job.currency)}" if metrics.get("cost") is not None else "Not fully priced"
        label = "Complete recommendation" if metrics.get("complete") else f"INFEASIBLE: {len(result.unplaced)} part(s) unplaced"
        self.nesting_page.stock_status.setText(
            f"{label} • {metrics.get('explored_combinations', 0)} combinations • "
            f"utilization {metrics.get('utilization', 0):.1%} • waste {metrics.get('waste_area', 0):.3f} mm² • cost {cost}. "
            "Double-click Selected quantities to override; check Use, then apply."
        )
        self._stock_recommendation = result
        self.result = result
        self._refresh()

    def _stock_worker_finished(self) -> None:
        self.nesting_page.select_stock_button.setEnabled(True)
        for widget in (self.nesting_page.job_material, self.nesting_page.job_thickness,
                       self.nesting_page.job_currency, self.nesting_page.job_exchange_rates,
                       self.nesting_page.job_overhead):
            widget.setEnabled(True)
        worker = self.stock_worker
        self.stock_worker = None
        if worker:
            worker.deleteLater()

    def accept_stock_selection(self) -> None:
        chosen = {}
        for row, sheet in enumerate(self.sheets):
            use_item = self.nesting_page.stock_table.item(row, 0)
            quantity_item = self.nesting_page.stock_table.item(row, 3)
            if not use_item or not quantity_item or use_item.checkState() != Qt.CheckState.Checked:
                continue
            try:
                quantity = int(quantity_item.text())
            except ValueError:
                QMessageBox.warning(self, "Invalid quantity", f"Enter a whole quantity for {sheet.name}.")
                return
            if quantity < 1 or quantity > sheet.quantity:
                QMessageBox.warning(self, "Inventory limit", f"{sheet.name}: choose between 1 and {sheet.quantity} available.")
                return
            chosen[sheet.id] = quantity
        if not chosen:
            QMessageBox.information(self, "No stock selected", "Select at least one stock row.")
            return
        try:
            validate_job_compatibility(self.parts, self._active_stock_for(chosen), self._current_job())
        except ValueError as exc:
            QMessageBox.warning(self, "Incompatible stock selection", str(exc))
            return
        self.selected_stock = chosen
        self.result = None
        self.candidate_history = []
        self.nesting_page.stock_status.setText(f"Accepted stock override: {sum(chosen.values())} sheet(s). The catalog quantities remain unchanged.")
        self._refresh()
        self.statusBar().showMessage("Stock selection accepted")

    def _active_stock_for(self, selection: dict[str, int]) -> list[Sheet]:
        return [Sheet(**{**sheet.__dict__, "quantity": count})
                for sheet in self.sheets if (count := selection.get(sheet.id, 0)) > 0]

    def new_project(self) -> None:
        if (self.worker and self.worker.isRunning()) or (self.progressive_worker and self.progressive_worker.isRunning()):
            QMessageBox.information(self, "Nesting in progress", "Cancel the active nesting run before starting a new project.")
            return
        self.parts = []
        self.sheets = []
        self.selected_stock = None
        self.nesting_page.stock_table.setRowCount(0)
        self.result = None
        self.candidate_history = []
        self.nesting_page.set_candidate_history([])
        self.project_path = None
        self.project_label.setText("Untitled project")
        self._refresh()
        self.statusBar().showMessage("Started a new project")

    def add_shape(self, kind: str) -> None:
        try:
            job = self._current_job()
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid production job", str(exc))
            return
        dialog = ShapeDialog(kind, self, default_rotation_step=self.nesting_page.rotation_step.value(),
                             material=job.material, thickness=job.thickness)
        if dialog.exec() == dialog.DialogCode.Accepted:
            try:
                self.parts.append(dialog.build_part())
            except ValueError as exc:
                QMessageBox.warning(self, "Invalid shape", str(exc))
                return
            self._invalidate_result()
            self.statusBar().showMessage(f"Added {kind.lower()} part")

    def import_parts(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(
            self, "Import CAD parts", "", "CAD drawings (*.dxf *.dwg);;DXF files (*.dxf);;DWG files (*.dwg)"
        )
        if not path:
            return
        tolerance = self.parts_page.tolerance.value()
        curve_tolerance = self.parts_page.curve_tolerance.value()
        source = Path(path)
        if source.suffix.casefold() == ".dwg":
            try:
                with tempfile.TemporaryDirectory(prefix="nestingstudio-dwg-import-") as temp:
                    converted = self.export_page.adapter.convert_to_dxf(
                        source, temp, self.export_page.oda_output_version()
                    )
                    self._review_and_import_dxf(converted, source.name, tolerance, curve_tolerance)
            except Exception as exc:
                QMessageBox.critical(self, "DWG import unavailable", str(exc))
            return
        try:
            self._review_and_import_dxf(source, source.name, tolerance, curve_tolerance)
        except Exception as exc:
            QMessageBox.critical(self, "DXF import failed", str(exc))

    def _review_and_import_dxf(self, path: str | Path, source_name: str, tolerance: float,
                               curve_tolerance: float | None = None) -> None:
        curve_tolerance = self.parts_page.curve_tolerance.value() if curve_tolerance is None else curve_tolerance
        preview = analyze_dxf(path, tolerance, curve_tolerance)
        dialog = RepairPreviewDialog(preview, self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            self.statusBar().showMessage("DXF import cancelled after repair preview")
            return
        try:
            imported = import_dxf(path, tolerance, curve_tolerance)
        except Exception as exc:
            raise RuntimeError(f"Could not import converted/source DXF: {exc}") from exc
        if not imported:
            QMessageBox.warning(self, "No closed parts", "The DXF did not contain a supported closed 2D contour.")
            return
        job = self._job_from_controls()
        if job is None:
            return
        for part in imported:
            part.material = job.material
            part.thickness = job.thickness
        self.parts.extend(imported)
        self._invalidate_result()
        self.statusBar().showMessage(f"Imported {len(imported)} part(s) from {source_name}")

    def remove_part(self) -> None:
        row = self.parts_page.table.currentRow()
        if 0 <= row < len(self.parts):
            removed = self.parts.pop(row)
            self._invalidate_result()
            self.statusBar().showMessage(f"Removed {removed.name}")

    def add_sheet(self) -> None:
        job = self._job_from_controls()
        if job is None:
            return
        dialog = SheetDialog(self, job.material, job.thickness, job.currency)
        if dialog.exec() == dialog.DialogCode.Accepted:
            try:
                self.sheets.append(dialog.build_sheet())
            except ValueError as exc:
                QMessageBox.warning(self, "Invalid sheet", str(exc))
                return
            self._invalidate_result()
            self._set_page(1)
            self.statusBar().showMessage("Added rectangular sheet")

    def add_irregular_sheet(self) -> None:
        job = self._job_from_controls()
        if job is None:
            return
        dialog = IrregularSheetDialog(self, job.material, job.thickness, job.currency)
        if dialog.exec() == dialog.DialogCode.Accepted:
            try:
                self.sheets.append(dialog.build_sheet())
            except ValueError as exc:
                QMessageBox.warning(self, "Invalid sheet", str(exc))
                return
            self._invalidate_result()
            self._set_page(1)
            self.statusBar().showMessage("Added irregular sheet with exclusion data")

    def import_remnant_sheet(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(self, "Import remnant DXF", "", "DXF files (*.dxf);;All files (*.*)")
        if not path:
            return
        tolerance = self.parts_page.tolerance.value()
        try:
            preview = analyze_dxf(path, tolerance)
        except Exception as exc:
            QMessageBox.critical(self, "Remnant import failed", str(exc))
            return
        dialog = RepairPreviewDialog(preview, self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            self.statusBar().showMessage("Remnant import cancelled after repair preview")
            return
        try:
            imported = import_remnant_dxf(path, tolerance)
        except Exception as exc:
            QMessageBox.critical(self, "Remnant import failed", str(exc))
            return
        if not imported:
            QMessageBox.warning(self, "No remnant sheets", "The DXF did not contain a supported closed remnant boundary.")
            return
        job = self._job_from_controls()
        if job is None:
            return
        for sheet in imported:
            sheet.material = job.material
            sheet.thickness = job.thickness
            sheet.currency = job.currency
        self.sheets.extend(imported)
        self._invalidate_result()
        self._set_page(1)
        self.statusBar().showMessage(f"Imported {len(imported)} remnant sheet(s) from {Path(path).name}")

    def extract_remnants(self) -> None:
        if self.result is None:
            QMessageBox.information(self, "No nesting result", "Run nesting before extracting remnant boundaries.")
            return
        try:
            remnants = extract_remnant_sheets(self.result, self.sheets)
        except Exception as exc:
            QMessageBox.critical(self, "Remnant extraction failed", str(exc))
            return
        if not remnants:
            QMessageBox.information(self, "No usable remnants", "The completed nest left no valid remnant polygons above the extraction tolerance.")
            return
        self.sheets.extend(remnants)
        count = len(remnants)
        self._invalidate_result()
        self._set_page(1)
        self.statusBar().showMessage(f"Extracted {count} reusable remnant sheet(s)")

    def export_remnants(self) -> None:
        remnants = [sheet for sheet in self.sheets if sheet.source.startswith("remnant")]
        if not remnants:
            QMessageBox.information(self, "No remnant sheets", "Extract or import a remnant before exporting remnant DXF.")
            return
        path, _filter = QFileDialog.getSaveFileName(self, "Export remnant DXF", "remnants.dxf", "DXF files (*.dxf)")
        if not path:
            return
        try:
            export_remnant_dxf(path, remnants)
        except Exception as exc:
            QMessageBox.critical(self, "Remnant export failed", str(exc))
            return
        self.statusBar().showMessage(f"Exported {Path(path).name}")

    def remove_sheet(self) -> None:
        row = self.sheets_page.table.currentRow()
        if 0 <= row < len(self.sheets):
            removed = self.sheets.pop(row)
            self._invalidate_result()
            self.statusBar().showMessage(f"Removed {removed.name}")

    def run_nesting(self) -> None:
        if not self.parts or not self.sheets:
            QMessageBox.information(self, "Nothing to nest", "Add at least one part and one sheet first.")
            return
        if self.worker and self.worker.isRunning():
            return
        if self.progressive_worker and self.progressive_worker.isRunning():
            return
        try:
            job = self._current_job()
            validate_job_compatibility(self.parts, self._active_stock(), job)
        except ValueError as exc:
            QMessageBox.warning(self, "Material or thickness mismatch", str(exc))
            return
        self.job = job
        self.result = None
        self._refresh()
        self._set_page(2)
        self.worker = NestingWorker(
            list(self.parts),
            self._active_stock(),
            self.nesting_page.config(),
            self.nesting_page.repeated_options(max_iterations=4),
            self,
            job=job,
        )
        self.worker.progress.connect(self._nesting_progress)
        self.worker.completed.connect(self._nesting_completed)
        self.worker.failed.connect(self._nesting_failed)
        self.worker.finished.connect(lambda: self.nesting_page.set_running(False))
        self.nesting_page.set_running(True)
        self.nesting_page.status.setText("Running polygon candidate search…")
        self.statusBar().showMessage("Nesting in progress")
        self.worker.start()

    def start_progressive_optimization(self) -> None:
        if not self.parts or not self.sheets:
            QMessageBox.information(self, "Nothing to optimize", "Add at least one part and one sheet first.")
            return
        if (self.worker and self.worker.isRunning()) or (self.progressive_worker and self.progressive_worker.isRunning()):
            return
        try:
            job = self._current_job()
            validate_job_compatibility(self.parts, self._active_stock(), job)
        except ValueError as exc:
            QMessageBox.warning(self, "Material or thickness mismatch", str(exc))
            return
        self.job = job
        options = ProgressiveOptions(
            time_limit_seconds=float(self.nesting_page.optimization_time.value()),
            target_utilization=self.nesting_page.target_utilization.value(),
            random_seed=self.nesting_page.random_seed.value(),
            objective=str(self.nesting_page.objective.currentData()),
            history_limit=20,
            repeated_mode=str(self.nesting_page.repeat_mode.currentData()),
            repeat_preference=float(self.nesting_page.repeat_preference.value()),
        )
        self.progressive_worker = ProgressiveNestingWorker(
            list(self.parts), self._active_stock(), self.nesting_page.config(), options,
            initial_history=list(self.candidate_history), parent=self,
            job=job,
        )
        self.progressive_worker.progress.connect(self._progressive_progress)
        self.progressive_worker.history_updated.connect(self._progressive_history_updated)
        self.progressive_worker.completed.connect(self._progressive_completed)
        self.progressive_worker.failed.connect(self._progressive_failed)
        self.progressive_worker.finished.connect(self._progressive_thread_finished)
        self.parts_page.setEnabled(False)
        self.sheets_page.setEnabled(False)
        self.nesting_page.controls_group.setEnabled(False)
        self.nesting_page.set_progressive_state("running")
        self._set_page(2)
        self.nesting_page.status.setText("Progressive optimization is evaluating real solver candidates…")
        self.statusBar().showMessage("Progressive optimization started")
        self.progressive_worker.start()

    def _progressive_progress(
        self, candidate_count: int, history_count: int, elapsed: float,
        utilization: float, sheet_count: int, state: str,
    ) -> None:
        self.nesting_page.update_progressive_metrics(
            candidate_count, history_count, elapsed, utilization, sheet_count, state
        )

    def _progressive_history_updated(self, history: list[NestResult], candidate_count: int, state: str) -> None:
        self.candidate_history = history
        self.nesting_page.set_candidate_history(history)
        if history:
            self.result = history[0]
            self._refresh()
        self.statusBar().showMessage(f"Progressive search: {candidate_count} validated candidate(s)")

    def _progressive_completed(self, reason: str) -> None:
        reasons = {
            "target_reached": "Target utilization reached",
            "time_limit": "Optimization time limit reached",
            "stopped": "Optimization stopped",
        }
        message = reasons.get(reason, "Optimization completed")
        self.nesting_page.status.setText(message)
        self.statusBar().showMessage(message)

    def _progressive_failed(self, message: str) -> None:
        self.nesting_page.status.setText("Progressive optimization failed")
        QMessageBox.critical(self, "Optimization failed", message)

    def _progressive_thread_finished(self) -> None:
        self.parts_page.setEnabled(True)
        self.sheets_page.setEnabled(True)
        self.nesting_page.controls_group.setEnabled(True)
        self.nesting_page.set_progressive_state("idle")
        worker = self.progressive_worker
        if worker:
            self._progressive_progress(
                worker.candidate_count, len(self.candidate_history), worker.elapsed_seconds(),
                self.result.utilization if self.result else 0.0,
                len(self.result.layouts) if self.result else 0,
                "Complete",
            )
            worker.deleteLater()
            self.progressive_worker = None

    def pause_progressive_optimization(self) -> None:
        if self.progressive_worker and self.progressive_worker.isRunning():
            self.progressive_worker.pause()
            self.nesting_page.set_progressive_state("paused")

    def resume_progressive_optimization(self) -> None:
        if self.progressive_worker and self.progressive_worker.isRunning():
            self.progressive_worker.resume()
            self.nesting_page.set_progressive_state("running")

    def stop_progressive_optimization(self) -> None:
        if self.progressive_worker and self.progressive_worker.isRunning():
            self.progressive_worker.stop()
            self.nesting_page.set_progressive_state("stopping")

    def select_progressive_candidate(self, index: int) -> None:
        if 0 <= index < len(self.candidate_history):
            self.result = self.candidate_history[index]
            self._refresh()
            self.statusBar().showMessage(f"Previewing candidate {index + 1} of {len(self.candidate_history)}")

    def _nesting_progress(self, current: int, total: int, message: str) -> None:
        self.nesting_page.status.setText(f"{message} ({current}/{total})")

    def _nesting_completed(self, result: NestResult) -> None:
        self.result = result
        self._refresh()
        self.statusBar().showMessage("Nesting completed")

    def _nesting_failed(self, message: str) -> None:
        self.nesting_page.set_result(None)
        self.nesting_page.set_running(False)
        QMessageBox.critical(self, "Nesting failed", message)
        self.statusBar().showMessage("Nesting failed")

    def cancel_nesting(self) -> None:
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            self.nesting_page.status.setText("Cancellation requested…")

    def save_project(self) -> None:
        default = str(self.project_path or Path.cwd() / "nestingstudio.nestproj")
        path, _filter = QFileDialog.getSaveFileName(self, "Save NestingStudio project", default, "NestingStudio project (*.nestproj);;JSON (*.json)")
        if not path:
            return
        try:
            settings = {
                "solver": self.nesting_page.config().__dict__,
                "job": self._current_job().__dict__,
                "progressive": {
                    "time_limit_seconds": self.nesting_page.optimization_time.value(),
                    "target_utilization": self.nesting_page.target_utilization.value(),
                    "random_seed": self.nesting_page.random_seed.value(),
                    "objective": self.nesting_page.objective.currentData(),
                    "repeated_mode": self.nesting_page.repeat_mode.currentData(),
                    "repeat_preference": self.nesting_page.repeat_preference.value(),
                },
                "progressive_history": [nest_result_to_dict(item) for item in self.candidate_history],
                "selected_stock": self.selected_stock,
                "stock_selection": {
                    "objective": self.nesting_page.stock_objective.currentData(),
                    "prefer_remnants": self.nesting_page.prefer_remnants.isChecked(),
                },
                "costing": self.costing_page.settings().to_dict(),
                "production_report": self.reports_page.report_settings().to_dict(),
                "cad_export": self.export_page.settings().to_dict(),
                "cad_import": {
                    "repair_tolerance_mm": self.parts_page.tolerance.value(),
                    "curve_tolerance_mm": self.parts_page.curve_tolerance.value(),
                },
                "omax_export": self.export_page.omax_settings().to_dict(),
            }
            save_project(path, self.parts, self.sheets, settings, self.result)
        except Exception as exc:
            QMessageBox.critical(self, "Save failed", str(exc))
            return
        self.project_path = Path(path)
        self.project_label.setText(self.project_path.name)
        self.statusBar().showMessage(f"Saved {self.project_path.name}")

    def load_project(self) -> None:
        if self.progressive_worker and self.progressive_worker.isRunning():
            QMessageBox.information(self, "Optimization in progress", "Stop the optimizer before opening another project.")
            return
        path, _filter = QFileDialog.getOpenFileName(self, "Open NestingStudio project", "", "NestingStudio project (*.nestproj *.json);;All files (*.*)")
        if not path:
            return
        try:
            loaded_parts, loaded_sheets, settings, loaded_result = load_project(path)
            _validate_project_ui_settings(settings)
        except Exception as exc:
            QMessageBox.critical(self, "Open failed", str(exc))
            return
        self.parts, self.sheets, self.result = loaded_parts, loaded_sheets, loaded_result
        solver = settings.get("solver", {})
        cad_import = settings.get("cad_import", {})
        self.parts_page.tolerance.setValue(max(0.0001, min(10.0, float(cad_import.get("repair_tolerance_mm", 0.01)))))
        self.parts_page.curve_tolerance.setValue(max(0.000001, min(10.0, float(cad_import.get("curve_tolerance_mm", 0.01)))))
        requested_stock = settings.get("selected_stock")
        self.selected_stock = None
        if isinstance(requested_stock, dict):
            catalog = {sheet.id: sheet.quantity for sheet in self.sheets}
            cleaned = {str(key): int(value) for key, value in requested_stock.items()
                       if str(key) in catalog and 0 < int(value) <= catalog[str(key)]}
            self.selected_stock = cleaned or None
        selection_settings = settings.get("stock_selection", {})
        try:
            self.job = ProductionJob(**settings.get("job", {}))
        except (TypeError, ValueError) as exc:
            QMessageBox.warning(self, "Project job settings", f"Invalid stored job metadata; using defaults. {exc}")
            self.job = ProductionJob()
        self.nesting_page.job_material.setText(self.job.material)
        self.nesting_page.job_thickness.setValue(self.job.thickness)
        self.nesting_page.job_currency.setCurrentText(self.job.currency)
        rates = dict(self.job.exchange_rates)
        rates.pop(self.job.currency, None)
        self.nesting_page.job_exchange_rates.setText("; ".join([f"{self.job.currency}=1", *(f"{code}={rate:g}" for code, rate in sorted(rates.items()))]))
        self.nesting_page.job_overhead.setValue(self.job.purchasing_overhead_percent)
        stock_objective_index = self.nesting_page.stock_objective.findData(selection_settings.get("objective", "minimum_waste"))
        if stock_objective_index >= 0:
            self.nesting_page.stock_objective.setCurrentIndex(stock_objective_index)
        self.nesting_page.prefer_remnants.setChecked(bool(selection_settings.get("prefer_remnants", False)))
        self.costing_page.apply_settings(settings.get("costing"))
        self._display_selected_stock()
        self.nesting_page.spacing.setValue(float(solver.get("spacing", 0.0)))
        clearance_index = self.nesting_page.clearance_mode.findData(
            "zero_gap" if float(solver.get("spacing", 0.0)) == 0.0 else "minimum_clearance"
        )
        if clearance_index >= 0:
            self.nesting_page.clearance_mode.setCurrentIndex(clearance_index)
        self.nesting_page.geometry_tolerance.setValue(
            max(0.0, min(0.01, float(solver.get("geometry_tolerance", 1e-7))))
        )
        self.nesting_page.common_line_enabled.setChecked(bool(solver.get("common_line_enabled", False)))
        self.nesting_page.common_line_tolerance.setValue(
            max(0.000001, min(10.0, float(solver.get("common_line_tolerance", 0.01))))
        )
        self.nesting_page.common_line_optimization.setChecked(bool(solver.get("common_line_optimization", False)))
        common_line_objective = self.nesting_page.common_line_objective.findData(
            solver.get("common_line_objective", "balanced")
        )
        if common_line_objective >= 0:
            self.nesting_page.common_line_objective.setCurrentIndex(common_line_objective)
        self.nesting_page.common_line_weight.setValue(
            max(0, min(100, int(round(100 * float(solver.get("common_line_weight", 0.5))))))
        )
        self.nesting_page.edge_margin.setValue(float(solver.get("edge_margin", 0.0)))
        self.nesting_page.rotation_step.setValue(max(0.1, min(360.0, float(solver.get("rotation_step", 15.0)))))
        self.nesting_page.max_rotation_candidates.setValue(max(1, min(3600, int(solver.get("max_rotation_candidates", 3600)))))
        self.nesting_page.continuous_rotation.setChecked(bool(solver.get("continuous_rotation", False)))
        self.nesting_page.rotation_refinement_tolerance.setValue(
            max(0.01, min(5.0, float(solver.get("rotation_refinement_tolerance_deg", 0.25))))
        )
        self.nesting_page.rotation_refinement_budget.setValue(
            max(0.01, min(5.0, float(solver.get("rotation_refinement_time_budget_seconds", 0.15))))
        )
        self.nesting_page.parts_in_parts.setChecked(bool(solver.get("parts_in_parts", True)))
        progressive = settings.get("progressive", {})
        self.nesting_page.optimization_time.setValue(max(1, min(3600, int(progressive.get("time_limit_seconds", 30)))))
        self.nesting_page.target_utilization.setValue(max(0.0, min(100.0, float(progressive.get("target_utilization", 90.0)))))
        self.nesting_page.random_seed.setValue(max(0, min(2_147_483_647, int(progressive.get("random_seed", 0)))))
        objective_index = self.nesting_page.objective.findData(progressive.get("objective", "utilization"))
        if objective_index >= 0:
            self.nesting_page.objective.setCurrentIndex(objective_index)
        repeated_index = self.nesting_page.repeat_mode.findData(progressive.get("repeated_mode", "maximum_efficiency"))
        if repeated_index >= 0:
            self.nesting_page.repeat_mode.setCurrentIndex(repeated_index)
        self.nesting_page.repeat_preference.setValue(
            max(0, min(100, int(progressive.get("repeat_preference", 50))))
        )
        strategy_index = self.nesting_page.candidate_strategy.findData(solver.get("candidate_strategy", "nfp"))
        if strategy_index >= 0:
            self.nesting_page.candidate_strategy.setCurrentIndex(strategy_index)
        self.candidate_history = []
        progressive_config = self.nesting_page.config()
        validation_sheets = self._active_stock()
        if self.result is not None:
            if validate_candidate(self.parts, validation_sheets, self.result, progressive_config, self.job):
                self.result.parameters["repeat_analysis"] = analyze_repeated_layouts(
                    self.result, self.parts, validation_sheets, progressive_config
                )
            else:
                self.result = None
        for payload in settings.get("progressive_history", [])[:20]:
            candidate = nest_result_from_dict(payload)
            if candidate and validate_candidate(self.parts, validation_sheets, candidate, progressive_config, self.job):
                candidate.parameters["repeat_analysis"] = analyze_repeated_layouts(
                    candidate, self.parts, validation_sheets, progressive_config
                )
                self.candidate_history.append(candidate)
        self.nesting_page.set_candidate_history(self.candidate_history)
        if self.result is None and self.candidate_history:
            self.result = self.candidate_history[0]
        self.project_path = Path(path)
        self.project_label.setText(self.project_path.name)
        self._refresh()
        self.reports_page.apply_settings(settings.get("production_report"))
        self.export_page.apply_settings(settings.get("cad_export"))
        self.export_page.apply_omax_settings(settings.get("omax_export"))
        migration_note = " • material and thickness inferred; review the production job" if settings.get("migration", {}).get("material_defaults_inferred") else ""
        self.statusBar().showMessage(f"Loaded {self.project_path.name}{migration_note}")

    def _production_report_data(self):
        try:
            self._refresh_costing()
            return self.reports_page.build_report()
        except (TypeError, ValueError, KeyError) as exc:
            QMessageBox.warning(self, "Production report unavailable", str(exc))
            return None

    def export_production_pdf(self) -> None:
        report = self._production_report_data()
        if report is None:
            return
        path, _filter = QFileDialog.getSaveFileName(
            self, "Export production packet", "nestingstudio-production.pdf", "PDF files (*.pdf)"
        )
        if not path:
            return
        try:
            export_production_report_pdf(path, report)
        except Exception as exc:
            QMessageBox.critical(self, "Production PDF export failed", str(exc))
            return
        self.statusBar().showMessage(f"Exported {report['report_label']}: {Path(path).name}")

    def preview_production_report(self) -> None:
        report = self._production_report_data()
        if report is None:
            return
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        from PySide6.QtGui import QPageLayout, QPageSize
        from PySide6.QtCore import QMarginsF
        page_id = QPageSize.PageSizeId.A3 if report["page_size"] == "A3" else QPageSize.PageSizeId.A4
        orientation = QPageLayout.Orientation.Landscape if report["orientation"] == "Landscape" else QPageLayout.Orientation.Portrait
        printer.setPageLayout(QPageLayout(QPageSize(page_id), orientation, QMarginsF(14, 14, 14, 14)))
        dialog = QPrintPreviewDialog(printer, self)
        dialog.setWindowTitle("Production packet print preview")
        dialog.paintRequested.connect(lambda device: paint_production_report(device, report))
        dialog.exec()

    def export_layout(self, single_layer: bool, output_sheets: bool) -> None:
        if self.result is None:
            return
        path, _filter = QFileDialog.getSaveFileName(self, "Export nested layout DXF", "nested-layout.dxf", "DXF files (*.dxf)")
        if not path:
            return
        try:
            export_layout_dxf(path, self.result.layouts, self.result.placements, single_layer, output_sheets)
        except Exception as exc:
            QMessageBox.critical(self, "DXF export failed", str(exc))
            return
        self.statusBar().showMessage(f"Exported {Path(path).name}")

    def export_cad_layout(self, format_name: str) -> None:
        if self.result is None:
            return
        settings = self.export_page.settings()
        selected_index = settings.selected_sheet_index
        layouts = [layout for layout in self.result.layouts
                   if selected_index is None or layout.index == selected_index]
        if not layouts:
            QMessageBox.warning(self, "No layout sheets", "The selected sheet is not present in the current nest.")
            return
        placements = [placement for placement in self.result.placements
                      if any(layout.index == placement.sheet_index for layout in layouts)]
        format_name = format_name.upper()
        extensions = {"DXF": "dxf", "SVG": "svg", "PDF": "pdf", "PNG": "png", "JPEG": "jpg"}
        extension = extensions.get(format_name)
        if extension is None:
            return
        path, _filter = QFileDialog.getSaveFileName(
            self, f"Export nested layout {format_name}", f"nested-layout.{extension}",
            f"{format_name} files (*.{extension})",
        )
        if not path:
            return
        output_path = Path(path)
        try:
            if format_name == "DXF":
                export_cad_layout_dxf(output_path, layouts, placements, self.parts, settings)
            elif format_name == "PDF":
                export_layout_pdf(output_path, layouts, placements, self.parts, settings)
            else:
                outputs = []
                for layout in layouts:
                    sheet_placements = [p for p in placements if p.sheet_index == layout.index]
                    target = output_path
                    if len(layouts) > 1:
                        target = output_path.with_name(f"{output_path.stem}-sheet-{layout.index + 1:02d}.{extension}")
                    if format_name == "SVG":
                        export_layout_svg(target, layout, sheet_placements, self.parts, settings)
                    else:
                        export_layout_raster(target, layout, sheet_placements, self.parts, settings,
                                             "JPEG" if format_name == "JPEG" else "PNG")
                    outputs.append(target)
        except Exception as exc:
            QMessageBox.critical(self, f"{format_name} export failed", str(exc))
            return
        count = len(outputs) if format_name in {"SVG", "PNG", "JPEG"} else 1
        self.statusBar().showMessage(
            f"Exported {count} {format_name} file(s): "
            + (", ".join(item.name for item in outputs) if format_name in {"SVG", "PNG", "JPEG"} else output_path.name)
        )

    def export_layout_dwg(self) -> None:
        if self.result is None:
            return
        if not self.export_page.adapter.available:
            QMessageBox.warning(self, "DWG export unavailable", "ODA File Converter was not detected. Install it separately under its current license terms and configure ODA_FILE_CONVERTER or PATH.")
            return
        settings = self.export_page.settings()
        layouts = [layout for layout in self.result.layouts
                   if settings.selected_sheet_index is None or layout.index == settings.selected_sheet_index]
        placements = [p for p in self.result.placements if any(layout.index == p.sheet_index for layout in layouts)]
        path, _filter = QFileDialog.getSaveFileName(self, "Export DWG via ODA", "nested-layout.dwg", "DWG files (*.dwg)")
        if not path:
            return
        try:
            with tempfile.TemporaryDirectory(prefix="nestingstudio-dwg-export-") as temp:
                dxf_path = Path(temp) / "layout.dxf"
                export_cad_layout_dxf(dxf_path, layouts, placements, self.parts, settings)
                self.export_page.adapter.export_dwg(
                    dxf_path, path, self.export_page.oda_output_version()
                )
        except Exception as exc:
            QMessageBox.critical(self, "DWG export failed", str(exc))
            return
        self.statusBar().showMessage(f"Converted layout to DWG via external ODA adapter: {Path(path).name}")

    def _omax_export_payload(self):
        if self.result is None:
            return None
        settings = self.export_page.omax_settings()
        index = self.export_page.settings().selected_sheet_index
        layouts = [layout for layout in self.result.layouts if index is None or layout.index == index]
        placements = [placement for placement in self.result.placements
                      if any(layout.index == placement.sheet_index for layout in layouts)]
        return layouts, placements, settings

    def validate_omax_export(self) -> None:
        payload = self._omax_export_payload()
        if payload is None:
            self.export_page.omax_validation.setText("Create a nested layout before validation.")
            return
        layouts, placements, settings = payload
        try:
            report = validate_omax_geometry(layouts, placements, self.parts, settings)
        except (TypeError, ValueError) as exc:
            self.export_page.omax_validation.setText(f"Settings error: {exc}")
            return
        details = "\n".join(f"{item.severity.upper()}: {item.message}" for item in report.issues)
        self.export_page.omax_validation.setText(report.summary() + ("\n" + details if details else ""))

    def export_omax_layout(self) -> None:
        payload = self._omax_export_payload()
        if payload is None:
            QMessageBox.warning(self, "No nested layout", "Create a valid nest before exporting an OMAX exchange drawing.")
            return
        layouts, placements, settings = payload
        try:
            report = validate_omax_geometry(layouts, placements, self.parts, settings)
        except (TypeError, ValueError) as exc:
            QMessageBox.warning(self, "OMAX export settings invalid", str(exc))
            return
        self.export_page.omax_validation.setText(report.summary() + "\n" + "\n".join(
            f"{item.severity.upper()}: {item.message}" for item in report.issues))
        if not report.valid:
            QMessageBox.warning(self, "OMAX export blocked", report.summary())
            return
        if QMessageBox.warning(
            self, "Operator review required",
            "This is a 2D R12 ASCII DXF drawing, not a verified machine-ready toolpath. "
            "IntelliMAX must validate scale, contour meaning and process settings before any production use. "
            "Continue with file export?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        ) != QMessageBox.StandardButton.Yes:
            return
        path, _filter = QFileDialog.getSaveFileName(
            self, "Export OMAX-compatible R12 ASCII DXF", "omax-layout-r12.dxf", "DXF files (*.dxf)")
        if not path:
            return
        try:
            output, report = export_omax_dxf(path, layouts, placements, self.parts, settings)
        except Exception as exc:
            QMessageBox.critical(self, "OMAX DXF export failed", str(exc))
            return
        self.statusBar().showMessage(f"Exported operator-reviewed drawing: {output.name}")

    def export_parts(self, single_layer: bool) -> None:
        if not self.parts:
            return
        path, _filter = QFileDialog.getSaveFileName(self, "Export part DXF", "parts.dxf", "DXF files (*.dxf)")
        if not path:
            return
        try:
            settings = self.export_page.settings()
            settings.single_layer = single_layer
            placements = [Placement(
                part_id=part.id, part_name=part.name, sheet_id="individual", sheet_index=0,
                copy_index=index, rotation=0.0, translation=(0, 0), outer=part.outer,
                holes=part.holes, layer=part.layer, color=part.color, dxf_color=part.dxf_color,
                hole_layers=part.hole_layers, hole_colors=part.hole_colors,
            ) for index, part in enumerate(self.parts)]
            export_cad_layout_dxf(path, [], placements, self.parts, settings)
        except Exception as exc:
            QMessageBox.critical(self, "DXF export failed", str(exc))
            return
        self.statusBar().showMessage(f"Exported {Path(path).name}")

    def export_single_part(self, part_id: str, single_layer: bool) -> None:
        part = next((item for item in self.parts if item.id == part_id), None)
        if part is None:
            QMessageBox.warning(self, "Part unavailable", "Select a valid repaired part before exporting.")
            return
        path, _filter = QFileDialog.getSaveFileName(
            self, "Export repaired part DXF", f"{part.name}.dxf", "DXF files (*.dxf)"
        )
        if not path:
            return
        try:
            settings = self.export_page.settings()
            settings.single_layer = single_layer
            export_part_dxf(path, part, settings)
        except Exception as exc:
            QMessageBox.critical(self, "Part DXF export failed", str(exc))
            return
        self.statusBar().showMessage(f"Exported repaired part DXF: {Path(path).name}")

    def export_csv(self) -> None:
        if not self.parts:
            return
        path, _filter = QFileDialog.getSaveFileName(self, "Export quote metrics", "nesting-quote.csv", "CSV files (*.csv)")
        if not path:
            return
        try:
            export_quote_csv(path, self.parts, self.result)
        except Exception as exc:
            QMessageBox.critical(self, "CSV export failed", str(exc))
            return
        self.statusBar().showMessage(f"Exported {Path(path).name}")

    def export_cost_quote_csv(self) -> None:
        self._refresh_costing()
        if self.costing_page.quote is None:
            return
        path, _filter = QFileDialog.getSaveFileName(
            self, "Export cost quotation CSV", "nestingstudio-quotation.csv", "CSV files (*.csv)"
        )
        if not path:
            return
        try:
            export_cost_quote_csv(path, self.costing_page.quote)
        except Exception as exc:
            QMessageBox.critical(self, "Quotation CSV export failed", str(exc))
            return
        self.statusBar().showMessage(f"Exported estimated quotation {Path(path).name}")

    def export_cost_quote_pdf(self) -> None:
        self._refresh_costing()
        if self.costing_page.quote is None:
            return
        path, _filter = QFileDialog.getSaveFileName(
            self, "Export cost quotation PDF", "nestingstudio-quotation.pdf", "PDF files (*.pdf)"
        )
        if not path:
            return
        try:
            export_cost_quote_pdf(path, self.costing_page.quote)
        except Exception as exc:
            QMessageBox.critical(self, "Quotation PDF export failed", str(exc))
            return
        self.statusBar().showMessage(f"Exported estimated quotation {Path(path).name}")

    def closeEvent(self, event) -> None:
        if self.stock_worker and self.stock_worker.isRunning():
            self.stock_worker.cancel()
            if not self.stock_worker.wait(5000):
                event.ignore()
                self.statusBar().showMessage("Waiting for stock-selection cancellation; close again after it finishes.")
                return
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            if not self.worker.wait(5000):
                event.ignore()
                self.statusBar().showMessage("Waiting for nesting worker cancellation; close again after it finishes.")
                return
        if self.progressive_worker and self.progressive_worker.isRunning():
            self.progressive_worker.stop()
            if not self.progressive_worker.wait(5000):
                event.ignore()
                self.statusBar().showMessage("Waiting for optimizer cancellation; close again after it finishes.")
                return
        if self.batch_worker and self.batch_worker.isRunning():
            self.batch_worker.cancel()
            if not self.batch_worker.wait(5000):
                event.ignore()
                self.statusBar().showMessage("Waiting for the batch queue to stop safely; close again after it finishes.")
                return
        self.user_settings.setValue("ui/window_geometry", self.saveGeometry())
        self.user_settings.sync()
        event.accept()

