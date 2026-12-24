from math import isclose

from nestingstudio.dxf import analyze_dxf, export_layout_dxf, export_parts_dxf, export_remnant_dxf, import_dxf, import_remnant_dxf
from nestingstudio.cad_export import CadExportSettings, export_part_dxf
from nestingstudio.geometry import polygon_area, rectangle, ring, transform_polygon
from nestingstudio.models import LayoutSheet, Part, Placement, Sheet


def test_supported_dxf_round_trip_preserves_closed_parts(tmp_path):
    ring_outer, ring_holes = ring(20, 8)
    parts = [
        Part(name="Plate", outer=transform_polygon(rectangle(40, 20), tx=80), layer="CUT"),
        Part(name="Washer", outer=ring_outer, holes=ring_holes, layer="MARK"),
    ]
    path = tmp_path / "parts.dxf"
    export_parts_dxf(path, parts)
    imported = import_dxf(path)
    assert len(imported) == 2
    imported_areas = sorted(round(float(part.metrics()["area"]), 2) for part in imported)
    original_areas = sorted(round(float(part.metrics()["area"]), 2) for part in parts)
    assert imported_areas == original_areas
    assert any(part.layer == "CUT" for part in imported)
    assert any(part.layer == "MARK" for part in imported)


def test_dxf_entity_colors_round_trip_for_outer_and_hole(tmp_path):
    outer, holes = ring(20, 8)
    source = Part(
        name="Colored washer",
        outer=outer,
        holes=holes,
        layer="CUT",
        dxf_color=7,
        hole_layers=["MARK"],
        hole_colors=[3],
    )
    path = tmp_path / "colored.dxf"

    export_parts_dxf(path, [source])
    imported = import_dxf(path)

    assert len(imported) == 1
    assert imported[0].dxf_color == 7
    assert imported[0].hole_layers == ["MARK"]
    assert imported[0].hole_colors == [3]


def test_line_segments_are_joined_into_a_closed_part(tmp_path):
    dxf = "\n".join([
        "0", "SECTION", "2", "ENTITIES",
        "0", "LINE", "8", "CUT", "10", "0", "20", "0", "11", "20", "21", "0",
        "0", "LINE", "8", "CUT", "10", "20", "20", "0", "11", "20", "21", "10",
        "0", "LINE", "8", "CUT", "10", "20", "20", "10", "11", "0", "21", "10",
        "0", "LINE", "8", "CUT", "10", "0", "20", "10", "11", "0", "21", "0",
        "0", "ENDSEC", "0", "EOF", "",
    ])
    path = tmp_path / "lines.dxf"
    path.write_text(dxf, encoding="ascii")
    imported = import_dxf(path)
    assert len(imported) == 1
    assert isclose(float(imported[0].metrics()["area"]), 200.0)


def test_remnant_dxf_round_trip_preserves_irregular_boundary_and_exclusion(tmp_path):
    sheet = Sheet(
        name="Reusable remnant",
        outer=[(0, 0), (100, 0), (90, 60), (0, 50)],
        exclusions=[[(20, 20), (35, 20), (35, 35), (20, 35)]],
        source="remnant",
    )
    path = tmp_path / "remnant.dxf"

    export_remnant_dxf(path, [sheet])
    imported = import_remnant_dxf(path)

    assert len(imported) == 1
    assert imported[0].source == "remnant-dxf"
    assert isclose(float(imported[0].metrics()["area"]), float(sheet.metrics()["area"]), rel_tol=1e-4)
    assert len(imported[0].exclusions) == 1


def test_combined_remnant_dxf_keeps_multiple_locally_originated_sheets_separate(tmp_path):
    sheets = [
        Sheet(name="Remnant A", outer=rectangle(100, 60),
              exclusions=[[(10, 10), (20, 10), (20, 20), (10, 20)]], source="remnant"),
        Sheet(name="Remnant B", outer=rectangle(80, 50),
              exclusions=[[(30, 15), (40, 15), (40, 25), (30, 25)]], source="remnant"),
    ]
    path = tmp_path / "multiple-remnants.dxf"
    export_remnant_dxf(path, sheets)

    loops = [loop for loop in analyze_dxf(path).loops if loop.layer == "REMNANT"]
    assert len(loops) == 2
    from shapely.geometry import Polygon
    first, second = sorted((Polygon(loop.points) for loop in loops), key=lambda shape: shape.bounds[0])
    assert first.disjoint(second)
    assert second.bounds[0] >= first.bounds[2] + 20 - 1e-8
    imported = import_remnant_dxf(path)
    assert len(imported) == 2
    assert sorted(round(sheet.metrics()["area"]) for sheet in imported) == [4000, 6000]


def test_phase2_layout_export_separates_sheets_in_combined_dxf(tmp_path):
    part = Part(id="PART-A", outer=rectangle(12, 8), name="Widget")
    layouts = [LayoutSheet(index=i, sheet_id=f"SHEET-{i}", name=f"Sheet {i}", outer=rectangle(60, 40))
               for i in range(2)]
    placements = [Placement(part_id=part.id, part_name=part.name, sheet_id=layout.sheet_id,
                            sheet_index=i, copy_index=1, rotation=0, translation=(3, 4),
                            outer=[(3, 4), (15, 4), (15, 12), (3, 12)])
                  for i, layout in enumerate(layouts)]
    path = tmp_path / "phase2-multi.dxf"
    export_layout_dxf(path, layouts, placements, single_layer=True, output_sheets=True)
    part_loops = [loop for loop in analyze_dxf(path).loops if loop.layer == "PARTS"]
    assert len(part_loops) == 2
    bounds = sorted(polygon_area(loop.points) for loop in part_loops)
    assert bounds == [96, 96]
    from shapely.geometry import Polygon
    lefts = sorted(Polygon(loop.points).bounds[0] for loop in part_loops)
    rights = sorted(Polygon(loop.points).bounds[2] for loop in part_loops)
    assert lefts[1] > lefts[0] and lefts[1] >= rights[0]


def _circle_dxf(radius: float, units_code: int = 4) -> str:
    return "\n".join(["0", "SECTION", "2", "HEADER", "9", "$INSUNITS", "70", str(units_code),
                      "0", "ENDSEC", "0", "SECTION", "2", "ENTITIES",
                      "0", "CIRCLE", "8", "CUT", "62", "3", "10", "0", "20", "0", "40", str(radius),
                      "0", "ENDSEC", "0", "EOF", ""])


def test_circle_import_uses_geometric_tolerance_and_exact_area_perimeter(tmp_path):
    path = tmp_path / "circle.dxf"
    path.write_text(_circle_dxf(10), encoding="ascii")
    coarse = import_dxf(path, curve_tolerance=0.1)[0]
    fine = import_dxf(path, curve_tolerance=0.001)[0]
    expected_area, expected_perimeter = 100 * __import__("math").pi, 20 * __import__("math").pi
    assert coarse.metrics()["area"] == expected_area
    assert coarse.metrics()["cut_length"] == expected_perimeter
    assert len(fine.outer) > len(coarse.outer)
    from shapely.geometry import Polygon as Shape
    assert abs(Shape(fine.outer).hausdorff_distance(Shape(coarse.outer))) > 0
    assert coarse.curve_error_bound == 0.1
    assert coarse.curve_sources[0]["type"] == "CIRCLE"
    from math import cos, pi
    sagitta = 10.0 * (1.0 - cos(pi / len(coarse.outer)))
    assert sagitta <= 0.1 + 1e-12


def test_inches_are_converted_to_mm_and_original_unit_metadata_is_preserved(tmp_path):
    path = tmp_path / "inch.dxf"
    path.write_text(_circle_dxf(1, units_code=1), encoding="ascii")
    part = import_dxf(path)[0]
    assert part.source_units == "Inches"
    assert isclose(max(x for x, _ in part.outer) - min(x for x, _ in part.outer), 50.8, abs_tol=1e-8)
    assert isclose(part.metrics()["area"], 25.4**2 * __import__("math").pi, rel_tol=1e-12)


def test_bulge_semicircle_polyline_has_exact_metrics_and_round_trips_as_bulges(tmp_path):
    dxf = "\n".join(["0", "SECTION", "2", "ENTITIES", "0", "LWPOLYLINE", "8", "CUT",
                      "90", "2", "70", "1", "10", "-5", "20", "0", "42", "1",
                      "10", "5", "20", "0", "42", "1", "0", "ENDSEC", "0", "EOF", ""])
    source = tmp_path / "bulge.dxf"
    source.write_text(dxf, encoding="ascii")
    imported = import_dxf(source, curve_tolerance=0.005)
    assert len(imported) == 1
    part = imported[0]
    assert isclose(part.metrics()["area"], 25 * __import__("math").pi, rel_tol=1e-12)
    assert isclose(part.metrics()["cut_length"], 10 * __import__("math").pi, rel_tol=1e-12)
    output = tmp_path / "bulge-roundtrip.dxf"
    export_part_dxf(output, part, CadExportSettings(dxf_version="R2013"))
    text = output.read_text(encoding="utf-8")
    assert text.count("LWPOLYLINE") == 1
    assert text.count("42\n1") == 2
    assert isclose(import_dxf(output)[0].metrics()["area"], part.metrics()["area"], rel_tol=1e-12)


def test_circle_standalone_export_preserves_circle_entity_and_units(tmp_path):
    source = tmp_path / "circle.dxf"
    source.write_text(_circle_dxf(3), encoding="ascii")
    part = import_dxf(source)[0]
    output = tmp_path / "circle-out.dxf"
    export_part_dxf(output, part, CadExportSettings(drawing_units="Inches"))
    text = output.read_text(encoding="utf-8")
    assert "\nCIRCLE\n" in text
    assert "\n$INSUNITS\n70\n1\n" in text
    restored = import_dxf(output)[0]
    assert isclose(restored.metrics()["area"], part.metrics()["area"], rel_tol=1e-12)
    assert isclose(restored.metrics()["cut_length"], part.metrics()["cut_length"], rel_tol=1e-12)


def test_large_repair_tolerance_does_not_discard_tiny_circle_or_hole(tmp_path):
    dxf = "\n".join(["0", "SECTION", "2", "ENTITIES",
                      "0", "CIRCLE", "8", "CUT", "10", "0", "20", "0", "40", "0.02",
                      "0", "CIRCLE", "8", "CUT", "10", "0", "20", "0", "40", "0.005",
                      "0", "ENDSEC", "0", "EOF", ""])
    path = tmp_path / "tiny.dxf"
    path.write_text(dxf, encoding="ascii")
    part = import_dxf(path, tolerance=1.0, curve_tolerance=0.0001)[0]
    assert len(part.holes) == 1
    assert part.metrics()["area"] > 0
    assert part.metrics()["cut_length"] > 0


def test_curve_metadata_and_tolerances_persist_in_project(tmp_path):
    source = tmp_path / "circle.dxf"
    source.write_text(_circle_dxf(4), encoding="ascii")
    part = import_dxf(source, curve_tolerance=0.002)[0]
    project = tmp_path / "curves.nestproj"
    from nestingstudio.project_io import load_project, save_project
    save_project(project, [part], [], {"cad_import": {"curve_tolerance_mm": 0.002}})
    parts, _sheets, settings, _result = load_project(project)
    assert settings["cad_import"]["curve_tolerance_mm"] == 0.002
    assert parts[0].curve_sources == part.curve_sources
    assert parts[0].curve_metrics == part.curve_metrics
    assert parts[0].source_units == part.source_units
    assert parts[0].metrics() == part.metrics()


def test_quadratic_rational_spline_uses_adaptive_knot_based_evaluation():
    from nestingstudio.dxf import _spline_points
    data = [(71, "2"), (40, "0"), (40, "0"), (40, "0"),
            (40, "1"), (40, "1"), (40, "1"),
            (10, "0"), (20, "0"), (10, "1"), (20, "2"), (10, "2"), (20, "0")]
    points = _spline_points(data, closed=False, curve_tolerance=0.01)
    assert points[0] == (0.0, 0.0)
    assert points[-1] == (2.0, 0.0)
    assert any(isclose(x, 1.0, abs_tol=1e-10) and isclose(y, 1.0, abs_tol=1e-10)
               for x, y in points)
    assert len(points) > 9


def test_bad_curve_tessellation_tolerance_is_rejected(tmp_path):
    from nestingstudio.dxf import analyze_dxf
    path = tmp_path / "empty.dxf"
    path.write_text("0\nSECTION\n2\nENTITIES\n0\nENDSEC\n0\nEOF\n", encoding="ascii")
    for tolerance in (0.0, -1.0, float("inf")):
        try:
            analyze_dxf(path, curve_tolerance=tolerance)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid curve tolerance was accepted")


def test_arc_join_keeps_source_arc_metadata_and_adaptive_boundary(tmp_path):
    dxf = "\n".join(["0", "SECTION", "2", "ENTITIES",
                      "0", "ARC", "8", "CUT", "62", "5", "10", "0", "20", "0", "40", "5", "50", "0", "51", "180",
                      "0", "LINE", "8", "CUT", "10", "-5", "20", "0", "11", "5", "21", "0",
                      "0", "ENDSEC", "0", "EOF", ""])
    path = tmp_path / "arc-semicircle.dxf"
    path.write_text(dxf, encoding="ascii")
    part = import_dxf(path, curve_tolerance=0.002)[0]
    assert len(part.outer) > 20
    assert part.curve_sources[0]["type"] == "TESSSELLATED_LOOP"
    assert part.curve_sources[0]["original_curves"][0]["type"] == "ARC"
    assert part.curve_sources[0]["original_curves"][0]["color"] == 5


def test_curved_part_nests_with_conservative_curve_envelope_and_validates(tmp_path):
    from nestingstudio.nesting import SolverConfig, nest_parts
    from nestingstudio.progressive import validate_candidate
    from nestingstudio.models import Sheet
    from nestingstudio.geometry import rectangle
    source = tmp_path / "two-circles.dxf"
    dxf = "\n".join(["0", "SECTION", "2", "ENTITIES",
                      "0", "CIRCLE", "8", "CUT", "10", "0", "20", "0", "40", "4",
                      "0", "CIRCLE", "8", "CUT", "10", "0", "20", "0", "40", "2",
                      "0", "ENDSEC", "0", "EOF", ""])
    source.write_text(dxf, encoding="ascii")
    part = import_dxf(source, curve_tolerance=0.01)[0]
    part.quantity = 2
    stock = [Sheet(outer=rectangle(20, 12))]
    config = SolverConfig(candidate_grid=12, spacing=0)
    result = nest_parts([part], stock, config)
    assert result.placed_count == 2
    assert validate_candidate([part], stock, result, config)

