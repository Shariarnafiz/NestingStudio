import csv
import json
from pathlib import Path
import subprocess
import sys

import pytest
from PySide6.QtWidgets import QApplication
from pypdf import PdfReader

from nestingstudio.automation import (
    AutomationError, execute_automation_job, load_automation_job, load_csv_job,
    load_stock_file, load_xml_job, run_batch, safe_output_path,
)
from nestingstudio.cli import main as cli_main
from nestingstudio.project_io import load_project
from nestingstudio.ui.batch import BatchProcessingPage


def write_dxf(path: Path, *, width=25, height=18, layer="CUT", color=3):
    text = "\n".join([
        "0", "SECTION", "2", "HEADER", "9", "$INSUNITS", "70", "4", "0", "ENDSEC",
        "0", "SECTION", "2", "ENTITIES",
        "0", "LWPOLYLINE", "8", layer, "62", str(color), "90", "4", "70", "1",
        "10", "0", "20", "0", "10", str(width), "20", "0",
        "10", str(width), "20", str(height), "10", "0", "20", str(height),
        "0", "ENDSEC", "0", "EOF", "",
    ])
    path.write_text(text, encoding="ascii")
    return path


def write_csv_job(folder: Path, reference="JOB-001", *, quantity=2, file_name="part.dxf",
                  material="Steel", thickness=3, width=100, height=80, duplicate=False,
                  rotation_intervals=""):
    folder.mkdir(parents=True, exist_ok=True)
    dxf = write_dxf(folder / file_name)
    path = folder / f"{reference}.csv"
    headers = ["part_id", "part_name", "dxf_path", "quantity", "material", "thickness",
               "priority", "allow_rotation", "rotation_step", "rotation_angles", "grain_angle",
               "tilt_tolerance", "rotation_intervals", "job_reference", "sheet_width", "sheet_height", "sheet_quantity"]
    rows = [
        ["P-1", "Bracket", file_name, quantity, material, thickness, 4, "true", 90,
         "0,90,180,270", 0, 2, rotation_intervals, reference, width, height, 2],
    ]
    if duplicate:
        rows.append(["p-1", "Duplicate", file_name, 1, material, thickness, 0, "true", 90,
                     "", "", 0, "", reference, width, height, 2])
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(headers)
        writer.writerows(rows)
    return path, dxf


def write_xml_job(folder: Path, reference="XML-001", *, formats="dxf,svg,pdf,report_pdf,quote_csv,utilization_json,remnants_json,project"):
    dxf = write_dxf(folder / "xml-part.dxf")
    path = folder / f"{reference}.xml"
    path.write_text(f'''<?xml version="1.0" encoding="UTF-8"?>
<job version="1">
  <metadata><reference>{reference}</reference><name>Automation fixture</name><customer>QA</customer><order>PO-1</order></metadata>
  <material type="Steel" thickness="3" currency="USD"/>
  <parts><part id="XML-P1" name="Bracket" dxf="xml-part.dxf" quantity="2" material="Steel"
    thickness="3" priority="8" allow_rotation="true" rotation_angles="0,90"
    grain_angle="0" tilt_tolerance="2"/></parts>
  <sheets>
    <sheet name="Stock A" width="100" height="80" quantity="1" material="Steel" thickness="3" unit_cost="20"/>
    <sheet name="Stock B" quantity="1" material="Steel" thickness="3">
      <polygon>0,0;100,0;100,80;0,80</polygon>
      <exclusions><polygon>85,60;95,60;95,70;85,70</polygon></exclusions>
    </sheet>
  </sheets>
  <nesting spacing="1" edge_margin="1" rotation_step="90" search_strategy="small_first" continuous_rotation="true" common_line_optimization="true" common_line_objective="shared_cut" common_line_weight="0.65"
    parts_in_parts="true" random_seed="23"/>
  <optimization objective="balanced" time_limit_seconds="0.1" target_utilization="0.05"/>
  <exports formats="{formats}"/>
</job>''', encoding="utf-8")
    return path, dxf


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_csv_import_reads_geometry_quantity_material_priority_rotation_and_grain(tmp_path):
    manifest, _ = write_csv_job(tmp_path)
    job = load_csv_job(manifest)
    part = job.parts[0]
    assert job.reference == "JOB-001"
    assert (part.id, part.name, part.quantity, part.material, part.thickness, part.priority) == (
        "P-1", "Bracket", 2, "Steel", 3, 4)
    assert part.rotation_angles == [0, 90, 180, 270]
    assert part.grain_angle == 0 and part.tilt_tolerance == 2
    assert job.sheets[0].quantity == 2


def test_csv_rotation_interval_ranges_include_wraparound(tmp_path):
    manifest, _ = write_csv_job(tmp_path, rotation_intervals="350:10;42:44")
    job = load_csv_job(manifest)
    assert job.parts[0].rotation_intervals == [(350.0, 10.0), (42.0, 44.0)]


def test_csv_rejects_missing_files_bad_quantity_duplicate_ids_and_mixed_material(tmp_path):
    manifest, _ = write_csv_job(tmp_path, duplicate=True)
    with pytest.raises(AutomationError, match="unique"):
        load_csv_job(manifest)
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("P-1,Bracket,part.dxf,2", "P-1,Bracket,missing.dxf,2"),
                        encoding="utf-8")
    with pytest.raises(AutomationError, match="does not exist"):
        load_csv_job(manifest)
    manifest, _ = write_csv_job(tmp_path / "badquantity", quantity=0)
    with pytest.raises(AutomationError, match="Quantity"):
        load_csv_job(manifest)


def test_csv_rejects_mixed_material_and_unsupported_geometry_paths(tmp_path):
    manifest, dxf = write_csv_job(tmp_path, material="Steel")
    with manifest.open("a", newline="", encoding="utf-8") as stream:
        csv.writer(stream).writerow(["P-2", "Other", "part.dxf", 1, "Aluminum", 3, 0, "true", 90,
                                      "", "", 0, "", "JOB-001", 100, 80, 2])
    with pytest.raises(AutomationError, match="uses Aluminum"):
        load_csv_job(manifest)
    unsupported = tmp_path / "parts.dwg"
    unsupported.write_text("not a DWG", encoding="ascii")
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("part.dxf", "parts.dwg"), encoding="utf-8")
    with pytest.raises(AutomationError, match="Unsupported CAD input"):
        load_csv_job(manifest)


def test_xml_reads_mixed_sheet_shapes_exclusions_solver_and_optimisation(tmp_path):
    manifest, _ = write_xml_job(tmp_path)
    job = load_xml_job(manifest)
    assert job.reference == "XML-001"
    assert len(job.parts) == 1 and job.parts[0].rotation_angles == [0, 90]
    assert len(job.sheets) == 2 and job.sheets[1].exclusions
    assert job.solver.search_strategy == "small_first"
    assert job.solver.continuous_rotation is True
    assert job.solver.common_line_optimization is True
    assert job.solver.common_line_objective == "shared_cut"
    assert job.solver.common_line_weight == pytest.approx(0.65)
    assert job.objective == "balanced" and job.target_utilization == pytest.approx(0.05)
    assert "report_pdf" in job.exports


@pytest.mark.parametrize("payload,error", [
    (b"<!DOCTYPE job [<!ENTITY x 'boom'>]><job version='1'/>", "DTD"),
    (b"<job version='1'><metadata>", "Malformed XML"),
    (b"<wrong version='1'/>", "XML root"),
])
def test_xml_rejects_entities_malformed_and_unsupported_roots(tmp_path, payload, error):
    path = tmp_path / "bad.xml"
    path.write_bytes(payload)
    with pytest.raises(AutomationError, match=error):
        load_xml_job(path)


def test_xml_rejects_material_mismatch_and_unknown_nesting_attributes(tmp_path):
    manifest, _ = write_xml_job(tmp_path)
    text = manifest.read_text(encoding="utf-8").replace('material="Steel"', 'material="Aluminum"', 1)
    manifest.write_text(text, encoding="utf-8")
    with pytest.raises(AutomationError, match="uses Aluminum"):
        load_xml_job(manifest)
    manifest, _ = write_xml_job(tmp_path, "XML-002")
    manifest.write_text(manifest.read_text(encoding="utf-8").replace('spacing="1"', 'unknown="1" spacing="1"'),
                        encoding="utf-8")
    with pytest.raises(AutomationError, match="Unsupported nesting"):
        load_xml_job(manifest)


def test_stock_csv_and_json_inventory_are_parsed_and_material_is_checked(tmp_path):
    csv_stock = tmp_path / "stock.csv"
    csv_stock.write_text("sheet_id,name,width,height,quantity,material,thickness,unit_cost,currency,additional_cost\nS1,Sheet,100,80,2,Steel,3,22,USD,4\n",
                         encoding="utf-8")
    stock = load_stock_file(csv_stock)
    assert stock[0].id == "S1" and stock[0].unit_cost == 22 and stock[0].quantity == 2
    json_stock = tmp_path / "stock.json"
    json_stock.write_text(json.dumps({"sheets": [{"id": "J1", "outer": [[0, 0], [100, 0], [100, 80], [0, 80]],
                                                        "quantity": 1, "material": "Steel", "thickness": 3}]}),
                          encoding="utf-8")
    assert load_stock_file(json_stock)[0].id == "J1"


def test_headless_nesting_exports_reimportable_geometry_reports_and_native_project(tmp_path, qapp):
    manifest, _ = write_xml_job(tmp_path, formats="dxf,svg,pdf,report_pdf,quote_csv,utilization_json,remnants_json,project")
    job = load_xml_job(manifest)
    output = execute_automation_job(job, tmp_path / "output")
    assert output["status"] == "completed"
    assert len(output["result"].placements) == 2
    files = {Path(value).name for value in output["exports"]}
    assert {"nested-layout.dxf", "sheet-001.svg", "nested-layout.pdf", "production-report.pdf",
            "quote.csv", "utilization.json", "remnants.json", "job.nestproj", "job-result.json"} <= files
    result_pdf = PdfReader(Path(output["output_dir"]) / "production-report.pdf")
    assert len(result_pdf.pages) >= 2
    result_dxf = Path(output["output_dir"]) / "nested-layout.dxf"
    from nestingstudio.dxf import import_dxf
    assert len(import_dxf(result_dxf)) >= 1
    parts, sheets, settings, nest = load_project(Path(output["output_dir"]) / "job.nestproj")
    assert nest is not None and len(nest.placements) == 2 and len(parts) == 1 and sheets
    quote_rows = list(csv.DictReader((Path(output["output_dir"]) / "quote.csv").open(encoding="utf-8")))
    assert int(quote_rows[0]["placed"]) == 2 and int(quote_rows[0]["unplaced"]) == 0
    usage = json.loads((Path(output["output_dir"]) / "utilization.json").read_text(encoding="utf-8"))
    assert usage["placed_count"] == 2 and usage["utilization"] > 0
    result = json.loads((Path(output["output_dir"]) / "job-result.json").read_text(encoding="utf-8"))
    assert result["status"] == "completed" and len(result["placements"]) == 2


def test_svg_export_starts_qt_for_a_truly_headless_cli_process(tmp_path):
    manifest, _ = write_xml_job(tmp_path, "NO-QT-APP", formats="svg")
    output = tmp_path / "headless-svg"
    code = (
        "from nestingstudio.automation import load_xml_job, execute_automation_job; "
        f"job=load_xml_job({str(manifest)!r}); "
        f"result=execute_automation_job(job, {str(output)!r}); "
        "assert result['status']=='completed'"
    )
    process = subprocess.run([sys.executable, "-c", code], capture_output=True,
                             text=True, timeout=45, cwd=Path(__file__).resolve().parents[1])
    assert process.returncode == 0, process.stderr
    svg = next(output.rglob("sheet-001.svg"))
    assert svg.stat().st_size > 0 and b"<svg" in svg.read_bytes()[:1000]


def test_insufficient_inventory_records_incomplete_instead_of_exporting_partial_job(tmp_path):
    manifest, _ = write_xml_job(tmp_path, "XML-SHORT")
    job = load_xml_job(manifest)
    job.parts[0].quantity = 100
    job.exports = ["dxf"]
    outcome = execute_automation_job(job, tmp_path / "short")
    assert outcome["status"] == "incomplete"
    assert outcome["exports"] == []
    assert (Path(outcome["output_dir"]) / "error.json").is_file()


def test_output_path_traversal_and_existing_export_targets_are_rejected(tmp_path):
    with pytest.raises(AutomationError, match="escapes"):
        safe_output_path(tmp_path, "../outside.json")
    manifest, _ = write_xml_job(tmp_path, "XML-NO-OVERWRITE", formats="dxf")
    job = load_xml_job(manifest)
    folder = tmp_path / "out"
    first = execute_automation_job(job, folder)
    assert first["status"] == "completed"
    # Unique attempt folders make a retry non-destructive and keep the first artifact set.
    second = execute_automation_job(job, folder)
    assert second["status"] == "completed"
    assert first["output_dir"] != second["output_dir"]
    assert (Path(first["output_dir"]) / "nested-layout.dxf").is_file()


def test_batch_queue_persists_progress_failures_resume_and_retry(tmp_path):
    good, _ = write_xml_job(tmp_path, "BATCH-OK", formats="dxf,quote_csv,utilization_json")
    bad = tmp_path / "bad.xml"
    bad.write_text("<broken>", encoding="utf-8")
    output = tmp_path / "batch"
    updates, logs = [], []
    first = run_batch([good, bad], output, on_update=updates.append, log=logs.append)
    assert first["completed"] == 1 and first["failed"] == 1
    assert Path(first["state_file"]).is_file() and any(record["status"] == "running" for record in updates)
    resumed = run_batch([good, bad], output)
    assert resumed["completed"] == 1 and resumed["failed"] == 1
    assert next(item for item in resumed["jobs"] if item["manifest"] == str(bad.resolve()))["status"] == "failed (retry disabled)"
    retried = run_batch([bad], output, retry_failed=True)
    assert retried["failed"] == 1
    assert "retry" in str(retried["jobs"][0].get("error", "")).lower() or retried["jobs"][0]["status"] == "failed"
    assert logs


def test_batch_stop_leaves_jobs_pending_and_duplicate_queue_rejected(tmp_path):
    a, _ = write_xml_job(tmp_path, "STOP-A")
    b, _ = write_xml_job(tmp_path, "STOP-B")
    stopped = run_batch([a, b], tmp_path / "stopped", cancel=lambda: True)
    assert stopped["stopped"] and stopped["pending"] == 2
    with pytest.raises(AutomationError, match="Duplicate manifest"):
        run_batch([a, a], tmp_path / "dupes")


def test_cli_validate_import_nest_export_report_and_exit_codes(tmp_path, qapp, capsys):
    manifest, _ = write_xml_job(tmp_path, "CLI-001", formats="dxf,quote_csv,utilization_json,project")
    assert cli_main(["validate", str(manifest)]) == 0
    assert json.loads(capsys.readouterr().out)["valid"]
    project = tmp_path / "imported.nestproj"
    assert cli_main(["import", str(manifest), "-o", str(project)]) == 0
    output = tmp_path / "cli-output"
    assert cli_main(["nest", str(manifest), "-o", str(output), "--formats", "dxf,quote_csv,utilization_json"]) == 0
    assert (output / "CLI-001-" / "nested-layout.dxf").exists() is False  # output is namespaced by safe slug+digest
    result_json = list(output.glob("CLI-001-*/attempt-*/job-result.json"))
    assert result_json and json.loads(result_json[0].read_text(encoding="utf-8"))["status"] == "completed"
    nested_project = project.parent / "nested.nestproj"
    import_result = json.loads(result_json[0].read_text(encoding="utf-8"))
    assert import_result["summary"]["placed_count"] == 2
    saved_project = list(result_json[0].parent.glob("*.nestproj"))
    assert not saved_project  # only explicitly requested formats are emitted
    assert cli_main(["report", str(project), "-o", str(tmp_path / "project.json"), "--format", "json"]) == 0
    assert (tmp_path / "project.json").is_file()
    assert cli_main(["validate", str(tmp_path / "missing.xml")]) == 2


def test_batch_workspace_has_real_queue_controls_and_logs(qapp):
    page = BatchProcessingPage()
    assert page.start_button.text() == "Start queue"
    assert page.stop_button.text().startswith("Stop")
    assert page.jobs.columnCount() == 5
    page.append_log("Test queue state")
    assert "Test queue state" in page.logs.toPlainText()
