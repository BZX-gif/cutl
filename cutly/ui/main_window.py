"""CUTLY main window: Home / Import / Style / Workspace / Export / Settings.

Every button is wired to the real engine in the parent package
(``cutly.hardware``, ``cutly.analysis``, ``cutly.render``, …) running
in background QThreads.  No mock data, no fake success states: export
completion is only shown after the engine re-probes the output file.
"""
from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
    QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QRadioButton, QScrollArea,
    QSlider, QSpinBox, QStackedWidget, QTableWidget, QTableWidgetItem,
    QTextEdit, QVBoxLayout, QWidget,
)

from .. import __version__
from ..errors import CutlyError, ValidationError
from ..hardware import PROFILES, detect_hardware, recommended_threads, select_profile
from ..media import SUPPORTED_EXTENSIONS, format_duration
from ..paths import ensure_app_dirs, ffmpeg_version, find_ffmpeg
from ..project import (
    OutputSettings, Project, ProjectStore, clear_recovery, load_project,
    load_recovery, resolution_for, save_project, save_recovery,
)
from ..render import RenderRequest
from ..scoring import STYLES, Clip, get_style, sanitize_clips, validate_timestamp
from ..settings import Settings, load_settings, save_settings
from ..speech import WhisperLocalProvider, parse_srt, write_srt
from .theme import QSS
from .workers import AnalyzeWorker, HardwareWorker, ImportWorker, RenderWorker, TranscribeWorker

try:  # optional: real video preview when QtMultimedia + system libs exist
    from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
    from PySide6.QtMultimediaWidgets import QVideoWidget

    HAS_MULTIMEDIA = True
except Exception:  # pragma: no cover - depends on system libraries
    HAS_MULTIMEDIA = False

PAGE_HOME, PAGE_IMPORT, PAGE_STYLE, PAGE_WORKSPACE, PAGE_EXPORT, PAGE_SETTINGS = range(6)
PRIVACY_TEXT = (
    "CUTLY is local-first. Your videos never leave this computer:\n"
    "• All analysis and rendering runs on your own CPU/GPU via FFmpeg.\n"
    "• No account, no API key, no subscription, no cloud processing.\n"
    "• No analytics or telemetry of any kind — CUTLY does not phone home.\n"
    "• Projects, thumbnails and settings are stored only in CUTLY's app-data folder.\n"
    "• Optional speech recognition uses a locally installed model only; "
    "CUTLY never downloads models or sends audio anywhere.\n"
    "The only network activity CUTLY can ever make is a download *you* explicitly "
    "request (for example installing FFmpeg) outside the app."
)


def _dims_for_aspect(aspect: str, height: int, media) -> tuple:
    if aspect == "9:16":
        w = int(round(height * 9 / 16))
    elif aspect == "source" and media is not None:
        if media.display_height > 0:
            w = int(round(height * media.display_width / media.display_height))
        else:
            w = int(round(height * 16 / 9))
    else:
        w = int(round(height * 16 / 9))
    return max(2, w - w % 2), max(2, height - height % 2)


class CaptionDialog(QDialog):
    """Raw SRT editor — captions are editable text before export."""

    def __init__(self, srt_path: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Edit captions (.srt)")
        self.resize(640, 420)
        self.srt_path = srt_path
        layout = QVBoxLayout(self)
        hint = QLabel("One block per caption: number, then start --> end, then text. "
                      "Blank line between blocks. Changes apply when you press Save.")
        hint.setWordWrap(True)
        hint.setObjectName("dim")
        layout.addWidget(hint)
        self.editor = QPlainTextEdit()
        if srt_path and Path(srt_path).is_file():
            self.editor.setPlainText(Path(srt_path).read_text(encoding="utf-8", errors="replace"))
        layout.addWidget(self.editor)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _save(self):
        text = self.editor.toPlainText()
        if text.strip() and not parse_srt(text):
            QMessageBox.warning(self, "No valid captions found",
                                "The text contains no recognisable SRT caption blocks "
                                "(number / timestamps with --> / text). Fix the format or clear it.")
            return
        Path(self.srt_path).parent.mkdir(parents=True, exist_ok=True)
        Path(self.srt_path).write_text(text, encoding="utf-8")
        self.accept()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("CUTLY — Local Automatic Video Editor")
        self.resize(1180, 740)
        self.setMinimumSize(960, 620)
        self.setAcceptDrops(True)

        self.ffmpeg = find_ffmpeg()
        self.settings: Settings = load_settings()
        self.hw = None
        self.profile = PROFILES[2]
        self.project: Project | None = None
        self.project_path = ""
        self._workers: set = set()
        self._thumb_path = ""
        self._play_until_ms = None
        self._seeking = False

        self._build_ui()
        self._detect_hardware_async(test=False)
        self._refresh_home()
        self._check_recovery_banner()
        if not self.ffmpeg:
            self._set_status("FFmpeg not found — see Home for install guidance.")

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self):
        central = QWidget()
        central.setObjectName("central")
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Sidebar
        sidebar = QWidget()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(214)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(16, 18, 16, 12)
        side.setSpacing(6)
        logo = QLabel("CUTLY")
        logo.setObjectName("logo")
        sub = QLabel(f"local auto-editor · v{__version__}")
        sub.setObjectName("logoSub")
        side.addWidget(logo)
        side.addWidget(sub)
        side.addSpacing(14)
        self.nav_buttons = []
        for label in ("⌂  Home", "⬇  Import", "✦  Style", "🎞  Workspace", "⬆  Export", "⚙  Settings"):
            btn = QPushButton(label)
            btn.setObjectName("navBtn")
            btn.setProperty("active", False)
            btn.clicked.connect(lambda _=False, i=len(self.nav_buttons): self._goto(i))
            self.nav_buttons.append(btn)
            side.addWidget(btn)
        side.addStretch(1)
        self.hw_card_title = QLabel("Hardware profile")
        self.hw_card_title.setObjectName("cardTitle")
        self.hw_card = QLabel("Detecting hardware…")
        self.hw_card.setWordWrap(True)
        self.hw_card.setObjectName("dim")
        side.addWidget(self.hw_card_title)
        side.addWidget(self.hw_card)
        root.addWidget(sidebar)

        # Pages
        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_home())
        self.stack.addWidget(self._build_import())
        self.stack.addWidget(self._build_style())
        self.stack.addWidget(self._build_workspace())
        self.stack.addWidget(self._build_export())
        self.stack.addWidget(self._build_settings())
        root.addWidget(self.stack, 1)

        self.setCentralWidget(central)
        self.statusBar().showMessage("Ready.")
        self._goto(PAGE_HOME)

    def _page(self, title: str, subtitle: str = ""):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        t = QLabel(title)
        t.setObjectName("h1")
        layout.addWidget(t)
        if subtitle:
            s = QLabel(subtitle)
            s.setObjectName("dim")
            s.setWordWrap(True)
            layout.addWidget(s)
        return page, layout

    @staticmethod
    def _card():
        frame = QFrame()
        frame.setObjectName("card")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(16, 14, 16, 14)
        return frame, layout

    # -- HOME ------------------------------------------------------------
    def _build_home(self):
        page, lay = self._page("Home", "Import a video, pick a style, press Auto-Edit — "
                                      "everything runs locally on this machine.")
        self.recovery_banner, rlay = self._card()
        rt = QLabel("Unfinished project autosave found")
        rt.setObjectName("cardTitle")
        self.recovery_text = QLabel("")
        self.recovery_text.setWordWrap(True)
        rbtns = QHBoxLayout()
        open_rec = QPushButton("Open recovered project")
        open_rec.setObjectName("primary")
        open_rec.clicked.connect(self._open_recovery)
        discard_rec = QPushButton("Discard autosave")
        discard_rec.clicked.connect(lambda: (clear_recovery(), self._check_recovery_banner()))
        rbtns.addWidget(open_rec)
        rbtns.addWidget(discard_rec)
        rbtns.addStretch(1)
        rlay.addWidget(rt)
        rlay.addWidget(self.recovery_text)
        rlay.addLayout(rbtns)
        self.recovery_banner.hide()
        lay.addWidget(self.recovery_banner)

        row = QHBoxLayout()
        # Quick actions
        actions, alay = self._card()
        at = QLabel("Start")
        at.setObjectName("cardTitle")
        alay.addWidget(at)
        for label, fn, primary in (
            ("New project — import a video", lambda: self._goto(PAGE_IMPORT), True),
            ("Open project file…", self._open_project_dialog, False),
        ):
            b = QPushButton(label)
            if primary:
                b.setObjectName("primary")
            b.clicked.connect(fn)
            alay.addWidget(b)
        alay.addStretch(1)
        row.addWidget(actions, 1)

        # Hardware / status
        hwbox, hlay = self._card()
        ht = QLabel("This machine")
        ht.setObjectName("cardTitle")
        hlay.addWidget(ht)
        self.home_hw_lines = QLabel("Detecting…")
        self.home_hw_lines.setWordWrap(True)
        hlay.addWidget(self.home_hw_lines)
        self.home_ffmpeg_status = QLabel("")
        self.home_ffmpeg_status.setWordWrap(True)
        hlay.addWidget(self.home_ffmpeg_status)
        test_btn = QPushButton("Test hardware encoders (NVENC / AMF / Quick Sync)")
        test_btn.clicked.connect(lambda: self._detect_hardware_async(test=True))
        hlay.addWidget(test_btn)
        row.addWidget(hwbox, 2)
        lay.addLayout(row, 1)

        # Recent + last export
        recent_box, rlay2 = self._card()
        rt2 = QLabel("Recent projects")
        rt2.setObjectName("cardTitle")
        rlay2.addWidget(rt2)
        self.recent_list = QListWidget()
        self.recent_list.itemDoubleClicked.connect(self._open_recent)
        rlay2.addWidget(self.recent_list)
        self.last_export_label = QLabel("No export yet this session.")
        self.last_export_label.setObjectName("dim")
        self.last_export_label.setWordWrap(True)
        rlay2.addWidget(self.last_export_label)
        lay.addWidget(recent_box, 1)
        return page

    # -- IMPORT ----------------------------------------------------------
    def _build_import(self):
        page, lay = self._page("Import video",
                               "Drag & drop a video file anywhere on this window, or browse. "
                               "Your original file is never modified.")
        drop, dlay = self._card()
        self.drop_label = QLabel("Drop a video here\n\n" + " · ".join(sorted(SUPPORTED_EXTENSIONS)))
        self.drop_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.drop_label.setMinimumHeight(130)
        dlay.addWidget(self.drop_label)
        browse = QPushButton("Browse for video…")
        browse.setObjectName("primary")
        browse.clicked.connect(self._browse_video)
        dlay.addWidget(browse)
        lay.addWidget(drop)

        meta_box, mlay = self._card()
        mt = QLabel("Video details")
        mt.setObjectName("cardTitle")
        mlay.addWidget(mt)
        self.import_meta = QLabel("No video imported yet.")
        self.import_meta.setWordWrap(True)
        mlay.addWidget(self.import_meta)
        self.import_thumb = QLabel("")
        self.import_thumb.setFixedHeight(150)
        self.import_thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mlay.addWidget(self.import_thumb)
        self.import_error = QLabel("")
        self.import_error.setWordWrap(True)
        self.import_error.setStyleSheet("color: #f87171;")
        mlay.addWidget(self.import_error)
        lay.addWidget(meta_box, 1)

        self.to_style_btn = QPushButton("Continue to editing style →")
        self.to_style_btn.setObjectName("primary")
        self.to_style_btn.setEnabled(False)
        self.to_style_btn.clicked.connect(lambda: self._goto(PAGE_STYLE))
        lay.addWidget(self.to_style_btn)
        return page

    # -- STYLE -----------------------------------------------------------
    def _build_style(self):
        page, lay = self._page("Editing style",
                               "Styles tune scene/audio scoring, clip lengths and aspect. "
                               "You review and adjust every clip afterwards — nothing is final.")
        self.style_radios = {}
        grid = QVBoxLayout()
        for sid, style in STYLES.items():
            box, blay = self._card()
            radio = QRadioButton(f"{style.name}  —  {style.aspect}")
            radio.setObjectName("cardTitle")
            radio.toggled.connect(lambda checked, s=sid: self._on_style_picked(s) if checked else None)
            desc = QLabel(style.description)
            desc.setObjectName("dim")
            desc.setWordWrap(True)
            blay.addWidget(radio)
            blay.addWidget(desc)
            self.style_radios[sid] = radio
            grid.addWidget(box)
        wrap = QWidget()
        wrap.setLayout(grid)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(wrap)
        lay.addWidget(scroll, 1)

        self.analyze_status = QLabel("Analysis runs locally at low resolution (streaming, cancellable).")
        self.analyze_status.setWordWrap(True)
        lay.addWidget(self.analyze_status)
        self.analyze_bar = QProgressBar()
        self.analyze_bar.setValue(0)
        lay.addWidget(self.analyze_bar)
        btns = QHBoxLayout()
        self.analyze_btn = QPushButton("✦  Analyse & auto-edit")
        self.analyze_btn.setObjectName("primary")
        self.analyze_btn.clicked.connect(self._start_analysis)
        self.cancel_analyze_btn = QPushButton("Cancel analysis")
        self.cancel_analyze_btn.setEnabled(False)
        self.cancel_analyze_btn.clicked.connect(self._cancel_analysis)
        btns.addWidget(self.analyze_btn)
        btns.addWidget(self.cancel_analyze_btn)
        btns.addStretch(1)
        lay.addLayout(btns)
        return page

    # -- WORKSPACE -------------------------------------------------------
    def _build_workspace(self):
        page, lay = self._page("Workspace", "Review every automatic clip: trim, remove, restore, "
                                            "reorder, add music and captions before exporting.")
        body = QHBoxLayout()
        body.setSpacing(14)

        # Left: preview + transport
        left = QVBoxLayout()
        preview_box, play = self._card()
        pt = QLabel("Source preview")
        pt.setObjectName("cardTitle")
        play.addWidget(pt)
        self.player = None
        self.video_widget = None
        self.audio_output = None
        if HAS_MULTIMEDIA:
            try:
                self.video_widget = QVideoWidget()
                self.video_widget.setMinimumHeight(240)
                self.audio_output = QAudioOutput()
                self.player = QMediaPlayer()
                self.player.setAudioOutput(self.audio_output)
                self.player.setVideoOutput(self.video_widget)
                play.addWidget(self.video_widget)
            except Exception:
                self.player = None
                self.video_widget = None
        if self.player is None:
            self.preview_thumb = QLabel("No video loaded")
            self.preview_thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.preview_thumb.setMinimumHeight(240)
            play.addWidget(self.preview_thumb)
            note = QLabel("Live playback preview is unavailable on this system "
                          "(QtMultimedia/libraries). The thumbnail is shown instead — "
                          "editing, analysis and export are unaffected.")
            note.setObjectName("dim")
            note.setWordWrap(True)
            play.addWidget(note)
        transport = QHBoxLayout()
        self.play_btn = QPushButton("▶ Play")
        self.play_btn.setEnabled(False)
        self.play_btn.clicked.connect(self._toggle_play)
        self.seek_slider = QSlider(Qt.Orientation.Horizontal)
        self.seek_slider.setEnabled(False)
        self.seek_slider.setRange(0, 1000)
        self.seek_slider.sliderPressed.connect(lambda: setattr(self, "_seeking", True))
        self.seek_slider.sliderReleased.connect(self._seek_released)
        self.time_label = QLabel("0:00 / 0:00")
        transport.addWidget(self.play_btn)
        transport.addWidget(self.seek_slider, 1)
        transport.addWidget(self.time_label)
        play.addLayout(transport)
        left.addWidget(preview_box)

        # Clip editor (selected clip)
        editor_box, elay = self._card()
        et = QLabel("Selected clip")
        et.setObjectName("cardTitle")
        elay.addWidget(et)
        form = QFormLayout()
        self.clip_start_spin = QDoubleSpinBox()
        self.clip_start_spin.setRange(0, 86400)
        self.clip_start_spin.setDecimals(2)
        self.clip_start_spin.setSingleStep(0.5)
        self.clip_start_spin.setSuffix(" s")
        self.clip_end_spin = QDoubleSpinBox()
        self.clip_end_spin.setRange(0, 86400)
        self.clip_end_spin.setDecimals(2)
        self.clip_end_spin.setSingleStep(0.5)
        self.clip_end_spin.setSuffix(" s")
        form.addRow("Start", self.clip_start_spin)
        form.addRow("End", self.clip_end_spin)
        elay.addLayout(form)
        erow = QHBoxLayout()
        apply_btn = QPushButton("Apply times")
        apply_btn.clicked.connect(self._apply_clip_times)
        play_clip_btn = QPushButton("▶ Play clip")
        play_clip_btn.clicked.connect(self._play_selected_clip)
        erow.addWidget(apply_btn)
        erow.addWidget(play_clip_btn)
        erow.addStretch(1)
        elay.addLayout(erow)
        self.clip_reason_label = QLabel("Select a clip to see why it was chosen.")
        self.clip_reason_label.setWordWrap(True)
        self.clip_reason_label.setObjectName("dim")
        elay.addWidget(self.clip_reason_label)
        left.addWidget(editor_box)
        body.addLayout(left, 3)

        # Right: clip table + options
        right = QVBoxLayout()
        table_box, tlay = self._card()
        tt = QLabel("Clips (output order)")
        tt.setObjectName("cardTitle")
        tlay.addWidget(tt)
        self.clip_table = QTableWidget(0, 7)
        self.clip_table.setHorizontalHeaderLabels(["✓", "#", "Start", "End", "Dur", "Score", "Why"])
        self.clip_table.horizontalHeader().setStretchLastSection(True)
        self.clip_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.clip_table.itemSelectionChanged.connect(self._on_clip_selected)
        self.clip_table.itemChanged.connect(self._on_clip_enabled_toggled)
        tlay.addWidget(self.clip_table)
        clip_btns = QHBoxLayout()
        for label, fn in (
            ("Remove", self._remove_selected_clip),
            ("Restore", self._restore_selected_clip),
            ("Move ↑", lambda: self._move_selected_clip(-1)),
            ("Move ↓", lambda: self._move_selected_clip(1)),
            ("Add manual clip", self._add_manual_clip),
            ("Delete", self._delete_selected_clip),
        ):
            b = QPushButton(label)
            b.clicked.connect(fn)
            clip_btns.addWidget(b)
        tlay.addLayout(clip_btns)
        right.addWidget(table_box, 2)

        opt_box, olay = self._card()
        ot = QLabel("Edit options")
        ot.setObjectName("cardTitle")
        olay.addWidget(ot)
        oform = QFormLayout()
        self.music_label = QLabel("No background music")
        self.music_label.setWordWrap(True)
        music_row = QHBoxLayout()
        choose_music = QPushButton("Choose music…")
        choose_music.clicked.connect(self._choose_music)
        clear_music = QPushButton("Clear")
        clear_music.clicked.connect(lambda: self._set_music(""))
        music_row.addWidget(choose_music)
        music_row.addWidget(clear_music)
        oform.addRow("Music", self.music_label)
        oform.addRow("", music_row)
        self.music_vol = QSlider(Qt.Orientation.Horizontal)
        self.music_vol.setRange(0, 100)
        self.music_vol.valueChanged.connect(lambda v: self._opt_changed(music_volume=v / 100.0))
        oform.addRow("Music volume", self.music_vol)
        self.orig_vol = QSlider(Qt.Orientation.Horizontal)
        self.orig_vol.setRange(0, 100)
        self.orig_vol.valueChanged.connect(lambda v: self._opt_changed(original_volume=v / 100.0))
        oform.addRow("Original audio", self.orig_vol)
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("Opening title (optional)")
        self.title_edit.editingFinished.connect(lambda: self._opt_changed(title_text=self.title_edit.text()))
        oform.addRow("Title", self.title_edit)
        self.outro_edit = QLineEdit()
        self.outro_edit.setPlaceholderText("Outro text (optional)")
        self.outro_edit.editingFinished.connect(lambda: self._opt_changed(outro_text=self.outro_edit.text()))
        oform.addRow("Outro", self.outro_edit)
        self.aspect_combo = QComboBox()
        self.aspect_combo.addItems(["16:9", "9:16", "Source"])
        self.aspect_combo.currentTextChanged.connect(self._on_aspect_changed)
        oform.addRow("Aspect ratio", self.aspect_combo)
        self.fit_combo = QComboBox()
        self.fit_combo.addItems(["Crop fill", "Pad fit (bars)"])
        self.fit_combo.currentTextChanged.connect(self._on_fit_changed)
        oform.addRow("Fit mode", self.fit_combo)
        self.transition_combo = QComboBox()
        self.transition_combo.addItems(["Style default", "Hard cuts", "Crossfade 0.6s"])
        self.transition_combo.currentTextChanged.connect(self._on_transition_changed)
        oform.addRow("Transitions", self.transition_combo)
        olay.addLayout(oform)

        cap_row = QHBoxLayout()
        self.captions_label = QLabel("No captions")
        self.captions_label.setWordWrap(True)
        edit_caps = QPushButton("Edit captions…")
        edit_caps.clicked.connect(self._edit_captions)
        load_caps = QPushButton("Load .srt…")
        load_caps.clicked.connect(self._load_srt)
        cap_row.addWidget(edit_caps)
        cap_row.addWidget(load_caps)
        olay.addWidget(self.captions_label)
        olay.addLayout(cap_row)
        speech_row = QHBoxLayout()
        self.speech_note = QLabel("Speech recognition is optional and off by default on low-end hardware.")
        self.speech_note.setObjectName("dim")
        self.speech_note.setWordWrap(True)
        transcribe_btn = QPushButton("Transcribe locally (optional)")
        transcribe_btn.clicked.connect(self._transcribe)
        speech_row.addWidget(transcribe_btn)
        olay.addWidget(self.speech_note)
        olay.addLayout(speech_row)
        right.addWidget(opt_box, 1)
        body.addLayout(right, 4)

        lay.addLayout(body, 1)
        bottom = QHBoxLayout()
        self.reanalyze_btn = QPushButton("Re-analyse with current style")
        self.reanalyze_btn.clicked.connect(self._start_analysis)
        self.save_project_btn = QPushButton("Save project…")
        self.save_project_btn.setObjectName("primary")
        self.save_project_btn.clicked.connect(self._save_project_dialog)
        self.to_export_btn = QPushButton("Continue to export →")
        self.to_export_btn.setObjectName("primary")
        self.to_export_btn.clicked.connect(lambda: self._goto(PAGE_EXPORT))
        bottom.addWidget(self.reanalyze_btn)
        bottom.addStretch(1)
        bottom.addWidget(self.save_project_btn)
        bottom.addWidget(self.to_export_btn)
        lay.addLayout(bottom)
        if self.player is not None:
            self.player.positionChanged.connect(self._on_position_changed)
            self.player.durationChanged.connect(self._on_duration_changed)
        return page

    # -- EXPORT ----------------------------------------------------------
    def _build_export(self):
        page, lay = self._page("Export", "MP4 / H.264 + AAC. The finished file is verified "
                                         "(re-probed) before CUTLY reports success.")
        box, blay = self._card()
        bt = QLabel("Output settings")
        bt.setObjectName("cardTitle")
        blay.addWidget(bt)
        form = QFormLayout()
        self.exp_summary = QLabel("Import and analyse a video first.")
        self.exp_summary.setWordWrap(True)
        form.addRow("Edit", self.exp_summary)
        self.exp_res_combo = QComboBox()
        self.exp_res_combo.addItems(["720p", "1080p"])
        self.exp_res_combo.currentTextChanged.connect(self._on_export_res_changed)
        form.addRow("Resolution", self.exp_res_combo)
        self.exp_res_note = QLabel("")
        self.exp_res_note.setObjectName("dim")
        form.addRow("", self.exp_res_note)
        self.exp_fps_combo = QComboBox()
        self.exp_fps_combo.addItems(["24", "25", "30", "50", "60"])
        form.addRow("Frame rate", self.exp_fps_combo)
        self.exp_quality_combo = QComboBox()
        self.exp_quality_combo.addItems(["High quality", "Balanced", "Fastest"])
        form.addRow("Quality", self.exp_quality_combo)
        self.exp_encoder_combo = QComboBox()
        self.exp_encoder_combo.addItems(["Auto (recommended)", "CPU only", "Hardware encoder"])
        form.addRow("Encoder", self.exp_encoder_combo)
        self.exp_encoder_note = QLabel("")
        self.exp_encoder_note.setObjectName("dim")
        self.exp_encoder_note.setWordWrap(True)
        form.addRow("", self.exp_encoder_note)
        self.exp_path_edit = QLineEdit()
        self.exp_path_edit.setPlaceholderText("Output .mp4 path…")
        browse_out = QPushButton("Browse…")
        browse_out.clicked.connect(self._browse_export)
        out_row = QHBoxLayout()
        out_row.addWidget(self.exp_path_edit, 1)
        out_row.addWidget(browse_out)
        form.addRow("Save as", out_row)
        fmt = QLabel("Format: MP4 (H.264 video, AAC audio) — plays everywhere, no watermark.")
        fmt.setObjectName("dim")
        form.addRow("Format", fmt)
        blay.addLayout(form)
        lay.addWidget(box)

        self.export_bar = QProgressBar()
        self.export_bar.setValue(0)
        lay.addWidget(self.export_bar)
        self.export_status = QLabel("Ready.")
        self.export_status.setWordWrap(True)
        lay.addWidget(self.export_status)
        self.export_error = QLabel("")
        self.export_error.setWordWrap(True)
        self.export_error.setStyleSheet("color: #f87171;")
        lay.addWidget(self.export_error)
        btns = QHBoxLayout()
        self.export_btn = QPushButton("⬆  Export video")
        self.export_btn.setObjectName("primary")
        self.export_btn.clicked.connect(self._start_export)
        self.cancel_export_btn = QPushButton("Cancel export")
        self.cancel_export_btn.setEnabled(False)
        self.cancel_export_btn.clicked.connect(self._cancel_export)
        self.open_folder_btn = QPushButton("Open export folder")
        self.open_folder_btn.setEnabled(False)
        self.open_folder_btn.clicked.connect(self._open_export_folder)
        btns.addWidget(self.export_btn)
        btns.addWidget(self.cancel_export_btn)
        btns.addWidget(self.open_folder_btn)
        btns.addStretch(1)
        lay.addLayout(btns)
        lay.addStretch(1)
        return page

    # -- SETTINGS --------------------------------------------------------
    def _build_settings(self):
        page, lay = self._page("Settings", "Hardware profile is automatic by default; override only "
                                           "if you know your machine needs it.")
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        inner = QWidget()
        ilay = QVBoxLayout(inner)
        ilay.setContentsMargins(0, 0, 12, 0)

        hw_box, hlay = self._card()
        ht = QLabel("Hardware profile")
        ht.setObjectName("cardTitle")
        hlay.addWidget(ht)
        self.set_profile_combo = QComboBox()
        self.set_profile_combo.addItem("Automatic (recommended)", None)
        for pid, prof in PROFILES.items():
            self.set_profile_combo.addItem(f"Profile {pid} — {prof.name}", pid)
        self.set_profile_combo.currentIndexChanged.connect(self._on_settings_profile_changed)
        hlay.addWidget(self.set_profile_combo)
        self.set_profile_desc = QLabel("")
        self.set_profile_desc.setObjectName("dim")
        self.set_profile_desc.setWordWrap(True)
        hlay.addWidget(self.set_profile_desc)
        self.set_hw_details = QLabel("Detecting…")
        self.set_hw_details.setWordWrap(True)
        hlay.addWidget(self.set_hw_details)
        detect_btn = QPushButton("Re-detect hardware")
        detect_btn.clicked.connect(lambda: self._detect_hardware_async(test=False))
        hlay.addWidget(detect_btn)
        ilay.addWidget(hw_box)

        perf_box, play_ = self._card()
        pt = QLabel("Performance & folders")
        pt.setObjectName("cardTitle")
        play_.addWidget(pt)
        pform = QFormLayout()
        self.set_thread_spin = QSpinBox()
        self.set_thread_spin.setRange(0, 64)
        self.set_thread_spin.setSpecialValueText("Auto (profile budget)")
        pform.addRow("CPU thread limit", self.set_thread_spin)
        self.set_temp_edit = QLineEdit()
        self.set_temp_edit.setPlaceholderText("Auto (app data temp folder)")
        temp_row = QHBoxLayout()
        temp_row.addWidget(self.set_temp_edit, 1)
        tb = QPushButton("Browse…")
        tb.clicked.connect(lambda: self._pick_dir_into(self.set_temp_edit))
        temp_row.addWidget(tb)
        pform.addRow("Temporary folder", temp_row)
        self.set_export_edit = QLineEdit()
        self.set_export_edit.setPlaceholderText("Source video folder")
        exp_row = QHBoxLayout()
        exp_row.addWidget(self.set_export_edit, 1)
        eb = QPushButton("Browse…")
        eb.clicked.connect(lambda: self._pick_dir_into(self.set_export_edit))
        exp_row.addWidget(eb)
        pform.addRow("Default export folder", exp_row)
        self.set_res_combo = QComboBox()
        self.set_res_combo.addItems(["720p", "1080p"])
        pform.addRow("Default resolution", self.set_res_combo)
        self.set_fps_combo = QComboBox()
        self.set_fps_combo.addItems(["24", "25", "30", "50", "60"])
        pform.addRow("Default frame rate", self.set_fps_combo)
        self.set_monitor_check = QCheckBox("Show performance/hardware details")
        pform.addRow("", self.set_monitor_check)
        play_.addLayout(pform)
        ilay.addWidget(perf_box)

        priv_box, pvlay = self._card()
        pvt = QLabel("Privacy — local only")
        pvt.setObjectName("cardTitle")
        pvlay.addWidget(pvt)
        priv = QTextEdit()
        priv.setPlainText(PRIVACY_TEXT)
        priv.setReadOnly(True)
        priv.setFixedHeight(150)
        pvlay.addWidget(priv)
        self.set_ffmpeg_info = QLabel("")
        self.set_ffmpeg_info.setWordWrap(True)
        self.set_ffmpeg_info.setObjectName("dim")
        pvlay.addWidget(self.set_ffmpeg_info)
        ilay.addWidget(priv_box)

        self.save_settings_btn = QPushButton("Save settings")
        self.save_settings_btn.setObjectName("primary")
        self.save_settings_btn.clicked.connect(self._save_settings_from_ui)
        ilay.addWidget(self.save_settings_btn)
        ilay.addStretch(1)
        scroll_area.setWidget(inner)
        lay.addWidget(scroll_area, 1)
        return page

    # ------------------------------------------------------------------
    # Navigation / status / workers plumbing
    # ------------------------------------------------------------------
    def _goto(self, index: int):
        self.stack.setCurrentIndex(index)
        for i, btn in enumerate(self.nav_buttons):
            btn.setProperty("active", i == index)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        if index == PAGE_HOME:
            self._refresh_home()
        elif index == PAGE_EXPORT:
            self._refresh_export_page()
        elif index == PAGE_SETTINGS:
            self._sync_settings_ui()

    def _set_status(self, msg: str):
        self.statusBar().showMessage(msg)

    def _track(self, worker):
        self._workers.add(worker)
        worker.finished.connect(lambda: self._workers.discard(worker))

    def _show_error(self, title: str, msg: str):
        QMessageBox.critical(self, title, msg)

    def _require_ffmpeg(self) -> bool:
        if self.ffmpeg:
            return True
        self._show_error(
            "FFmpeg not found",
            "CUTLY needs FFmpeg for all video work.\n\n"
            "Install it from https://ffmpeg.org/download.html, make sure `ffmpeg` "
            "is on your PATH (or place ffmpeg.exe next to CUTLY), or set the "
            "CUTLY_FFMPEG environment variable to the ffmpeg executable.\n\n"
            "Nothing is uploaded anywhere — FFmpeg runs locally.")
        return False

    # ------------------------------------------------------------------
    # Hardware
    # ------------------------------------------------------------------
    def _detect_hardware_async(self, *, test: bool):
        if not self.ffmpeg:
            self.hw = detect_hardware(ffmpeg_path=None, disk_path=".")
            self._on_hardware_done(self.hw)
            return
        worker = HardwareWorker(self.ffmpeg, test_encoders=test, parent=self)
        worker.done.connect(self._on_hardware_done)
        worker.error.connect(lambda m: self._set_status(f"Hardware detection: {m}"))
        self._track(worker)
        worker.start()
        self._set_status("Testing hardware encoders…" if test else "Detecting hardware…")

    def _on_hardware_done(self, hw):
        self.hw = hw
        self.profile = select_profile(hw, self.settings.profile_override)
        self._refresh_hw_cards()
        self._set_status(f"Hardware profile {self.profile.id} ({self.profile.name}) selected.")
        self._autosave()

    def _refresh_hw_cards(self):
        if self.hw is None:
            return
        threads = recommended_threads(self.profile, self.hw,
                                      self.settings.thread_limit or None)
        lines = [f"Profile {self.profile.id} — {self.profile.name}"]
        lines += self.hw.summary_lines()[1:]  # skip OS line (sidebar space)
        lines.append(f"Safe FFmpeg threads: {threads}")
        self.hw_card.setText("\n".join(lines[:5]))
        self.home_hw_lines.setText("\n".join(
            [f"Selected: Profile {self.profile.id} — {self.profile.name}"] + self.hw.summary_lines()))
        if self.ffmpeg:
            self.home_ffmpeg_status.setText(
                f"FFmpeg: {self.ffmpeg}\n{ffmpeg_version(self.ffmpeg)}")
        else:
            self.home_ffmpeg_status.setText(
                "FFmpeg: NOT FOUND — install FFmpeg or set CUTLY_FFMPEG (see Settings).")
        self.set_hw_details.setText("\n".join(self.hw.summary_lines()))
        self._refresh_export_encoder_note()

    def _encoder_candidates(self, pref: str):
        from ..cli import _encoder_candidates as cli_candidates

        return cli_candidates(pref, self.hw, self.profile)

    # ------------------------------------------------------------------
    # Home / recents / recovery
    # ------------------------------------------------------------------
    def _refresh_home(self):
        try:
            store = ProjectStore()
            recents = store.list_recent(8)
            self.recent_list.clear()
            for r in recents:
                label = f"{r['name']}  ·  {r['style_id']}"
                if not r["exists"]:
                    label += "  (file missing)"
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, r["path"])
                if not r["exists"]:
                    item.setForeground(Qt.GlobalColor.gray)
                self.recent_list.addItem(item)
            last = store.get_meta("last_export_path", "")
            if last and Path(last).is_file():
                self.last_export_label.setText(f"Last export: {last}")
            elif not recents:
                self.last_export_label.setText("No projects yet — import a video to begin.")
        except Exception:
            pass
        self._check_recovery_banner()

    def _check_recovery_banner(self):
        try:
            rec = load_recovery()
        except Exception:
            rec = None
        if rec is not None and rec.source_path and Path(rec.source_path).is_file():
            self.recovery_banner.show()
            self.recovery_text.setText(
                f"'{rec.name}' from {rec.source_path} was autosaved before CUTLY closed. "
                "Open it to continue where you left off.")
        else:
            self.recovery_banner.hide()

    def _open_recovery(self):
        rec = load_recovery()
        if rec is None:
            self._check_recovery_banner()
            return
        self._set_project(rec, "")
        self._goto(PAGE_WORKSPACE if rec.clips else PAGE_STYLE)
        self._set_status("Recovered autosaved project.")

    def _open_recent(self, item):
        path = item.data(Qt.ItemDataRole.UserRole)
        if path:
            self.open_project_path(path)

    # ------------------------------------------------------------------
    # Import
    # ------------------------------------------------------------------
    def _browse_video(self):
        exts = " ".join(f"*{e}" for e in sorted(SUPPORTED_EXTENSIONS))
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose a video", "", f"Videos ({exts});;All files (*)")
        if path:
            self.import_file(path)

    def import_file(self, path: str):
        """Import (probe + thumbnail) on a background thread."""
        if not self._require_ffmpeg():
            return
        self.import_error.setText("")
        self.import_meta.setText(f"Reading '{Path(path).name}'…")
        self._set_status("Importing video…")
        worker = ImportWorker(self.ffmpeg, path, parent=self)
        worker.done.connect(lambda info, thumb: self._on_import_done(info, thumb, path))
        worker.error.connect(self._on_import_error)
        self._track(worker)
        worker.start()

    def _on_import_error(self, msg: str):
        self.import_meta.setText("No video imported yet.")
        self.import_error.setText(msg)
        self._set_status("Import failed.")
        self._show_error("Could not import video", msg)

    def _on_import_done(self, info, thumb_path: str, path: str):
        height_cap = min(1080 if self.settings.default_resolution == "1080p" else 720,
                         self.profile.max_export_height)
        style = get_style(self.project.style_id if self.project else "gaming_highlights")
        w, h = resolution_for(style.aspect, height_cap, info)
        proj = Project(
            name=f"{Path(path).stem} — {style.name}",
            source_path=str(Path(path).resolve()), media=info,
            style_id=style.id,
            output=OutputSettings(width=w, height=h, fps=self.settings.default_fps),
            profile_id=self.profile.id,
        )
        self._thumb_path = thumb_path
        self._set_project(proj, "")
        self.import_meta.setText(
            f"{Path(path).name}\n"
            f"Duration {format_duration(info.duration)} · {info.display_width}×{info.display_height}"
            + (" (vertical)" if info.is_vertical else "") +
            f" · {info.fps:g} fps\n"
            f"Video {info.video_codec or '?'} · Audio {info.audio_codec if info.has_audio else 'none'}"
            f" · {info.file_size_mb:.1f} MB")
        if thumb_path and Path(thumb_path).is_file():
            pix = QPixmap(thumb_path)
            if not pix.isNull():
                self.import_thumb.setPixmap(pix.scaled(420, 150, Qt.AspectRatioMode.KeepAspectRatio,
                                                       Qt.TransformationMode.SmoothTransformation))
        self.to_style_btn.setEnabled(True)
        self._set_status("Video imported. Choose a style, then Analyse & auto-edit.")
        self._goto(PAGE_STYLE)

    # ------------------------------------------------------------------
    # Project state sync
    # ------------------------------------------------------------------
    def _set_project(self, proj: Project, path: str):
        self.project = proj
        self.project_path = path or ""
        if proj.media is not None:
            self.to_style_btn.setEnabled(True)
            self.import_meta.setText(
                f"{Path(proj.source_path).name}\n"
                f"Duration {format_duration(proj.media.duration)} · "
                f"{proj.media.display_width}×{proj.media.display_height} · {proj.media.fps:g} fps\n"
                f"Video {proj.media.video_codec or '?'} · "
                f"Audio {proj.media.audio_codec if proj.media.has_audio else 'none'}")
        # style radios
        radio = self.style_radios.get(proj.style_id)
        if radio is not None:
            radio.setChecked(True)
        # options controls
        self.music_label.setText(Path(proj.music_path).name if proj.music_path else "No background music")
        self.music_vol.setValue(int(proj.music_volume * 100))
        self.orig_vol.setValue(int(proj.original_volume * 100))
        self.title_edit.setText(proj.title_text)
        self.outro_edit.setText(proj.outro_text)
        aspect = get_style(proj.style_id).aspect
        idx = self.aspect_combo.findText({"16:9": "16:9", "9:16": "9:16"}.get(aspect, "Source"))
        self.aspect_combo.setCurrentIndex(max(0, idx))
        self.fit_combo.setCurrentIndex(1 if proj.output.aspect_mode == "pad" else 0)
        t_idx = 0 if proj.transition_override < 0 else (1 if proj.transition_override == 0 else 2)
        self.transition_combo.setCurrentIndex(t_idx)
        self.captions_label.setText(
            f"Captions: {Path(proj.captions_srt).name}" if proj.captions_srt else "No captions")
        # player
        if self.player is not None and proj.source_path:
            try:
                self.player.setSource(QUrl.fromLocalFile(proj.source_path))
                self.play_btn.setEnabled(True)
                self.seek_slider.setEnabled(True)
            except Exception:
                pass
        if self.player is None and self._thumb_path and Path(self._thumb_path).is_file():
            pix = QPixmap(self._thumb_path)
            if not pix.isNull():
                self.preview_thumb.setPixmap(pix.scaled(560, 300, Qt.AspectRatioMode.KeepAspectRatio,
                                                        Qt.TransformationMode.SmoothTransformation))
        self._refresh_clip_table()
        self._autosave()

    def _autosave(self):
        if self.project is None:
            return
        try:
            save_recovery(self.project)
        except Exception:
            pass

    def _on_style_picked(self, style_id: str):
        if self.project is None:
            return
        self.project.style_id = style_id
        self._autosave()

    # ------------------------------------------------------------------
    # Analysis
    # ------------------------------------------------------------------
    def _start_analysis(self):
        if not self._require_ffmpeg():
            return
        if self.project is None or self.project.media is None:
            self._show_error("No video", "Import a video first (Import page), then run analysis.")
            self._goto(PAGE_IMPORT)
            return
        style_id = self.project.style_id
        for sid, radio in self.style_radios.items():
            if radio.isChecked():
                style_id = sid
                self.project.style_id = sid
                break
        marks = [c.start for c in self.project.clips if c.manual]
        self.analyze_btn.setEnabled(False)
        self.cancel_analyze_btn.setEnabled(True)
        self.analyze_bar.setValue(0)
        worker = AnalyzeWorker(self.ffmpeg, self.project.media, self.profile,
                               style_id, marks, parent=self)
        worker.progress.connect(self._on_analysis_progress)
        worker.done.connect(self._on_analysis_done)
        worker.error.connect(self._on_analysis_error)
        self._current_analyze_worker = worker
        self._track(worker)
        worker.start()
        self._goto(PAGE_STYLE)
        self._set_status("Analysing video locally…")

    def _on_analysis_progress(self, stage: str, pct: int, msg: str):
        self.analyze_bar.setValue(pct)
        self.analyze_status.setText(msg)
        self._set_status(msg)

    def _on_analysis_done(self, result):
        self.analyze_btn.setEnabled(True)
        self.cancel_analyze_btn.setEnabled(False)
        self.analyze_bar.setValue(100)
        if self.project is None:
            return
        self.project.clips = result["clips"]
        self.project.analysis = {"scene_cuts": result["scene_cuts"], "buckets": result["buckets"]}
        self.project.touch()
        self._refresh_clip_table()
        self._autosave()
        self.analyze_status.setText(
            f"Done: {len(result['scene_cuts'])} scene cuts, "
            f"{len(result['clips'])} clips selected. Review them in the Workspace.")
        self._goto(PAGE_WORKSPACE)
        self._set_status("Auto-edit complete — review your clips.")

    def _on_analysis_error(self, msg: str):
        self.analyze_btn.setEnabled(True)
        self.cancel_analyze_btn.setEnabled(False)
        self.analyze_status.setText(msg)
        self._show_error("Analysis failed", msg)

    def _cancel_analysis(self):
        worker = getattr(self, "_current_analyze_worker", None)
        if worker is not None:
            worker.stop()
            self.analyze_status.setText("Cancelling analysis…")
            self._set_status("Cancelling analysis…")

    # ------------------------------------------------------------------
    # Workspace: clips
    # ------------------------------------------------------------------
    def _refresh_clip_table(self):
        # Preserve the selected clip (by id) across rebuilds — otherwise
        # Remove/Restore/Move would act on "no selection" after any refresh.
        selected = self._selected_clip()
        selected_id = selected.id if selected is not None else None
        self.clip_table.itemChanged.disconnect(self._on_clip_enabled_toggled)
        self.clip_table.setRowCount(0)
        if self.project is None:
            self.clip_table.itemChanged.connect(self._on_clip_enabled_toggled)
            return
        for i, clip in enumerate(self.project.clips):
            row = self.clip_table.rowCount()
            self.clip_table.insertRow(row)
            check = QTableWidgetItem()
            check.setCheckState(Qt.CheckState.Checked if clip.enabled else Qt.CheckState.Unchecked)
            check.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.clip_table.setItem(row, 0, check)
            vals = [str(i + 1), format_duration(clip.start), format_duration(clip.end),
                    f"{clip.duration:.1f}s", f"{clip.score:.2f}"]
            for col, v in enumerate(vals, start=1):
                item = QTableWidgetItem(v)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.clip_table.setItem(row, col, item)
            why = QTableWidgetItem("; ".join(clip.reasons) + ("  [manual]" if clip.manual else ""))
            why.setToolTip("\n".join(clip.reasons))
            self.clip_table.setItem(row, 6, why)
            if not clip.enabled:
                for col in range(7):
                    it = self.clip_table.item(row, col)
                    if it is not None:
                        it.setForeground(Qt.GlobalColor.gray)
        self.clip_table.itemChanged.connect(self._on_clip_enabled_toggled)
        if selected_id is not None and self.project is not None:
            for row_i, c in enumerate(self.project.clips):
                if c.id == selected_id:
                    self.clip_table.selectRow(row_i)
                    break
        self._update_clip_editor()

    def _selected_index(self):
        rows = self.clip_table.selectionModel().selectedRows() if self.clip_table.selectionModel() else []
        return rows[0].row() if rows else -1

    def _selected_clip(self):
        idx = self._selected_index()
        if self.project is None or idx < 0 or idx >= len(self.project.clips):
            return None
        return self.project.clips[idx]

    def _on_clip_selected(self):
        self._update_clip_editor()

    def _update_clip_editor(self):
        clip = self._selected_clip()
        if clip is None:
            self.clip_reason_label.setText("Select a clip to see why it was chosen.")
            return
        self.clip_start_spin.setValue(clip.start)
        self.clip_end_spin.setValue(clip.end)
        reasons = "; ".join(clip.reasons) or "No recorded reason."
        self.clip_reason_label.setText(
            f"Score {clip.score:.2f} — {reasons}" + ("  [added manually]" if clip.manual else ""))

    def _on_clip_enabled_toggled(self, item):
        if self.project is None or item.column() != 0:
            return
        idx = item.row()
        if 0 <= idx < len(self.project.clips):
            self.project.clips[idx].enabled = item.checkState() == Qt.CheckState.Checked
            self._refresh_clip_table()
            self._autosave()

    def _apply_clip_times(self):
        clip = self._selected_clip()
        if clip is None or self.project is None or self.project.media is None:
            return
        try:
            dur = self.project.media.duration
            clip.start = validate_timestamp(self.clip_start_spin.value(), dur, field_name="Clip start")
            clip.end = validate_timestamp(self.clip_end_spin.value(), dur, field_name="Clip end")
            self.project.clips = sanitize_clips(self.project.clips, dur, sort=False)
        except CutlyError as exc:
            self._show_error("Invalid clip times", exc.user_message)
            self._refresh_clip_table()
            return
        clip.reasons = list(clip.reasons) + ["times adjusted by user"]
        self._refresh_clip_table()
        self._autosave()
        self._set_status("Clip times updated.")

    def _remove_selected_clip(self):
        clip = self._selected_clip()
        if clip is None:
            return
        clip.enabled = False
        self._refresh_clip_table()
        self._autosave()

    def _restore_selected_clip(self):
        clip = self._selected_clip()
        if clip is None:
            return
        clip.enabled = True
        self._refresh_clip_table()
        self._autosave()

    def _move_selected_clip(self, delta: int):
        if self.project is None:
            return
        idx = self._selected_index()
        nxt = idx + delta
        if idx < 0 or nxt < 0 or nxt >= len(self.project.clips):
            return
        clips = self.project.clips
        clips[idx], clips[nxt] = clips[nxt], clips[idx]
        self._refresh_clip_table()
        self.clip_table.selectRow(nxt)
        self._autosave()

    def _add_manual_clip(self):
        if self.project is None or self.project.media is None:
            return
        dur = self.project.media.duration
        try:
            start = validate_timestamp(self.clip_start_spin.value(), dur, field_name="Clip start")
            end = validate_timestamp(self.clip_end_spin.value(), dur, field_name="Clip end")
            if end - start < 0.5:
                raise ValidationError("Manual clip must be at least 0.5 seconds long.")
            clip = Clip(start=start, end=end, score=0.0,
                        reasons=["added manually by user"], enabled=True, manual=True)
            self.project.clips.append(clip)
            self.project.clips = sanitize_clips(self.project.clips, dur, sort=False)
        except CutlyError as exc:
            self._show_error("Invalid manual clip", exc.user_message)
            self._refresh_clip_table()
            return
        self._refresh_clip_table()
        self._autosave()
        self._set_status("Manual clip added (at the end of the order — use Move ↑ to reposition).")

    def _delete_selected_clip(self):
        idx = self._selected_index()
        if self.project is None or idx < 0:
            return
        del self.project.clips[idx]
        self._refresh_clip_table()
        self._autosave()

    # ------------------------------------------------------------------
    # Workspace: options
    # ------------------------------------------------------------------
    def _opt_changed(self, **kw):
        if self.project is None:
            return
        for key, val in kw.items():
            setattr(self.project, key, val)
        self._autosave()

    def _choose_music(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Choose background music", "",
            "Audio (*.mp3 *.aac *.m4a *.wav *.ogg *.flac);;All files (*)")
        if path:
            self._set_music(path)

    def _set_music(self, path: str):
        self.music_label.setText(Path(path).name if path else "No background music")
        self._opt_changed(music_path=path)

    def _on_aspect_changed(self, text: str):
        if self.project is None:
            return
        aspect = {"16:9": "16:9", "9:16": "9:16", "Source": "source"}[text]
        w, h = _dims_for_aspect(aspect, self.project.output.height, self.project.media)
        self.project.output.width, self.project.output.height = w, h
        self._autosave()

    def _on_fit_changed(self, text: str):
        if self.project is None:
            return
        self.project.output.aspect_mode = "pad" if text.startswith("Pad") else "crop"
        self._autosave()

    def _on_transition_changed(self, text: str):
        if self.project is None:
            return
        self.project.transition_override = {
            "Style default": -1.0, "Hard cuts": 0.0, "Crossfade 0.6s": 0.6}[text]
        self._autosave()

    # ------------------------------------------------------------------
    # Workspace: captions / speech
    # ------------------------------------------------------------------
    def _ensure_captions_path(self) -> str:
        if self.project is None:
            return ""
        if self.project.captions_srt:
            return self.project.captions_srt
        dirs = ensure_app_dirs()
        path = dirs["temp"] / f"captions-{self.project.id[:8]}.srt"
        write_srt([], path)
        self.project.captions_srt = str(path)
        self.captions_label.setText("Captions: (new — click Edit captions)")
        self._autosave()
        return str(path)

    def _edit_captions(self):
        if self.project is None:
            return
        path = self._ensure_captions_path()
        if not path:
            return
        dlg = CaptionDialog(path, self)
        if dlg.exec():
            self.captions_label.setText(f"Captions: {Path(path).name}")
            self._autosave()
            self._set_status("Captions saved — they will be burned into the export.")

    def _load_srt(self):
        path, _ = QFileDialog.getOpenFileName(self, "Load captions (.srt)", "", "Subtitles (*.srt)")
        if not path:
            return
        try:
            segments = parse_srt(Path(path).read_text(encoding="utf-8", errors="replace"))
        except Exception as exc:
            self._show_error("Could not load captions", str(exc))
            return
        if not segments:
            self._show_error("No captions found", "That .srt file contains no readable caption blocks.")
            return
        if self.project is not None:
            self.project.captions_srt = path
            self.captions_label.setText(f"Captions: {Path(path).name} ({len(segments)} lines)")
            self._autosave()

    def _transcribe(self):
        if self.project is None or not self.project.source_path:
            self._show_error("No video", "Import a video first.")
            return
        provider = WhisperLocalProvider()
        ok, _where = provider.available()
        if not ok:
            QMessageBox.information(
                self, "Local speech recognition not installed",
                "CUTLY has no local Whisper engine on this machine.\n\n"
                + provider.RESOURCE_NOTE
                + "\n\nManual captions (Edit captions) work on any machine with no download.")
            return
        if not self.profile.allow_speech:
            reply = QMessageBox.question(
                self, "Resource-heavy on this profile",
                f"Your hardware profile ({self.profile.name}) disables speech recognition "
                "by default because models need significant RAM. Run transcription anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                return
        self._set_status("Transcribing locally (this can take a while)…")
        worker = TranscribeWorker("whisper", self.project.source_path, parent=self)
        worker.done.connect(self._on_transcribed)
        worker.error.connect(lambda m: self._show_error("Transcription failed", m))
        self._track(worker)
        worker.start()

    def _on_transcribed(self, segments):
        if self.project is None:
            return
        path = self._ensure_captions_path()
        if path:
            write_srt(segments, path)
            self.project.captions_srt = path
            self.captions_label.setText(f"Captions: {Path(path).name} ({len(segments)} lines)")
            self._autosave()
        self._set_status("Transcription ready — review it with Edit captions before exporting.")

    # ------------------------------------------------------------------
    # Player
    # ------------------------------------------------------------------
    def _toggle_play(self):
        if self.player is None:
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
            self.play_btn.setText("▶ Play")
        else:
            self._play_until_ms = None
            self.player.play()
            self.play_btn.setText("❚❚ Pause")

    def _play_selected_clip(self):
        clip = self._selected_clip()
        if self.player is None or clip is None:
            if clip is not None:
                self._set_status("Live preview unavailable on this system — times shown are exact.")
            return
        self._play_until_ms = int(clip.end * 1000)
        self.player.setPosition(int(clip.start * 1000))
        self.player.play()
        self.play_btn.setText("❚❚ Pause")

    def _seek_released(self):
        self._seeking = False
        if self.player is None or self.project is None or not self.project.media:
            return
        self.player.setPosition(int(self.seek_slider.value() / 1000.0 * self.project.media.duration * 1000))

    def _on_duration_changed(self, duration_ms: int):
        self.play_btn.setEnabled(duration_ms > 0)

    def _on_position_changed(self, position_ms: int):
        if self._play_until_ms is not None and position_ms >= self._play_until_ms:
            self.player.pause()
            self.play_btn.setText("▶ Play")
            self._play_until_ms = None
            return
        if self._seeking or self.project is None or not self.project.media:
            return
        dur = self.project.media.duration
        if dur > 0:
            self.seek_slider.setValue(int(position_ms / 1000.0 / dur * 1000))
            self.time_label.setText(
                f"{format_duration(position_ms / 1000.0)} / {format_duration(dur)}")

    # ------------------------------------------------------------------
    # Project open/save
    # ------------------------------------------------------------------
    def _open_project_dialog(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Open CUTLY project", "", "CUTLY project (*.cutly.json *.json)")
        if path:
            self.open_project_path(path)

    def open_project_path(self, path: str):
        try:
            proj = load_project(path)
        except CutlyError as exc:
            self._show_error("Could not open project", exc.user_message)
            return
        if proj.source_path and not Path(proj.source_path).is_file():
            self._show_error("Source video missing",
                             f"The source video for this project is missing:\n{proj.source_path}\n\n"
                             "Re-import the video or restore the file, then reopen the project.")
            return
        self._set_project(proj, str(Path(path).resolve()))
        self._goto(PAGE_WORKSPACE if proj.clips else PAGE_STYLE)
        self._set_status(f"Opened project '{proj.name}'.")

    def _save_project_dialog(self):
        if self.project is None:
            return
        default = self.project_path or str(Path.home() / f"{Path(self.project.source_path).stem}.cutly.json")
        path, _ = QFileDialog.getSaveFileName(self, "Save project", default,
                                              "CUTLY project (*.cutly.json)")
        if not path:
            return
        if not path.endswith(".cutly.json"):
            path += ".cutly.json"
        try:
            save_project(self.project, path)
        except CutlyError as exc:
            self._show_error("Save failed", exc.user_message)
            return
        self.project_path = path
        clear_recovery()
        self._set_status(f"Project saved: {path}")
        self._refresh_home()

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------
    def _refresh_export_encoder_note(self):
        if not hasattr(self, "exp_encoder_note"):
            return
        working = self.hw.working_hw_encoders() if self.hw else []
        if working:
            labels = ", ".join(working)
            self.exp_encoder_note.setText(f"Tested & working hardware encoders: {labels}. "
                                          "Auto prefers them with CPU fallback.")
        else:
            self.exp_encoder_note.setText(
                "No hardware encoder has been test-verified on this machine "
                "(use Home → 'Test hardware encoders'). CPU encoding will be used; "
                "selecting Hardware falls back to CPU automatically.")
            if self.exp_encoder_combo.currentIndex() == 2:
                self.exp_encoder_combo.setCurrentIndex(0)

    def _refresh_export_page(self):
        if self.project is None or self.project.media is None:
            self.exp_summary.setText("Import and analyse a video first.")
            return
        enabled = self.project.enabled_clips()
        total = sum(c.duration for c in enabled)
        style = get_style(self.project.style_id)
        trans = self.project.transition_override if self.project.transition_override >= 0 else style.transition_seconds
        from ..render import effective_transition, expected_duration

        eff = expected_duration(enabled, effective_transition(enabled, trans)) if enabled else 0
        self.exp_summary.setText(
            f"{Path(self.project.source_path).name} · {len(enabled)} clip(s) · "
            f"about {format_duration(eff)} output · style {style.name}")
        # resolution combo reflects current output height
        target = "1080p" if self.project.output.height >= 1080 else "720p"
        idx = self.exp_res_combo.findText(target)
        if idx >= 0:
            self.exp_res_combo.setCurrentIndex(idx)
        cap = self.profile.max_export_height
        self.exp_res_note.setText(
            f"Profile {self.profile.id} ({self.profile.name}) default cap: {cap}p. "
            + ("1080p is allowed on this profile." if cap >= 1080
               else "Choose 1080p only if you accept slower rendering on this machine."))
        fps_idx = self.exp_fps_combo.findText(str(self.project.output.fps))
        if fps_idx >= 0:
            self.exp_fps_combo.setCurrentIndex(fps_idx)
        qmap = {"high": 0, "balanced": 1, "fast": 2}
        self.exp_quality_combo.setCurrentIndex(qmap.get(self.project.output.quality, 1))
        if not self.exp_path_edit.text():
            export_dir = self.settings.export_dir or str(Path(self.project.source_path).parent)
            stem = Path(self.project.source_path).stem
            self.exp_path_edit.setText(str(Path(export_dir) / f"{stem} CUTLY edit.mp4"))
        self._refresh_export_encoder_note()

    def _on_export_res_changed(self, text: str):
        if self.project is None:
            return
        height = 1080 if text == "1080p" else 720
        aspect_text = self.aspect_combo.currentText()
        aspect = {"16:9": "16:9", "9:16": "9:16", "Source": "source"}.get(aspect_text, "16:9")
        w, h = _dims_for_aspect(aspect, height, self.project.media)
        self.project.output.width, self.project.output.height = w, h
        self._autosave()

    def _browse_export(self):
        path, _ = QFileDialog.getSaveFileName(
            self, "Export video as", self.exp_path_edit.text() or "edit.mp4",
            "MP4 video (*.mp4)")
        if path:
            self.exp_path_edit.setText(path)

    def _start_export(self):
        if not self._require_ffmpeg():
            return
        if self.project is None:
            self._show_error("Nothing to export", "Import a video and analyse it first.")
            return
        # sync export controls into project output settings
        self.project.output.fps = int(self.exp_fps_combo.currentText())
        self.project.output.quality = ["high", "balanced", "fast"][self.exp_quality_combo.currentIndex()]
        self.project.output.encoder = ["auto", "cpu", "hw"][self.exp_encoder_combo.currentIndex()]
        out_path = self.exp_path_edit.text().strip()
        self.export_error.setText("")
        try:
            self.project.validate_for_render()
            from ..paths import validate_new_output_path

            validate_new_output_path(self.project.source_path, out_path)
        except CutlyError as exc:
            self.export_error.setText(exc.user_message)
            self._show_error("Cannot export yet", exc.user_message)
            return
        style = get_style(self.project.style_id)
        transition = (self.project.transition_override if self.project.transition_override >= 0
                      else style.transition_seconds)
        threads = recommended_threads(self.profile, self.hw, self.settings.thread_limit or None)
        req = RenderRequest(
            source=self.project.source_path, clips=self.project.enabled_clips(),
            output_path=str(Path(out_path).resolve()),
            width=self.project.output.width, height=self.project.output.height,
            fps=self.project.output.fps, quality=self.project.output.quality,
            aspect_mode=self.project.output.aspect_mode,
            music_path=self.project.music_path, music_volume=self.project.music_volume,
            original_volume=self.project.original_volume,
            title_text=self.project.title_text, outro_text=self.project.outro_text,
            transition_seconds=transition, captions_srt=self.project.captions_srt,
            has_audio=self.project.media.has_audio if self.project.media else True,
            threads=threads)
        candidates = self._encoder_candidates(self.project.output.encoder)
        self.export_btn.setEnabled(False)
        self.cancel_export_btn.setEnabled(True)
        self.open_folder_btn.setEnabled(False)
        self.export_bar.setValue(0)
        self._autosave()
        worker = RenderWorker(self.ffmpeg, req, self.profile, candidates, parent=self)
        worker.progress.connect(self._on_export_progress)
        worker.done.connect(self._on_export_done)
        worker.error.connect(self._on_export_error)
        self._current_render_worker = worker
        self._track(worker)
        worker.start()
        self._set_status("Exporting…")

    def _on_export_progress(self, pct: int, msg: str):
        self.export_bar.setValue(pct)
        self.export_status.setText(msg)
        self._set_status(msg)

    def _on_export_done(self, result):
        self.export_btn.setEnabled(True)
        self.cancel_export_btn.setEnabled(False)
        self.open_folder_btn.setEnabled(True)
        self.export_bar.setValue(100)
        msg = (f"Export complete (verified): {result.output_path}\n"
               f"{result.width}×{result.height} · {format_duration(result.duration)} · "
               f"{result.size_bytes / (1024 * 1024):.1f} MB · encoder {result.encoder_used}")
        if result.fell_back:
            msg += "\nNote: the hardware encoder failed and CUTLY fell back to the CPU encoder."
        self.export_status.setText(msg)
        self._set_status("Export complete.")
        if self.project is not None:
            self.project.last_export_path = result.output_path
            try:
                ProjectStore().set_meta("last_export_path", result.output_path)
                if self.project_path:
                    save_project(self.project, self.project_path)
            except Exception:
                pass
        self._refresh_home()

    def _on_export_error(self, msg: str):
        self.export_btn.setEnabled(True)
        self.cancel_export_btn.setEnabled(False)
        self.export_status.setText("Export did not complete.")
        self.export_error.setText(msg)
        self._set_status("Export failed.")

    def _cancel_export(self):
        worker = getattr(self, "_current_render_worker", None)
        if worker is not None:
            worker.stop()
            self.export_status.setText("Cancelling export (partial file will be removed)…")

    def _open_export_folder(self):
        target = self.exp_path_edit.text().strip()
        folder = str(Path(target).resolve().parent) if target else ""
        if folder and Path(folder).is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def _pick_dir_into(self, edit: QLineEdit):
        path = QFileDialog.getExistingDirectory(self, "Choose folder", edit.text() or str(Path.home()))
        if path:
            edit.setText(path)

    def _sync_settings_ui(self):
        for i in range(self.set_profile_combo.count()):
            if self.set_profile_combo.itemData(i) == self.settings.profile_override:
                self.set_profile_combo.setCurrentIndex(i)
                break
        self._on_settings_profile_changed(self.set_profile_combo.currentIndex())
        self.set_thread_spin.setValue(self.settings.thread_limit)
        self.set_temp_edit.setText(self.settings.temp_dir)
        self.set_export_edit.setText(self.settings.export_dir)
        idx = self.set_res_combo.findText(self.settings.default_resolution)
        if idx >= 0:
            self.set_res_combo.setCurrentIndex(idx)
        idx = self.set_fps_combo.findText(str(self.settings.default_fps))
        if idx >= 0:
            self.set_fps_combo.setCurrentIndex(idx)
        self.set_monitor_check.setChecked(self.settings.monitor_performance)
        if self.ffmpeg:
            self.set_ffmpeg_info.setText(
                f"FFmpeg found: {self.ffmpeg}\n{ffmpeg_version(self.ffmpeg)}\n"
                "Override with CUTLY_FFMPEG / CUTLY_FFPROBE environment variables if needed.")
        else:
            self.set_ffmpeg_info.setText(
                "FFmpeg NOT found. Install from https://ffmpeg.org/download.html and put "
                "`ffmpeg` on PATH, or set CUTLY_FFMPEG to the executable path.")

    def _on_settings_profile_changed(self, _index: int):
        pid = self.set_profile_combo.currentData()
        prof = PROFILES[pid] if pid else self.profile
        label = "Automatic — " if pid is None else ""
        self.set_profile_desc.setText(
            f"{label}Profile {prof.id} — {prof.name}: {prof.description} "
            f"Analysis {prof.analysis_width}px@{prof.analysis_fps:g}fps, "
            f"max {prof.max_ffmpeg_threads} FFmpeg threads, exports to {prof.max_export_height}p.")

    def _save_settings_from_ui(self):
        self.settings.profile_override = self.set_profile_combo.currentData()
        self.settings.thread_limit = self.set_thread_spin.value()
        self.settings.temp_dir = self.set_temp_edit.text().strip()
        self.settings.export_dir = self.set_export_edit.text().strip()
        self.settings.default_resolution = self.set_res_combo.currentText()
        self.settings.default_fps = int(self.set_fps_combo.currentText())
        self.settings.monitor_performance = self.set_monitor_check.isChecked()
        self.settings.privacy_acknowledged = True
        save_settings(self.settings)
        self.profile = select_profile(self.hw or detect_hardware(), self.settings.profile_override)
        self._refresh_hw_cards()
        self._set_status("Settings saved.")

    # ------------------------------------------------------------------
    # Drag & drop / close
    # ------------------------------------------------------------------
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        for url in urls:
            path = url.toLocalFile()
            if Path(path).suffix.lower() in SUPPORTED_EXTENSIONS:
                self.import_file(path)
                self._goto(PAGE_IMPORT)
                break
        event.acceptProposedAction()

    def closeEvent(self, event):
        running = [w for w in self._workers if w.isRunning()]
        if running:
            reply = QMessageBox.question(
                self, "Processing in progress",
                "CUTLY is still working. Cancel and close?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            for w in running:
                w.stop()
            for w in running:
                w.wait(3000)
        self._autosave()
        event.accept()


def run_app(argv=None) -> int:
    app = QApplication(argv or [])
    app.setApplicationName("CUTLY")
    app.setStyleSheet(QSS)
    window = MainWindow()
    window.show()
    return app.exec()
