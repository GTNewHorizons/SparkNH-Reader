"""Pieces of the desktop spark window: cards, findings, charts, and the call tree model."""

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from html import escape

from PySide6.QtCore import (
    QAbstractItemModel,
    QEvent,
    QModelIndex,
    QPersistentModelIndex,
    QPointF,
    QRectF,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QPainter, QPalette, QPen, QSyntaxHighlighter, QTextCharFormat
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from .. import spark
from . import theme as themes

# Categorical colours in a fixed order, light and dark steps (colour-blind safe as neighbours).
SERIES = (
    ("#2a78d6", "#3987e5"),
    ("#eb6834", "#d95926"),
    ("#1baf7a", "#199e70"),
    ("#eda100", "#c98500"),
    ("#e87ba4", "#d55181"),
    ("#008300", "#0ca30c"),
    ("#6250d6", "#9085e9"),
)
NO_INDEX = QModelIndex()  # the default parent: the invisible root
BAR_ROLE = Qt.ItemDataRole.UserRole + 10  # a cell's share, 0..1, drawn as a bar behind its text
SORT_ROLE = Qt.ItemDataRole.UserRole + 11
HEAT_ROLE = Qt.ItemDataRole.UserRole + 12  # a share of the thread, 0..1: 5% and more stands out, 10% more so
MOD_ROLE = Qt.ItemDataRole.UserRole + 13  # the colour slot of a mod (the busiest ones get one each)
MUTED_ROLE = Qt.ItemDataRole.UserRole + 14  # greyed: Minecraft, Forge and Java rather than a mod
FOLDED_ROLE = Qt.ItemDataRole.UserRole + 15  # the badge of a row with a recursion folded into it
MOD_SLOTS = (0, 2, 4, 6, 5)  # the SERIES colours mods get: not the orange and amber that mean "look at this"
OK, WARN, BAD = "ok", "warn", "bad"


@dataclass
class Ink:
    """The colours to paint with, from the theme the app shows."""

    fg: QColor
    muted: QColor
    surface: QColor
    panel: QColor
    primary: QColor
    good: QColor
    warn: QColor
    bad: QColor
    dark: bool

    def series(self, i: int) -> QColor:
        return QColor(SERIES[i][1 if self.dark else 0])

    def status(self, status: str) -> QColor | None:
        return {OK: self.good, WARN: self.warn, BAD: self.bad}.get(status)

    def readable(self, color: QColor, ratio: float = 3.0) -> QColor:
        """color, darkened (lightened on a dark theme) until it stands out from the background: the light themes'
        orange warning is barely visible on their grey otherwise."""
        out = QColor(color)
        for _ in range(16):
            if _contrast(out, self.surface) >= ratio:
                break
            out = out.lighter(112) if self.dark else out.darker(112)
        return out


def _luminance(c: QColor) -> float:
    def channel(v: float) -> float:
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    return 0.2126 * channel(c.redF()) + 0.7152 * channel(c.greenF()) + 0.0722 * channel(c.blueF())


def _contrast(a: QColor, b: QColor) -> float:
    """WCAG contrast ratio, 1 to 21."""
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


_INKS: dict[tuple, Ink] = {}


def ink(widget: QWidget, theme: str) -> Ink:
    """The colours for this theme and palette, made once: tables ask for them for every cell they paint or size."""
    pal = widget.palette()
    role = QPalette.ColorRole
    roles = (role.Base, role.Text, role.PlaceholderText, role.Button, role.Highlight)
    key = (theme, *(pal.color(r).rgba() for r in roles))
    if key not in _INKS:
        _INKS[key] = _make_ink(pal, theme)
    return _INKS[key]


def _make_ink(pal: QPalette, theme: str) -> Ink:
    c = themes.colors(theme)
    role = QPalette.ColorRole

    def themed(key: str, fallback: str) -> QColor:
        return QColor(c[key].hex6) if c else QColor(fallback)

    surface = pal.color(role.Base)
    return Ink(
        fg=pal.color(role.Text),
        muted=pal.color(role.PlaceholderText),
        surface=surface,
        panel=pal.color(role.Button),
        primary=pal.color(role.Highlight),
        good=themed("success", "#2e7d32"),
        warn=themed("warning", "#e65100"),
        bad=themed("error", themes.WARNING),
        dark=surface.lightness() < 128,
    )


class Sparkline(QWidget):
    """A metric over the last hour (spark's 10 s points): its scale on the left, a faint time grid, the profile's span
    shaded, a guide line where it matters.

    Hovering shows the values then (`tip` says what to show for a point's time)."""

    HEIGHT, LEFT, MARGIN = 56, 46, 7  # MARGIN: room above and below the plot for half a scale label

    def __init__(self, ink_of: Callable[[], Ink]) -> None:
        super().__init__()
        self.ink_of = ink_of
        self.series: spark.Series | None = None
        self.second: spark.Series | None = None  # drawn faint, on the same scale (the slowest tick by the median)
        self.span = (0, 1)
        self.shaded: tuple[int, int] | None = None
        self.ref = 0  # the time grid counts from here: the profile's start, or when the report was taken
        self.guide: float | None = None
        self.floor: float | None = None  # the scale starts here at most (0 for amounts)
        self.top: float | None = None  # and reaches this at least (the max heap)
        self.log = False
        self.fmt: Callable[[float], str] = lambda v: f"{v:g}"
        self.tip: Callable[[int], str] = lambda t: ""
        self.hover: int | None = None
        self.setFixedHeight(self.HEIGHT)
        self.setMouseTracking(True)

    def set_series(
        self, series: spark.Series | None, span: tuple[int, int], shaded: tuple[int, int] | None, ref: int,
        tip: Callable[[int], str], fmt: Callable[[float], str], guide: float | None = None,
        second: spark.Series | None = None, log: bool = False, floor: float | None = None, top: float | None = None,
    ) -> None:  # fmt: skip
        self.series, self.second, self.span, self.shaded, self.ref = series, second, span, shaded, ref
        self.tip, self.fmt, self.guide, self.log, self.floor, self.top = tip, fmt, guide, log, floor, top
        self.setVisible(series is not None)
        self.update()

    def _scale(self) -> tuple[float, float]:
        """The values at the bottom and the top (log10 of them on a log scale)."""
        values = list(self.series.values if self.series else []) + list(self.second.values if self.second else [])
        values += [v for v in (self.guide, self.floor, self.top) if v is not None]
        lo, hi = min(values), max(values)
        if self.log:
            lo = max(lo, 1.0)
            return math.log10(lo), math.log10(max(hi, lo * 10))
        return (lo, hi) if hi - lo > 1e-9 else (lo - 1, hi + 1)

    def _plot(self) -> QRectF:
        return QRectF(self.LEFT, self.MARGIN, self.width() - self.LEFT - 2, self.height() - 2 * self.MARGIN)

    def _y(self, v: float, plot: QRectF) -> float:
        lo, hi = self._scale()
        if self.log:
            v = math.log10(max(v, 10**lo))
        return plot.bottom() - (v - lo) / (hi - lo) * plot.height()

    def _x(self, t: float, plot: QRectF) -> float:
        lo, hi = self.span
        return plot.left() + (t - lo) / max(1, hi - lo) * plot.width()

    def _marks(self) -> list[int]:
        """Times for the grid: every point when there are few, else round steps from time 0."""
        lo, hi = self.span
        if self.series and len(self.series.times) <= 30:
            return list(self.series.times)
        step = next(s for s in (60_000, 300_000, 600_000, 1_800_000) if (hi - lo) / s <= 8)
        first = self.ref + math.ceil((lo - self.ref) / step) * step
        return list(range(int(first), int(hi) + 1, step))

    def paintEvent(self, event) -> None:
        if self.series is None:
            return
        c = self.ink_of()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        plot = self._plot()
        small = p.font()
        small.setPointSizeF(small.pointSizeF() * 0.8)
        p.setFont(small)
        grid = QColor(c.muted)
        grid.setAlpha(45)
        if self.shaded:
            shade = QColor(c.primary)
            shade.setAlpha(45)
            a, b = (min(plot.right(), max(plot.left(), self._x(t, plot))) for t in self.shaded)
            p.fillRect(QRectF(a, plot.top(), max(1.0, b - a), plot.height()), shade)
        # the scale: lines at the bottom and the top, labelled
        lo, hi = self._scale()
        right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        for value, y in ((lo, plot.bottom()), (hi, plot.top())):
            p.setPen(QPen(grid, 1))
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            p.setPen(c.muted)
            label = self.fmt(10**value if self.log else value)
            p.drawText(QRectF(0, y - 7, self.LEFT - 5, 14), right, label)
        if self.guide is not None:
            p.setPen(QPen(c.muted, 1, Qt.PenStyle.DashLine))
            y = self._y(self.guide, plot)
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
        # time: faint lines only (the tooltip says when)
        p.setPen(QPen(grid, 1))
        for t in self._marks():
            x = self._x(t, plot)
            p.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
        for series, faint in ((self.second, True), (self.series, False)):
            if series is None:
                continue
            color = QColor(c.primary)
            if faint:
                color.setAlpha(110)
            p.setPen(QPen(color, 1.0 if faint else 1.6))
            pairs = zip(series.times, series.values, strict=True)
            points = [QPointF(self._x(t, plot), self._y(v, plot)) for t, v in pairs]
            for a, b in zip(points, points[1:], strict=False):
                p.drawLine(a, b)
            if len(points) == 1:
                p.drawEllipse(points[0], 2, 2)
        if self.hover is not None:
            p.setPen(QPen(c.fg, 1))
            x = self._x(self.hover, plot)
            p.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))

    def event(self, event) -> bool:
        if event.type() == QEvent.Type.ToolTip:  # this one's own, not the card's
            if self.hover is not None:
                QToolTip.showText(event.globalPos(), self.tip(self.hover), self)
            else:
                QToolTip.hideText()
            return True
        return super().event(event)

    def mouseMoveEvent(self, event) -> None:
        if self.series is None:
            return
        plot, (lo, hi) = self._plot(), self.span
        share = max(0.0, min(1.0, (event.position().x() - plot.left()) / max(1.0, plot.width())))
        t = lo + share * (hi - lo)
        times = self.series.times
        hover = times[min(range(len(times)), key=lambda k: abs(times[k] - t))]
        if hover != self.hover:
            self.hover = hover
            QToolTip.showText(event.globalPosition().toPoint(), self.tip(hover), self)
            self.update()

    def leaveEvent(self, event) -> None:
        self.hover = None
        self.update()


class Card(QFrame):
    """One number that matters, the numbers that go with it, a line of detail, and its last hour as a sparkline.

    A stripe on the left says whether it is fine."""

    def __init__(self, title: str, ink_of: Callable[[], Ink]) -> None:
        super().__init__()
        self.ink_of = ink_of
        self.state = ""
        self.title = QLabel(title)
        self.value = QLabel("-")
        self.more = QLabel("")  # the numbers that go with the value, next to it
        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        self.spark = Sparkline(ink_of)
        self.spark.setVisible(False)
        points = self.value.font().pointSizeF()  # the app's style sheet sets the size: say it in one too
        self.value.setStyleSheet(f"font-size: {points * 1.45:.1f}pt; font-weight: 600;")
        for label in (self.title, self.more, self.detail):
            label.setEnabled(False)  # greyed
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(self.value)
        top.addWidget(self.more, 1, Qt.AlignmentFlag.AlignBottom)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 6, 10, 6)
        layout.setSpacing(1)
        layout.addWidget(self.title)
        layout.addLayout(top)
        layout.addWidget(self.detail)
        layout.addStretch(1)
        layout.addWidget(self.spark)
        self.setMinimumWidth(200)

    def set(self, value: str, detail: str, state: str = "", label: str = "", tip: str = "", more: str = "") -> None:
        """state ok, warn or bad colours the stripe; label says the same in words, next to the title."""
        self.value.setText(value)
        self.more.setText(more)
        self.detail.setText(detail)
        self.detail.setVisible(bool(detail))
        self.state = state
        base = self.title.text().split("  ·  ")[0]
        self.title.setText(f"{base}  ·  {label}" if label else base)
        self.setToolTip(tip)
        self.update()

    def paintEvent(self, event) -> None:
        c = self.ink_of()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c.surface)
        p.drawRoundedRect(QRectF(self.rect()), 6, 6)
        stripe = c.status(self.state)
        if stripe:
            p.setBrush(stripe)
            p.drawRoundedRect(QRectF(0, 0, 4, self.height()), 2, 2)


class CardGrid(QWidget):
    """The cards in as many columns as fit: one row of six on a wide window."""

    def __init__(self, cards: list[QWidget]) -> None:
        super().__init__()
        self.cards = cards
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(8)
        self.columns = 0
        self._place(3)

    def _place(self, columns: int) -> None:
        if columns == self.columns:
            return
        self.columns = columns
        for card in self.cards:
            self.grid.removeWidget(card)
        for col in range(6):
            self.grid.setColumnStretch(col, 1 if col < columns else 0)
        for i, card in enumerate(self.cards):
            self.grid.addWidget(card, i // columns, i % columns)

    def resizeEvent(self, event) -> None:
        width = event.size().width()
        self._place(6 if width >= 1350 else 3 if width >= 640 else 2)
        super().resizeEvent(event)


class Findings(QLabel):
    """The report's findings: problems with a warning mark, then notes."""

    def __init__(self, ink_of: Callable[[], Ink]) -> None:
        super().__init__()
        self.ink_of = ink_of
        self.setWordWrap(True)
        self.setTextFormat(Qt.TextFormat.RichText)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.found: list[spark.Finding] = []

    def show_findings(self, found: list[spark.Finding]) -> None:
        self.found = found
        c = self.ink_of()
        rows = []
        found = [f for f in found if not f.text.startswith("Where the")]  # the stacked bar shows that
        for title, level, mark, color in (
            ("Problems", "warn", "&#9650;", c.readable(c.warn)),  # a triangle
            ("Notes", "info", "&#9679;", c.muted),  # a dot
        ):
            items = [f for f in found if f.level == level]
            if not items:
                continue
            rows.append(f"<p style='margin-top:6px; margin-bottom:2px'><b>{title} ({len(items)})</b></p>")
            rows += [
                f"<p style='margin:1px 0 1px 8px'><span style='color:{color.name()}'>{mark}</span>"
                f"&nbsp;&nbsp;{escape(f.text)}</p>"
                for f in items
            ]
        self.setText("".join(rows) or "<p>Nothing stands out.</p>")


class PartsBar(QWidget):
    """Where the thread's time goes, as one stacked bar with a legend under it."""

    def __init__(self, ink_of: Callable[[], Ink]) -> None:
        super().__init__()
        self.ink_of = ink_of
        self.parts: list[tuple[str, float, str, int]] = []  # label, share, tooltip, colour slot (-1: grey)
        self.legend = QLabel()
        self.legend.setWordWrap(True)
        self.legend.setTextFormat(Qt.TextFormat.RichText)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 22, 0, 0)  # the bar is painted in that margin
        layout.addWidget(self.legend)
        self.setMouseTracking(True)

    def set_parts(self, parts: list[tuple[str, float, str, int]]) -> None:
        self.parts = parts
        c = self.ink_of()
        items = []
        for label, share, _, slot in parts:
            swatch = "&#9633;" if slot == -2 else "&#9632;"  # waiting: an empty square, like its outlined segment
            color = self._color(c, slot).name()
            items.append(f"<span style='color:{color}'>{swatch}</span>&nbsp;{escape(label)}&nbsp;{100 * share:.1f}%")
        self.legend.setText("&nbsp;&nbsp;&nbsp; ".join(items))
        self.update()

    @staticmethod
    def _color(c: Ink, slot: int) -> QColor:
        """A series colour; -1 (other work) grey, -2 (waiting) the muted ink its outline is drawn in."""
        if slot >= 0:
            return c.series(slot)
        grey = QColor(c.muted)
        if slot == -1:
            grey.setAlpha(120)
        return grey

    def _segments(self) -> list[tuple[QRectF, int]]:
        width, x, out = self.width(), 0.0, []
        for i, (_, share, _, _) in enumerate(self.parts):
            w = share * width
            if w >= 1:
                out.append((QRectF(x, 0, max(1.0, w - 2), 16), i))  # 2 px gap between segments
            x += w
        return out

    def paintEvent(self, event) -> None:
        c = self.ink_of()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        for rect, i in self._segments():
            color = self._color(c, self.parts[i][3])
            if self.parts[i][3] == -2:
                p.setPen(QPen(color, 1, Qt.PenStyle.DashLine))
                p.setBrush(Qt.BrushStyle.NoBrush)
                rect = rect.adjusted(0.5, 0.5, -0.5, -0.5)
            else:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(color)
            p.drawRoundedRect(rect, 3, 3)

    def mouseMoveEvent(self, event) -> None:
        for rect, i in self._segments():
            if rect.contains(event.position()):
                label, share, tip, _ = self.parts[i]
                QToolTip.showText(event.globalPosition().toPoint(), f"{label}: {100 * share:.1f}%{tip}", self)
                return
        QToolTip.hideText()


class MinuteParts(QWidget):
    """Each minute of the recording as a stacked bar of where the thread's time went, in the parts bar's colours.

    A bar is the minute's time in shares, waiting outlined on top: what grew in the minutes that lagged.
    A click on a minute emits its id (None when it was the one already picked).
    """

    picked = Signal(object)
    LEFT, BOTTOM, TOP, RIGHT = 56, 22, 24, 10

    def __init__(self, ink_of: Callable[[], Ink]) -> None:
        super().__init__()
        self.ink_of = ink_of
        self.profile: spark.Profile | None = None
        self.columns: list[tuple[spark.Window, list[tuple[str, float, int]]]] = []  # window, (label, value, slot)
        self.selected: set[int] = set()
        self.hover = -1
        self.setMouseTracking(True)
        self.setMinimumHeight(210)

    def set_minutes(
        self, profile: spark.Profile | None, minutes: list[dict[str, float]], slots: dict[str, int],
        selected: list[int] | None,
    ) -> None:  # fmt: skip
        """`minutes`: spark.parts_by_window; `slots`: the parts bar's colour of each kind shown there (-2 waiting),
        the others go to "other work"."""
        self.profile = profile
        self.selected = set(selected or ())
        self.columns = []
        order = sorted((s, k) for k, s in slots.items() if s >= 0)
        for i, w in enumerate(profile.windows if profile else []):
            if not w.ticks:
                continue
            parts = minutes[i] if i < len(minutes) else {}
            scale = 100 / (sum(parts.values()) or 1)
            shown = [(k, parts.get(k, 0.0) * scale, s) for s, k in order]
            other = sum(v for k, v in parts.items() if k != spark.IDLE and k not in slots) * scale
            stack = [*shown, ("other work", other, -1), (spark.IDLE, parts.get(spark.IDLE, 0.0) * scale, -2)]
            self.columns.append((w, stack))
        self.update()

    def _plot(self) -> QRectF:
        width, height = self.width() - self.LEFT - self.RIGHT, self.height() - self.TOP - self.BOTTOM
        return QRectF(self.LEFT, self.TOP, width, height)

    def _y(self, value: float, plot: QRectF) -> float:
        return plot.bottom() - value / 100 * plot.height()

    def _slot(self, x: float, plot: QRectF) -> int:
        if not self.columns or not plot.left() <= x <= plot.right():
            return -1
        return min(len(self.columns) - 1, int((x - plot.left()) / plot.width() * len(self.columns)))

    def paintEvent(self, event) -> None:
        c = self.ink_of()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        plot = self._plot()
        if not self.columns:
            p.setPen(c.muted)
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No per-minute data in this profile")
            return
        small = p.font()
        small.setPointSizeF(small.pointSizeF() * 0.85)
        p.setFont(small)
        grid = QColor(c.muted)
        grid.setAlpha(60)
        right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        for value in (25, 50, 75, 100):
            y = self._y(value, plot)
            p.setPen(QPen(grid, 1))
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            p.setPen(c.muted)
            p.drawText(QRectF(0, y - 8, self.LEFT - 6, 16), right, f"{value}%")
        n = len(self.columns)
        slot = plot.width() / n
        bar = max(2.0, min(slot * 0.7, 28.0))
        for i, (w, stack) in enumerate(self.columns):
            x = plot.left() + slot * i + (slot - bar) / 2
            base = 0.0
            faded = bool(self.selected) and w.id not in self.selected
            for _, v, s in stack:
                if v <= 0:
                    continue
                rect = QRectF(x, self._y(base + v, plot), bar, max(0.5, self._y(base, plot) - self._y(base + v, plot)))
                base += v
                color = QColor(PartsBar._color(c, s))
                if faded:
                    color.setAlpha(min(color.alpha(), 70))
                if i == self.hover:
                    color = color.lighter(125) if c.dark else color.darker(115)
                if s == -2:
                    p.setPen(QPen(color, 1, Qt.PenStyle.DashLine))
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.drawRect(rect.adjusted(0.5, 0.5, -0.5, -0.5))
                else:
                    p.setPen(Qt.PenStyle.NoPen)
                    p.fillRect(rect, color)
        p.setPen(c.muted)
        start = self.profile.start if self.profile else 0
        marks = max(1, n // 6)
        for i in range(0, n, marks):
            w = self.columns[i][0]
            at = spark.span_text(w.start - start) if w.start and start else str(i)
            x = plot.left() + slot * (i + 0.5)
            p.drawText(QRectF(x - 40, plot.bottom() + 4, 80, 16), Qt.AlignmentFlag.AlignCenter, at)
        p.drawText(QPointF(self.LEFT, 16), "each minute's time, colours as above; click a minute to see only it")

    def mouseMoveEvent(self, event) -> None:
        i = self._slot(event.position().x(), self._plot())
        if i != self.hover:
            self.hover = i
            self.update()
        if i < 0:
            QToolTip.hideText()
            return
        w, stack = self.columns[i]
        start = self.profile.start if self.profile else 0
        at = spark.span_text(w.start - start) if w.start and start else "?"
        lines = [
            f"Minute {w.id}, at {at}: TPS {w.tps:.1f}, median tick {w.mspt_median:.1f} ms, slowest {w.mspt_max:.0f} ms"
        ]
        lines += [f"  {label} {v:.1f}%" for label, v, _ in reversed(stack) if v >= 0.05]
        lines.append("Click: back to all minutes" if w.id in self.selected else "Click: only this minute")
        QToolTip.showText(event.globalPosition().toPoint(), "\n".join(lines), self)

    def leaveEvent(self, event) -> None:
        self.hover = -1
        self.update()

    def mousePressEvent(self, event) -> None:
        i = self._slot(event.position().x(), self._plot())
        if i >= 0:
            wid = self.columns[i][0].id
            self.picked.emit(None if self.selected == {wid} else wid)


class SlowTickChart(QWidget):
    """SparkNH's slowest ticks on the profile's time line, log scale, over bands for its minutes: when the slow ticks
    came, and whether they bunch up. A click on a minute's band emits its id (None when it was the one already
    picked); a click on a tick emits it in tick_picked, a double-click in tick_opened."""

    picked = Signal(object)
    tick_picked = Signal(object)
    tick_opened = Signal(object)
    LEFT, BOTTOM, TOP, RIGHT = 56, 22, 24, 10

    def __init__(self, ink_of: Callable[[], Ink]) -> None:
        super().__init__()
        self.ink_of = ink_of
        self.profile: spark.Profile | None = None
        self.ticks: list[spark.SlowTick] = []
        self.bands: list[tuple[int, float, float]] = []  # window id, start and end in ms since the profile started
        self.selected: set[int] = set()
        self.hover: spark.SlowTick | int | None = None  # a tick, or a minute's id
        self.marked: spark.SlowTick | None = None  # the one selected in the table
        self.setMouseTracking(True)
        self.setMinimumHeight(200)

    def set_profile(self, profile: spark.Profile | None, selected: list[int] | None) -> None:
        self.profile = profile
        st = profile.slow_ticks if profile else None
        self.ticks = list(st.listed) if st else []
        self.bands = []
        if profile and profile.start:
            for w in profile.windows:
                if w.ticks and w.start:
                    start = w.start - profile.start
                    self.bands.append((w.id, start, start + (w.duration or 60_000)))
        self.selected = set(selected or ())
        self.marked = None
        self.update()

    def mark(self, start: int | None) -> None:
        """Ring the tick that started at `start` (ms since the profile started); None: none."""
        self.marked = next((t for t in self.ticks if t.start == start), None) if start is not None else None
        self.update()

    def _span(self) -> float:
        ends = [b[2] for b in self.bands] + [t.start + t.duration for t in self.ticks]
        p = self.profile
        if p and p.end and p.start:
            ends.append(p.end - p.start)
        return max(ends, default=60_000) or 60_000

    def _range(self) -> tuple[float, float]:
        st = self.profile.slow_ticks if self.profile else None
        lo = st.threshold if st else 50.0
        hi = max((t.duration for t in self.ticks), default=lo * 4)
        return lo, max(hi * 1.3, lo * 4)

    def _plot(self) -> QRectF:
        width, height = self.width() - self.LEFT - self.RIGHT, self.height() - self.TOP - self.BOTTOM
        return QRectF(self.LEFT, self.TOP, width, height)

    def _x(self, ms: float, plot: QRectF) -> float:
        return plot.left() + ms / self._span() * plot.width()

    def _y(self, ms: float, plot: QRectF) -> float:
        lo, hi = self._range()
        t = (math.log10(max(ms, lo)) - math.log10(lo)) / (math.log10(hi) - math.log10(lo))
        return plot.bottom() - t * plot.height()

    @staticmethod
    def mostly_gc(t: spark.SlowTick) -> bool:
        return t.gc * 2 >= t.duration

    def paintEvent(self, event) -> None:
        c = self.ink_of()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        plot = self._plot()
        if not self.ticks:
            p.setPen(c.muted)
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No slow tick in this profile")
            return
        small = p.font()
        small.setPointSizeF(small.pointSizeF() * 0.85)
        p.setFont(small)
        for i, (wid, start, end) in enumerate(self.bands):
            band = QColor(c.primary if wid in self.selected or self.hover == wid else c.muted)
            band.setAlpha(55 if wid in self.selected else 35 if self.hover == wid else 18 if i % 2 == 0 else 0)
            p.fillRect(
                QRectF(self._x(start, plot), plot.top(), self._x(end, plot) - self._x(start, plot), plot.height()), band
            )
        lo, hi = self._range()
        grid = QColor(c.muted)
        grid.setAlpha(60)
        drawn: list[float] = []
        for ms in (lo, 1000, 100, 10000, 500, 5000, 200, 2000, 20000, 50000):  # most useful first
            y = self._y(ms, plot)
            if not lo <= ms <= hi or any(abs(y - d) < 18 for d in drawn):
                continue
            drawn.append(y)
            second = ms == 1000
            p.setPen(QPen(c.fg if second else grid, 1, Qt.PenStyle.DashLine if second else Qt.PenStyle.SolidLine))
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            p.setPen(c.muted)
            label = f"{ms / 1000:g} s" if ms >= 1000 else f"{ms:g} ms"
            right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            p.drawText(QRectF(0, y - 8, self.LEFT - 6, 16), right, label)
        for t in sorted(self.ticks, key=lambda t: t.duration):  # the longest drawn last, on top
            x, y = self._x(t.start, plot), self._y(t.duration, plot)
            color = QColor(c.series(2) if self.mostly_gc(t) else c.bad if t.duration >= 1000 else c.primary)
            if self.selected and spark.window_at(self.profile, t.start) not in self.selected:
                color.setAlpha(70)
            p.setPen(QPen(color, 1.5))
            p.drawLine(QPointF(x, plot.bottom()), QPointF(x, y))
            p.setBrush(color)
            p.drawEllipse(QPointF(x, y), 4 if t is self.hover else 2.5, 4 if t is self.hover else 2.5)
        p.setBrush(Qt.BrushStyle.NoBrush)
        if (t := self.marked) is not None:
            p.setPen(QPen(c.fg, 1.5))
            p.drawEllipse(QPointF(self._x(t.start, plot), self._y(t.duration, plot)), 7, 7)
        p.setPen(c.muted)
        for wid, start, end in self.bands:
            if self._x(end, plot) - self._x(start, plot) >= 24:
                where = QRectF(self._x(start, plot), plot.bottom() + 4, self._x(end, plot) - self._x(start, plot), 16)
                p.drawText(where, Qt.AlignmentFlag.AlignCenter, f"minute {wid}" if where.width() >= 70 else str(wid))
        self._legend(p, c)

    def _legend(self, p: QPainter, c: Ink) -> None:
        x = float(self.LEFT)
        metrics = p.fontMetrics()
        for color, text in ((c.primary, "a slow tick"), (c.bad, "1 s or more"), (c.series(2), "mostly GC")):
            p.setBrush(color)
            p.setPen(Qt.PenStyle.NoPen)
            p.drawEllipse(QPointF(x + 4, 12), 4, 4)
            p.setPen(c.muted)
            p.drawText(QPointF(x + 14, 16), text)
            x += 14 + metrics.horizontalAdvance(text) + 18
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawText(QPointF(x, 16), "click a tick to find it below; bands: the minutes, click one to see only it")

    def _at(self, pos: QPointF) -> spark.SlowTick | int | None:
        plot = self._plot()
        if not plot.adjusted(-6, -6, 6, 6).contains(pos):
            return None
        near = [
            (abs(self._x(t.start, plot) - pos.x()) + abs(self._y(t.duration, plot) - pos.y()) / 4, t)
            for t in self.ticks
            if abs(self._x(t.start, plot) - pos.x()) <= 5 and pos.y() >= self._y(t.duration, plot) - 6
        ]
        if near:
            return min(near, key=lambda n: n[0])[1]
        ms = (pos.x() - plot.left()) / plot.width() * self._span()
        return next((wid for wid, start, end in self.bands if start <= ms < end), None)

    def mouseMoveEvent(self, event) -> None:
        found = self._at(event.position())
        if found != self.hover:
            self.hover = found
            self.update()
        if found is None:
            QToolTip.hideText()
            return
        if isinstance(found, spark.SlowTick):
            tip = f"{found.duration:.0f} ms at {spark.span_text(found.start)}"
            tip += f", GC {found.gc} ms of it" if found.gc else ", no GC pause"
            if details := spark.tick_details_text(found):
                tip += "\n" + details
            tip += "\nClick: find it in the table; double-click: its calls (or its minute)"
            QToolTip.showText(event.globalPosition().toPoint(), tip, self)
            return
        else:
            wid = found
            mine = [t for t in self.ticks if spark.window_at(self.profile, t.start) == wid]
            tip = f"Minute {wid}: {len(mine)} of the listed slow ticks"
            if mine:
                tip += f", the slowest {max(t.duration for t in mine):.0f} ms"
        if wid:
            tip += "\n" + ("Click: back to all minutes" if self.selected == {wid} else f"Click: only minute {wid}")
        QToolTip.showText(event.globalPosition().toPoint(), tip, self)

    def leaveEvent(self, event) -> None:
        self.hover = None
        self.update()

    def mousePressEvent(self, event) -> None:
        found = self._at(event.position())
        if isinstance(found, spark.SlowTick):
            self.tick_picked.emit(found)
        elif found:
            self.picked.emit(None if self.selected == {found} else found)

    def mouseDoubleClickEvent(self, event) -> None:
        found = self._at(event.position())
        if isinstance(found, spark.SlowTick):
            self.tick_opened.emit(found)
        else:
            self.mousePressEvent(event)


class BarDelegate(QStyledItemDelegate):
    """Cells with a share (BAR_ROLE) get a bar behind their text; HEAT_ROLE, MOD_ROLE and MUTED_ROLE colour it."""

    def __init__(self, parent, ink_of: Callable[[], Ink]) -> None:
        super().__init__(parent)
        self.ink_of = ink_of
        self._ink: Ink | None = None
        self._text: dict[str, QColor] = {}

    def colors(self) -> tuple[Ink, dict[str, QColor]]:
        """The theme's colours, and the text colours made readable on it (worked out once per theme)."""
        c = self.ink_of()
        if c is not self._ink:
            self._ink = c
            self._text = {"bad": c.readable(c.bad), "warn": c.readable(c.warn)}
            self._text |= {f"mod{i}": c.readable(c.series(slot)) for i, slot in enumerate(MOD_SLOTS)}
        return c, self._text

    def initStyleOption(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> None:
        super().initStyleOption(option, index)
        share, slot, muted = index.data(HEAT_ROLE), index.data(MOD_ROLE), index.data(MUTED_ROLE)
        if share is None and slot is None and not muted:
            return
        c, text = self.colors()
        color = None
        if share is not None:
            level = heat_level(share)
            color = text[level] if level else c.muted if share < 0.01 else None
        if slot is not None:
            color = text[f"mod{slot % len(MOD_SLOTS)}"]
        if muted:
            color = c.muted
        if color is not None:
            option.palette.setColor(QPalette.ColorRole.Text, color)

    BAR = 52  # the bar's width: the same on every row, beside the number rather than under it

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        size = super().sizeHint(option, index)
        size.setWidth(size.width() + 6)  # the Windows 11 style pads text more when painting: it would be cut short
        if index.data(BAR_ROLE) is not None:
            size.setWidth(size.width() + self.BAR + 10)
        badge = index.data(FOLDED_ROLE)
        if badge:
            size.setWidth(size.width() + option.fontMetrics.horizontalAdvance(badge) + 24)
        return size

    def paint(self, painter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> None:
        badge = index.data(FOLDED_ROLE)
        if badge:
            self._paint_badge(painter, option, index, badge)
            return
        share = index.data(BAR_ROLE)
        if share is not None:
            c, _ = self.colors()
            level = heat_level(index.data(HEAT_ROLE) or 0.0)
            fill = QColor({"bad": c.bad, "warn": c.warn}.get(level, c.muted))
            fill.setAlpha(200 if level else 140)
            track = QColor(c.muted)
            track.setAlpha(40)
            rect = QRectF(option.rect.left() + 5, option.rect.center().y() - 3, self.BAR, 6)
            super().paint(painter, option, index)
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(track)
            painter.drawRoundedRect(rect, 3, 3)
            if share > 0:
                rect.setWidth(max(2.0, self.BAR * min(1.0, float(share))))
                painter.setBrush(fill)
                painter.drawRoundedRect(rect, 3, 3)
            painter.restore()
            return
        super().paint(painter, option, index)

    def _paint_badge(self, painter, option: QStyleOptionViewItem, index, badge: str) -> None:
        """The cell's text, and a pill at its right end saying what was folded into the row."""
        c, _ = self.colors()
        metrics = option.fontMetrics
        width, height = metrics.horizontalAdvance(badge) + 14, metrics.height() + 2
        pill = QRectF(option.rect.right() - width - 4, option.rect.center().y() - height / 2 + 0.5, width, height)
        text = QStyleOptionViewItem(option)
        text.rect.setRight(int(pill.left()) - 6)
        super().paint(painter, text, index)
        painter.save()
        if option.state & QStyle.StateFlag.State_Selected:
            gap = option.rect.adjusted(text.rect.right() - option.rect.right() + 1, 0, 0, 0)
            painter.fillRect(gap, option.palette.highlight())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        fill = QColor(c.primary)
        fill.setAlpha(120)
        painter.setPen(QPen(c.primary, 1))
        painter.setBrush(fill)
        painter.drawRoundedRect(pill, height / 2, height / 2)
        painter.setPen(c.fg)
        painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, badge)
        painter.restore()


def heat_level(share: float) -> str:
    """A share of the thread that should be looked at: "bad" from 10%, "warn" from 5%, else ""."""
    return "bad" if share >= 0.10 else "warn" if share >= 0.05 else ""


# --- the call tree ------------------------------------------------------------------------------------


class _Node:
    """A row: a run of frames that pass (almost) all their time down to one child, shown as one line."""

    __slots__ = ("chain", "parent", "row", "kids")

    def __init__(self, chain: list[spark.Merged], parent: "_Node | None", row: int) -> None:
        self.chain, self.parent, self.row = chain, parent, row
        self.kids: list[_Node] | None = None


class CallTreeModel(QAbstractItemModel):
    """spark's merged call tree (what is called, or who calls) with folded runs and lazily made rows."""

    COLUMNS = ("Method", "Total", "Time", "Own", "Mod")
    MIN_SHARE = 0.0005  # of the thread: smaller branches are left out

    def __init__(self, top: spark.Merged, view: spark.View, up: bool, mod_slots: dict[str, int] | None = None) -> None:
        super().__init__()
        self.view, self.up = view, up
        self.mod_slots = mod_slots or {}
        self.whole = view.whole
        self.limit = view.whole * self.MIN_SHARE
        self._mods: dict[str, str] = {}
        self.root = _Node([top], None, 0)

    # what a row is

    def mod(self, key: str) -> str:
        if key not in self._mods:
            self._mods[key] = self.view.mod(key)
        return self._mods[key]

    def _fold(self, start: spark.Merged) -> list[spark.Merged]:
        chain = [start]
        while True:
            kids = [c for c in chain[-1].children.values() if c.total >= self.limit]
            if len(kids) != 1 or (not self.up and kids[0].total < 0.97 * chain[-1].total):
                return chain
            chain.append(kids[0])

    def kids(self, node: _Node) -> list[_Node]:
        if node.kids is None:
            found = [c for c in node.chain[-1].children.values() if c.total >= self.limit]
            found.sort(key=lambda c: -c.total)
            node.kids = [_Node(self._fold(m), node, i) for i, m in enumerate(found)]
        return node.kids

    def node(self, index: QModelIndex) -> _Node:
        return index.internalPointer() if index.isValid() else self.root

    def key(self, index: QModelIndex) -> str:
        return self.node(index).chain[-1].key

    def starts_mod(self, node: _Node) -> str:
        """The mod whose code starts on this row, if one does."""
        above = self.mod(node.parent.chain[-1].key) if node.parent and node.parent is not self.root else ""
        for m in node.chain:
            owner = self.mod(m.key)
            if owner not in spark.NOT_MODS and owner != above:
                return owner
            above = owner
        return ""

    def label(self, node: _Node) -> str:
        names = [spark.short_name(m.key) for m in node.chain]
        sep = " < " if self.up else " > "
        if len(names) > 3:
            names = [names[0], f"... {len(names) - 2} frames ...", names[-1]]
        mod = self.starts_mod(node)
        tag = f"[{mod.replace(' (package)', '?')}] " if mod else ""
        return tag + sep.join(names)

    def own(self, node: _Node) -> float:
        last = node.chain[-1]
        return max(0.0, last.total - sum(c.total for c in last.children.values()))

    # the Qt model

    def index(self, row: int, column: int, parent: QModelIndex | QPersistentModelIndex = NO_INDEX) -> QModelIndex:
        kids = self.kids(self.node(parent))
        if 0 <= row < len(kids):
            return self.createIndex(row, column, kids[row])
        return QModelIndex()

    def parent(self, index: QModelIndex | QPersistentModelIndex = NO_INDEX):  # type: ignore[override]
        if not index.isValid():
            return QModelIndex()
        up = index.internalPointer().parent
        if up is None or up is self.root:
            return QModelIndex()
        return self.createIndex(up.row, 0, up)

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = NO_INDEX) -> int:
        if parent.isValid() and parent.column() != 0:
            return 0
        return len(self.kids(self.node(parent)))

    def hasChildren(self, parent: QModelIndex | QPersistentModelIndex = NO_INDEX) -> bool:
        if parent.isValid() and parent.column() != 0:
            return False
        last = self.node(parent).chain[-1]
        return any(c.total >= self.limit for c in last.children.values())

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = NO_INDEX) -> int:
        return len(self.COLUMNS)

    def headerData(self, section: int, orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.COLUMNS[section]
        return None

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        node: _Node = index.internalPointer()
        col, last = index.column(), node.chain[-1]
        if role == Qt.ItemDataRole.DisplayRole:
            if col == 0:
                return self.label(node)
            if col == 1:
                return f"{100 * last.total / self.whole:.1f}%"
            if col == 2:
                return spark.amount(self.view.profile, last.total)
            if col == 3:
                own = self.own(node)
                return f"{100 * own / self.whole:.1f}%" if not self.up and own >= self.limit else ""
            return self.mod(last.key).replace(" (package)", "?")
        if role == BAR_ROLE and col == 1:
            return last.total / self.whole
        if role == HEAT_ROLE and col == 1:  # Minecraft's own frames near the top hold everything: no heat there
            muted = self.mod(last.key) in spark.NOT_MODS and not self.starts_mod(node)
            return None if muted else last.total / self.whole
        if role == HEAT_ROLE and col == 3 and not self.up:
            return self.own(node) / self.whole
        if role == MOD_ROLE and col == 4:
            return self.mod_slots.get(self.mod(last.key))
        if role == MUTED_ROLE and col in (0, 4):
            return self.mod(last.key) in spark.NOT_MODS and not self.starts_mod(node)
        if role == FOLDED_ROLE and col == 0:
            deep = max(m.recursion for m in node.chain)
            return f"↻ recursion folded: {deep} deep" if deep else None
        if role == Qt.ItemDataRole.ToolTipRole and col == 0:
            tip = ("\n< " if self.up else "\n> ").join(m.key for m in node.chain)
            for m in node.chain:
                if m.recursion:
                    tip += (
                        f"\n\n↻ {spark.short_name(m.key)} calls itself {m.recursion} calls deep. Those inner calls are "
                        "folded into this row: what they call is listed under it, and their time is counted once."
                    )
            return tip
        if role == Qt.ItemDataRole.FontRole and col == 0 and self.starts_mod(node):
            font = QFont()
            font.setBold(True)
            return font
        if role == Qt.ItemDataRole.TextAlignmentRole and col in (1, 2, 3):
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return None


def expand_hot(tree, model: CallTreeModel, share: float = 0.05, budget: int = 150) -> None:
    """Open the branches that hold at least `share` of the thread, breadth first, up to `budget` rows."""
    queue, rows = [QModelIndex()], 0
    while queue and rows < budget:
        parent = queue.pop(0)
        for row in range(model.rowCount(parent)):
            index = model.index(row, 0, parent)
            rows += 1
            if model.node(index).chain[-1].total >= model.whole * share and model.hasChildren(index):
                tree.expand(index)
                queue.append(index)


class ReportHighlighter(QSyntaxHighlighter):
    """Colours in the text report: headings, findings, mod tags, and the shares that matter."""

    _PCT = re.compile(r"(?<![\w.])(\d{1,3}\.\d)%")
    _TAG = re.compile(r"\[[^\]\s][^\]]*\](?= )")
    _OWN = re.compile(r"\(own [\d.]+%\)")

    def __init__(self, document, ink_of: Callable[[], Ink]) -> None:
        super().__init__(document)
        self.ink_of = ink_of

    @staticmethod
    def _fmt(color: QColor, bold: bool = False) -> QTextCharFormat:
        f = QTextCharFormat()
        f.setForeground(color)
        if bold:
            f.setFontWeight(QFont.Weight.Bold)
        return f

    def _share(self, c: Ink, match: re.Match, start: int) -> None:
        """Own time: 10% or more stands out, 30% or more is most of the work."""
        share = float(match[1])
        color = c.readable(c.bad) if share >= 30 else c.readable(c.warn) if share >= 10 else None
        if color is not None:
            self.setFormat(start + match.start(), match.end() - match.start(), self._fmt(color, True))

    def highlightBlock(self, text: str) -> None:
        c = self.ink_of()
        if text.startswith("#"):
            self.setFormat(0, len(text), self._fmt(c.readable(c.primary), True))
            # a section of own shares: time, allocation or lock waiting
            self.setCurrentBlockState(1 if re.search(r"\bown\b", text, re.IGNORECASE) else 0)
            return
        self.setCurrentBlockState(max(0, self.previousBlockState()))
        for marker, color in (("[warn]", c.readable(c.warn)), ("[info]", c.muted)):
            if text.startswith(marker):
                self.setFormat(0, len(marker), self._fmt(color, True))
                return
        for m in self._TAG.finditer(text):
            self.setFormat(m.start(), m.end() - m.start(), self._fmt(c.readable(c.series(0)), True))
        for m in self._OWN.finditer(text):
            self.setFormat(m.start(), m.end() - m.start(), self._fmt(c.muted))
            inner = self._PCT.search(m[0])
            if inner:
                self._share(c, inner, m.start())
        if self.currentBlockState() == 1:
            first = self._PCT.match(text.lstrip())
            if first:
                self._share(c, first, len(text) - len(text.lstrip()))
