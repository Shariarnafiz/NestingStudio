"""CSV/XML manufacturing jobs, safe headless nesting, exports and batch queue."""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from shapely.geometry import Polygon as ShapelyPolygon

from .cad_export import CadExportSettings, export_layout_dxf, export_layout_pdf, export_layout_raster, export_layout_svg
from .costing import CostingSettings, calculate_quote, export_cost_quote_csv, export_cost_quote_pdf
from .dxf import analyze_dxf, import_dxf, unsupported_geometry_entities
from .models import NestResult, Part, ProductionJob, Sheet, validate_job_compatibility
from .nesting import SolverConfig, nest_parts
from .production_reports import ProductionReportSettings, build_production_report, export_production_report_pdf
from .progressive import validate_candidate
from .project_io import save_project
from .remnants import extract_remnant_sheets
from .reports import export_quote_csv, result_summary

MAX_MANIFEST_BYTES = 10 * 1024 * 1024
SUPPORTED_EXPORTS = {"dxf", "svg", "pdf", "report_pdf", "quote_csv", "cost_quote_csv",
                     "cost_quote_pdf", "utilization_json", "remnants_json", "project", "png", "jpeg"}
OBJECTIVES = {"maximum_utilization", "fewest_sheets", "balanced"}
Progress = Callable[[int, int, str], None]


class AutomationError(ValueError):
    """Invalid job data, schema, geometry, or path."""


@dataclass
class AutomationJob:
    reference: str
    name: str
    parts: list[Part]
    sheets: list[Sheet] = field(default_factory=list)
    production_job: ProductionJob = field(default_factory=ProductionJob)
    solver: SolverConfig = field(default_factory=lambda: SolverConfig(spacing=1.0))
    time_limit_seconds: float = 1.0
    objective: str = "maximum_utilization"
    target_utilization: float | None = None
    exports: list[str] = field(default_factory=lambda: ["dxf", "pdf", "report_pdf", "quote_csv",
                                                         "utilization_json", "remnants_json", "project"])
    metadata: dict[str, str] = field(default_factory=dict)
    manifest_path: Path | None = None
    source_paths: list[Path] = field(default_factory=list)


def _required(row: dict[str, Any], key: str, label: str | None = None) -> str:
    value = str(row.get(key, "") or "").strip()
    if not value:
        raise AutomationError(f"Missing required {label or key}.")
    return value


def _number(value: Any, label: str, *, positive: bool = False, default: float | None = None) -> float:
    if (value is None or str(value).strip() == "") and default is not None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise AutomationError(f"{label} must be a number.") from exc
    if not math.isfinite(number) or (number <= 0 if positive else number < 0):
        raise AutomationError(f"{label} must be {'positive' if positive else 'finite and non-negative'}.")
    return number


def _whole(value: Any, label: str, *, default: int | None = None, minimum: int = 1) -> int:
    if (value is None or str(value).strip() == "") and default is not None:
        return default
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError, OverflowError) as exc:
        raise AutomationError(f"{label} must be a whole number.") from exc
    if str(value).strip() not in {str(number), f"{number}.0"} or number < minimum:
        raise AutomationError(f"{label} must be a whole number of at least {minimum}.")
    return number


def _boolean(value: Any, label: str, default: bool = True) -> bool:
    if value is None or str(value).strip() == "":
        return default
    normalized = str(value).strip().casefold()
    if normalized in {"true", "yes", "1", "y"}:
        return True
    if normalized in {"false", "no", "0", "n"}:
        return False
    raise AutomationError(f"{label} must be true/false, yes/no, or 1/0.")


def _path_from_manifest(value: str, manifest: Path) -> Path:
    raw = Path(value).expanduser()
    resolved = (raw if raw.is_absolute() else manifest.parent / raw).resolve()
    if not resolved.is_file():
        raise AutomationError(f"Input CAD file does not exist or is not a file: {resolved}")
    if resolved.suffix.casefold() != ".dxf":
        raise AutomationError(f"Unsupported CAD input {resolved.suffix!r}; unattended import currently accepts DXF only.")
    return resolved


def _unit_factor(value: Any) -> float:
    units = {"mm": 1.0, "millimeter": 1.0, "millimeters": 1.0, "millimetre": 1.0, "millimetres": 1.0,
             "cm": 10.0, "centimeter": 10.0, "centimeters": 10.0, "centimetre": 10.0, "centimetres": 10.0,
             "m": 1000.0, "meter": 1000.0, "meters": 1000.0, "metre": 1000.0, "metres": 1000.0,
             "in": 25.4, "inch": 25.4, "inches": 25.4, "ft": 304.8, "foot": 304.8, "feet": 304.8}
    unit = str(value or "Millimeters").strip().casefold()
    if unit in {"unitless", "unit-less", "none"}:
        raise AutomationError("Unitless DXF input needs an explicit dxf_units assumption in the manifest.")
    try:
        return units[unit]
    except KeyError as exc:
        raise AutomationError(f"Unsupported DXF drawing unit: {value}") from exc


def _load_dxf_part(path: Path, part_id: str, name: str, row: dict[str, Any]) -> Part:
    factor = _unit_factor(row.get("dxf_units", "Millimeters"))
    unsupported = unsupported_geometry_entities(path)
    if unsupported:
        raise AutomationError(f"{path.name} contains unsupported geometry entity type(s): {', '.join(unsupported)}.")
    preview = analyze_dxf(path)
    if preview.open_contours:
        raise AutomationError(f"{path.name} contains {preview.open_contours} open contour(s); repair it before unattended nesting.")
    if preview.ambiguous:
        detail = "; ".join(issue.message for issue in preview.issues if issue.ambiguous)
        raise AutomationError(f"{path.name} needs ambiguous geometry repair; batch import will not auto-accept: {detail}")
    if preview.duplicate_entities_removed or preview.endpoints_snapped:
        raise AutomationError(f"{path.name} needs geometry cleanup (duplicates={preview.duplicate_entities_removed}, "
                              f"snapped endpoints={preview.endpoints_snapped}); repair it in the desktop preview first.")
    imported = import_dxf(path)
    if len(imported) != 1:
        raise AutomationError(f"{path.name} produced {len(imported)} independent outer parts; each manifest row must identify one part.")
    part = imported[0]
    if factor != 1.0:
        part.outer = [(x * factor, y * factor) for x, y in part.outer]
        part.holes = [[(x * factor, y * factor) for x, y in hole] for hole in part.holes]
    if not _part_geometry_valid(part.outer, part.holes):
        raise AutomationError(f"Unsupported or invalid geometry in {path.name}: outer contour or hole topology is invalid.")
    part.id, part.name = part_id, name
    part.quantity = _whole(row.get("quantity"), f"Quantity for part {part_id}")
    part.material = _required(row, "material", f"material for part {part_id}")
    part.thickness = _number(row.get("thickness"), f"Thickness for part {part_id}", positive=True)
    part.priority = _whole(row.get("priority"), f"Priority for part {part_id}", default=0, minimum=0)
    part.allow_rotation = _boolean(row.get("allow_rotation"), f"Rotation permission for {part_id}")
    part.rotation_step = _number(row.get("rotation_step"), f"Rotation step for {part_id}", positive=True, default=15)
    angle_text = str(row.get("rotation_angles", row.get("rotation_restrictions", "")) or "").strip()
    if angle_text:
        try:
            part.rotation_angles = [float(angle.strip()) % 360 for angle in angle_text.split(",") if angle.strip()]
        except ValueError as exc:
            raise AutomationError(f"Allowed rotations for {part_id} must be comma-separated degrees.") from exc
        if not part.rotation_angles or any(not math.isfinite(angle) for angle in part.rotation_angles):
            raise AutomationError(f"Allowed rotations for {part_id} must be finite numbers.")
    interval_text = str(row.get("rotation_intervals", "") or "").strip()
    if interval_text:
        try:
            intervals = [tuple(float(value.strip()) for value in item.split(":"))
                         for item in interval_text.split(";")]
            if any(len(span) != 2 or not all(math.isfinite(value) for value in span)
                   for span in intervals):
                raise ValueError
            part.rotation_intervals = intervals
            if not part.rotation_intervals:
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise AutomationError(f"Rotation intervals for {part_id} must use start-end;start-end degrees.") from exc
    grain = row.get("grain_angle", row.get("grain_direction", ""))
    if str(grain or "").strip():
        try:
            part.grain_angle = float(grain)
        except (TypeError, ValueError, OverflowError) as exc:
            raise AutomationError(f"Grain direction for {part_id} must be a finite angle in degrees.") from exc
        if not math.isfinite(part.grain_angle):
            raise AutomationError(f"Grain direction for {part_id} must be a finite angle in degrees.")
    part.tilt_tolerance = _number(row.get("tilt_tolerance"), f"Grain tolerance for {part_id}", default=0)
    part.source = f"automation:{path}"
    return part


def _part_geometry_valid(outer, holes) -> bool:
    try:
        exterior = ShapelyPolygon(outer)
        shape = ShapelyPolygon(outer, holes)
        return (exterior.is_valid and exterior.area > 0 and shape.is_valid and shape.area > 0
                and all(exterior.contains(ShapelyPolygon(hole)) for hole in holes))
    except (TypeError, ValueError):
        return False


def _sheet_geometry_valid(outer, exclusions) -> bool:
    try:
        boundary = ShapelyPolygon(outer)
        return (boundary.is_valid and boundary.area > 0 and all(
            (region := ShapelyPolygon(item)).is_valid and region.area > 0 and boundary.covers(region)
            for item in exclusions))
    except (TypeError, ValueError):
        return False


def _validate_job(job: AutomationJob, require_sheets: bool = False) -> None:
    if not job.reference.strip() or not job.parts:
        raise AutomationError("Job reference and at least one part are required.")
    if require_sheets and not job.sheets:
        raise AutomationError(f"Job {job.reference} has no sheet inventory; define stock in XML or pass --stock.")
    if job.objective not in OBJECTIVES:
        raise AutomationError(f"Unsupported optimization objective: {job.objective}")
    if not math.isfinite(job.time_limit_seconds) or job.time_limit_seconds <= 0:
        raise AutomationError("Optimization time limit must be finite and greater than zero.")
    if job.target_utilization is not None and not 0 < job.target_utilization <= 1:
        raise AutomationError("Target utilization must be greater than 0 and no more than 1.")
    invalid_exports = set(job.exports) - SUPPORTED_EXPORTS
    if invalid_exports:
        raise AutomationError(f"Unsupported export format(s): {', '.join(sorted(invalid_exports))}")
    ids = [part.id.casefold() for part in job.parts]
    if len(ids) != len(set(ids)):
        raise AutomationError("Part IDs must be unique within a job (case-insensitive).")
    sheet_ids = [sheet.id.casefold() for sheet in job.sheets]
    if len(sheet_ids) != len(set(sheet_ids)):
        raise AutomationError("Stock sheet IDs must be unique within a job (case-insensitive).")
    try:
        validate_job_compatibility(job.parts, job.sheets, job.production_job)
    except ValueError as exc:
        raise AutomationError(str(exc)) from exc
    for part in job.parts:
        if not _part_geometry_valid(part.outer, part.holes):
            raise AutomationError(f"Part {part.id} geometry is invalid or has a hole outside its outer contour.")
    for sheet in job.sheets:
        if not _sheet_geometry_valid(sheet.outer, sheet.exclusions):
            raise AutomationError(f"Sheet {sheet.name} boundary or exclusion geometry is invalid.")


def load_csv_job(path: str | Path) -> AutomationJob:
    manifest = Path(path).expanduser().resolve()
    if not manifest.is_file() or manifest.stat().st_size > MAX_MANIFEST_BYTES:
        raise AutomationError(f"CSV manifest is missing or exceeds {MAX_MANIFEST_BYTES} bytes: {manifest}")
    with manifest.open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        headers = {name.strip().casefold() for name in (reader.fieldnames or []) if name}
        required = {"part_id", "part_name", "quantity", "material", "thickness", "job_reference"}
        missing = required - headers
        if missing or not ({"dxf_path", "file_path"} & headers):
            missing.add("dxf_path") if not ({"dxf_path", "file_path"} & headers) else None
            raise AutomationError(f"CSV header is missing required column(s): {', '.join(sorted(missing))}")
        rows = [{str(k).strip().casefold(): v for k, v in row.items() if k}
                for row in reader if any(str(v or "").strip() for v in row.values())]
    if not rows:
        raise AutomationError("CSV manifest contains no production rows.")
    refs = {_required(row, "job_reference").casefold() for row in rows}
    if len(refs) != 1:
        raise AutomationError("A CSV manifest must contain exactly one job_reference.")
    parts, sources = [], [manifest]
    for row in rows:
        cad_key = "dxf_path" if row.get("dxf_path") else "file_path"
        cad_path = _path_from_manifest(_required(row, cad_key), manifest)
        sources.append(cad_path)
        parts.append(_load_dxf_part(cad_path, _required(row, "part_id"),
                                    _required(row, "part_name"), row))
    material, thickness = parts[0].material, parts[0].thickness
    sheets: list[Sheet] = []
    width_text, height_text = rows[0].get("sheet_width", ""), rows[0].get("sheet_height", "")
    if width_text or height_text:
        width = _number(width_text, "Sheet width", positive=True)
        height = _number(height_text, "Sheet height", positive=True)
        stock_fields = ("sheet_width", "sheet_height", "sheet_quantity", "sheet_name", "sheet_material",
                        "sheet_thickness", "sheet_unit_cost", "sheet_currency", "sheet_additional_cost")
        if any(any(row.get(key, "") != rows[0].get(key, "") for key in stock_fields) for row in rows[1:]):
            raise AutomationError("Inline CSV stock settings must match on every row; use XML or --stock for mixed inventory.")
        sheets = [Sheet(outer=[(0, 0), (width, 0), (width, height), (0, height)],
                       name=str(rows[0].get("sheet_name") or "CSV stock"),
                       quantity=_whole(rows[0].get("sheet_quantity"), "Sheet quantity", default=1),
                       material=str(rows[0].get("sheet_material") or material),
                       thickness=_number(rows[0].get("sheet_thickness"), "Sheet thickness", positive=True, default=thickness),
                       unit_cost=_number(rows[0].get("sheet_unit_cost"), "Sheet cost", default=0),
                       currency=str(rows[0].get("sheet_currency") or "USD"),
                       additional_cost=_number(rows[0].get("sheet_additional_cost"), "Additional sheet cost", default=0))]
    job = AutomationJob(reference=_required(rows[0], "job_reference"),
                        name=str(rows[0].get("job_name") or rows[0]["job_reference"]),
                        parts=parts, sheets=sheets, production_job=ProductionJob(material=material, thickness=thickness),
                        metadata={"customer": str(rows[0].get("customer") or "")},
                        manifest_path=manifest, source_paths=list(dict.fromkeys(sources)))
    _validate_job(job)
    return job


def _points(text: str, label: str) -> list[tuple[float, float]]:
    points = []
    for value in (text or "").split(";"):
        if not value.strip():
            continue
        pair = value.split(",")
        if len(pair) != 2:
            raise AutomationError(f"{label} uses x,y;x,y points in millimetres.")
        points.append((_number(pair[0], f"{label} X"), _number(pair[1], f"{label} Y")))
    if len(points) < 3:
        raise AutomationError(f"{label} needs at least three points.")
    return points


def _child_text(node: ET.Element | None, key: str, default: str = "") -> str:
    item = node.find(key) if node is not None else None
    return (item.text or "").strip() if item is not None and item.text else default


def _assert_xml_structure(root: ET.Element) -> None:
    expected_root_children = {"metadata", "material", "parts", "sheets", "nesting", "optimization", "exports"}
    tags = [child.tag for child in root]
    unknown = set(tags) - expected_root_children
    if unknown:
        raise AutomationError(f"Unknown XML job element(s): {', '.join(sorted(unknown))}")
    for singleton in expected_root_children - {"sheets"}:
        if tags.count(singleton) > 1:
            raise AutomationError(f"XML element <{singleton}> may appear only once.")
    for required in ("metadata", "material", "parts"):
        if tags.count(required) != 1:
            raise AutomationError(f"XML job requires exactly one <{required}> element.")
    node = root.find("metadata")
    if node is not None:
        unknown = {child.tag for child in node} - {"reference", "name", "customer", "order", "description"}
        if unknown or node.attrib:
            raise AutomationError("XML metadata contains unsupported fields.")
    node = root.find("material")
    if node is not None and (list(node) or set(node.attrib) - {"type", "thickness", "currency"}):
        raise AutomationError("XML material supports only type, thickness and currency attributes.")
    parts = root.find("parts")
    if parts is not None and (parts.attrib or any(child.tag != "part" for child in parts)):
        raise AutomationError("XML <parts> may contain only <part> elements.")
    allowed_part = {"id", "name", "dxf", "quantity", "material", "thickness", "priority",
                    "allow_rotation", "rotation_step", "rotation_angles", "grain_angle",
                    "tilt_tolerance", "dxf_units"}
    for part in root.findall("./parts/part"):
        if list(part) or set(part.attrib) - allowed_part:
            raise AutomationError(f"Part {part.get('id', '(unknown)')} contains unsupported XML fields.")
    sheets = root.find("sheets")
    if sheets is not None and (sheets.attrib or any(child.tag != "sheet" for child in sheets)):
        raise AutomationError("XML <sheets> may contain only <sheet> elements.")
    allowed_sheet = {"name", "width", "height", "quantity", "material", "thickness", "unit_cost",
                     "additional_cost", "currency", "source"}
    for sheet in root.findall("./sheets/sheet"):
        if set(sheet.attrib) - allowed_sheet:
            raise AutomationError(f"Sheet {sheet.get('name', '(unknown)')} contains unsupported attributes.")
        children = [child.tag for child in sheet]
        if any(tag not in {"polygon", "exclusions"} for tag in children) or children.count("polygon") > 1 or children.count("exclusions") > 1:
            raise AutomationError(f"Sheet {sheet.get('name', '(unknown)')} has unsupported or duplicate geometry elements.")
        exclusions = sheet.find("exclusions")
        if exclusions is not None and (exclusions.attrib or any(child.tag != "polygon" for child in exclusions)):
            raise AutomationError("Sheet exclusions may contain only polygon elements.")
        if any(list(polygon) or polygon.attrib for polygon in sheet.findall("polygon")) or any(
            list(polygon) or polygon.attrib for polygon in sheet.findall("./exclusions/polygon")
        ):
            raise AutomationError("Polygon coordinates must be text content with no attributes or nested elements.")
    nesting = root.find("nesting")
    if nesting is not None and list(nesting):
        raise AutomationError("XML <nesting> must be empty and configured with attributes.")
    optimization = root.find("optimization")
    if optimization is not None and (list(optimization) or set(optimization.attrib) - {"objective", "time_limit_seconds", "target_utilization"}):
        raise AutomationError("Optimization supports objective, time_limit_seconds and target_utilization only.")
    exports = root.find("exports")
    if exports is not None and (list(exports) or set(exports.attrib) - {"formats"}):
        raise AutomationError("XML <exports> supports only the formats attribute.")


def load_xml_job(path: str | Path) -> AutomationJob:
    manifest = Path(path).expanduser().resolve()
    if not manifest.is_file() or manifest.stat().st_size > MAX_MANIFEST_BYTES:
        raise AutomationError(f"XML manifest is missing or exceeds {MAX_MANIFEST_BYTES} bytes: {manifest}")
    data = manifest.read_bytes()
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise AutomationError("DTD and entity declarations are not permitted in job XML.")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise AutomationError(f"Malformed XML job: {exc}") from exc
    if root.tag != "job" or root.get("version") != "1":
        raise AutomationError("XML root must be <job version=\"1\">.")
    if set(root.attrib) != {"version"}:
        raise AutomationError("XML <job> supports only the version attribute.")
    _assert_xml_structure(root)
    meta = root.find("metadata")
    reference = _child_text(meta, "reference")
    if not reference:
        raise AutomationError("XML metadata.reference is required.")
    material_node = root.find("material")
    if material_node is None:
        raise AutomationError("XML <material type=... thickness=...> is required.")
    material = _required(material_node.attrib, "type", "material type")
    thickness = _number(material_node.get("thickness"), "Job thickness", positive=True)
    production = ProductionJob(material=material, thickness=thickness, currency=material_node.get("currency") or "USD")
    parts, sources = [], [manifest]
    for node in root.findall("./parts/part"):
        cad = _path_from_manifest(_required(node.attrib, "dxf"), manifest)
        sources.append(cad)
        row = {"quantity": node.get("quantity"), "material": node.get("material") or material,
               "thickness": node.get("thickness") or thickness, "priority": node.get("priority", 0),
               "dxf_units": node.get("dxf_units", "Millimeters"),
               "allow_rotation": node.get("allow_rotation", "true"),
               "rotation_step": node.get("rotation_step", 15),
               "rotation_angles": node.get("rotation_angles", ""),
               "rotation_intervals": node.get("rotation_intervals", ""),
               "grain_angle": node.get("grain_angle", ""),
               "tilt_tolerance": node.get("tilt_tolerance", 0)}
        parts.append(_load_dxf_part(cad, _required(node.attrib, "id", "part ID"),
                                    node.get("name") or node.get("id", "Part"), row))
    sheets = []
    for node in root.findall("./sheets/sheet"):
        name = node.get("name") or "Stock"
        polygon_node = node.find("polygon")
        if polygon_node is not None:
            outer = _points(polygon_node.text or "", f"Sheet {name} boundary")
        else:
            width = _number(node.get("width"), f"Sheet {name} width", positive=True)
            height = _number(node.get("height"), f"Sheet {name} height", positive=True)
            outer = [(0, 0), (width, 0), (width, height), (0, height)]
        exclusions = [_points(item.text or "", f"Sheet {name} exclusion")
                      for item in node.findall("./exclusions/polygon")]
        sheets.append(Sheet(outer=outer, exclusions=exclusions, name=name,
                            quantity=_whole(node.get("quantity"), f"{name} inventory"),
                            material=node.get("material") or material,
                            thickness=_number(node.get("thickness") or thickness, f"{name} thickness", positive=True),
                            unit_cost=_number(node.get("unit_cost"), f"{name} unit cost", default=0),
                            additional_cost=_number(node.get("additional_cost"), f"{name} additional cost", default=0),
                            currency=node.get("currency") or production.currency,
                            source=node.get("source") or "automation"))
    nesting = root.find("nesting")
    config_values: dict[str, Any] = {"spacing": 1.0}
    if nesting is not None:
        bools = {"common_line_enabled", "common_line_optimization", "parts_in_parts", "continuous_rotation"}
        ints = {"candidate_grid", "max_candidates", "max_rotation_candidates", "random_seed",
                "rotation_refinement_max_evaluations"}
        allowed = set(SolverConfig.__dataclass_fields__)
        unknown = set(nesting.attrib) - allowed
        if unknown:
            raise AutomationError(f"Unsupported nesting option(s): {', '.join(sorted(unknown))}")
        for key, value in nesting.attrib.items():
            config_values[key] = _boolean(value, key) if key in bools else (
                _whole(value, key, minimum=0 if key == "random_seed" else 1) if key in ints else (
                    value if key in {"candidate_strategy", "search_strategy", "common_line_objective"} else _number(value, key)))
    try:
        solver = SolverConfig(**config_values)
    except (TypeError, ValueError) as exc:
        raise AutomationError(f"Invalid nesting options: {exc}") from exc
    optimization = root.find("optimization")
    time_limit = _number(optimization.get("time_limit_seconds") if optimization is not None else None,
                         "Time limit", positive=True, default=1)
    objective = optimization.get("objective", "maximum_utilization") if optimization is not None else "maximum_utilization"
    target_text = optimization.get("target_utilization", "") if optimization is not None else ""
    target = _number(target_text, "Target utilization", positive=True) if target_text else None
    exports_node = root.find("exports")
    default_formats = "dxf,pdf,report_pdf,quote_csv,utilization_json,remnants_json,project"
    formats = (exports_node.get("formats", default_formats) if exports_node is not None else default_formats)
    exports = [item.strip().casefold() for item in formats.split(",") if item.strip()]
    metadata = {key: _child_text(meta, key) for key in ("name", "customer", "order", "description")}
    job = AutomationJob(reference=reference, name=metadata.get("name") or reference, parts=parts,
                        sheets=sheets, production_job=production, solver=solver,
                        time_limit_seconds=time_limit, objective=objective, target_utilization=target,
                        exports=exports, metadata=metadata, manifest_path=manifest,
                        source_paths=list(dict.fromkeys(sources)))
    _validate_job(job)
    return job


def load_automation_job(path: str | Path) -> AutomationJob:
    suffix = Path(path).suffix.casefold()
    if suffix == ".csv":
        return load_csv_job(path)
    if suffix == ".xml":
        return load_xml_job(path)
    raise AutomationError("Job manifest must be .csv or .xml.")


def load_stock_file(path: str | Path) -> list[Sheet]:
    stock_path = Path(path).expanduser().resolve()
    if not stock_path.is_file():
        raise AutomationError(f"Stock inventory file not found: {stock_path}")
    if stock_path.suffix.casefold() == ".json":
        try:
            payload = json.loads(stock_path.read_text(encoding="utf-8"))
            items = payload.get("sheets", []) if isinstance(payload, dict) else payload
            return [Sheet(**item) for item in items]
        except (ValueError, TypeError, KeyError, UnicodeDecodeError) as exc:
            raise AutomationError(f"Invalid stock JSON: {exc}") from exc
    if stock_path.suffix.casefold() == ".csv":
        with stock_path.open("r", newline="", encoding="utf-8-sig") as stream:
            rows = list(csv.DictReader(stream))
        result = []
        for row in rows:
            width, height = _number(row.get("width"), "Stock width", positive=True), _number(row.get("height"), "Stock height", positive=True)
            sheet_id = str(row.get("sheet_id") or "").strip()
            result.append(Sheet(outer=[(0, 0), (width, 0), (width, height), (0, height)],
                                **({"id": sheet_id} if sheet_id else {}),
                                name=str(row.get("name") or "Stock"),
                                quantity=_whole(row.get("quantity"), "Stock quantity"),
                                material=_required(row, "material"),
                                thickness=_number(row.get("thickness"), "Stock thickness", positive=True),
                                unit_cost=_number(row.get("unit_cost"), "Stock cost", default=0),
                                currency=str(row.get("currency") or "USD"),
                                additional_cost=_number(row.get("additional_cost"), "Additional stock cost", default=0)))
        return result
    raise AutomationError("Stock inventory must be .json or .csv.")


def safe_output_path(root: str | Path, relative: str | Path) -> Path:
    base = Path(root).expanduser().resolve()
    child = Path(relative)
    if child.is_absolute():
        raise AutomationError("Generated output paths must be relative to the chosen output directory.")
    resolved = (base / child).resolve()
    if not resolved.is_relative_to(base):
        raise AutomationError(f"Output path escapes its selected folder: {relative}")
    return resolved


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(temporary, path)


def _result_json(job: AutomationJob, result: NestResult, status: str) -> dict[str, Any]:
    return {
        "format": "nestingstudio-automation-result", "version": 1,
        "job_reference": job.reference, "job_name": job.name, "status": status,
        "material": job.production_job.material, "thickness": job.production_job.thickness,
        "unplaced": list(result.unplaced), "summary": result_summary(job.parts, result),
        "parameters": result.parameters, "elapsed_seconds": result.elapsed_seconds,
        "layouts": [{"index": item.index, "sheet_id": item.sheet_id, "name": item.name,
                     "outer": item.outer, "exclusions": item.exclusions,
                     "material": item.material, "thickness": item.thickness}
                    for item in result.layouts],
        "placements": [{"part_id": item.part_id, "part_name": item.part_name,
                         "sheet_id": item.sheet_id, "sheet_index": item.sheet_index,
                         "copy_index": item.copy_index, "rotation": item.rotation,
                         "translation": item.translation, "outer": item.outer, "holes": item.holes,
                         "layer": item.layer, "color": item.color, "dxf_color": item.dxf_color,
                         "hole_layers": item.hole_layers, "hole_colors": item.hole_colors}
                        for item in result.placements],
    }


def _ensure_qt_application():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    global _AUTOMATION_QAPP
    if QApplication.instance() is None:
        _AUTOMATION_QAPP = QApplication([])


def _sheet_utilization(layout, result: NestResult) -> float:
    from shapely.geometry import Polygon as ShapelyPolygon
    stock_area = ShapelyPolygon(layout.outer).area
    part_area = sum(ShapelyPolygon(item.outer, item.holes).area for item in result.placements
                    if item.sheet_index == layout.index)
    return part_area / stock_area if stock_area else 0.0


def _export_outputs(folder: Path, job: AutomationJob, result: NestResult,
                    sheets: list[Sheet], formats: list[str] | None = None) -> list[str]:
    selected = formats if formats is not None else job.exports
    invalid = set(selected) - SUPPORTED_EXPORTS
    if invalid:
        raise AutomationError(f"Unsupported export format(s): {', '.join(sorted(invalid))}")
    folder.mkdir(parents=True, exist_ok=True)
    outputs: list[str] = []
    if set(selected) & {"svg", "png", "jpeg", "pdf", "report_pdf", "cost_quote_pdf"}:
        _ensure_qt_application()

    def target(relative: str) -> Path:
        path = safe_output_path(folder, relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            raise AutomationError(f"Refusing to overwrite existing output: {path}")
        return path

    if "dxf" in selected:
        out = target("nested-layout.dxf")
        export_layout_dxf(out, result.layouts, result.placements, job.parts,
                          CadExportSettings(dxf_version="R2013", drawing_units="Millimeters"))
        outputs.append(str(out))
    for fmt, ext in (("svg", "svg"), ("png", "png"), ("jpeg", "jpg")):
        if fmt not in selected:
            continue
        for layout in result.layouts:
            out = target(f"sheet-{layout.index + 1:03d}.{ext}")
            sheet_placements = [p for p in result.placements if p.sheet_index == layout.index]
            if fmt == "svg":
                export_layout_svg(out, layout, sheet_placements, job.parts, CadExportSettings())
            else:
                export_layout_raster(out, layout, sheet_placements, job.parts, CadExportSettings(),
                                     "JPEG" if fmt == "jpeg" else "PNG")
            outputs.append(str(out))
    if "pdf" in selected:
        _ensure_qt_application()
        out = target("nested-layout.pdf")
        export_layout_pdf(out, result.layouts, result.placements, job.parts,
                          CadExportSettings(page_size="A3", orientation="Landscape"))
        outputs.append(str(out))
    if "report_pdf" in selected:
        _ensure_qt_application()
        out = target("production-report.pdf")
        report = build_production_report(
            project_name=job.name, parts=job.parts, sheets=sheets, result=result,
            job=job.production_job, settings=ProductionReportSettings(
                customer=job.metadata.get("customer", ""), job_number=job.reference,
                production_order=job.metadata.get("order", ""), mode="pre_cut"),
            costing_settings=CostingSettings(),
        )
        export_production_report_pdf(out, report)
        outputs.append(str(out))
    if "quote_csv" in selected:
        out = target("quote.csv")
        export_quote_csv(out, job.parts, result)
        outputs.append(str(out))
    if "cost_quote_csv" in selected or "cost_quote_pdf" in selected:
        quote = calculate_quote(job.parts, result, CostingSettings(), job.production_job, sheets)
        if "cost_quote_csv" in selected:
            out = target("cost-quote.csv")
            export_cost_quote_csv(out, quote)
            outputs.append(str(out))
        if "cost_quote_pdf" in selected:
            _ensure_qt_application()
            out = target("cost-quote.pdf")
            export_cost_quote_pdf(out, quote)
            outputs.append(str(out))
    if "utilization_json" in selected:
        out = target("utilization.json")
        _write_json(out, {"job_reference": job.reference, **result_summary(job.parts, result),
                          "material": job.production_job.material, "thickness": job.production_job.thickness,
                          "per_sheet": [{"sheet_index": layout.index, "sheet_id": layout.sheet_id,
                                         "utilization": _sheet_utilization(layout, result)}
                                        for layout in result.layouts]})
        outputs.append(str(out))
    if "remnants_json" in selected:
        out = target("remnants.json")
        remnants = extract_remnant_sheets(result, sheets)
        _write_json(out, [{"id": sheet.id, "name": sheet.name, "material": sheet.material,
                           "thickness": sheet.thickness, "quantity": sheet.quantity,
                           "outer": sheet.outer, "exclusions": sheet.exclusions}
                          for sheet in remnants])
        outputs.append(str(out))
    if "project" in selected:
        out = target("job.nestproj")
        save_project(out, job.parts, sheets,
                     {"job": asdict(job.production_job), "automation": {
                         "reference": job.reference, "objective": job.objective,
                         "time_limit_seconds": job.time_limit_seconds}}, result)
        outputs.append(str(out))
    result_path = target("job-result.json")
    _write_json(result_path, _result_json(job, result, "completed" if not result.unplaced else "incomplete"))
    outputs.append(str(result_path))
    return outputs


def _rank_candidate(job: AutomationJob, result: NestResult) -> tuple:
    if job.objective in {"fewest_sheets", "balanced"}:
        return (len(result.unplaced), len(result.layouts), -result.utilization)
    return (len(result.unplaced), -result.utilization, len(result.layouts))


def _slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", value.strip()).strip("-_")[:48] or "job"


def _new_attempt_folder(output_root: Path, job: AutomationJob) -> Path:
    output_root.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256((str(job.manifest_path or job.reference) + job.reference).encode("utf-8")).hexdigest()[:8]
    job_root = safe_output_path(output_root, f"{_slug(job.reference)}-{digest}")
    job_root.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, 10000):
        candidate = safe_output_path(job_root, f"attempt-{attempt:03d}")
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            continue
    raise AutomationError("Could not allocate a unique output attempt folder.")


def execute_automation_job(
    job: AutomationJob, output_root: str | Path, *, stock_override: list[Sheet] | None = None,
    formats: list[str] | None = None, cancel: Callable[[], bool] | None = None,
    progress: Progress | None = None, log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run complete independently validated solver passes within a soft time budget."""
    sheets = list(stock_override if stock_override is not None else job.sheets)
    job = replace(job, sheets=sheets)
    selected = list(formats if formats is not None else job.exports)
    _validate_job(job, require_sheets=True)
    folder = _new_attempt_folder(Path(output_root), job)
    started = time.monotonic()
    best: NestResult | None = None
    strategies = [job.solver.search_strategy, "small_first", "randomized", "bottom_left"]
    pass_index = 0
    if log:
        log(f"Job {job.reference}: validating {len(job.parts)} part definition(s) against {len(sheets)} stock type(s).")
    try:
        while pass_index == 0 or time.monotonic() - started < job.time_limit_seconds:
            if cancel and cancel():
                break
            config = replace(job.solver, search_strategy=strategies[pass_index % len(strategies)],
                             random_seed=job.solver.random_seed + pass_index)
            candidate = nest_parts(job.parts, sheets, config,
                                   progress=lambda c, t, m: progress(c, t, m) if progress else None,
                                   cancel=cancel, job=job.production_job)
            pass_index += 1
            if not (cancel and cancel()) and not candidate.unplaced and validate_candidate(
                job.parts, sheets, candidate, config, job.production_job
            ):
                if best is None or _rank_candidate(job, candidate) < _rank_candidate(job, best):
                    best = candidate
                    if log:
                        log(f"Job {job.reference}: retained complete candidate {pass_index}; "
                            f"{candidate.utilization:.2%} utilization, {len(candidate.layouts)} sheet(s).")
                    if job.target_utilization is not None and candidate.utilization >= job.target_utilization:
                        break
            elif log:
                log(f"Job {job.reference}: candidate {pass_index} was incomplete or failed validation.")
        if best is None:
            status = "stopped" if cancel and cancel() else "incomplete"
            result = NestResult(unplaced=[part.name for part in job.parts], parameters={"status": status})
            message = "Stopped before finding a complete valid nest." if status == "stopped" else (
                "No complete valid nest was found with the available inventory.")
            _write_json(safe_output_path(folder, "job-result.json"), _result_json(job, result, status))
            _write_json(safe_output_path(folder, "error.json"), {"job_reference": job.reference,
                                                                    "status": status, "error": message})
            return {"status": status, "error": message, "output_dir": str(folder),
                    "result": result, "exports": [], "passes": pass_index}
        best.elapsed_seconds = time.monotonic() - started
        best.parameters.update({"optimization_objective": job.objective, "optimization_passes": pass_index,
                                "configured_time_limit_seconds": job.time_limit_seconds,
                                "time_limit_is_soft_one_complete_pass": True})
        if cancel and cancel():
            _write_json(safe_output_path(folder, "job-result.json"), _result_json(job, best, "stopped"))
            return {"status": "stopped", "error": "Cancelled after a valid candidate was found.",
                    "output_dir": str(folder), "result": best, "exports": [], "passes": pass_index}
        outputs = _export_outputs(folder, job, best, sheets, selected)
        return {"status": "completed", "output_dir": str(folder), "result": best,
                "exports": outputs, "passes": pass_index}
    except Exception as exc:
        _write_json(safe_output_path(folder, "error.json"),
                    {"job_reference": job.reference, "status": "failed", "error": str(exc)})
        raise


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                h.update(block)
    except OSError:
        h.update(str(path).encode("utf-8"))
    return h.hexdigest()


def _save_batch_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    _write_json(temporary, state)
    os.replace(temporary, path)


def _append_log(path: Path, message: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")


def run_batch(
    manifests: list[str | Path], output_root: str | Path, *,
    stock_override: list[Sheet] | None = None, retry_failed: bool = False,
    time_limit_seconds: float | None = None, formats: list[str] | None = None,
    cancel: Callable[[], bool] | None = None,
    on_update: Callable[[dict[str, Any]], None] | None = None,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run a sequential persistent job queue; completed jobs resume without overwrite."""
    root = Path(output_root).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    state_path = safe_output_path(root, ".nestingstudio/batch-state.json")
    log_path = safe_output_path(root, ".nestingstudio/batch.log")

    def emit_log(message: str):
        _append_log(log_path, str(message))
        if log:
            log(str(message))
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if state.get("format") != "nestingstudio-batch-state" or not isinstance(state.get("jobs"), dict):
                raise AutomationError(f"Unrecognized batch state file: {state_path}")
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise AutomationError(f"Malformed batch state file: {exc}") from exc
    else:
        state = {"format": "nestingstudio-batch-state", "version": 1, "jobs": {}}
    paths, seen = [], set()
    for value in manifests:
        path = Path(value).expanduser().resolve()
        if str(path).casefold() in seen:
            raise AutomationError(f"Duplicate manifest in batch queue: {path}")
        seen.add(str(path).casefold())
        paths.append(path)
    records: list[dict[str, Any]] = []
    stopped = False
    for index, manifest in enumerate(paths):
        if cancel and cancel():
            stopped = True
            records.extend({"manifest": str(item), "status": "pending", "progress": 0} for item in paths[index:])
            break
        key = None
        try:
            job = load_automation_job(manifest)
            if time_limit_seconds is not None:
                job.time_limit_seconds = _number(time_limit_seconds, "Batch time limit", positive=True)
            if formats is not None:
                job.exports = list(formats)
                _validate_job(job)
            digest = hashlib.sha256()
            for source in job.source_paths:
                digest.update(str(source).encode("utf-8"))
                digest.update(bytes.fromhex(_digest(source)))
            fingerprint = digest.hexdigest()
            key = str(manifest) + "|" + fingerprint
            prior = state["jobs"].get(key)
            if prior and prior.get("status") == "completed":
                record = {**prior, "status": "completed (resumed)"}
                records.append(record)
                if on_update:
                    on_update(record)
                continue
            if prior and prior.get("status") == "failed" and not retry_failed:
                record = {**prior, "status": "failed (retry disabled)"}
                records.append(record)
                if on_update:
                    on_update(record)
                continue
            record = {"manifest": str(manifest), "job_reference": job.reference,
                      "fingerprint": fingerprint, "status": "running", "progress": 0,
                      "attempts": int((prior or {}).get("attempts", 0)) + 1, "updated_at": time.time()}
            state["jobs"][key] = record
            _save_batch_state(state_path, state)
            if on_update:
                on_update(dict(record))
            emit_log(f"Starting batch item {index + 1}/{len(paths)}: {job.reference}")

            def update_progress(current: int, total: int, message: str):
                record["progress"] = int(100 * current / total) if total else 0
                record["message"] = str(message)
                record["updated_at"] = time.time()
                if on_update:
                    on_update(dict(record))

            result = execute_automation_job(job, root, stock_override=stock_override,
                                            cancel=cancel, progress=update_progress, log=emit_log)
            record.update({"status": result["status"], "progress": 100 if result["status"] == "completed" else record["progress"],
                           "output_dir": result.get("output_dir"), "error": result.get("error"),
                           "passes": result.get("passes"), "updated_at": time.time()})
            state["jobs"][key] = record
            _save_batch_state(state_path, state)
            records.append(dict(record))
            if on_update:
                on_update(dict(record))
            emit_log(f"Job {job.reference}: {record['status']} — {record.get('output_dir', '')}")
            if result["status"] == "stopped":
                stopped = True
                records.extend({"manifest": str(item), "status": "pending", "progress": 0}
                               for item in paths[index + 1:])
                break
        except Exception as exc:
            if key is None:
                key = str(manifest) + "|" + _digest(manifest)
            existing_key = next((item for item in state["jobs"] if item.startswith(str(manifest) + "|")), key)
            record = state["jobs"].get(existing_key, {"manifest": str(manifest), "attempts": 1})
            if record.get("status") == "failed" and not retry_failed:
                record["status"] = "failed (retry disabled)"
                record["updated_at"] = time.time()
                state["jobs"][existing_key] = record
                _save_batch_state(state_path, state)
                records.append(dict(record))
                if on_update:
                    on_update(dict(record))
                continue
            record.update({"manifest": str(manifest), "status": "failed", "progress": 0,
                           "error": str(exc), "updated_at": time.time()})
            state["jobs"][existing_key] = record
            _save_batch_state(state_path, state)
            records.append(dict(record))
            if on_update:
                on_update(dict(record))
            emit_log(f"Job {manifest} failed: {exc}")
    return {"state_file": str(state_path), "log_file": str(log_path), "jobs": records, "stopped": stopped,
            "completed": sum(str(item.get("status", "")).startswith("completed") for item in records),
            "failed": sum(str(item.get("status", "")).startswith("failed") or item.get("status") == "incomplete" for item in records),
            "pending": sum(item.get("status") == "pending" for item in records)}
