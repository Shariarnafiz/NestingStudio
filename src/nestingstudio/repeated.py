"""Repeated cutting-layout fingerprints, metrics, ranking, and search."""

from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Callable

from .geometry import polygon_to_shapely
from .models import LayoutSheet, NestResult, Part, Placement, ProductionJob, Sheet
from .nesting import SolverConfig, _sheet_geometry, nest_parts


REPEAT_MODES = ("maximum_efficiency", "balanced_repeats", "prefer_repeats")


@dataclass(frozen=True)
class RepeatedSearchOptions:
    mode: str = "maximum_efficiency"
    repeat_preference: float = 50.0
    max_iterations: int = 4
    time_limit_seconds: float | None = None
    random_seed: int = 0


def _canonical_loop(points, origin_x: float, origin_y: float) -> tuple:
    ring = [(round(float(x) - origin_x, 7), round(float(y) - origin_y, 7)) for x, y in points]
    if len(ring) > 1 and ring[0] == ring[-1]:
        ring.pop()
    if not ring:
        return ()

    def minimum_rotation(sequence: tuple) -> tuple:
        # Booth's least-rotation algorithm avoids materializing O(n^2) cyclic
        # tuples for high-vertex imported CAD contours.
        count = len(sequence)
        first, second, matched = 0, 1, 0
        while first < count and second < count and matched < count:
            left = sequence[(first + matched) % count]
            right = sequence[(second + matched) % count]
            if left == right:
                matched += 1
                continue
            if left > right:
                first += matched + 1
                if first == second:
                    first += 1
            else:
                second += matched + 1
                if first == second:
                    second += 1
            matched = 0
        start = min(first, second)
        return sequence[start:] + sequence[:start]

    forward = tuple(ring)
    reverse = tuple(reversed(ring))
    return min(minimum_rotation(forward), minimum_rotation(reverse))


def _sheet_signature(sheet: Sheet) -> tuple:
    min_x = min(x for x, _y in sheet.outer)
    min_y = min(y for _x, y in sheet.outer)
    return (
        str(sheet.material).strip().casefold(),
        round(float(sheet.thickness), 7),
        _canonical_loop(sheet.outer, min_x, min_y),
        tuple(sorted(_canonical_loop(loop, min_x, min_y) for loop in sheet.exclusions)),
    )


def layout_fingerprint(
    result: NestResult,
    layout_index: int,
    parts: list[Part],
    sheets: list[Sheet],
    config: SolverConfig,
) -> str:
    """Hash a translation-relative cutting pattern plus its stock/constraints.

    Copy indices, sheet IDs, labels, and solver strategy are intentionally left
    out: they do not change the machining program. Part IDs, transforms, tool
    metadata, source constraints, stock geometry, and process clearance do.
    Coordinates are canonicalized to 1e-7 drawing units.
    """

    expanded = [sheet for sheet in sheets for _ in range(max(0, sheet.quantity))]
    sheet = expanded[layout_index]
    layout = next(item for item in result.layouts if item.index == layout_index)
    min_x = min(x for x, _y in layout.outer)
    min_y = min(y for _x, y in layout.outer)
    part_by_id = {part.id: part for part in parts}
    placements = []
    for placement in result.placements:
        if placement.sheet_index != layout_index:
            continue
        part = part_by_id.get(placement.part_id)
        constraints = None if part is None else (
            tuple(round(float(angle) % 360.0, 7) for angle in (part.rotation_angles or [])),
            round(float(part.rotation_step), 7),
            bool(part.allow_rotation),
            None if part.grain_angle is None else round(float(part.grain_angle) % 360.0, 7),
            round(float(part.tilt_tolerance), 7),
            int(part.priority),
            tuple(part.hole_layers),
            tuple(part.hole_colors),
        )
        placements.append((
            placement.part_id,
            round(float(placement.rotation) % 360.0, 7),
            _canonical_loop(placement.outer, min_x, min_y),
            tuple(sorted(_canonical_loop(hole, min_x, min_y) for hole in placement.holes)),
            placement.layer,
            placement.color,
            placement.dxf_color,
            constraints,
        ))
    manufacturing = (
        round(float(config.spacing), 7),
        round(float(config.edge_margin), 7),
        round(float(config.geometry_tolerance), 7),
        bool(config.parts_in_parts),
        bool(config.common_line_enabled),
        round(float(config.common_line_tolerance), 7),
    )
    payload = ("NestingStudio-layout-v1", _sheet_signature(sheet), manufacturing, tuple(sorted(placements)))
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def analyze_repeated_layouts(
    result: NestResult,
    parts: list[Part],
    sheets: list[Sheet],
    config: SolverConfig,
) -> dict:
    """Return groups that are physically reusable on compatible stock."""

    by_fingerprint: dict[str, dict] = {}
    expanded = [sheet for sheet in sheets for _ in range(max(0, sheet.quantity))]
    part_by_id = {part.id: part for part in parts}
    for layout in sorted(result.layouts, key=lambda item: item.index):
        fingerprint = layout_fingerprint(result, layout.index, parts, sheets, config)
        group = by_fingerprint.setdefault(fingerprint, {
            "fingerprint": fingerprint,
            "sheet_indices": [],
            "repeat_count": 0,
            "stock": expanded[layout.index].name,
            "material": expanded[layout.index].material,
            "thickness": expanded[layout.index].thickness,
            "part_counts": {},
            "total_part_counts": {},
            "part_names": {},
        })
        group["sheet_indices"].append(layout.index)
        group["repeat_count"] += 1
        counts = {}
        for placement in result.placements:
            if placement.sheet_index == layout.index:
                part = part_by_id.get(placement.part_id)
                part_id = placement.part_id
                group["part_names"][part_id] = part.name if part else placement.part_name
                counts[part_id] = counts.get(part_id, 0) + 1
        if not group["part_counts"]:
            group["part_counts"] = counts
        for label, amount in counts.items():
            group["total_part_counts"][label] = group["total_part_counts"].get(label, 0) + amount
    groups = sorted(by_fingerprint.values(), key=lambda item: (-item["repeat_count"], item["fingerprint"]))
    sheet_count = len(result.layouts)
    distinct = len(groups)
    return {
        "fingerprint_version": 1,
        "distinct_layout_count": distinct,
        "sheet_count": sheet_count,
        "repeat_ratio": (sheet_count - distinct) / max(1, sheet_count),
        "repeat_instances": sum(max(0, group["repeat_count"] - 1) for group in groups),
        "estimated_setup_reductions": sum(max(0, group["repeat_count"] - 1) for group in groups),
        "estimated_setup_reduction_percent": 100.0 * (sheet_count - distinct) / max(1, sheet_count),
        "groups": groups,
    }


def repeated_rank(
    result: NestResult,
    parts: list[Part],
    sheets: list[Sheet],
    config: SolverConfig,
    mode: str,
    repeat_preference: float,
) -> tuple:
    analysis = analyze_repeated_layouts(result, parts, sheets, config)
    mode = mode if mode in REPEAT_MODES else "maximum_efficiency"
    preference = max(0.0, min(100.0, float(repeat_preference))) / 100.0
    repeat_ratio = analysis["repeat_ratio"]
    utilization = float(result.utilization)
    placed = result.placed_count
    distinct = int(analysis["distinct_layout_count"])
    layout_count = int(analysis["sheet_count"])
    if mode == "maximum_efficiency":
        return (-placed, -utilization, layout_count, distinct)
    if mode == "prefer_repeats":
        preference = 0.5 + 0.5 * preference
    score = (1.0 - preference) * utilization + preference * repeat_ratio
    return (-placed, -score, -utilization, distinct, layout_count)


def _shift_loop(points, dx: float, dy: float):
    return [(float(x) + dx, float(y) + dy) for x, y in points]


def _make_repeated_pattern_candidate(
    parts: list[Part],
    expanded_sheets: list[Sheet],
    config: SolverConfig,
    stock_indices: list[int],
    search_strategy: str,
    candidate_strategy: str,
    seed: int,
    cancel,
    checkpoint,
) -> NestResult | None:
    """Nest one sheet pattern, replicate it on compatible stock, then finish leftovers."""

    if len(stock_indices) < 2:
        return None
    representative = deepcopy(expanded_sheets[stock_indices[0]])
    representative.quantity = 1
    run_config = SolverConfig(**{
        **config.__dict__,
        "search_strategy": search_strategy,
        "candidate_strategy": candidate_strategy,
        "random_seed": seed,
    })
    pattern = nest_parts(parts, [representative], run_config, cancel=cancel, checkpoint=checkpoint)
    if pattern.parameters.get("cancelled") or not pattern.placements:
        return None
    priorities = {
        next((part.priority for part in parts if part.id == placement.part_id), 0)
        for placement in pattern.placements
    }
    if len(priorities) > 1:
        # Cloning a mixed-priority sheet could put a later-priority copy on an
        # earlier sheet than an outstanding higher-priority copy.
        return None
    per_pattern = Counter(item.part_id for item in pattern.placements)
    by_id = {part.id: part for part in parts}
    pattern_priority = next(iter(priorities))
    if any(
        part.priority > pattern_priority
        and per_pattern[part.id] < max(0, part.quantity)
        for part in parts
    ):
        # Do not replicate a lower-priority sheet pattern while any higher
        # priority demand is still outstanding for the remainder nest.
        return None
    possible = min(
        (max(0, by_id[part_id].quantity) // amount for part_id, amount in per_pattern.items()),
        default=0,
    )
    repeat_count = min(len(stock_indices), possible)
    if repeat_count < 2:
        return None

    placements: list[Placement] = []
    layouts: list[LayoutSheet] = []
    used_indices = stock_indices[:repeat_count]
    already_placed: Counter[str] = Counter()
    source_min_x = min(x for x, _y in representative.outer)
    source_min_y = min(y for _x, y in representative.outer)
    for target_index in used_indices:
        target_sheet = expanded_sheets[target_index]
        dx = min(x for x, _y in target_sheet.outer) - source_min_x
        dy = min(y for _x, y in target_sheet.outer) - source_min_y
        for original in pattern.placements:
            item = deepcopy(original)
            item.sheet_index = target_index
            item.sheet_id = target_sheet.id
            item.copy_index = already_placed[item.part_id] + 1
            already_placed[item.part_id] += 1
            item.translation = (item.translation[0] + dx, item.translation[1] + dy)
            item.outer = _shift_loop(item.outer, dx, dy)
            item.holes = [_shift_loop(hole, dx, dy) for hole in item.holes]
            placements.append(item)
        layouts.append(LayoutSheet(
            index=target_index,
            sheet_id=target_sheet.id,
            name=target_sheet.name,
            outer=deepcopy(target_sheet.outer),
            exclusions=deepcopy(target_sheet.exclusions),
            material=target_sheet.material,
            thickness=target_sheet.thickness,
            unit_cost=target_sheet.unit_cost,
            currency=target_sheet.currency,
            additional_cost=target_sheet.additional_cost,
        ))

    remaining_sheets = [
        (index, deepcopy(sheet))
        for index, sheet in enumerate(expanded_sheets)
        if index not in set(used_indices)
    ]
    residual_parts = []
    for part in parts:
        remaining_quantity = max(0, part.quantity - already_placed[part.id])
        if remaining_quantity:
            residual = deepcopy(part)
            residual.quantity = remaining_quantity
            residual_parts.append(residual)

    elapsed = pattern.elapsed_seconds
    unplaced: list[str] = []
    if residual_parts and remaining_sheets and not (cancel and cancel()):
        fill_sheets = []
        remap = {}
        for local_index, (original_index, sheet) in enumerate(remaining_sheets):
            sheet.quantity = 1
            fill_sheets.append(sheet)
            remap[local_index] = original_index
        fill = nest_parts(
            residual_parts,
            fill_sheets,
            run_config,
            cancel=cancel,
            checkpoint=checkpoint,
        )
        if fill.parameters.get("cancelled"):
            return None
        elapsed += fill.elapsed_seconds
        for item in fill.placements:
            item.sheet_index = remap[item.sheet_index]
            item.copy_index += already_placed[item.part_id]
            placements.append(item)
        for layout in fill.layouts:
            layout.index = remap[layout.index]
            layouts.append(layout)
    counts = Counter(item.part_id for item in placements)
    for part in parts:
        unplaced.extend([part.name] * max(0, part.quantity - counts[part.id]))
    result = NestResult(
        placements=placements,
        layouts=sorted(layouts, key=lambda item: item.index),
        unplaced=unplaced,
        parameters=dict(pattern.parameters),
        elapsed_seconds=elapsed,
    )
    used = {layout.index for layout in result.layouts}
    usable = {index: _sheet_geometry(expanded_sheets[index], config.edge_margin) for index in used}
    usable_area = sum(shape.area for shape in usable.values())
    parts_by_id = {part.id: part for part in parts}
    placed_area = sum(float(parts_by_id[item.part_id].metrics()["area"])
                      if item.part_id in parts_by_id else polygon_to_shapely(item.outer, item.holes).area
                      for item in placements)
    result.utilization = placed_area / usable_area if usable_area > 0 else 0.0
    if config.common_line_enabled:
        from .common_line import analyze_common_lines

        result.parameters["common_line_analysis"] = analyze_common_lines(
            result.placements, config.common_line_tolerance, parts_by_id
        )
    result.parameters["cancelled"] = False
    return result


def progressive_repeated_rank(
    result: NestResult,
    parts: list[Part],
    sheets: list[Sheet],
    config: SolverConfig,
    repeat_mode: str,
    repeat_preference: float,
    legacy_objective: str,
) -> tuple:
    """Use progressive utility objectives with an optional repeat-mode priority."""

    if repeat_mode not in REPEAT_MODES:
        from .progressive import candidate_rank

        return candidate_rank(result, legacy_objective)
    repeat_order = repeated_rank(result, parts, sheets, config, repeat_mode, repeat_preference)
    if repeat_mode == "maximum_efficiency":
        from .progressive import candidate_rank

        return candidate_rank(result, legacy_objective) + (repeat_order[-1],)
    return repeat_order + (result.utilization, len(result.unplaced))


def optimize_repeated_layouts(
    parts: list[Part],
    sheets: list[Sheet],
    config: SolverConfig,
    options: RepeatedSearchOptions,
    cancel: Callable[[], bool] | None = None,
    progress: Callable[[int, int, str], None] | None = None,
    checkpoint: Callable[[], bool] | None = None,
    job: ProductionJob | None = None,
) -> NestResult:
    """Run genuine solver variants and choose the best validated repeated nest."""

    from .progressive import validate_candidate

    deadline = None
    if options.time_limit_seconds is not None:
        deadline = time.monotonic() + max(0.0, float(options.time_limit_seconds))
    count = max(1, min(1000, int(options.max_iterations)))
    best: NestResult | None = None
    best_rank = None
    valid_candidates = 0
    rejected_candidates = 0
    completed_passes = 0
    strategies = (
        (config.search_strategy, config.candidate_strategy),
        ("compact", config.candidate_strategy),
        ("randomized", config.candidate_strategy),
        ("small_first", "legacy" if config.candidate_strategy == "nfp" else "nfp"),
    )
    for iteration in range(count):
        if (cancel and cancel()) or (checkpoint and not checkpoint()) or (deadline is not None and time.monotonic() >= deadline):
            break
        search, candidate_strategy = strategies[iteration % len(strategies)]
        run_config = SolverConfig(**{
            **config.__dict__,
            "search_strategy": search,
            "candidate_strategy": candidate_strategy,
            "random_seed": int(options.random_seed) + iteration,
        })

        def active_checkpoint() -> bool:
            if cancel and cancel():
                return False
            if checkpoint and not checkpoint():
                return False
            return deadline is None or time.monotonic() < deadline

        result = nest_parts(
            parts,
            sheets,
            run_config,
            cancel=cancel,
            checkpoint=active_checkpoint,
            job=job,
        )
        completed_passes += 1
        if result.parameters.get("cancelled"):
            break
        if not validate_candidate(parts, sheets, result, run_config, job):
            rejected_candidates += 1
            if progress:
                progress(iteration + 1, count, "Rejected invalid solver candidate")
            continue
        valid_candidates += 1
        result.parameters["repeat_analysis"] = analyze_repeated_layouts(result, parts, sheets, run_config)
        result.parameters["repeat_optimization"] = {
            "mode": options.mode,
            "repeat_preference": float(options.repeat_preference),
            "iteration": iteration + 1,
            "search_strategy": search,
            "candidate_strategy": candidate_strategy,
            "random_seed": run_config.random_seed,
            "valid_candidates": valid_candidates,
        }
        rank = repeated_rank(result, parts, sheets, run_config, options.mode, options.repeat_preference)
        if best is None or rank < best_rank:
            best = result
            best_rank = rank
        if options.mode in {"balanced_repeats", "prefer_repeats"}:
            expanded = [sheet for sheet in sheets for _ in range(max(0, sheet.quantity))]
            stock_groups: dict[tuple, list[int]] = {}
            for stock_index, sheet in enumerate(expanded):
                stock_groups.setdefault(_sheet_signature(sheet), []).append(stock_index)
            for stock_indices in stock_groups.values():
                if len(stock_indices) < 2:
                    continue
                pattern_candidate = _make_repeated_pattern_candidate(
                    parts,
                    expanded,
                    config,
                    stock_indices,
                    search,
                    candidate_strategy,
                    int(options.random_seed) + iteration,
                    cancel,
                    active_checkpoint,
                )
                if pattern_candidate is None or not validate_candidate(parts, sheets, pattern_candidate, run_config, job):
                    continue
                valid_candidates += 1
                pattern_candidate.parameters["repeat_analysis"] = analyze_repeated_layouts(
                    pattern_candidate, parts, sheets, run_config
                )
                pattern_candidate.parameters["repeat_optimization"] = {
                    "mode": options.mode,
                    "repeat_preference": float(options.repeat_preference),
                    "iteration": iteration + 1,
                    "search_strategy": search,
                    "candidate_strategy": candidate_strategy,
                    "random_seed": int(options.random_seed) + iteration,
                    "pattern_seeded": True,
                    "valid_candidates": valid_candidates,
                }
                pattern_rank = repeated_rank(
                    pattern_candidate, parts, sheets, run_config, options.mode, options.repeat_preference
                )
                if pattern_rank < best_rank:
                    best = pattern_candidate
                    best_rank = pattern_rank
        if progress:
            progress(iteration + 1, count, f"Evaluated {valid_candidates} valid repeat candidate(s)")
        if deadline is not None and time.monotonic() >= deadline:
            break

    if best is None:
        if cancel and cancel():
            best = nest_parts(parts, sheets, config, cancel=lambda: True, job=job)
            best.parameters["cancelled"] = True
        else:
            # A short optimization deadline can expire before its first
            # candidate finishes. Return one genuine legacy baseline nest so
            # callers can still inspect a valid layout; the time limit bounds
            # exploration, not the one-time fallback needed for a usable result.
            baseline_config = replace(
                config, search_strategy="bottom_left", candidate_strategy="legacy",
                random_seed=int(options.random_seed),
            )
            best = nest_parts(parts, sheets, baseline_config, cancel=cancel, job=job)
            if (best.parameters.get("cancelled")
                    or not validate_candidate(parts, sheets, best, baseline_config, job)):
                best.parameters["cancelled"] = True
            else:
                best.parameters["repeat_analysis"] = analyze_repeated_layouts(
                    best, parts, sheets, baseline_config
                )
                best.parameters["repeat_optimization"] = {
                    "mode": options.mode,
                    "repeat_preference": float(options.repeat_preference),
                    "valid_candidates": 0,
                    "rejected_candidates": rejected_candidates,
                    "completed_passes": completed_passes,
                    "baseline_fallback": True,
                    "search_budget_exhausted": deadline is not None and time.monotonic() >= deadline,
                }
    best.parameters.setdefault("repeat_analysis", analyze_repeated_layouts(best, parts, sheets, config))
    best.parameters.setdefault("repeat_optimization", {
        "mode": options.mode,
        "repeat_preference": float(options.repeat_preference),
        "valid_candidates": valid_candidates,
        "rejected_candidates": rejected_candidates,
        "completed_passes": completed_passes,
    })
    best.parameters["repeat_optimization"].update({
        "valid_candidates": valid_candidates,
        "rejected_candidates": rejected_candidates,
        "completed_passes": completed_passes,
    })
    return best
