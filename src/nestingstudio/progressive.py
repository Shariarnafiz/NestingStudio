"""Background progressive search over original deterministic nest solver variants."""

from __future__ import annotations

import math
import random
import threading
import time
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, replace

from PySide6.QtCore import QThread, Signal
from shapely import affinity

from .geometry import centroid, polygon_to_shapely
from .models import NestResult, Part, ProductionJob, Sheet, validate_job_compatibility
from .nesting import (
    SolverConfig,
    nest_parts,
    _covers_with_tolerance,
    _has_clearance,
    _rotations,
    _rotation_allowed,
    _sheet_geometry,
)
from .repeated import (
    RepeatedSearchOptions,
    analyze_repeated_layouts,
    optimize_repeated_layouts,
    progressive_repeated_rank,
)


@dataclass(frozen=True)
class ProgressiveOptions:
    time_limit_seconds: float = 60.0
    target_utilization: float = 0.90
    random_seed: int = 0
    objective: str = "utilization"
    history_limit: int = 20
    repeated_mode: str = "maximum_efficiency"
    repeat_preference: float = 50.0


def validate_candidate(
    parts: list[Part], sheets: list[Sheet], result: NestResult, config: SolverConfig,
    job: ProductionJob | None = None,
) -> bool:
    """Recheck a completed candidate independently before it can be retained."""

    if result.parameters.get("cancelled") or not math.isfinite(result.utilization):
        return False
    try:
        validate_job_compatibility(parts, sheets, job)
    except ValueError:
        return False
    part_by_id = {part.id: part for part in parts}
    expanded_sheets = [sheet for sheet in sheets for _ in range(max(0, sheet.quantity))]
    usable_shapes = []
    tolerance_shapes = []
    try:
        usable_shapes = [_sheet_geometry(sheet, config.edge_margin) for sheet in expanded_sheets]
        tolerance = max(0.0, config.geometry_tolerance)
        tolerance_shapes = [
            usable.buffer(tolerance, join_style=2) if tolerance else usable
            for usable in usable_shapes
        ]
    except (ValueError, TypeError):
        return False
    if len(result.placements) + len(result.unplaced) != sum(max(0, part.quantity) for part in parts):
        return False
    if Counter(result.unplaced) - Counter(part.name for part in parts for _ in range(max(0, part.quantity))):
        return False

    counts: Counter[str] = Counter()
    copy_indices: set[tuple[str, int]] = set()
    placed_shapes = []
    for placement in result.placements:
        part = part_by_id.get(placement.part_id)
        if part is None or placement.sheet_index < 0 or placement.sheet_index >= len(expanded_sheets):
            return False
        if (
            placement.part_name != part.name
            or placement.layer != part.layer
            or placement.color != part.color
            or placement.dxf_color != part.dxf_color
            or placement.hole_layers != part.hole_layers
            or placement.hole_colors != part.hole_colors
            or len(placement.holes) != len(part.holes)
        ):
            return False
        sheet = expanded_sheets[placement.sheet_index]
        if placement.sheet_id != sheet.id:
            return False
        counts[part.id] += 1
        if counts[part.id] > max(0, part.quantity):
            return False
        copy_key = (part.id, placement.copy_index)
        if copy_key in copy_indices or placement.copy_index < 1 or placement.copy_index > part.quantity:
            return False
        copy_indices.add(copy_key)
        if not config.continuous_rotation and not any(
            abs(((placement.rotation - angle + 180.0) % 360.0) - 180.0) <= 1e-5
            for angle in _rotations(part, config.rotation_step, config.max_rotation_candidates)
        ) or (config.continuous_rotation and not _rotation_allowed(part, placement.rotation, config)):
            return False
        try:
            actual = polygon_to_shapely(placement.outer, placement.holes)
            source = polygon_to_shapely(part.outer, part.holes)
            expected = affinity.rotate(source, placement.rotation, origin=centroid(part.outer), use_radians=False)
            expected = affinity.translate(expected, xoff=placement.translation[0], yoff=placement.translation[1])
            if not actual.is_valid or actual.hausdorff_distance(expected) > max(config.geometry_tolerance * 2, 1e-8):
                return False
            curve_error = max(0.0, float(part.curve_error_bound))
            conservative = (actual.buffer(curve_error * 1.01 + 1e-9, quad_segs=32)
                            if curve_error > 0 else actual)
            exclusions = [polygon_to_shapely(loop) for loop in sheet.exclusions]
            if not _covers_with_tolerance(
                conservative, usable_shapes[placement.sheet_index], config.geometry_tolerance,
                exclusions, tolerance_shapes[placement.sheet_index],
            ):
                return False
            placed_shapes.append((placement.sheet_index, actual, conservative))
        except (ValueError, TypeError):
            return False

    for index, (first_sheet, _first_shape, first_safe) in enumerate(placed_shapes):
        for second_sheet, _second_shape, second_safe in placed_shapes[index + 1 :]:
            if first_sheet == second_sheet and not _has_clearance(
                first_safe, second_safe, config.spacing, config.geometry_tolerance
            ):
                return False

    used_indices = {index for index, _shape, _safe in placed_shapes}
    layout_index_list = [layout.index for layout in result.layouts]
    if len(layout_index_list) != len(set(layout_index_list)):
        return False
    layout_indices = set(layout_index_list)
    if used_indices != layout_indices:
        return False
    for layout in result.layouts:
        if layout.index < 0 or layout.index >= len(expanded_sheets):
            return False
        source_sheet = expanded_sheets[layout.index]
        if layout.sheet_id != source_sheet.id:
            return False
        if (
            layout.material.strip().casefold() != source_sheet.material.strip().casefold()
            or abs(layout.thickness - source_sheet.thickness) > 1e-6
            or layout.currency != source_sheet.currency
            or abs(layout.unit_cost - source_sheet.unit_cost) > 1e-9
            or abs(layout.additional_cost - source_sheet.additional_cost) > 1e-9
        ):
            return False
        try:
            if not polygon_to_shapely(layout.outer).equals(polygon_to_shapely(source_sheet.outer)):
                return False
            if len(layout.exclusions) != len(source_sheet.exclusions):
                return False
            if any(
                not polygon_to_shapely(first).equals(polygon_to_shapely(second))
                for first, second in zip(layout.exclusions, source_sheet.exclusions)
            ):
                return False
        except (ValueError, TypeError):
            return False
    usable_area = sum(usable_shapes[index].area for index in used_indices)
    placed_area = sum(float(part_by_id[item.part_id].metrics()["area"]) for item in result.placements)
    expected_utilization = placed_area / usable_area if usable_area > 0 else 0.0
    return abs(expected_utilization - result.utilization) <= 1e-6


def candidate_signature(result: NestResult) -> tuple:
    return tuple(sorted(
        (
            placement.part_id,
            placement.copy_index,
            placement.sheet_index,
            round(placement.rotation, 4),
            tuple((round(x, 4), round(y, 4)) for x, y in placement.outer),
        )
        for placement in result.placements
    ))


def candidate_rank(result: NestResult, objective: str) -> tuple:
    placed = result.placed_count
    sheets = len(result.layouts)
    utilization = result.utilization
    cut_length = sum(
        math.dist(points[i], points[(i + 1) % len(points)])
        for placement in result.placements
        for points in [placement.outer, *placement.holes]
        for i in range(len(points))
    )
    if objective == "fewest_sheets":
        return (-placed, sheets, -utilization)
    if objective == "balanced":
        adjusted_yield = utilization - 0.02 * max(0, sheets - 1)
        return (-placed, -adjusted_yield, sheets, cut_length)
    return (-placed, -utilization, sheets)


class ProgressiveNestingWorker(QThread):
    """Runs real solver passes on a worker thread and retains validated results."""

    progress = Signal(int, int, float, float, int, str)
    history_updated = Signal(object, int, str)
    completed = Signal(str)
    failed = Signal(str)

    STRATEGIES = (
        ("bottom_left", "legacy"),
        ("compact", "nfp"),
        ("randomized", "nfp"),
        ("small_first", "legacy"),
    )

    def __init__(
        self,
        parts: list[Part],
        sheets: list[Sheet],
        config: SolverConfig,
        options: ProgressiveOptions,
        initial_history: list[NestResult] | None = None,
        parent=None,
        job: ProductionJob | None = None,
    ):
        super().__init__(parent)
        self.parts = deepcopy(parts)
        self.sheets = deepcopy(sheets)
        self.config = deepcopy(config)
        self.options = options
        self.job = job
        self._stop_event = threading.Event()
        self._resume_event = threading.Event()
        self._resume_event.set()
        self._lock = threading.Lock()
        self._started_at = 0.0
        self._paused_at: float | None = None
        self._paused_total = 0.0
        self._last_progress_emit = 0.0
        self.candidate_count = 0
        self.rejected_count = 0
        self.iteration_count = 0
        self.history = [deepcopy(item) for item in (initial_history or []) if validate_candidate(self.parts, self.sheets, item, self.config, self.job)]
        self.history.sort(key=self._rank)
        self.history = self.history[: max(1, options.history_limit)]
        self._signatures: set[tuple] = {candidate_signature(item) for item in self.history}

    def _rank(self, result: NestResult) -> tuple:
        base = progressive_repeated_rank(
            result,
            self.parts,
            self.sheets,
            self.config,
            self.options.repeated_mode,
            self.options.repeat_preference,
            self.options.objective,
        )
        if not self.config.common_line_optimization:
            return base
        analysis = result.parameters.get("common_line_analysis", {})
        shared = float(analysis.get("shared_length", 0.0))
        raw_cut = max(1.0, float(analysis.get("baseline_cut_length", 0.0)))
        if self.config.common_line_objective == "shared_cut":
            return (-result.placed_count, -shared, *base)
        if self.config.common_line_objective == "balanced":
            weight = max(0.0, min(1.0, self.config.common_line_weight))
            objective = (1.0 - weight) * result.utilization + weight * min(1.0, shared / raw_cut)
            return (-result.placed_count, -objective, *base)
        return (*base, -shared)

    def elapsed_seconds(self) -> float:
        with self._lock:
            if not self._started_at:
                return 0.0
            now = time.monotonic()
            paused = self._paused_total + (now - self._paused_at if self._paused_at is not None else 0.0)
            return max(0.0, now - self._started_at - paused)

    def pause(self) -> None:
        with self._lock:
            if self._started_at and self._paused_at is None and not self._stop_event.is_set():
                self._paused_at = time.monotonic()
                self._resume_event.clear()
        self._emit_progress("Paused")

    def resume(self) -> None:
        with self._lock:
            if self._paused_at is not None:
                self._paused_total += time.monotonic() - self._paused_at
                self._paused_at = None
        self._resume_event.set()
        self._emit_progress("Running")

    def stop(self) -> None:
        self._stop_event.set()
        self._resume_event.set()

    def _checkpoint(self) -> bool:
        while not self._resume_event.wait(0.05):
            if self._stop_event.is_set():
                return False
            self._emit_progress("Paused")
        if self._stop_event.is_set() or self.elapsed_seconds() >= self.options.time_limit_seconds:
            return False
        self._emit_progress("Running")
        return True

    def _emit_progress(self, status: str) -> None:
        now = time.monotonic()
        if status == "Running" and now - self._last_progress_emit < 0.25:
            return
        self._last_progress_emit = now
        best = self.history[0] if self.history else None
        self.progress.emit(
            self.candidate_count,
            len(self.history),
            self.elapsed_seconds(),
            best.utilization if best else 0.0,
            len(best.layouts) if best else 0,
            status,
        )

    def run(self) -> None:
        with self._lock:
            self._started_at = time.monotonic()
        reason = "time_limit"
        try:
            if not self.history and not self._stop_event.is_set():
                # Produce one real baseline candidate before spending the
                # configured budget on alternative search strategies. If this
                # solve takes longer than the budget, retain it and finish;
                # do not leave the operator with an empty candidate list.
                baseline_started = time.monotonic()
                baseline_config = replace(
                    self.config,
                    search_strategy="bottom_left",
                    candidate_strategy="legacy",
                    random_seed=int(self.options.random_seed),
                )
                baseline = nest_parts(
                    self.parts, self.sheets, baseline_config,
                    cancel=self._stop_event.is_set, job=self.job,
                )
                baseline_elapsed = time.monotonic() - baseline_started
                # The configured search duration starts after the initial
                # baseline. Keep the potentially longer one-time solve on the
                # worker thread and expose its duration separately.
                with self._lock:
                    self._started_at = time.monotonic()
                    self._paused_at = None
                    self._paused_total = 0.0
                if (not baseline.parameters.get("cancelled") and baseline.placed_count
                        and validate_candidate(self.parts, self.sheets, baseline, baseline_config, self.job)):
                    baseline.parameters["progressive_search"] = {
                        "baseline": True,
                        "baseline_elapsed_seconds": baseline_elapsed,
                        "seed": int(self.options.random_seed),
                        "search_strategy": baseline_config.search_strategy,
                        "candidate_strategy": baseline.parameters.get("candidate_strategy"),
                        "objective": self.options.objective,
                        "repeated_mode": self.options.repeated_mode,
                    }
                    baseline.parameters["repeat_analysis"] = analyze_repeated_layouts(
                        baseline, self.parts, self.sheets, baseline_config
                    )
                    self.history = [baseline]
                    self._signatures = {candidate_signature(baseline)}
                    self.candidate_count = 1
                    self.history_updated.emit(deepcopy(self.history), self.candidate_count, "Running")
                    self._emit_progress("Running")
            if self.history:
                self.history_updated.emit(deepcopy(self.history), self.candidate_count, "Running")
            while self.elapsed_seconds() < self.options.time_limit_seconds:
                if not self._checkpoint():
                    reason = "stopped" if self._stop_event.is_set() else "time_limit"
                    break
                iteration = self.iteration_count
                search_strategy, candidate_strategy = self.STRATEGIES[iteration % len(self.STRATEGIES)]
                seed = int(self.options.random_seed) + iteration
                run_config = replace(
                    self.config,
                    search_strategy=search_strategy,
                    candidate_strategy=candidate_strategy,
                    random_seed=seed,
                )
                self.iteration_count += 1
                candidate = optimize_repeated_layouts(
                    self.parts,
                    self.sheets,
                    run_config,
                    RepeatedSearchOptions(
                        mode=self.options.repeated_mode,
                        repeat_preference=self.options.repeat_preference,
                        max_iterations=1,
                        random_seed=seed,
                    ),
                    cancel=self._stop_event.is_set,
                    checkpoint=self._checkpoint,
                    job=self.job,
                )
                if candidate.parameters.get("cancelled"):
                    reason = "stopped" if self._stop_event.is_set() else "time_limit"
                    break
                if not validate_candidate(self.parts, self.sheets, candidate, run_config, self.job):
                    self.rejected_count += 1
                    self._emit_progress("Running")
                    continue
                self.candidate_count += int(
                    candidate.parameters.get("repeat_optimization", {}).get("valid_candidates", 1)
                )
                if candidate.placed_count == 0:
                    self.rejected_count += 1
                    self._emit_progress("Running")
                    continue
                candidate.parameters["progressive_search"] = {
                    "iteration": iteration + 1,
                    "seed": seed,
                    "search_strategy": search_strategy,
                    "candidate_strategy": candidate_strategy,
                    "objective": self.options.objective,
                    "repeated_mode": self.options.repeated_mode,
                }
                candidate.parameters["repeat_analysis"] = analyze_repeated_layouts(candidate, self.parts, self.sheets, run_config)
                signature = candidate_signature(candidate)
                if signature not in self._signatures:
                    self._signatures.add(signature)
                    self.history.append(candidate)
                    self.history.sort(key=self._rank)
                    self.history = self.history[: max(1, self.options.history_limit)]
                    self.history_updated.emit(deepcopy(self.history), self.candidate_count, "Running")
                self._emit_progress("Running")
                if candidate.utilization * 100.0 >= self.options.target_utilization:
                    reason = "target_reached"
                    break
            else:
                reason = "time_limit"
            if self._stop_event.is_set():
                reason = "stopped"
            self.completed.emit(reason)
        except Exception as exc:  # surfaced to the UI and test harness
            self.failed.emit(str(exc))
