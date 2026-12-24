"""Manufacturing metrics and CSV quote output."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Iterable

from .geometry import loops_metrics, polygon_area
from .models import NestResult, Part


def part_rows(parts: Iterable[Part]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for part in parts:
        metrics = part.metrics()
        rows.append({
            "id": part.id,
            "name": part.name,
            "quantity": part.quantity,
            "area": metrics["area"],
            "cut_length": metrics["cut_length"],
            "pierces": metrics["pierces"],
            "layer": part.layer,
            "priority": part.priority,
        })
    return rows


def result_summary(parts: Iterable[Part], result: NestResult | None) -> dict[str, object]:
    parts = list(parts)
    if result is None:
        return {
            "part_area": 0.0,
            "cut_length": 0.0,
            "pierces": 0,
            "placed_count": 0,
            "unplaced_count": 0,
            "sheet_count": 0,
            "utilization": 0.0,
        }
    by_id = {part.id: part for part in parts}
    part_area = 0.0
    cut_length = 0.0
    pierces = 0
    for placement in result.placements:
        part = by_id.get(placement.part_id)
        if part:
            metrics = part.metrics()
            part_area += float(metrics["area"])
            cut_length += float(metrics["cut_length"])
            pierces += int(metrics["pierces"])
        else:
            metrics = loops_metrics(placement.outer, placement.holes)
            part_area += float(metrics["area"])
            cut_length += float(metrics["cut_length"])
            pierces += int(metrics["pierces"])
    analysis = result.parameters.get("common_line_analysis", {})
    optimization = result.parameters.get("common_line_optimization_result", {})
    shared_length = float(analysis.get("shared_length", 0.0)) if analysis.get("enabled") else 0.0
    estimated_pierce_savings = int(analysis.get("estimated_pierce_savings", 0)) if analysis.get("enabled") else 0
    stock = result.parameters.get("stock_selection", {})
    summary = {
        "part_area": part_area,
        "cut_length": max(0.0, cut_length - shared_length),
        "baseline_cut_length": cut_length,
        "common_line_length": shared_length,
        "estimated_cut_length_savings": shared_length,
        "pierces": max(0, pierces - estimated_pierce_savings),
        "baseline_pierces": pierces,
        "estimated_pierce_savings": estimated_pierce_savings,
        "common_line_optimization": optimization,
        "placed_count": result.placed_count,
        "unplaced_count": len(result.unplaced),
        "sheet_count": len(result.layouts),
        "utilization": result.utilization,
    }
    if stock:
        summary.update({
            "stock_cost": stock.get("cost"),
            "stock_currency": stock.get("currency"),
            "stock_additional_cost": stock.get("additional_cost"),
            "stock_purchasing_overhead": stock.get("purchasing_overhead"),
            "stock_waste_area": stock.get("waste_area"),
            "stock_quantities": stock.get("used_quantities", {}),
        })
    return summary


def export_quote_csv(path: str | Path, parts: Iterable[Part], result: NestResult | None = None) -> Path:
    output = Path(path)
    rows = part_rows(parts)
    if result is not None:
        placed_by_part: dict[str, int] = {}
        for placement in result.placements:
            placed_by_part[placement.part_id] = placed_by_part.get(placement.part_id, 0) + 1
        for row in rows:
            row["placed"] = placed_by_part.get(str(row["id"]), 0)
            row["unplaced"] = max(0, int(row["quantity"]) - int(row["placed"]))
    else:
        for row in rows:
            row["placed"] = 0
            row["unplaced"] = row["quantity"]
    fieldnames = ["id", "name", "quantity", "placed", "unplaced", "area", "cut_length", "pierces", "layer", "priority"]
    with output.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return output

