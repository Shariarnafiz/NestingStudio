import pytest

from nestingstudio.geometry import rectangle
from nestingstudio.models import Part, Sheet
from nestingstudio.nesting import SolverConfig, nest_parts
from nestingstudio.project_io import load_project, save_project


def test_project_round_trip(tmp_path):
    parts = [Part(name="Part A", outer=rectangle(20, 10), quantity=3)]
    sheets = [Sheet(name="Sheet A", outer=rectangle(100, 50), quantity=2)]
    path = tmp_path / "sample.nestproj"
    save_project(path, parts, sheets, {"solver": {"spacing": 2.0}})
    loaded_parts, loaded_sheets, settings, result = load_project(path)
    assert result is None
    assert loaded_parts[0].name == "Part A"
    assert loaded_parts[0].quantity == 3
    assert loaded_sheets[0].quantity == 2
    assert settings["solver"]["spacing"] == 2.0


def test_project_round_trip_preserves_phase2_metadata_and_result(tmp_path):
    parts = [Part(
        name="Phase 2 part",
        outer=rectangle(20, 10),
        quantity=1,
        rotation_step=0.5,
        rotation_angles=[0, 90, 180],
        rotation_intervals=[(12.0, 13.5), (355.0, 4.0)],
        dxf_color=7,
        hole_layers=["MARK"],
        hole_colors=[5],
    )]
    sheets = [Sheet(name="Irregular remnant", outer=[(0, 0), (80, 0), (70, 50), (0, 50)], source="remnant")]
    result = nest_parts(parts, sheets, SolverConfig(parts_in_parts=False, rotation_step=1.0))
    path = tmp_path / "phase2.nestproj"

    save_project(path, parts, sheets, {"solver": {"parts_in_parts": False,
                 "common_line_optimization": True, "common_line_objective": "shared_cut",
                 "common_line_weight": 0.65}}, result)
    loaded_parts, loaded_sheets, settings, loaded_result = load_project(path)

    assert loaded_parts[0].rotation_angles == [0.0, 90.0, 180.0]
    assert loaded_parts[0].rotation_intervals == [(12.0, 13.5), (355.0, 4.0)]
    assert loaded_parts[0].dxf_color == 7
    assert loaded_parts[0].hole_layers == ["MARK"]
    assert loaded_parts[0].hole_colors == [5]
    assert loaded_sheets[0].source == "remnant"
    assert settings["solver"]["parts_in_parts"] is False
    assert settings["solver"]["common_line_optimization"] is True
    assert settings["solver"]["common_line_objective"] == "shared_cut"
    assert settings["solver"]["common_line_weight"] == pytest.approx(0.65)
    assert loaded_result is not None
    assert loaded_result.placements[0].hole_layers == ["MARK"]
    assert loaded_result.placements[0].hole_colors == [5]
    assert loaded_result.placements[0].dxf_color == 7


def test_large_project_with_many_parts_and_sheets_saves_and_reopens(tmp_path):
    parts = [Part(name=f"Part {index:04d}", outer=rectangle(10 + index % 5, 8 + index % 3),
                  quantity=1, material="Steel", thickness=2)
             for index in range(500)]
    sheets = [Sheet(name=f"Stock {index:03d}", outer=rectangle(600, 400), quantity=1,
                    material="Steel", thickness=2)
              for index in range(40)]
    settings = {"job": {"material": "Steel", "thickness": 2},
                "solver": {"spacing": 1.0, "random_seed": 73191}}
    path = tmp_path / "large-manufacturing-job.nestproj"
    save_project(path, parts, sheets, settings)
    restored_parts, restored_sheets, restored_settings, restored_result = load_project(path)

    assert len(restored_parts) == 500
    assert len(restored_sheets) == 40
    assert restored_parts[-1].id == parts[-1].id
    assert restored_parts[-1].outer == parts[-1].outer
    assert restored_sheets[-1].id == sheets[-1].id
    assert restored_settings["solver"]["random_seed"] == 73191
    assert restored_result is None

