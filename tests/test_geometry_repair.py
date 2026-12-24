from math import isclose

from nestingstudio.dxf import analyze_dxf, import_dxf
from nestingstudio.geometry import rectangle, validate_polygon


def _line(code: str, layer: str, x1: float, y1: float, x2: float, y2: float) -> list[str]:
    return ["0", code, "8", layer, "10", str(x1), "20", str(y1), "11", str(x2), "21", str(y2)]


def test_repair_preview_removes_duplicates_and_closes_near_gap(tmp_path):
    lines = ["0", "SECTION", "2", "ENTITIES"]
    lines += _line("LINE", "CUT", 0, 0, 20, 0)
    lines += _line("LINE", "CUT", 0, 0, 20, 0)
    lines += _line("LINE", "CUT", 20, 0, 20, 10)
    lines += _line("LINE", "CUT", 20, 10, 0, 10)
    lines += _line("LINE", "CUT", 0, 10, 0.002, 0)
    lines += ["0", "ENDSEC", "0", "EOF", ""]
    path = tmp_path / "dirty.dxf"
    path.write_text("\n".join(lines), encoding="ascii")

    preview = analyze_dxf(path, tolerance=0.01)

    assert len(preview.loops) == 1
    assert preview.duplicate_entities_removed == 1
    assert preview.endpoints_snapped >= 1
    assert preview.open_contours == 0
    assert validate_polygon(preview.loops[0].points).valid


def test_repair_preview_reports_open_contours(tmp_path):
    lines = ["0", "SECTION", "2", "ENTITIES"] + _line("LINE", "CUT", 0, 0, 20, 0) + ["0", "ENDSEC", "0", "EOF", ""]
    path = tmp_path / "open.dxf"
    path.write_text("\n".join(lines), encoding="ascii")

    preview = analyze_dxf(path)

    assert preview.loops == []
    assert preview.open_contours == 1
    assert any(issue.kind == "open-contour" for issue in preview.issues)


def test_spline_is_discretized_and_hole_layer_metadata_is_retained(tmp_path):
    dxf = "\n".join([
        "0", "SECTION", "2", "ENTITIES",
        "0", "SPLINE", "8", "SPLINE", "70", "1", "71", "1",
        "40", "0", "40", "0", "40", "1", "40", "2", "40", "3", "40", "4", "40", "4",
        "10", "40", "20", "0", "10", "60", "20", "0", "10", "60", "20", "20",
        "10", "40", "20", "20", "10", "40", "20", "0",
        "0", "LWPOLYLINE", "8", "CUT", "62", "7", "90", "4", "70", "1",
        "10", "0", "20", "0", "10", "20", "20", "0", "10", "20", "20", "20", "10", "0", "20", "20",
        "0", "LWPOLYLINE", "8", "MARK", "62", "3", "90", "4", "70", "1",
        "10", "5", "20", "5", "10", "15", "20", "5", "10", "15", "20", "15", "10", "5", "20", "15",
        "0", "ENDSEC", "0", "EOF", "",
    ])
    path = tmp_path / "spline-and-hole.dxf"
    path.write_text(dxf, encoding="ascii")

    preview = analyze_dxf(path)
    imported = import_dxf(path)

    assert any(loop.source_type == "SPLINE" for loop in preview.loops)
    assert imported
    part = next(part for part in imported if part.hole_layers)
    assert part.hole_layers == ["MARK"]
    assert part.hole_colors == [3]
    assert isclose(float(part.metrics()["area"]), 300.0, rel_tol=0.05)
