"""Core serializable domain models used by the UI and geometry services."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
from typing import Any, Callable, TypeAlias
from uuid import uuid4

Point: TypeAlias = tuple[float, float]
Polygon: TypeAlias = list[Point]


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:10]}"


@dataclass
class Part:
    outer: Polygon
    holes: list[Polygon] = field(default_factory=list)
    name: str = "Part"
    quantity: int = 1
    rotation_step: float = 15.0
    allow_rotation: bool = True
    grain_angle: float | None = None
    tilt_tolerance: float = 0.0
    priority: int = 0
    layer: str = "CUT"
    color: str = "#45B7D1"
    dxf_color: int | None = None
    source: str = "basic"
    rotation_angles: list[float] | None = None
    rotation_intervals: list[tuple[float, float]] | None = None
    hole_layers: list[str] = field(default_factory=list)
    hole_colors: list[int | None] = field(default_factory=list)
    material: str = "Generic"
    thickness: float = 1.0
    # Imported curve metadata is retained separately from the polygon used by
    # Shapely. Metrics are analytic only where the source curve permits it.
    curve_sources: list[dict[str, Any] | None] = field(default_factory=list)
    curve_metrics: list[dict[str, float] | None] = field(default_factory=list)
    curve_error_bound: float = 0.0
    source_units: str = "Unitless (assumed mm)"
    id: str = field(default_factory=lambda: new_id("part"))

    def __post_init__(self) -> None:
        self.material = _material_name(self.material)
        self.thickness = _positive(self.thickness, "part thickness")
        if not math.isfinite(float(self.curve_error_bound)) or self.curve_error_bound < 0:
            raise ValueError("Curve approximation error bound must be finite and non-negative")
        self.quantity = _quantity(self.quantity, "part quantity")
        if self.rotation_intervals is not None:
            intervals = []
            for interval in self.rotation_intervals:
                if len(interval) != 2 or not all(math.isfinite(float(value)) for value in interval):
                    raise ValueError("rotation intervals must contain finite start/end angles")
                intervals.append((float(interval[0]) % 360.0, float(interval[1]) % 360.0))
            self.rotation_intervals = intervals

    def metrics(self) -> dict[str, float | int]:
        from .geometry import loops_metrics
        result = loops_metrics(self.outer, self.holes)
        if len(self.curve_metrics) == 1 + len(self.holes) and all(self.curve_metrics):
            contours = self.curve_metrics
            result["area"] = max(0.0, float(contours[0]["area"]) - sum(float(item["area"]) for item in contours[1:]))
            result["cut_length"] = sum(float(item["perimeter"]) for item in contours)
        return result


@dataclass
class Sheet:
    outer: Polygon
    exclusions: list[Polygon] = field(default_factory=list)
    name: str = "Sheet"
    quantity: int = 1
    material: str = "Generic"
    thickness: float = 1.0
    unit_cost: float = 0.0
    currency: str = "USD"
    additional_cost: float = 0.0
    source: str = "rectangle"
    id: str = field(default_factory=lambda: new_id("sheet"))

    def __post_init__(self) -> None:
        self.material = _material_name(self.material)
        self.thickness = _positive(self.thickness, "sheet thickness")
        self.quantity = _quantity(self.quantity, "sheet quantity")
        self.currency = _currency_code(self.currency)
        self.unit_cost = _nonnegative(self.unit_cost, "sheet unit cost")
        self.additional_cost = _nonnegative(self.additional_cost, "additional sheet purchase cost")

    def metrics(self) -> dict[str, float | int]:
        from .geometry import polygon_area, perimeter

        return {
            "area": polygon_area(self.outer),
            "perimeter": perimeter(self.outer),
            "exclusion_count": len(self.exclusions),
        }


@dataclass
class Placement:
    part_id: str
    part_name: str
    sheet_id: str
    sheet_index: int
    copy_index: int
    rotation: float
    translation: Point
    outer: Polygon
    holes: list[Polygon] = field(default_factory=list)
    layer: str = "CUT"
    color: str = "#45B7D1"
    dxf_color: int | None = None
    hole_layers: list[str] = field(default_factory=list)
    hole_colors: list[int | None] = field(default_factory=list)


@dataclass
class LayoutSheet:
    index: int
    sheet_id: str
    name: str
    outer: Polygon
    exclusions: list[Polygon] = field(default_factory=list)
    material: str = "Generic"
    thickness: float = 1.0
    unit_cost: float = 0.0
    currency: str = "USD"
    additional_cost: float = 0.0


@dataclass
class ProductionJob:
    """Material requirements and common pricing basis for one production run."""

    material: str = "Generic"
    thickness: float = 1.0
    currency: str = "USD"
    exchange_rates: dict[str, float] = field(default_factory=dict)
    purchasing_overhead_percent: float = 0.0

    def __post_init__(self) -> None:
        self.material = _material_name(self.material)
        self.thickness = _positive(self.thickness, "job thickness")
        self.currency = _currency_code(self.currency)
        self.exchange_rates = {_currency_code(code): _positive(rate, f"{code} exchange rate")
                               for code, rate in self.exchange_rates.items()}
        self.exchange_rates[self.currency] = 1.0
        self.purchasing_overhead_percent = _nonnegative(
            self.purchasing_overhead_percent, "purchasing overhead percentage"
        )


def _material_name(value: str) -> str:
    material = str(value).strip()
    if not material:
        raise ValueError("Material type is required")
    return material


def _quantity(value: int, label: str) -> int:
    try:
        quantity = int(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(f"{label.capitalize()} must be a non-negative whole number") from exc
    if quantity != value or quantity < 0:
        raise ValueError(f"{label.capitalize()} must be a non-negative whole number")
    return quantity


def _currency_code(value: str) -> str:
    currency = str(value).strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        raise ValueError("Currency must be a three-letter code such as USD")
    return currency


def _positive(value: float, label: str) -> float:
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(f"{label.capitalize()} must be a finite value greater than zero") from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{label.capitalize()} must be a finite value greater than zero")
    return number


def _nonnegative(value: float, label: str) -> float:
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(f"{label.capitalize()} must be a finite non-negative value") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{label.capitalize()} must be a finite non-negative value")
    return number


def material_key(material: str) -> str:
    return _material_name(material).casefold()


def validate_job_compatibility(
    parts: list[Part], sheets: list[Sheet], job: ProductionJob | None = None,
    thickness_tolerance: float = 1e-6,
) -> ProductionJob:
    """Reject material/thickness mixing before invoking geometric placement."""
    if thickness_tolerance < 0 or not math.isfinite(thickness_tolerance):
        raise ValueError("Thickness comparison tolerance must be finite and non-negative")
    if job is None:
        reference = (parts[0].material, parts[0].thickness) if parts else (
            sheets[0].material, sheets[0].thickness) if sheets else ("Generic", 1.0)
        job = ProductionJob(material=reference[0], thickness=reference[1])
    expected_material = material_key(job.material)
    for part in parts:
        if material_key(part.material) != expected_material:
            raise ValueError(f"Part '{part.name}' uses {part.material}; job requires {job.material}.")
        if abs(part.thickness - job.thickness) > thickness_tolerance:
            raise ValueError(f"Part '{part.name}' thickness {part.thickness:g} does not match the job thickness {job.thickness:g}.")
    for sheet in sheets:
        if material_key(sheet.material) != expected_material:
            raise ValueError(f"Stock '{sheet.name}' uses {sheet.material}; job requires {job.material}.")
        if abs(sheet.thickness - job.thickness) > thickness_tolerance:
            raise ValueError(f"Stock '{sheet.name}' thickness {sheet.thickness:g} does not match the job thickness {job.thickness:g}.")
    return job


@dataclass
class NestResult:
    placements: list[Placement] = field(default_factory=list)
    layouts: list[LayoutSheet] = field(default_factory=list)
    unplaced: list[str] = field(default_factory=list)
    utilization: float = 0.0
    parameters: dict[str, Any] = field(default_factory=dict)
    elapsed_seconds: float = 0.0
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @property
    def placed_count(self) -> int:
        return len(self.placements)


ProgressCallback: TypeAlias = Callable[[int, int, str], None]
CancelCallback: TypeAlias = Callable[[], bool]

