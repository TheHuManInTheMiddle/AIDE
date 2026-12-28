"""
ui/theme.py

Delad visuell identitet för AIDE, medvetet stilmatchad mot syskonverktyget
G.A.M.E. B.R.I.D.G.E. (samma familj av lokala, fristående desktopverktyg).

Plattformsoberoende typsnittsval för Windows och Linux.
"""

from __future__ import annotations

import sys

COLOR_BG_MAIN = "#0F172A"
COLOR_BG_PANEL = "#1E293B"
COLOR_BG_PANEL_ALT = "#111827"

COLOR_GREEN = "#10B981"
COLOR_GREEN_DARK = "#059669"
COLOR_BLUE = "#3B82F6"
COLOR_BLUE_DARK = "#2563EB"
COLOR_RED = "#EF4444"
COLOR_RED_DARK = "#DC2626"
COLOR_GRAY = "#4B5563"
COLOR_GRAY_DARK = "#374151"
COLOR_GRAY_MUTED = "#9CA3AF"
COLOR_TEXT_MUTED = "#94A3B8"
COLOR_TEXT_PRIMARY = "#E2E8F0"
COLOR_WARNING = "#F59E0B"

_UI_FAMILY = "Arial" if sys.platform == "win32" else "DejaVu Sans"
_MONO_FAMILY = "Consolas" if sys.platform == "win32" else "DejaVu Sans Mono"

FONT_UI = (_UI_FAMILY, 12)
FONT_UI_BOLD = (_UI_FAMILY, 12, "bold")
FONT_TITLE = (_UI_FAMILY, 13, "bold")
FONT_SECTION = (_UI_FAMILY, 11, "bold")
FONT_MONO = (_MONO_FAMILY, 12)

APP_TITLE = "A.I.D.E. — Archive · Identify · Determine · Export"
APP_VERSION = "1.1.0"


def status_lamp_color(state: str) -> str:
    """
    Samma statuslampe-princip som GameBridges model_monitor_core:
    grå = inaktiv, gul = pågår, grön = klart, röd = fel.
    """
    return {
        "idle": COLOR_GRAY_MUTED,
        "busy": COLOR_WARNING,
        "ok": COLOR_GREEN,
        "error": COLOR_RED,
    }.get(state, COLOR_GRAY_MUTED)
