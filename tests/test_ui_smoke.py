"""UI smoke test: constructs the real MainWindow and drives
import -> analysis -> clip edit -> export through its workers.

Skipped automatically when PySide6 or its system libraries
(libGL/EGL/xkbcommon/dbus) are unavailable — e.g. minimal containers.
Run with QT_QPA_PLATFORM=offscreen for headless execution.
"""
from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from test_cutly import make_sample  # unittest discover (top-level)
except Exception:  # pragma: no cover
    from tests.test_cutly import make_sample  # pytest-style package import

try:
    from PySide6.QtWidgets import QApplication

    from cutly.ui.main_window import PAGE_EXPORT, MainWindow
    from cutly.paths import find_ffmpeg

    _QT_PROBE = QApplication([])
    _QT_OK = True
except Exception as exc:  # missing PySide6 or system Qt libraries
    _QT_OK = False
    _QT_ERROR = exc

FFMPEG = find_ffmpeg() if _QT_OK else None
requires_ui = unittest.skipUnless(_QT_OK and FFMPEG,
                                  f"Qt/FFmpeg unavailable here ({_QT_ERROR if not _QT_OK else 'no ffmpeg'})")


def pump_until(app, cond, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.05)
    return False


@requires_ui
class UiSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import tempfile

        cls._tmp = tempfile.TemporaryDirectory()
        cls.samples = make_sample(FFMPEG, Path(cls._tmp.name) / "samples")
        cls.app = QApplication.instance() or QApplication([])
        cls.window = MainWindow()
        cls.window.show()
        assert pump_until(cls.app, lambda: cls.window.hw is not None, timeout=30)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_window_has_six_pages_and_profile(self):
        w = self.window
        self.assertEqual(w.stack.count(), 6)
        self.assertIn(w.profile.id, (1, 2, 3, 4))

    def test_import_analysis_and_export_flow(self):
        w = self.window
        app = self.app
        w.import_file(self.samples["with_audio"])
        self.assertTrue(pump_until(app, lambda: w.project is not None and w.project.media is not None),
                        "import timed out")
        w._start_analysis()
        self.assertTrue(pump_until(app, lambda: bool(w.project.clips)), "analysis timed out")
        self.assertGreaterEqual(w.clip_table.rowCount(), 1)
        # remove + restore must work (selection preserved across rebuilds)
        w.clip_table.selectRow(0)
        w._remove_selected_clip()
        self.assertFalse(w.project.clips[0].enabled)
        w._restore_selected_clip()
        self.assertTrue(w.project.clips[0].enabled)
        # export through the UI worker and require verified completion
        w._goto(PAGE_EXPORT)
        w._refresh_export_page()
        out = str(Path(self._tmp.name) / "ui_out.mp4")
        w.exp_path_edit.setText(out)
        w._start_export()
        self.assertTrue(
            pump_until(app, lambda: "Export complete (verified)" in w.export_status.text(), timeout=120),
            f"export timed out; status={w.export_status.text()!r} error={w.export_error.text()!r}")
        self.assertTrue(Path(out).is_file() and Path(out).stat().st_size > 0)


if __name__ == "__main__":
    unittest.main()
