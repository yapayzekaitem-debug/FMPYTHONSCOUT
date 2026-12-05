# language: Python 3.11+, file: logic/qt_ui/theme.py, target: Native Qt6 palettes, QSS stylesheets, and low-RAM SVG flag icon cache
from __future__ import annotations

from functools import lru_cache
from typing import Any

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer

THEMES: dict[str, dict[str, str]] = {
    "oled": {
        "label": "OLED Pitch Black (Default)",
        "bg": "#040608",
        "panel": "#0b0e14",
        "panel2": "#070a0f",
        "row_alt": "#090c11",
        "row_hover": "#131b26",
        "line": "#1f2937",
        "line_soft": "#141b24",
        "text": "#eef3fa",
        "text_strong": "#ffffff",
        "muted": "#96a4b8",
        "accent": "#60a5fa",
        "input_bg": "#030507",
        "btn_bg": "#111722",
        "btn_hover": "#1a2433",
        "th_bg": "#0d121a",
        "th_text": "#ced9e8",
        "active_row": "#152740",
        "good": "#3fb950",
        "warn": "#d29922",
        "bad": "#f85149",
        "money": "#79b68a",
    },
    "midnight": {
        "label": "Midnight Slate",
        "bg": "#0b0e13",
        "panel": "#151a22",
        "panel2": "#10141b",
        "row_alt": "#121720",
        "row_hover": "#1c2431",
        "line": "#27313f",
        "line_soft": "#1b222c",
        "text": "#e8edf4",
        "text_strong": "#ffffff",
        "muted": "#9aa6b8",
        "accent": "#58a6ff",
        "input_bg": "#0b0e13",
        "btn_bg": "#1c232e",
        "btn_hover": "#222b38",
        "th_bg": "#171d26",
        "th_text": "#c4cfde",
        "active_row": "#1d2c42",
        "good": "#3fb950",
        "warn": "#d29922",
        "bad": "#f85149",
        "money": "#79b68a",
    },
    "nordic": {
        "label": "Nordic Cool",
        "bg": "#1c212b",
        "panel": "#242b38",
        "panel2": "#202632",
        "row_alt": "#212734",
        "row_hover": "#2c3546",
        "line": "#384357",
        "line_soft": "#2d3647",
        "text": "#e9eef7",
        "text_strong": "#ffffff",
        "muted": "#a6b4c9",
        "accent": "#88c0d0",
        "input_bg": "#181d26",
        "btn_bg": "#2b3444",
        "btn_hover": "#344054",
        "th_bg": "#262e3d",
        "th_text": "#d8e2f0",
        "active_row": "#2a3f57",
        "good": "#3fb950",
        "warn": "#d29922",
        "bad": "#f85149",
        "money": "#79b68a",
    },
    "emerald": {
        "label": "Emerald Pitch",
        "bg": "#0a120f",
        "panel": "#111d18",
        "panel2": "#0d1713",
        "row_alt": "#0f1a15",
        "row_hover": "#182a22",
        "line": "#243c32",
        "line_soft": "#192c24",
        "text": "#e7f3ec",
        "text_strong": "#ffffff",
        "muted": "#93b0a2",
        "accent": "#34d399",
        "input_bg": "#08100d",
        "btn_bg": "#162820",
        "btn_hover": "#1f382d",
        "th_bg": "#13231c",
        "th_text": "#c3ddd0",
        "active_row": "#173629",
        "good": "#3fb950",
        "warn": "#d29922",
        "bad": "#f85149",
        "money": "#79b68a",
    },
    "daylight": {
        "label": "Daylight (Light Mode)",
        "bg": "#f4f6fa",
        "panel": "#ffffff",
        "panel2": "#eef2f7",
        "row_alt": "#f8fafc",
        "row_hover": "#e5eef9",
        "line": "#cbd5e1",
        "line_soft": "#e2e8f0",
        "text": "#182230",
        "text_strong": "#0b1220",
        "muted": "#526176",
        "accent": "#1d64d8",
        "input_bg": "#ffffff",
        "btn_bg": "#eef2f7",
        "btn_hover": "#e2e8f0",
        "th_bg": "#e9eff7",
        "th_text": "#1e293b",
        "active_row": "#dbeafe",
        "good": "#15803d",
        "warn": "#a16207",
        "bad": "#dc2626",
        "money": "#15803d",
    },
}

DENSITY_METRICS: dict[str, dict[str, int]] = {
    "compact": {"font_pt": 10, "row_h": 28, "ctrl_h": 28},
    "comfortable": {"font_pt": 11, "row_h": 34, "ctrl_h": 31},
    "large": {"font_pt": 12, "row_h": 40, "ctrl_h": 35},
}


def resolve_palette(ui_cfg: dict[str, Any] | None) -> dict[str, Any]:
    cfg = ui_cfg if isinstance(ui_cfg, dict) else {}
    tkey = str(cfg.get("theme") or "oled").strip().lower()
    if tkey not in THEMES:
        tkey = "oled"
    pal = dict(THEMES[tkey])
    pal["key"] = tkey
    accent = str(cfg.get("accent") or "").strip()
    if len(accent) == 7 and accent.startswith("#") and all(ch in "0123456789abcdefABCDEF" for ch in accent[1:]):
        pal["accent"] = accent
    dens = str(cfg.get("density") or "comfortable").strip().lower()
    if dens not in DENSITY_METRICS:
        dens = "comfortable"
    pal["density"] = dens
    pal["high_contrast"] = bool(cfg.get("high_contrast", False))
    pal.update(DENSITY_METRICS[dens])
    return pal


def build_qpalette(pal: dict[str, Any]) -> QPalette:
    """Build a QPalette synced with the active app theme so self.palette() never disagrees with QSS."""
    qp = QPalette()
    bg = QColor(pal["bg"])
    panel = QColor(pal["panel"])
    input_bg = QColor(pal["input_bg"])
    row_alt = QColor(pal["row_alt"])
    text = QColor(pal["text"])
    text_strong = QColor(pal["text_strong"])
    muted = QColor(pal["muted"])
    accent = QColor(pal["accent"])
    btn_bg = QColor(pal["btn_bg"])
    qp.setColor(QPalette.ColorRole.Window, bg)
    qp.setColor(QPalette.ColorRole.WindowText, text)
    qp.setColor(QPalette.ColorRole.Base, input_bg)
    qp.setColor(QPalette.ColorRole.AlternateBase, row_alt)
    qp.setColor(QPalette.ColorRole.ToolTipBase, panel)
    qp.setColor(QPalette.ColorRole.ToolTipText, text_strong)
    qp.setColor(QPalette.ColorRole.Text, text)
    qp.setColor(QPalette.ColorRole.Button, btn_bg)
    qp.setColor(QPalette.ColorRole.ButtonText, text_strong)
    qp.setColor(QPalette.ColorRole.BrightText, text_strong)
    qp.setColor(QPalette.ColorRole.Highlight, accent)
    qp.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    qp.setColor(QPalette.ColorRole.Link, accent)
    qp.setColor(QPalette.ColorRole.PlaceholderText, muted)
    return qp


def build_qss(pal: dict[str, Any], zoom_pct: int = 100) -> str:
    scale = max(0.75, min(1.8, zoom_pct / 100.0))
    font_px = max(12, round(pal["font_pt"] * 1.24 * scale))
    ctrl_h = max(26, round(pal["ctrl_h"] * scale))
    is_light = pal["key"] == "daylight"
    btn_active_bg = pal["accent"] if is_light else "#1c3b64"
    btn_primary_bg = pal["accent"] if is_light else "#1f4e8c"
    btn_primary_hover = pal["accent"] if is_light else "#275ea6"
    danger_border = "#dc2626" if is_light else "#5b2323"
    danger_fg = "#b91c1c" if is_light else "#ff938e"
    list_hover_bg = "#e2e8f0" if is_light else "#1b2330"
    list_sel_hover_bg = "#bfdbfe" if is_light else "#1c3454"
    input_hover_bg = "#f1f5f9" if is_light else "#121923"
    input_hover_border = "#94a3b8" if is_light else "#475569"
    row_hover_bg = "rgba(15, 23, 42, 0.06)" if is_light else "rgba(148, 163, 184, 0.12)"
    row_hover_border = "rgba(15, 23, 42, 0.16)" if is_light else "rgba(148, 163, 184, 0.26)"

    return f"""
QWidget {{
    background-color: {pal['bg']};
    color: {pal['text']};
    font-family: "Segoe UI", "Inter", -apple-system, sans-serif;
    font-size: {font_px}px;
}}
QMainWindow, QDialog {{
    background-color: {pal['bg']};
}}
QFrame#HeaderBar {{
    background-color: {pal['panel']};
    border-bottom: 1px solid {pal['line']};
}}
QFrame#ToolBar, QFrame#FilterBar {{
    background-color: {pal['panel2']};
    border-bottom: 1px solid {pal['line']};
}}
QFrame#Card {{
    background-color: {pal['panel2']};
    border: 1px solid {pal['line']};
    border-radius: 8px;
}}
QFrame#InfoBox {{
    background-color: rgba(96, 165, 250, 0.08);
    border: 1px solid rgba(96, 165, 250, 0.30);
    border-radius: 7px;
}}
QFrame#DrawerPanel {{
    background-color: {pal['panel']};
    border-left: 1px solid {pal['line']};
}}
QLabel {{
    background: transparent;
}}
QLabel#BrandTitle {{
    font-size: {font_px + 2}px;
    font-weight: 700;
    color: {pal['text_strong']};
}}
QLabel#CardTitle {{
    font-size: {font_px + 1}px;
    font-weight: 700;
    color: {pal['text_strong']};
}}
QLabel#MutedLabel {{
    color: {pal['muted']};
    font-size: {max(9, font_px - 1)}px;
}}
QLabel#Pill {{
    background-color: {pal['panel2']};
    border: 1px solid {pal['line']};
    border-radius: 10px;
    padding: 2px 9px;
    color: {pal['muted']};
    font-size: {max(9, font_px - 1)}px;
}}
QLabel#PillOk {{
    background-color: {pal['panel2']};
    border: 1px solid #264c2e;
    border-radius: 10px;
    padding: 2px 9px;
    color: {pal['good']};
    font-size: {max(9, font_px - 1)}px;
}}
QLabel#PillWarn {{
    background-color: rgba(210, 153, 34, 0.14);
    border: 1px solid rgba(210, 153, 34, 0.55);
    border-radius: 10px;
    padding: 2px 9px;
    color: {pal['warn']};
    font-weight: 600;
    font-size: {max(9, font_px - 1)}px;
}}
QLabel#StatusPill {{
    background-color: {pal['panel']};
    border: 1px solid {pal['line']};
    border-radius: 5px;
    padding: 2px 8px;
    color: {pal['text']};
    font-size: {max(9, font_px - 1)}px;
}}
QLabel#HintChip {{
    background-color: rgba(96, 165, 250, 0.08);
    border: 1px solid rgba(96, 165, 250, 0.25);
    border-radius: 5px;
    padding: 3px 8px;
    color: {pal['muted']};
    font-size: {max(10, font_px - 2)}px;
}}
QPushButton {{
    background-color: {pal['btn_bg']};
    color: {pal['text']};
    border: 1px solid {pal['line']};
    border-radius: 5px;
    padding: 3px 10px;
    min-height: {ctrl_h - 6}px;
    font-weight: 500;
}}
QPushButton:hover {{
    background-color: {pal['btn_hover']};
    border-color: {pal['accent']};
}}
QPushButton:disabled {{
    opacity: 0.45;
    color: {pal['muted']};
}}
QPushButton[variant="primary"] {{
    background-color: {btn_primary_bg};
    border-color: {pal['accent']};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton[variant="primary"]:hover {{
    background-color: {btn_primary_hover};
}}
QPushButton[variant="active"], QPushButton:checked {{
    background-color: {btn_active_bg};
    border-color: {pal['accent']};
    color: #ffffff;
    font-weight: 600;
}}
QPushButton[variant="danger"] {{
    border-color: {danger_border};
    color: {danger_fg};
}}
QPushButton[variant="danger"]:hover {{
    background-color: rgba(248, 81, 73, 0.16);
    border-color: {pal['bad']};
}}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background-color: {pal['input_bg']};
    color: {pal['text']};
    border: 1px solid {pal['line']};
    border-radius: 5px;
    padding: 2px 8px;
    min-height: {ctrl_h - 6}px;
    selection-background-color: {pal['accent']};
}}
QLineEdit:hover:!disabled, QComboBox:hover:!disabled, QSpinBox:hover:!disabled, QDoubleSpinBox:hover:!disabled {{
    background-color: {input_hover_bg};
    border-color: {input_hover_border};
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border-color: {pal['accent']};
}}
QListWidget {{
    background-color: {pal['panel']};
    color: {pal['text']};
    border: 1px solid {pal['line']};
    border-radius: 6px;
    padding: 2px;
    outline: 0;
}}
QListWidget::item {{
    padding: 4px 8px;
    border-radius: 4px;
}}
QListWidget::item:hover {{
    background-color: {list_hover_bg};
    color: {pal['text_strong']};
}}
QListWidget::item:selected {{
    background-color: {pal['active_row']};
    color: {pal['text_strong']};
}}
QListWidget::item:selected:hover {{
    background-color: {list_sel_hover_bg};
    color: {pal['text_strong']};
}}
QListWidget::indicator {{
    width: 15px;
    height: 15px;
    border-radius: 3px;
    border: 1px solid {pal['line']};
    background-color: {pal['input_bg']};
}}
QListWidget::indicator:checked {{
    background-color: {pal['accent']};
    border-color: {pal['accent']};
}}
QFrame#SettingRow {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
}}
QFrame#SettingRow:hover {{
    background-color: {row_hover_bg};
    border-color: {row_hover_border};
}}
QFrame#CurveCell {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
}}
QFrame#CurveCell:hover {{
    background-color: {row_hover_bg};
    border-color: {row_hover_border};
}}
QFrame#CurveCell QDoubleSpinBox {{
    padding: 4px 2px;
}}
QComboBox {{
    combobox-popup: 0;
}}
QComboBox::drop-down {{
    border: none;
    width: 18px;
}}
QComboBox QAbstractItemView {{
    background-color: {pal['panel']};
    color: {pal['text']};
    border: 1px solid {pal['line']};
    outline: 0;
    selection-background-color: {pal['active_row']};
    selection-color: {pal['text_strong']};
}}
QCheckBox {{
    spacing: 6px;
    background: transparent;
}}
QCheckBox::indicator {{
    width: 15px;
    height: 15px;
    border-radius: 3px;
    border: 1px solid {pal['line']};
    background-color: {pal['input_bg']};
}}
QCheckBox::indicator:checked {{
    background-color: {pal['accent']};
    border-color: {pal['accent']};
}}
QTabWidget::pane {{
    border: 1px solid {pal['line']};
    border-radius: 6px;
    background-color: {pal['panel']};
}}
QTabBar::tab {{
    background-color: {pal['bg']};
    color: {pal['muted']};
    border: 1px solid {pal['line']};
    border-radius: 6px;
    padding: 5px 11px;
    margin-right: 4px;
    font-weight: 500;
}}
QTabBar::tab:selected {{
    background-color: {btn_active_bg};
    border-color: {pal['accent']};
    color: #ffffff;
    font-weight: 600;
}}
QTabBar::tab:hover:!selected {{
    color: {pal['text_strong']};
}}
QTableView {{
    background-color: {pal['bg']};
    alternate-background-color: {pal['row_alt']};
    gridline-color: {pal['line_soft']};
    border: none;
    selection-background-color: {pal['active_row']};
    selection-color: {pal['text_strong']};
}}
QHeaderView::section {{
    background-color: {pal['th_bg']};
    color: {pal['th_text']};
    border: none;
    border-right: 1px solid {pal['line_soft']};
    border-bottom: 1px solid {pal['line']};
    padding: 5px 8px;
    font-weight: 700;
    font-size: {max(11, font_px - 1)}px;
}}
QFrame#InlineFilterStrip {{
    background-color: {pal['panel2']};
    border-bottom: 1px solid {pal['line']};
}}
QSplitter::handle {{
    background-color: {pal['line']};
}}
QSplitter::handle:hover {{
    background-color: {pal['accent']};
}}
QHeaderView::section:hover {{
    background-color: {pal['btn_hover']};
    color: {pal['text_strong']};
}}
QScrollArea {{
    border: none;
    background: transparent;
}}
QScrollBar:vertical {{
    background: {pal['bg']};
    width: 10px;
    margin: 0;
}}
QScrollBar::handle:vertical {{
    background: {pal['line']};
    min-height: 28px;
    border-radius: 5px;
}}
QScrollBar::handle:vertical:hover {{
    background: {pal['muted']};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0;
}}
QScrollBar:horizontal {{
    background: {pal['bg']};
    height: 10px;
    margin: 0;
}}
QScrollBar::handle:horizontal {{
    background: {pal['line']};
    min-width: 28px;
    border-radius: 5px;
}}
QScrollBar::handle:horizontal:hover {{
    background: {pal['muted']};
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0;
}}
QSlider::groove:horizontal {{
    height: 5px;
    background: {pal['bg']};
    border-radius: 3px;
    border: 1px solid {pal['line_soft']};
}}
QSlider::sub-page:horizontal {{
    background: {pal['accent']};
    border-radius: 3px;
}}
QSlider::handle:horizontal {{
    width: 13px;
    height: 13px;
    margin: -5px 0;
    border-radius: 7px;
    background: {pal['text_strong']};
    border: 2px solid {pal['accent']};
}}
QSlider::handle:horizontal:hover {{
    background: {pal['accent']};
    border: 2px solid {pal['text_strong']};
}}
QMenu {{
    background-color: {pal['panel']};
    color: {pal['text']};
    border: 1px solid {pal['line']};
    padding: 4px;
}}
QMenu::item {{
    padding: 5px 14px;
    border-radius: 4px;
}}
QMenu::item:selected {{
    background-color: {pal['active_row']};
    color: {pal['text_strong']};
}}
QToolTip {{
    background-color: {pal['panel']};
    color: {pal['text_strong']};
    border: 1px solid {pal['accent']};
    padding: 5px 8px;
    border-radius: 6px;
    font-size: {max(14, font_px + 1)}px;
}}
"""


def stat_color(val: Any, pal: dict[str, Any], invert: bool = False) -> QColor:
    is_light = pal["key"] == "daylight"
    try:
        v = float(val)
    except (TypeError, ValueError):
        return QColor(pal["muted"])
    if invert:
        if v <= 5:
            return QColor("#15803d" if is_light else "#2ed44d")
        if v <= 10:
            return QColor("#a16207" if is_light else "#eac127")
        if v <= 14:
            return QColor("#1f2937" if is_light else "#e2e8f0")
        return QColor(pal["bad"])
    if v >= 15:
        return QColor("#15803d" if is_light else "#2ed44d")
    if v >= 10:
        return QColor("#a16207" if is_light else "#eac127")
    if v >= 6:
        return QColor("#1f2937" if is_light else "#e2e8f0")
    return QColor("#64748b" if is_light else "#7f8896")


def parse_masked_stat_range(val: Any) -> tuple[int, int] | None:
    """Parse a masked or exported 1-20 attribute string like '12-15', '15–19', or '16' into (lo, hi)."""
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s or s in ("—", "-", "--", "–", "N/A"):
        return None
    norm = s.replace("–", "-").replace("—", "-")
    if "-" in norm:
        parts = [p.strip() for p in norm.split("-", 1)]
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            lo, hi = int(parts[0]), int(parts[1])
            if 1 <= lo <= 20 and 1 <= hi <= 20:
                return (min(lo, hi), max(lo, hi))
        return None
    if norm.isdigit():
        v = int(norm)
        if 1 <= v <= 20:
            return (v, v)
    return None


def masked_stat_color(val: Any, pal: dict[str, Any], invert: bool = False) -> tuple[QColor, bool, bool]:
    """Return (QColor, is_stat20, has_numeric_band) for a masked attribute string using FM-style band coloring."""
    parsed = parse_masked_stat_range(val)
    if parsed is None:
        return QColor(pal.get("muted", "#96a4b8")), False, False
    lo, hi = parsed
    if lo == hi and lo == 20 and not invert:
        is_light = pal.get("key") == "daylight"
        return QColor("#15803d" if is_light else "#2ed44d"), True, True
    mid = (lo + hi) / 2.0
    return stat_color(mid, pal, invert=invert), False, True


def ability_color(val: Any, pal: dict[str, Any]) -> QColor:
    """3-tier ability color for CA / PA / Proj CA:
    - >= 155: slightly darker rich readable green
    - 130..154: distinct light mint-green (replaces blue)
    - < 130: readable neutral grey (replaces full white)
    """
    is_light = pal.get("key") == "daylight"
    try:
        v = float(val)
    except (TypeError, ValueError):
        return QColor(pal.get("muted", "#96a4b8"))
    if v >= 155:
        return QColor("#166534" if is_light else "#1f9d55")
    if v >= 130:
        return QColor("#22a559" if is_light else "#86efac")
    return QColor("#64748b" if is_light else "#94a3b8")


def score_color(val: Any, pal: dict[str, Any]) -> QColor:
    try:
        v = float(val)
    except (TypeError, ValueError):
        return QColor(pal["muted"])
    if v >= 78:
        return QColor(pal["good"])
    if v < 62:
        return QColor(pal["muted"])
    return QColor(pal["text"])


@lru_cache(maxsize=256)
def flag_pixmap(code: str, width: int = 26, height: int = 19) -> QPixmap:
    """Render an SVG flag at 2x HiDPI resolution with crisp subtle border (~2 KB each)."""
    import ui as core_ui

    raw = core_ui._get_flag_svg_bytes(code.upper())
    dpr = 2
    pm = QPixmap(width * dpr, height * dpr)
    pm.setDevicePixelRatio(float(dpr))
    pm.fill(Qt.GlobalColor.transparent)
    if not raw:
        return pm
    renderer = QSvgRenderer(QByteArray(raw))
    if renderer.isValid():
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        renderer.render(painter, QRectF(0.5, 0.5, width - 1.0, height - 1.0))
        # Subtle crisp border so white/dark flags stand out clearly on OLED Pitch Black
        painter.setPen(QColor(255, 255, 255, 55))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(QRectF(0.5, 0.5, width - 1.0, height - 1.0))
        painter.end()
    return pm


def flag_strip_pixmap(keys: list[str] | tuple[str, ...], width: int = 26, height: int = 19) -> QPixmap:
    clean = [k for k in keys if k and k.upper() != "XX"][:3]
    if not clean:
        return QPixmap()
    if len(clean) == 1:
        return flag_pixmap(clean[0], width, height)
    gap = 4
    dpr = 2
    total_w = len(clean) * width + (len(clean) - 1) * gap
    pm = QPixmap(total_w * dpr, height * dpr)
    pm.setDevicePixelRatio(float(dpr))
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    for i, k in enumerate(clean):
        painter.drawPixmap(i * (width + gap), 0, flag_pixmap(k, width, height))
    painter.end()
    return pm
