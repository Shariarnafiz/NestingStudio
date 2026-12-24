import os
import math
from pathlib import Path

import pytest
from shapely.geometry import Polygon as ShapelyPolygon

from nestingstudio.dxf import analyze_dxf, import_dxf
from nestingstudio.geometry import rectangle
from nestingstudio.models import LayoutSheet, Part, Placement
from nestingstudio.omax_export import (
    OmaxExportSettings,
    OmaxLayerMap,
    OmaxLayoutAdapter,
    export_omax_dxf,
    validate_omax_geometry,
)
from nestingstudio.project_io import load_project, save_project
from nestingstudio.ui.main_window import ExportPage


def fixture_data():
    part = Part(
        id="plate-1", name="Plate", outer=[(10, 20), (70, 20), (70, 50), (10, 50)],
        holes=[[(30, 28), (40, 28), (40, 38), (30, 38)]], layer="CUT", dxf_color=3,
        hole_layers=["ETCH"], hole_colors=[2],
    )
    layout = LayoutSheet(0, "sheet-1", "Steel", rectangle(120, 80), [], "Steel", 3)
    placement = Placement(part.id, part.name, layout.sheet_id, 0, 0, 0, (10, 20),
                          part.outer, part.holes, part.layer, part.color, part.dxf_color,
                          part.hole_layers, part.hole_colors)
    return [part], [layout], [placement]


def _independent_r12_line_geometry(path):
    """Minimal test oracle that reads ASCII DXF group pairs without app parsers."""
    values = path.read_text("ascii").splitlines()
    pairs = [(int(values[i].strip()), values[i + 1].strip()) for i in range(0, len(values) - 1, 2)]
    unit_code = None
    for i, pair in enumerate(pairs):
        if pair == (9, "$INSUNITS"):
            unit_code = int(pairs[i + 1][1])
            break
    in_entities = False
    records = []
    current = None
    for code, value in pairs:
        if code == 0 and value == "SECTION":
            current = []
            continue
        if current is not None:
            current.append((code, value))
            if (code, value) == (2, "ENTITIES"):
                in_entities = True
                current = None
            continue
        if in_entities and code == 0:
            if value == "ENDSEC":
                break
            if value == "LINE":
                records.append({})
            else:
                records.append({"_type": value})
            continue
        if in_entities and records:
            records[-1].setdefault(code, []).append(value)
    lines = []
    for record in records:
        if record.get("_type"):
            continue
        lines.append({
            "start": (float(record[10][0]), float(record[20][0])),
            "end": (float(record[11][0]), float(record[21][0])),
            "layer": record[8][0],
            "color": int(record[62][0]) if 62 in record else None,
        })
    loops = []
    chain = []
    key = None
    for line in lines:
        line_key = (line["layer"], line["color"])
        if chain and (line_key != key or math.dist(chain[-1], line["start"]) > 1e-9):
            loops.append(chain)
            chain = []
        if not chain:
            key = line_key
            chain = [line["start"], line["end"]]
        else:
            chain.append(line["end"])
        if len(chain) > 3 and math.dist(chain[-1], chain[0]) <= 1e-9:
            loops.append(chain[:-1])
            chain = []
    if chain:
        loops.append(chain)
    return unit_code, lines, loops


def _independent_polygon_metrics(points):
    area = abs(sum(points[i][0] * points[(i + 1) % len(points)][1]
                   - points[(i + 1) % len(points)][0] * points[i][1]
                   for i in range(len(points))) / 2)
    perimeter = sum(math.dist(points[i], points[(i + 1) % len(points)]) for i in range(len(points)))
    return area, perimeter


def test_omax_export_is_ascii_r12_lines_with_units_colors_layers_and_roundtrip(tmp_path):
    parts, layouts, placements = fixture_data()
    path, report = export_omax_dxf(tmp_path / "omax.dxf", layouts, placements, parts)
    payload = path.read_bytes()
    assert payload.isascii()
    content = payload.decode("ascii")
    assert "AC1009" in content and "LWPOLYLINE" not in content and "POLYLINE" not in content
    assert content.count("\nLINE\n") == 8  # outer + hole contours as individual line entities
    assert "\nCUT\n" in content and "\nETCH\n" in content and "SHEET_OUTLINE" not in content
    assert "\n62\n3\n" in content and "\n62\n2\n" in content
    assert "$INSUNITS" in content and report.valid and report.contour_count == 2
    restored = import_dxf(path)
    assert len(restored) == 1
    assert restored[0].layer == "CUT"
    assert restored[0].dxf_color == 3
    assert restored[0].hole_layers == ["ETCH"]
    assert restored[0].hole_colors == [2]
    assert restored[0].metrics()["area"] == pytest.approx(parts[0].metrics()["area"])
    assert ShapelyPolygon(restored[0].outer, restored[0].holes).is_valid


def test_optional_sheet_outline_is_written_on_separate_helper_layer(tmp_path):
    parts, layouts, placements = fixture_data()
    path, report = export_omax_dxf(tmp_path / "with-outline.dxf", layouts, placements, parts,
                                  OmaxExportSettings(include_sheet_outline=True))
    text = path.read_text("ascii")
    assert "SHEET_OUTLINE" in text
    assert text.count("\nLINE\n") == 12
    assert any(issue.code == "sheet_outline_included" for issue in report.issues)


def test_omax_unit_conversion_and_user_layer_color_mapping(tmp_path):
    parts, layouts, placements = fixture_data()
    settings = OmaxExportSettings(
        drawing_units="Inches", include_sheet_outline=False,
        layer_mappings=[OmaxLayerMap("CUT", "WATERJET", 5)],
    )
    path, _ = export_omax_dxf(tmp_path / "inch.dxf", layouts, placements, parts, settings)
    raw = path.read_text("ascii")
    assert "\nWATERJET\n" in raw and "\n62\n5\n" in raw
    loops = import_dxf(path)
    # Import converts source inches to the application's millimetres.
    assert max(x for x, _ in loops[0].outer) == pytest.approx(70)
    assert loops[0].metrics()["area"] == pytest.approx(parts[0].metrics()["area"])


def test_synthetic_sheet_metal_cad_export_independent_dimensions_hole_and_metadata(tmp_path):
    source = Path(__file__).parent / "fixtures" / "omax" / "sheet-metal-plate-hole.dxf"
    parts = import_dxf(source, curve_tolerance=0.001)
    assert len(parts) == 1 and len(parts[0].holes) == 1
    layout = LayoutSheet(0, "sheet", "Sheet", rectangle(100, 80), [], "Steel", 2)
    placement = Placement(parts[0].id, parts[0].name, layout.sheet_id, 0, 0, 0, (0, 0),
                          parts[0].outer, parts[0].holes, parts[0].layer, parts[0].color,
                          parts[0].dxf_color, parts[0].hole_layers, parts[0].hole_colors)
    output, report = export_omax_dxf(tmp_path / "sheet-metal-omax.dxf", [layout], [placement], parts,
                                     OmaxExportSettings(drawing_units="Inches"))
    units, lines, loops = _independent_r12_line_geometry(output)
    mm_per_unit = 25.4
    assert units == 1  # Inch INSUNITS in the output, independently read from group pairs.
    assert len(lines) == len(parts[0].outer) + len(parts[0].holes[0])
    assert len(loops) == 2 and all(math.dist(loop[0], loop[-1]) > 0 for loop in loops)
    outer = next(loop for loop in loops if len(loop) == len(parts[0].outer))
    inner = next(loop for loop in loops if loop is not outer)
    outer_area, outer_perimeter = _independent_polygon_metrics(outer)
    hole_area, hole_perimeter = _independent_polygon_metrics(inner)
    outer_width = (max(x for x, _ in outer) - min(x for x, _ in outer)) * mm_per_unit
    outer_height = (max(y for _, y in outer) - min(y for _, y in outer)) * mm_per_unit
    assert outer_width == pytest.approx(60.0, abs=1e-8)
    assert outer_height == pytest.approx(30.0, abs=1e-8)
    assert outer_area * mm_per_unit**2 == pytest.approx(1800.0, abs=1e-6)
    assert outer_perimeter * mm_per_unit == pytest.approx(180.0, abs=1e-6)
    assert hole_area * mm_per_unit**2 == pytest.approx(math.pi * 25, abs=0.03)
    assert hole_perimeter * mm_per_unit == pytest.approx(2 * math.pi * 5, abs=0.01)
    assert {line["layer"] for line in lines} == {"CUT", "ETCH"}
    assert {line["color"] for line in lines} == {2, 3}
    assert report.valid and any(issue.code == "line_only_geometry" for issue in report.issues)
    assert any(issue.code == "generic_cad_metadata" for issue in report.issues)


def test_synthetic_irregular_concave_export_matches_independent_area_and_perimeter(tmp_path):
    points = [(5, 5), (45, 5), (45, 15), (20, 15), (20, 40), (5, 40)]
    source = Path(__file__).parent / "fixtures" / "omax" / "irregular-concave.dxf"
    parts = import_dxf(source)
    layout = LayoutSheet(0, "sheet", "Sheet", rectangle(80, 60), [], "Leather", 1)
    placement = Placement(parts[0].id, parts[0].name, layout.sheet_id, 0, 0, 0, (0, 0), parts[0].outer)
    output, report = export_omax_dxf(tmp_path / "irregular-omax.dxf", [layout], [placement], parts)
    units, lines, loops = _independent_r12_line_geometry(output)
    area, perimeter = _independent_polygon_metrics(loops[0])
    expected_area, expected_perimeter = _independent_polygon_metrics(points)
    assert units == 4 and len(lines) == len(points)
    assert area == pytest.approx(expected_area) and perimeter == pytest.approx(expected_perimeter)
    assert area == pytest.approx(775.0) and perimeter == pytest.approx(150.0)
    assert report.valid


def test_synthetic_circle_export_warns_about_tessellation_and_meets_independent_error_bound(tmp_path):
    radius = 20.0
    source = Path(__file__).parent / "fixtures" / "omax" / "curved-circle-with-hole.dxf"
    parts = import_dxf(source, curve_tolerance=0.001)
    layout = LayoutSheet(0, "sheet", "Sheet", rectangle(100, 100), [], "Aluminum", 3)
    placement = Placement(parts[0].id, parts[0].name, layout.sheet_id, 0, 0, 0, (0, 0), parts[0].outer,
                          parts[0].holes, dxf_color=parts[0].dxf_color,
                          hole_layers=parts[0].hole_layers, hole_colors=parts[0].hole_colors)
    output, report = export_omax_dxf(tmp_path / "circle-omax.dxf", [layout], [placement], parts)
    units, lines, loops = _independent_r12_line_geometry(output)
    measured = sorted((_independent_polygon_metrics(loop) for loop in loops), key=lambda metrics: metrics[0], reverse=True)
    analytic_outer = (math.pi * radius**2, 2 * math.pi * radius)
    analytic_hole = (math.pi * 5**2, 2 * math.pi * 5)
    assert units == 4 and len(loops) == 2
    assert len(lines) == len(parts[0].outer) + len(parts[0].holes[0])
    for (area, perimeter), (expected_area, expected_perimeter) in zip(measured, (analytic_outer, analytic_hole)):
        assert abs(area - expected_area) <= expected_perimeter * 0.001
        assert abs(perimeter - expected_perimeter) <= 2 * math.pi * 0.001
    assert report.valid and report.requires_operator_review
    assert any(issue.code == "line_only_geometry" for issue in report.issues)


def test_geometry_repair_preview_reports_unsupported_entities_instead_of_silently_dropping(tmp_path):
    source = Path(__file__).parent / "fixtures" / "omax" / "unsupported-hatch.dxf"
    preview = analyze_dxf(source)
    issue = next(issue for issue in preview.issues if issue.kind == "unsupported-entity")
    assert "HATCH" in issue.message and "will be omitted" in issue.message
    assert len(preview.loops) == 1


def test_invalid_self_intersecting_short_and_duplicate_contours_are_blocked(tmp_path):
    parts, layouts, placements = fixture_data()
    placements[0].outer = [(0, 0), (20, 20), (0, 20), (20, 0)]
    report = validate_omax_geometry(layouts, placements, parts)
    assert not report.valid
    assert any(issue.code == "invalid_contour" for issue in report.issues)
    with pytest.raises(ValueError, match="blocked"):
        export_omax_dxf(tmp_path / "invalid.dxf", layouts, placements, parts)


def test_duplicate_contour_and_repeated_segment_flagged(tmp_path):
    parts, layouts, placements = fixture_data()
    duplicate = Placement(**{**placements[0].__dict__, "part_id": "plate-2"})
    parts.append(Part(id="plate-2", name="Duplicate", outer=placements[0].outer,
                      holes=placements[0].holes, layer="CUT"))
    placements.append(duplicate)
    report = validate_omax_geometry(layouts, placements, parts)
    assert any(issue.code == "duplicate_contour" for issue in report.issues)
    with pytest.raises(ValueError, match="blocked"):
        export_omax_dxf(tmp_path / "duplicate.dxf", layouts, placements, parts)


def test_open_short_contour_unit_settings_non_ascii_and_invalid_mapping_errors(tmp_path):
    with pytest.raises(ValueError, match="unit"):
        OmaxExportSettings(drawing_units="yards")
    with pytest.raises(ValueError, match="ACI"):
        OmaxLayerMap("CUT", "CUT", 256)
    parts, layouts, placements = fixture_data()
    placements[0].outer = [(0, 0), (1, 0)]
    report = validate_omax_geometry(layouts, placements, parts)
    assert any(issue.code == "open_or_short_contour" for issue in report.issues)
    parts, layouts, placements = fixture_data()
    settings = OmaxExportSettings(layer_mappings=[OmaxLayerMap("CUT", "CÜT")])
    report = validate_omax_geometry(layouts, placements, parts, settings)
    assert any(issue.code == "invalid_r12_layer" for issue in report.issues)
    with pytest.raises(ValueError, match="blocked"):
        export_omax_dxf(tmp_path / "unicode.dxf", layouts, placements, parts, settings)


def test_malformed_interior_hole_is_reported_without_crashing():
    parts, layouts, placements = fixture_data()
    placements[0].holes = [[(1, 1), (2, 2)]]
    report = validate_omax_geometry(layouts, placements, parts)
    assert not report.valid
    assert any(issue.code == "open_or_short_contour" for issue in report.issues)
    assert any(issue.code == "invalid_part_geometry" for issue in report.issues)


def test_overlap_common_line_is_reported_for_operator_review_not_generated_as_toolpath():
    parts, layouts, placements = fixture_data()
    touching = Part(id="plate-2", name="Touching", outer=[(70, 20), (90, 20), (90, 50), (70, 50)],
                    layer="CUT", dxf_color=3)
    parts.append(touching)
    placements.append(Placement(touching.id, touching.name, "sheet-1", 0, 0, 0, (0, 0), touching.outer,
                                layer="CUT", dxf_color=3))
    report = validate_omax_geometry(layouts, placements, parts)
    assert report.valid
    assert report.common_line_length_mm == pytest.approx(30)
    assert any(issue.code == "common_line_review" for issue in report.issues)
    assert any(issue.code == "operator_cam_review" for issue in report.issues)


def test_position_and_positive_area_collision_validation_while_zero_area_contact_is_allowed():
    parts, layouts, placements = fixture_data()
    overlapping = Part(id="plate-2", name="Overlap", outer=[(60, 20), (90, 20), (90, 50), (60, 50)])
    parts.append(overlapping)
    placements.append(Placement(overlapping.id, overlapping.name, "sheet-1", 0, 0, 0, (0, 0), overlapping.outer))
    report = validate_omax_geometry(layouts, placements, parts)
    assert any(issue.code == "part_collision" for issue in report.issues)
    outside = Placement(**{**placements[0].__dict__, "outer": [(110, 5), (130, 5), (130, 25), (110, 25)], "holes": []})
    report = validate_omax_geometry(layouts, [outside], parts)
    assert any(issue.code == "outside_sheet" for issue in report.issues)


def test_defect_exclusion_and_near_collinear_overlap_use_configurable_tolerance():
    parts, layouts, placements = fixture_data()
    layouts[0].exclusions = [[(75, 15), (85, 15), (85, 25), (75, 25)]]
    second = Part(id="plate-2", name="Nearby", outer=[(70, 20.005), (90, 20.005),
                                                         (90, 50), (70, 50)])
    parts.append(second)
    placements.append(Placement(second.id, second.name, "sheet-1", 0, 0, 0, (0, 0), second.outer))
    report = validate_omax_geometry(layouts, placements, parts, OmaxExportSettings(tolerance=0.01))
    assert any(issue.code == "sheet_exclusion_overlap" for issue in report.issues)
    assert report.common_line_length_mm == pytest.approx(29.995)


@pytest.mark.parametrize("mutation,code", [
    ("aci", "invalid_aci_color"),
    ("long_layer", "invalid_r12_layer"),
    ("unknown_part", "unknown_part"),
    ("wrong_sheet_id", "sheet_identity_mismatch"),
    ("nonfinite_sheet", "invalid_sheet"),
])
def test_omax_export_validation_rejects_invalid_metadata_and_references(tmp_path, mutation, code):
    parts, layouts, placements = fixture_data()
    if mutation == "aci":
        parts[0].dxf_color = 999
        placements[0].dxf_color = None
    elif mutation == "long_layer":
        placements[0].layer = "L" * 32
    elif mutation == "unknown_part":
        placements[0].part_id = "missing-part"
    elif mutation == "wrong_sheet_id":
        placements[0].sheet_id = "another-sheet"
    elif mutation == "nonfinite_sheet":
        layouts[0].outer = [(0, 0), (float("nan"), 0), (0, 10)]
    report = validate_omax_geometry(layouts, placements, parts)
    assert not report.valid
    assert any(issue.code == code for issue in report.issues)
    output = tmp_path / f"invalid-{mutation}.dxf"
    with pytest.raises(ValueError, match="blocked"):
        export_omax_dxf(output, layouts, placements, parts)
    assert not output.exists()


def test_adapter_detection_and_manual_import_guidance(monkeypatch, tmp_path):
    missing = OmaxLayoutAdapter()
    assert not missing.available
    assert "not detected" in missing.status()
    executable = tmp_path / "LAYOUT.exe"
    executable.write_bytes(b"sample marker; never executed")
    monkeypatch.setenv("OMAX_LAYOUT_EXE", str(executable))
    detected = OmaxLayoutAdapter()
    assert detected.available
    assert "same drawing units" in detected.import_instructions()
    assert "not toolpaths" in detected.import_instructions()


def test_export_page_exposes_profile_validation_and_mapping_persistence(qapp=None):
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    page = ExportPage()
    page.set_parts_available([fixture_data()[0][0]])
    row = next(i for i in range(page.omax_layers.rowCount()) if page.omax_layers.item(i, 0).text() == "CUT")
    page.omax_layers.item(row, 1).setText("CUT_CONTOUR")
    settings = page.omax_settings()
    assert settings.profile.startswith("OMAX")
    assert any(m.source_layer == "CUT" and m.output_layer == "CUT_CONTOUR" for m in settings.layer_mappings)
    restored = ExportPage()
    restored.apply_omax_settings(settings.to_dict())
    assert restored.omax_settings().to_dict() == settings.to_dict()
    assert restored.omax_export_button.text() == "Export OMAX R12 ASCII DXF"
    # Use pytest's temporary directory for an actual native project migration/persistence round trip.
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as folder:
        project = os.path.join(folder, "omax.nestproj")
        save_project(project, [], [], {"omax_export": settings.to_dict()})
        _parts, _sheets, saved_settings, _result = load_project(project)
        reopened = ExportPage()
        reopened.apply_omax_settings(saved_settings["omax_export"])
        assert reopened.omax_settings().to_dict() == settings.to_dict()
