"""Dark theme (stylesheet + palette)."""
from __future__ import annotations

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

BG = "#1d2129"        # window / top bar
PANEL = "#252a33"     # sidebar cards
PANEL_2 = "#2c323d"   # nested lists, inputs
HOVER = "#343b47"
TEXT = "#e6e8eb"
MUTED = "#8b919c"
ACCENT = "#1e7bff"
ONLINE = "#2f8cff"
OFFLINE = "#6b717c"
DANGER = "#ff4d4f"
OK = "#35c46a"

QSS = f"""
* {{ font-size: 10pt; color: {TEXT}; }}
QMainWindow, QDialog, #central {{ background: {BG}; }}
QToolTip {{ background: {PANEL_2}; color: {TEXT}; border: 1px solid {HOVER}; padding: 4px; }}

#topBar {{ background: {BG}; border-bottom: 1px solid #12151a; }}
#brand {{ font-size: 15pt; font-weight: 700; color: {ACCENT}; }}
QPushButton#navTab {{
    background: transparent; border: none; border-bottom: 3px solid transparent;
    font-size: 14pt; color: {MUTED}; padding: 8px 18px;
}}
QPushButton#navTab:hover {{ color: {TEXT}; }}
QPushButton#navTab:checked {{ color: {TEXT}; border-bottom: 3px solid {ACCENT}; }}

#sidebar {{ background: {BG}; }}
#sidebarTitle {{ font-size: 14pt; font-weight: 600; }}
#deviceCard {{ background: {PANEL}; border-radius: 10px; }}
#deviceName {{ font-size: 11.5pt; font-weight: 600; }}
#deviceStatus {{ color: {TEXT}; font-size: 9pt; }}
#channelBox {{ background: {PANEL_2}; border-radius: 8px; }}
QPushButton#channelHeader {{ text-align: left; background: transparent; border: none; padding: 6px 8px; }}
#channelRow {{ border-radius: 6px; }}
#channelRow[selected="true"] {{ background: #263a5c; }}
#channelRow:hover {{ background: {HOVER}; }}
#channelName[online="false"] {{ color: {OFFLINE}; }}

QToolButton {{ background: transparent; border: none; border-radius: 6px; padding: 5px; }}
QToolButton:hover {{ background: {HOVER}; }}
QToolButton:checked {{ background: {ACCENT}; }}
QToolButton:disabled {{ background: transparent; }}

#bottomBar, #panel {{ background: {BG}; }}
#panel {{ border-left: 1px solid #12151a; }}
#panelTitle {{ font-size: 11pt; font-weight: 600; }}
#sectionLabel {{ color: {MUTED}; font-size: 9pt; text-transform: uppercase; }}

QPushButton {{
    background: {PANEL_2}; border: 1px solid {HOVER}; border-radius: 6px; padding: 6px 12px;
}}
QPushButton:hover {{ background: {HOVER}; }}
QPushButton:pressed {{ background: {ACCENT}; }}
QPushButton:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
QPushButton:disabled {{ color: {OFFLINE}; }}
QPushButton#primary {{ background: {ACCENT}; border-color: {ACCENT}; font-weight: 600; }}
QPushButton#primary:hover {{ background: #3a8cff; }}
QPushButton#danger {{ background: #4a2326; border-color: #6b2b30; }}
QPushButton#ptz {{ padding: 0; min-width: 40px; min-height: 40px; border-radius: 20px; }}

QLineEdit, QSpinBox, QComboBox, QDateEdit {{
    background: {PANEL_2}; border: 1px solid {HOVER}; border-radius: 6px; padding: 5px 8px;
    selection-background-color: {ACCENT};
}}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus {{ border-color: {ACCENT}; }}
QComboBox::drop-down {{ border: none; width: 20px; }}
QComboBox QAbstractItemView {{ background: {PANEL_2}; border: 1px solid {HOVER}; selection-background-color: {ACCENT}; }}

QCheckBox::indicator {{ width: 34px; height: 18px; border-radius: 9px; background: {HOVER}; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; }}

QSlider::groove:horizontal {{ height: 4px; background: {HOVER}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: white; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; }}

QScrollArea {{ border: none; background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 0; }}
QScrollBar::handle:vertical {{ background: {HOVER}; border-radius: 4px; min-height: 30px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar:horizontal {{ background: transparent; height: 8px; }}
QScrollBar::handle:horizontal {{ background: {HOVER}; border-radius: 4px; }}

QListWidget {{ background: {PANEL}; border: none; border-radius: 8px; padding: 4px; outline: none; }}
QListWidget::item {{ padding: 8px; border-radius: 6px; }}
QListWidget::item:hover {{ background: {HOVER}; }}
QListWidget::item:selected {{ background: #263a5c; }}

QCalendarWidget QWidget {{ alternate-background-color: {PANEL}; }}
QCalendarWidget QAbstractItemView {{ background: {PANEL}; selection-background-color: {ACCENT}; selection-color: white; outline: none; }}
QCalendarWidget QAbstractItemView:disabled {{ color: {OFFLINE}; }}
QCalendarWidget #qt_calendar_navigationbar {{ background: {PANEL}; }}
QCalendarWidget QToolButton {{ color: {TEXT}; font-weight: 600; }}
QCalendarWidget QMenu {{ background: {PANEL_2}; }}

QMenu {{ background: {PANEL_2}; border: 1px solid {HOVER}; padding: 4px; }}
QMenu::item {{ padding: 6px 20px; border-radius: 4px; }}
QMenu::item:selected {{ background: {ACCENT}; }}
QMenu::separator {{ height: 1px; background: {HOVER}; margin: 4px 8px; }}

QStatusBar {{ background: {BG}; color: {MUTED}; }}
QMessageBox {{ background: {BG}; }}
"""


def apply(app: QApplication) -> None:
    app.setStyle("Fusion")
    pal = QPalette()
    for role, color in [
        (QPalette.ColorRole.Window, BG),
        (QPalette.ColorRole.WindowText, TEXT),
        (QPalette.ColorRole.Base, PANEL_2),
        (QPalette.ColorRole.AlternateBase, PANEL),
        (QPalette.ColorRole.Text, TEXT),
        (QPalette.ColorRole.Button, PANEL_2),
        (QPalette.ColorRole.ButtonText, TEXT),
        (QPalette.ColorRole.Highlight, ACCENT),
        (QPalette.ColorRole.HighlightedText, "#ffffff"),
        (QPalette.ColorRole.PlaceholderText, MUTED),
        (QPalette.ColorRole.ToolTipBase, PANEL_2),
        (QPalette.ColorRole.ToolTipText, TEXT),
    ]:
        pal.setColor(role, QColor(color))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor(OFFLINE))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor(OFFLINE))
    app.setPalette(pal)
    app.setStyleSheet(QSS)
