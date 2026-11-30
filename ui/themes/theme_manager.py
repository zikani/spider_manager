"""Apply dark / light QSS + frameless window chrome."""

from config import settings as app_settings
from ui.themes.dark_theme import DARK_QSS
from ui.themes.light_theme import LIGHT_QSS

FRAME_DARK = """
QMainWindow { background: transparent; }
#appContainer { background: #0d1117; border-radius: 10px; border: 1px solid #30363d; }
#titleBar { background: #161b22; border-bottom: 1px solid #262c36;
  border-top-left-radius: 10px; border-top-right-radius: 10px; }
#titleBarTitle { color: #c9d1d9; font-size: 12px; font-weight: 600; letter-spacing: 0.3px; }
"""

FRAME_LIGHT = """
QMainWindow { background: transparent; }
#appContainer { background: #ffffff; border-radius: 10px; border: 1px solid #d0d7de; }
#titleBar { background: #f6f8fa; border-bottom: 1px solid #d8dee4;
  border-top-left-radius: 10px; border-top-right-radius: 10px; }
#titleBarTitle { color: #1f2328; font-size: 12px; font-weight: 600; letter-spacing: 0.3px; }
"""


def is_dark_theme() -> bool:
    return app_settings.get_ui_theme() != "light"


def current_stylesheet() -> str:
    if not is_dark_theme():
        return LIGHT_QSS + FRAME_LIGHT
    return DARK_QSS + FRAME_DARK


def apply_theme_to_window(window) -> None:
    window.setStyleSheet(current_stylesheet())
