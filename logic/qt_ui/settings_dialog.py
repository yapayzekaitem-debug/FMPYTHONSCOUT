# language: Python 3.11+, file: logic/qt_ui/settings_dialog.py, target: Native Qt6 6-tab Settings & Formulas dialog with live status pill, synced sliders, interactive QPainter 1-20 & Dev Age curves, full Privacy & Masking, Theme & Facepack, and exported_weighings bar
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from PySide6.QtCore import QCoreApplication, QEvent, QLocale, QModelIndex, QObject, QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from dev import _EMPIRICAL_AGE_WEIGHTS, _LEGACY_BASELINE_AGE_REF
from dwrs import (
    CANONICAL_POSITION_GROUPS,
    normalize_custom_curves,
    normalize_custom_role_mods,
    normalize_custom_weights,
)
from qt_ui.columns import PRIVACY_HIDDEN_ATTR_META, SHORT_LABEL, format_tooltip_html
from qt_ui.theme import THEMES

_ROLE_BASE_TEXT = int(Qt.ItemDataRole.UserRole) + 10
_ROLE_CHANGE_BADGE = int(Qt.ItemDataRole.UserRole) + 11


class _WeightTargetDelegate(QStyledItemDelegate):
    """Paints position/role dropdown rows with a crisp gold change badge next to modified entries."""

    def __init__(self, palette: dict[str, Any], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._palette = palette
        self._is_light = palette.get("key") == "daylight"

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        fm = option.fontMetrics
        return QSize(super().sizeHint(option, index).width(), max(26, fm.height() + 9))

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        painter.save()
        rect = option.rect
        target_id = index.data(Qt.ItemDataRole.UserRole)
        base_text = str(index.data(_ROLE_BASE_TEXT) or index.data(Qt.ItemDataRole.DisplayRole) or "")
        badge_text = str(index.data(_ROLE_CHANGE_BADGE) or "")
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        is_hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        # Row background
        if target_id is None:
            painter.fillRect(rect, QColor(self._palette.get("panel2", "#070a0f")))
        elif is_selected or is_hovered:
            painter.fillRect(rect, QColor(self._palette.get("active_row", "#152740")))
        elif badge_text:
            tint = QColor(217, 119, 6, 18) if self._is_light else QColor(245, 184, 61, 20)
            painter.fillRect(rect, tint)
        else:
            painter.fillRect(rect, QColor(self._palette.get("panel", "#0b0e14")))

        inner = rect.adjusted(8, 2, -8, -2)

        # Disabled stratum section header (e.g. ── CB (Centre-Back) ──)
        if target_id is None:
            f = QFont(option.font)
            f.setBold(True)
            painter.setFont(f)
            painter.setPen(QColor(self._palette.get("muted", "#96a4b8")))
            painter.drawText(inner, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), base_text)
            painter.restore()
            return

        # Base name font & color
        f_name = QFont(option.font)
        if badge_text:
            f_name.setBold(True)
        painter.setFont(f_name)
        fm_name = QFontMetrics(f_name)
        name_color = QColor(
            self._palette.get("text_strong", "#ffffff")
            if (is_selected or badge_text)
            else self._palette.get("text", "#eef3fa")
        )

        if not badge_text:
            painter.setPen(name_color)
            elided = fm_name.elidedText(base_text, Qt.TextElideMode.ElideRight, max(20, inner.width()))
            painter.drawText(inner, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), elided)
            painter.restore()
            return

        # Changed role/group: draw name + warm gold dot & change summary pill right next to it
        raw_name_w = fm_name.horizontalAdvance(base_text)
        max_name_w = max(120, int(inner.width() * 0.56))
        name_w = min(raw_name_w, max_name_w)
        name_rect = QRectF(inner.left(), inner.top(), name_w, inner.height())
        painter.setPen(name_color)
        painter.drawText(
            name_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            fm_name.elidedText(base_text, Qt.TextElideMode.ElideRight, int(name_w)),
        )

        # Gold change pill right next to the name
        pill_x = inner.left() + name_w + 10
        avail_w = inner.right() - pill_x
        if avail_w >= 26:
            f_badge = QFont(option.font)
            if f_badge.pixelSize() > 0:
                f_badge.setPixelSize(max(10, f_badge.pixelSize() - 1))
            elif f_badge.pointSizeF() > 0:
                f_badge.setPointSizeF(max(8.0, f_badge.pointSizeF() - 0.8))
            f_badge.setBold(True)
            fm_b = QFontMetrics(f_badge)

            dot_space = 13  # 6px dot + padding
            pad_h = 8
            elided_b = fm_b.elidedText(badge_text, Qt.TextElideMode.ElideRight, max(10, int(avail_w - dot_space - pad_h * 2)))
            pill_w = min(avail_w, dot_space + fm_b.horizontalAdvance(elided_b) + pad_h * 2)
            pill_h = min(inner.height(), fm_b.height() + 5)
            pill_y = inner.top() + (inner.height() - pill_h) / 2.0
            pill_rect = QRectF(pill_x, pill_y, pill_w, pill_h)

            gold_dot = QColor("#d97706" if self._is_light else "#f5b83d")
            gold_fg = QColor("#92400e" if self._is_light else "#fcd34d")
            gold_bg = QColor(217, 119, 6, 30) if self._is_light else QColor(245, 184, 61, 34)
            gold_border = QColor(180, 83, 9, 130) if self._is_light else QColor(245, 184, 61, 145)

            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setBrush(gold_bg)
            painter.setPen(QPen(gold_border, 1.0))
            painter.drawRoundedRect(pill_rect, pill_h / 2.0, pill_h / 2.0)

            # Small gold dot indicator
            dot_r = 3.0
            dot_cx = pill_rect.left() + pad_h + dot_r
            dot_cy = pill_rect.center().y()
            painter.setBrush(gold_dot)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QPointF(dot_cx, dot_cy), dot_r, dot_r)

            # Gold change summary text
            painter.setFont(f_badge)
            painter.setPen(gold_fg)
            txt_rect = QRectF(dot_cx + dot_r + 5, pill_rect.top(), pill_rect.right() - (dot_cx + dot_r + 5) - pad_h + 2, pill_rect.height())
            painter.drawText(txt_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), elided_b)

        painter.restore()

RATING_MODE_NAMES = {
    "strict": "FM27 Positional",
    "empirical": "FM27 Role-Adjusted",
    "legacy": "FM26 Classic",
}
RATING_MODE_INFO = {
    "strict": (
        "FM27 Positional (Default): Evaluates players using 10 position-level attribute weight profiles "
        "(GK, CB, FB/WB, DM, CM, WM, WM/W, CM/AM, AM/W, ST) with empirical 1–20 attribute curves."
    ),
    "empirical": (
        "FM27 Role-Adjusted: Starts from the 10 FM27 positional profiles and applies subtle per-role "
        "tilts for each of the 79 individual In-Possession & Out-of-Possession roles."
    ),
    "legacy": (
        "FM26 Classic: Uses the classic global attribute curve blended with each role's Key & Preferable "
        "attributes using Role Share and Key/Preferable multipliers."
    ),
}
DEV_MODE_INFO = {
    "empirical": (
        "FM27 Empirical (Default): Calibrated growth rate with a sharp post-23 cliff, GK age offset, "
        "attitude blend (Professionalism / Ambition / Determination / Work Rate), and annual CA scale."
    ),
    "legacy": (
        "Classic Age-Table: Direct age multiplier table (Ages 15–28 + 29+) blended with attitude, "
        "natural fitness bonus, and injury proneness penalty."
    ),
}
DEFAULT_EMPIRICAL_AGE_MAP = {str(a): float(w) for a, w in _EMPIRICAL_AGE_WEIGHTS if a <= 28}


class _NoWheelFilter(QObject):
    """Block mouse-wheel changes on sliders, spinboxes, and combos so scrolling Settings tabs never alters values."""

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Wheel:
            event.ignore()
            return True
        return False


class BipolarWeightRow(QFrame):
    """Synced slider + double spinbox + inline reset button for Position Weights (0..max) or Role Tilts (-2..+2)."""

    valueChanged = Signal(str, float)
    resetClicked = Signal(str)

    def __init__(
        self,
        attr: str,
        value: float,
        default_val: float,
        *,
        bipolar: bool,
        max_val: float,
        palette: dict[str, Any],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.attr = attr
        self.default_val = default_val
        self.bipolar = bipolar
        self._palette = palette
        self._blocking = False
        self._scale = 100  # integer slider steps per 1.0 unit

        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 3, 6, 3)
        lay.setSpacing(8)

        self.name_lbl = QLabel(attr, self)
        self.name_lbl.setMinimumWidth(148)
        self.name_lbl.setMaximumWidth(180)
        lay.addWidget(self.name_lbl)

        self.slider = QSlider(Qt.Orientation.Horizontal, self)
        if bipolar:
            self.slider.setRange(-200, 200)
        else:
            self.slider.setRange(0, max(100, int(round(max_val * self._scale))))
        self.slider.setMinimumWidth(140)
        self.slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        lay.addWidget(self.slider, 1)

        self.spin = QDoubleSpinBox(self)
        self.spin.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.spin.setLocale(QLocale.c())
        self.spin.setDecimals(2 if bipolar else 1)
        self.spin.setSingleStep(0.05 if bipolar else 1.0)
        self.spin.setRange(-2.0, 2.0) if bipolar else self.spin.setRange(0.0, 500.0)
        self.spin.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
        self.spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.spin.setFixedWidth(86)
        lay.addWidget(self.spin)

        self._no_wheel = _NoWheelFilter(self)
        self.slider.installEventFilter(self._no_wheel)
        self.spin.installEventFilter(self._no_wheel)

        def_str = f"{default_val:+.2f}" if bipolar else f"{default_val:.1f}"
        self.def_lbl = QLabel(f"def {def_str}", self)
        self.def_lbl.setObjectName("MutedLabel")
        self.def_lbl.setFixedWidth(92)
        lay.addWidget(self.def_lbl)

        self.btn_rst = QPushButton("↺", self)
        self.btn_rst.setToolTip(f"Reset {attr} to default ({def_str})")
        self.btn_rst.setFixedSize(26, 22)
        self.btn_rst.clicked.connect(lambda: self.resetClicked.emit(self.attr))
        lay.addWidget(self.btn_rst)

        self.set_value(value)
        self.slider.valueChanged.connect(self._from_slider)
        self.spin.valueChanged.connect(self._from_spin)

    def _update_visuals(self, val: float) -> None:
        modified = abs(val - self.default_val) > 1e-4
        self.btn_rst.setVisible(modified)
        pal = self._palette
        if self.bipolar:
            if val > 0.005:
                accent = pal.get("good", "#3fb950")
            elif val < -0.005:
                accent = pal.get("bad", "#f85149")
            else:
                accent = pal.get("muted", "#96a4b8")
            self.slider.setStyleSheet(
                f"QSlider::sub-page:horizontal {{ background: {accent}; border-radius: 3px; }}"
                f"QSlider::handle:horizontal {{ width: 13px; height: 13px; margin: -5px 0; border-radius: 7px; background: #fff; border: 2px solid {accent}; }}"
            )
        border = pal.get("warn", "#d29922") if modified else "transparent"
        self.setStyleSheet(f"BipolarWeightRow {{ border: 1px solid {border}; border-radius: 5px; background: transparent; }}")

    def set_value(self, val: float) -> None:
        self._blocking = True
        try:
            self.spin.setValue(val)
            iv = int(round(val * self._scale))
            if not self.bipolar and iv > self.slider.maximum():
                self.slider.setMaximum(iv)
            self.slider.setValue(max(self.slider.minimum(), min(self.slider.maximum(), iv)))
            self._update_visuals(val)
        finally:
            self._blocking = False

    def _from_slider(self, iv: int) -> None:
        if self._blocking:
            return
        val = round(iv / self._scale, 2 if self.bipolar else 1)
        self._blocking = True
        try:
            self.spin.setValue(val)
            self._update_visuals(val)
        finally:
            self._blocking = False
        self.valueChanged.emit(self.attr, val)

    def _from_spin(self, val: float) -> None:
        if self._blocking:
            return
        self._blocking = True
        try:
            iv = int(round(val * self._scale))
            if not self.bipolar and iv > self.slider.maximum():
                self.slider.setMaximum(iv)
            self.slider.setValue(max(self.slider.minimum(), min(self.slider.maximum(), iv)))
            self._update_visuals(val)
        finally:
            self._blocking = False
        self.valueChanged.emit(self.attr, float(val))


class CurveCanvasWidget(QWidget):
    """Interactive click-and-drag 20-point attribute response curve editor (values 1..20 -> [0.0..1.0])."""

    curveChanged = Signal(list)

    def __init__(self, palette: dict[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(150)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._palette = palette
        self._defaults: list[float] = [i / 19.0 for i in range(20)]
        self._points: list[float] = list(self._defaults)
        self._dragging_idx: int = -1

    def set_curves(self, points: list[float], defaults: list[float]) -> None:
        self._defaults = [float(x) for x in defaults[:20]] if len(defaults) == 20 else [i / 19.0 for i in range(20)]
        self._points = [float(x) for x in points[:20]] if len(points) == 20 else list(self._defaults)
        self.update()

    def _plot_rect(self) -> QRectF:
        return QRectF(42, 16, max(80, self.width() - 60), max(80, self.height() - 44))

    def _pt_to_screen(self, idx: int, val: float, rect: QRectF) -> QPointF:
        x = rect.left() + (idx / 19.0) * rect.width()
        y = rect.bottom() - max(0.0, min(1.0, val)) * rect.height()
        return QPointF(x, y)

    def _update_from_mouse(self, pos: QPointF) -> None:
        rect = self._plot_rect()
        if rect.width() <= 0 or rect.height() <= 0:
            return
        idx = int(round(((pos.x() - rect.left()) / rect.width()) * 19.0))
        idx = max(0, min(19, idx))
        val = max(0.0, min(1.0, (rect.bottom() - pos.y()) / rect.height()))
        self._points[idx] = round(val, 4)
        self.update()
        self.curveChanged.emit(list(self._points))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging_idx = 1
            self._update_from_mouse(event.position())
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._dragging_idx >= 0 and (event.buttons() & Qt.MouseButton.LeftButton):
            self._update_from_mouse(event.position())
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._dragging_idx = -1
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pal = self._palette
        rect = self._plot_rect()

        # Background frame
        p.fillRect(self.rect(), QColor(pal.get("bg", "#040608")))
        p.setPen(QPen(QColor(pal.get("line", "#1f2937")), 1))
        p.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 6, 6)

        # Gridlines
        grid_pen = QPen(QColor(pal.get("line_soft", "#141b24")), 1, Qt.PenStyle.DashLine)
        label_pen = QPen(QColor(pal.get("muted", "#96a4b8")))
        f_small = QFont(self.font())
        f_small.setPixelSize(10)
        p.setFont(f_small)

        for gy in (0.0, 0.25, 0.5, 0.75, 1.0):
            y = rect.bottom() - gy * rect.height()
            p.setPen(grid_pen)
            p.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
            p.setPen(label_pen)
            p.drawText(QRectF(4, y - 8, 34, 16), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"{gy:.2f}")

        for attr_v in (1, 5, 10, 15, 20):
            x = rect.left() + ((attr_v - 1) / 19.0) * rect.width()
            p.setPen(grid_pen)
            p.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
            p.setPen(label_pen)
            p.drawText(QRectF(x - 14, rect.bottom() + 4, 28, 16), Qt.AlignmentFlag.AlignCenter, str(attr_v))

        # Default dashed curve
        def_path = QPainterPath()
        for i, v in enumerate(self._defaults):
            pt = self._pt_to_screen(i, v, rect)
            def_path.moveTo(pt) if i == 0 else def_path.lineTo(pt)
        p.setPen(QPen(QColor(pal.get("muted", "#96a4b8")), 1.5, Qt.PenStyle.DashLine))
        p.drawPath(def_path)

        # Active curve + area fill
        accent = QColor(pal.get("accent", "#60a5fa"))
        cur_path = QPainterPath()
        fill_path = QPainterPath()
        for i, v in enumerate(self._points):
            pt = self._pt_to_screen(i, v, rect)
            if i == 0:
                cur_path.moveTo(pt)
                fill_path.moveTo(QPointF(pt.x(), rect.bottom()))
                fill_path.lineTo(pt)
            else:
                cur_path.lineTo(pt)
                fill_path.lineTo(pt)
        fill_path.lineTo(QPointF(rect.right(), rect.bottom()))
        fill_path.closeSubpath()

        fill_col = QColor(accent)
        fill_col.setAlpha(38)
        p.fillPath(fill_path, fill_col)
        p.setPen(QPen(accent, 2.2))
        p.drawPath(cur_path)

        # Control dots
        p.setBrush(QColor("#ffffff"))
        p.setPen(QPen(accent, 1.8))
        for i, v in enumerate(self._points):
            pt = self._pt_to_screen(i, v, rect)
            p.drawEllipse(pt, 4.0, 4.0)
        p.end()


class DevAgeCanvasWidget(QWidget):
    """Live Outfield vs Goalkeeper development age curve chart."""

    def __init__(self, palette: dict[str, Any], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(185)
        self._palette = palette
        self._ages: list[int] = list(range(15, 30))
        self._outfield: list[float] = [1.0] * 15
        self._gk: list[float] = [1.0] * 15

    def set_series(self, outfield: list[float], gk: list[float]) -> None:
        self._outfield = list(outfield)
        self._gk = list(gk)
        self.update()

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pal = self._palette
        rect = QRectF(42, 18, max(80, self.width() - 60), max(80, self.height() - 44))
        p.fillRect(self.rect(), QColor(pal.get("bg", "#040608")))
        p.setPen(QPen(QColor(pal.get("line", "#1f2937")), 1))
        p.drawRoundedRect(self.rect().adjusted(0, 0, -1, -1), 6, 6)

        grid_pen = QPen(QColor(pal.get("line_soft", "#141b24")), 1, Qt.PenStyle.DashLine)
        lbl_pen = QPen(QColor(pal.get("muted", "#96a4b8")))
        f_small = QFont(self.font())
        f_small.setPixelSize(10)
        p.setFont(f_small)

        for gy in (0.0, 0.25, 0.5, 0.75, 1.0):
            y = rect.bottom() - gy * rect.height()
            p.setPen(grid_pen)
            p.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
            p.setPen(lbl_pen)
            p.drawText(QRectF(4, y - 8, 34, 16), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"{int(gy * 100)}%")

        n = len(self._ages)
        for i, age in enumerate(self._ages):
            x = rect.left() + (i / max(1, n - 1)) * rect.width()
            if age % 2 == 1 or age == 29:
                p.setPen(lbl_pen)
                p.drawText(QRectF(x - 14, rect.bottom() + 4, 28, 16), Qt.AlignmentFlag.AlignCenter, "29+" if age == 29 else str(age))

        def _draw_line(vals: list[float], color: QColor, dashed: bool = False) -> None:
            path = QPainterPath()
            for i, v in enumerate(vals):
                x = rect.left() + (i / max(1, len(vals) - 1)) * rect.width()
                y = rect.bottom() - max(0.0, min(1.0, v)) * rect.height()
                path.moveTo(x, y) if i == 0 else path.lineTo(x, y)
            pen = QPen(color, 2.2, Qt.PenStyle.DashLine if dashed else Qt.PenStyle.SolidLine)
            p.setPen(pen)
            p.drawPath(path)

        _draw_line(self._outfield, QColor(pal.get("accent", "#60a5fa")), False)
        _draw_line(self._gk, QColor(pal.get("good", "#3fb950")), True)

        # Legend
        p.setPen(QColor(pal.get("accent", "#60a5fa")))
        p.drawText(QRectF(rect.right() - 190, 4, 90, 14), Qt.AlignmentFlag.AlignRight, "— Outfield")
        p.setPen(QColor(pal.get("good", "#3fb950")))
        p.drawText(QRectF(rect.right() - 95, 4, 95, 14), Qt.AlignmentFlag.AlignRight, "-- GK (shifted)")
        p.end()


class SettingsDialog(QDialog):
    """Full 6-tab Settings & Formulas dialog matching 100% of backend capabilities."""

    settingsApplied = Signal(dict)
    weighingsChanged = Signal()

    def __init__(
        self,
        state: Any,
        status_payload: dict[str, Any],
        palette: dict[str, Any],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings & Formulas")
        screen = parent.screen() if parent is not None else None
        if screen is not None:
            av = screen.availableGeometry()
            self.resize(min(1120, av.width() - 40), min(700, av.height() - 48))
        else:
            self.resize(1080, 680)
        self.setMinimumSize(860, 560)
        self.state = state
        self.status = copy.deepcopy(status_payload)
        self.palette = palette

        cfg = self.status.get("config", {})
        self.dwrs_cfg = copy.deepcopy(cfg.get("dwrs", {}))
        self.dev_cfg = copy.deepcopy(cfg.get("development", {}))
        self.priv_cfg = copy.deepcopy(cfg.get("privacy", {}))
        self.ui_cfg = copy.deepcopy(cfg.get("ui", {}))
        self.facepack_dir = str(cfg.get("facepack_dir") or "")

        self.pos_meta = self.status.get("position_weights", {})
        self.curve_meta = self.status.get("attribute_curves", {})
        self.role_meta = self.status.get("role_mods", {})

        self.custom_weights: dict[str, dict[str, float]] = copy.deepcopy(self.dwrs_cfg.get("custom_weights") or {})
        self.custom_curves: dict[str, dict[str, list[float]]] = copy.deepcopy(self.dwrs_cfg.get("custom_curves") or {})
        self.custom_role_mods: dict[str, dict[str, float]] = copy.deepcopy(self.dwrs_cfg.get("custom_role_mods") or {})

        self._cur_curve_pool = "outfield"
        self._cur_curve_attr = ""
        self._curve_spins: list[QDoubleSpinBox] = []
        self._age_spins: dict[str, QDoubleSpinBox] = {}
        self._priv_hidden_checks: dict[str, QCheckBox] = {}
        self._weighing_presets: list[dict[str, Any]] = list(self.status.get("weighings", {}).get("presets", []))

        self._no_wheel_filter = _NoWheelFilter(self)
        self._build_ui()
        self._install_no_wheel_on_inputs()
        self._load_all_controls()
        self._update_status_pill()

    def _install_no_wheel_on_inputs(self) -> None:
        for cls in (QSlider, QSpinBox, QDoubleSpinBox, QComboBox):
            for w in self.findChildren(cls):
                w.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
                w.installEventFilter(self._no_wheel_filter)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # Top header with live status pill
        hdr = QHBoxLayout()
        title = QLabel("Settings & Formulas", self)
        title.setObjectName("BrandTitle")
        self.status_pill = QLabel("", self)
        self.status_pill.setObjectName("PillOk")
        hdr.addWidget(title)
        hdr.addSpacing(10)
        hdr.addWidget(self.status_pill)
        hdr.addStretch(1)
        root.addLayout(hdr)

        # 6-Tab widget (escaped && for Qt tab mnemonics, concise titles so all 6 fit with zero scroll arrows)
        self.tabs = QTabWidget(self)
        self.tabs.addTab(self._build_tab_formulas(), "Formulas")
        self.tabs.addTab(self._build_tab_weights(), "Weights && Roles")
        self.tabs.addTab(self._build_tab_curves(), "Curves (1–20)")
        self.tabs.addTab(self._build_tab_dev_age(), "Dev Age")
        self.tabs.addTab(self._build_tab_privacy(), "Privacy && Masking")
        self.tabs.addTab(self._build_tab_theme(), "Theme && Display")
        root.addWidget(self.tabs, 1)

        # Footer: exported_weighings bar + actions
        wbar = QFrame(self)
        wbar.setObjectName("Card")
        wl = QHBoxLayout(wbar)
        wl.setContentsMargins(10, 6, 10, 6)
        wl.setSpacing(6)
        wl.addWidget(QLabel("Weighing Presets:", wbar))
        self.cb_weighing = QComboBox(wbar)
        self.cb_weighing.setMinimumWidth(190)
        wl.addWidget(self.cb_weighing, 1)
        self.btn_w_export = QPushButton("Export…", wbar)
        self.btn_w_import = QPushButton("Import && Apply", wbar)
        self.btn_w_file = QPushButton("From File…", wbar)
        self.btn_w_del = QPushButton("Delete", wbar)
        self.btn_w_del.setProperty("variant", "danger")
        self.btn_w_folder = QPushButton("Open Folder", wbar)
        for b in (self.btn_w_export, self.btn_w_import, self.btn_w_file, self.btn_w_del, self.btn_w_folder):
            wl.addWidget(b)
        self.btn_w_export.clicked.connect(self._export_weighing)
        self.btn_w_import.clicked.connect(self._import_weighing_selected)
        self.btn_w_file.clicked.connect(self._import_weighing_file)
        self.btn_w_del.clicked.connect(self._delete_weighing)
        self.btn_w_folder.clicked.connect(self._open_weighings_folder)
        root.addWidget(wbar)

        # Bottom action buttons
        foot = QHBoxLayout()
        self.btn_verify = QPushButton("Verify Math", self)
        self.btn_reset = QPushButton("Reset Defaults", self)
        self.btn_reset.setProperty("variant", "danger")
        self.btn_cancel = QPushButton("Cancel", self)
        self.btn_save = QPushButton("Save && Apply", self)
        self.btn_save.setProperty("variant", "primary")
        self.btn_verify.clicked.connect(self._run_verify_math)
        self.btn_reset.clicked.connect(self._reset_formula_defaults)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_save.clicked.connect(self._save_and_apply)
        foot.addWidget(self.btn_verify)
        foot.addWidget(self.btn_reset)
        foot.addStretch(1)
        foot.addWidget(self.btn_cancel)
        foot.addWidget(self.btn_save)
        root.addLayout(foot)

    # ── Tab 1: Formulas ──────────────────────────────────────────────
    def _build_tab_formulas(self) -> QWidget:
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(12)

        # DWRS card
        c1 = QFrame(w)
        c1.setObjectName("Card")
        l1 = QVBoxLayout(c1)
        l1.setSpacing(8)
        t1 = QLabel("Player Rating Model (DWRS)", c1)
        t1.setObjectName("CardTitle")
        l1.addWidget(t1)

        g1 = QGridLayout()
        g1.setHorizontalSpacing(12)
        g1.setVerticalSpacing(6)
        self.cb_rating_mode = QComboBox(c1)
        self.cb_rating_mode.addItem("FM27 Positional (Default)", "strict")
        self.cb_rating_mode.addItem("FM27 Role-Adjusted (79 roles)", "empirical")
        self.cb_rating_mode.addItem("FM26 Classic (Role Share + Key/Pref)", "legacy")
        self.cb_rating_mode.currentIndexChanged.connect(self._on_rating_mode_changed)

        self.lbl_rating_info = QLabel("", c1)
        self.lbl_rating_info.setObjectName("MutedLabel")
        self.lbl_rating_info.setWordWrap(True)

        self.sp_min_pos = QSpinBox(c1)
        self.sp_min_pos.setRange(1, 20)
        self.sp_min_pos.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.sp_min_pos.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.chk_hidden_hg = QCheckBox("Include Hidden Match Attributes (Consistency, Important Matches, Pressure, Professionalism)", c1)
        self.chk_hidden_hg.toggled.connect(self._update_status_pill)

        # Legacy-only knobs container
        self.legacy_box = QWidget(c1)
        lg = QGridLayout(self.legacy_box)
        lg.setContentsMargins(0, 4, 0, 0)
        self.sp_role_share = QDoubleSpinBox(self.legacy_box)
        self.sp_role_share.setRange(0.0, 0.95)
        self.sp_role_share.setSingleStep(0.05)
        self.sp_gk_role_share = QDoubleSpinBox(self.legacy_box)
        self.sp_gk_role_share.setRange(0.0, 0.95)
        self.sp_gk_role_share.setSingleStep(0.05)
        self.sp_key_factor = QDoubleSpinBox(self.legacy_box)
        self.sp_key_factor.setRange(1.0, 4.0)
        self.sp_key_factor.setSingleStep(0.1)
        self.sp_pref_factor = QDoubleSpinBox(self.legacy_box)
        self.sp_pref_factor.setRange(1.0, 4.0)
        self.sp_pref_factor.setSingleStep(0.1)
        for sp in (self.sp_role_share, self.sp_gk_role_share, self.sp_key_factor, self.sp_pref_factor):
            sp.setLocale(QLocale.c())
            sp.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
            sp.setAlignment(Qt.AlignmentFlag.AlignCenter)
            sp.valueChanged.connect(self._update_status_pill)
        lg.addWidget(QLabel("Outfield Role Share:"), 0, 0)
        lg.addWidget(self.sp_role_share, 0, 1)
        lg.addWidget(QLabel("GK Role Share:"), 0, 2)
        lg.addWidget(self.sp_gk_role_share, 0, 3)
        lg.addWidget(QLabel("Key Attribute Multiplier:"), 1, 0)
        lg.addWidget(self.sp_key_factor, 1, 1)
        lg.addWidget(QLabel("Preferable Multiplier:"), 1, 2)
        lg.addWidget(self.sp_pref_factor, 1, 3)

        g1.addWidget(QLabel("Rating Model:"), 0, 0)
        g1.addWidget(self.cb_rating_mode, 0, 1)
        g1.addWidget(QLabel("Natural Position Min (1–20):"), 0, 2)
        g1.addWidget(self.sp_min_pos, 0, 3)
        l1.addLayout(g1)
        l1.addWidget(self.lbl_rating_info)
        l1.addWidget(self.chk_hidden_hg)
        l1.addWidget(self.legacy_box)
        lay.addWidget(c1)

        # Development card
        c2 = QFrame(w)
        c2.setObjectName("Card")
        l2 = QVBoxLayout(c2)
        l2.setSpacing(8)
        t2 = QLabel("Development Probability & Projected CA", c2)
        t2.setObjectName("CardTitle")
        l2.addWidget(t2)

        g2 = QGridLayout()
        g2.setHorizontalSpacing(12)
        g2.setVerticalSpacing(6)
        self.cb_dev_mode = QComboBox(c2)
        self.cb_dev_mode.addItem("FM27 Empirical (Default)", "empirical")
        self.cb_dev_mode.addItem("Classic Age-Table", "legacy")
        self.cb_dev_mode.currentIndexChanged.connect(self._on_dev_mode_changed)

        self.lbl_dev_info = QLabel("", c2)
        self.lbl_dev_info.setObjectName("MutedLabel")
        self.lbl_dev_info.setWordWrap(True)

        self.chk_gap_aware = QCheckBox("Use Gap-Aware Mode for primary Dev%", c2)
        self.sp_prof_w = QDoubleSpinBox(c2)
        self.sp_amb_w = QDoubleSpinBox(c2)
        self.sp_det_w = QDoubleSpinBox(c2)
        self.sp_wor_w = QDoubleSpinBox(c2)
        self.sp_gk_shift = QDoubleSpinBox(c2)
        self.sp_ca_scale = QDoubleSpinBox(c2)
        self.sp_nat_bonus = QDoubleSpinBox(c2)
        self.sp_inj_pen = QDoubleSpinBox(c2)

        for sp in (self.sp_prof_w, self.sp_amb_w, self.sp_det_w, self.sp_wor_w):
            sp.setRange(0.0, 2.0)
            sp.setSingleStep(0.05)
        self.sp_gk_shift.setRange(0.0, 6.0)
        self.sp_gk_shift.setSingleStep(0.5)
        self.sp_ca_scale.setRange(5.0, 40.0)
        self.sp_ca_scale.setSingleStep(1.0)
        self.sp_nat_bonus.setRange(0.0, 0.5)
        self.sp_nat_bonus.setSingleStep(0.01)
        self.sp_inj_pen.setRange(0.0, 0.5)
        self.sp_inj_pen.setSingleStep(0.01)

        for sp in (self.sp_prof_w, self.sp_amb_w, self.sp_det_w, self.sp_wor_w, self.sp_gk_shift, self.sp_ca_scale, self.sp_nat_bonus, self.sp_inj_pen):
            sp.setLocale(QLocale.c())
            sp.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
            sp.setAlignment(Qt.AlignmentFlag.AlignCenter)
            sp.valueChanged.connect(self._on_dev_knob_changed)

        g2.addWidget(QLabel("Development Model:"), 0, 0)
        g2.addWidget(self.cb_dev_mode, 0, 1)
        g2.addWidget(self.chk_gap_aware, 0, 2, 1, 2)
        g2.addWidget(QLabel("Professionalism Weight:"), 1, 0)
        g2.addWidget(self.sp_prof_w, 1, 1)
        g2.addWidget(QLabel("Ambition Weight:"), 1, 2)
        g2.addWidget(self.sp_amb_w, 1, 3)
        g2.addWidget(QLabel("Determination Weight:"), 2, 0)
        g2.addWidget(self.sp_det_w, 2, 1)
        g2.addWidget(QLabel("Work Rate Weight:"), 2, 2)
        g2.addWidget(self.sp_wor_w, 2, 3)
        g2.addWidget(QLabel("GK Age Shift (years):"), 3, 0)
        g2.addWidget(self.sp_gk_shift, 3, 1)
        g2.addWidget(QLabel("Annual CA Scale:"), 3, 2)
        g2.addWidget(self.sp_ca_scale, 3, 3)
        g2.addWidget(QLabel("Natural Fitness Bonus:"), 4, 0)
        g2.addWidget(self.sp_nat_bonus, 4, 1)
        g2.addWidget(QLabel("Injury Proneness Penalty:"), 4, 2)
        g2.addWidget(self.sp_inj_pen, 4, 3)

        l2.addLayout(g2)
        l2.addWidget(self.lbl_dev_info)
        lay.addWidget(c2)
        lay.addStretch(1)
        scroll.setWidget(w)
        return scroll

    # ── Tab 2: Position & Role Weights ───────────────────────────────
    def _build_tab_weights(self) -> QWidget:
        w = QWidget(self)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        row1 = QHBoxLayout()
        row1.setSpacing(6)
        self.btn_mode_pos = QPushButton("10 Position Groups", w)
        self.btn_mode_role = QPushButton("79 Individual Roles (Tilts)", w)
        self.btn_mode_pos.setCheckable(True)
        self.btn_mode_role.setCheckable(True)
        self.btn_mode_pos.setChecked(True)
        self.btn_mode_pos.clicked.connect(lambda: self._switch_weight_mode("pos"))
        self.btn_mode_role.clicked.connect(lambda: self._switch_weight_mode("role"))

        self.cb_weight_target = QComboBox(w)
        self.cb_weight_target.setMinimumWidth(260)
        self.cb_weight_target.setMaxVisibleItems(16)
        self.cb_weight_target.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._weight_target_delegate = _WeightTargetDelegate(self.palette, self.cb_weight_target)
        self.cb_weight_target.setItemDelegate(self._weight_target_delegate)
        self.cb_weight_target.currentIndexChanged.connect(self._render_weight_rows)

        self.btn_rst_group = QPushButton("Reset Selected", w)
        self.btn_rst_group.clicked.connect(self._reset_current_weight_target)

        row1.addWidget(self.btn_mode_pos)
        row1.addWidget(self.btn_mode_role)
        row1.addWidget(self.cb_weight_target, 1)
        row1.addWidget(self.btn_rst_group)
        lay.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(10)
        self.le_weight_filter = QLineEdit(w)
        self.le_weight_filter.setPlaceholderText("Filter attributes…")
        self.le_weight_filter.setMinimumWidth(200)
        self.le_weight_filter.setMaximumWidth(280)
        self.le_weight_filter.textChanged.connect(self._render_weight_rows)

        self.chk_show_zero = QCheckBox("Show 0-weighted (all attributes)", w)
        self.chk_show_zero.setChecked(True)
        self.chk_show_zero.toggled.connect(self._render_weight_rows)

        self.lbl_weight_hint = QLabel("", w)
        self.lbl_weight_hint.setObjectName("MutedLabel")
        self.lbl_weight_hint.setWordWrap(True)

        row2.addWidget(self.le_weight_filter)
        row2.addWidget(self.chk_show_zero)
        row2.addWidget(self.lbl_weight_hint, 1)
        lay.addLayout(row2)

        self.weight_scroll = QScrollArea(w)
        self.weight_scroll.setWidgetResizable(True)
        self.weight_container = QWidget()
        self.weight_rows_lay = QVBoxLayout(self.weight_container)
        self.weight_rows_lay.setContentsMargins(4, 4, 4, 4)
        self.weight_rows_lay.setSpacing(4)
        self.weight_scroll.setWidget(self.weight_container)
        lay.addWidget(self.weight_scroll, 1)

        self._weight_mode = "pos"
        return w

    def _switch_weight_mode(self, mode: str) -> None:
        self._weight_mode = mode
        self.btn_mode_pos.setChecked(mode == "pos")
        self.btn_mode_role.setChecked(mode == "role")
        self._populate_weight_targets()
        self._render_weight_rows()

    @staticmethod
    def _fmt_num_compact(val: float) -> str:
        s = f"{val:.1f}"
        return s[:-2] if s.endswith(".0") else s

    def _format_target_changes(
        self,
        overrides: dict[str, float],
        defaults: dict[str, Any],
        *,
        is_role: bool,
    ) -> tuple[str, str]:
        """Return (inline_badge, full_tooltip_body) describing exact attribute changes from default."""
        if not overrides:
            return "", ""
        entries: list[tuple[float, str, float, float]] = []
        for attr, cur_v in overrides.items():
            dv = float(defaults.get(attr, 0.0))
            cv = float(cur_v)
            entries.append((abs(cv - dv), str(attr), dv, cv))
        entries.sort(key=lambda t: (-t[0], t[1].lower()))

        short_parts: list[str] = []
        tip_lines: list[str] = []
        use_short = len(entries) > 1
        for idx, (_delta, attr, dv, cv) in enumerate(entries):
            lbl = SHORT_LABEL.get(attr, attr) if use_short else attr
            if is_role:
                if abs(dv) < 1e-4:
                    ch_short = f"{lbl} {cv:+.2f}"
                    ch_full = f"• {attr}: 0.00 → {cv:+.2f}"
                else:
                    ch_short = f"{lbl} {dv:+.2f}→{cv:+.2f}"
                    ch_full = f"• {attr}: {dv:+.2f} → {cv:+.2f}"
            else:
                d_s = self._fmt_num_compact(dv)
                c_s = self._fmt_num_compact(cv)
                diff = cv - dv
                ch_short = f"{lbl} {d_s}→{c_s}"
                ch_full = f"• {attr}: {d_s} → {c_s} ({diff:+.1f})"
            tip_lines.append(ch_full)
            if idx < 2:
                short_parts.append(ch_short)

        badge = ", ".join(short_parts)
        extra = len(entries) - len(short_parts)
        if extra > 0:
            badge += f" (+{extra})"
        return badge, "\n".join(tip_lines)

    def _apply_weight_target_item_style(self, idx: int, base_label: str, target_id: str) -> None:
        if self._weight_mode == "pos":
            grp = next((g for g in self.pos_meta.get("groups", []) if g["id"] == target_id), None)
            defaults = grp.get("defaults", {}) if grp else {}
            ov = self.custom_weights.get(target_id, {})
            badge, tip_body = self._format_target_changes(ov, defaults, is_role=False)
        else:
            rspec = next((r for r in self.role_meta.get("roles", []) if r["id"] == target_id), None)
            defaults = rspec.get("defaults", {}) if rspec else {}
            ov = self.custom_role_mods.get(target_id, {})
            badge, tip_body = self._format_target_changes(ov, defaults, is_role=True)

        display_text = f"{base_label}  ● {badge}" if badge else base_label
        self.cb_weight_target.setItemText(idx, display_text)
        mdl = self.cb_weight_target.model()
        item = mdl.item(idx) if hasattr(mdl, "item") else None
        if item is not None:
            item.setData(base_label, _ROLE_BASE_TEXT)
            item.setData(badge, _ROLE_CHANGE_BADGE)
            if badge:
                tip_html = format_tooltip_html(
                    f"{base_label.strip()} — {len(ov)} Modified",
                    tip_body,
                    title_color="#fbbf24" if self.palette.get("key") != "daylight" else "#b45309",
                )
                item.setToolTip(tip_html)
            else:
                item.setToolTip("")

    def _refresh_weight_target_item(self, target_id: str) -> None:
        mdl = self.cb_weight_target.model()
        for i in range(self.cb_weight_target.count()):
            if self.cb_weight_target.itemData(i) == target_id:
                item = mdl.item(i) if hasattr(mdl, "item") else None
                base_label = str(item.data(_ROLE_BASE_TEXT) or "") if item is not None else ""
                if not base_label:
                    base_label = self.cb_weight_target.itemText(i).split("  ● ")[0]
                self._apply_weight_target_item_style(i, base_label, target_id)
                break

    def _populate_weight_targets(self) -> None:
        self.cb_weight_target.blockSignals(True)
        self.cb_weight_target.clear()
        if self._weight_mode == "pos":
            self.lbl_weight_hint.setText("Adjust attribute importance for each of the 10 position groups (0 = ignored).")
            for grp in self.pos_meta.get("groups", []):
                gid = grp["id"]
                base_label = f"{gid} — {grp['label']}"
                self.cb_weight_target.addItem(base_label, gid)
                self._apply_weight_target_item_style(self.cb_weight_target.count() - 1, base_label, gid)
        else:
            self.lbl_weight_hint.setText("Fine-tune per-role tilts (-2.00 to +2.00) grouped by pitch position (GK → ST). Active in FM27 Role-Adjusted mode.")
            pos_label_map = {gid: lbl for gid, lbl, _, _ in CANONICAL_POSITION_GROUPS}
            last_stratum = None
            for r in self.role_meta.get("roles", []):
                st = r.get("stratum", "")
                if st != last_stratum:
                    last_stratum = st
                    hdr_txt = f"── {st} ({pos_label_map.get(st, st)}) ──"
                    self.cb_weight_target.addItem(hdr_txt, None)
                    idx = self.cb_weight_target.count() - 1
                    item = self.cb_weight_target.model().item(idx)
                    if item is not None:
                        item.setEnabled(False)
                        item.setData(hdr_txt, _ROLE_BASE_TEXT)
                rid = r["id"]
                phase = "OOP" if r.get("phase") == "oop" else "IP"
                base_label = f"  {rid} · {r['name']} ({phase})"
                self.cb_weight_target.addItem(base_label, rid)
                self._apply_weight_target_item_style(self.cb_weight_target.count() - 1, base_label, rid)
            # Select first real role
            for i in range(self.cb_weight_target.count()):
                if self.cb_weight_target.itemData(i):
                    self.cb_weight_target.setCurrentIndex(i)
                    break
        self.cb_weight_target.blockSignals(False)

    def _render_weight_rows(self) -> None:
        while self.weight_rows_lay.count():
            item = self.weight_rows_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.weight_scroll.verticalScrollBar().setValue(0)

        target = self.cb_weight_target.currentData()
        if not target:
            return
        q = self.le_weight_filter.text().strip().lower()
        show_zero = self.chk_show_zero.isChecked()

        if self._weight_mode == "pos":
            grp = next((g for g in self.pos_meta.get("groups", []) if g["id"] == target), None)
            if grp is None:
                return
            attrs = self.pos_meta.get("gk_attrs", []) if grp.get("is_gk") else self.pos_meta.get("outfield_attrs", [])
            defaults = grp.get("defaults", {})
            overrides = self.custom_weights.get(target, {})
            max_w = max([float(v) for v in defaults.values()] + [float(v) for v in overrides.values()] + [30.0])
            slider_max = max(40.0, round(max_w * 1.5, 0))
            ordered = sorted(
                attrs,
                key=lambda a: (-(overrides.get(a, defaults.get(a, 0.0))), a.lower()),
            )
            for attr in ordered:
                if q and q not in attr.lower():
                    continue
                dval = float(defaults.get(attr, 0.0))
                cur = float(overrides[attr]) if attr in overrides else dval
                if not show_zero and cur <= 0.0 and dval <= 0.0 and attr not in overrides:
                    continue
                row = BipolarWeightRow(attr, cur, dval, bipolar=False, max_val=slider_max, palette=self.palette, parent=self.weight_container)
                row.valueChanged.connect(lambda a, v, gid=target, dv=dval: self._set_pos_weight(gid, a, v, dv))
                row.resetClicked.connect(lambda a, gid=target: self._reset_pos_attr(gid, a))
                self.weight_rows_lay.addWidget(row)
        else:
            rspec = next((r for r in self.role_meta.get("roles", []) if r["id"] == target), None)
            if rspec is None:
                return
            attrs = self.role_meta.get("gk_attrs", []) if rspec.get("is_gk") else self.role_meta.get("outfield_attrs", [])
            defaults = rspec.get("defaults", {})
            overrides = self.custom_role_mods.get(target, {})
            ordered = sorted(
                attrs,
                key=lambda a: (-abs(overrides.get(a, defaults.get(a, 0.0))), a.lower()),
            )
            for attr in ordered:
                if q and q not in attr.lower():
                    continue
                dval = float(defaults.get(attr, 0.0))
                cur = float(overrides[attr]) if attr in overrides else dval
                if not show_zero and abs(cur) < 1e-4 and abs(dval) < 1e-4 and attr not in overrides:
                    continue
                row = BipolarWeightRow(attr, cur, dval, bipolar=True, max_val=2.0, palette=self.palette, parent=self.weight_container)
                row.valueChanged.connect(lambda a, v, rid=target, dv=dval: self._set_role_mod(rid, a, v, dv))
                row.resetClicked.connect(lambda a, rid=target: self._reset_role_attr(rid, a))
                self.weight_rows_lay.addWidget(row)

        self.weight_rows_lay.addStretch(1)

    def _set_pos_weight(self, gid: str, attr: str, val: float, dval: float) -> None:
        bucket = self.custom_weights.setdefault(gid, {})
        if abs(val - dval) < 1e-4:
            bucket.pop(attr, None)
            if not bucket:
                self.custom_weights.pop(gid, None)
        else:
            bucket[attr] = round(val, 4)
        self._refresh_weight_target_item(gid)
        self._update_status_pill()

    def _reset_pos_attr(self, gid: str, attr: str) -> None:
        if gid in self.custom_weights:
            self.custom_weights[gid].pop(attr, None)
            if not self.custom_weights[gid]:
                self.custom_weights.pop(gid, None)
        self._refresh_weight_target_item(gid)
        self._render_weight_rows()
        self._update_status_pill()

    def _set_role_mod(self, rid: str, attr: str, val: float, dval: float) -> None:
        bucket = self.custom_role_mods.setdefault(rid, {})
        if abs(val - dval) < 1e-4:
            bucket.pop(attr, None)
            if not bucket:
                self.custom_role_mods.pop(rid, None)
        else:
            bucket[attr] = round(val, 4)
        self._refresh_weight_target_item(rid)
        self._update_status_pill()

    def _reset_role_attr(self, rid: str, attr: str) -> None:
        if rid in self.custom_role_mods:
            self.custom_role_mods[rid].pop(attr, None)
            if not self.custom_role_mods[rid]:
                self.custom_role_mods.pop(rid, None)
        self._refresh_weight_target_item(rid)
        self._render_weight_rows()
        self._update_status_pill()

    def _reset_current_weight_target(self) -> None:
        target = self.cb_weight_target.currentData()
        if not target:
            return
        if self._weight_mode == "pos":
            self.custom_weights.pop(target, None)
        else:
            self.custom_role_mods.pop(target, None)
        self._populate_weight_targets()
        for i in range(self.cb_weight_target.count()):
            if self.cb_weight_target.itemData(i) == target:
                self.cb_weight_target.setCurrentIndex(i)
                break
        self._render_weight_rows()
        self._update_status_pill()

    # ── Tab 3: Attribute Curves 1-20 ─────────────────────────────────
    def _build_tab_curves(self) -> QWidget:
        w = QWidget(self)
        lay = QHBoxLayout(w)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(10)

        # Left attribute picker
        left = QVBoxLayout()
        pool_row = QHBoxLayout()
        self.btn_pool_out = QPushButton("Outfield", w)
        self.btn_pool_gk = QPushButton("Goalkeeper", w)
        self.btn_pool_out.setCheckable(True)
        self.btn_pool_gk.setCheckable(True)
        self.btn_pool_out.setChecked(True)
        self.btn_pool_out.clicked.connect(lambda: self._switch_curve_pool("outfield"))
        self.btn_pool_gk.clicked.connect(lambda: self._switch_curve_pool("gk"))
        pool_row.addWidget(self.btn_pool_out)
        pool_row.addWidget(self.btn_pool_gk)
        left.addLayout(pool_row)

        self.le_curve_search = QLineEdit(w)
        self.le_curve_search.setPlaceholderText("Search attribute…")
        self.le_curve_search.textChanged.connect(self._populate_curve_list)
        left.addWidget(self.le_curve_search)

        self.curve_list = QListWidget(w)
        self.curve_list.setMaximumWidth(210)
        self.curve_list.currentItemChanged.connect(self._on_curve_attr_selected)
        left.addWidget(self.curve_list, 1)
        lay.addLayout(left)

        # Right interactive editor
        right = QVBoxLayout()
        right.setSpacing(8)
        hdr = QHBoxLayout()
        self.lbl_curve_title = QLabel("Select an attribute", w)
        self.lbl_curve_title.setObjectName("CardTitle")
        self.btn_curve_reset = QPushButton("Reset Curve", w)
        self.btn_curve_reset.clicked.connect(self._reset_selected_curve)
        hdr.addWidget(self.lbl_curve_title, 1)
        hdr.addWidget(self.btn_curve_reset)
        right.addLayout(hdr)

        self.curve_canvas = CurveCanvasWidget(self.palette, w)
        self.curve_canvas.curveChanged.connect(self._on_canvas_curve_dragged)
        right.addWidget(self.curve_canvas, 1)

        # Presets + Power slider
        prow = QHBoxLayout()
        prow.setSpacing(5)
        for lbl, preset in (
            ("Linear", "linear"),
            ("Elite Steep", "steep"),
            ("Diminishing", "diminish"),
            ("S-Curve", "scurve"),
            ("Threshold 12+", "thresh"),
            ("Flat", "flat"),
        ):
            b = QPushButton(lbl, w)
            b.clicked.connect(lambda _c=False, p=preset: self._apply_curve_preset(p))
            prow.addWidget(b)
        prow.addStretch(1)
        right.addLayout(prow)

        pow_row = QHBoxLayout()
        pow_row.addWidget(QLabel("Power Shape:", w))
        self.sl_power = QSlider(Qt.Orientation.Horizontal, w)
        self.sl_power.setRange(30, 300)
        self.sl_power.setValue(100)
        self.lbl_power = QLabel("1.00", w)
        self.sl_power.valueChanged.connect(self._on_power_slider)
        pow_row.addWidget(self.sl_power, 1)
        pow_row.addWidget(self.lbl_power)
        right.addLayout(pow_row)

        # 20 numeric inputs (2 rows x 10)
        grid = QGridLayout()
        grid.setHorizontalSpacing(4)
        grid.setVerticalSpacing(4)
        self._curve_spins.clear()
        for i in range(20):
            r_i, c_i = divmod(i, 10)
            cell = QVBoxLayout()
            cell.setSpacing(1)
            lb = QLabel(str(i + 1), w)
            lb.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lb.setObjectName("MutedLabel")
            sp = QDoubleSpinBox(w)
            sp.setLocale(QLocale.c())
            sp.setRange(0.0, 1.0)
            sp.setDecimals(2)
            sp.setSingleStep(0.05)
            sp.setAlignment(Qt.AlignmentFlag.AlignCenter)
            sp.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
            sp.valueChanged.connect(lambda _v, idx=i: self._on_curve_spin_changed(idx))
            cell.addWidget(lb)
            cell.addWidget(sp)
            holder = QWidget(w)
            holder.setLayout(cell)
            grid.addWidget(holder, r_i, c_i)
            self._curve_spins.append(sp)
        right.addLayout(grid)
        lay.addLayout(right, 1)
        return w

    def _switch_curve_pool(self, pool: str) -> None:
        self._cur_curve_pool = pool
        self.btn_pool_out.setChecked(pool == "outfield")
        self.btn_pool_gk.setChecked(pool == "gk")
        self._populate_curve_list()

    def _populate_curve_list(self) -> None:
        q = self.le_curve_search.text().strip().lower()
        pmeta = self.curve_meta.get(self._cur_curve_pool, {})
        attrs = pmeta.get("attrs", [])
        ov = self.custom_curves.get(self._cur_curve_pool, {})
        self.curve_list.blockSignals(True)
        self.curve_list.clear()
        for attr in attrs:
            if q and q not in attr.lower():
                continue
            item = QListWidgetItem(f"{attr} ★" if attr in ov else attr)
            item.setData(Qt.ItemDataRole.UserRole, attr)
            self.curve_list.addItem(item)
        self.curve_list.blockSignals(False)
        if self.curve_list.count() > 0:
            self.curve_list.setCurrentRow(0)
            self._on_curve_attr_selected(self.curve_list.currentItem(), None)

    def _get_curve_pair(self, pool: str, attr: str) -> tuple[list[float], list[float]]:
        pmeta = self.curve_meta.get(pool, {})
        defs = list(pmeta.get("defaults", {}).get(attr, [i / 19.0 for i in range(20)]))
        cur = list(self.custom_curves.get(pool, {}).get(attr, defs))
        return cur, defs

    def _on_curve_attr_selected(self, current: QListWidgetItem | None, _prev: QListWidgetItem | None) -> None:
        if current is None:
            return
        attr = str(current.data(Qt.ItemDataRole.UserRole) or "")
        if not attr:
            return
        self._cur_curve_attr = attr
        self.lbl_curve_title.setText(f"{attr} ({'Goalkeeper' if self._cur_curve_pool == 'gk' else 'Outfield'}) — Drag points to edit")
        cur, defs = self._get_curve_pair(self._cur_curve_pool, attr)
        self.curve_canvas.set_curves(cur, defs)
        self._sync_curve_spins(cur)

    def _sync_curve_spins(self, pts: list[float]) -> None:
        for i, sp in enumerate(self._curve_spins):
            sp.blockSignals(True)
            sp.setValue(float(pts[i]) if i < len(pts) else 0.0)
            sp.blockSignals(False)

    def _store_curve(self, pts: list[float]) -> None:
        if not self._cur_curve_attr:
            return
        _, defs = self._get_curve_pair(self._cur_curve_pool, self._cur_curve_attr)
        same = all(abs(a - b) < 1e-4 for a, b in zip(pts, defs))
        bucket = self.custom_curves.setdefault(self._cur_curve_pool, {})
        if same:
            bucket.pop(self._cur_curve_attr, None)
            if not bucket:
                self.custom_curves.pop(self._cur_curve_pool, None)
        else:
            bucket[self._cur_curve_attr] = [round(float(x), 6) for x in pts]
        self._update_status_pill()

    def _on_canvas_curve_dragged(self, pts: list[float]) -> None:
        self._sync_curve_spins(pts)
        self._store_curve(pts)

    def _on_curve_spin_changed(self, idx: int) -> None:
        if not self._cur_curve_attr:
            return
        cur, defs = self._get_curve_pair(self._cur_curve_pool, self._cur_curve_attr)
        cur[idx] = round(float(self._curve_spins[idx].value()), 6)
        self.curve_canvas.set_curves(cur, defs)
        self._store_curve(cur)

    def _apply_curve_preset(self, preset: str) -> None:
        if not self._cur_curve_attr:
            return
        pts: list[float] = []
        for i in range(20):
            t = i / 19.0
            if preset == "linear":
                v = t
            elif preset == "steep":
                v = t ** 2.2
            elif preset == "diminish":
                v = t ** 0.55
            elif preset == "scurve":
                import math
                v = 1.0 / (1.0 + math.exp(-10.0 * (t - 0.52)))
                v = (v - 1.0 / (1.0 + math.exp(5.2))) / (1.0 / (1.0 + math.exp(-4.8)) - 1.0 / (1.0 + math.exp(5.2)))
            elif preset == "thresh":
                v = 0.0 if (i + 1) < 12 else ((i + 1 - 11) / 9.0)
            else:
                v = 0.5
            pts.append(round(max(0.0, min(1.0, v)), 4))
        _, defs = self._get_curve_pair(self._cur_curve_pool, self._cur_curve_attr)
        self.curve_canvas.set_curves(pts, defs)
        self._sync_curve_spins(pts)
        self._store_curve(pts)

    def _on_power_slider(self, iv: int) -> None:
        pw = iv / 100.0
        self.lbl_power.setText(f"{pw:.2f}")
        if not self._cur_curve_attr:
            return
        pts = [round((i / 19.0) ** pw, 4) for i in range(20)]
        _, defs = self._get_curve_pair(self._cur_curve_pool, self._cur_curve_attr)
        self.curve_canvas.set_curves(pts, defs)
        self._sync_curve_spins(pts)
        self._store_curve(pts)

    def _reset_selected_curve(self) -> None:
        if not self._cur_curve_attr:
            return
        if self._cur_curve_pool in self.custom_curves:
            self.custom_curves[self._cur_curve_pool].pop(self._cur_curve_attr, None)
            if not self.custom_curves[self._cur_curve_pool]:
                self.custom_curves.pop(self._cur_curve_pool, None)
        cur, defs = self._get_curve_pair(self._cur_curve_pool, self._cur_curve_attr)
        self.curve_canvas.set_curves(cur, defs)
        self._sync_curve_spins(cur)
        self._update_status_pill()

    # ── Tab 4: Dev Age Curve ─────────────────────────────────────────
    def _build_tab_dev_age(self) -> QWidget:
        w = QWidget(self)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(10)

        hint = QLabel("Customize how strongly each age contributes to annual CA growth (1.00 = peak growth rate). Goalkeepers automatically use the GK Age Shift.", w)
        hint.setObjectName("MutedLabel")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        self.dev_age_canvas = DevAgeCanvasWidget(self.palette, w)
        lay.addWidget(self.dev_age_canvas)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        self._age_spins.clear()
        ages = [str(a) for a in range(15, 29)] + ["post_peak"]
        for idx, akey in enumerate(ages):
            r_i, c_i = divmod(idx, 5)
            box = QHBoxLayout()
            lbl = QLabel("Age 29+:" if akey == "post_peak" else f"Age {akey}:", w)
            lbl.setObjectName("MutedLabel")
            sp = QDoubleSpinBox(w)
            sp.setLocale(QLocale.c())
            sp.setRange(0.0, 1.5)
            sp.setDecimals(3)
            sp.setSingleStep(0.05)
            sp.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
            sp.setAlignment(Qt.AlignmentFlag.AlignCenter)
            sp.valueChanged.connect(self._refresh_dev_age_chart)
            box.addWidget(lbl)
            box.addWidget(sp)
            holder = QWidget(w)
            holder.setLayout(box)
            grid.addWidget(holder, r_i, c_i)
            self._age_spins[akey] = sp
        lay.addLayout(grid)

        rst_row = QHBoxLayout()
        btn_rst_age = QPushButton("Reset Age Curve to Model Defaults", w)
        btn_rst_age.clicked.connect(self._reset_dev_age_curve)
        rst_row.addWidget(btn_rst_age)
        rst_row.addStretch(1)
        lay.addLayout(rst_row)
        lay.addStretch(1)
        return w

    def _refresh_dev_age_chart(self) -> None:
        out = [float(self._age_spins[str(a)].value()) for a in range(15, 29)]
        post = float(self._age_spins["post_peak"].value())
        out.append(post)
        shift = float(self.sp_gk_shift.value())
        gk: list[float] = []
        for age in range(15, 30):
            eff = age - shift
            if eff <= 15.0:
                gk.append(out[0])
            elif eff >= 29.0:
                gk.append(post)
            else:
                lo = int(eff)
                frac = eff - lo
                v_lo = out[lo - 15]
                v_hi = out[min(14, lo + 1 - 15)]
                gk.append(v_lo + (v_hi - v_lo) * frac)
        self.dev_age_canvas.set_series(out, gk)
        self._update_status_pill()

    def _reset_dev_age_curve(self) -> None:
        mode = self.cb_dev_mode.currentData() or "empirical"
        base = DEFAULT_EMPIRICAL_AGE_MAP if mode == "empirical" else _LEGACY_BASELINE_AGE_REF
        for a in range(15, 29):
            sp = self._age_spins[str(a)]
            sp.blockSignals(True)
            sp.setValue(float(base.get(str(a), 0.01)))
            sp.blockSignals(False)
        self._age_spins["post_peak"].blockSignals(True)
        self._age_spins["post_peak"].setValue(0.01)
        self._age_spins["post_peak"].blockSignals(False)
        self._refresh_dev_age_chart()

    # ── Tab 5: Privacy & Masking ─────────────────────────────────────
    def _build_tab_privacy(self) -> QWidget:
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(10)

        # Quick presets
        pcard = QFrame(w)
        pcard.setObjectName("Card")
        pl = QHBoxLayout(pcard)
        pl.addWidget(QLabel("Quick Presets:", pcard))
        for lbl, pkey in (
            ("Full Visibility (Default)", "full"),
            ("No CA / PA Spoilers", "no_capa"),
            ("Pure Fog-of-War", "fog"),
        ):
            b = QPushButton(lbl, pcard)
            b.clicked.connect(lambda _c=False, pk=pkey: self._apply_privacy_preset(pk))
            pl.addWidget(b)
        pl.addStretch(1)
        lay.addWidget(pcard)

        # Ability & Dev visibility
        c1 = QFrame(w)
        c1.setObjectName("Card")
        l1 = QVBoxLayout(c1)
        t1 = QLabel("Hide Ability, Projection & Reputation Data", c1)
        t1.setObjectName("CardTitle")
        l1.addWidget(t1)
        g1 = QGridLayout()
        self.chk_hide_ca = QCheckBox("Hide Current Ability (CA)", c1)
        self.chk_hide_pa = QCheckBox("Hide Potential Ability (PA)", c1)
        self.chk_hide_gap = QCheckBox("Hide Headroom (Gap)", c1)
        self.chk_hide_dev = QCheckBox("Hide Dev% && GADev%", c1)
        self.chk_hide_proj = QCheckBox("Hide Projected CA", c1)
        self.chk_hide_rep = QCheckBox("Hide Reputation Columns", c1)
        self.chk_excl_hidden = QCheckBox("Exclude Hidden Attributes from DWRS Ratings", c1)
        for idx, cb in enumerate((self.chk_hide_ca, self.chk_hide_pa, self.chk_hide_gap, self.chk_hide_dev, self.chk_hide_proj, self.chk_hide_rep)):
            g1.addWidget(cb, idx // 3, idx % 3)
        l1.addLayout(g1)
        l1.addWidget(self.chk_excl_hidden)
        lay.addWidget(c1)

        # Attribute Masking
        c2 = QFrame(w)
        c2.setObjectName("Card")
        l2 = QVBoxLayout(c2)
        t2 = QLabel("Attribute Masking (Fog of War)", c2)
        t2.setObjectName("CardTitle")
        l2.addWidget(t2)
        g2 = QGridLayout()
        self.cb_mask_mode = QComboBox(c2)
        self.cb_mask_mode.addItem("Off — Show exact attributes", "off")
        self.cb_mask_mode.addItem("Scouted Band Ranges (e.g. 12-15)", "band_ranges")
        self.cb_mask_mode.addItem("Export-Only (exact from CSV, masked otherwise)", "export_only")
        self.cb_mask_style = QComboBox(c2)
        self.cb_mask_style.addItem("Tight Range (±3 band)", "range_tight")
        self.cb_mask_style.addItem("Wide Range (±5 band)", "range_wide")
        self.cb_mask_style.addItem("Completely Hidden (—)", "hidden")
        self.chk_mask_own = QCheckBox("Always reveal own club players", c2)
        self.chk_mask_ratings = QCheckBox("Hide role ratings for masked players", c2)
        g2.addWidget(QLabel("Masking Mode:"), 0, 0)
        g2.addWidget(self.cb_mask_mode, 0, 1)
        g2.addWidget(QLabel("Band Style:"), 0, 2)
        g2.addWidget(self.cb_mask_style, 0, 3)
        g2.addWidget(self.chk_mask_own, 1, 0, 1, 2)
        g2.addWidget(self.chk_mask_ratings, 1, 2, 1, 2)
        l2.addLayout(g2)
        lay.addWidget(c2)

        # Individual 13 hidden attributes
        c3 = QFrame(w)
        c3.setObjectName("Card")
        l3 = QVBoxLayout(c3)
        h3 = QHBoxLayout()
        t3 = QLabel("Hide Specific Hidden Attributes (13)", c3)
        t3.setObjectName("CardTitle")
        btn_ha_all = QPushButton("Hide All 13", c3)
        btn_ha_none = QPushButton("Show All 13", c3)
        btn_ha_all.clicked.connect(lambda: [cb.setChecked(True) for cb in self._priv_hidden_checks.values()])
        btn_ha_none.clicked.connect(lambda: [cb.setChecked(False) for cb in self._priv_hidden_checks.values()])
        h3.addWidget(t3)
        h3.addStretch(1)
        h3.addWidget(btn_ha_all)
        h3.addWidget(btn_ha_none)
        l3.addLayout(h3)

        g3 = QGridLayout()
        self._priv_hidden_checks.clear()
        for idx, (key, label, cat, _core) in enumerate(PRIVACY_HIDDEN_ATTR_META):
            cb = QCheckBox(f"{label} ({cat.replace('&', '&&')})", c3)
            self._priv_hidden_checks[key] = cb
            g3.addWidget(cb, idx // 3, idx % 3)
        l3.addLayout(g3)
        lay.addWidget(c3)
        lay.addStretch(1)
        scroll.setWidget(w)
        return scroll

    def _apply_privacy_preset(self, preset: str) -> None:
        if preset == "full":
            for cb in (self.chk_hide_ca, self.chk_hide_pa, self.chk_hide_gap, self.chk_hide_dev, self.chk_hide_proj, self.chk_hide_rep, self.chk_excl_hidden, self.chk_mask_ratings):
                cb.setChecked(False)
            self.chk_mask_own.setChecked(True)
            self.cb_mask_mode.setCurrentIndex(0)
            for cb in self._priv_hidden_checks.values():
                cb.setChecked(False)
        elif preset == "no_capa":
            self.chk_hide_ca.setChecked(True)
            self.chk_hide_pa.setChecked(True)
            self.chk_hide_gap.setChecked(True)
            self.chk_hide_dev.setChecked(True)
            self.chk_hide_proj.setChecked(True)
            self.chk_hide_rep.setChecked(False)
            self.chk_excl_hidden.setChecked(False)
            self.cb_mask_mode.setCurrentIndex(0)
            for cb in self._priv_hidden_checks.values():
                cb.setChecked(False)
        else:  # fog
            for cb in (self.chk_hide_ca, self.chk_hide_pa, self.chk_hide_gap, self.chk_hide_dev, self.chk_hide_proj, self.chk_hide_rep, self.chk_excl_hidden, self.chk_mask_own, self.chk_mask_ratings):
                cb.setChecked(True)
            self.cb_mask_mode.setCurrentIndex(1)
            for cb in self._priv_hidden_checks.values():
                cb.setChecked(True)

    # ── Tab 6: Theme & Facepack ──────────────────────────────────────
    def _build_tab_theme(self) -> QWidget:
        w = QWidget(self)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(12)

        c1 = QFrame(w)
        c1.setObjectName("Card")
        g1 = QGridLayout(c1)
        g1.setHorizontalSpacing(12)
        g1.setVerticalSpacing(8)
        t1 = QLabel("Appearance", c1)
        t1.setObjectName("CardTitle")
        g1.addWidget(t1, 0, 0, 1, 4)

        self.cb_theme = QComboBox(c1)
        for k, td in THEMES.items():
            self.cb_theme.addItem(td["label"], k)
        self.cb_density = QComboBox(c1)
        self.cb_density.addItem("Compact", "compact")
        self.cb_density.addItem("Comfortable (Default)", "comfortable")
        self.cb_density.addItem("Large", "large")

        self.le_accent = QLineEdit(c1)
        self.le_accent.setPlaceholderText("Default theme accent (e.g. #60a5fa)")
        btn_pick_col = QPushButton("Pick Color…", c1)
        btn_pick_col.clicked.connect(self._pick_accent_color)
        btn_clr_col = QPushButton("Default", c1)
        btn_clr_col.clicked.connect(lambda: self.le_accent.clear())

        self.chk_high_contrast = QCheckBox("High-Contrast Bold Numbers", c1)

        self.cb_height_unit = QComboBox(c1)
        self.cb_height_unit.addItem("Centimeters (cm — e.g. 192 cm)", "cm")
        self.cb_height_unit.addItem("Feet & Inches (ft'in\" — e.g. 6'4\")", "ft")

        g1.addWidget(QLabel("Theme:"), 1, 0)
        g1.addWidget(self.cb_theme, 1, 1)
        g1.addWidget(QLabel("Row Density:"), 1, 2)
        g1.addWidget(self.cb_density, 1, 3)
        g1.addWidget(QLabel("Height Unit:"), 2, 0)
        g1.addWidget(self.cb_height_unit, 2, 1)
        g1.addWidget(self.chk_high_contrast, 2, 2, 1, 2)
        g1.addWidget(QLabel("Custom Accent:"), 3, 0)
        ah = QHBoxLayout()
        ah.addWidget(self.le_accent, 1)
        ah.addWidget(btn_pick_col)
        ah.addWidget(btn_clr_col)
        aw = QWidget(c1)
        aw.setLayout(ah)
        g1.addWidget(aw, 3, 1, 1, 3)
        lay.addWidget(c1)

        # Facepack card (clean consumer-facing text, no internal jargon!)
        c2 = QFrame(w)
        c2.setObjectName("Card")
        l2 = QVBoxLayout(c2)
        t2 = QLabel("Player Facepack Folder (Optional)", c2)
        t2.setObjectName("CardTitle")
        l2.addWidget(t2)
        desc = QLabel(
            "Point to your Football Manager facepack folder to show player portraits in the side profile panel. Leave blank if you don't use a facepack.",
            c2,
        )
        desc.setObjectName("MutedLabel")
        desc.setWordWrap(True)
        l2.addWidget(desc)
        frow = QHBoxLayout()
        self.le_facepack = QLineEdit(c2)
        self.le_facepack.setPlaceholderText("Optional — e.g. Documents/Sports Interactive/Football Manager 27/graphics/faces")
        btn_fb = QPushButton("Browse…", c2)
        btn_fc = QPushButton("Clear", c2)
        btn_fb.clicked.connect(self._browse_facepack)
        btn_fc.clicked.connect(lambda: self.le_facepack.clear())
        frow.addWidget(self.le_facepack, 1)
        frow.addWidget(btn_fb)
        frow.addWidget(btn_fc)
        l2.addLayout(frow)
        lay.addWidget(c2)
        lay.addStretch(1)
        return w

    def _pick_accent_color(self) -> None:
        cur = QColor(self.le_accent.text().strip() or self.palette.get("accent", "#60a5fa"))
        col = QColorDialog.getColor(cur, self, "Choose Custom Accent Color")
        if col.isValid():
            self.le_accent.setText(col.name())

    def _browse_facepack(self) -> None:
        start = self.le_facepack.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "Select Player Facepack Folder", start)
        if chosen:
            self.le_facepack.setText(chosen)

    # ── Load & sync all tabs ─────────────────────────────────────────
    def _set_combo_data(self, cb: QComboBox, data: Any) -> None:
        for i in range(cb.count()):
            if cb.itemData(i) == data:
                cb.setCurrentIndex(i)
                return

    def _load_all_controls(self) -> None:
        d = self.dwrs_cfg
        self._set_combo_data(self.cb_rating_mode, str(d.get("rating_mode", "strict")))
        self.sp_min_pos.setValue(int(d.get("min_position_rating", 15)))
        self.chk_hidden_hg.setChecked(bool(d.get("include_hidden_hg", True)))
        self.sp_role_share.setValue(float(d.get("role_share", 0.33)))
        self.sp_gk_role_share.setValue(float(d.get("gk_role_share", 0.2)))
        self.sp_key_factor.setValue(float(d.get("key_factor", 1.5)))
        self.sp_pref_factor.setValue(float(d.get("preferable_factor", 1.2)))
        self._on_rating_mode_changed()

        dev = self.dev_cfg
        self._set_combo_data(self.cb_dev_mode, str(dev.get("dev_mode", "empirical")))
        self.chk_gap_aware.setChecked(bool(dev.get("gap_aware", False)))
        self.sp_prof_w.setValue(float(dev.get("prof_weight", 0.5)))
        self.sp_amb_w.setValue(float(dev.get("amb_weight", 0.25)))
        self.sp_det_w.setValue(float(dev.get("det_weight", 0.25)))
        self.sp_wor_w.setValue(float(dev.get("work_rate_weight", 0.0)))
        self.sp_gk_shift.setValue(float(dev.get("gk_age_shift", 2.5)))
        self.sp_ca_scale.setValue(float(dev.get("annual_ca_scale", 15.0)))
        self.sp_nat_bonus.setValue(float(dev.get("natural_fitness_bonus", 0.06)))
        self.sp_inj_pen.setValue(float(dev.get("injury_proneness_penalty", 0.0)))
        self._on_dev_mode_changed()

        # Age curve values
        mode = str(dev.get("dev_mode", "empirical"))
        base_ages = DEFAULT_EMPIRICAL_AGE_MAP if mode == "empirical" else _LEGACY_BASELINE_AGE_REF
        saved_ages = dev.get("age_factors") if isinstance(dev.get("age_factors"), dict) else {}
        for a in range(15, 29):
            k = str(a)
            sp = self._age_spins[k]
            sp.blockSignals(True)
            sp.setValue(float(saved_ages.get(k, base_ages.get(k, 0.01))))
            sp.blockSignals(False)
        self._age_spins["post_peak"].blockSignals(True)
        self._age_spins["post_peak"].setValue(float(dev.get("post_peak_age_factor", 0.01)))
        self._age_spins["post_peak"].blockSignals(False)
        self._refresh_dev_age_chart()

        # Privacy
        p = self.priv_cfg
        self.chk_hide_ca.setChecked(bool(p.get("hide_ca", False)))
        self.chk_hide_pa.setChecked(bool(p.get("hide_pa", False)))
        self.chk_hide_gap.setChecked(bool(p.get("hide_gap", False)))
        self.chk_hide_dev.setChecked(bool(p.get("hide_dev_pct", False)))
        self.chk_hide_proj.setChecked(bool(p.get("hide_proj_ca", False)))
        self.chk_hide_rep.setChecked(bool(p.get("hide_reputation", False)))
        self.chk_excl_hidden.setChecked(bool(p.get("exclude_hidden_from_ratings", False)))
        self._set_combo_data(self.cb_mask_mode, str(p.get("attribute_masking_mode", "off")))
        self._set_combo_data(self.cb_mask_style, str(p.get("mask_style", "range_tight")))
        self.chk_mask_own.setChecked(bool(p.get("mask_allow_own_club", True)))
        self.chk_mask_ratings.setChecked(bool(p.get("mask_hide_unscouted_ratings", False)))
        hset = set(p.get("hide_hidden_attrs") or ())
        for k, cb in self._priv_hidden_checks.items():
            cb.setChecked(k in hset)

        # Theme & Facepack
        self._set_combo_data(self.cb_theme, str(self.ui_cfg.get("theme", "oled")))
        self._set_combo_data(self.cb_density, str(self.ui_cfg.get("density", "comfortable")))
        self._set_combo_data(self.cb_height_unit, str(self.ui_cfg.get("height_unit", "cm")))
        self.le_accent.setText(str(self.ui_cfg.get("accent") or ""))
        self.chk_high_contrast.setChecked(bool(self.ui_cfg.get("high_contrast", False)))
        self.le_facepack.setText(self.facepack_dir)

        # Weights, curves, weighings dropdown
        self._populate_weight_targets()
        self._render_weight_rows()
        self._populate_curve_list()
        self._refresh_weighing_combo()

    def _on_rating_mode_changed(self) -> None:
        mode = str(self.cb_rating_mode.currentData() or "strict")
        self.lbl_rating_info.setText(RATING_MODE_INFO.get(mode, ""))
        self.legacy_box.setVisible(mode == "legacy")
        self._update_status_pill()

    def _on_dev_mode_changed(self) -> None:
        mode = str(self.cb_dev_mode.currentData() or "empirical")
        self.lbl_dev_info.setText(DEV_MODE_INFO.get(mode, ""))
        self._update_status_pill()

    def _on_dev_knob_changed(self) -> None:
        self._refresh_dev_age_chart()

    def _collect_payload(self) -> dict[str, Any]:
        mode = str(self.cb_rating_mode.currentData() or "strict")
        dmode = str(self.cb_dev_mode.currentData() or "empirical")
        age_factors = {str(a): round(float(self._age_spins[str(a)].value()), 4) for a in range(15, 29)}
        dwrs_out = {
            "rating_mode": mode,
            "min_position_rating": int(self.sp_min_pos.value()),
            "include_hidden_hg": bool(self.chk_hidden_hg.isChecked()) and not bool(self.chk_excl_hidden.isChecked()),
            "role_share": round(float(self.sp_role_share.value()), 4),
            "gk_role_share": round(float(self.sp_gk_role_share.value()), 4),
            "key_factor": round(float(self.sp_key_factor.value()), 4),
            "preferable_factor": round(float(self.sp_pref_factor.value()), 4),
            "custom_weights": normalize_custom_weights(self.custom_weights),
            "custom_curves": normalize_custom_curves(self.custom_curves),
            "custom_role_mods": normalize_custom_role_mods(self.custom_role_mods),
        }
        dev_out = {
            "dev_mode": dmode,
            "gap_aware": bool(self.chk_gap_aware.isChecked()),
            "prof_weight": round(float(self.sp_prof_w.value()), 4),
            "amb_weight": round(float(self.sp_amb_w.value()), 4),
            "det_weight": round(float(self.sp_det_w.value()), 4),
            "work_rate_weight": round(float(self.sp_wor_w.value()), 4),
            "gk_age_shift": round(float(self.sp_gk_shift.value()), 4),
            "annual_ca_scale": round(float(self.sp_ca_scale.value()), 4),
            "natural_fitness_bonus": round(float(self.sp_nat_bonus.value()), 4),
            "injury_proneness_penalty": round(float(self.sp_inj_pen.value()), 4),
            "age_factors": age_factors,
            "post_peak_age_factor": round(float(self._age_spins["post_peak"].value()), 4),
        }
        priv_out = {
            "hide_ca": bool(self.chk_hide_ca.isChecked()),
            "hide_pa": bool(self.chk_hide_pa.isChecked()),
            "hide_gap": bool(self.chk_hide_gap.isChecked()),
            "hide_dev_pct": bool(self.chk_hide_dev.isChecked()),
            "hide_proj_ca": bool(self.chk_hide_proj.isChecked()),
            "hide_reputation": bool(self.chk_hide_rep.isChecked()),
            "exclude_hidden_from_ratings": bool(self.chk_excl_hidden.isChecked()),
            "attribute_masking_mode": str(self.cb_mask_mode.currentData() or "off"),
            "mask_style": str(self.cb_mask_style.currentData() or "range_tight"),
            "mask_allow_own_club": bool(self.chk_mask_own.isChecked()),
            "mask_hide_unscouted_ratings": bool(self.chk_mask_ratings.isChecked()),
            "hide_hidden_attrs": [k for k, cb in self._priv_hidden_checks.items() if cb.isChecked()],
        }
        ui_out = {
            "theme": str(self.cb_theme.currentData() or "oled"),
            "density": str(self.cb_density.currentData() or "comfortable"),
            "accent": self.le_accent.text().strip(),
            "high_contrast": bool(self.chk_high_contrast.isChecked()),
            "height_unit": str(self.cb_height_unit.currentData() or "cm"),
        }
        return {
            "dwrs": dwrs_out,
            "development": dev_out,
            "privacy": priv_out,
            "ui": ui_out,
            "facepack_dir": self.le_facepack.text().strip(),
        }

    def _update_status_pill(self) -> None:
        mode = str(self.cb_rating_mode.currentData() or "strict")
        model_name = RATING_MODE_NAMES.get(mode, "FM27 Positional")
        parts: list[str] = []
        w_cnt = sum(len(v) for v in self.custom_weights.values())
        r_cnt = sum(len(v) for v in self.custom_role_mods.values())
        c_cnt = sum(len(v) for v in self.custom_curves.values())
        if w_cnt:
            parts.append(f"{w_cnt} position weight{'s' if w_cnt != 1 else ''}")
        if r_cnt:
            parts.append(f"{r_cnt} role tilt{'s' if r_cnt != 1 else ''}")
        if c_cnt:
            parts.append(f"{c_cnt} curve{'s' if c_cnt != 1 else ''}")
        if not self.chk_hidden_hg.isChecked():
            parts.append("hidden excluded")
        if self.cb_dev_mode.currentData() != "empirical":
            parts.append("Classic Dev")
        if parts:
            self.status_pill.setObjectName("PillWarn")
            self.status_pill.setText(f"{model_name} · Customized: {', '.join(parts)}")
        else:
            self.status_pill.setObjectName("PillOk")
            self.status_pill.setText(f"Using default {model_name} — no custom changes made")
        self.status_pill.style().unpolish(self.status_pill)
        self.status_pill.style().polish(self.status_pill)

    # ── Weighings presets bar ────────────────────────────────────────
    def _refresh_weighing_combo(self) -> None:
        self.cb_weighing.clear()
        if not self._weighing_presets:
            self.cb_weighing.addItem("No saved weighing presets", "")
            return
        for p in self._weighing_presets:
            rm = RATING_MODE_NAMES.get(p.get("rating_mode", "strict"), p.get("rating_mode", ""))
            self.cb_weighing.addItem(f"{p['name']} ({rm})", p["name"])

    def _export_weighing(self) -> None:
        name, ok = QInputDialog.getText(self, "Export Weighing Preset", "Preset name (saved in exported_weighings/):")
        if not ok or not name.strip():
            return
        payload = self._collect_payload()
        try:
            res = self.state.export_weighing_preset(
                name.strip(),
                {"dwrs": payload["dwrs"], "development": payload["development"]},
                overwrite=True,
            )
            self._weighing_presets = list(res.get("weighings", {}).get("presets", []))
            self._refresh_weighing_combo()
            self.weighingsChanged.emit()
            QMessageBox.information(self, "Exported", f"Saved weighing preset '{res['name']}' to exported_weighings/.")
        except Exception as exc:
            QMessageBox.warning(self, "Export Failed", str(exc))

    def _import_weighing_selected(self) -> None:
        name = str(self.cb_weighing.currentData() or "").strip()
        if not name:
            return
        try:
            res = self.state.import_weighing_preset(name, persist=True, profile=self.state.active_profile or None)
            self._apply_imported_state(res)
            QMessageBox.information(self, "Imported", f"Imported and applied weighing preset '{name}'.")
        except Exception as exc:
            QMessageBox.warning(self, "Import Failed", str(exc))

    def _import_weighing_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Import Weighing JSON", "", "JSON Files (*.json)")
        if not path:
            return
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            res = self.state.import_weighing_preset(
                raw_data=raw,
                save_copy_as=Path(path).stem,
                persist=True,
                profile=self.state.active_profile or None,
            )
            self._apply_imported_state(res)
            QMessageBox.information(self, "Imported", f"Imported weighing preset from {Path(path).name}.")
        except Exception as exc:
            QMessageBox.warning(self, "Import Failed", str(exc))

    def _apply_imported_state(self, res: dict[str, Any]) -> None:
        new_st = res.get("state") or self.state.status_payload()
        self.status = copy.deepcopy(new_st)
        cfg = self.status.get("config", {})
        self.dwrs_cfg = copy.deepcopy(cfg.get("dwrs", {}))
        self.dev_cfg = copy.deepcopy(cfg.get("development", {}))
        self.pos_meta = self.status.get("position_weights", {})
        self.curve_meta = self.status.get("attribute_curves", {})
        self.role_meta = self.status.get("role_mods", {})
        self.custom_weights = copy.deepcopy(self.dwrs_cfg.get("custom_weights") or {})
        self.custom_curves = copy.deepcopy(self.dwrs_cfg.get("custom_curves") or {})
        self.custom_role_mods = copy.deepcopy(self.dwrs_cfg.get("custom_role_mods") or {})
        self._weighing_presets = list(res.get("weighings", {}).get("presets", []))
        self._load_all_controls()
        self._update_status_pill()
        self.settingsApplied.emit(self.status)

    def _delete_weighing(self) -> None:
        name = str(self.cb_weighing.currentData() or "").strip()
        if not name:
            return
        if QMessageBox.question(self, "Delete Preset", f"Delete weighing preset '{name}'?") != QMessageBox.StandardButton.Yes:
            return
        res = self.state.delete_weighing_preset(name)
        self._weighing_presets = list(res.get("weighings", {}).get("presets", []))
        self._refresh_weighing_combo()

    def _open_weighings_folder(self) -> None:
        from setup_helper import open_folder_in_os
        import ui as core_ui
        core_ui.EXPORTED_WEIGHINGS_DIR.mkdir(parents=True, exist_ok=True)
        open_folder_in_os(core_ui.EXPORTED_WEIGHINGS_DIR)

    # ── Bottom actions ───────────────────────────────────────────────
    def _run_verify_math(self) -> None:
        import ui as core_ui
        res = core_ui.run_parity_tests()
        if res.get("ok"):
            QMessageBox.information(self, "Math Verification Passed", f"All {res['run']} formula & database verification checks passed.")
        else:
            QMessageBox.warning(self, "Verification Issues", f"Ran {res['run']} checks: {res['failures']} failed, {res['errors']} errors.")

    def _reset_formula_defaults(self) -> None:
        if QMessageBox.question(self, "Reset Formula Defaults", "Reset all formula parameters, position weights, role tilts, and curves to defaults?") != QMessageBox.StandardButton.Yes:
            return
        import ui as core_ui
        self.dwrs_cfg = copy.deepcopy(core_ui.FORMULA_DEFAULTS["dwrs"])
        self.dev_cfg = copy.deepcopy(core_ui.FORMULA_DEFAULTS["development"])
        self.custom_weights = {}
        self.custom_curves = {}
        self.custom_role_mods = {}
        self._load_all_controls()
        self._update_status_pill()

    def _save_and_apply(self) -> None:
        payload = self._collect_payload()
        facepack_dir = payload.pop("facepack_dir", "")
        try:
            self.state.save_setup_config({"facepack_dir": facepack_dir, "ui": payload["ui"]})
            new_status = self.state.update_config({
                "dwrs": payload["dwrs"],
                "development": payload["development"],
                "privacy": payload["privacy"],
                "ui": payload["ui"],
                "persist": True,
                "profile": self.state.active_profile or None,
            })
            self.settingsApplied.emit(new_status)
            self.accept()
        except Exception as exc:
            QMessageBox.critical(self, "Failed to Save Settings", str(exc))

