"""The desktop spark window: a spark profile as an overview, browsable tables and call trees, and the text report
you copy for an LLM.

The text report is the one `sparknh-reader summary` prints, read line by line with the same parsing.
"""

import asyncio
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html import escape
from pathlib import Path

from PySide6.QtCore import QEvent, QSortFilterProxyModel, Qt, QTimer
from PySide6.QtGui import QFontDatabase, QPalette, QStandardItem, QStandardItemModel, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableView,
    QTabWidget,
    QToolButton,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from .. import spark
from ..spark import method_on_line, saved_profiles, when_text, window_on_line
from . import theme as themes
from .host import Host
from .widgets import (
    BAD,
    BAR_ROLE,
    HEAT_ROLE,
    MOD_ROLE,
    MOD_SLOTS,
    MUTED_ROLE,
    OK,
    SERIES,
    SORT_ROLE,
    WARN,
    BarDelegate,
    CallTreeModel,
    Card,
    CardGrid,
    Findings,
    Ink,
    MinuteParts,
    PartsBar,
    ReportHighlighter,
    SlowTickChart,
    expand_hot,
    ink,
)

SAVED_COLUMNS = ["Profile", "Kind", "Recorded", "Downloaded", ""]
DELETE_COLUMN = 4  # the cross that deletes a saved file
TP_HINT = "Double click a chunk: copy a /tp command to it"
FORCED_COLUMN = "Kept loaded by"  # the mods whose chunk loading tickets force the chunk
TICK_COLUMNS = ["ms", "At", "Minute", "GC ms"]
# SparkNH data version 3: what each tick did, measured
TICK_DETAIL_COLUMNS = ["Slowest world (ms)", "Outside ms", "Chunk loads", "Save"]
TICK_TREE_COLUMN = "Call tree"  # SparkNH 3: the slowest ticks have their own call tree
# {calls}, {callers}, {summary} and {copy} are the host's keys for them (keys.ACTIONS).
HINTS = {
    "overview": "Click a minute in the chart to show only that minute in every tab   {copy}: copy the report for an"
    " LLM",
    "calls": "{calls}: what the method calls   {callers}: who calls it   right click for more   Esc: whole thread",
    "methods": "Double click: what the method calls   right click: who calls it   type to filter",
    "mods": "Own time: time in the mod's own code, library calls it makes included. Double click: its methods",
    "entities": f"Click a type or a world: only its chunks (click it again: all)   {TP_HINT}",
    "tiles": "Ticking: updated every tick; only the busiest types and chunks are recorded   Click a type or a world:"
    f" only its chunks   {TP_HINT}",
    "loads": f"Causes are sampled: not every load has one   Click a world or a cause: only its chunks   {TP_HINT}",
    "forced": f"Forge chunk loading tickets   Click a mod's row: only its chunks (click it again: all)   {TP_HINT}",
    "ticks": "spark keeps call trees per minute, not per tick: click a minute in the chart, or double click a row,"
    " to see only that minute in every tab",
    "heap": "Compare with another heap summary to see what grows   Arrays count for their element type per mod",
    "report": "Enter, double click or {calls} on a method: what it calls   {callers}: who calls it   Enter on a minute:"
    " only that minute   Esc or Backspace: back   {summary}: summary   {copy}: copy for an LLM",
}


def _plain(event) -> bool:
    """No modifier but Shift (letters keep their case: f and F are different keys)."""
    mods = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
    return mods in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ShiftModifier)


@dataclass
class Digest:
    """What the tabs show for one thread and set of minutes, worked out off the Qt thread."""

    view: spark.View | None  # None for a health report: it has no threads
    findings: list[spark.Finding]
    parts: dict[str, tuple[float, dict[str, float]]]
    methods: list[tuple[str, str, float, float]]  # key, mod, own, total
    mods: list[tuple[str, float, str]]  # mod, own, its method with the most own time
    tree: spark.Merged | None
    mod_slots: dict[str, int] = field(default_factory=dict)  # the busiest mods' colours: mod -> SERIES slot
    minutes: list[dict[str, float]] = field(default_factory=list)  # spark.parts_by_window: every minute, picked or not


def digest(p: spark.Profile, thread: str | None, windows: list[int] | None, fold: bool = True) -> Digest:
    if not p.threads:
        return Digest(None, spark.findings(p, None), {}, [], [], None)
    view = spark.View.of(p, thread, windows)
    own, total = view.own_by_method(), view.total_by_method()
    owners: dict[str, str] = {}

    def mod(key: str) -> str:
        if key not in owners:
            owners[key] = view.mod(key)
        return owners[key]

    methods = [(k, mod(k), own.get(k, 0.0), t) for k, t in total.items() if t > 0]
    # Own time listed under what it waits for (or a native frame with its Java caller): rows of their own.
    for label, mine in own.items():
        if label not in total and mine > 0:
            owner = spark.IDLE if label in spark.IDLE_LABELS else mod(view.drill_key(label))
            methods.append((label, owner, mine, mine))
    top: dict[str, tuple[str, float]] = {}
    for key, owner, mine, _ in methods:
        if mine > top.get(owner, ("", 0.0))[1]:
            top[owner] = (key, mine)
    by_mod = sorted(view.own_by_package().items(), key=lambda kv: -kv[1])
    mods = [(m, v, top.get(m, ("", 0))[0]) for m, v in by_mod if v > 0]
    tree = spark.callees(view, list(view.thread.roots), fold)
    busiest = [m for m, _, _ in mods if m not in spark.NOT_MODS][: len(MOD_SLOTS)]
    slots = {m: i for i, m in enumerate(busiest)}
    found = spark.findings(p, view)
    return Digest(view, found, spark.tick_parts(view), methods, mods, tree, slots, spark.parts_by_window(view))


TAGS_ROLE = Qt.ItemDataRole.UserRole + 20  # a row's tags (kind, value), first cell: what a Breakdown filters on


def _tagged(row: list[QStandardItem], *tags: tuple[str, str]) -> list[QStandardItem]:
    row[0].setData(frozenset(tags), TAGS_ROLE)
    return row


def _level(value: float, warn: float, bad: float) -> float | None:
    """A count as the heat the delegate colours: orange from warn, red from bad, plain below."""
    return 0.10 if value >= bad else 0.05 if value >= warn else None


def _world_slots(weights: dict[str, float]) -> dict[str, int]:
    """The busiest worlds' colours (as mods get theirs), the same in every table of a tab."""
    busiest = sorted((w for w, v in weights.items() if v), key=lambda w: -weights[w])[: len(MOD_SLOTS)]
    return {w: i for i, w in enumerate(busiest)}


def _item(
    text: str, sort: object = None, bar: float | None = None, data: object = None, tip: str = "",
    heat: float | None = None, slot: int | None = None, muted: bool = False,
) -> QStandardItem:  # fmt: skip
    """A table cell; heat (a share of the thread), slot (a mod's colour) and muted colour its text."""
    item = QStandardItem(text)
    item.setEditable(False)
    if heat is not None:
        item.setData(heat, HEAT_ROLE)
    if slot is not None:
        item.setData(slot, MOD_ROLE)
    if muted:
        item.setData(True, MUTED_ROLE)
    item.setData(text.lower() if sort is None else sort, SORT_ROLE)
    if bar is not None:
        item.setData(bar, BAR_ROLE)
    if data is not None:
        item.setData(data, Qt.ItemDataRole.UserRole)
    if tip:
        item.setToolTip(tip)
    if isinstance(sort, (int, float)):
        item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
    return item


class TagFilter(QSortFilterProxyModel):
    """The text filter, and rows whose first cell's TAGS_ROLE holds every tag `required` asks for."""

    def __init__(self) -> None:
        super().__init__()
        self.required: frozenset = frozenset()

    def require(self, tags: frozenset) -> None:
        if hasattr(self, "beginFilterChange"):  # Qt 6.9 and later; invalidateFilter is deprecated there
            self.beginFilterChange()
            self.required = tags
            self.endFilterChange(QSortFilterProxyModel.Direction.Rows)
        else:
            self.required = tags
            self.invalidateFilter()

    def filterAcceptsRow(self, row: int, parent) -> bool:  # type: ignore[override]
        if self.required:
            tags = self.sourceModel().index(row, 0, parent).data(TAGS_ROLE) or frozenset()
            if not self.required <= tags:
                return False
        return super().filterAcceptsRow(row, parent)


class Table(QTableView):
    """A sortable, filterable table of QStandardItems, numbers sorted as numbers."""

    def __init__(self, columns: list[str], ink_of: Callable[[], Ink]) -> None:
        super().__init__()
        self.model_ = QStandardItemModel(0, len(columns))
        self.model_.setHorizontalHeaderLabels(columns)
        self.proxy = TagFilter()
        self.proxy.setSourceModel(self.model_)
        self.proxy.setSortRole(SORT_ROLE)
        self.proxy.setFilterKeyColumn(-1)
        self.proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.setModel(self.proxy)
        self.setItemDelegate(BarDelegate(self, ink_of))
        self.setSortingEnabled(True)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(self.fontMetrics().height() + 8)
        self.horizontalHeader().setHighlightSections(False)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._spread: dict[int, int] = {}  # column -> its width before sharing out the rest, when spread
        self._flex: list[int] = []

    def fill(
        self, rows: list[list[QStandardItem]], sort_column: int, stretch: int = 0, wide: int = -1,
        columns: list[str] | None = None,
    ) -> None:  # fmt: skip
        """`stretch` takes the width left; `wide` starts wide but can be sized by hand (long method names).
        `columns` replaces the headers (and their number)."""
        self._spread = {}
        self.setSortingEnabled(False)
        self.model_.removeRows(0, self.model_.rowCount())
        if columns is not None:
            self.model_.setColumnCount(len(columns))
            self.model_.setHorizontalHeaderLabels(columns)
        for row in rows:
            self.model_.appendRow(row)
        self.setSortingEnabled(True)
        self.sortByColumn(sort_column, Qt.SortOrder.DescendingOrder)
        header = self.horizontalHeader()
        for col in range(self.model_.columnCount()):
            mode = QHeaderView.ResizeMode.Stretch if col == stretch else QHeaderView.ResizeMode.ResizeToContents
            if col == wide:
                mode = QHeaderView.ResizeMode.Interactive
            header.setSectionResizeMode(col, mode)
        if wide >= 0 and not self.isColumnHidden(wide):
            self.setColumnWidth(wide, max(320, min(self.sizeHintForColumn(wide) + 16, self.width() // 2)))

    def spread(self, flex: dict[int, int] | None = None, caps: dict[int, int] | None = None) -> None:
        """Columns as wide as their content (or their cap), the width left shared out: among the `flex` columns if
        given (column -> the width it keeps, its text elided below its content), else among all. Narrower than that,
        the table scrolls sideways. Kept up on resize until the next fill."""
        header, flex, caps = self.horizontalHeader(), flex or {}, caps or {}
        self._flex = [c for c in flex if not self.isColumnHidden(c)]
        self._spread = {}
        for c in range(self.model_.columnCount()):
            if self.isColumnHidden(c):
                continue
            width = max(self.sizeHintForColumn(c), header.sectionSizeHint(c))
            self._spread[c] = min(width, caps.get(c, width), flex.get(c, width))
            header.setSectionResizeMode(c, QHeaderView.ResizeMode.Interactive)
            if self.model_.rowCount():  # headers aligned as their numbers are, not centred over a wide column
                align = self.model_.item(0, c).textAlignment() | Qt.AlignmentFlag.AlignVCenter
                self.model_.setHeaderData(c, Qt.Orientation.Horizontal, align, Qt.ItemDataRole.TextAlignmentRole)
        self._respread()

    def _respread(self) -> None:
        if not self._spread:
            return
        share = self._flex or list(self._spread)
        left = max(0, self.viewport().width() - sum(self._spread.values()))
        for c, width in self._spread.items():
            more = left // len(share) + (left % len(share) if c == share[-1] else 0) if c in share else 0
            self.setColumnWidth(c, width + more)

    def viewportEvent(self, event) -> bool:  # type: ignore[override]
        if event.type() == QEvent.Type.Resize:
            self._respread()
        return super().viewportEvent(event)

    def cap(self, column: int, width: int) -> None:
        """Keep a column from growing past width (its text elided, the tooltip says it whole)."""
        if self.sizeHintForColumn(column) > width:
            self.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
            self.setColumnWidth(column, width)

    def data_at(self, row: int | None = None) -> object:
        index = self.currentIndex() if row is None else self.proxy.index(row, 0)
        return self.proxy.index(index.row(), 0).data(Qt.ItemDataRole.UserRole) if index.isValid() else None


class Breakdown(QWidget):
    """A tab of chunks: a summary line, titled summary tables on the left (as tall as each other), the chunks on the
    right. A click on a summary row shows only the chunks with its tags; a second click, or Show all, shows all."""

    def __init__(self, sides: list[tuple[str, Table]], chunks: Table, title: str, split: tuple[int, int] = (2, 3)):
        super().__init__()
        self.sides, self.chunks, self.title = sides, chunks, title
        self.picked: dict[int, frozenset] = {}  # side -> the tags of its picked row
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.hide()
        left = QSplitter(Qt.Orientation.Vertical)
        for n, (heading, table) in enumerate(sides):
            left.addWidget(self._section(_heading_small(heading), table))
            left.setStretchFactor(n, 1)
            table.clicked.connect(lambda index, n=n: self._pick(n, index))
        self.heading = _heading_small(title)
        self.show_all = QPushButton("Show all")
        self.show_all.clicked.connect(self.clear)
        self.show_all.hide()
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.addWidget(self.heading, 1)
        bar.addWidget(self.show_all)
        right = self._section(bar, chunks)
        panes = QSplitter()
        panes.addWidget(left)
        panes.addWidget(right)
        panes.setStretchFactor(0, split[0])
        panes.setStretchFactor(1, split[1])
        panes.setSizes([240 * split[0], 240 * split[1]])
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(self.summary)
        column.addWidget(panes, 1)

    @staticmethod
    def _section(top: "QWidget | QHBoxLayout", table: Table) -> QWidget:
        box = QWidget()
        column = QVBoxLayout(box)
        column.setContentsMargins(0, 4, 0, 0)
        column.setSpacing(4)
        if isinstance(top, QHBoxLayout):
            column.addLayout(top)
        else:
            column.addWidget(top)
        column.addWidget(table, 1)
        return box

    def say(self, text: str) -> None:
        self.summary.setText(text)
        self.summary.setVisible(bool(text))

    def clear(self) -> None:
        """All chunks again (after a fill, or Show all)."""
        self.picked.clear()
        for _, table in self.sides:
            table.clearSelection()
        self._apply()

    def _pick(self, side: int, index) -> None:
        tags = index.siblingAtColumn(0).data(TAGS_ROLE)
        if not tags:
            return
        if self.picked.get(side) == tags:
            del self.picked[side]
            self.sides[side][1].clearSelection()
        else:
            self.picked[side] = tags
        self._apply()

    def _apply(self) -> None:
        required = frozenset().union(*self.picked.values())
        self.chunks.proxy.require(required)
        if not required:
            self.heading.setText(self.title)
            self.show_all.hide()
            return
        names = " · ".join(value for tags in self.picked.values() for _, value in sorted(tags))
        shown, listed = self.chunks.proxy.rowCount(), self.chunks.model_.rowCount()
        self.heading.setText(f"{self.title}: {names} ({shown} of {listed})")
        self.show_all.show()


def _heading_small(text: str) -> QLabel:
    label = QLabel(text)
    font = label.font()
    font.setBold(True)
    label.setFont(font)
    return label


class Report(QPlainTextEdit):
    """The report, read only but with a keyboard cursor; keys and double clicks go to `on_key`."""

    def __init__(self, on_key: Callable[[int, str], bool]) -> None:
        super().__init__()
        self.on_key = on_key
        self.setReadOnly(True)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        flags = Qt.TextInteractionFlag.TextSelectableByMouse | Qt.TextInteractionFlag.TextSelectableByKeyboard
        self.setTextInteractionFlags(flags)

    def keyPressEvent(self, event) -> None:
        plain = _plain(event)
        if plain and self.on_key(event.key(), event.text()):
            return
        super().keyPressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        super().mouseDoubleClickEvent(event)
        self.on_key(Qt.Key.Key_Return, "")

    def line(self) -> str:
        return self.textCursor().block().text()

    def row(self) -> int:
        return self.textCursor().blockNumber()

    def show_text(self, text: str, row: int) -> None:
        self.setPlainText(text)
        block = self.document().findBlockByNumber(min(row, self.document().blockCount() - 1))
        self.setTextCursor(QTextCursor(block))
        if row:
            self.centerCursor()


class CallTree(QTreeView):
    """The call tree; t and c ask what the method on the current row calls, or who calls it.

    The method column fills the view, and grows past it (with a scroll bar) so that deep rows keep their name, up to
    MAX_TEXT of it; a longer name is cut on the left, so the method the row opens stays in view."""

    MAX_TEXT = 640

    def __init__(self, on_key: Callable[[str], bool]) -> None:
        super().__init__()
        self.on_key = on_key
        self.dragged = 0  # the method column's width as last dragged, a floor for fit
        self._fitting = False
        self._fit_timer = QTimer(self, singleShot=True, interval=0, timeout=self.fit)  # once for many expansions
        self.setUniformRowHeights(True)
        self.setAlternatingRowColors(True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.setTextElideMode(Qt.TextElideMode.ElideLeft)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        header = self.header()
        header.setStretchLastSection(False)
        header.sectionResized.connect(self._resized)
        self.expanded.connect(self._fit_later)
        self.collapsed.connect(self._fit_later)

    def setModel(self, model) -> None:  # type: ignore[override]
        super().setModel(model)
        header = self.header()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        for col in range(1, header.count()):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self._fit_later()

    def _fit_later(self, *_) -> None:
        self._fit_timer.start()  # also after the other columns have taken their new widths

    def fit(self) -> None:
        model, header = self.model(), self.header()
        if model is None or not header.count():
            return
        need, levels, index = 0, {}, model.index(0, 0)
        while index.isValid():  # the rows shown, each at its depth: where its name would end
            parent = index.parent()
            level = levels[parent.internalId()] + 1 if parent.isValid() else 1
            if self.isExpanded(index):
                levels[index.internalId()] = level
            name = min(self.sizeHintForIndex(index).width(), self.MAX_TEXT)
            need = max(need, level * self.indentation() + name + 8)
            index = self.indexBelow(index)
        others = sum(header.sectionSize(col) for col in range(1, header.count()))
        width = max(self.viewport().width() - others, need, self.dragged)
        if width != header.sectionSize(0):
            self._fitting = True
            header.resizeSection(0, width)
            self._fitting = False

    def _resized(self, col: int, _old: int, new: int) -> None:
        if col == 0 and not self._fitting:
            self.dragged = new
        elif col and not self._fitting:
            self._fit_later()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self.fit()

    def scrollTo(self, index, hint=QAbstractItemView.ScrollHint.EnsureVisible) -> None:  # type: ignore[override]
        """Up and down as Qt does; sideways only when the row's name is out of view (Qt would go back to the left
        edge of the method column, wider than the view)."""
        bar = self.horizontalScrollBar()
        keep = bar.value()
        super().scrollTo(index, hint)
        bar.setValue(keep)
        if index.isValid():
            left = self.visualRect(index.siblingAtColumn(0)).left()  # where the row's name starts, in the viewport
            if left < 0 or left > self.viewport().width() - 120:
                bar.setValue(max(0, keep + left - 3 * self.indentation()))

    def collapse_below(self, index) -> None:
        model = self.model()
        for row in range(model.rowCount(index)):
            child = model.index(row, 0, index)
            if self.isExpanded(child):
                self.collapse_below(child)
        self.collapse(index)

    def keyPressEvent(self, event) -> None:
        text = event.text()
        plain = _plain(event)
        if plain and text and self.on_key(text):
            return
        super().keyPressEvent(event)


def _forced_item(forced: dict[tuple[str, int, int], list[str]], world: str, x: int, z: int) -> QStandardItem:
    """The mods whose chunk loading tickets keep a chunk (chunk coordinates) loaded, "" when none does."""
    return _item(", ".join(dict.fromkeys(forced.get((world, x, z), []))))


def _heading(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("title")  # the bigger, bold style of the main window's titles
    return label


def _ms(value: float) -> str:
    return f"{value / 1000:.1f} s" if value >= 1000 else f"{value:.0f} ms" if value >= 10 else f"{value:.1f} ms"


class SparkWindow(QWidget):
    """Load a profile, read its overview, browse where the time goes, and copy the text report for an LLM."""

    def __init__(self, host: Host) -> None:
        super().__init__(None, Qt.WindowType.Window)
        self.host = host  # its asyncio loop runs the downloads and reports
        self.setWindowTitle(f"spark profiles{host.title_suffix}")
        self.setWindowIcon(host.icon())
        self.resize(1280, 900)
        self.profile: spark.Profile | None = None
        self.heap: spark.Heap | None = None  # a heap summary instead of a profile
        self.other: tuple[spark.Heap, str] | None = None  # another heap summary it is compared with
        self.digest: Digest | None = None
        self.name_ = ""
        self.thread: str | None = None
        self.part_slots: dict[str, int] = {}  # the parts bar's colour of each kind of work it shows
        self.windows: list[int] | None = None
        self.method: str | None = None  # None: the summary
        self.up = False  # callers instead of callees
        self.text = ""
        self.history: list[tuple] = []  # earlier report views, for Esc: (method, up, windows, cursor row)
        self.focus: tuple[str, bool] | None = None  # the call tree tab: (method, callers) or the whole thread
        self._latest: dict[str, int] = {}  # per kind of background work, the number of its latest call

        self.source = QComboBox()
        self.source.setEditable(True)
        self.source.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.source.lineEdit().setPlaceholderText(
            "spark.lucko.me link (profile or heap summary), its code, or a downloaded file; or pick a saved one"
        )
        # The saved ones as a table in the popup; the box itself shows only the code (column 0).
        self.saved = QStandardItemModel(0, len(SAVED_COLUMNS))
        self.saved.setHorizontalHeaderLabels(SAVED_COLUMNS)
        self.source.setModel(self.saved)
        popup = QTableView()
        popup.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        popup.setShowGrid(False)
        popup.setWordWrap(False)
        popup.verticalHeader().hide()
        header = popup.horizontalHeader()
        header.setHighlightSections(False)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)  # over the cells
        self.source.setView(popup)
        # After the combo box's own filters, so these run first: a click on the cross must not pick the row.
        self.saved_view, self.saved_viewport = popup, popup.viewport()  # kept: the filter must not ask the combo box
        self.saved_viewport.installEventFilter(self)
        popup.installEventFilter(self)
        self._fill_saved()
        self.source.lineEdit().returnPressed.connect(self.load)
        load = QPushButton("Load")
        load.clicked.connect(self.load)
        top = QHBoxLayout()
        top.addWidget(self.source, 1)
        top.addWidget(load)
        self.settings_button: QToolButton | None = None
        if callable(getattr(host, "open_settings", None)):  # the standalone app; a host with its own settings has none
            self.settings_button = QToolButton()
            self.settings_button.setText("⚙")
            self.settings_button.setToolTip("Settings")
            self.settings_button.setAutoRaise(True)
            self.settings_button.clicked.connect(lambda: host.open_settings(self))
            top.addWidget(self.settings_button)

        self.threads = QComboBox()
        self.threads.setToolTip(
            "Whose calls the Call tree, Methods, Mods and the report show: a thread, or the slowest ticks' call trees."
            "\nThe Overview's cards always cover the whole game."
        )
        # Filled after the window is first shown: the default would keep the width it had while empty.
        self.threads.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.threads.currentIndexChanged.connect(self._thread_picked)
        self.default_thread = QPushButton()
        self.default_thread.clicked.connect(lambda: self.set_scope(thread=None))
        self.minute = QLabel("All minutes")
        self.all_minutes = QPushButton("Back to all minutes")
        self.all_minutes.clicked.connect(lambda: self.set_scope(windows=None))
        self.copy_button = QPushButton()
        self.copy_button.clicked.connect(self.copy)
        self.data_version = QLabel()
        self.data_version.setForegroundRole(QPalette.ColorRole.PlaceholderText)
        scope = QHBoxLayout()
        self.thread_label = QLabel("Calls of")
        scope.addWidget(self.thread_label)
        scope.addWidget(self.threads)
        scope.addWidget(self.default_thread)
        scope.addSpacing(16)
        scope.addWidget(self.minute)
        scope.addWidget(self.all_minutes)
        scope.addStretch(1)
        scope.addWidget(self.data_version)
        scope.addSpacing(8)
        scope.addWidget(self.copy_button)

        self.status = QLabel("Paste a spark link or code and press Enter, or pick a saved profile.")
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tab_keys: list[str] = []
        self._build_overview()
        self._build_calls()
        self._build_methods()
        self._build_mods()
        self._build_entities()
        self._build_tiles()
        self._build_forced()
        self._build_loads()
        self._build_ticks()
        self._build_heap()
        self._build_report()
        self.tabs.currentChanged.connect(self._tab_changed)
        self.hint = QLabel()
        self.hint.setEnabled(False)  # greyed, like the TUI's dim hints

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addLayout(scope)
        layout.addWidget(self.status)
        layout.addWidget(self.tabs, 1)
        layout.addWidget(self.hint)
        self._enable()
        self._show_keys()

    def ink(self) -> Ink:
        return ink(self, self.host.theme_name)

    # --- building the tabs

    def _add_tab(self, key: str, widget: QWidget, title: str) -> None:
        self.tab_keys.append(key)
        self.tabs.addTab(widget, title)

    def _build_overview(self) -> None:
        self.subtitle = QLabel()
        self.subtitle.setWordWrap(True)
        self.subtitle.setEnabled(False)
        self.cards = {key: Card(title, self.ink) for key, title in (
            ("tps", "TPS"), ("tick", "Tick time"), ("cpu", "CPU"),
            ("heap", "Memory"), ("gc", "GC pauses"), ("world", "World"),
        )}  # fmt: skip
        grid = CardGrid(list(self.cards.values()))
        self.findings = Findings(self.ink)
        self.parts_title = _heading("Where the server thread goes")
        self.parts = PartsBar(self.ink)
        self.timeline = MinuteParts(self.ink)
        self.timeline.picked.connect(lambda wid: self.set_scope(windows=None if wid is None else [wid]))
        self.timeline_title = _heading("Minute by minute")
        self.machine = QLabel()
        self.machine.setWordWrap(True)
        self.machine.setTextFormat(Qt.TextFormat.RichText)
        self.machine.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        page = QWidget()
        column = QVBoxLayout(page)
        column.setContentsMargins(12, 10, 12, 12)
        column.setSpacing(8)
        column.addWidget(self.subtitle)
        column.addWidget(grid)
        column.addWidget(_heading("Findings"))
        column.addWidget(self.findings)
        column.addWidget(self.parts_title)
        column.addWidget(self.parts)
        column.addWidget(self.timeline_title)
        column.addWidget(self.timeline)
        column.addWidget(_heading("Machine and Java"))
        column.addWidget(self.machine)
        column.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        self._add_tab("overview", scroll, "Overview")

    def _build_calls(self) -> None:
        self.find = QLineEdit()
        self.find.setPlaceholderText("A method, or part of its name; Enter: what it calls")
        self.find.returnPressed.connect(lambda: self._focus_find(False))
        calls = QPushButton("What it calls")
        calls.clicked.connect(lambda: self._focus_find(False))
        callers = QPushButton("Who calls it")
        callers.clicked.connect(lambda: self._focus_find(True))
        whole = QPushButton("Whole thread")
        whole.clicked.connect(lambda: self.show_tree(None))
        self.tree_title = QLabel()
        self.tree = CallTree(self._tree_key)
        self.tree.setItemDelegate(BarDelegate(self.tree, self.ink))
        self.tree.customContextMenuRequested.connect(self._tree_menu)
        row = QHBoxLayout()
        row.addWidget(self.find, 1)
        for button in (calls, callers, whole):
            row.addWidget(button)
        page = QWidget()
        column = QVBoxLayout(page)
        column.addLayout(row)
        column.addWidget(self.tree_title)
        column.addWidget(self.tree, 1)
        self._add_tab("calls", page, "Call tree")

    def _build_methods(self) -> None:
        self.methods_filter = QLineEdit()
        self.methods_filter.setPlaceholderText("Filter by method, class or mod")
        self.methods = Table(["Method", "Own", "Total", "Mod"], self.ink)
        self.methods_filter.textChanged.connect(self.methods.proxy.setFilterFixedString)
        self.methods.doubleClicked.connect(lambda index: self._method_action(self.methods.data_at(), False))
        self.methods.customContextMenuRequested.connect(lambda pos: self._method_menu(self.methods, pos))
        page = QWidget()
        column = QVBoxLayout(page)
        column.addWidget(self.methods_filter)
        column.addWidget(self.methods, 1)
        self._add_tab("methods", page, "Methods")

    def _build_mods(self) -> None:
        self.mods = Table(["Mod", "Own time", "Its busiest method"], self.ink)
        self.mods.doubleClicked.connect(lambda index: self._mod_methods(self.mods.data_at()))
        self._add_tab("mods", self.mods, "Mods")

    def _build_entities(self) -> None:
        self.entity_types = Table(["Entity", "Count"], self.ink)
        self.entity_worlds = Table(["World", "Entities"], self.ink)
        self.chunks = Table(["Entities", "World", "x", "z", "Most", FORCED_COLUMN], self.ink)
        self.chunks.doubleClicked.connect(lambda index: self._copy_tp(self.chunks.data_at()))
        self.chunks.customContextMenuRequested.connect(self._chunk_menu)
        self.entity_page = Breakdown(
            [("By type", self.entity_types), ("By world", self.entity_worlds)],
            self.chunks,
            "Busiest chunks (block coordinates of the centre)",
        )
        self._add_tab("entities", self.entity_page, "Entities")

    def _build_tiles(self) -> None:
        self.tile_types = Table(["Type", "Ticking", "All"], self.ink)
        self.tile_worlds = Table(["World", "Ticking", "All"], self.ink)
        self.tile_chunks = Table(["Ticking", "All", "World", "x", "z", "Most", FORCED_COLUMN], self.ink)
        self.tile_chunks.doubleClicked.connect(lambda index: self._copy_tp(self.tile_chunks.data_at()))
        self.tile_chunks.customContextMenuRequested.connect(lambda pos: self._chunk_menu(pos, self.tile_chunks))
        self.tile_page = Breakdown(
            [("By type", self.tile_types), ("By world", self.tile_worlds)],
            self.tile_chunks,
            "Busiest chunks: the most ticking, then the fullest",
        )
        self._add_tab("tiles", self.tile_page, "Tile entities")

    def _build_loads(self) -> None:
        self.load_worlds = Table(["World", "Loads", "Unloads"], self.ink)
        self.load_causes = Table(["Cause", "Loads", "Unloads"], self.ink)
        self.load_chunks = Table(
            ["Loads", "Unloads", "World", "x", "z", "Loaded by", "Unloads queued by", FORCED_COLUMN], self.ink
        )
        self.load_chunks.doubleClicked.connect(lambda index: self._copy_tp(self.load_chunks.data_at()))
        self.load_chunks.customContextMenuRequested.connect(lambda pos: self._chunk_menu(pos, self.load_chunks))
        self.load_page = Breakdown(
            [("By world: every load", self.load_worlds), ("By cause: the listed chunks, sampled", self.load_causes)],
            self.load_chunks,
            "Chunks loaded the most",
            split=(1, 2),
        )
        self.load_summary = self.load_page.summary
        self._add_tab("loads", self.load_page, "Chunk loads")

    def _build_forced(self) -> None:
        self.forced_mods = Table(["Mod", "World", "Chunks", "Tickets", "For players", "On entities"], self.ink)
        self.forced_list = Table(["World", "x", "z", "Kept loaded by"], self.ink)
        self.forced_list.doubleClicked.connect(lambda index: self._copy_tp(self.forced_list.data_at()))
        self.forced_list.customContextMenuRequested.connect(lambda pos: self._chunk_menu(pos, self.forced_list))
        self.forced_page = Breakdown([("Tickets by mod and world", self.forced_mods)], self.forced_list, "Chunks")
        self.forced_summary = self.forced_page.summary
        self._add_tab("forced", self.forced_page, "Forced chunks")

    def _build_ticks(self) -> None:
        self.tick_summary = QLabel()
        self.tick_summary.setWordWrap(True)
        self.tick_chart = SlowTickChart(self.ink)
        self.tick_chart.picked.connect(lambda wid: self.set_scope(windows=None if wid is None else [wid]))
        self.tick_minutes = Table(
            ["Minute", "At", "TPS", "Slow ticks", "1 s+", "Slowest ms", "In slow ticks", "GC"], self.ink
        )
        self.tick_minutes.doubleClicked.connect(lambda index: self._tick_minute(self.tick_minutes.data_at()))
        self.slow_ticks = Table(TICK_COLUMNS, self.ink)
        self.slow_ticks.doubleClicked.connect(lambda index: self._tick_picked(self.slow_ticks.data_at()))
        self.slow_ticks.selectionModel().currentRowChanged.connect(
            lambda now, _: self.tick_chart.mark(now.siblingAtColumn(1).data(SORT_ROLE) if now.isValid() else None)
        )
        self.tick_chart.tick_picked.connect(self._find_tick)
        self.tick_chart.tick_opened.connect(
            lambda t: self._find_tick(t) and self._tick_picked(self.slow_ticks.data_at())
        )
        tables = QSplitter()
        tables.addWidget(Breakdown._section(_heading_small("Per minute: the listed slow ticks"), self.tick_minutes))
        tables.addWidget(Breakdown._section(_heading_small("The slowest ticks"), self.slow_ticks))
        tables.setStretchFactor(0, 1)
        tables.setStretchFactor(1, 1)
        tables.setSizes([520, 680])
        page = QWidget()
        column = QVBoxLayout(page)
        column.setContentsMargins(0, 0, 0, 0)
        column.addWidget(self.tick_summary)
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self.tick_chart)
        split.addWidget(tables)
        split.setSizes([300, 400])
        column.addWidget(split, 1)
        self._add_tab("ticks", page, "Slow ticks")

    def _find_tick(self, tick: spark.SlowTick) -> bool:
        """Select a tick picked in the chart in the slowest ticks' table; False when the table doesn't show it."""
        table = self.slow_ticks
        for row in range(table.proxy.rowCount()):
            index = table.proxy.index(row, 1)
            if index.data(SORT_ROLE) == tick.start:
                table.setCurrentIndex(index.siblingAtColumn(0))
                table.scrollTo(index, QAbstractItemView.ScrollHint.PositionAtCenter)
                return True
        return False

    def _tick_minute(self, wid: object) -> None:
        if wid:
            self.set_scope(windows=None if self.windows == [wid] else [wid])

    def _tick_picked(self, data: object) -> None:
        """A slow tick with a call tree shows it in the Call tree tab (again: back to the default thread); one
        without shows its minute."""
        wid, tree = data if isinstance(data, tuple) else (data, None)
        if not tree:
            self._tick_minute(wid)
        elif self.thread == tree:
            self.set_scope(thread=None)
        else:
            self.set_scope(thread=tree, windows=None)
            self.show_tab("calls")

    def _build_heap(self) -> None:
        self.heap_classes = Table(["Class", "Mod", "Objects", "Size"], self.ink)
        self.heap_mods = Table(["Mod", "Objects", "Size"], self.ink)
        self.compare_source = QComboBox()
        self.compare_source.setEditable(True)
        self.compare_source.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.compare_source.lineEdit().setPlaceholderText("Another heap summary: link, code, file, or a saved one")
        self.compare_source.lineEdit().returnPressed.connect(self.compare)
        compare = QPushButton("Compare")
        compare.setToolTip("What grew between the two: the earlier one is taken as the start, whichever you load")
        compare.clicked.connect(self.compare)
        self.stop_compare = QPushButton("Stop comparing")
        self.stop_compare.clicked.connect(lambda: self._compared(None))
        self.heap_summary = QLabel()
        self.heap_summary.setWordWrap(True)
        row = QHBoxLayout()
        row.addWidget(QLabel("Compare with"))
        row.addWidget(self.compare_source, 1)
        row.addWidget(compare)
        row.addWidget(self.stop_compare)
        self.kept = Table(["Class", "Kind", "Mod", "Extra", "In memory", "In worlds", "Size"], self.ink)
        self.kept_box = QWidget()
        inner = QVBoxLayout(self.kept_box)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.addWidget(QLabel("Kept alive outside the loaded worlds: more objects in memory than the worlds hold"))
        inner.addWidget(self.kept, 1)
        split = QSplitter()
        split.addWidget(self.heap_classes)
        split.addWidget(self.heap_mods)
        split.setSizes([800, 400])
        tables = QSplitter(Qt.Orientation.Vertical)
        tables.addWidget(self.kept_box)
        tables.addWidget(split)
        tables.setSizes([250, 550])
        page = QWidget()
        column = QVBoxLayout(page)
        column.addLayout(row)
        column.addWidget(self.heap_summary)
        column.addWidget(tables, 1)
        self._add_tab("heap", page, "Memory by class")

    def _build_report(self) -> None:
        # What it calls / who calls it are Enter, t and c on a line: only the way back needs buttons.
        self.back_button = QPushButton("Back (Esc)")
        self.back_button.clicked.connect(self.back)
        self.summary_button = QPushButton()
        self.summary_button.clicked.connect(self.summary)
        row = QHBoxLayout()
        row.addWidget(self.back_button)
        row.addWidget(self.summary_button)
        row.addStretch(1)
        self.report = Report(self._key)
        self.highlighter = ReportHighlighter(self.report.document(), self.ink)
        page = QWidget()
        column = QVBoxLayout(page)
        column.addLayout(row)
        column.addWidget(self.report, 1)
        self._add_tab("report", page, "Text report")

    def show_tab(self, key: str) -> None:
        self.tabs.setCurrentIndex(self.tab_keys.index(key))

    def _tab_changed(self, index: int) -> None:
        if 0 <= index < len(self.tab_keys):
            self._show_keys()
            if self.tab_keys[index] == "report":
                self.report.setFocus()  # its keys work straight away, not in the link box

    def _enable(self) -> None:
        """Only the tabs and buttons that make sense for what is loaded."""
        profile, heap = self.profile is not None, self.heap is not None
        threads = profile and bool(self.profile.threads)  # a health report has none
        shown = {
            "overview": profile, "calls": threads, "methods": threads, "mods": threads,
            "entities": profile and bool(self.profile.entities), "heap": heap, "report": profile or heap,
            "tiles": profile and bool(self.profile.tiles and self.profile.tiles.total),
            "loads": profile and self.profile.chunk_loads is not None,
            "ticks": profile and self.profile.slow_ticks is not None,
            "forced": profile and bool(self.profile.forced and self.profile.forced.chunks),
        }  # fmt: skip
        for i, key in enumerate(self.tab_keys):
            self.tabs.setTabVisible(i, shown[key])
        self._enable_report_buttons()
        choice = threads and (len(self.profile.threads) > 1 or bool(self.profile.tick_threads))
        self.threads.setVisible(choice)
        self.thread_label.setVisible(choice)
        default = spark.pick_thread(self.profile, None).name if threads else ""
        self.default_thread.setText(f"Back to {default}")
        self.default_thread.setVisible(choice and bool(self.thread) and self.thread != default)
        self.copy_button.setEnabled(profile or heap)
        self._show_data_version()
        self.all_minutes.setVisible(bool(self.windows))
        self.minute.setVisible(profile)

    def _show_data_version(self) -> None:
        upload = self.profile or self.heap
        version = upload.sparknh_data if upload else 0
        self.data_version.setVisible(upload is not None)
        newer = version > spark.SPARKNH_DATA
        self.data_version.setText(f"SparkNH data v{version}" if version else "no SparkNH data")
        self.data_version.setStyleSheet(f"color: {self._warning_color()};" if newer else "")
        if newer:
            tip = spark.newer_data_note(upload)[0]
        elif version:
            tip = f"What SparkNH recorded in this report; this reader knows up to version {spark.SPARKNH_DATA}"
        else:
            tip = "Recorded by upstream spark or a SparkNH build without data versions: no SparkNH extras"
        self.data_version.setToolTip(tip)

    # --- running the spark module off the Qt thread

    def _call(
        self, fn: Callable[[], object], then: Callable, failed: Callable[[], None] | None = None,
        kinds: tuple[str, ...] = (),
    ) -> None:  # fmt: skip
        """Run fn off the Qt thread, then `then` with its result on it. The result is dropped once it is stale: when
        a later call of one of its kinds started, or (unless it is a "load") when another upload was loaded."""
        for kind in kinds:
            self._latest[kind] = self._latest.get(kind, 0) + 1
        ticket = {kind: self._latest[kind] for kind in kinds}
        upload = None if "load" in kinds else (self.profile, self.heap)

        def current() -> bool:
            if any(self._latest[kind] != n for kind, n in ticket.items()):
                return False
            return upload is None or (upload[0] is self.profile and upload[1] is self.heap)

        future = self.host.submit(asyncio.to_thread(fn))

        def done(f) -> None:
            if f.cancelled():
                return
            error = f.exception()

            def finish() -> None:
                if not current():
                    return
                if error is None:
                    then(f.result())
                    return
                self._say(str(error), True)
                if failed:
                    failed()

            self.host.post(finish)

        future.add_done_callback(done)

    def _warning_color(self) -> str:
        return themes.warning_color(self.host.theme_name)

    def _say(self, text: str, warning: bool = False) -> None:
        self.status.setText(text)
        self.status.setStyleSheet(f"color: {self._warning_color()};" if warning else "")

    # --- loading

    def _fill_saved(self) -> None:
        """List the saved profiles again: downloads since the window was made are new ones."""
        text = self.source.currentText()
        self.source.blockSignals(True)
        self.saved.removeRows(0, self.saved.rowCount())
        for path in saved_profiles():  # last downloaded first
            info = spark.saved_info(path)
            recorded = when_text(info.recorded / 1000) if info.recorded else "?"
            if info.length_ms:
                recorded += f"  for {spark.span_text(info.length_ms)}"
            code = QStandardItem(path.stem)
            code.setData(str(path), Qt.ItemDataRole.UserRole)
            code.setToolTip(str(path))
            cross = QStandardItem("✕")
            cross.setToolTip("Delete this saved file (asks first)")
            cross.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            row = [code, QStandardItem(info.kind), QStandardItem(recorded), QStandardItem(when_text(info.downloaded))]
            self.saved.appendRow([*row, cross])
        self.source.setCurrentIndex(-1)
        self.source.setEditText(text)
        self.source.blockSignals(False)
        popup = self.source.view()
        header = popup.horizontalHeader()
        resize = QHeaderView.ResizeMode
        for col in range(len(SAVED_COLUMNS)):  # the last text column takes the room: the cross stays at the right
            header.setSectionResizeMode(col, resize.Stretch if col == DELETE_COLUMN - 1 else resize.ResizeToContents)
        width = sum(popup.sizeHintForColumn(c) for c in range(len(SAVED_COLUMNS)))
        popup.setMinimumWidth(min(width + popup.verticalScrollBar().sizeHint().width() + 40, 1000))

    def eventFilter(self, obj, event) -> bool:
        """The saved list's cross (or Delete on a row) deletes that file, after asking.

        Only Python references are compared before acting: while the window is torn down, the combo box is gone.
        """
        popup = self.saved_view
        kind = event.type()
        if obj is self.saved_viewport and kind in (
            QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick
        ):  # fmt: skip
            index = popup.indexAt(event.position().toPoint())
            if index.isValid() and index.column() == DELETE_COLUMN:
                if kind == QEvent.Type.MouseButtonRelease:
                    row = index.row()
                    QTimer.singleShot(0, lambda: self._delete_saved(row))
                return True
        if obj is popup and kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Delete:
            row = popup.currentIndex().row()
            if row >= 0:
                QTimer.singleShot(0, lambda: self._delete_saved(row))
                return True
        return super().eventFilter(obj, event)

    def _confirm_delete(self, name: str, kind: str) -> bool:
        question = f"Delete the saved {kind} {name}?"
        box = QMessageBox(QMessageBox.Icon.Question, "Delete saved file", question, parent=self)
        box.setInformativeText(
            "It is removed from the cache folder. Its link downloads it again for as long as spark.lucko.me keeps it."
        )
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _delete_saved(self, row: int) -> None:
        self.source.hidePopup()
        code = self.saved.item(row, 0)
        if code is None:
            return
        name, path = code.text(), Path(code.data(Qt.ItemDataRole.UserRole))
        if not self._confirm_delete(name, self.saved.item(row, 1).text()):
            return
        try:
            path.unlink(missing_ok=True)
        except OSError as e:
            self._say(f"Could not delete {path}: {e}", True)
            return
        if self.source.currentText().strip() == name:
            self.source.setEditText("")
        self._fill_saved()
        self._say(f"Deleted the saved file {name}")
        if self.saved.rowCount():
            self.source.showPopup()  # to delete another

    def showEvent(self, event) -> None:
        self._fill_saved()
        self._fill_compare()
        self._show_keys()
        super().showEvent(event)

    def show_banner(self, banner: QWidget | None) -> None:
        """Put a host's bar above everything (an update offer), replacing the one shown; None removes it."""
        old = getattr(self, "banner", None)
        if old is not None:
            old.deleteLater()
        self.banner = banner
        if banner is not None:
            self.layout().insertWidget(0, banner)

    def restyle(self) -> None:
        """Show everything again in the host's current theme and text size, after the host changed them."""
        for table in self.findChildren(Table):
            table.verticalHeader().setDefaultSectionSize(table.fontMetrics().height() + 8)
        if self.digest is not None:
            self._show_digest(self.digest)
        elif self.heap is not None:
            self._show_heap()
        self.highlighter.rehighlight()
        self._show_keys()
        for widget in self.findChildren(QWidget):
            widget.update()

    def letters(self) -> dict[str, str]:
        """The host's keys, read each time: a change there applies at once."""
        return self.host.key_letters()

    def _show_keys(self) -> None:
        """The hint and the buttons that name a key, with the current keys."""
        k = self.letters()
        named = {name: k[f"spark_{name}"] for name in ("calls", "callers", "summary", "copy")}
        index = self.tabs.currentIndex()
        tab = self.tab_keys[index] if 0 <= index < len(self.tab_keys) else "overview"
        self.hint.setText(HINTS[tab].format(**named))
        self.copy_button.setText(f"Copy report for an LLM ({named['copy']})")
        self.summary_button.setText(f"Summary ({named['summary']})")

    def _source(self) -> str:
        text = self.source.currentText().strip()
        index = self.source.findText(text)
        return self.source.itemData(index) if index >= 0 else text

    def load(self, refresh: bool = False) -> None:
        source = self._source()
        if not source:
            return
        self._say("Loading...")
        fold = self.fold()

        def work() -> tuple:
            upload, name = spark.load(source, refresh)
            if isinstance(upload, spark.Heap):
                return upload, name, spark.heap_report(upload, name), None
            return upload, name, spark.summary(upload, name, None, None, fold=fold), digest(upload, None, None, fold)

        self._call(work, self._loaded, kinds=("load",))

    def _loaded(self, result: tuple) -> None:
        upload, self.name_, text, found = result
        self._fill_saved()
        if isinstance(upload, spark.Heap):
            self.heap, self.profile = upload, None
        else:
            self.profile, self.heap = upload, None
        self.thread = self.windows = self.method = None
        self.digest = None  # the earlier profile's: a heap summary has none, and restyle must not redraw it
        self.up = False
        self.history = []
        self.focus = None
        self.other = None
        self._fill_compare()
        self._fill_threads()
        self._enable()
        self._put(text, 0)
        if self.heap is not None:
            self._show_heap()
            self.show_tab("heap")
        else:
            self._show_digest(found)
            self.show_tab("overview")

    def _fill_threads(self) -> None:
        self.threads.blockSignals(True)
        self.threads.clear()
        p = self.profile
        if p is not None and p.threads:
            first = spark.pick_thread(p, None)
            weights = {t.name: sum(t.times) for t in p.threads}
            whole = sum(weights.values()) or 1
            if p.tick_threads:
                self._threads_heading("Threads")
            for t in [first] + [t for t in spark.busiest_threads(p) if t is not first]:
                share = f"  ({100 * weights[t.name] / whole:.0f}%)" if len(p.threads) > 1 else ""
                self.threads.addItem(t.name + share, t.name)
            if p.tick_threads:  # the slowest ticks' call trees: not threads, but read the same way
                self._threads_heading("Slowest ticks")
                for t in p.tick_threads:
                    self.threads.addItem(self._tick_label(t.name, len(p.tick_threads) - 1), t.name)
            self.threads.setCurrentIndex(self.threads.findData(first.name))
        self.threads.blockSignals(False)

    def _threads_heading(self, text: str) -> None:
        """A heading in the list of threads: not one to pick."""
        self.threads.addItem(text)
        item = self.threads.model().item(self.threads.count() - 1)
        item.setFlags(Qt.ItemFlag.NoItemFlags)
        font = item.font()
        font.setBold(True)
        item.setFont(font)

    @staticmethod
    def _tick_label(name: str, ticks: int) -> str:
        """ "slow tick 3 (705 ms at 3m58s)" as "Tick #3: 705 ms at 3m58s"; the merged trees as "All 20 together"."""
        if name == spark.SLOW_TICKS_THREAD:
            return f"All {ticks} together"
        head, _, rest = name.partition(" (")
        return f"Tick #{head.rpartition(' ')[2]}: {rest.removesuffix(')')}" if rest else name

    # --- the thread and minutes every tab shows

    def _thread_picked(self, index: int) -> None:
        if index >= 0 and self.threads.itemData(index):
            self.set_scope(thread=self.threads.itemData(index))

    def set_scope(self, **changes: object) -> None:
        """Another thread or other minutes: every tab again, the report back to its summary."""
        if self.profile is None:
            return
        for key, value in changes.items():
            setattr(self, key, value)
        if "thread" in changes:  # picked elsewhere than the thread list: show it there too
            self.threads.blockSignals(True)
            name = self.thread or spark.pick_thread(self.profile, None).name if self.profile.threads else None
            self.threads.setCurrentIndex(max(0, self.threads.findData(name)))
            self.threads.blockSignals(False)
        self.method, self.up, self.history = None, False, []
        profile, name, thread, windows, fold = self.profile, self.name_, self.thread, self.windows, self.fold()

        def work() -> tuple:
            return spark.summary(profile, name, thread, windows, fold=fold), digest(profile, thread, windows, fold)

        def shown(result: tuple) -> None:
            text, found = result
            self._put(text, 0)
            self._show_digest(found)

        self._say("Working...")
        self._call(work, shown, kinds=("report", "digest"))

    def _refresh_digest(self) -> None:
        profile, thread, windows, fold = self.profile, self.thread, self.windows, self.fold()
        if profile is not None:
            self._call(lambda: digest(profile, thread, windows, fold), self._show_digest, kinds=("digest",))

    def fold(self) -> bool:
        """Whether call trees fold deep recursion, as the host says (folded when it doesn't say)."""
        ask = getattr(self.host, "fold_recursion", None)
        return bool(ask()) if ask is not None else True

    def refold(self) -> None:
        """The call tree and the report again, after the host changed whether recursion is folded."""
        if self.profile is not None and self.heap is None:
            self._refresh_digest()
            self._call(self._view(), lambda text: self._put(text, 0), kinds=("report",))

    # --- filling the tabs

    def _show_digest(self, found: Digest) -> None:
        p = self.profile
        if p is None or found is None:
            return
        self.digest = found
        self._enable()
        self.minute.setText(self._minute_text())
        self._show_overview(p, found)
        if found.view is not None:
            self.show_tree(self.focus)
            self._show_methods(found)
            self._show_mods(found)
        self._show_entities(p)
        self._show_tiles(p)
        self._show_forced(p)
        self._show_loads(p)
        self._show_ticks(p)

    def _minute_text(self) -> str:
        if not self.windows:
            return "All minutes"
        p = self.profile
        by_id = {w.id: w for w in p.windows} if p else {}
        at = [
            spark.span_text(by_id[w].start - p.start) for w in self.windows if w in by_id and by_id[w].start and p.start
        ]
        return f"Only minute {', '.join(map(str, self.windows))}" + (f" (at {', '.join(at)})" if at else "")

    def _picked_windows(self) -> list[spark.Window]:
        p = self.profile
        if p is None:
            return []
        if self.windows:
            return [w for w in p.windows if w.id in self.windows and w.ticks]
        return []

    def _show_overview(self, p: spark.Profile, found: Digest) -> None:
        when = datetime.fromtimestamp(p.start / 1000, UTC).strftime("%Y-%m-%d %H:%M UTC") if p.start else "?"
        mode = (
            f"only ticks over {p.tick_threshold_ms:g} ms were kept ({p.included_ticks} of {p.ticks}):"
            " shares describe those slow ticks, not normal play"
            if p.ticked
            else f"every tick kept ({p.ticks})"
            if p.ticks
            else ""
        )
        mc = f"Minecraft {p.minecraft}" if p.minecraft else ""
        recorded = f"recorded {when} for {spark.span_text(p.duration_ms)}"
        if p.health:
            taken = datetime.fromtimestamp(p.end / 1000, UTC).strftime("%Y-%m-%d %H:%M UTC") if p.end else "?"
            recorded = f"health report taken {taken}"
        elif p.lock:
            lock = "lock waits: how long threads waited to get a lock, not CPU time"
            mode = f"{mode}; {lock}" if mode else lock
        pack = f"GTNH {p.pack}" if p.pack else ""
        parts = [self.name_, f"{p.platform} {p.platform_version}".strip(), pack, mc, recorded, mode]
        parts += spark.key_mods(p)
        if p.comment:
            parts.append(f"comment: {p.comment}")
        self.subtitle.setText("   ·   ".join(x for x in parts if x))
        self._fill_cards(p)
        self.findings.show_findings(found.findings)
        self._fill_parts(p, found)
        view = found.view
        slots = self.part_slots if view is not None and p.mode == "execution" else {}
        self.timeline.set_minutes(p, found.minutes, slots, self.windows)
        minutes = len([w for w in p.windows if w.ticks]) >= 2  # one minute: the cards' sparklines say more
        self.timeline.setVisible(minutes)
        self.timeline_title.setVisible(minutes)
        self.machine.setText(self._machine_html(p))

    def _fill_cards(self, p: spark.Profile) -> None:
        picked = self._picked_windows()
        which = "the picked minute" if picked else "the last minute"
        c, m = self.cards, p.metrics
        start, what = (0, "the report") if p.health else (p.start, "the profile")
        span = (
            min((s.times[0] for s in m.values()), default=0),
            max([s.times[-1] for s in m.values()] + [p.end]),
        )
        shaded = None if p.health else (p.start, p.end)

        def when(t: int) -> str:
            return spark.point_time(t, start, p.end, what)

        def value_at(name: str, t: int) -> float | None:
            s = m.get(name)
            if not s:
                return None
            k = min(range(len(s.times)), key=lambda i: abs(s.times[i] - t))
            return s.values[k] if abs(s.times[k] - t) <= 10_000 else None

        def tip(*parts: tuple[str, str, Callable[[float], str]]) -> Callable[[int], str]:
            def text(t: int) -> str:
                shown = [f"{label} {fmt(v)}" for label, name, fmt in parts if (v := value_at(name, t)) is not None]
                return f"{when(t)}\n" + "\n".join(shown)

            return text

        def spark_line(card: str, name: str, *parts, **options) -> None:
            fmt = parts[0][2]  # the scale reads like the first value the tooltip shows
            c[card].spark.set_series(m.get(name), span, shaded, start or p.end, tip(*parts), fmt, **options)

        def count(v: float) -> str:
            return f"{v:,.0f}"

        def percent(v: float) -> str:
            return f"{100 * v:.0f}%"

        # TPS: a server catching up runs over 20, which hides that it fell behind
        tps_series = m.get("tps")
        low = min(tps_series.values) if tps_series else None
        if picked:
            tps = sum(w.tps for w in picked) / len(picked)
            c["tps"].set(f"{tps:.1f}", f"in {which}", *self._tps_state(tps, tps))
        elif any(p.tps):
            state, label = self._tps_state(p.tps[0], min(t for t in p.tps if t > 0))
            dips = [w.tps for w in p.windows if w.tps > 0]
            if tps_series and not p.health:
                dips += [v for t, v in zip(tps_series.times, tps_series.values, strict=False) if p.start <= t <= p.end]
            if state == OK and min(dips, default=20.0) < 18:  # one dip is not a server that can't keep up
                state, label = WARN, "dipped"
            detail = ""
            if p.tps[0] > 20.2:
                detail = "over 20: making up for ticks it fell behind on"
            if tps_series and low is not None and low < 19.5:
                t = tps_series.times[tps_series.values.index(low)]
                detail = "; ".join(x for x in (detail, f"lowest {low:.1f} {when(t)}") if x)
            c["tps"].set(f"{p.tps[0]:.1f}", detail, state, label, more=f"5m {p.tps[1]:.1f} · 15m {p.tps[2]:.1f}")
        else:
            c["tps"].set("-", "not reported")
        spark_line("tps", "tps", ("TPS", "tps", lambda v: f"{v:.1f}"), guide=20.0)

        # Tick time
        if picked:
            median = sum(w.mspt_median for w in picked) / len(picked)
            slowest = max(w.mspt_max for w in picked)
            state, label = (BAD, "over budget") if median >= 50 else (WARN, "froze") if slowest >= 1000 else (OK, "")
            c["tick"].set(_ms(median), f"median in {which}", state, label, more=f"max {_ms(slowest)}")
        elif p.mspt.get("median"):
            t = p.mspt
            froze = spark.longest_freeze(p)
            if t["median"] >= 50:
                state, label = BAD, "over budget"
            elif t["max"] >= 1000 or froze:
                state, label = BAD, "froze"
            elif t["p95"] >= 50:
                state, label = WARN, "stutters"
            else:
                state, label = OK, "smooth"
            more = f"p95 {_ms(t['p95'])} · max {_ms(t['max'])}"
            detail = f"median, {which}; 50 ms keeps 20 TPS"
            if froze and froze[0] > t["max"] + 1:
                detail = f"median, {which}; slowest in the profile {spark.ms_text(froze[0])} {froze[1]}"
            c["tick"].set(_ms(t["median"]), detail, state, label, more=more)
        else:
            c["tick"].set("-", "not reported")
        spark_line(
            "tick", "tick median", ("median", "tick median", _ms), ("slowest", "tick max", _ms),
            guide=50.0, second=m.get("tick max"), log=True,
        )  # fmt: skip

        # CPU
        process = sum(w.cpu_process for w in picked) / len(picked) if picked else p.cpu_process[0]
        if not spark.cpu_reported(p):
            c["cpu"].set("-", f"use not reported; {p.cpu_threads} threads" if p.cpu_threads else "not reported")
        elif p.cpu_threads or process:
            busy = p.cpu_system[0] >= 0.9 and p.cpu_process[0] < 0.6 * p.cpu_system[0]
            few = 0 < p.cpu_threads <= 2
            state, label = (WARN, "few threads") if few else (WARN, "busy machine") if busy else ("", "")
            detail = f"by the game, {p.cpu_threads} threads"
            more = f"machine {100 * p.cpu_system[0]:.0f}%"
            c["cpu"].set(f"{100 * process:.0f}%", detail, state, label, p.cpu_model, more=more)
        else:
            c["cpu"].set("-", "not reported")
        spark_line(
            "cpu", "cpu game", ("game", "cpu game", percent), ("machine", "cpu machine", percent), floor=0.0, top=1.0
        )

        # Memory
        if p.heap_total:
            limit = p.heap_max or p.heap_total
            state, label = "", ""
            if p.old_gen_live and p.old_gen_live >= 0.8 * limit:
                state, label = BAD, "nearly full"
            elif p.heap_max and p.heap_max < 4 * spark.GIB:
                state, label = WARN, "small"
            parts = []
            if p.old_gen_live:
                parts.append(f"{spark.bytes_text(p.old_gen_live)} after the last GC")
            if p.allocation_rate:
                parts.append(f"allocating {spark.bytes_text(p.allocation_rate)}/s")
            tip_text = f"{spark.bytes_text(p.heap_total)} allocated by Java"
            more = f"of {spark.bytes_text(limit)}"
            c["heap"].set(spark.bytes_text(p.heap_used), " · ".join(parts), state, label, tip_text, more=more)
        else:
            c["heap"].set("-", "not reported")
        spark_line(
            "heap", "heap used", ("heap", "heap used", spark.bytes_text),
            ("non-heap", "non-heap used", spark.bytes_text), ("allocating /s", "allocation", spark.bytes_text),
            floor=0.0, top=float(p.heap_max) or None,
        )  # fmt: skip

        # GC pauses
        during = any(g.collections for g in p.gc.values())
        gcs = {n: g for n, g in (p.gc if during else p.gc_since_start).items() if g.collections}
        if gcs:
            pausing = {n: g for n, g in gcs.items() if spark.pauses_game(n)} or gcs
            name, worst = max(pausing.items(), key=lambda kv: kv[1].avg_ms)
            state = BAD if worst.avg_ms >= 1000 else WARN if worst.avg_ms >= 200 else OK
            label = {BAD: "freezes", WARN: "long", OK: "short"}[state]
            if state != OK and spark.lone_gc(worst, during):
                state, label = "", "once, likely at world load"
            every = f", every {spark.span_text(worst.every_ms)}" if worst.every_ms else ""
            more = f"{worst.collections}x{every}"
            listed = ", ".join(f"{n} {g.collections}x {_ms(g.avg_ms)}" for n, g in gcs.items())
            detail = f"{'during the profile' if during else 'since start'}: {listed}"
            c["gc"].set(_ms(worst.avg_ms), detail, state, label, f"The longest average pause: {name}", more=more)
        else:
            c["gc"].set("-", "no collections reported")
        spark_line("gc", "allocation", ("allocating /s", "allocation", spark.bytes_text), floor=0.0)

        # World
        last = picked[-1] if picked else next((w for w in reversed(p.windows) if w.ticks), None)
        players = last.players if last else p.players
        entities = last.entities if last else p.entities
        chunks = last.chunks if last else -1
        tiles = last.tile_entities if last else -1
        extra = [f"{tiles:,} tile entities" if tiles >= 0 else "", f"{chunks:,} chunks" if chunks >= 0 else ""]
        extra.append(f"ping {p.ping:.0f} ms" if p.ping else "")
        detail = " · ".join(x for x in extra if x)
        if players >= 0:
            more = f"{entities:,} entities"
            c["world"].set(f"{players} player{'s' if players != 1 else ''}", detail, more=more)
        else:  # a client reports no players or entities of its own
            c["world"].set(f"{chunks:,} chunks" if chunks >= 0 else "-", "loaded" if chunks >= 0 else "not reported")
        spark_line(
            "world", "entities", ("players", "players", count), ("entities", "entities", count),
            ("tile entities", "tile entities", count), ("chunks", "chunks", count),
            ("ping", "ping", lambda v: f"{v:.0f} ms"), floor=0.0,
        )  # fmt: skip

    def _tps_state(self, tps: float, worst: float) -> tuple[str, str]:
        if self.profile is not None and self.profile.client:  # a client's own ticks: no server falls behind
            return "", ""
        if tps > 20.2:
            return WARN, "catching up"
        if worst >= 19.5:
            return OK, "full speed"
        return (WARN, "behind") if worst >= 15 else (BAD, "far behind")

    def _fill_parts(self, p: spark.Profile, found: Digest) -> None:
        shown_parts = found.view is not None and p.mode == "execution"
        self.parts.setVisible(shown_parts)
        self.parts_title.setVisible(shown_parts)
        if found.view is None:
            return
        view, whole = found.view, found.view.whole
        thread = view.thread.name.lower()
        self.parts_title.setText(f"Where the {thread} goes" + (" (slow ticks only)" if p.ticked else ""))
        # A kind big in some minute gets its colour too, small as it is overall: backups, a world save
        spikes = {k for m in found.minutes for k, v in m.items() if k and v >= 0.05 * (sum(m.values()) or 1)}
        shown, idle, accounted = [], [], 0.0
        sizes = {label: total for label, (total, _) in found.parts.items() if label != spark.IDLE}
        kinds = [k for k, total in sizes.items() if total >= whole * 0.005 or k in spikes]
        # Only so many colours: the biggest kinds get one, the rest is "other work"
        coloured = set(sorted(kinds, key=lambda k: (k in spikes, sizes[k]), reverse=True)[: len(SERIES)])
        for label, _ in spark.TICK_PARTS:
            total, by_mod = found.parts.get(label, (0.0, {}))
            if label not in coloured and (label != spark.IDLE or total < whole * 0.005):
                continue
            accounted += total
            mods = spark.top_mods_text(by_mod, whole, 5)
            tip = f"\n{mods}" if mods else ""
            if label == spark.IDLE:
                idle.append((label, total / whole, tip, -2))
            else:
                shown.append((label, total / whole, tip, len(shown)))
        other = max(0.0, whole - accounted)
        if other >= whole * 0.005:
            rest = sorted((k for k in kinds if k not in coloured), key=lambda k: -sizes[k])
            tip = "".join(f"\n{k} {100 * sizes[k] / whole:.1f}%" for k in rest)
            shown.append(("other work", other / whole, f"{tip}\nTicking worlds, players and the rest", -1))
        self.parts.set_parts(shown + idle)
        self.part_slots = {label: slot for label, _, _, slot in shown + idle if slot != -1}

    def _machine_html(self, p: spark.Profile) -> str:
        rows = []
        if p.cpu_model or p.cpu_threads:
            rows.append(("CPU", f"{p.cpu_model or '?'}, {p.cpu_threads} threads"))
        if p.ram_total:
            rows.append(("RAM", f"{spark.bytes_text(p.ram_used)} of {spark.bytes_text(p.ram_total)} in use"))
        if p.swap_total:
            rows.append(("Swap", f"{spark.bytes_text(p.swap_used)} of {spark.bytes_text(p.swap_total)} in use"))
        if p.disk_total:
            rows.append(("Disk", f"{spark.bytes_text(p.disk_used)} of {spark.bytes_text(p.disk_total)} in use"))
        if p.os:
            rows.append(("OS", p.os))
        if p.java:
            rows.append(("Java", p.java + (f" ({p.jvm})" if p.jvm else "")))
        if p.non_heap:
            rows.append(("Non-heap", spark.bytes_text(p.non_heap)))
        if p.uptime_ms:
            up = spark.span_text(p.uptime_ms)
            if p.jvm_uptime_ms > p.uptime_ms + 1000:
                up += f" since it finished starting; Java {spark.span_text(p.jvm_uptime_ms)}, loading included"
            rows.append(("Up for", up))
        if p.online_mode:
            checked = "checked" if p.online_mode == "online" else "not checked"
            rows.append(("Mode", f"{p.online_mode} (accounts {checked})"))
        if not p.health:
            rows.append(("Sampling", spark.sampling_text(p)))
        if spark.spark_text(p):
            rows.append(("spark", spark.spark_text(p)))
        rows += [("Note", n.removeprefix("Note: ")) for n in spark.newer_data_note(p)]
        if p.vm_args:
            args = [a for a in p.vm_args.split() if not a.startswith(("--add-opens", "--add-exports"))]
            rows.append(("JVM args", " ".join(args)))
        cells = "".join(
            f"<tr><td style='padding:1px 16px 1px 0; white-space:nowrap'><b>{escape(k)}</b></td>"
            f"<td style='padding:1px 0'>{escape(v)}</td></tr>"
            for k, v in rows
        )
        return f"<table>{cells}</table>"

    def _show_methods(self, found: Digest) -> None:
        whole = found.view.whole
        rows = []
        view = found.view
        for key, mod, own, total in found.methods:
            base, idle = mod in spark.NOT_MODS, mod == spark.IDLE
            drill = view.drill_key(key)
            name = key if drill != key else spark.short_name(key)  # a wait or a native frame: its label as it is
            rows.append([
                _item(name, data=drill, tip=key if drill == key else f"{key}\n(looks into {drill})", muted=base),
                _item(f"{100 * own / whole:.1f}%", own, own / whole, heat=None if idle else own / whole),
                _item(f"{100 * total / whole:.1f}%", total, total / whole, heat=None if base else total / whole),
                _item(mod.replace(" (package)", "?"), slot=found.mod_slots.get(mod), muted=base),
            ])  # fmt: skip
        self.methods.fill(rows, 1, stretch=3, wide=0)

    def _show_mods(self, found: Digest) -> None:
        whole = found.view.whole
        rows = [
            [
                _item(mod.replace(" (package)", "?"), data=mod, slot=found.mod_slots.get(mod), muted=mod == spark.IDLE),
                _item(f"{100 * own / whole:.1f}%", own, own / whole, heat=None if mod == spark.IDLE else own / whole),
                _item(key if found.view.drill_key(key) != key else spark.short_name(key) if key else "", tip=key),
            ]
            for mod, own, key in found.mods
        ]
        self.mods.fill(rows, 1, stretch=2)

    def _show_entities(self, p: spark.Profile) -> None:
        slots = _world_slots(p.world_entities)
        top = max(p.entity_counts.values(), default=1)
        types = [_tagged([_item(k), _item(str(v), v, v / top)], ("type", k)) for k, v in p.entity_counts.items()]
        self.entity_types.fill(types, 1)
        top = max(p.world_entities.values(), default=1) or 1
        worlds = [
            _tagged([_item(k, slot=slots.get(k)), _item(str(v), v, v / top)], ("world", k))
            for k, v in p.world_entities.items()
            if v
        ]
        self.entity_worlds.fill(worlds, 1)
        top = max((c.total for c in p.chunks), default=1) or 1
        forced = spark.forced_lookup(p)
        rows = []
        for c in p.chunks:
            if not c.total:
                continue
            x, z = c.x * 16 + 8, c.z * 16 + 8
            rows.append(_tagged([
                _item(str(c.total), c.total, c.total / top, data=(x, z), heat=_level(c.total, 50, 200)),
                _item(c.world, slot=slots.get(c.world)), _item(str(x), x), _item(str(z), z),
                _item(spark.counts_text(c.counts, 4), tip=spark.counts_text(c.counts, 99).replace(", ", "\n")),
                _forced_item(forced, c.world, c.x, c.z),
            ], ("world", c.world), *(("type", k) for k in c.counts)))  # fmt: skip
        self.chunks.setColumnHidden(5, not any(r[5].text() for r in rows))
        self.chunks.fill(rows, 0, stretch=4)
        self.chunks.cap(5, 160)
        total, listed = sum(p.entity_counts.values()), len(rows)
        self.entity_page.say(f"{total:,} entities in {len(worlds)} worlds; the {listed} busiest chunks are listed.")
        self.entity_page.clear()

    def _show_tiles(self, p: spark.Profile) -> None:
        t = p.tiles or spark.TileEntities()

        def ratio(ticking: int, total: int, top: int) -> list[QStandardItem]:
            return [_item(str(ticking), ticking, ticking / top), _item(str(total), total)]

        slots = _world_slots({w: n[1] for w, n in t.worlds.items()})
        top = max((x.ticking for x in t.types), default=1) or 1
        rows = []
        for x in t.types:
            name = spark.tile_type_text(x.name, p.class_sources)
            rows.append(_tagged([_item(name, tip=x.name), *ratio(x.ticking, x.total, top)], ("type", name)))
        self.tile_types.fill(rows, 1)
        top = max((n[1] for n in t.worlds.values()), default=1) or 1
        worlds = [
            _tagged([_item(w, slot=slots.get(w)), *ratio(n[1], n[0], top)], ("world", w))
            for w, n in t.worlds.items()
            if n[0]
        ]
        self.tile_worlds.fill(worlds, 1)
        top = max((c.ticking for c in t.chunks), default=1) or 1
        forced = spark.forced_lookup(p)
        rows = []
        warn = spark.TICKING_TILES_IN_A_CHUNK
        for c in t.chunks:
            x, z = c.x * 16 + 8, c.z * 16 + 8
            names = [spark.tile_type_text(y.name, p.class_sources) for y in c.types]
            parts = [f"{n} {y.ticking}/{y.total}" for n, y in zip(names, c.types, strict=True)]
            most = ", ".join(parts[:3]) + (f", +{len(parts) - 3} more" if len(parts) > 3 else "")
            heat = _level(c.ticking, warn / 2, warn)
            first = _item(str(c.ticking), c.ticking, c.ticking / top, data=(x, z), heat=heat)
            rows.append(_tagged([
                first, _item(str(c.total), c.total),
                _item(c.world, slot=slots.get(c.world)), _item(str(x), x), _item(str(z), z),
                _item(most, tip="ticking/all\n" + "\n".join(parts)),
                _forced_item(forced, c.world, c.x, c.z),
            ], ("world", c.world), *(("type", n) for n in names)))  # fmt: skip
        self.tile_chunks.setColumnHidden(6, not any(r[6].text() for r in rows))
        self.tile_chunks.fill(rows, 0, stretch=5)
        self.tile_chunks.cap(6, 160)
        self.tile_page.say(
            f"{t.ticking:,} of {t.total:,} tile entities tick, in {len(worlds)} worlds; the {len(rows)} busiest chunks"
            " are listed (a chunk lists its biggest types only)."
        )
        self.tile_page.clear()

    def _show_loads(self, p: spark.Profile) -> None:
        cl = p.chunk_loads or spark.ChunkLoads()
        text = f"{cl.loads} chunk loads and {cl.unloads} unloads {spark.kept_text(p, cl.since)}."
        if cl.churning:
            text += f" {cl.churning} chunks were loaded {cl.min_loads} times or more; the busiest are listed."
        else:
            text += f" No chunk was loaded {cl.min_loads} times or more."
        if cl.untracked:
            text += f" {cl.untracked} loads weren't counted per chunk (too many chunks at once)."
        self.load_page.say(text)
        slots = _world_slots({w: n[0] + n[1] for w, n in cl.worlds.items()})
        top = max((n[0] for n in cl.worlds.values()), default=1) or 1
        worlds = [
            _tagged([_item(w, slot=slots.get(w)), _item(str(n[0]), n[0], n[0] / top), _item(str(n[1]), n[1])],
                    ("world", w))
            for w, n in cl.worlds.items()
            if n[0] or n[1] or any(c.world == w for c in cl.chunks)
        ]  # fmt: skip
        self.load_worlds.fill(worlds, 1)
        self.load_worlds.spread({0: 120})
        by_cause: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        top = max((c.loads for c in cl.chunks), default=1) or 1
        forced = spark.forced_lookup(p)
        rows = []
        for c in cl.chunks:
            x, z = c.x * 16 + 8, c.z * 16 + 8
            loads = [(spark.load_cause_text(n, p.class_sources), k) for n, k in c.causes]
            unloads = [(spark.load_cause_text(n, p.class_sources), k) for n, k in c.unload_causes]
            for side, causes in enumerate((loads, unloads)):
                for name, k in causes:
                    by_cause[name][side] += k
            rows.append(_tagged([
                _item(str(c.loads), c.loads, c.loads / top, data=(x, z), heat=_level(c.loads, 10, spark.CHURN_LOADS)),
                _item(str(c.unloads), c.unloads),
                _item(c.world, slot=slots.get(c.world)), _item(str(x), x), _item(str(z), z),
                _item(", ".join(f"{n} {k}" for n, k in loads[:5]) or "no cause sampled",
                      tip="\n".join(f"{n} {k}" for n, k in loads)),
                _item(", ".join(f"{n} {k}" for n, k in unloads[:5]), tip="\n".join(f"{n} {k}" for n, k in unloads)),
                _forced_item(forced, c.world, c.x, c.z),
            ], ("world", c.world), *(("cause", n) for n, _ in loads + unloads)))  # fmt: skip
        top = max((n[0] for n in by_cause.values()), default=1) or 1
        causes = [
            _tagged([_item(name, tip=name), _item(str(n[0]), n[0], n[0] / top), _item(str(n[1]), n[1])],
                    ("cause", name))
            for name, n in by_cause.items()
        ]  # fmt: skip
        self.load_causes.fill(causes, 1)
        self.load_causes.spread({0: 160})
        self.load_chunks.setColumnHidden(7, not any(r[7].text() for r in rows))
        self.load_chunks.fill(rows, 0)
        self.load_chunks.spread({5: 180, 6: 180}, caps={7: 160})
        self.load_page.clear()

    def _show_forced(self, p: spark.Profile) -> None:
        fc = p.forced or spark.ForcedChunks()
        text = f"{fc.chunks} chunks kept loaded by {fc.tickets} chunk loading tickets."
        listed = len(fc.by_chunk())
        if listed < fc.chunks:
            text += f" {listed} of them are listed (SparkNH's limit)."
        self.forced_page.say(text)
        weights: dict[str, float] = defaultdict(float)
        for e in fc.entries:
            weights[e.world] += e.chunks
        slots = _world_slots(weights)
        top = max((e.chunks for e in fc.entries), default=1) or 1
        self.forced_mods.fill(
            [
                _tagged([
                    _item(e.mod), _item(e.world, slot=slots.get(e.world)),
                    _item(str(e.chunks), e.chunks, e.chunks / top), _item(str(e.tickets), e.tickets),
                    _item(str(e.player_tickets), e.player_tickets), _item(str(e.entity_tickets), e.entity_tickets),
                ], ("mod", e.mod), ("world", e.world))
                for e in fc.entries
            ],
            2,
        )  # fmt: skip
        self.forced_mods.setColumnHidden(4, not any(e.player_tickets for e in fc.entries))
        self.forced_mods.setColumnHidden(5, not any(e.entity_tickets for e in fc.entries))
        rows = []
        for (world, cx, cz), mods in fc.by_chunk().items():
            x, z = cx * 16 + 8, cz * 16 + 8
            rows.append(_tagged([
                _item(world, data=(x, z), slot=slots.get(world)), _item(str(x), x), _item(str(z), z),
                _item(", ".join(dict.fromkeys(mods))),
            ], ("world", world), *(("mod", m) for m in mods)))  # fmt: skip
        self.forced_list.fill(rows, 0, stretch=3)
        self.forced_page.clear()

    def _show_ticks(self, p: spark.Profile) -> None:
        st = p.slow_ticks or spark.SlowTicks()
        over = f"{st.threshold:g} ms or more"
        during = spark.kept_text(p, st.since)
        text = f"{st.slow} of {st.ticks} ticks took {over} {during}" if st.slow else f"No tick took {over} {during}."
        if st.slow:
            text += f", {spark.ms_text(st.slow_time)} in all"
            text += f"; GC paused the game for {spark.ms_text(st.slow_gc)} of it." if st.slow_gc else "."
            if st.slow > len(st.listed):
                text += f" The slowest {len(st.listed)} are listed."
            if sizes := spark.length_buckets(st):
                text += " By length: " + ", ".join(sizes) + "."
        self.tick_summary.setText(text)
        self.tick_chart.set_profile(p, self.windows)
        top = max((t.duration for t in st.listed), default=1) or 1
        measured = any(t.measured for t in st.listed)
        trees = {t.tick: t.name for t in p.tick_threads[1:]}
        by_minute: dict[int, list[spark.SlowTick]] = {}
        rows = []
        for t in st.listed:
            wid = spark.window_at(p, t.start)
            by_minute.setdefault(wid, []).append(t)
            tree = trees.get(t.start)
            heat = _level(t.duration, 500, 1000)
            row = [
                _item(f"{t.duration:.0f}", t.duration, t.duration / top, data=(wid, tree), heat=heat),
                _item(spark.span_text(t.start), t.start), _item(str(wid) if wid else "", wid),
                _item(str(t.gc) if t.gc else "", t.gc),
            ]  # fmt: skip
            if measured:
                worlds = [f"{w} {ms:.0f}" for w, ms in t.worlds if ms >= 0.5]
                where = worlds[0] + (f" +{len(worlds) - 1}" if len(worlds) > 1 else "") if worlds else ""
                slowest = t.worlds[0][1] if t.worlds else 0.0
                loads = f"{t.chunk_loads}" + (f" ({t.load_world})" if t.load_world else "") if t.chunk_loads else ""
                row += [
                    _item(where, slowest, tip="\n".join(worlds)),
                    _item(f"{t.outside_worlds:.0f}" if t.measured else "", t.outside_worlds),
                    _item(loads, t.chunk_loads), _item("save" if t.save else "", int(t.save)),
                ]  # fmt: skip
            if trees:
                tip = "Double-click: this tick's calls" if tree else "No call tree: only the slowest ticks have one"
                row.append(_item(tree.partition(" (")[0] if tree else "", tree or "", tip=tip))
            rows.append(row)
        columns = TICK_COLUMNS + (TICK_DETAIL_COLUMNS if measured else []) + ([TICK_TREE_COLUMN] if trees else [])
        self.slow_ticks.fill(rows, 0, stretch=-1, columns=columns)
        self.slow_ticks.spread(flex={4: 160} if measured else None)
        most = max((len(v) for v in by_minute.values()), default=1) or 1
        minutes = []
        for w in p.windows if st.listed else []:
            if not w.ticks:
                continue
            mine = by_minute.get(w.id, [])
            slow_time = sum(t.duration for t in mine)
            gc = sum(t.gc for t in mine)
            second = sum(t.duration >= 1000 for t in mine)
            minutes.append([
                _item(str(w.id), w.id, data=w.id),
                _item(spark.span_text(w.start - p.start) if w.start else "", w.start),
                _item(f"{w.tps:.1f}", w.tps), _item(str(len(mine)), len(mine), len(mine) / most),
                _item(str(second), second, heat=0.1 if second else None),
                _item(f"{w.mspt_max:.0f}", w.mspt_max, heat=_level(w.mspt_max, 500, 1000)),
                _item(spark.ms_text(slow_time), slow_time),
                _item(spark.ms_text(gc) if gc else "", gc),
            ])  # fmt: skip
        self.tick_minutes.fill(minutes, 6, stretch=-1)
        self.tick_minutes.spread()

    def _pair(self) -> tuple[tuple[spark.Heap, str], tuple[spark.Heap, str]] | None:
        """The two summaries compared, earlier first; None when not comparing."""
        if self.heap is None or self.other is None:
            return None
        return spark.heap_in_order((self.heap, self.name_), self.other)

    def _show_heap(self) -> None:
        h = self.heap
        if h is None:
            return
        self.stop_compare.setVisible(self.other is not None)
        pair = self._pair()
        kept = spark.kept_alive(h) if pair is None else []
        self.kept_box.setVisible(bool(kept))
        if pair is not None:
            self._show_growth(*pair)
            return
        summary = f"{spark.bytes_text(h.size)} in {len(h.entries):,} classes."
        self.heap_summary.setStyleSheet("")
        if kept:
            leaked = spark.bytes_text(sum(k.size for k in kept))
            summary += (
                f" {sum(k.extra for k in kept):,} tile entities, entities, chunks or worlds ({leaked}) are kept alive"
                " outside the loaded worlds: likely a leak, listed below."
            )
            self.heap_summary.setStyleSheet(f"color: {self._warning_color()};")
        elif h.world_objects is not None:
            summary += (
                f" The loaded worlds hold {spark.world_held_text(h.world_objects)}; memory holds no more of them:"
                " no sign of a leak."
            )
        elif h.sparknh_data >= 2:
            summary += f" Objects kept alive outside the worlds: {spark.NOT_COUNTED}."
        self.heap_summary.setText(summary)
        self._show_kept(kept)
        total = h.size or 1
        top = max((e.size for e in h.entries), default=1) or 1
        rows = [
            [
                _item(e.cls, data=e.cls),
                _item(owner := spark.heap_owner(e.cls).replace(" (package)", "?"), tip=owner),
                _item(f"{e.instances:,}", e.instances),
                _item(spark.bytes_text(e.size), e.size, e.size / top, tip=f"{100 * e.size / total:.1f}% of the heap"),
            ]
            for e in h.entries
        ]
        self.heap_classes.fill(rows, 3, columns=["Class", "Mod", "Objects", "Size"])
        self.heap_classes.cap(1, 180)  # long mod names would squeeze the class names
        owners = spark.heap_by_owner(h.entries)
        top = max((s for s, _ in owners.values()), default=1) or 1
        rows = [
            [_item(o.replace(" (package)", "?")), _item(f"{n:,}", n), _item(spark.bytes_text(s), s, s / top)]
            for o, (s, n) in owners.items()
        ]
        self.heap_mods.fill(rows, 2, columns=["Mod", "Objects", "Size"])

    def _show_kept(self, kept: list[spark.KeptAlive]) -> None:
        top = max((k.size for k in kept), default=1) or 1
        rows = [
            [
                _item(k.cls, data=k.cls), _item(k.kind),
                _item(owner := spark.heap_owner(k.cls).replace(" (package)", "?"), tip=owner),
                _item(f"{k.extra:,}", k.extra), _item(f"{k.in_memory:,}", k.in_memory),
                _item(f"{k.in_worlds:,}", k.in_worlds),
                _item(spark.bytes_text(k.size), k.size, k.size / top, tip="The extra objects, not what they hold"),
            ]
            for k in kept
        ]  # fmt: skip
        self.kept.fill(rows, 6)
        self.kept.cap(2, 180)

    def _show_growth(self, a: tuple[spark.Heap, str], b: tuple[spark.Heap, str]) -> None:
        """Both summaries side by side: what each class and mod holds now, and how much it grew."""
        (ha, na), (hb, nb) = a, b
        change = hb.size - ha.size
        apart = f" over {spark.span_text(hb.generated - ha.generated)}" if ha.generated and hb.generated else ""
        summary = (
            f"{na} → {nb}: {spark.bytes_text(ha.size)} → {spark.bytes_text(hb.size)}"
            f" ({'+' if change >= 0 else '-'}{spark.bytes_text(abs(change))}){apart}. "
        )
        if spark.heap_restarted(ha, hb):
            self.heap_summary.setText(summary + spark.RESTARTED.format(up=spark.span_text(hb.uptime_ms)))
            self.heap_summary.setStyleSheet(f"color: {self._warning_color()};")
        else:
            self.heap_summary.setText(summary + "What keeps growing is what leaks; one change alone can be noise.")
            self.heap_summary.setStyleSheet("")

        def signed(n: int, text: str) -> str:
            return ("+" if n > 0 else "-" if n < 0 else "") + text

        deltas = spark.heap_deltas(ha, hb)
        top = max((size for _, size, _, _ in deltas), default=1) or 1
        rows = []
        for cls, size, count, now in deltas:
            rows.append([
                _item(cls, data=cls),
                _item(owner := spark.heap_owner(cls).replace(" (package)", "?"), tip=owner),
                _item(f"{now.instances:,}" if now else "gone", now.instances if now else 0),
                _item(signed(count, f"{abs(count):,}"), count),
                _item(spark.bytes_text(now.size) if now else "gone", now.size if now else 0),
                _item(signed(size, spark.bytes_text(abs(size))), size, max(0, size) / top),
            ])  # fmt: skip
        self.heap_classes.fill(rows, 5, columns=["Class", "Mod", "Objects", "Objects +", "Size", "Size +"])
        self.heap_classes.cap(1, 180)  # long mod names would squeeze the class names
        owners = spark.heap_by_owner(hb.entries)
        growth = spark.heap_owner_deltas(ha, hb)
        top = max((size for size, _ in growth.values()), default=1) or 1
        rows = []
        for owner, (size, count) in growth.items():
            now = owners.get(owner, [0, 0])
            rows.append([
                _item(owner.replace(" (package)", "?")),
                _item(spark.bytes_text(now[0]), now[0]),
                _item(signed(count, f"{abs(count):,}"), count),
                _item(signed(size, spark.bytes_text(abs(size))), size, max(0, size) / top),
            ])  # fmt: skip
        self.heap_mods.fill(rows, 3, columns=["Mod", "Size", "Objects +", "Size +"])

    def _fill_compare(self) -> None:
        """The other saved heap summaries, to compare with."""
        text = self.compare_source.currentText()
        self.compare_source.blockSignals(True)
        self.compare_source.clear()
        for path in saved_profiles():
            if path.suffix != ".sparkheap" or path.stem == self.name_:
                continue
            info = spark.saved_info(path)
            when = f"  recorded {when_text(info.recorded / 1000)}" if info.recorded else ""
            self.compare_source.addItem(f"{path.stem}{when}", str(path))
        self.compare_source.setCurrentIndex(-1)
        self.compare_source.setEditText(text)
        self.compare_source.blockSignals(False)

    def compare(self) -> None:
        text = self.compare_source.currentText().strip()
        if self.heap is None or not text:
            return
        index = self.compare_source.findText(text)
        source = self.compare_source.itemData(index) if index >= 0 else text
        self._say("Loading the heap summary to compare with...")
        self._call(lambda: spark.load_heap(source), self._compared, kinds=("compare",))

    def _compared(self, other: tuple[spark.Heap, str] | None) -> None:
        """Start comparing with other, or stop (None); the report follows."""
        if other is not None and other[1] == self.name_:
            self._say("That is the heap summary already shown: pick another one", True)
            return
        self.other = other
        self.history.clear()
        self.method = None
        self._show_heap()
        self._call(self._view(), lambda text: self._put(text, 0), kinds=("report",))

    # --- the call tree tab

    def show_tree(self, focus: tuple[str, bool] | None) -> None:
        found = self.digest
        if found is None or found.view is None:
            return
        view = found.view
        if focus is None:
            top, up = found.tree, False
            self.tree_title.setText(f"Everything the {view.thread.name.lower()} does")
        else:
            method, up = focus
            starts = view.matches(method)
            if not starts:
                self._say(f"No method matching {method!r} in {view.thread.name}", True)
                return
            top = (spark.callers if up else spark.callees)(view, starts, self.fold())
            keys = sorted({view.thread.frames[i].key for i in starts})
            what = "Who calls" if up else "What is called by"
            more = f" and {len(keys) - 1} more" if len(keys) > 1 else ""
            share = f"{100 * top.total / view.whole:.1f}% of the thread"
            self.tree_title.setText(f"{what} {spark.short_name(keys[0])}{more}: {share}")
        self.focus = focus
        model = CallTreeModel(top, view, up, found.mod_slots)
        self.tree.setModel(model)
        expand_hot(self.tree, model, 0.05 if focus is None else 0.01)

    def _focus_find(self, up: bool) -> None:
        text = self.find.text().strip()
        if text:
            self.show_tree((text, up))
            self.tree.setFocus()

    def _tree_method(self) -> str | None:
        model = self.tree.model()
        index = self.tree.currentIndex()
        return model.key(index) if isinstance(model, CallTreeModel) and index.isValid() else None

    def _tree_key(self, text: str) -> bool:
        k = self.letters()
        method = self._tree_method()
        if text in (k["spark_calls"], k["spark_callers"]) and method:
            self._method_action(method, text == k["spark_callers"])
            return True
        if text == k["spark_copy"]:
            self.copy()
            return True
        return False

    def _method_action(self, method: object, up: bool) -> None:
        if isinstance(method, str) and method:
            self.find.setText(method)
            self.show_tree((method, up))
            self.show_tab("calls")
            self.tree.setFocus()

    def _tree_menu(self, pos) -> None:
        index = self.tree.indexAt(pos).siblingAtColumn(0)
        method = self._tree_method()
        if not index.isValid() or not method:
            return
        tree, model = self.tree, self.tree.model()
        branch = [
            ("Expand all below	*", lambda: tree.expandRecursively(index)),
            ("Collapse all below", lambda: tree.collapse_below(index)),
            ("Collapse everything", tree.collapseAll),
        ]
        self._menu_for(method, tree.viewport().mapToGlobal(pos), branch if model.hasChildren(index) else branch[2:])

    def _method_menu(self, table: Table, pos) -> None:
        method = table.data_at(table.indexAt(pos).row()) if table.indexAt(pos).isValid() else None
        if isinstance(method, str):
            self._menu_for(method, table.viewport().mapToGlobal(pos))

    def _menu_for(self, method: str, where, first: Sequence[tuple[str, Callable[[], object]]] = ()) -> None:
        menu = QMenu(self)
        for text, act in first:
            menu.addAction(text, act)
        if first:
            menu.addSeparator()
        menu.addAction("What it calls", lambda: self._method_action(method, False))
        menu.addAction("Who calls it", lambda: self._method_action(method, True))
        menu.addSeparator()
        menu.addAction("Copy the method's name", lambda: self._copy(method, "Copied the name"))
        menu.addAction("Copy what it calls, as text for an LLM", lambda: self._copy_focus(method, False))
        menu.addAction("Copy who calls it, as text for an LLM", lambda: self._copy_focus(method, True))
        menu.exec(where)

    def _copy_focus(self, method: str, up: bool) -> None:
        p, name, thread, windows, fold = self.profile, self.name_, self.thread, self.windows, self.fold()
        if p is not None:
            self._call(
                lambda: spark.focus_report(p, name, method, up, thread, windows, fold=fold),
                lambda text: self._copy(text, f"Copied {text.count(chr(10)) + 1} lines"),
            )

    def _mod_methods(self, mod: object) -> None:
        if isinstance(mod, str):
            self.methods_filter.setText(mod.replace(" (package)", "?"))
            self.show_tab("methods")

    # --- entities

    def _chunk_menu(self, pos, table: "Table | None" = None) -> None:
        table = table or self.chunks
        index = table.indexAt(pos)
        if index.isValid():
            where = table.data_at(index.row())
            menu = QMenu(self)
            menu.addAction("Copy a /tp command to this chunk", lambda: self._copy_tp(where))
            menu.exec(table.viewport().mapToGlobal(pos))

    def _copy_tp(self, where: object) -> None:
        if isinstance(where, tuple):
            self._copy(f"/tp {where[0]} ~ {where[1]}", f"Copied /tp {where[0]} ~ {where[1]}")

    # --- the text report tab

    def _view(self) -> Callable[[], str]:
        name, method, up, thread, windows = self.name_, self.method, self.up, self.thread, self.windows
        pair = self._pair()
        if pair is not None:
            (a, a_name), (b, b_name) = pair
            return lambda: spark.heap_compare(a, a_name, b, b_name)
        if self.heap is not None:
            heap = self.heap
            return lambda: spark.heap_report(heap, name)
        profile = self.profile
        fold = self.fold()
        if method is None:
            return lambda: spark.summary(profile, name, thread, windows, fold=fold)
        return lambda: spark.focus_report(profile, name, method, up, thread, windows, fold=fold)

    def _put(self, text: str, row: int) -> None:
        self.text = text
        self.report.show_text(text, row)
        self._enable_report_buttons()
        where = [self.name_]
        if self.profile is not None and self.profile.threads:
            where.append(self.thread or spark.pick_thread(self.profile, None).name.lower())
        if self.windows:
            where.append(f"minute {', '.join(map(str, self.windows))}")
        if self.heap is not None:
            view = f"compared with {self.other[1]}" if self.other else "heap summary"
        elif self.profile is not None and self.profile.health:
            view = "health report"
        elif self.method is None:
            view = "summary"
        else:
            view = f"{'callers of' if self.up else 'calls of'} {self.method}"
        self._say(f"{' · '.join(where)}   ·   report: {view}")

    def _go(self, **changes: object) -> None:
        """Switch the report to another view, remembering this one for Esc."""
        before = (self.method, self.up, self.windows, self.report.row())
        for key, value in changes.items():
            setattr(self, key, value)

        def shown(text: str) -> None:
            self.history.append(before)
            self._put(text, 0)
            if "windows" in changes:
                self._refresh_digest()

        def failed() -> None:
            self.method, self.up, self.windows, _ = before

        self._call(self._view(), shown, failed, kinds=("report",))

    def _enable_report_buttons(self) -> None:
        self.back_button.setEnabled(bool(self.history))
        self.summary_button.setEnabled(self.method is not None)

    def back(self) -> None:
        if not self.history:
            return
        windows = self.windows
        self.method, self.up, self.windows, row = self.history.pop()
        self._call(self._view(), lambda text: self._put(text, row), kinds=("report",))
        if self.windows != windows:
            self._refresh_digest()

    def summary(self) -> None:
        """Straight back to the summary (minute kept)."""
        if self.profile is None and self.heap is None:
            return
        self.history.clear()
        self.method = None
        self._call(self._view(), lambda text: self._put(text, 0), kinds=("report",))

    def dig(self) -> None:
        if self.profile is None:
            return
        line = self.report.line()
        window = window_on_line(line)
        if window is not None:
            self._go(windows=None if self.windows == [window] else [window])
            return
        method = method_on_line(line)
        if method:
            self._go(method=method, up=False)

    def tree_report(self, up: bool) -> None:
        if self.profile is None:
            return
        method = method_on_line(self.report.line())
        if not method:
            self._say("Put the cursor on a line with a method first", True)
            return
        self._go(method=method, up=up)

    def _copy(self, text: str, said: str) -> None:
        QApplication.clipboard().setText(text)
        self._say(said)

    def copy(self) -> None:
        if self.text:
            self._copy(self.text, f"Copied the report, {self.text.count(chr(10)) + 1} lines")

    def _key(self, key: int, text: str) -> bool:
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.dig()
            return True
        k = self.letters()
        actions = {
            k["spark_calls"]: lambda: self.tree_report(False),
            k["spark_callers"]: lambda: self.tree_report(True),
            k["spark_summary"]: self.summary,
            k["spark_copy"]: self.copy,
        }
        if text in actions:
            actions[text]()
            return True
        if key == Qt.Key.Key_Backspace:
            self.back()
            return True
        return False

    def keyPressEvent(self, event) -> None:
        """Keys no child took (focus on a button or the tabs): Esc steps back in the call tree, and on the
        text report its keys still work. Nothing here closes the window."""
        key = self.tab_keys[self.tabs.currentIndex()] if self.tabs.currentIndex() >= 0 else ""
        plain = _plain(event)
        if event.key() == Qt.Key.Key_Escape and key == "calls" and self.focus is not None:
            self.show_tree(None)
        elif event.key() == Qt.Key.Key_Escape and key == "report":
            self.back()
        elif not (key == "report" and plain and self._key(event.key(), event.text())):
            super().keyPressEvent(event)
