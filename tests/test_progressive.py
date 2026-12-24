import os
from copy import deepcopy
import time
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from nestingstudio.geometry import polygon_to_shapely, rectangle
from nestingstudio.models import Part, Sheet
from nestingstudio.nesting import SolverConfig, nest_parts
from nestingstudio.progressive import (
    ProgressiveNestingWorker,
    ProgressiveOptions,
    candidate_rank,
    candidate_signature,
    validate_candidate,
)
from nestingstudio.project_io import load_project, nest_result_to_dict, save_project


def _job():
    parts = [
        Part(name="Panel", outer=rectangle(25, 13), quantity=2, rotation_step=90),
        Part(name="Tab", outer=rectangle(12, 9), quantity=2, rotation_step=90),
    ]
    sheets = [Sheet(name="Stock", outer=rectangle(65, 34), quantity=2)]
    config = SolverConfig(candidate_grid=4, max_candidates=120, max_rotation_candidates=4)
    return parts, sheets, config


def test_candidate_validation_rejects_overlap_and_sheet_metadata_corruption():
    parts, sheets, config = _job()
    result = nest_parts(parts, sheets, config)
    assert validate_candidate(parts, sheets, result, config)

    overlapping = nest_parts(parts, sheets, config)
    first, second = overlapping.placements[:2]
    second.outer = list(first.outer)
    second.holes = list(first.holes)
    assert not validate_candidate(parts, sheets, overlapping, config)

    wrong_sheet = nest_parts(parts, sheets, config)
    wrong_sheet.layouts[0].outer = rectangle(5, 5)
    assert not validate_candidate(parts, sheets, wrong_sheet, config)


def test_candidate_validation_accepts_solver_vertices_for_touching_concave_parts():
    l_shape = [(0, 0), (28, 0), (28, 9), (12, 9), (12, 24), (0, 24)]
    triangle = [(0, 0), (22, 0), (18, 16), (4, 20)]
    parts = [Part(name="L", outer=l_shape, quantity=4), Part(name="Triangle", outer=triangle, quantity=4)]
    sheets = [Sheet(name="Irregular stock", outer=[(0, 0), (90, 0), (84, 55), (5, 50)])]
    config = SolverConfig(candidate_grid=8, max_candidates=400, max_rotation_candidates=4, random_seed=1234)
    result = nest_parts(parts, sheets, config)
    assert validate_candidate(parts, sheets, result, config)
    for index, first in enumerate(result.placements):
        for second in result.placements[index + 1 :]:
            first_shape = polygon_to_shapely(first.outer, first.holes)
            second_shape = polygon_to_shapely(second.outer, second.holes)
            assert first_shape.intersection(second_shape).area == 0.0


def test_seeded_randomized_solver_is_repeatable_and_strategy_varies():
    parts, sheets, config = _job()
    first = nest_parts(parts, sheets, SolverConfig(**{**config.__dict__, "search_strategy": "randomized", "random_seed": 41}))
    repeated = nest_parts(parts, sheets, SolverConfig(**{**config.__dict__, "search_strategy": "randomized", "random_seed": 41}))
    other = nest_parts(parts, sheets, SolverConfig(**{**config.__dict__, "search_strategy": "randomized", "random_seed": 42}))
    assert candidate_signature(first) == candidate_signature(repeated)
    assert candidate_signature(first) != candidate_signature(other)
    assert validate_candidate(parts, sheets, first, config)


def test_candidate_ranking_respects_sheet_objective():
    parts, sheets, config = _job()
    one_sheet = nest_parts(parts, sheets, config)
    assert one_sheet.placed_count == len(parts) * 2
    more_util = deepcopy(one_sheet)
    fewer_sheets = deepcopy(one_sheet)
    more_util.utilization = min(1.0, one_sheet.utilization + 0.01)
    more_util.layouts.append(deepcopy(one_sheet.layouts[0]))
    assert candidate_rank(more_util, "utilization") < candidate_rank(fewer_sheets, "utilization")
    assert candidate_rank(fewer_sheets, "fewest_sheets") < candidate_rank(more_util, "fewest_sheets")
    assert candidate_rank(fewer_sheets, "balanced") < candidate_rank(more_util, "balanced")


def test_worker_publishes_valid_candidates_and_stops_cleanly():
    app = QApplication.instance() or QApplication([])
    parts, sheets, config = _job()
    worker = ProgressiveNestingWorker(
        parts, sheets, config,
        ProgressiveOptions(
            time_limit_seconds=8,
            target_utilization=100,
            random_seed=9,
            repeated_mode="balanced_repeats",
        ),
    )
    loop = QEventLoop()
    seen = []
    progress_events = []

    def receive(history, count, state):
        seen.extend(history)
        if count >= 1:
            worker.stop()

    worker.history_updated.connect(receive)
    worker.progress.connect(lambda *values: progress_events.append(values))
    worker.completed.connect(loop.quit)
    worker.failed.connect(lambda error: (_ for _ in ()).throw(AssertionError(error)))
    QTimer.singleShot(6000, worker.stop)
    QTimer.singleShot(7000, loop.quit)
    worker.start()
    loop.exec()
    worker.wait(3000)

    assert not worker.isRunning()
    assert worker.candidate_count >= 1
    assert seen
    assert seen[0].parameters["repeat_analysis"]["distinct_layout_count"] >= 1
    assert progress_events
    assert all(validate_candidate(parts, sheets, item, config) for item in seen)


def test_worker_pause_resume_excludes_paused_duration():
    parts, sheets, config = _job()
    worker = ProgressiveNestingWorker(
        parts, sheets, config,
        ProgressiveOptions(time_limit_seconds=10, target_utilization=100, random_seed=2),
    )
    started = time.monotonic()
    worker._started_at = started
    time.sleep(0.1)
    worker.pause()
    paused_at = time.monotonic()
    time.sleep(0.15)
    worker.resume()
    paused_duration = time.monotonic() - paused_at
    time.sleep(0.1)

    assert worker.elapsed_seconds() == pytest.approx(time.monotonic() - started - paused_duration, abs=0.03)


def test_worker_stops_when_utilization_target_is_met():
    app = QApplication.instance() or QApplication([])
    parts, sheets, config = _job()
    worker = ProgressiveNestingWorker(
        parts, sheets, config,
        ProgressiveOptions(time_limit_seconds=10, target_utilization=0, random_seed=3),
    )
    loop = QEventLoop()
    reasons = []
    worker.completed.connect(lambda reason: (reasons.append(reason), loop.quit()))
    QTimer.singleShot(6000, worker.stop)
    QTimer.singleShot(7000, loop.quit)
    worker.start()
    loop.exec()
    worker.wait(3000)
    assert reasons == ["target_reached"]
    assert worker.candidate_count >= 1
    assert worker.history
    assert validate_candidate(parts, sheets, worker.history[0], config)


def test_gui_event_loop_remains_responsive_during_background_nesting():
    app = QApplication.instance() or QApplication([])
    parts = [Part(name="UI probe", outer=rectangle(6, 5), allow_rotation=False)]
    sheets = [Sheet(name="UI probe stock", outer=rectangle(20, 15))]
    config = SolverConfig(candidate_grid=2, max_candidates=12, candidate_strategy="legacy")
    initial = nest_parts(parts, sheets, config)
    assert validate_candidate(parts, sheets, initial, config)
    worker = ProgressiveNestingWorker(
        parts, sheets, config,
        ProgressiveOptions(time_limit_seconds=0.4, target_utilization=100, random_seed=71),
        initial_history=[initial],
    )
    loop = QEventLoop()
    timer_fired = []
    QTimer.singleShot(25, lambda: timer_fired.append(True))
    worker.completed.connect(loop.quit)
    worker.failed.connect(lambda error: (_ for _ in ()).throw(AssertionError(error)))
    QTimer.singleShot(2500, worker.stop)
    QTimer.singleShot(3000, loop.quit)
    worker.start()
    loop.exec()
    worker.wait(3000)

    assert timer_fired
    assert not worker.isRunning()
    assert worker.candidate_count >= 1
    assert worker.history
    assert all(validate_candidate(parts, sheets, item, config) for item in worker.history)


def test_progressive_history_and_settings_survive_project_round_trip(tmp_path):
    parts, sheets, config = _job()
    result = nest_parts(parts, sheets, config)
    assert validate_candidate(parts, sheets, result, config)
    settings = {
        "progressive": {"time_limit_seconds": 17, "target_utilization": 83.5, "random_seed": 12, "objective": "balanced"},
        "progressive_history": [nest_result_to_dict(result)],
    }
    path = tmp_path / "progressive.nestproj"
    save_project(path, parts, sheets, settings, result)
    loaded_parts, loaded_sheets, loaded_settings, loaded_result = load_project(path)
    candidate = loaded_settings["progressive_history"][0]
    from nestingstudio.project_io import nest_result_from_dict

    restored = nest_result_from_dict(candidate)
    assert restored is not None
    assert validate_candidate(loaded_parts, loaded_sheets, restored, config)
    assert loaded_settings["progressive"]["objective"] == "balanced"
    assert loaded_result is not None
    assert polygon_to_shapely(restored.placements[0].outer).is_valid
