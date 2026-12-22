import io
import re
import sys
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import Qt, QDate, QSettings, QThread, QTimer, QUrl, QObject, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QDateEdit, QFileDialog,
    QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QMainWindow,
    QMessageBox, QProgressBar, QPushButton, QRadioButton, QSpinBox, QStyle,
    QTextEdit, QToolButton, QVBoxLayout, QWidget,
)

from . import engine as _engine
from .events import WorkflowCancelled
from . import __version__

from .tools import (
    ANDROID_LICENSE_NAME, ANDROID_LICENSE_URL, OfficialComponentProvider,
    application_data_dir,
)


@dataclass
class WorkflowRequest:
    workflow: str
    source: Path
    options: dict[str, Any]


class _OutputCapture(io.TextIOBase):
    def __init__(self, emit):
        self._emit = emit
        self._buffer = ""

    def write(self, value: str) -> int:
        if not value:
            return 0
        self._buffer += value
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            clean = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
            if clean:
                self._emit(clean)
        return len(value)

    def flush(self) -> None:
        if self._buffer.strip():
            clean = re.sub(r"\x1b\[[0-9;]*m", "", self._buffer).strip()
            if clean:
                self._emit(clean)
        self._buffer = ""


class WorkflowWorker(QObject):
    """Small adapter that runs the established engine off the Qt UI thread."""

    status = Signal(str, str)
    progress = Signal(str, int, int, str, float, float)
    log = Signal(str)
    finished = Signal(object)
    failed = Signal(str, str)

    def __init__(self, request: WorkflowRequest, phase: str, plan=None):
        super().__init__()
        self.request = request
        self.phase = phase
        self.plan = plan
        self._detail = ""
        self.progress_started = time.monotonic()
        self.stage = "Preparing"

    def message(self, message: str, kind: str = "info") -> None:
        self.stage = message if kind == "stage" else self.stage
        self.status.emit(message, kind)

    def start_progress(self, label: str, total: int) -> None:
        self.stage = label
        self.progress_started = time.monotonic()
        self.progress.emit(label, 0, max(0, total), self.detail, 0.0, 0.0)

    def update_progress(self, current: int, total: int) -> None:
        elapsed = max(0.0, time.monotonic() - self.progress_started)
        eta = elapsed / current * (total - current) if current > 0 and total > current else 0.0
        self.progress.emit(self.stage, current, total, self.detail, elapsed, eta)

    def finish_progress(self, label: str) -> None:
        self.status.emit(f"Finished: {label}", "success")

    @property
    def detail(self) -> str:
        return self._detail if hasattr(self, "_detail") else ""

    @detail.setter
    def detail(self, value: str) -> None:
        self._detail = value
        self.progress.emit(
            self.stage, 0, 0, value,
            max(0.0, time.monotonic() - self.progress_started), 0.0,
        )

    def run(self) -> None:
        previous_dashboard = _engine.DASHBOARD
        previous_plain = _engine.PLAIN_MODE
        previous_stdout = sys.stdout
        capture = _OutputCapture(self.log.emit)
        result = None
        try:
            _engine.DASHBOARD = self
            _engine.PLAIN_MODE = True
            sys.stdout = capture
            if _engine.CANCEL_REQUESTED.is_set():
                raise WorkflowCancelled("Cancelled before component setup or workflow processing began.")
            result = self._execute()
            if _engine.CANCEL_REQUESTED.is_set():
                raise WorkflowCancelled("Cancelled at the next safe component or workflow boundary.")
            capture.flush()
            self.finished.emit(result)
        except WorkflowCancelled as exc:
            capture.flush()
            self.finished.emit({
                "workflow": self.request.workflow,
                "phase": self.phase,
                "cancelled": True,
                "message": str(exc),
                "plan": self.plan,
            })
        except Exception as exc:
            capture.flush()
            self.failed.emit(str(exc), traceback.format_exc())
        finally:
            sys.stdout = previous_stdout
            _engine.DASHBOARD = previous_dashboard
            _engine.PLAIN_MODE = previous_plain
            _engine.reset_cancel_request()

    def _execute(self):
        request = self.request
        options = request.options
        provider = OfficialComponentProvider()
        if self.phase == "prepare":
            self.message("Preparing Android Platform-Tools…", "stage")
            adb_path = provider.ensure_adb(
                license_accepted=bool(options.get("android_license_accepted", False))
            )
            return {
                "workflow": "android", "phase": "prepare",
                "prepared_tools": "adb", "adb_path": str(adb_path),
            }
        if request.workflow in ("organize", "repair") and not options.get("exiftool_path"):
            self.message("Preparing ExifTool…", "stage")
            options["exiftool_path"] = provider.ensure_exiftool()
        if request.workflow == "android" and options.get("cutoff") and not options.get("exiftool_path"):
            self.message("Preparing ExifTool for date filtering…", "stage")
            options["exiftool_path"] = provider.ensure_exiftool()
        if request.workflow == "android" and not options.get("adb_path"):
            self.message("Preparing Android Platform-Tools…", "stage")
            options["adb_path"] = provider.ensure_adb(
                license_accepted=bool(options.get("android_license_accepted", False))
            )
        config = _engine.Config(
            target_dir=request.source,
            exiftool_path=options.get("exiftool_path"),
            duplicate_mode=options.get("duplicate_mode", _engine.DuplicateMode.RENAME),
            write_video_metadata=options.get("write_video_metadata", True),
            move_json=options.get("move_json", True),
            album_filter=options.get("album_filter"),
        )

        if request.workflow == "organize":
            stats = _engine.RunStats()
            plan = _engine.run_pass(
                config, stats, is_dry=self.phase == "preview",
                plan=self.plan if self.phase == "live" else None,
            )
            return {
                "workflow": request.workflow, "phase": self.phase,
                "plan": plan or self.plan, "stats": stats,
            }

        if request.workflow == "repair":
            exiftool = _engine.ExifToolImpl(options["exiftool_path"], chunk_size=config.chunk_size)
            plan = _engine.run_date_repair(
                config, exiftool, is_dry=self.phase == "preview",
                plan=self.plan if self.phase == "live" else None,
            )
            return {
                "workflow": request.workflow, "phase": self.phase,
                "plan": plan, "stats": None,
            }

        if request.workflow == "android":
            if self.phase == "preview":
                adb_path = options["adb_path"]
                _engine.verify_adb_device(adb_path, options["device_serial"])
                plan = _engine.run_android_preview(
                    config=config,
                    adb_path=adb_path,
                    device_serial=options["device_serial"],
                    destination=options["destination"],
                    cutoff=options.get("cutoff"),
                    batch_size=options.get("batch_size", 100),
                    metadata_root=options.get("metadata_root", request.source),
                    source_roots=options.get("source_roots", [request.source]),
                    all_albums=options.get("all_albums", True),
                    transfer_loop=options.get("transfer_loop", True),
                    inter_batch_wait_seconds=options.get("inter_batch_wait_seconds", 15),
                )
            else:
                plan = _engine.run_android_live(self.plan)
            return {
                "workflow": request.workflow, "phase": self.phase,
                "plan": plan, "stats": None,
            }

        raise RuntimeError(f"Unknown GTMO workflow: {request.workflow}")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("GTMO")
        self.setWindowIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_DirIcon))
        self.settings = QSettings("GTMO", "GTMO")
        self._request: Optional[WorkflowRequest] = None
        self._preview_result = None
        self._worker = None
        self._thread = None
        self._started_at = 0.0
        self._stage_started = 0.0
        self._stage_total = 0
        self._stage_current = 0
        self._stage_eta = 0.0
        self._cancel_pending = False
        self._device_rows = []
        self._build_home()
        self.setMinimumSize(390, 330)
        self.resize(430, 380)

    def _set_page(self, page: QWidget, width: int, height: int):
        self.setCentralWidget(page)
        self.resize(width, height)

    def _heading(self, title: str, subtitle: str, icon=None):
        row = QHBoxLayout()
        symbol = QLabel()
        symbol.setFixedSize(42, 42)
        symbol.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if icon is None:
            icon = self.style().standardIcon(QStyle.StandardPixmap.SP_FileDialogInfoView)
        symbol.setPixmap(icon.pixmap(36, 36))
        text_col = QVBoxLayout()
        title_label = QLabel(title)
        title_label.setStyleSheet("font-size: 17px; font-weight: 600;")
        subtitle_label = QLabel(subtitle)
        subtitle_label.setStyleSheet("color: palette(mid);")
        subtitle_label.setWordWrap(True)
        text_col.addWidget(title_label)
        text_col.addWidget(subtitle_label)
        row.addWidget(symbol)
        row.addSpacing(8)
        row.addLayout(text_col, 1)
        return row

    def _primary_button(self, text: str, callback):
        button = QPushButton(text)
        button.setMinimumHeight(40)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(callback)
        button.setStyleSheet(
            "QPushButton { text-align: left; padding: 7px 12px; font-weight: 600; }"
            "QPushButton:hover { border: 1px solid palette(highlight); }"
        )
        return button

    def _build_home(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 16, 20, 14)
        layout.setSpacing(8)
        logo = self._heading(
            "GTMO", "Media organizer and date repair",
            self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon),
        )
        layout.addLayout(logo)
        layout.addWidget(QLabel("What are you working with?"))

        self._source_group = QButtonGroup(page)
        self._takeout_radio = QRadioButton("Google Takeout export")
        self._folder_radio = QRadioButton("Existing photo/video folder")
        self._source_group.addButton(self._takeout_radio, 0)
        self._source_group.addButton(self._folder_radio, 1)
        last_mode = str(self.settings.value("source_mode", ""))
        last_folder = str(self.settings.value("last_folder", ""))
        detected_mode = self._detect_source_mode(Path(last_folder).expanduser()) if last_folder else None
        selected_mode = last_mode if last_mode in ("takeout", "folder") else (detected_mode or "folder")
        self._takeout_radio.setChecked(selected_mode == "takeout")
        self._folder_radio.setChecked(selected_mode == "folder")
        layout.addWidget(self._takeout_radio)
        layout.addWidget(self._folder_radio)

        self._source_hint = QLabel()
        self._source_hint.setWordWrap(True)
        self._source_hint.setStyleSheet("color: palette(mid);")
        layout.addWidget(self._source_hint)
        self._takeout_radio.toggled.connect(self._update_source_hint)
        self._folder_radio.toggled.connect(self._update_source_hint)
        self._update_source_hint()

        folder_row = QHBoxLayout()
        self._home_folder_edit = QLineEdit(last_folder)
        self._home_folder_edit.setPlaceholderText("Choose a folder")
        self._home_folder_edit.setClearButtonEnabled(True)
        browse = QPushButton("Browse…")
        browse.clicked.connect(lambda: self._choose_folder(self._home_folder_edit))
        folder_row.addWidget(self._home_folder_edit, 1)
        folder_row.addWidget(browse)
        form = QFormLayout()
        form.addRow("Folder", folder_row)
        layout.addLayout(form)

        actions = QHBoxLayout()
        next_button = QPushButton("Next  →")
        next_button.setDefault(True)
        next_button.setMinimumHeight(36)
        next_button.clicked.connect(self._continue_source)
        android = QPushButton("Transfer to Android…")
        android.clicked.connect(self._open_android_from_home)
        actions.addWidget(next_button, 1)
        actions.addWidget(android)
        layout.addLayout(actions)

        layout.addStretch(1)
        footer = QHBoxLayout()
        settings = QToolButton()
        settings.setText("Settings")
        settings.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_FileDialogContentsView))
        settings.clicked.connect(self._build_settings)
        ready = QLabel("●  Ready")
        ready.setStyleSheet("color: #238b45;")
        footer.addWidget(settings, 0, Qt.AlignmentFlag.AlignLeft)
        footer.addStretch(1)
        footer.addWidget(ready, 0, Qt.AlignmentFlag.AlignRight)
        layout.addLayout(footer)
        self._set_page(page, 440, 390)

    def _update_source_hint(self, *_):
        if self._takeout_radio.isChecked():
            self._source_hint.setText(
                "Import Takeout ZIP files, organize albums and reconcile Google Photos metadata."
            )
        else:
            self._source_hint.setText(
                "Scan supported photo and video formats. Takeout metadata is optional."
            )

    def _continue_source(self):
        folder = Path(self._home_folder_edit.text().strip()).expanduser()
        if not folder.is_dir():
            QMessageBox.warning(self, "GTMO", "Choose an existing folder before continuing.")
            return
        takeout = self._takeout_radio.isChecked()
        self.settings.setValue("source_mode", "takeout" if takeout else "folder")
        self.settings.setValue("last_folder", str(folder.resolve()))
        self._open_setup("organize" if takeout else "repair", source_path=folder.resolve())

    def _open_android_from_home(self):
        text = self._home_folder_edit.text().strip()
        folder = Path(text).expanduser() if text else None
        self._open_setup("android", source_path=folder if folder and folder.is_dir() else None)

    def _choose_folder(self, target: QLineEdit):
        start = target.text() or self.settings.value("last_folder", str(Path.home()))
        selected = QFileDialog.getExistingDirectory(self, "Select folder", str(start))
        if selected:
            target.setText(selected)
            if target is getattr(self, "_home_folder_edit", None):
                detected = self._detect_source_mode(Path(selected))
                if detected == "takeout":
                    self._takeout_radio.setChecked(True)
                elif detected == "folder":
                    self._folder_radio.setChecked(True)

    @staticmethod
    def _detect_source_mode(folder: Path) -> Optional[str]:
        """Recognize clear Takeout markers; ordinary media folders use the folder workflow."""
        if not folder.is_dir():
            return None
        try:
            entries = list(folder.iterdir())
        except OSError:
            return None
        if (folder.name.casefold() == "takeout" or (folder / "metadata.csv").is_file()
                or (folder / "Takeout").is_dir()):
            return "takeout"
        if any(path.is_file() and path.suffix.casefold() == ".zip"
               and "takeout" in path.name.casefold() for path in entries):
            return "takeout"
        for child in entries:
            if child.is_dir() and (child / "metadata.csv").is_file():
                return "takeout"
        return "folder"

    def _open_setup(self, workflow: str, restore_options: Optional[dict[str, Any]] = None,
                    source_path: Optional[Path] = None):
        self._workflow = workflow
        self._form_widgets = {}
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(9)

        titles = {
            "organize": ("Organize Google Takeout", "Select the Takeout folder and options"),
            "repair": ("Repair Photo/Video Dates", "Scan an existing folder; Takeout metadata is optional"),
            "android": ("Transfer to Android", "Select media and a connected device"),
        }
        icon = {
            "organize": QStyle.StandardPixmap.SP_DirOpenIcon,
            "repair": QStyle.StandardPixmap.SP_FileDialogDetailedView,
            "android": QStyle.StandardPixmap.SP_ComputerIcon,
        }[workflow]
        layout.addLayout(self._heading(*titles[workflow], self.style().standardIcon(icon)))

        folder_row = QHBoxLayout()
        self.folder_edit = QLineEdit(str(source_path or self.settings.value("last_folder", "")))
        self.folder_edit.setPlaceholderText("Choose a folder")
        self.folder_edit.setClearButtonEnabled(True)
        browse = QPushButton("Browse…")
        browse.clicked.connect(lambda: self._choose_folder(self.folder_edit))
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(browse)
        form = QFormLayout()
        form.addRow("Folder", folder_row)
        layout.addLayout(form)

        if workflow == "organize":
            self._form_widgets["video"] = QCheckBox("Write video metadata")
            self._form_widgets["video"].setChecked(True)
            self._form_widgets["json"] = QCheckBox("Archive JSON sidecars after successful date application")
            self._form_widgets["json"].setChecked(True)
            layout.addWidget(self._form_widgets["video"])
            layout.addWidget(self._form_widgets["json"])
            advanced_button = QToolButton()
            advanced_button.setText("Advanced Options")
            advanced_button.setCheckable(True)
            advanced_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            advanced_button.setArrowType(Qt.ArrowType.RightArrow)
            advanced = QWidget()
            advanced_layout = QFormLayout(advanced)
            duplicate = QComboBox()
            duplicate.addItem("Keep and rename collisions", _engine.DuplicateMode.RENAME)
            duplicate.addItem("Move duplicates into album folders", _engine.DuplicateMode.DUPLICATES_FOLDER)
            advanced_layout.addRow("Duplicate handling", duplicate)
            self._form_widgets["duplicate"] = duplicate
            advanced.setVisible(False)
            advanced_button.toggled.connect(lambda checked: (
                advanced.setVisible(checked),
                advanced_button.setArrowType(Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow)
            ))
            layout.addWidget(advanced_button)
            layout.addWidget(advanced)
        elif workflow == "repair":
            self._form_widgets["video"] = QCheckBox("Write video metadata")
            self._form_widgets["video"].setChecked(True)
            self._form_widgets["json"] = QCheckBox("Archive associated JSON sidecars (optional)")
            self._form_widgets["json"].setChecked(False)
            layout.addWidget(self._form_widgets["video"])
            layout.addWidget(self._form_widgets["json"])
        else:
            self._build_android_fields(layout)

        layout.addStretch(1)
        buttons = QHBoxLayout()
        back = QPushButton("Cancel")
        back.clicked.connect(self._build_home)
        next_button = QPushButton("Next  →")
        next_button.setDefault(True)
        next_button.clicked.connect(self._begin_preview)
        buttons.addWidget(back)
        buttons.addStretch(1)
        buttons.addWidget(next_button)
        layout.addLayout(buttons)
        if workflow == "android" and restore_options:
            self._form_widgets["destination"].setText(restore_options.get("destination", "/sdcard/DCIM"))
            self._form_widgets["batch"].setValue(int(restore_options.get("batch_size", 100)))
            self._form_widgets["wait"].setValue(int(restore_options.get("inter_batch_wait_seconds", 15)))
            cutoff = restore_options.get("cutoff")
            if cutoff:
                self._form_widgets["cutoff_enabled"].setChecked(True)
                self._form_widgets["cutoff_date"].setDate(QDate(cutoff.year, cutoff.month, cutoff.day))
        self._set_page(page, 460, 490 if workflow == "android" else 440)

    def _build_android_fields(self, parent_layout):
        form = QFormLayout()
        self._form_widgets["destination"] = QLineEdit("/sdcard/DCIM")
        self._form_widgets["batch"] = QSpinBox()
        self._form_widgets["batch"].setRange(1, 500)
        self._form_widgets["batch"].setValue(100)
        self._form_widgets["wait"] = QSpinBox()
        self._form_widgets["wait"].setRange(0, 3600)
        self._form_widgets["wait"].setValue(15)
        self._form_widgets["cutoff_enabled"] = QCheckBox("Apply date cutoff")
        self._form_widgets["cutoff_date"] = QDateEdit(QDate.currentDate())
        self._form_widgets["cutoff_date"].setCalendarPopup(True)
        self._form_widgets["cutoff_date"].setDisplayFormat("yyyy-MM-dd")
        self._form_widgets["cutoff_date"].setEnabled(False)
        self._form_widgets["cutoff_enabled"].toggled.connect(self._form_widgets["cutoff_date"].setEnabled)
        self._form_widgets["device"] = QComboBox()
        self._form_widgets["device"].setMinimumWidth(180)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self._refresh_devices)
        device_row = QHBoxLayout()
        device_row.addWidget(self._form_widgets["device"], 1)
        device_row.addWidget(refresh)
        form.addRow("Android device", device_row)
        form.addRow("Destination", self._form_widgets["destination"])
        form.addRow("Batch size", self._form_widgets["batch"])
        form.addRow("Transfer mode", QLabel("Automatic batches with verification"))
        form.addRow("Wait between batches (sec)", self._form_widgets["wait"])
        cutoff_row = QHBoxLayout()
        cutoff_row.addWidget(self._form_widgets["cutoff_enabled"])
        cutoff_row.addWidget(self._form_widgets["cutoff_date"])
        form.addRow("Date filter", cutoff_row)
        parent_layout.addLayout(form)
        self._refresh_devices()

    def _refresh_devices(self):
        if self._workflow != "android":
            return
        device = self._form_widgets["device"]
        device.clear()
        self._device_rows = []
        adb = _engine.find_adb()
        if not adb:
            adb = OfficialComponentProvider().find_cached_adb()
        self._adb_path = adb
        if not adb:
            device.addItem("ADB will be prepared when you continue")
            device.setEnabled(False)
            return
        try:
            ready, unavailable = _engine.adb_devices(adb)
            self._device_rows = ready
            for serial, details in ready:
                device.addItem(f"{serial}  {details}".strip(), serial)
            if len(ready) > 1:
                device.setCurrentIndex(-1)
                device.setPlaceholderText("Select an Android device")
            for serial, state in unavailable:
                device.addItem(f"{serial}  ({state})", None)
            if not ready:
                device.addItem("No authorized device detected")
            device.setEnabled(bool(ready))
        except Exception as exc:
            device.addItem("Device discovery failed")
            device.setEnabled(False)
            self._form_widgets["device"].setToolTip(str(exc))

    def _make_request(self) -> WorkflowRequest:
        folder = Path(self.folder_edit.text().strip()).expanduser()
        if not folder.is_dir():
            raise ValueError("Choose an existing folder before continuing.")
        options: dict[str, Any] = {}
        if self._workflow in ("organize", "repair"):
            options["write_video_metadata"] = self._form_widgets["video"].isChecked()
            options["move_json"] = self._form_widgets["json"].isChecked()
        if self._workflow == "organize":
            options["duplicate_mode"] = self._form_widgets["duplicate"].currentData()
        if self._workflow == "android":
            adb_path = self._adb_path or _engine.find_adb()
            serial = self._form_widgets["device"].currentData()
            if adb_path and not serial:
                raise ValueError("Connect and authorize an Android device, then select it.")
            destination = _engine.normalize_android_destination(self._form_widgets["destination"].text())
            cutoff = None
            if self._form_widgets["cutoff_enabled"].isChecked():
                qdate = self._form_widgets["cutoff_date"].date()
                cutoff = __import__("datetime").date(qdate.year(), qdate.month(), qdate.day())
            options.update({
                "adb_path": adb_path,
                "device_serial": serial,
                "destination": destination,
                "batch_size": self._form_widgets["batch"].value(),
                "transfer_loop": True,
                "inter_batch_wait_seconds": self._form_widgets["wait"].value(),
                "cutoff": cutoff,
                "metadata_root": folder,
                "source_roots": [folder],
                "all_albums": True,
            })
        return WorkflowRequest(self._workflow, folder.resolve(), options)

    def _begin_preview(self):
        try:
            request = self._make_request()
        except Exception as exc:
            QMessageBox.warning(self, "GTMO", str(exc))
            return
        self._request = request
        self.settings.setValue("last_folder", str(request.source))
        if request.workflow == "android" and not request.options.get("adb_path"):
            accepted = bool(self.settings.value("android_license_accepted", False))
            if not accepted:
                answer = QMessageBox.question(
                    self, "Android SDK Platform-Tools licence",
                    f"GTMO needs to download Google's Android Platform-Tools.\n\n"
                    f"Please review the {ANDROID_LICENSE_NAME}:\n{ANDROID_LICENSE_URL}\n\n"
                    "Do you accept these licence terms and allow GTMO to download the component?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
                self.settings.setValue("android_license_accepted", True)
            request.options["android_license_accepted"] = True
            self._start_worker("prepare")
            return
        self._start_worker("preview")

    def _start_worker(self, phase: str, plan=None):
        self._cancel_pending = False
        _engine.reset_cancel_request()
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        title = "Review Your Choices" if phase == "preview" else "Working"
        subtitle = "Building a dry preview. No media is being changed." if phase == "preview" else "This may take a few minutes…"
        layout.addLayout(self._heading(title, subtitle))
        self._status_label = QLabel("Preparing…")
        self._status_label.setWordWrap(True)
        layout.addWidget(self._status_label)
        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        layout.addWidget(self._progress)
        self._current_label = QLabel("")
        self._current_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._current_label.setStyleSheet("color: palette(mid);")
        self._current_label.setWordWrap(True)
        layout.addWidget(self._current_label)
        self._elapsed_label = QLabel("Elapsed 0s   ·   ETA calculating…")
        layout.addWidget(self._elapsed_label)
        self._details_button = QToolButton()
        self._details_button.setText("Activity details")
        self._details_button.setCheckable(True)
        self._details_button.setArrowType(Qt.ArrowType.RightArrow)
        self._details = QTextEdit()
        self._details.setReadOnly(True)
        self._details.setMaximumHeight(95)
        self._details.setVisible(False)
        self._details_button.toggled.connect(lambda checked: (
            self._details.setVisible(checked),
            self._details_button.setArrowType(Qt.ArrowType.DownArrow if checked else Qt.ArrowType.RightArrow)
        ))
        layout.addWidget(self._details_button)
        layout.addWidget(self._details)
        buttons = QHBoxLayout()
        self._cancel_button = QPushButton("Cancel")
        self._cancel_button.clicked.connect(self._request_cancel)
        buttons.addWidget(self._cancel_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        self._set_page(page, 470, 420)
        self._started_at = time.monotonic()
        self._stage_started = self._started_at
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.timeout.connect(self._update_clock)
        self._elapsed_timer.start(1000)

        worker = WorkflowWorker(self._request, phase, plan)
        self._worker = worker
        worker.status.connect(self._on_status)
        worker.progress.connect(self._on_progress)
        worker.log.connect(self._append_log)
        worker.finished.connect(self._on_worker_finished)
        worker.failed.connect(self._on_worker_failed)
        thread = QThread(self)
        self._thread = thread
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._cleanup_worker)
        thread.start()

    def _request_cancel(self):
        if self._cancel_pending:
            return
        self._cancel_pending = True
        self._cancel_button.setEnabled(False)
        self._cancel_button.setText("Stopping safely…")
        self._status_label.setText("Cancellation requested. GTMO will stop at the next safe checkpoint.")
        _engine.request_cancel()

    def _update_clock(self):
        elapsed = max(0.0, time.monotonic() - self._started_at)
        if self._stage_total > 0 and self._stage_current > 0 and self._stage_current < self._stage_total:
            eta = self._stage_eta
            eta_text = self._format_duration(eta) if eta > 0 else "calculating…"
        elif self._stage_total > 0 and self._stage_current >= self._stage_total:
            eta_text = "0s"
        else:
            eta_text = "calculating…"
        self._elapsed_label.setText(f"Elapsed {self._format_duration(elapsed)}   ·   ETA {eta_text}")

    @staticmethod
    def _format_duration(seconds: float) -> str:
        value = max(0, int(seconds))
        hours, rem = divmod(value, 3600)
        minutes, secs = divmod(rem, 60)
        if hours:
            return f"{hours}h {minutes:02d}m"
        if minutes:
            return f"{minutes}m {secs:02d}s"
        return f"{secs}s"

    def _on_status(self, message: str, kind: str):
        if kind == "stage":
            self._stage_started = time.monotonic()
            self._status_label.setText(message)
            self._stage_total = 0
            self._stage_current = 0
            self._progress.setRange(0, 0)
        elif kind in ("warning", "error"):
            self._append_log(f"{kind.upper()}: {message}")
        elif kind == "success":
            self._append_log(message)

    def _on_progress(self, label: str, current: int, total: int, detail: str, elapsed: float, eta: float):
        if label and label != self._status_label.text():
            self._status_label.setText(label)
        self._stage_total = total
        self._stage_current = current
        self._stage_eta = eta
        if total <= 0:
            self._progress.setRange(0, 0)
        else:
            self._progress.setRange(0, total)
            self._progress.setValue(min(current, total))
        self._current_label.setText(f"Current file: {detail}" if detail else "")

    def _append_log(self, line: str):
        if hasattr(self, "_details"):
            self._details.append(line)

    def _on_worker_finished(self, result):
        self._elapsed_timer.stop()
        if result.get("prepared_tools") == "adb":
            self._adb_path = Path(result["adb_path"])
            QMessageBox.information(
                self, "Android tools ready",
                "Android Platform-Tools has been installed. Select your connected device to continue.",
            )
            self._open_setup("android", restore_options=self._request.options)
            return
        if result.get("cancelled"):
            self._build_complete(result, cancelled=True)
            return
        if result.get("phase") == "preview":
            self._preview_result = result
            self._build_preview(result)
        else:
            self._build_complete(result)

    def _on_worker_failed(self, message: str, details: str):
        self._elapsed_timer.stop()
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Critical)
        dialog.setWindowTitle("GTMO could not continue")
        dialog.setText(message)
        dialog.setDetailedText(details)
        dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
        dialog.exec()
        self._build_home()

    def _cleanup_worker(self):
        self._worker = None
        self._thread = None

    def _preview_lines(self, result) -> list[tuple[str, str]]:
        kind = result["workflow"]
        plan = result["plan"]
        stats = result.get("stats")
        if kind == "organize":
            expected = stats.metadata_unique_records or stats.metadata_rows
            payload = sum(entry.size or 0 for entry in plan.manifest_entries if not entry.is_json)
            return [
                ("Source folder", str(self._request.source)),
                ("Takeout media files", f"{stats.source_media:,}"),
                ("Google Photos records", f"{expected:,}"),
                ("Additional media", f"{max(0, stats.source_media - expected):,}"),
                ("Estimated payload", self._format_bytes(payload)),
                ("JSON sidecars", f"{stats.jsons:,}"),
                ("Minimum-count check", "PASS" if stats.source_media >= expected else "FAIL — LIVE blocked"),
            ]
        if kind == "repair":
            return [
                ("Media files scanned", f"{len(plan.items):,}"),
                ("Dates resolved", f"{sum(bool(item.capture_dt) for item in plan.items):,}"),
                ("Files without a date", f"{sum(not item.capture_dt for item in plan.items):,}"),
                ("CSV matches", f"{sum(item.date_source == _engine.DateSource.CSV for item in plan.items):,}"),
                ("Filename dates", f"{sum(item.date_source == _engine.DateSource.FILENAME for item in plan.items):,}"),
                ("JSON dates", f"{sum(item.date_source == _engine.DateSource.JSON for item in plan.items):,}"),
                ("Embedded dates", f"{sum(item.date_source == _engine.DateSource.EXIF for item in plan.items):,}"),
            ]
        eligible = sum(record.selection_status == "eligible" for record in plan.records)
        return [
            ("Android device", plan.device_serial),
            ("Destination", plan.destination),
            ("Media files scanned", f"{len(plan.records):,}"),
            ("Eligible for transfer", f"{eligible:,}"),
            ("Excluded by cutoff", f"{sum(record.selection_status == 'excluded_after_cutoff' for record in plan.records):,}"),
            ("Unknown date excluded", f"{sum(record.selection_status == 'excluded_unknown_date' for record in plan.records):,}"),
            ("Batch size", f"{plan.initial_batch_size:,}"),
        ]

    @staticmethod
    def _format_bytes(size: int) -> str:
        if size >= 1024 ** 3:
            return f"{size / (1024 ** 3):.1f} GB"
        if size >= 1024 ** 2:
            return f"{size / (1024 ** 2):.1f} MB"
        return f"{size / 1024:.1f} KB"

    def _build_preview(self, result):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(11)
        layout.addLayout(self._heading("Review Your Choices", "Please confirm before continuing"))
        summary = QFrame()
        summary.setFrameShape(QFrame.Shape.StyledPanel)
        form = QFormLayout(summary)
        form.setContentsMargins(12, 10, 12, 10)
        for key, value in self._preview_lines(result):
            label = QLabel(value)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            form.addRow(key, label)
        layout.addWidget(summary)
        warning = QLabel("No media will be changed until you select Start.")
        warning.setStyleSheet("color: palette(mid);")
        warning.setWordWrap(True)
        layout.addWidget(warning)
        layout.addStretch(1)
        buttons = QHBoxLayout()
        back = QPushButton("← Back")
        back.clicked.connect(lambda: self._open_setup(self._request.workflow))
        start = QPushButton("Start")
        start.setDefault(True)
        start.clicked.connect(self._confirm_live)
        buttons.addWidget(back)
        buttons.addStretch(1)
        buttons.addWidget(start)
        layout.addLayout(buttons)
        self._set_page(page, 470, max(390, min(510, 210 + len(self._preview_lines(result)) * 28)))

    def _confirm_live(self):
        answer = QMessageBox.question(
            self, "Start live operation?",
            "GTMO is ready to apply the reviewed changes. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        plan = self._preview_result["plan"]
        self._start_worker("live", plan)

    def _build_complete(self, result, cancelled: bool = False):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        was_cancelled = cancelled or result.get("cancelled", False)
        title = "Operation Paused" if was_cancelled else "Operation Complete"
        subtitle = result.get("message", "Your operation has finished.")
        icon = self.style().standardIcon(
            QStyle.StandardPixmap.SP_MessageBoxWarning if was_cancelled else QStyle.StandardPixmap.SP_DialogApplyButton
        )
        layout.addLayout(self._heading(title, subtitle, icon))
        summary = QFrame()
        summary.setFrameShape(QFrame.Shape.StyledPanel)
        form = QFormLayout(summary)
        form.setContentsMargins(12, 10, 12, 10)
        workflow = result.get("workflow", self._request.workflow)
        plan = result.get("plan") or (self._preview_result or {}).get("plan")
        if workflow == "organize":
            stats = result.get("stats")
            if stats:
                values = [
                    ("Files processed", f"{stats.output_media or stats.source_media:,}"),
                    ("Dates applied", f"{stats.dated_output:,}"),
                    ("Already correct", f"{stats.already_correct:,}"),
                    ("Unresolved", f"{stats.skipped_unresolved:,}"),
                    ("Failures", f"{stats.processing_failed:,}"),
                ]
            else:
                values = []
        elif workflow == "repair":
            values = [
                ("Media files", f"{len(plan.items):,}"),
                ("Dates resolved", f"{sum(bool(item.capture_dt) for item in plan.items):,}"),
                ("Files still undated", f"{sum(not item.capture_dt for item in plan.items):,}"),
            ] if plan else []
        else:
            eligible = [record for record in plan.records if record.selection_status == "eligible"] if plan else []
            values = [
                ("Eligible files", f"{len(eligible):,}"),
                ("Transferred", f"{sum(record.transfer_status == 'pushed' for record in eligible):,}"),
                ("Verified and removed locally", f"{sum(record.source_delete_status == 'deleted_after_verification' for record in eligible):,}"),
                ("Retained locally", f"{sum(record.source_delete_status != 'deleted_after_verification' for record in eligible):,}"),
            ]
            if plan and plan.stopped_reason:
                values.append(("Status", plan.stopped_reason))
        for key, value in values:
            form.addRow(key, QLabel(value))
        layout.addWidget(summary)
        report_root = self._request.source
        report_path = report_root / "summary.txt"
        buttons = QHBoxLayout()
        if report_path.exists():
            view = QPushButton("View Report…")
            view.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(report_path))))
            buttons.addWidget(view)
        buttons.addStretch(1)
        close = QPushButton("Close")
        close.setDefault(True)
        close.clicked.connect(self._build_home)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        self._set_page(page, 470, 410)

    def _build_settings(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(22, 18, 22, 16)
        layout.setSpacing(12)
        layout.addLayout(self._heading("Settings", "GTMO preferences and managed components"))
        data_path = application_data_dir()
        label = QLabel(
            f"Application data\n{data_path}\n\n"
            "GTMO remembers the last working folder. External tools are stored separately "
            "from your media collection."
        )
        label.setWordWrap(True)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(label)
        layout.addStretch(1)
        back = QPushButton("← Back")
        back.clicked.connect(self._build_home)
        layout.addWidget(back, 0, Qt.AlignmentFlag.AlignLeft)
        self._set_page(page, 430, 340)


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("GTMO")
    app.setOrganizationName("GTMO")
    app.setApplicationVersion(__version__)
    window = MainWindow()
    window.show()
    return app.exec()


def run() -> int:
    return main()


if __name__ == "__main__":
    raise SystemExit(main())
