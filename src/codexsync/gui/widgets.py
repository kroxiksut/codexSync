"""Qt building blocks every screen shares.

Nothing here knows what codexSync does. It is the vocabulary screens are drawn
in -- a card, a banner, a table, a confirmation -- plus the one piece of
plumbing that must be exactly right everywhere: moving a controller call off
the UI thread and bringing its result back onto it.

That plumbing is centralised for a reason. A PySide signal connected to a plain
Python callable runs the callable in the thread that emitted it, so a result
delivered that way would touch widgets from a worker thread -- a crash that
only shows up under load. `JobRunner` is a QObject living on the UI thread, and
results are delivered to its slot, which Qt queues onto that thread.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import itertools
import math
import time
from typing import Any, Callable, Iterable, Sequence

from PySide6.QtCore import QEvent, QModelIndex, QObject, QRunnable, QSize, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import QColor, QKeySequence, QShortcut, QTextLayout
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractScrollArea,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QTabBar,
    QTableWidget,
    QTableWidgetItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import theme
from .controller import Failure, Outcome
from .jobs import EVENT_LIMIT
from ..progress import ProgressEvent, ProgressObserver

#: A long read reports once per file; the window is redrawn far less often.
PROGRESS_INTERVAL_MS = 100
#: Where a cell keeps what it sorts by (`Cell.sort`).
SORT_ROLE = Qt.UserRole + 1


# --- the mouse wheel --------------------------------------------------------


class WheelGuard(QObject):
    """The wheel scrolls the page, not whatever field the pointer passes over.

    Qt's default is that a number field or a drop-down changes its value under
    the wheel, and a tab bar switches tabs, as soon as the pointer is over it:
    scrolling down Settings silently changed values and flipped tabs. A field
    takes the wheel only once it has been clicked into (focus policy
    ``StrongFocus``, so the wheel itself never focuses it); a tab bar never
    does. The wheel event goes to the nearest scrolling ancestor instead.
    """

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        kind = event.type()
        if kind == QEvent.Type.Polish and isinstance(obj, (QAbstractSpinBox, QComboBox)):
            obj.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            return False
        if kind != QEvent.Type.Wheel or not isinstance(obj, QWidget):
            return False
        if isinstance(obj, QTabBar) or (
            isinstance(obj, (QAbstractSpinBox, QComboBox)) and not obj.hasFocus()
        ):
            scroller = _scroll_ancestor(obj)
            if scroller is not None:
                QApplication.sendEvent(scroller.verticalScrollBar(), event)
            return True
        return False


def _scroll_ancestor(widget: QWidget) -> QAbstractScrollArea | None:
    parent = widget.parentWidget()
    while parent is not None:
        if isinstance(parent, QAbstractScrollArea):
            return parent
        parent = parent.parentWidget()
    return None


def install_wheel_guard(app: QApplication) -> WheelGuard:
    """Install the guard on ``app`` once; later calls return the same one."""
    existing = getattr(app, "_codexsync_wheel_guard", None)
    if isinstance(existing, WheelGuard):
        return existing
    guard = WheelGuard(app)
    app.installEventFilter(guard)
    app._codexsync_wheel_guard = guard  # type: ignore[attr-defined]
    return guard


# --- jobs --------------------------------------------------------------------


class _JobSignals(QObject):
    finished = Signal(object)
    progress = Signal(object)
    events = Signal(object)


class _Job(QRunnable):
    """One controller call, off the UI thread.

    The safety check is *not* moved here. It stays where `app.py` performs it,
    immediately before the commit, so a Codex that starts while this job is
    running still stops the write.

    A call that accepts one reports how far it has got. The report crosses to
    the UI thread as a signal like the result does, and is thinned to one every
    `PROGRESS_INTERVAL_MS`: a session scan calls back once per file, hundreds of
    times a second, and queueing all of that would make the window slower than
    the work it is describing.
    """

    def __init__(self, token: int, call: Callable[..., Outcome], *, with_progress: bool = False) -> None:
        super().__init__()
        self._token = token
        self._call = call
        self._with_progress = with_progress
        self._last_report = 0.0
        self._pending_report = None
        self._pending_events: deque[ProgressEvent] = deque(maxlen=EVENT_LIMIT)
        self.signals = _JobSignals()

    def _report(self, phase: str, done: int, total: int) -> None:  # pragma: no cover - worker thread
        self._pending_report = (phase, done, total)
        self._flush_progress(force=bool(total and done >= total))

    def _report_event(self, event: ProgressEvent) -> None:
        self._pending_events.append(event)
        self._flush_progress()

    def _flush_progress(self, *, force: bool = False) -> None:
        if self._pending_report is None and not self._pending_events:
            return
        now = time.monotonic() * 1000
        if not force and now - self._last_report < PROGRESS_INTERVAL_MS:
            return
        self._last_report = now
        try:
            if self._pending_report is not None:
                self.signals.progress.emit((self._token, *self._pending_report))
            if self._pending_events:
                self.signals.events.emit((self._token, tuple(self._pending_events)))
        except RuntimeError:
            pass
        self._pending_report = None
        self._pending_events.clear()

    @Slot()
    def run(self) -> None:  # pragma: no cover - exercised only with a running pool
        self.deliver(self.outcome())

    def outcome(self) -> Outcome:
        """Call, and turn anything the call raised into a failure the page can show.

        A controller call already translates the core's refusals, but a
        screen's own wrapper around it can still raise. Letting that escape
        the worker thread would mean no result is ever delivered, and the
        page's busy flag -- cleared only by the result -- stays set for good.
        """
        try:
            if self._with_progress:
                return self._call(progress=ProgressObserver(self._report, self._report_event))
            return self._call()
        except Exception as exc:  # noqa: BLE001 - reported as a bug, never swallowed
            return Outcome(failure=Failure.UNEXPECTED, message=f"{type(exc).__name__}: {exc}")
        finally:
            self._flush_progress(force=True)

    def deliver(self, outcome: Outcome) -> None:  # pragma: no cover - worker thread
        try:
            self.signals.finished.emit((self._token, outcome))
        except RuntimeError:
            # The window closed while this ran; there is nobody left to tell.
            # The core finished or refused on its own terms either way.
            pass


class JobRunner(QObject):
    """Starts jobs and delivers each result on the UI thread, exactly once."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pool = QThreadPool.globalInstance()
        self._tokens = itertools.count(1)
        self._pending: dict[int, tuple[_Job, Callable[[Outcome], None]]] = {}
        self._abandoned: dict[int, _Job] = {}
        self._abandonable: set[int] = set()
        self._watchers: dict[int, Callable[[str, int, int], None]] = {}

    def start(
        self,
        call: Callable[..., Outcome],
        done: Callable[[Outcome], None],
        progress: Callable[[str, int, int], None] | None = None,
        *,
        abandonable: bool = False,
    ) -> int:
        token = next(self._tokens)
        job = _Job(token, call, with_progress=progress is not None)
        job.setAutoDelete(False)
        job.signals.finished.connect(self._deliver)
        if progress is not None:
            job.signals.progress.connect(self._report)
            job.signals.events.connect(self._report_events)
            self._watchers[token] = progress
        # Held until delivery: a QRunnable collected mid-run takes its signals
        # object with it and the result never arrives.
        self._pending[token] = (job, done)
        if abandonable:
            self._abandonable.add(token)
        self._pool.start(job)
        return token

    @Slot(object)
    def _report(self, payload: object) -> None:
        """A progress report, now on the UI thread."""
        token, phase, done, total = payload  # type: ignore[misc]
        watcher = self._watchers.get(token)
        if watcher is not None and token in self._pending:
            watcher(phase, done, total)

    @Slot(object)
    def _report_events(self, payload: object) -> None:
        token, events = payload  # type: ignore[misc]
        watcher = getattr(self._watchers.get(token), "events", None)
        if watcher is not None and token in self._pending:
            watcher(events)

    @property
    def busy(self) -> bool:
        return bool(self._pending)

    def abandon(self, token: int) -> bool:
        """Stop waiting for a job. The job itself runs to its end; its result is dropped.

        There is no way to interrupt a thread safely, and none is needed for
        the jobs this is offered for: a read-only scan finishing unobserved
        changes nothing. The job object stays referenced until it finishes, or
        Qt would delete it under the running thread.
        """
        if token not in self._abandonable:
            return False
        self._abandonable.remove(token)
        entry = self._pending.pop(token)
        self._abandoned[token] = entry[0]
        self._watchers.pop(token, None)
        return True

    @Slot(object)
    def _deliver(self, payload: object) -> None:
        token, outcome = payload  # type: ignore[misc]
        self._abandoned.pop(token, None)
        self._abandonable.discard(token)
        self._watchers.pop(token, None)
        entry = self._pending.pop(token, None)
        if entry is not None:
            entry[1](outcome)


# --- text ----------------------------------------------------------------------


def human_size(size: int) -> str:
    """`1.3 GiB`: bytes in the largest unit that keeps the number readable."""
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return str(size)  # pragma: no cover - the loop always returns


def label(text: str = "", name: str | None = None, *, wrap: bool = False, selectable: bool = True) -> QLabel:
    widget = QLabel(text)
    if name:
        widget.setObjectName(name)
    widget.setWordWrap(wrap)
    if selectable:
        widget.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return widget


def command(text: str) -> QLabel:
    """A command or an id the user may copy: monospace, selectable."""
    widget = label(text, "command", wrap=True)
    return widget


def set_tone(widget: QLabel, tone: str | None, palette: theme.Palette) -> None:
    """Colour a line of text by tone, or give it back the palette's own colour."""
    if tone is None:
        widget.setStyleSheet("")
    else:
        widget.setStyleSheet(f"color: {theme.tone_colour(tone, palette)};")


# --- containers -----------------------------------------------------------------


def card(
    title: str | None = None, summary: QLabel | None = None, *, wrap_summary: bool = False,
) -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(22, 16, 22, 18)
    layout.setSpacing(10)
    if title is not None or summary is not None:
        header = QHBoxLayout()
        header.addWidget(label(title or "", "cardTitle"), stretch=0 if wrap_summary else 1)
        if summary is not None:
            summary.setObjectName("cardSummary")
            if wrap_summary:
                # A summary is a sentence, longer in some languages and under a
                # wider font. Beside the title it made the card wider than its
                # page, which then scrolled sideways (CS-566). It wraps into
                # the room there is and keeps its place at the card's right edge.
                summary.setWordWrap(True)
                summary.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            header.addWidget(summary, stretch=1 if wrap_summary else 0)
        layout.addLayout(header)
    return frame, layout


class _ContentHeight(QObject):
    """Keeps a frame's minimum height at what its wrapped text needs (CS-484)."""

    def __init__(self, frame: QFrame) -> None:
        super().__init__(frame)
        self.frame = frame
        frame.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt's name
        if event.type() in (QEvent.Resize, QEvent.LayoutRequest, QEvent.Show):
            self.update()
        return False

    def update(self) -> None:
        layout = self.frame.layout()
        if layout is None:
            return
        needed = layout.totalHeightForWidth(self.frame.width())
        if needed < 0:
            needed = layout.totalMinimumSize().height()
        if needed != self.frame.minimumHeight():
            self.frame.setMinimumHeight(needed)


def keep_content_height(frame: QFrame) -> None:
    """Never let a parent squeeze ``frame`` below its wrapped text.

    A ``QSplitter`` (and a layout) sizes a child by its minimum size hint,
    which knows nothing of a label that wrapped onto a second line at the
    current width; the child is then drawn shorter than its text and its
    lines overlap. The minimum height here follows ``heightForWidth`` at
    whatever width the frame has now.
    """
    _ContentHeight(frame).update()


def row(*widgets: QWidget, stretch_last: bool = True, spacing: int = 10) -> QHBoxLayout:
    layout = QHBoxLayout()
    layout.setSpacing(spacing)
    for widget in widgets:
        layout.addWidget(widget)
    if stretch_last:
        layout.addStretch(1)
    return layout


def button(text: str, *, primary: bool = False, danger: bool = False) -> QPushButton:
    widget = QPushButton(text)
    if primary:
        widget.setObjectName("primary")
    elif danger:
        widget.setObjectName("danger")
    return widget


class Banner(QFrame):
    """A tinted strip with a dot, a headline and a sentence underneath."""

    def __init__(self, *, actions_below: bool = False) -> None:
        super().__init__()
        self.setObjectName("banner")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(18, 12, 14, 12)
        layout.setSpacing(12)
        self.dot = label("●", "bannerDot", selectable=False)
        layout.addWidget(self.dot, alignment=Qt.AlignTop)
        texts = QVBoxLayout()
        texts.setSpacing(3)
        self.title = label("", "bannerTitle", wrap=True)
        self.detail = label("", wrap=True)
        texts.addWidget(self.title)
        texts.addWidget(self.detail)
        layout.addLayout(texts, stretch=1)
        self.actions = QHBoxLayout()
        if actions_below:
            # A long headline (a file path) keeps the full width and the
            # buttons never get squeezed beside it in a narrow window.
            self.actions.setContentsMargins(0, 6, 0, 0)
            self.actions.addStretch(1)
            texts.addLayout(self.actions)
        else:
            layout.addLayout(self.actions)

    def show_message(self, tone: str, title: str, detail: str, palette: theme.Palette) -> None:
        self.title.setText(title)
        self.detail.setText(detail)
        self.detail.setVisible(bool(detail))
        self.setStyleSheet(theme.banner_style(tone, palette))
        # A neutral strip is a caption, not a status: a dot would claim one.
        self.dot.setVisible(tone != "neutral" and bool(title))
        # A banner that carries a button stays, or the button would vanish with it.
        self.setVisible(bool(title or detail) or any(
            self.actions.itemAt(index).widget() is not None for index in range(self.actions.count())
        ))


# --- tables ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Cell:
    """One table cell: text, an optional tone, and what the row carries."""

    text: str
    tone: str | None = None
    tooltip: str | None = None
    muted: bool = False
    data: Any = None
    #: What a sortable table orders this cell by, instead of its text: a
    #: status sorts by how bad it is, not alphabetically (CS-338).
    sort: Any = None


class _SortItem(QTableWidgetItem):
    """A cell that sorts by `Cell.sort` when it has one."""

    def __lt__(self, other: QTableWidgetItem) -> bool:  # noqa: D105 - Qt protocol
        mine, theirs = self.data(SORT_ROLE), other.data(SORT_ROLE)
        if mine is not None and theirs is not None:
            try:
                return mine < theirs
            except TypeError:
                pass
        return self.text().casefold() < other.text().casefold()


class RowsTable(QTableWidget):
    """A table that asks for the height of a given number of its rows.

    A table's own size hint is 192 px whether it is empty or holds forty rows.
    Inside a scrolling page (`Screen.scrollable`) an empty list then kept room
    it did not need and a long one got no more than a short one, while what the
    page is for -- its actions -- sat further down (CS-566). This one asks for
    its header and its rows, counting at least ``at_least`` and at most
    ``at_most``. A layout may still give it more (a stretch does), and it
    scrolls inside whatever it has. Its rows are as tall as a line of their
    text, whatever the font.
    """

    #: What `_fit_rows` measures a line of text by: Latin, Cyrillic and CJK.
    _LINE_SAMPLE = "AaД国"

    def __init__(self, rows: int, columns: int, at_least: int, at_most: int) -> None:
        super().__init__(rows, columns)
        self._counted = (at_least, at_most)
        # What it asks for follows its rows, and a layout hears of a changed
        # size hint only from updateGeometry(). Of rows leaving, Qt tells the
        # view by the model's signal alone: it does not call the view's own
        # `rowsRemoved` there. The model's two signals stand for both ways.
        self.model().rowsInserted.connect(self._rows_changed)
        self.model().rowsRemoved.connect(self._rows_changed)

    def _rows_changed(self, *_: QModelIndex) -> None:
        self.updateGeometry()

    def changeEvent(self, event) -> None:  # noqa: N802 - Qt's name
        super().changeEvent(event)
        # A row is as tall as a line of its text. The height Qt gives a row
        # lags behind a larger font -- it knows nothing of the theme's padding
        # -- and the text of every cell was cut top and bottom (CS-566).
        if event.type() in (QEvent.FontChange, QEvent.StyleChange):
            self._fit_rows()

    def _fit_rows(self) -> None:
        # One measurement, whatever the number of rows: the height of a line
        # in the table's font. A CJK fallback font is the taller one, so the
        # sample carries a character of each script the window speaks.
        layout = QTextLayout(self._LINE_SAMPLE, self.font())
        layout.beginLayout()
        layout.createLine()
        layout.endLayout()
        needed = (
            math.ceil(layout.lineAt(0).height())
            + 2 * theme.TABLE_CELL_VERTICAL_PADDING
            + theme.TABLE_CELL_BORDER
        )
        header = self.verticalHeader()
        if header.defaultSectionSize() != needed:
            header.setDefaultSectionSize(needed)
            self.updateGeometry()

    def _asked_height(self) -> int:
        # The font is the stylesheet's only once the table is polished.
        self.ensurePolished()
        at_least, at_most = self._counted
        counted = min(max(self.rowCount(), at_least), at_most)
        blank = max(0, counted - self.rowCount())
        header = self.horizontalHeader()
        return (
            header.sizeHint().height()
            + sum(self.rowHeight(row) for row in range(counted - blank))
            + blank * self.verticalHeader().defaultSectionSize()
        )

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt's name
        hint = super().sizeHint()
        return QSize(hint.width(), self._asked_height())


def table(
    headers: Sequence[str], *, stretch: int | None = None, selectable: bool = False, multi: bool = False,
    rows: tuple[int, int] | None = None,
) -> QTableWidget:
    """An empty table with these headers.

    ``rows`` is ``(at_least, at_most)``: the table then asks for its header and
    its rows, counting that many of them (`RowsTable`) -- for a list inside a
    scrolling page, where a plain table would take 192 px whatever it holds.
    """
    widget = RowsTable(0, len(headers), *rows) if rows is not None else QTableWidget(0, len(headers))
    widget.setHorizontalHeaderLabels(list(headers))
    widget.verticalHeader().setVisible(False)
    widget.setShowGrid(False)
    widget.setEditTriggers(QAbstractItemView.NoEditTriggers)
    widget.setWordWrap(False)
    widget.setAlternatingRowColors(False)
    if selectable:
        widget.setSelectionBehavior(QAbstractItemView.SelectRows)
        widget.setSelectionMode(
            QAbstractItemView.ExtendedSelection if multi else QAbstractItemView.SingleSelection
        )
    else:
        widget.setSelectionMode(QAbstractItemView.NoSelection)
        widget.setFocusPolicy(Qt.NoFocus)
    headers_view = widget.horizontalHeader()
    headers_view.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    headers_view.setHighlightSections(False)
    last = len(headers) - 1 if stretch is None else stretch
    for column in range(len(headers)):
        mode = QHeaderView.Stretch if column == last else QHeaderView.ResizeToContents
        headers_view.setSectionResizeMode(column, mode)
    return widget


def fill_table(widget: QTableWidget, rows: Iterable[Sequence[Cell | str]], palette: theme.Palette) -> None:
    rows = list(rows)
    # A sorting table moves a row the moment its first cell is set, so the
    # rest of that row's cells would land in another row. Sort once, after.
    sorting = widget.isSortingEnabled()
    widget.setSortingEnabled(False)
    try:
        _fill(widget, rows, palette)
    finally:
        widget.setSortingEnabled(sorting)


def _fill(widget: QTableWidget, rows: list, palette: theme.Palette) -> None:
    widget.setRowCount(len(rows))
    for r, cells in enumerate(rows):
        for c, cell in enumerate(cells):
            if isinstance(cell, str):
                cell = Cell(cell)
            item = _SortItem(cell.text)
            if cell.sort is not None:
                item.setData(SORT_ROLE, cell.sort)
            if cell.tooltip or cell.text:
                item.setToolTip(cell.tooltip or cell.text)
            if cell.tone is not None:
                item.setForeground(QColor(theme.tone_colour(cell.tone, palette)))
            elif cell.muted:
                item.setForeground(QColor(palette.muted_text))
            if cell.data is not None:
                item.setData(Qt.UserRole, cell.data)
            widget.setItem(r, c, item)


def selected_data(widget: QTableWidget, column: int = 0) -> list[Any]:
    """What the selected rows carry, in table order."""
    rows = sorted({index.row() for index in widget.selectionModel().selectedRows()})
    values = []
    for r in rows:
        item = widget.item(r, column)
        if item is not None:
            values.append(item.data(Qt.UserRole))
    return values


def table_text(widget: QTableWidget, rows: Iterable[int] | None = None) -> str:
    """Rows as tab-separated lines, in the order shown, with the header first."""
    columns = range(widget.columnCount())
    header = [widget.horizontalHeaderItem(c).text() if widget.horizontalHeaderItem(c) else "" for c in columns]
    chosen = range(widget.rowCount()) if rows is None else sorted(set(rows))
    lines = ["\t".join(header)] if rows is None else []
    for r in chosen:
        lines.append("\t".join(widget.item(r, c).text() if widget.item(r, c) else "" for c in columns))
    return "\n".join(lines)


def make_copyable(widget: QTableWidget, *, copy_row: str, copy_all: str) -> None:
    """Ctrl+C copies the selected rows; the context menu copies one row or all (CS-338).

    What is copied is what is shown, so a person pasting it into an issue
    sends the same words they read. The labels are passed in: a widget
    module that knew a sentence would be a second place strings live.
    """
    widget.setSelectionBehavior(QAbstractItemView.SelectRows)
    widget.setSelectionMode(QAbstractItemView.ExtendedSelection)
    widget.setFocusPolicy(Qt.StrongFocus)
    widget.setContextMenuPolicy(Qt.CustomContextMenu)

    def selected_rows() -> list[int]:
        return sorted({index.row() for index in widget.selectionModel().selectedRows()})

    def copy(text: str) -> None:
        QApplication.clipboard().setText(text)

    shortcut = QShortcut(QKeySequence.Copy, widget)
    shortcut.setContext(Qt.WidgetShortcut)
    shortcut.activated.connect(lambda: copy(table_text(widget, selected_rows())) if selected_rows() else None)

    def menu(point) -> None:  # pragma: no cover - opens a native menu
        row = widget.rowAt(point.y())
        popup = QMenu(widget)
        if row >= 0:
            rows = selected_rows() if row in selected_rows() else [row]
            popup.addAction(copy_row, lambda: copy(table_text(widget, rows)))
        popup.addAction(copy_all, lambda: copy(table_text(widget)))
        popup.exec(widget.viewport().mapToGlobal(point))

    widget.customContextMenuRequested.connect(menu)


# --- inputs ------------------------------------------------------------------------


class PathField(QWidget):
    """A path the user can type or pick. Picking never creates anything."""

    def __init__(
        self, browse_text: str, *, directory: bool = True, any_file: bool = False,
        dialog_title: str = "", accept_text: str = "",
    ) -> None:
        super().__init__()
        self._directory = directory
        #: The file may exist or not yet exist. This is never a "save" dialog:
        #: that one is titled and buttoned "Save" and asks to replace a file
        #: that exists, when picking an existing file here means opening it.
        self._any_file = any_file
        self._dialog_title = dialog_title
        self._accept_text = accept_text
        #: Turns what the dialog returned into what the field holds, e.g. a
        #: parent folder into the not-yet-existing folder inside it.
        self.picked = None
        #: Called with the field's new text after the user picked something.
        self.chosen = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        self.edit = QLineEdit()
        layout.addWidget(self.edit, stretch=1)
        self.browse = QPushButton(browse_text)
        self.browse.clicked.connect(self._pick)
        layout.addWidget(self.browse)

    def text(self) -> str:
        return self.edit.text().strip()

    def setText(self, value: str) -> None:  # noqa: N802 - mirrors QLineEdit
        self.edit.setText(value)

    def _pick(self) -> None:  # pragma: no cover - opens a native dialog
        start = self.text()
        if self._directory:
            chosen = QFileDialog.getExistingDirectory(self, self._dialog_title, start)
        elif self._any_file:
            dialog = QFileDialog(self, self._dialog_title, start, "TOML (*.toml)")
            # AcceptSave is the only mode that lets a name that does not exist
            # yet through; the overwrite question and the "Save" caption are
            # what made picking an existing config look like replacing it.
            dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
            dialog.setFileMode(QFileDialog.FileMode.AnyFile)
            dialog.setOption(QFileDialog.Option.DontConfirmOverwrite, True)
            dialog.setDefaultSuffix("toml")
            if self._accept_text:
                dialog.setLabelText(QFileDialog.DialogLabel.Accept, self._accept_text)
            chosen = dialog.selectedFiles()[0] if dialog.exec() and dialog.selectedFiles() else ""
        else:
            chosen, _ = QFileDialog.getOpenFileName(self, self._dialog_title, start, "TOML (*.toml)")
        if chosen:
            self.take(chosen)

    def take(self, chosen: str) -> None:
        """Put what a dialog returned into the field, as if the user picked it."""
        self.edit.setText(self.picked(chosen) if self.picked is not None else chosen)
        if self.chosen is not None:
            self.chosen(self.text())


class PathTreeDialog(QDialog):
    """Pick `include_roots` from the two state directories, one level at a time.

    The listing comes from the core (`app.list_sync_candidates`) -- the window
    never opens `.codex` itself -- and arrives already stripped of anything
    holding a token, so there is no checkbox to tick by mistake. What the core
    marks as semantic-owned is shown and disabled with its reason beside it:
    such a path is not copied by `sync` at all, and hiding it would leave
    someone hunting for `sessions` in a list where it cannot appear.

    Every sentence is passed in. A widget module that knew one would be a
    second place strings live.
    """

    #: Marks a node whose children have not been listed yet.
    UNREAD = "codexsync.unread"

    def __init__(
        self,
        parent: QWidget | None,
        *,
        title: str,
        list_children: Callable[[str], Iterable[Any]],
        selected: Iterable[str],
        texts: dict,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(560, 520)
        self._list_children = list_children
        self._texts = texts
        self._selected: set[str] = {str(item).strip() for item in selected if str(item).strip()}

        layout = QVBoxLayout(self)
        layout.addWidget(label(texts["hint"], wrap=True))
        self.tree = QTreeWidget()
        self.tree.setColumnCount(2)
        self.tree.setHeaderLabels([texts["column.path"], texts["column.note"]])
        self.tree.itemExpanded.connect(self._expand)
        self.tree.itemChanged.connect(self._toggled)
        layout.addWidget(self.tree, stretch=1)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText(texts["ok"])
        buttons.button(QDialogButtonBox.Cancel).setText(texts["cancel"])
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._fill(self.tree.invisibleRootItem(), "")

    # --- building ----------------------------------------------------------

    def _fill(self, parent: Any, relative: str) -> None:
        blocked = self.tree.blockSignals(True)
        try:
            for candidate in self._list_children(relative):
                item = QTreeWidgetItem(parent)
                item.setText(0, candidate.name)
                item.setData(0, Qt.UserRole, candidate.relative)
                item.setText(1, self._note(candidate))
                if candidate.semantic_owned:
                    item.setFlags(Qt.ItemIsEnabled)
                else:
                    item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                    item.setCheckState(0, self._state(candidate.relative))
                if candidate.is_dir:
                    QTreeWidgetItem(item).setData(0, Qt.UserRole, self.UNREAD)
        finally:
            self.tree.blockSignals(blocked)

    def _note(self, candidate: Any) -> str:
        parts = []
        if candidate.semantic_owned:
            parts.append(self._texts["semantic"])
        if candidate.excluded_by_glob:
            parts.append(self._texts["excluded"])
        if not candidate.local:
            parts.append(self._texts["cloud_only"])
        elif not candidate.cloud:
            parts.append(self._texts["local_only"])
        return self._texts["separator"].join(parts)

    def _state(self, relative: str) -> Qt.CheckState:
        if relative in self._selected:
            return Qt.Checked
        prefix = relative + "/"
        if any(chosen.startswith(prefix) for chosen in self._selected):
            return Qt.PartiallyChecked
        return Qt.Unchecked

    def _expand(self, item: QTreeWidgetItem) -> None:
        first = item.child(0)
        if first is None or first.data(0, Qt.UserRole) != self.UNREAD:
            return
        item.removeChild(first)
        self._fill(item, item.data(0, Qt.UserRole))

    def _toggled(self, item: QTreeWidgetItem, column: int) -> None:
        if column != 0:
            return
        relative = item.data(0, Qt.UserRole)
        if not relative or relative == self.UNREAD:
            return
        if item.checkState(0) == Qt.Checked:
            # Choosing a folder covers everything under it; keeping a child
            # beside its parent would write the same root twice.
            prefix = relative + "/"
            self._selected = {
                chosen for chosen in self._selected if not chosen.startswith(prefix)
            }
            self._selected.add(relative)
        else:
            self._selected.discard(relative)
        self._refresh_states()

    def _refresh_states(self) -> None:
        blocked = self.tree.blockSignals(True)
        try:
            stack = [self.tree.invisibleRootItem().child(i)
                     for i in range(self.tree.invisibleRootItem().childCount())]
            while stack:
                item = stack.pop()
                relative = item.data(0, Qt.UserRole)
                if relative and relative != self.UNREAD and item.flags() & Qt.ItemIsUserCheckable:
                    item.setCheckState(0, self._state(relative))
                stack.extend(item.child(i) for i in range(item.childCount()))
        finally:
            self.tree.blockSignals(blocked)

    # --- result ------------------------------------------------------------

    def chosen(self) -> list[str]:
        """The picked roots, in the order the text box would hold them."""
        return sorted(self._selected)


def machine_combo(names: Iterable[str], current: str, *, placeholder: str = "") -> QComboBox:
    """An editable choice of machine name: the config's names, or anything typed."""
    widget = QComboBox()
    widget.setEditable(True)
    widget.setMinimumWidth(180)
    for name in names:
        widget.addItem(name)
    widget.setEditText(current)
    if placeholder:
        widget.lineEdit().setPlaceholderText(placeholder)
    return widget


def field(widget: QWidget, hint: str | None = None) -> QWidget:
    """An input with its explanation directly underneath, as one form cell.

    A wrapped label given its own form row makes QFormLayout reserve height for
    the widest imaginable wrap, which spreads a form over the whole page.
    """
    cell = QWidget()
    layout = QVBoxLayout(cell)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(3)
    layout.addWidget(widget)
    if hint:
        note = label(hint, "muted", wrap=True)
        layout.addWidget(note)
    return cell


def vbox(*items: QWidget | QHBoxLayout | QVBoxLayout, spacing: int = 8) -> QVBoxLayout:
    layout = QVBoxLayout()
    layout.setSpacing(spacing)
    for item in items:
        if isinstance(item, QWidget):
            layout.addWidget(item)
        else:
            layout.addLayout(item)
    return layout


__all__ = [
    "Banner",
    "WheelGuard",
    "install_wheel_guard",
    "Cell",
    "JobRunner",
    "PathField",
    "button",
    "card",
    "command",
    "field",
    "fill_table",
    "label",
    "machine_combo",
    "row",
    "selected_data",
    "set_tone",
    "table",
    "vbox",
]
