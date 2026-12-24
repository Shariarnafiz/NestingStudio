# NestingStudio Community

NestingStudio arranges two-dimensional parts on sheet stock. Import DXF drawings, define stock and clearances, nest the parts, and export the result. The community edition does not require payment, activation or a trial.

## Run on Windows

Use Python 3.10 or later with compatible PySide6 and Shapely wheels. Use a separate virtual environment from any other NestingStudio edition. Run these commands in PowerShell from the project directory:

    python -m venv .venv
    .\.venv\Scripts\python.exe -m pip install .
    .\.venv\Scripts\python.exe -m nestingstudio

To try a drawing, open **Parts**, import a synthetic DXF from tests/fixtures/omax (for example, sheet-metal-plate-hole.dxf), add a suitable sheet under **Sheets**, run **Nesting**, and review the result before exporting via **Export**.

To see the commands for headless automation, run:

    .\.venv\Scripts\python.exe -m nestingstudio --help

## Run the tests

    .\.venv\Scripts\python.exe -m pip install ".[dev]"
    .\.venv\Scripts\python.exe -m pytest

## Export notes

DXF export is included. Optional DWG conversion needs a separately installed compatible ODA File Converter. This repository does not ship the converter. Check geometry, clearances and machine settings before fabrication.

## Licences and credits

NestingStudio Community is licensed under the [MIT License](LICENSE). [Third-party notices](THIRD_PARTY_NOTICES.md) identify dependencies and where to find their licence terms.
