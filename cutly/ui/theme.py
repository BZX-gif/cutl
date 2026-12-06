"""CUTLY dark theme: charcoal panels, white type, restrained cyan accent.

Kept lightweight — plain QSS, no effects/animations that would tax
low-end machines.
"""

ACCENT = "#22d3ee"
ACCENT_DARK = "#0e7490"
BG = "#121417"
PANEL = "#1b1e24"
PANEL_2 = "#22262f"
BORDER = "#2e333f"
TEXT = "#f2f4f8"
TEXT_DIM = "#9aa3b2"
DANGER = "#f87171"
SUCCESS = "#34d399"

QSS = f"""
* {{ font-family: "Segoe UI", "Inter", "Helvetica Neue", Arial, sans-serif; font-size: 13px; color: {TEXT}; }}
QMainWindow, QWidget#central {{ background: {BG}; }}
QWidget#sidebar {{ background: #171a1f; border-right: 1px solid {BORDER}; }}
QLabel#logo {{ font-size: 22px; font-weight: 800; letter-spacing: 2px; color: {TEXT}; }}
QLabel#logoSub {{ color: {TEXT_DIM}; font-size: 11px; }}
QPushButton#navBtn {{
    background: transparent; border: 1px solid transparent; border-radius: 8px;
    padding: 9px 12px; text-align: left; color: {TEXT_DIM}; font-weight: 600;
}}
QPushButton#navBtn:hover {{ background: {PANEL_2}; color: {TEXT}; }}
QPushButton#navBtn[active="true"] {{ background: {PANEL_2}; color: {ACCENT}; border: 1px solid {BORDER}; }}
QFrame#card {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 12px; }}
QLabel#cardTitle {{ font-size: 14px; font-weight: 700; }}
QLabel#dim {{ color: {TEXT_DIM}; }}
QLabel#h1 {{ font-size: 24px; font-weight: 800; }}
QLabel#h2 {{ font-size: 16px; font-weight: 700; }}
QPushButton {{
    background: {PANEL_2}; border: 1px solid {BORDER}; border-radius: 8px;
    padding: 8px 14px; font-weight: 600;
}}
QPushButton:hover {{ border-color: {ACCENT_DARK}; }}
QPushButton:disabled {{ color: #5b6373; }}
QPushButton#primary {{ background: {ACCENT_DARK}; border: 1px solid {ACCENT_DARK}; color: white; }}
QPushButton#primary:hover {{ background: #0891b2; }}
QPushButton#danger {{ color: {DANGER}; }}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QPlainTextEdit, QTextEdit {{
    background: #14171c; border: 1px solid {BORDER}; border-radius: 8px; padding: 6px 8px;
    selection-background-color: {ACCENT_DARK};
}}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{ background: {PANEL}; border: 1px solid {BORDER}; selection-background-color: {ACCENT_DARK}; }}
QTableWidget {{ background: #14171c; gridline-color: {BORDER}; border: 1px solid {BORDER}; border-radius: 8px; }}
QHeaderView::section {{ background: {PANEL_2}; color: {TEXT_DIM}; border: none; padding: 6px; font-weight: 700; }}
QTableWidget::item:selected {{ background: {ACCENT_DARK}; }}
QProgressBar {{ background: #14171c; border: 1px solid {BORDER}; border-radius: 8px; height: 18px; text-align: center; }}
QProgressBar::chunk {{ background: {ACCENT_DARK}; border-radius: 7px; }}
QSlider::groove:horizontal {{ height: 6px; background: {PANEL_2}; border-radius: 3px; }}
QSlider::handle:horizontal {{ background: {ACCENT}; width: 14px; height: 14px; border-radius: 7px; margin: -4px 0; }}
QCheckBox {{ spacing: 8px; }}
QRadioButton {{ spacing: 8px; }}
QGroupBox {{ border: 1px solid {BORDER}; border-radius: 10px; margin-top: 12px; padding-top: 12px; font-weight: 700; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 6px; color: {TEXT_DIM}; }}
QScrollArea {{ border: none; background: transparent; }}
QListWidget {{ background: #14171c; border: 1px solid {BORDER}; border-radius: 8px; }}
QListWidget::item:selected {{ background: {ACCENT_DARK}; }}
QStatusBar {{ background: #171a1f; color: {TEXT_DIM}; }}
QToolTip {{ background: {PANEL_2}; border: 1px solid {BORDER}; padding: 6px; }}
"""
