"""Command-line entry point for validated manufacturing job automation."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .automation import (
    AutomationError, AutomationJob, _export_outputs, _result_json,
    execute_automation_job, load_automation_job, load_stock_file, run_batch,
)
from . import __version__
from .costing import CostingSettings
from .models import NestResult, ProductionJob, Sheet
from .project_io import load_project, save_project
from .production_reports import (
    ProductionReportSettings, build_production_report, export_production_report_pdf,
)
from .reports import export_quote_csv


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nestingstudio", description="NestingStudio manufacturing automation")
    parser.add_argument("--version", action="version", version=f"NestingStudio {__version__}")
    commands = parser.add_subparsers(dest="command")
    validate = commands.add_parser("validate", help="validate a CSV/XML production manifest")
    validate.add_argument("input")
    validate.add_argument("--stock", help="optional stock inventory .csv/.json for CSV jobs")
    imp = commands.add_parser("import", help="import a CSV/XML manifest into a native project")
    imp.add_argument("input")
    imp.add_argument("-o", "--output", required=True, help="new .nestproj output path")
    imp.add_argument("--stock", help="optional stock inventory .csv/.json")
    nest = commands.add_parser("nest", help="run a headless nest from a CSV/XML manifest")
    nest.add_argument("input")
    nest.add_argument("-o", "--output-dir", required=True)
    nest.add_argument("--stock", help="optional stock inventory .csv/.json")
    nest.add_argument("--time-limit", type=float, help="override optimization budget in seconds")
    nest.add_argument("--formats", help="comma-separated export format override")
    batch = commands.add_parser("batch", help="process CSV/XML jobs sequentially and persist status")
    batch.add_argument("jobs", nargs="+")
    batch.add_argument("-o", "--output-dir", required=True)
    batch.add_argument("--stock", help="fallback inventory for CSV jobs")
    batch.add_argument("--retry-failed", action="store_true", help="retry previously failed job fingerprints")
    batch.add_argument("--time-limit", type=float, help="override per-manifest optimization budget")
    batch.add_argument("--formats", help="override comma-separated export formats")
    export = commands.add_parser("export", help="export configured files from a saved native project")
    export.add_argument("project")
    export.add_argument("-o", "--output-dir", required=True)
    export.add_argument("--formats", default="dxf,pdf,report_pdf,quote_csv,utilization_json,remnants_json")
    report = commands.add_parser("report", help="write PDF, CSV quotation, or JSON summary from a project")
    report.add_argument("project")
    report.add_argument("-o", "--output", required=True)
    report.add_argument("--format", choices=("pdf", "csv", "json"), default="pdf")
    return parser


def _load_project_job(path: str) -> tuple[AutomationJob, NestResult | None]:
    project = Path(path).expanduser().resolve()
    parts, sheets, settings, result = load_project(project)
    job_data = settings.get("job", {})
    try:
        job = ProductionJob(**job_data)
    except (TypeError, ValueError) as exc:
        raise AutomationError(f"Project manufacturing job settings are invalid: {exc}") from exc
    automation = settings.get("automation", {})
    manifest_job = AutomationJob(reference=str(automation.get("reference") or project.stem),
                                 name=project.stem, parts=parts, sheets=sheets,
                                 production_job=job)
    return manifest_job, result


def _formats(text: str) -> list[str]:
    return [item.strip().casefold() for item in text.split(",") if item.strip()]


def _ensure_new_file(path: Path):
    if path.exists():
        raise AutomationError(f"Refusing to overwrite existing file: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)


def _command(args) -> int:
    if args.command == "validate":
        job = load_automation_job(args.input)
        if args.stock:
            job.sheets = load_stock_file(args.stock)
        from .automation import _validate_job
        _validate_job(job, require_sheets=bool(args.stock) or bool(job.sheets))
        print(json.dumps({"valid": True, "reference": job.reference, "parts": len(job.parts),
                          "sheets": len(job.sheets), "material": job.production_job.material,
                          "thickness": job.production_job.thickness}, indent=2))
        return 0
    if args.command == "import":
        job = load_automation_job(args.input)
        if args.stock:
            job.sheets = load_stock_file(args.stock)
        output = Path(args.output).expanduser().resolve()
        _ensure_new_file(output)
        save_project(output, job.parts, job.sheets, {
            "job": job.production_job.__dict__,
            "automation": {"reference": job.reference, "name": job.name,
                           "objective": job.objective, "time_limit_seconds": job.time_limit_seconds},
        })
        print(output)
        return 0
    if args.command == "nest":
        job = load_automation_job(args.input)
        if args.stock:
            job.sheets = load_stock_file(args.stock)
        if args.time_limit is not None:
            job.time_limit_seconds = args.time_limit
        selected_formats = _formats(args.formats) if args.formats else None
        result = execute_automation_job(job, args.output_dir, formats=selected_formats)
        print(json.dumps({key: value for key, value in result.items() if key != "result"},
                         indent=2, default=str))
        return 0 if result["status"] == "completed" else 3
    if args.command == "batch":
        inventory = load_stock_file(args.stock) if args.stock else None
        outcome = run_batch(args.jobs, args.output_dir, stock_override=inventory,
                            retry_failed=args.retry_failed, time_limit_seconds=args.time_limit,
                            formats=_formats(args.formats) if args.formats else None,
                            log=lambda message: print(message, file=sys.stderr, flush=True))
        print(json.dumps(outcome, indent=2, default=str))
        if outcome["stopped"]:
            return 130
        return 3 if outcome["failed"] or outcome["pending"] else 0
    if args.command == "export":
        job, result = _load_project_job(args.project)
        if result is None:
            raise AutomationError("Project has no nested result to export.")
        output_dir = Path(args.output_dir).expanduser().resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        outputs = _export_outputs(output_dir, job, result, job.sheets, _formats(args.formats))
        print(json.dumps({"outputs": outputs}, indent=2))
        return 0
    if args.command == "report":
        project_path = Path(args.project).expanduser().resolve()
        job, result = _load_project_job(str(project_path))
        output = Path(args.output).expanduser().resolve()
        _ensure_new_file(output)
        if args.format == "csv":
            export_quote_csv(output, job.parts, result)
        elif args.format == "json":
            output.write_text(json.dumps({
                "project": project_path.name, "job_reference": job.reference,
                "status": "completed" if result and not result.unplaced else "incomplete",
                "summary": __import__("nestingstudio.reports", fromlist=["result_summary"]).result_summary(job.parts, result),
            }, indent=2), encoding="utf-8")
        else:
            if result is None:
                raise AutomationError("Project has no nested layout to include in a production PDF.")
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance() or QApplication([])
            report_payload = build_production_report(
                project_name=project_path.name, parts=job.parts, sheets=job.sheets, result=result,
                job=job.production_job,
                settings=ProductionReportSettings(job_number=job.reference, mode="pre_cut"),
                costing_settings=CostingSettings(),
            )
            export_production_report_pdf(output, report_payload)
        print(output)
        return 0
    return 2


def main(argv: list[str] | None = None) -> int:
    values = list(sys.argv[1:] if argv is None else argv)
    if not values:
        from .app import main as gui_main
        return gui_main()
    parser = _parser()
    args = parser.parse_args(values)
    if not args.command:
        parser.print_help()
        return 2
    try:
        return _command(args)
    except AutomationError as exc:
        print(f"nestingstudio: validation error: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        print(f"nestingstudio: processing error: {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("nestingstudio: interrupted; batch state is saved for resume.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
