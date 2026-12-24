"""Bounded, inventory-aware automatic sheet stock selection."""

from __future__ import annotations

import time
from dataclasses import dataclass
from functools import lru_cache
from typing import Callable

from shapely import affinity

from .geometry import centroid
from .geometry import polygon_to_shapely
from .models import NestResult, Part, ProductionJob, Sheet, validate_job_compatibility
from .nesting import SolverConfig, _rotations, _sheet_geometry, _sheet_geometry_cached, nest_parts
from .progressive import validate_candidate
from .repeated import RepeatedSearchOptions, analyze_repeated_layouts, optimize_repeated_layouts

OBJECTIVES = ("minimum_waste", "minimum_cost", "balanced")


def _loop_key(points):
    return tuple((float(x), float(y)) for x, y in points)


@lru_cache(maxsize=4096)
def _usable_area_cached(outer, exclusions, edge_margin):
    try:
        sheet = Sheet(outer=list(outer), exclusions=[list(loop) for loop in exclusions])
        return _sheet_geometry(sheet, edge_margin).area
    except (ValueError, TypeError):
        return 0.0


@lru_cache(maxsize=16384)
def _bbox_fits(part_outer, part_holes, sheet_outer, sheet_exclusions, angles, edge_margin):
    """Conservative cached necessary fit test; exact polygon checks remain in nest_parts."""
    try:
        usable = _sheet_geometry(Sheet(
            outer=list(sheet_outer), exclusions=[list(loop) for loop in sheet_exclusions]
        ), edge_margin)
        sx0, sy0, sx1, sy1 = usable.bounds
        source = polygon_to_shapely(list(part_outer), [list(loop) for loop in part_holes])
        origin = centroid(list(part_outer))
        for angle in angles:
            rotated = affinity.rotate(source, angle, origin=origin, use_radians=False)
            px0, py0, px1, py1 = rotated.bounds
            if px1 - px0 <= sx1 - sx0 + 1e-9 and py1 - py0 <= sy1 - sy0 + 1e-9:
                return True
        return False
    except (ValueError, TypeError):
        return False


def _combination_can_fit(
    parts: list[Part], sheets: list[Sheet], config: SolverConfig, require_complete: bool,
) -> bool:
    usable_area = sum(_usable_area_cached(
        _loop_key(sheet.outer), tuple(_loop_key(loop) for loop in sheet.exclusions), config.edge_margin
    ) * sheet.quantity for sheet in sheets)
    required_area = sum(float(part.metrics()["area"]) * max(0, part.quantity) for part in parts)
    if require_complete and required_area > usable_area + max(1e-7, config.geometry_tolerance) * max(1.0, usable_area):
        return False
    fit_types = []
    for sheet in sheets:
        sheet_key = (_loop_key(sheet.outer), tuple(_loop_key(loop) for loop in sheet.exclusions))
        if sheet_key in fit_types:
            continue
        fit_types.append(sheet_key)
    fits = []
    for part in parts:
        angles = tuple(_rotations(part, config.rotation_step, config.max_rotation_candidates))
        fits.append(any(_bbox_fits(
            _loop_key(part.outer), tuple(_loop_key(loop) for loop in part.holes),
            outer, exclusions, angles, config.edge_margin,
        ) for outer, exclusions in fit_types))
    return all(fits) if require_complete else any(fits)


@dataclass(frozen=True)
class StockSelectionOptions:
    objective: str = "minimum_waste"
    prefer_remnants: bool = False
    max_combinations: int | None = None
    time_limit_seconds: float = 30.0
    random_seed: int = 0
    repeated_mode: str = "maximum_efficiency"
    repeat_preference: float = 50.0
    iterations_per_combination: int = 2


def _combination_counts(sheets: list[Sheet], maximum: int | None = None):
    """Yield count vectors by increasing sheet count, category-safe and inventory-bounded."""
    yielded = 0
    categories: dict[tuple, list[int]] = {}
    for index, sheet in enumerate(sheets):
        categories.setdefault((sheet.material.strip().casefold(), round(sheet.thickness, 6)), []).append(index)
    for indices in categories.values():
        stock = [sheets[index] for index in indices]
        capacities = [max(0, int(sheet.quantity)) for sheet in stock]

        def compositions(total: int, position: int = 0, prefix: tuple[int, ...] = ()):
            if position == len(capacities) - 1:
                if 0 <= total <= capacities[position]:
                    yield prefix + (total,)
                return
            for count in range(min(capacities[position], total) + 1):
                yield from compositions(total - count, position + 1, prefix + (count,))

        for total in range(1, sum(capacities) + 1):
            for local_counts in compositions(total):
                counts = [0] * len(sheets)
                for index, count in zip(indices, local_counts):
                    counts[index] = count
                yield tuple(counts)
                yielded += 1
                if maximum is not None and yielded >= maximum:
                    return


def _metrics(result: NestResult, catalog: list[Sheet], config: SolverConfig, job: ProductionJob):
    by_id = {sheet.id: sheet for sheet in catalog}
    used: dict[str, int] = {}
    area = usable_area = waste = material_cost = purchase_cost = 0.0
    all_priced = True
    rates = job.exchange_rates
    for layout in result.layouts:
        sheet = by_id[layout.sheet_id]
        used[sheet.id] = used.get(sheet.id, 0) + 1
        gross = polygon_to_shapely(sheet.outer).area
        area += gross
        usable_area += _sheet_geometry(sheet, config.edge_margin).area
        placed = sum(
            polygon_to_shapely(p.outer, p.holes).area
            for p in result.placements if p.sheet_index == layout.index
        )
        waste += max(0.0, gross - placed)
        rate = rates.get(sheet.currency)
        if sheet.unit_cost > 0 or sheet.additional_cost > 0:
            if rate is None:
                all_priced = False
            else:
                material_cost += sheet.unit_cost * rate
                purchase_cost += sheet.additional_cost * rate
        elif not sheet.source.startswith("remnant"):
            all_priced = False
    placed_area = sum(polygon_to_shapely(p.outer, p.holes).area for p in result.placements)
    categories = {(by_id[key].material.strip().casefold(), round(by_id[key].thickness, 6)) for key in used}
    comparable_catalog = [sheet for sheet in catalog
                         if (sheet.material.strip().casefold(), round(sheet.thickness, 6)) in categories]
    catalog_area = sum(
        polygon_to_shapely(sheet.outer).area * max(0, sheet.quantity)
        for sheet in comparable_catalog
    )
    catalog_price_complete = all(
        sheet.currency in rates and (sheet.unit_cost > 0 or sheet.source.startswith("remnant"))
        for sheet in comparable_catalog
    )
    catalog_price = sum(
        (sheet.unit_cost + sheet.additional_cost) * max(0, sheet.quantity) * rates[sheet.currency]
        for sheet in comparable_catalog
    ) if catalog_price_complete else None
    overhead = (material_cost + purchase_cost) * job.purchasing_overhead_percent / 100.0
    total_cost = (material_cost + purchase_cost + overhead) if all_priced else None
    return {
        "used_quantities": used,
        "stock_area": area,
        "placed_area": placed_area,
        "waste_area": waste,
        "utilization": placed_area / usable_area if usable_area else 0.0,
        "cost": total_cost,
        "material_cost": material_cost if all_priced else None,
        "additional_cost": purchase_cost if all_priced else None,
        "purchasing_overhead": overhead if all_priced else None,
        "currency": job.currency,
        "all_stock_priced": all_priced,
        "remnant_sheets": sum(count for key, count in used.items() if by_id[key].source.startswith("remnant")),
        "catalog_area": catalog_area,
        "catalog_price": catalog_price,
    }


def _rank(result: NestResult, objective: str, prefer_remnants: bool):
    m = result.parameters["stock_selection"]
    complete = not result.unplaced
    remnant_tiebreak = -m["remnant_sheets"] if prefer_remnants else 0
    # Every complete plan outranks an incomplete one. Partial results are diagnostic only.
    prefix = (0 if complete else 1, len(result.unplaced))
    if objective == "minimum_cost":
        if m["cost"] is not None:
            return (*prefix, remnant_tiebreak, m["cost"], m["waste_area"], len(result.layouts))
        return (*prefix, remnant_tiebreak, m["waste_area"], len(result.layouts), float("inf"))
    if objective == "balanced":
        waste_term = m["waste_area"] / max(1.0, m["catalog_area"])
        if m["cost"] is None or m["catalog_price"] is None:
            return (*prefix, remnant_tiebreak, waste_term, len(result.layouts))
        cost_term = m["cost"] / max(1e-12, m["catalog_price"])
        return (*prefix, remnant_tiebreak, 0.5 * cost_term + 0.5 * waste_term, len(result.layouts))
    return (*prefix, remnant_tiebreak, m["waste_area"], len(result.layouts))


def select_stock(
    parts: list[Part], catalog: list[Sheet], config: SolverConfig | None = None,
    options: StockSelectionOptions | None = None, *, job: ProductionJob | None = None,
    cancel: Callable[[], bool] | None = None,
    progress: Callable[[int, int, str], None] | None = None,
) -> NestResult:
    """Search actual bounded inventory subsets and return the best validated nest."""
    config = config or SolverConfig()
    options = options or StockSelectionOptions()
    if options.objective not in OBJECTIVES:
        raise ValueError(f"Unknown stock-selection objective: {options.objective}")
    job = validate_job_compatibility(parts, [], job)
    compatible_catalog = [sheet for sheet in catalog
                          if sheet.material.strip().casefold() == job.material.strip().casefold()
                          and abs(sheet.thickness - job.thickness) <= 1e-6]
    possible_catalog = []
    pruned_stock_types = 0
    for sheet in compatible_catalog:
        if _combination_can_fit(parts, [Sheet(**{**sheet.__dict__, "quantity": 1})], config, False):
            possible_catalog.append(sheet)
        else:
            pruned_stock_types += 1
    compatible_catalog = possible_catalog
    started = time.monotonic()
    deadline = started + max(0.01, options.time_limit_seconds)
    best = None
    best_rank = None
    best_stock: list[Sheet] = []
    explored = 0
    considered = 0
    pruned = 0
    for counts in _combination_counts(compatible_catalog, options.max_combinations):
        considered += 1
        if cancel and cancel():
            break
        if time.monotonic() >= deadline:
            break
        subset = [Sheet(**{**sheet.__dict__, "quantity": count}) for sheet, count in zip(compatible_catalog, counts) if count]
        if not _combination_can_fit(parts, subset, config, best is not None and not best.unplaced):
            pruned += 1
            continue
        remaining = max(0.01, deadline - time.monotonic())
        candidate_seed = options.random_seed + considered - 1
        run_config = SolverConfig(**{**config.__dict__, "random_seed": candidate_seed})
        if options.repeated_mode == "maximum_efficiency" and options.iterations_per_combination <= 1:
            result = nest_parts(
                parts, subset, run_config, cancel=cancel,
                checkpoint=lambda: time.monotonic() < deadline and not (cancel and cancel()),
                job=job,
            )
        else:
            result = optimize_repeated_layouts(parts, subset, run_config, RepeatedSearchOptions(
                mode=options.repeated_mode, repeat_preference=options.repeat_preference,
                max_iterations=max(1, options.iterations_per_combination),
                time_limit_seconds=remaining, random_seed=candidate_seed,
            ), cancel=cancel, job=job)
        explored += 1
        if not validate_candidate(parts, subset, result, config, job):
            continue
        result.parameters["stock_selection"] = _metrics(result, compatible_catalog, config, job)
        result.parameters["stock_selection"].update({
            "objective": options.objective,
            "prefer_remnants": options.prefer_remnants,
            "complete": not result.unplaced,
        })
        result.parameters["stock_selection"]["recommendations"] = [
            {"sheet_id": sheet.id, "name": sheet.name, "quantity": result.parameters["stock_selection"]["used_quantities"].get(sheet.id, 0)}
            for sheet in compatible_catalog if result.parameters["stock_selection"]["used_quantities"].get(sheet.id, 0)
        ]
        rank = _rank(result, options.objective, options.prefer_remnants)
        if best is None or rank < best_rank:
            best, best_rank = result, rank
            best_stock = subset
        if progress:
            progress(explored + pruned, options.max_combinations or 0,
                     f"Evaluated {explored} and pruned {pruned} stock combination(s)")
    if best is None:
        best = nest_parts(parts, [], config, cancel=cancel, job=job)
        best.parameters["stock_selection"] = {
            "objective": options.objective, "complete": False, "used_quantities": {},
            "stock_area": 0.0, "placed_area": 0.0, "waste_area": 0.0,
            "utilization": 0.0, "cost": None, "all_stock_priced": False, "remnant_sheets": 0,
            "recommendations": [],
        }
    best.parameters["stock_selection"].update({
        "explored_combinations": considered,
        "solver_calls": explored,
        "elapsed_seconds": time.monotonic() - started,
        "time_limit_seconds": options.time_limit_seconds,
        "time_limit_reached": time.monotonic() >= deadline,
        "search_bounded": True,
        "pruned_combinations": pruned,
        "pruned_stock_types": pruned_stock_types,
        "fit_cache": {"hits": _bbox_fits.cache_info().hits, "misses": _bbox_fits.cache_info().misses},
        "sheet_geometry_cache": {
            "hits": _sheet_geometry_cached.cache_info().hits,
            "misses": _sheet_geometry_cached.cache_info().misses,
        },
    })
    if best.placed_count and "repeat_analysis" not in best.parameters:
        best.parameters["repeat_analysis"] = analyze_repeated_layouts(best, parts, best_stock, config)
    return best
