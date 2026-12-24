import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
from pypdf import PdfReader
from shapely.geometry import Polygon as ShapelyPolygon

from nestingstudio.cad_export import (
    CadExportSettings,
    ODA_OUTPUT_VERSIONS,
    OdaFileConverterAdapter,
    export_layout_dxf,
    export_layout_pdf,
    export_layout_raster,
    export_layout_svg,
    export_part_dxf,
)
from nestingstudio.dxf import analyze_dxf, import_dxf
from nestingstudio.geometry import rectangle
from nestingstudio.models import LayoutSheet, Part, Placement, Sheet
from nestingstudio.ui.main_window import ExportPage


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def cad_fixture():
    part = Part(
        id="PART-42", name="Bearing plate", outer=[(10, 20), (70, 20), (70, 50), (10, 50)],
        holes=[[(30, 28), (40, 28), (40, 38), (30, 38)]], material="Steel", thickness=3,
        layer="ETCH", dxf_color=3, hole_layers=["ENGRAVE"], hole_colors=[2],
    )
    layout = LayoutSheet(
        index=0, sheet_id="SHEET-5", name="Stock 1", outer=rectangle(120, 80),
        exclusions=[[(90, 50), (110, 50), (110, 70), (90, 70)]],
        material="Steel", thickness=3,
    )
    placement = Placement(
        part_id=part.id, part_name=part.name, sheet_id=layout.sheet_id,
        sheet_index=0, copy_index=0, rotation=0, translation=(10, 20),
        outer=part.outer, holes=part.holes, layer=part.layer, color=part.color,
        dxf_color=part.dxf_color, hole_layers=part.hole_layers, hole_colors=part.hole_colors,
    )
    return [part], [layout], [placement]


@pytest.mark.parametrize("version", ["R12", "R2000", "R2007", "R2018"])
def test_dxf_roundtrip_preserves_geometry_layers_colors_holes_and_units(tmp_path, version):
    parts, layouts, placements = cad_fixture()
    path = tmp_path / f"layout-{version}.dxf"
    settings = CadExportSettings(dxf_version=version, drawing_units="Millimeters")
    export_layout_dxf(path, layouts, placements, parts, settings)
    raw = path.read_text(encoding="utf-8")
    assert "$ACADVER" in raw
    assert "AC1009" in raw if version == "R12" else True
    assert "AC1032" in raw if version == "R2018" else True
    assert "$INSUNITS" in raw and "ENGRAVE" in raw and "PART_IDS" in raw
    loops = analyze_dxf(path).loops
    by_layer = {loop.layer: loop for loop in loops}
    assert set(by_layer) >= {"ETCH", "ENGRAVE", "SHEETS", "SHEET_EXCLUSIONS"}
    assert by_layer["ETCH"].color == 3
    assert by_layer["ENGRAVE"].color == 2
    part_path = tmp_path / f"part-{version}.dxf"
    export_part_dxf(part_path, parts[0], settings)
    imported = import_dxf(part_path)
    assert len(imported) == 1
    restored = imported[0]
    assert restored.layer == "ETCH"
    assert restored.dxf_color == 3
    assert restored.hole_layers == ["ENGRAVE"]
    assert restored.hole_colors == [2]
    assert len(restored.outer) == len(parts[0].outer)
    for actual, expected in zip(restored.outer, parts[0].outer):
        assert actual == pytest.approx(expected)
    for actual, expected in zip(restored.holes[0], parts[0].holes[0]):
        assert actual == pytest.approx(expected)
    assert restored.metrics()["area"] == pytest.approx(parts[0].metrics()["area"])
    assert ShapelyPolygon(restored.outer, restored.holes).is_valid


def test_dxf_inches_converts_mm_coordinates_and_single_layer_is_explicit(tmp_path):
    parts, layouts, placements = cad_fixture()
    path = tmp_path / "inch.dxf"
    settings = CadExportSettings(drawing_units="Inches", single_layer=True, include_sheet_boundaries=False)
    export_layout_dxf(path, layouts, placements, parts, settings)
    raw = path.read_text(encoding="utf-8")
    assert "9\n$INSUNITS\n70\n1" in raw
    assert "PARTS" in raw and "ETCH" not in raw and "ENGRAVE" not in raw
    loops = analyze_dxf(path).loops
    outer = next(loop for loop in loops if loop.source_type in {"LWPOLYLINE", "POLYLINE"})
    # Import converts the inch coordinates identified by $INSUNITS back to mm.
    assert max(x for x, _y in outer.points) == pytest.approx(70)
    assert outer.color == 3


def test_combined_multisheet_dxf_offsets_local_sheet_geometry_without_overlap(tmp_path):
    part = Part(id="MULTI-PART", name="Repeated panel", outer=rectangle(20, 12), dxf_color=4)
    layouts = [
        LayoutSheet(index=i, sheet_id=f"S-{i}", name=f"Sheet {i}", outer=rectangle(100, 70))
        for i in range(2)
    ]
    placements = [
        Placement(part_id=part.id, part_name=part.name, sheet_id=layout.sheet_id,
                  sheet_index=i, copy_index=1, rotation=0, translation=(5, 5),
                  outer=[(5, 5), (25, 5), (25, 17), (5, 17)],
                  layer=part.layer, color=part.color, dxf_color=part.dxf_color)
        for i, layout in enumerate(layouts)
    ]
    path = tmp_path / "two-sheets.dxf"
    export_layout_dxf(path, layouts, placements, [part],
                      CadExportSettings(include_sheet_boundaries=True,
                                        include_part_ids=False, include_part_names=False))
    loops = analyze_dxf(path).loops
    part_loops = [loop for loop in loops if loop.layer == "CUT"]
    sheet_loops = [loop for loop in loops if loop.layer == "SHEETS"]
    assert len(part_loops) == 2 and len(sheet_loops) == 2
    assert sorted(ShapelyPolygon(loop.points).area for loop in part_loops) == pytest.approx([240, 240])
    part_shapes = sorted((ShapelyPolygon(loop.points) for loop in part_loops), key=lambda shape: shape.bounds[0])
    assert part_shapes[1].bounds[0] >= part_shapes[0].bounds[2]
    sheet_bounds = sorted(ShapelyPolygon(loop.points).bounds[0] for loop in sheet_loops)
    assert sheet_bounds[1] - sheet_bounds[0] >= 120


def test_individual_repaired_part_export_preserves_hole_metadata(tmp_path):
    parts, _layouts, _placements = cad_fixture()
    path = tmp_path / "repaired-part.dxf"
    export_part_dxf(path, parts[0], CadExportSettings(dxf_version="R2000"))
    restored = import_dxf(path)[0]
    assert restored.id != parts[0].id  # DXF geometry does not define application project IDs.
    assert restored.layer == parts[0].layer
    assert restored.hole_layers == parts[0].hole_layers
    assert restored.metrics()["area"] == pytest.approx(parts[0].metrics()["area"])


def test_svg_is_vector_with_physical_mm_size_and_ids(tmp_path, qapp):
    parts, layouts, placements = cad_fixture()
    path = tmp_path / "sheet.svg"
    export_layout_svg(path, layouts[0], placements, parts,
                      CadExportSettings(include_part_ids=True, include_part_names=True))
    xml = ET.parse(path).getroot()
    assert xml.tag.endswith("svg")
    assert "mm" in xml.attrib["width"] and "mm" in xml.attrib["height"]
    assert "PART-42" in path.read_text(encoding="utf-8")
    assert len(list(xml.iter())) > 5
    assert float(xml.attrib["viewBox"].split()[2]) == pytest.approx(130)


def test_pdf_is_valid_vector_multi_page_a4_a3_orientation_and_scale(tmp_path, qapp):
    parts, layouts, placements = cad_fixture()
    second = LayoutSheet(1, "SHEET-6", "Stock 2", rectangle(80, 40), [], "Steel", 3)
    path = tmp_path / "layouts.pdf"
    export_layout_pdf(path, layouts + [second], placements, parts,
                      CadExportSettings(page_size="A4", orientation="Portrait", print_scale=0))
    pdf = PdfReader(path)
    assert len(pdf.pages) == 2
    assert float(pdf.pages[0].mediabox.height) > float(pdf.pages[0].mediabox.width)
    content = pdf.pages[0]["/Contents"].get_data()
    assert len(content) > 1000 and b" m" in content and b" l" in content
    assert not pdf.pages[0].get("/Resources", {}).get("/XObject")
    pdf_text = " ".join((pdf.pages[0].extract_text() or "").split())
    assert "Stock 1" in pdf_text and "Fit to page" in pdf_text
    a3 = tmp_path / "layout-a3.pdf"
    export_layout_pdf(a3, layouts, placements, parts,
                      CadExportSettings(page_size="A3", orientation="Landscape", print_scale=.1))
    page = PdfReader(a3).pages[0]
    assert float(page.mediabox.width) > float(page.mediabox.height)


@pytest.mark.parametrize("fmt,suffix", [("PNG", ".png"), ("JPEG", ".jpg")])
def test_raster_export_pixels_follow_configured_dpi_and_is_readable(tmp_path, fmt, suffix, qapp):
    parts, layouts, placements = cad_fixture()
    path = tmp_path / ("layout" + suffix)
    export_layout_raster(path, layouts[0], placements, parts,
                         CadExportSettings(raster_dpi=150), fmt)
    image = QImage(str(path))
    assert not image.isNull()
    assert image.width() == pytest.approx(round(130 * 150 / 25.4), abs=1)
    assert image.height() == pytest.approx(round(90 * 150 / 25.4), abs=1)
    assert image.dotsPerMeterX() == pytest.approx(round(150 / .0254), abs=1)


def test_export_validation_reports_bad_settings_and_excessive_raster(tmp_path):
    with pytest.raises(ValueError, match="Unsupported DXF version"):
        CadExportSettings(dxf_version="R2025")
    with pytest.raises(ValueError, match="page size"):
        CadExportSettings(page_size="Letter")
    parts, _layouts, _placements = cad_fixture()
    huge = LayoutSheet(0, "HUGE", "Huge", rectangle(100_000, 100_000), [], "Steel", 1)
    with pytest.raises(ValueError, match="pixels"):
        export_layout_raster(tmp_path / "huge.png", huge, [], parts,
                             CadExportSettings(raster_dpi=1200))


def test_oda_adapter_detection_and_actionable_missing_converter_error(tmp_path, monkeypatch):
    fake_executable = tmp_path / "ODAFileConverter.exe"
    fake_executable.write_bytes(b"not executed by detection test")
    detected = OdaFileConverterAdapter(fake_executable)
    assert detected.available
    adapter = OdaFileConverterAdapter()
    monkeypatch.setattr(adapter, "executable", None)
    with pytest.raises(RuntimeError, match="Download it from https://www.opendesign.com.*commercial rights"):
        adapter.convert_to_dxf(tmp_path / "input.dwg", tmp_path / "out")


@pytest.mark.parametrize("target", ["DXF", "DWG"])
def test_oda_conversion_uses_documented_batch_arguments_and_preserves_input(tmp_path, monkeypatch, target):
    source = tmp_path / f"source.{target.lower() if target == 'DWG' else 'dxf'}"
    source.write_bytes(b"original CAD bytes")
    executable = tmp_path / "ODAFileConverter.exe"
    executable.write_bytes(b"converter fixture")
    adapter = OdaFileConverterAdapter(executable)
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        output = Path(args[2]) / f"{source.stem}.{target.lower()}"
        output.write_bytes(b"converted fixture")
        class Result:
            returncode = 0
            stdout = ""
            stderr = ""
        return Result()

    monkeypatch.setattr("nestingstudio.cad_export.subprocess.run", fake_run)
    output = adapter._convert(source, tmp_path / "converted", target, "ACAD2013")
    assert output.read_bytes() == b"converted fixture"
    assert source.read_bytes() == b"original CAD bytes"
    args, kwargs = calls[0]
    assert args[3:] == ["ACAD2013", target, "0", "1"]
    assert kwargs["timeout"] == 120.0
    assert kwargs["capture_output"] and kwargs["text"]


def test_oda_output_version_validation_and_failure_diagnostics(tmp_path, monkeypatch):
    source = tmp_path / "drawing.dxf"
    source.write_text("DXF")
    fake_executable = tmp_path / "fake.exe"
    fake_executable.write_bytes(b"fixture")
    adapter = OdaFileConverterAdapter(fake_executable)
    with pytest.raises(ValueError, match="Unsupported ODA output version"):
        adapter._convert(source, tmp_path / "out", "DWG", "ACAD2022")
    with pytest.raises(ValueError, match="positive number"):
        adapter._convert(source, tmp_path / "out", "DWG", timeout=0)
    monkeypatch.setattr("nestingstudio.cad_export.subprocess.run",
                        lambda *args, **kwargs: type("Result", (), {"returncode": 9, "stderr": "bad drawing", "stdout": ""})())
    with pytest.raises(RuntimeError, match="exit 9.*bad drawing"):
        adapter._convert(source, tmp_path / "out", "DWG")
    with pytest.raises(FileNotFoundError, match="does not exist"):
        adapter._convert(tmp_path / "missing.dxf", tmp_path / "out", "DWG")


def test_export_workspace_exposes_settings_preview_and_adapter_status(qapp):
    page = ExportPage()
    parts, layouts, placements = cad_fixture()
    from nestingstudio.models import NestResult
    result = NestResult(placements=placements, layouts=layouts)
    page.set_result(result, parts)
    page.set_parts_available(parts)
    assert page.layout_button.isEnabled()
    assert page.single_part_button.isEnabled()
    assert page.preview.scene().items()
    assert page.dxf_version.currentData() == "R2013"
    assert page.dwg_version.currentData() == ODA_OUTPUT_VERSIONS["R2018"]
    assert "not detected" in page.dwg_status.text().lower() or "detected at" in page.dwg_status.text().lower()
    page.drawing_units.setCurrentText("Inches")
    page.include_names.setChecked(True)
    assert page.settings().drawing_units == "Inches"
    assert page.settings().include_part_names is True
    page.close()
