"""Versioned JSON project persistence for the desktop shell."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import LayoutSheet, NestResult, Part, Placement, ProductionJob, Sheet


PROJECT_VERSION = 3


def _points(value: list[list[float]] | list[tuple[float, float]]) -> list[tuple[float, float]]:
    return [(float(x), float(y)) for x, y in value]


def _part_dict(part: Part) -> dict[str, Any]:
    return {
        "id": part.id,
        "name": part.name,
        "outer": part.outer,
        "holes": part.holes,
        "quantity": part.quantity,
        "rotation_step": part.rotation_step,
        "allow_rotation": part.allow_rotation,
        "grain_angle": part.grain_angle,
        "tilt_tolerance": part.tilt_tolerance,
        "priority": part.priority,
        "layer": part.layer,
        "color": part.color,
        "dxf_color": part.dxf_color,
        "source": part.source,
        "rotation_angles": part.rotation_angles,
        "rotation_intervals": part.rotation_intervals,
        "hole_layers": part.hole_layers,
        "hole_colors": part.hole_colors,
        "material": part.material,
        "thickness": part.thickness,
        "curve_sources": part.curve_sources,
        "curve_metrics": part.curve_metrics,
        "curve_error_bound": part.curve_error_bound,
        "source_units": part.source_units,
    }


def _sheet_dict(sheet: Sheet) -> dict[str, Any]:
    return {
        "id": sheet.id,
        "name": sheet.name,
        "outer": sheet.outer,
        "exclusions": sheet.exclusions,
        "quantity": sheet.quantity,
        "material": sheet.material,
        "thickness": sheet.thickness,
        "unit_cost": sheet.unit_cost,
        "currency": sheet.currency,
        "additional_cost": sheet.additional_cost,
        "source": sheet.source,
    }


def _result_dict(result: NestResult | None) -> dict[str, Any] | None:
    if result is None:
        return None
    return {
        "placements": [
            {
                "part_id": item.part_id,
                "part_name": item.part_name,
                "sheet_id": item.sheet_id,
                "sheet_index": item.sheet_index,
                "copy_index": item.copy_index,
                "rotation": item.rotation,
                "translation": item.translation,
                "outer": item.outer,
                "holes": item.holes,
                "layer": item.layer,
                "color": item.color,
                "dxf_color": item.dxf_color,
                "hole_layers": item.hole_layers,
                "hole_colors": item.hole_colors,
            }
            for item in result.placements
        ],
        "layouts": [
            {
                "index": item.index,
                "sheet_id": item.sheet_id,
                "name": item.name,
                "outer": item.outer,
                "exclusions": item.exclusions,
                "material": item.material,
                "thickness": item.thickness,
                "unit_cost": item.unit_cost,
                "currency": item.currency,
                "additional_cost": item.additional_cost,
            }
            for item in result.layouts
        ],
        "unplaced": result.unplaced,
        "utilization": result.utilization,
        "parameters": result.parameters,
        "elapsed_seconds": result.elapsed_seconds,
        "created_at": result.created_at,
    }


def nest_result_to_dict(result: NestResult) -> dict[str, Any]:
    """Public project-safe representation used for candidate history."""

    return _result_dict(result) or {}


def nest_result_from_dict(result_payload: dict[str, Any] | None) -> NestResult | None:
    if not result_payload:
        return None
    return NestResult(
        placements=[Placement(
            part_id=item["part_id"],
            part_name=item["part_name"],
            sheet_id=item["sheet_id"],
            sheet_index=int(item["sheet_index"]),
            copy_index=int(item["copy_index"]),
            rotation=float(item["rotation"]),
            translation=tuple(item["translation"]),
            outer=_points(item["outer"]),
            holes=[_points(hole) for hole in item.get("holes", [])],
            layer=item.get("layer", "CUT"),
            color=item.get("color", "#45B7D1"),
            dxf_color=item.get("dxf_color"),
            hole_layers=list(item.get("hole_layers", [])),
            hole_colors=list(item.get("hole_colors", [])),
        ) for item in result_payload.get("placements", [])],
        layouts=[LayoutSheet(
            index=int(item["index"]),
            sheet_id=item["sheet_id"],
            name=item["name"],
            outer=_points(item["outer"]),
            exclusions=[_points(exclusion) for exclusion in item.get("exclusions", [])],
            material=item.get("material", "Generic"),
            thickness=float(item.get("thickness", 1.0)),
            unit_cost=float(item.get("unit_cost", 0.0)),
            currency=item.get("currency", "USD"),
            additional_cost=float(item.get("additional_cost", 0.0)),
        ) for item in result_payload.get("layouts", [])],
        unplaced=list(result_payload.get("unplaced", [])),
        utilization=float(result_payload.get("utilization", 0.0)),
        parameters=dict(result_payload.get("parameters", {})),
        elapsed_seconds=float(result_payload.get("elapsed_seconds", 0.0)),
        created_at=result_payload.get("created_at", ""),
    )


def save_project(path: str | Path, parts: list[Part], sheets: list[Sheet], settings: dict[str, Any], result: NestResult | None = None) -> Path:
    output = Path(path)
    stored_settings = dict(settings)
    if "job" not in stored_settings:
        first_part = parts[0] if parts else None
        first_sheet = sheets[0] if sheets else None
        stored_settings["job"] = ProductionJob(
            material=first_part.material if first_part else first_sheet.material if first_sheet else "Generic",
            thickness=first_part.thickness if first_part else first_sheet.thickness if first_sheet else 1.0,
        ).__dict__
    payload = {
        "format": "nestingstudio-project",
        "version": PROJECT_VERSION,
        "parts": [_part_dict(part) for part in parts],
        "sheets": [_sheet_dict(sheet) for sheet in sheets],
        "settings": stored_settings,
        "result": _result_dict(result),
    }
    output.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return output


def load_project(path: str | Path) -> tuple[list[Part], list[Sheet], dict[str, Any], NestResult | None]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if payload.get("format") != "nestingstudio-project":
        raise ValueError("Not a NestingStudio project file")
    version = int(payload.get("version", 0))
    if version > PROJECT_VERSION:
        raise ValueError(f"Project version {version} is newer than this application")
    settings = dict(payload.get("settings", {}))
    legacy_parts = payload.get("parts", [])
    legacy_sheets = payload.get("sheets", [])
    job_values = settings.get("job", {})
    if not isinstance(job_values, dict):
        job_values = {}
    inferred_material = job_values.get("material") or next(
        (item.get("material") for item in legacy_parts if item.get("material")),
        next((item.get("material") for item in legacy_sheets if item.get("material")), "Generic"),
    )
    inferred_thickness = job_values.get("thickness") or next(
        (item.get("thickness") for item in legacy_parts if item.get("thickness")),
        next((item.get("thickness") for item in legacy_sheets if item.get("thickness")), 1.0),
    )
    # Merge defaults into partial job records too; older projects may already
    # contain a job object without the manufacturing fields introduced later.
    settings["job"] = {
        "material": inferred_material,
        "thickness": inferred_thickness,
        "currency": "USD",
        "exchange_rates": {"USD": 1.0},
        "purchasing_overhead_percent": 0.0,
        **(job_values if isinstance(job_values, dict) else {}),
    }
    if not isinstance(settings.get("migration"), dict):
        settings["migration"] = {}
    if version < 3:
        settings["migration"].update({"from_version": version, "to_version": 3,
                                      "material_defaults_inferred": True})
    parts = [Part(
        id=item.get("id", ""),
        name=item.get("name", "Part"),
        outer=_points(item.get("outer", [])),
        holes=[_points(hole) for hole in item.get("holes", [])],
        quantity=int(item.get("quantity", 1)),
        rotation_step=float(item.get("rotation_step", 15.0)),
        allow_rotation=bool(item.get("allow_rotation", True)),
        grain_angle=item.get("grain_angle"),
        tilt_tolerance=float(item.get("tilt_tolerance", 0.0)),
        priority=int(item.get("priority", 0)),
        layer=item.get("layer", "CUT"),
        color=item.get("color", "#45B7D1"),
        dxf_color=item.get("dxf_color"),
        source=item.get("source", "project"),
        rotation_angles=[float(angle) for angle in (item.get("rotation_angles") or [])] or None,
        rotation_intervals=[(float(span[0]), float(span[1])) for span in (item.get("rotation_intervals") or [])] or None,
        hole_layers=list(item.get("hole_layers", [])),
        hole_colors=list(item.get("hole_colors", [])),
        material=item.get("material", inferred_material),
        thickness=float(item.get("thickness", inferred_thickness)),
        curve_sources=list(item.get("curve_sources", [])),
        curve_metrics=list(item.get("curve_metrics", [])),
        curve_error_bound=float(item.get("curve_error_bound", 0.0)),
        source_units=item.get("source_units", "Unitless (assumed mm)"),
    ) for item in payload.get("parts", [])]
    sheets = [Sheet(
        id=item.get("id", ""),
        name=item.get("name", "Sheet"),
        outer=_points(item.get("outer", [])),
        exclusions=[_points(exclusion) for exclusion in item.get("exclusions", [])],
        quantity=int(item.get("quantity", 1)),
        material=item.get("material", inferred_material),
        thickness=float(item.get("thickness", inferred_thickness)),
        unit_cost=float(item.get("unit_cost", 0.0)),
        source=item.get("source", "project"),
        currency=item.get("currency", "USD"),
        additional_cost=float(item.get("additional_cost", 0.0)),
    ) for item in payload.get("sheets", [])]
    result = nest_result_from_dict(payload.get("result"))
    return parts, sheets, settings, result

