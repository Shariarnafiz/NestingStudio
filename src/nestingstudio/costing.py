"""Configurable manufacturing estimates and quotation exports.

All monetary and runtime figures are estimates based on user-entered rates and
polygon perimeters. They are not machine telemetry or production actuals.
Drawing geometry is assumed to use millimetres.
"""

from __future__ import annotations

import csv
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from PySide6.QtCore import QMarginsF, QRect, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QPageLayout, QPageSize, QPainter, QPdfWriter
from shapely.geometry import Polygon as ShapelyPolygon

from .geometry import loops_metrics, polygon_to_shapely
from .models import NestResult, Part, ProductionJob, Sheet, validate_job_compatibility
from .reports import result_summary

_PDF_FONT_FAMILY: str | None = None


@dataclass
class CostingSettings:
    material_density_kg_m3: float = 7850.0
    cutting_speed_mm_min: float = 2000.0
    piercing_time_seconds: float = 1.0
    labour_rate_per_hour: float = 35.0
    machine_rate_per_hour: float = 80.0
    setup_minutes_per_layout: float = 10.0
    setup_cost_per_layout: float = 0.0
    consumable_cost_per_pierce: float = 0.25
    consumable_cost_per_metre: float = 0.0
    markup_percent: float = 0.0
    profit_margin_percent: float = 0.0
    tax_percent: float = 0.0
    baseline_scrap_percent: float = 20.0
    daily_job_volume: float = 0.0
    working_days_per_year: int = 250

    def __post_init__(self):
        positive = ("material_density_kg_m3", "cutting_speed_mm_min")
        for name in positive:
            value = float(getattr(self, name))
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name.replace('_', ' ').capitalize()} must be finite and greater than zero")
            setattr(self, name, value)
        nonnegative = (
            "piercing_time_seconds", "labour_rate_per_hour", "machine_rate_per_hour",
            "setup_minutes_per_layout", "setup_cost_per_layout", "consumable_cost_per_pierce",
            "consumable_cost_per_metre", "markup_percent", "profit_margin_percent",
            "tax_percent", "baseline_scrap_percent", "daily_job_volume",
        )
        for name in nonnegative:
            value = float(getattr(self, name))
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{name.replace('_', ' ').capitalize()} must be finite and non-negative")
            setattr(self, name, value)
        if self.profit_margin_percent >= 100:
            raise ValueError("Profit margin must be less than 100 percent")
        if self.markup_percent and self.profit_margin_percent:
            raise ValueError("Configure either markup or profit margin, not both")
        if self.baseline_scrap_percent >= 100:
            raise ValueError("Baseline scrap percentage must be less than 100")
        try:
            days = float(self.working_days_per_year)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Working days per year must be a whole number") from exc
        if not math.isfinite(days) or days < 0 or not days.is_integer():
            raise ValueError("Working days per year must be a non-negative whole number")
        self.working_days_per_year = int(days)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _stock_cost(
    result: NestResult | None, job: ProductionJob, stock_catalog: list[Sheet] | None = None,
) -> tuple[float | None, str]:
    if result is None or not result.layouts:
        return None, "No nested stock is selected"
    metrics = result.parameters.get("stock_selection", {})
    if metrics:
        base = metrics.get("material_cost")
        add = metrics.get("additional_cost")
        if base is not None and add is not None:
            return (
                float(base) + float(add) + float(metrics.get("purchasing_overhead") or 0.0),
                "Selected-stock estimate includes recorded purchasing overhead",
            )
        if metrics.get("cost") is not None:
            return float(metrics["cost"]), "Selected-stock estimate includes recorded purchasing overhead"
    catalog_by_id = {sheet.id: sheet for sheet in (stock_catalog or [])}
    total = 0.0
    for layout in result.layouts:
        source_sheet = catalog_by_id.get(layout.sheet_id)
        if (
            source_sheet and source_sheet.source.startswith("remnant")
            and layout.unit_cost <= 0 and layout.additional_cost <= 0
        ):
            continue
        rate = job.exchange_rates.get(layout.currency)
        if rate is None:
            return None, f"Missing {layout.currency} exchange rate"
        if layout.unit_cost <= 0 and layout.additional_cost <= 0:
            return None, "Selected stock has no complete purchase price"
        total += (layout.unit_cost + layout.additional_cost) * rate
    return total, "Selected-stock estimate"


def calculate_quote(
    parts: list[Part], result: NestResult | None, settings: CostingSettings | dict[str, Any] | None = None,
    job: ProductionJob | None = None, stock_catalog: list[Sheet] | None = None,
) -> dict[str, Any]:
    """Calculate part/job geometry, mass, process time and configured quote.

    Unit conventions: polygons in mm; density kg/m^3; cutting speed mm/min;
    hourly rates in job currency/hour; all other prices in job currency.
    """
    if settings is None:
        settings = CostingSettings()
    elif isinstance(settings, dict):
        settings = CostingSettings(**settings)
    if job is None:
        first = parts[0] if parts else None
        job = ProductionJob(
            material=first.material if first else "Generic",
            thickness=first.thickness if first else 1.0,
        )
    selected_sheets = [
        Sheet(
            name=layout.name, outer=list(layout.outer), exclusions=[list(loop) for loop in layout.exclusions],
            material=layout.material, thickness=layout.thickness, unit_cost=layout.unit_cost,
            currency=layout.currency, additional_cost=layout.additional_cost,
        )
        for layout in (result.layouts if result else [])
    ]
    validate_job_compatibility(parts, selected_sheets, job)
    placed_by_part: dict[str, int] = {}
    if result:
        for placement in result.placements:
            placed_by_part[placement.part_id] = placed_by_part.get(placement.part_id, 0) + 1

    lines: list[dict[str, Any]] = []
    total_net_area = raw_cut_length = raw_pierces = total_weight = 0.0
    raw_runtime_minutes = 0.0
    for part in parts:
        shape = ShapelyPolygon(part.outer, part.holes)
        if shape.is_empty or shape.area <= 0 or not shape.is_valid:
            raise ValueError(f"Part '{part.name}' has invalid costing geometry")
        geometry = loops_metrics(part.outer, part.holes)
        quantity = placed_by_part.get(part.id, 0) if result is not None else part.quantity
        area = float(geometry["area"])
        cut_length = float(geometry["cut_length"])
        pierces = int(geometry["pierces"])
        unit_weight = area * part.thickness * settings.material_density_kg_m3 / 1_000_000_000.0
        line_area = area * quantity
        line_cut = cut_length * quantity
        line_pierces = pierces * quantity
        run_minutes = line_cut / settings.cutting_speed_mm_min + line_pierces * settings.piercing_time_seconds / 60.0
        lines.append({
            "part_id": part.id, "part_name": part.name, "material": part.material,
            "thickness_mm": part.thickness, "quantity": part.quantity,
            "quoted_quantity": quantity, "unplaced_quantity": max(0, part.quantity - quantity),
            "unit_area_mm2": area, "line_area_mm2": line_area,
            "unit_cut_length_mm": cut_length, "line_cut_length_mm": line_cut,
            "unit_pierces": pierces, "line_pierces": line_pierces,
            "unit_weight_kg": unit_weight, "line_weight_kg": unit_weight * quantity,
            "_runtime_minutes": run_minutes,
        })
        total_net_area += line_area
        raw_cut_length += line_cut
        raw_pierces += line_pierces
        total_weight += unit_weight * quantity
        raw_runtime_minutes += run_minutes

    summary = result_summary(parts, result)
    cut_length = float(summary.get("cut_length", raw_cut_length))
    pierces = int(summary.get("pierces", raw_pierces))
    common_line_savings = max(0.0, raw_cut_length - cut_length)
    common_line_pierce_savings = max(0, int(raw_pierces) - pierces)
    cutting_minutes = cut_length / settings.cutting_speed_mm_min
    piercing_minutes = pierces * settings.piercing_time_seconds / 60.0
    setup_count = 1
    if result:
        repeat = result.parameters.get("repeat_analysis", {})
        setup_count = max(1, int(repeat.get("distinct_layout_count", len(result.layouts))))
    setup_minutes = setup_count * settings.setup_minutes_per_layout
    total_minutes = cutting_minutes + piercing_minutes + setup_minutes
    labour_cost = total_minutes / 60.0 * settings.labour_rate_per_hour
    machine_cost = total_minutes / 60.0 * settings.machine_rate_per_hour
    setup_cost = setup_count * settings.setup_cost_per_layout
    consumable_cost = (
        pierces * settings.consumable_cost_per_pierce
        + cut_length / 1000.0 * settings.consumable_cost_per_metre
    )
    stock_cost, pricing_note = _stock_cost(result, job, stock_catalog)
    conversion_cost = labour_cost + machine_cost + setup_cost + consumable_cost
    direct_cost = stock_cost + conversion_cost if stock_cost is not None else None
    if direct_cost is None:
        selling_price_before_tax = tax_amount = quoted_total = None
        markup_amount = profit_amount = None
    else:
        if settings.profit_margin_percent:
            selling_price_before_tax = direct_cost / (1.0 - settings.profit_margin_percent / 100.0)
        else:
            selling_price_before_tax = direct_cost * (1.0 + settings.markup_percent / 100.0)
        markup_amount = selling_price_before_tax - direct_cost
        profit_amount = markup_amount
        tax_amount = selling_price_before_tax * settings.tax_percent / 100.0
        quoted_total = selling_price_before_tax + tax_amount

    stock_area = 0.0
    waste_area = 0.0
    if result:
        for layout in result.layouts:
            stock_area += polygon_to_shapely(layout.outer).area
        placed_net = sum(
            polygon_to_shapely(placement.outer, placement.holes).area
            for placement in result.placements
        )
        waste_area = max(0.0, stock_area - placed_net)
    actual_scrap_percent = 100.0 * waste_area / stock_area if stock_area else None
    baseline_scrap_cost = actual_scrap_cost = material_savings = None
    annual_savings = None
    if stock_cost is not None and stock_area > 0:
        baseline_scrap_cost = stock_cost * settings.baseline_scrap_percent / 100.0
        actual_scrap_cost = stock_cost * waste_area / stock_area
        material_savings = baseline_scrap_cost - actual_scrap_cost
        if settings.daily_job_volume > 0:
            annual_savings = material_savings * settings.daily_job_volume * settings.working_days_per_year

    allocation_basis = raw_runtime_minutes or float(len(lines))
    stock_pool = stock_cost or 0.0
    for line in lines:
        share = line["_runtime_minutes"] / allocation_basis if allocation_basis else 0.0
        if not raw_runtime_minutes and lines:
            share = 1.0 / len(lines)
        line_conversion = conversion_cost * share
        line_material = stock_pool * (line["line_area_mm2"] / total_net_area) if total_net_area else 0.0
        line_direct = line_material + line_conversion if stock_cost is not None else None
        if line_direct is None:
            line_quote = line_unit_quote = None
        else:
            if settings.profit_margin_percent:
                line_quote = line_direct / (1.0 - settings.profit_margin_percent / 100.0)
            else:
                line_quote = line_direct * (1.0 + settings.markup_percent / 100.0)
            line_quote *= 1.0 + settings.tax_percent / 100.0
            line_unit_quote = line_quote / line["quoted_quantity"] if line["quoted_quantity"] else 0.0
        line.update({
            "estimated_direct_cost": line_direct,
            "estimated_quote_total": line_quote,
            "estimated_unit_quote": line_unit_quote,
        })
        line.pop("_runtime_minutes", None)

    return {
        "estimate_only": True,
        "material": job.material,
        "thickness_mm": job.thickness,
        "currency": job.currency,
        "parts": lines,
        "unplaced_count": sum(line["unplaced_quantity"] for line in lines),
        "net_part_area_mm2": total_net_area,
        "material_density_kg_m3": settings.material_density_kg_m3,
        "estimated_weight_kg": total_weight,
        "cutting_distance_mm": cut_length,
        "pierces": pierces,
        "common_line_distance_savings_mm": common_line_savings,
        "common_line_pierce_savings": common_line_pierce_savings,
        "common_line_optimization": (result.parameters.get("common_line_optimization_result", {}) if result else {}),
        "cutting_minutes": cutting_minutes,
        "piercing_minutes": piercing_minutes,
        "setup_count": setup_count,
        "setup_minutes": setup_minutes,
        "estimated_production_minutes": total_minutes,
        "stock_cost": stock_cost,
        "pricing_note": pricing_note,
        "labour_cost": labour_cost,
        "machine_cost": machine_cost,
        "setup_cost": setup_cost,
        "consumable_cost": consumable_cost,
        "conversion_cost": conversion_cost,
        "direct_cost": direct_cost,
        "markup_amount": markup_amount,
        "profit_amount": profit_amount,
        "selling_price_before_tax": selling_price_before_tax,
        "tax_amount": tax_amount,
        "quoted_total": quoted_total,
        "stock_area_mm2": stock_area,
        "waste_area_mm2": waste_area,
        "scrap_percent": actual_scrap_percent,
        "baseline_scrap_percent": settings.baseline_scrap_percent,
        "baseline_scrap_cost": baseline_scrap_cost,
        "actual_scrap_cost": actual_scrap_cost,
        "estimated_material_savings_per_job": material_savings,
        "estimated_annual_material_savings": annual_savings,
        "settings": settings.to_dict(),
    }


def export_cost_quote_csv(path: str | Path, quote: dict[str, Any]) -> Path:
    output = Path(path)
    fields = [
        "row_type", "part_id", "part_name", "material", "thickness_mm", "quantity",
        "quoted_quantity", "unplaced_quantity", "unit_area_mm2", "line_area_mm2",
        "unit_cut_length_mm", "line_cut_length_mm", "unit_pierces", "line_pierces",
        "unit_weight_kg", "line_weight_kg", "estimated_direct_cost",
        "estimated_unit_quote", "estimated_quote_total", "currency", "stock_cost", "labour_cost",
        "machine_cost", "setup_cost", "consumable_cost", "conversion_cost", "tax_amount",
        "profit_amount", "estimated_production_minutes", "waste_area_mm2", "scrap_percent", "unplaced_count",
        "estimated_material_savings_per_job", "estimated_annual_material_savings",
        "estimate_only", "pricing_note",
    ]
    with output.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerow({"row_type": "job_summary", "material": quote["material"],
                         "thickness_mm": quote["thickness_mm"], "currency": quote["currency"],
                         "line_area_mm2": quote["net_part_area_mm2"],
                         "line_cut_length_mm": quote["cutting_distance_mm"],
                         "line_pierces": quote["pierces"], "line_weight_kg": quote["estimated_weight_kg"],
                         "estimated_direct_cost": quote["direct_cost"],
                         "estimated_quote_total": quote["quoted_total"],
                         "stock_cost": quote["stock_cost"], "labour_cost": quote["labour_cost"],
                         "machine_cost": quote["machine_cost"], "setup_cost": quote["setup_cost"],
                         "consumable_cost": quote["consumable_cost"], "conversion_cost": quote["conversion_cost"],
                         "tax_amount": quote["tax_amount"], "profit_amount": quote["profit_amount"],
                         "estimated_production_minutes": quote["estimated_production_minutes"],
                         "waste_area_mm2": quote["waste_area_mm2"], "scrap_percent": quote["scrap_percent"],
                         "estimated_material_savings_per_job": quote["estimated_material_savings_per_job"],
                         "estimated_annual_material_savings": quote["estimated_annual_material_savings"],
                         "unplaced_count": quote["unplaced_count"],
                         "estimate_only": "Yes - configurable estimate", "pricing_note": quote["pricing_note"]})
        for part in quote["parts"]:
            writer.writerow({"row_type": "part", **part, "currency": quote["currency"],
                             "estimate_only": "Yes - configurable estimate", "pricing_note": quote["pricing_note"]})
    return output


def export_cost_quote_pdf(path: str | Path, quote: dict[str, Any]) -> Path:
    """Write a paginated, vector PDF quote using Qt's built-in PDF writer."""
    global _PDF_FONT_FAMILY
    output = Path(path)
    # Some Qt offscreen/minimal installations do not discover installed
    # Windows fonts automatically. Register the built-in UI font for this PDF
    # process so glyphs render as text rather than missing-glyph boxes.
    if _PDF_FONT_FAMILY is None:
        _PDF_FONT_FAMILY = "Segoe UI"
        font_dir = Path("C:/Windows/Fonts")
        regular_font = font_dir / "segoeui.ttf"
        if regular_font.is_file():
            font_id = QFontDatabase.addApplicationFont(str(regular_font))
            families = QFontDatabase.applicationFontFamilies(font_id) if font_id >= 0 else []
            if families:
                _PDF_FONT_FAMILY = families[0]
            bold_font = font_dir / "segoeuib.ttf"
            if bold_font.is_file():
                QFontDatabase.addApplicationFont(str(bold_font))
    font_family = _PDF_FONT_FAMILY
    writer = QPdfWriter(str(output))
    writer.setTitle("NestingStudio Manufacturing Quotation")
    writer.setCreator("NestingStudio")
    # Use a moderate PDF device resolution so point-sized fonts and pixel
    # layout rectangles share compatible dimensions.
    writer.setResolution(144)
    writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    writer.setPageLayout(QPageLayout(QPageSize(QPageSize.PageSizeId.A4), QPageLayout.Orientation.Portrait,
                                    QMarginsF(14, 14, 14, 14)))
    painter = QPainter(writer)
    if not painter.isActive():
        raise RuntimeError("Could not initialize PDF quotation writer")
    painter.fillRect(QRect(0, 0, writer.width(), writer.height()), QColor("white"))
    rect = writer.pageLayout().paintRectPixels(writer.resolution())
    left, top, width = rect.x(), rect.y(), rect.width()
    y = top

    def text(value: str, *, size=9, bold=False, color="#17243a", gap=18):
        nonlocal y
        painter.setPen(color)
        font = QFont(font_family, size)
        font.setBold(bold)
        painter.setFont(font)
        painter.drawText(QRect(left, y, width, gap + 4), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, value)
        y += gap

    def next_page():
        nonlocal y
        writer.newPage()
        y = top
        painter.fillRect(QRect(left, y, width, 56), QColor("#11233d"))
        painter.setPen("white")
        painter.setFont(QFont(font_family, 15, QFont.Weight.Bold))
        painter.drawText(QRect(left + 16, y, width - 32, 56), Qt.AlignmentFlag.AlignVCenter, "NestingStudio | Quotation details")
        y += 72

    painter.fillRect(QRect(left, y, width, 94), QColor("#11233d"))
    painter.setPen("white")
    painter.setFont(QFont(font_family, 19, QFont.Weight.Bold))
    painter.drawText(QRect(left + 20, y + 12, width - 40, 34), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                     "NestingStudio  |  Manufacturing quotation")
    painter.setFont(QFont(font_family, 10))
    painter.drawText(QRect(left + 20, y + 50, width - 40, 24), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                     f"{quote['material']}  •  {quote['thickness_mm']:g} mm  •  {quote['currency']}  •  ESTIMATE ONLY")
    y += 112
    text("Geometry and production estimate", size=12, bold=True, color="#2563eb", gap=24)
    for label, value in (
        ("Net part area", f"{quote['net_part_area_mm2']:,.2f} mm²"),
        ("Cutting distance", f"{quote['cutting_distance_mm']:,.2f} mm"),
        ("Pierces", f"{quote['pierces']:,}"),
        ("Unplaced required copies", f"{quote['unplaced_count']:,}"),
        ("Estimated part weight", f"{quote['estimated_weight_kg']:,.3f} kg"),
        ("Estimated production time", f"{quote['estimated_production_minutes'] / 60.0:,.2f} hours"),
        ("Material waste", f"{quote['waste_area_mm2']:,.2f} mm² ({quote['scrap_percent']:.1f}%)" if quote["scrap_percent"] is not None else "Not available without a nested layout"),
    ):
        text(f"{label}:  {value}")
    text("Estimated cost breakdown", size=12, bold=True, color="#2563eb", gap=24)
    for label, key in (("Selected stock", "stock_cost"), ("Labour", "labour_cost"), ("Machine", "machine_cost"),
                       ("Setup", "setup_cost"), ("Consumables", "consumable_cost"),
                       ("Estimated direct cost", "direct_cost"), ("Markup / profit", "markup_amount"),
                       ("Tax", "tax_amount"), ("Quoted total", "quoted_total")):
        value = quote.get(key)
        formatted = "Unpriced" if value is None else f"{quote['currency']} {value:,.2f}"
        text(f"{label}:  {formatted}", bold=key == "quoted_total")
    if quote.get("stock_cost") is None:
        text(f"Pricing status: {quote['pricing_note']}", size=8, color="#64748b")
    if quote.get("estimated_material_savings_per_job") is not None:
        text(f"Estimated material savings vs {quote['baseline_scrap_percent']:g}% baseline: "
             f"{quote['currency']} {quote['estimated_material_savings_per_job']:,.2f} per job")
        if quote.get("estimated_annual_material_savings") is not None:
            text(f"Annualized at configured job volume: {quote['currency']} {quote['estimated_annual_material_savings']:,.2f}")
    text("Part quotation lines", size=12, bold=True, color="#2563eb", gap=24)
    text("Part | Qty | Unplaced | Area mm² | Cut mm | Pierces | Weight kg | Quote", size=8, bold=True, color="#475569")
    for part in quote["parts"]:
        if y > top + rect.height() - 32:
            next_page()
            text("Part | Qty | Unplaced | Area mm² | Cut mm | Pierces | Weight kg | Quote", size=8, bold=True, color="#475569")
        line_quote = part["estimated_quote_total"]
        quote_text = "Unpriced" if line_quote is None else f"{quote['currency']} {line_quote:,.2f}"
        row = (f"{part['part_name'][:24]} | {part['quoted_quantity']} | {part['unplaced_quantity']} | "
               f"{part['line_area_mm2']:,.1f} | "
               f"{part['line_cut_length_mm']:,.1f} | {part['line_pierces']} | "
               f"{part['line_weight_kg']:.3f} | {quote_text}")
        text(row, size=7, color="#17243a", gap=15)
    text("Rates, density, speeds, setup and scrap baseline are configurable assumptions. Actual production costs and machine cycle time may differ.",
         size=8, color="#64748b", gap=28)
    painter.end()
    return output
