"""Desktop queue and cancellable background worker for automation manifests."""
from __future__ import annotations

import threading
import traceback
from pathlib import Path

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QFileDialog, QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from ..automation import run_batch
from ..models import Sheet


class BatchWorker(QThread):
    progress = Signal(dict)
    log_line = Signal(str)
    finished_result = Signal(dict)

    def __init__(self, manifests: list[str], output_dir: str, stock: list[Sheet] | None = None,
                 retry_failed: bool = False, parent=None):
        super().__init__(parent)
        self.manifests = list(manifests)
        self.output_dir = output_dir
        self.stock = list(stock) if stock else None
        self.retry_failed = retry_failed
        self._cancel = threading.Event()

    def cancel(self):
        self._cancel.set()

    def run(self):
        try:
            result = run_batch(
                self.manifests, self.output_dir, stock_override=self.stock,
                retry_failed=self.retry_failed, cancel=self._cancel.is_set,
                on_update=self.progress.emit, log=self.log_line.emit,
            )
        except Exception as exc:
            result = {"stopped": self._cancel.is_set(), "failed": 1, "pending": 0,
                      "completed": 0, "error": str(exc), "trace": traceback.format_exc()}
        self.finished_result.emit(result)


class BatchProcessingPage(QWidget):
    start_requested = Signal(list, str, bool)
    stop_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        root = QVBoxLayout(self)
        title = QLabel("Batch Processing")
        title.setObjectName("pageTitle")
        root.addWidget(title)
        intro = QLabel(
            "Queue CSV or XML jobs for sequential headless nesting. XML can include its own stock; "
            "CSV jobs use the current project stock or an attached inventory. No CNC jobs are started."
        )
        intro.setWordWrap(True)
        intro.setObjectName("muted")
        root.addWidget(intro)
        controls = QGroupBox("Queue and output")
        grid = QGridLayout(controls)
        self.add_button = QPushButton("Add CSV/XML jobs…")
        self.remove_button = QPushButton("Remove selected")
        self.output_dir = QLineEdit()
        self.output_dir.setPlaceholderText("Choose an output folder")
        self.output_button = QPushButton("Browse…")
        self.retry_check = QPushButton("Retry failed jobs on next run")
        self.retry_check.setCheckable(True)
        self.start_button = QPushButton("Start queue")
        self.start_button.setObjectName("primaryButton")
        self.stop_button = QPushButton("Stop after current safe checkpoint")
        self.stop_button.setEnabled(False)
        grid.addWidget(self.add_button, 0, 0)
        grid.addWidget(self.remove_button, 0, 1)
        grid.addWidget(QLabel("Output folder"), 1, 0)
        grid.addWidget(self.output_dir, 1, 1)
        grid.addWidget(self.output_button, 1, 2)
        grid.addWidget(self.retry_check, 2, 0, 1, 2)
        grid.addWidget(self.start_button, 2, 2)
        grid.addWidget(self.stop_button, 3, 2)
        root.addWidget(controls)
        self.jobs = QTableWidget(0, 5)
        self.jobs.setHorizontalHeaderLabels(["Manifest", "Status", "Progress", "Output folder", "Details"])
        self.jobs.horizontalHeader().setStretchLastSection(True)
        self.jobs.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        root.addWidget(self.jobs, 1)
        self.active_status = QLabel("No batch running.")
        self.active_status.setObjectName("muted")
        root.addWidget(self.active_status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        root.addWidget(self.progress)
        self.logs = QPlainTextEdit()
        self.logs.setReadOnly(True)
        self.logs.setMaximumBlockCount(2000)
        self.logs.setMinimumHeight(120)
        self.logs.setPlaceholderText("Batch logs and per-job errors appear here.")
        root.addWidget(self.logs)
        self._queue: list[str] = []
        self.add_button.clicked.connect(self.add_manifests)
        self.remove_button.clicked.connect(self.remove_selected)
        self.output_button.clicked.connect(self.choose_output)
        self.start_button.clicked.connect(self.start_queue)
        self.stop_button.clicked.connect(self.stop_requested.emit)

    def add_manifests(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Add production jobs", "", "Manufacturing jobs (*.csv *.xml)")
        for path in paths:
            canonical = str(Path(path).resolve())
            if canonical not in self._queue:
                self._queue.append(canonical)
                row = self.jobs.rowCount()
                self.jobs.insertRow(row)
                self.jobs.setItem(row, 0, QTableWidgetItem(canonical))
                self.jobs.setItem(row, 1, QTableWidgetItem("Pending"))
                self.jobs.setItem(row, 2, QTableWidgetItem("0%"))
                self.jobs.setItem(row, 3, QTableWidgetItem(""))
                self.jobs.setItem(row, 4, QTableWidgetItem(""))

    def remove_selected(self):
        if self.start_button.isEnabled() is False:
            return
        rows = sorted({index.row() for index in self.jobs.selectionModel().selectedRows()}, reverse=True)
        for row in rows:
            self.jobs.removeRow(row)
            self._queue.pop(row)

    def choose_output(self):
        selected = QFileDialog.getExistingDirectory(self, "Select batch output folder", self.output_dir.text())
        if selected:
            self.output_dir.setText(selected)

    def start_queue(self):
        output = self.output_dir.text().strip()
        if not self._queue or not output:
            self.append_log("Choose at least one job and an output folder before starting.")
            return
        for row in range(self.jobs.rowCount()):
            for column, value in ((1, "Pending"), (2, "0%"), (3, ""), (4, "")):
                self.jobs.item(row, column).setText(value)
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.progress.setValue(0)
        self.active_status.setText("Starting sequential batch…")
        self.start_requested.emit(list(self._queue), output, self.retry_check.isChecked())

    def stop(self):
        self.stop_button.setEnabled(False)
        self.active_status.setText("Stop requested; waiting for the solver's safe cancellation checkpoint.")
        self.append_log("Stop requested.")

    def update_record(self, record: dict):
        manifest = str(record.get("manifest", ""))
        row = next((index for index in range(self.jobs.rowCount())
                    if self.jobs.item(index, 0).text() == manifest), None)
        if row is None:
            return
        status = str(record.get("status", "Pending"))
        self.jobs.item(row, 1).setText(status)
        percent = int(record.get("progress", 0) or 0)
        self.jobs.item(row, 2).setText(f"{percent}%")
        self.jobs.item(row, 3).setText(str(record.get("output_dir") or ""))
        self.jobs.item(row, 4).setText(str(record.get("error") or record.get("message") or ""))
        if status == "running":
            self.active_status.setText(f"Active job: {record.get('job_reference') or Path(manifest).name}")
            self.progress.setValue(percent)
        elif status.startswith("completed"):
            self.progress.setValue(100)
        if record.get("error"):
            self.append_log(f"{manifest}: {record['error']}")

    def append_log(self, message: str):
        self.logs.appendPlainText(str(message))

    def finished(self, result: dict):
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        self.active_status.setText(
            f"Batch finished: {result.get('completed', 0)} completed, {result.get('failed', 0)} failed, "
            f"{result.get('pending', 0)} pending."
        )
        if result.get("error"):
            self.append_log(result["error"])
