"""Desktop entry point: create the QApplication and show the main window."""
from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from .main_window import MainWindow
from .theme import QSS


def run_app(argv=None) -> int:
    app = QApplication(sys.argv if argv is None else argv)
    app.setApplicationName("CUTLY")
    app.setOrganizationName("CUTLY")
    app.setStyleSheet(QSS)
    window = MainWindow()
    window.show()
    return app.exec()
