"""PyQt6 desktop GUI for :mod:`network_limiter`.

This module is optional and only imported when the GUI is launched. Install
the GUI dependencies with the ``[gui]`` extra::

    pip install "network-limiter[gui]"

Run it with::

    network-limiter          # console/gui entry point
    python -m network_limiter

The window provides a live per-process throughput table, a toolbar, a status
bar with an Administrator indicator, and per-row inline editing of the
download/upload caps (double-click a *Limit* cell).
"""

from __future__ import annotations

import ctypes
import sys

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QAction, QBrush, QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QSpinBox,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from .core import MAX_LIMIT_KBS, NetworkLimiter

# Table column indices.
COL_APP = 0
COL_PID = 1
COL_DOWN = 2
COL_UP = 3
COL_LIMIT_DOWN = 4
COL_LIMIT_UP = 5
COL_STATUS = 6

DARK_QSS = """
QMainWindow, QWidget { background-color: #1e1f26; color: #e6e6e6; }
QLabel { color: #c8c8c8; }
QLineEdit {
    background-color: #2a2c36; border: 1px solid #3a3d4a; border-radius: 6px;
    padding: 6px 10px; color: #f0f0f0; selection-background-color: #3d7eff;
}
QLineEdit:focus { border: 1px solid #3d7eff; }
QToolBar {
    background-color: #16171d; border: none; padding: 6px; spacing: 6px;
}
QToolBar QToolButton {
    background-color: #2a2c36; border: 1px solid #3a3d4a; border-radius: 6px;
    padding: 6px 12px; color: #f0f0f0;
}
QToolBar QToolButton:hover { background-color: #3a3d4a; }
QToolBar QToolButton:pressed { background-color: #3d7eff; }
QTableWidget {
    background-color: #23252e; alternate-background-color: #262833;
    gridline-color: #33353f; border: 1px solid #33353f; border-radius: 8px;
    selection-background-color: #2f5bd7; selection-color: #ffffff;
}
QHeaderView::section {
    background-color: #16171d; color: #b8b8b8; padding: 8px;
    border: none; border-right: 1px solid #2a2c36; font-weight: 600;
}
QTableWidget::item { padding: 4px 6px; }
QStatusBar { background-color: #16171d; color: #b8b8b8; }
QStatusBar QLabel { padding: 2px 8px; }
QSpinBox {
    background-color: #2a2c36; border: 1px solid #3d7eff; border-radius: 4px;
    padding: 2px 4px; color: #f0f0f0;
}
QMenu { background-color: #23252e; border: 1px solid #3a3d4a; color: #e6e6e6; }
QMenu::item:selected { background-color: #2f5bd7; }
"""


def is_running_as_admin() -> bool:
    """Return ``True`` if the current process has Administrator rights."""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except OSError:
        return False


def relaunch_as_admin() -> bool:
    """Relaunch the current program elevated via the UAC prompt."""
    params = " ".join(f'"{arg}"' for arg in sys.argv)
    result = ctypes.windll.shell32.ShellExecuteW(
        None, "runas", sys.executable, params, None, 1
    )
    return result > 32


class NetworkWorker(QWidget):
    """Qt adapter that wraps :class:`NetworkLimiter` and re-emits its callbacks
    as Qt signals so the GUI receives them safely on the UI thread."""

    stats_updated = pyqtSignal(list)
    status = pyqtSignal(str)
    failed = pyqtSignal(str)
    limits_changed = pyqtSignal(dict)

    def __init__(self) -> None:
        super().__init__()
        self._limiter = NetworkLimiter(
            on_stats=self.stats_updated.emit,
            on_status=self.status.emit,
            on_error=self.failed.emit,
            on_limits_changed=self.limits_changed.emit,
        )

    def start(self) -> None:
        self._limiter.start()

    def shutdown(self) -> None:
        self._limiter.stop()

    def is_running(self) -> bool:
        return self._limiter.running

    def set_custom_limit(self, pid: int, app_name: str, down_kbs: int, up_kbs: int) -> None:
        self._limiter.set_limit(pid, down_kbs, up_kbs, app_name)

    def clear_limit(self, pid: int | None = None) -> None:
        self._limiter.clear_limit(pid)


class LimitSpinDelegate(QStyledItemDelegate):
    """Inline spin-box editor for the per-row limit columns."""

    limit_committed = pyqtSignal(int, int, int)  # row, column, value

    def createEditor(self, parent, option, index):  # noqa: N802
        spin = QSpinBox(parent)
        spin.setRange(0, MAX_LIMIT_KBS)
        spin.setSuffix(" KB/s")
        spin.setSpecialValueText("unlimited")
        return spin

    def setEditorData(self, editor, index):  # noqa: N802
        try:
            editor.setValue(int(index.data() or 0))
        except (TypeError, ValueError):
            editor.setValue(0)

    def setModelData(self, editor, model, index):  # noqa: N802
        editor.interpretText()
        value = editor.value()
        model.setData(index, str(value) if value > 0 else "")
        self.limit_committed.emit(index.row(), index.column(), value)


class MainWindow(QMainWindow):
    """Main application window."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Per-App Network Limiter")
        self.resize(960, 620)

        self.latest_rows: list[dict] = []
        self.selected_pid: int | None = None
        self.selected_name = ""
        self.active_limits: dict[int, dict[str, int | str]] = {}

        self._build_toolbar()
        self._build_central()
        self._build_statusbar()

        self.setStyleSheet(DARK_QSS)

        self.worker = NetworkWorker()
        self.worker.stats_updated.connect(self.on_stats_updated)
        self.worker.status.connect(self.on_status)
        self.worker.failed.connect(self.on_failed)
        self.worker.limits_changed.connect(self.on_limits_changed)
        self.worker.start()

    # -- construction ------------------------------------------------------

    def _build_toolbar(self) -> None:
        toolbar = QToolBar("Main")
        toolbar.setMovable(False)
        self.addToolBar(toolbar)

        self.set_limit_action = QAction("Set Limit", self)
        self.set_limit_action.setToolTip("Set a custom limit for the selected app")
        self.set_limit_action.triggered.connect(self.set_limit_for_selection)
        toolbar.addAction(self.set_limit_action)

        self.clear_selected_action = QAction("Clear Selected", self)
        self.clear_selected_action.setToolTip("Remove the limit on the selected app")
        self.clear_selected_action.triggered.connect(self.clear_selected_limit)
        toolbar.addAction(self.clear_selected_action)

        self.clear_all_action = QAction("Clear All", self)
        self.clear_all_action.setToolTip("Remove every active limit")
        self.clear_all_action.triggered.connect(self.clear_all_limits)
        toolbar.addAction(self.clear_all_action)

        toolbar.addSeparator()
        toolbar.addWidget(QLabel(" Search: "))
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Filter by app name or PID...")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self.render_table)
        self.search_edit.setMaximumWidth(280)
        toolbar.addWidget(self.search_edit)

    def _build_central(self) -> None:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(10, 10, 10, 10)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["App", "PID", "Download KB/s", "Upload KB/s", "Limit ↓", "Limit ↑", "Status"]
        )
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.on_table_context_menu)
        self.table.itemSelectionChanged.connect(self.on_table_selection_changed)

        header = self.table.horizontalHeader()
        header.setSectionResizeMode(COL_APP, QHeaderView.ResizeMode.Stretch)
        for col in (COL_PID, COL_DOWN, COL_UP, COL_LIMIT_DOWN, COL_LIMIT_UP, COL_STATUS):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)

        self.limit_delegate = LimitSpinDelegate(self.table)
        self.limit_delegate.limit_committed.connect(self.on_limit_edited)
        self.table.setItemDelegateForColumn(COL_LIMIT_DOWN, self.limit_delegate)
        self.table.setItemDelegateForColumn(COL_LIMIT_UP, self.limit_delegate)

        hint = QLabel(
            "Double-click a Limit ↓ / Limit ↑ cell to throttle an app inline. "
            "Right-click a row for more options."
        )
        hint.setStyleSheet("color: #8a8d99; padding: 2px;")

        layout.addWidget(self.table)
        layout.addWidget(hint)
        self.setCentralWidget(container)

    def _build_statusbar(self) -> None:
        self.status_label = QLabel("Starting monitor...")
        self.admin_label = QLabel()
        if is_running_as_admin():
            self.admin_label.setText("Administrator")
            self.admin_label.setStyleSheet("color: #4caf50; font-weight: 600;")
        else:
            self.admin_label.setText("Not elevated")
            self.admin_label.setStyleSheet("color: #ff6b6b; font-weight: 600;")
        self.statusBar().addWidget(self.status_label, 1)
        self.statusBar().addPermanentWidget(self.admin_label)

    # -- table rendering ---------------------------------------------------

    def _matching_rows(self) -> list[dict]:
        query = self.search_edit.text().strip().lower()
        if not query:
            return self.latest_rows
        return [
            row
            for row in self.latest_rows
            if query in row["name"].lower() or query in str(row["pid"])
        ]

    def _populate_row(self, i: int, row: dict) -> None:
        pid = row["pid"]
        limit = self.active_limits.get(pid)
        is_limited = limit is not None

        down_limit = int(limit.get("down_kbs", 0)) if limit else 0
        up_limit = int(limit.get("up_kbs", 0)) if limit else 0

        items = {
            COL_APP: QTableWidgetItem(row["name"]),
            COL_PID: QTableWidgetItem(str(pid)),
            COL_DOWN: QTableWidgetItem(f"{row['down_kbs']:.1f}"),
            COL_UP: QTableWidgetItem(f"{row['up_kbs']:.1f}"),
            COL_LIMIT_DOWN: QTableWidgetItem(str(down_limit) if down_limit else ""),
            COL_LIMIT_UP: QTableWidgetItem(str(up_limit) if up_limit else ""),
            COL_STATUS: QTableWidgetItem("Limited" if is_limited else ""),
        }

        editable = (COL_LIMIT_DOWN, COL_LIMIT_UP)
        for col, item in items.items():
            if col in editable:
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
            else:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)

        if is_limited:
            bg = QBrush(QColor(34, 80, 52))
            fg = QBrush(QColor(220, 255, 220))
            for item in items.values():
                item.setBackground(bg)
                item.setForeground(fg)

        for col, item in items.items():
            self.table.setItem(i, col, item)

    def render_table(self) -> None:
        prev_selected_pid = self.selected_pid
        rows = self._matching_rows()
        self.table.setRowCount(len(rows))

        restore_row = -1
        for i, row in enumerate(rows):
            self._populate_row(i, row)
            if row["pid"] == prev_selected_pid:
                restore_row = i

        if restore_row >= 0:
            self.table.selectRow(restore_row)

    # -- worker signal handlers --------------------------------------------

    def on_stats_updated(self, rows: list) -> None:
        self.latest_rows = rows
        self.render_table()

    def on_status(self, message: str) -> None:
        self.status_label.setText(message)

    def on_failed(self, message: str) -> None:
        self.status_label.setText(message)
        QMessageBox.critical(self, "Network Limiter Error", message)

    def on_limits_changed(self, limits: dict) -> None:
        self.active_limits = limits
        self.render_table()

    # -- limit editing -----------------------------------------------------

    def on_limit_edited(self, row: int, column: int, value: int) -> None:
        pid_item = self.table.item(row, COL_PID)
        name_item = self.table.item(row, COL_APP)
        if pid_item is None or name_item is None:
            return

        pid = int(pid_item.text())
        name = name_item.text()
        existing = self.active_limits.get(pid, {})
        down = int(existing.get("down_kbs", 0))
        up = int(existing.get("up_kbs", 0))

        if column == COL_LIMIT_DOWN:
            down = value
        elif column == COL_LIMIT_UP:
            up = value

        self.worker.set_custom_limit(pid=pid, app_name=name, down_kbs=down, up_kbs=up)

    def set_limit_for_selection(self) -> None:
        if self.selected_pid is None:
            QMessageBox.information(
                self, "No selection",
                "Select an app row, then double-click a Limit cell to set a value.",
            )
            return
        for i in range(self.table.rowCount()):
            item = self.table.item(i, COL_PID)
            if item is not None and int(item.text()) == self.selected_pid:
                self.table.editItem(self.table.item(i, COL_LIMIT_DOWN))
                return

    # -- context menu & selection ------------------------------------------

    def on_table_context_menu(self, pos) -> None:
        row = self.table.rowAt(pos.y())
        if row < 0:
            return
        pid_item = self.table.item(row, COL_PID)
        if pid_item is None:
            return

        pid = int(pid_item.text())
        self.table.selectRow(row)

        menu = QMenu(self)
        set_action = menu.addAction("Set download limit...")
        set_up_action = menu.addAction("Set upload limit...")
        clear_action = menu.addAction("Clear this app limit")
        action = menu.exec(self.table.viewport().mapToGlobal(pos))

        if action == set_action:
            self.table.editItem(self.table.item(row, COL_LIMIT_DOWN))
        elif action == set_up_action:
            self.table.editItem(self.table.item(row, COL_LIMIT_UP))
        elif action == clear_action:
            self.worker.clear_limit(pid)

    def on_table_selection_changed(self) -> None:
        selected = self.table.selectedItems()
        if not selected:
            self.selected_pid = None
            self.selected_name = ""
            return
        row = selected[0].row()
        pid_item = self.table.item(row, COL_PID)
        name_item = self.table.item(row, COL_APP)
        if pid_item is None or name_item is None:
            return
        self.selected_pid = int(pid_item.text())
        self.selected_name = name_item.text()

    def clear_selected_limit(self) -> None:
        if self.selected_pid is None:
            QMessageBox.warning(self, "No selection", "Select an app row first.")
            return
        self.worker.clear_limit(self.selected_pid)

    def clear_all_limits(self) -> None:
        self.worker.clear_limit()

    # -- shutdown ----------------------------------------------------------

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self.worker.is_running():
            self.status_label.setText("Shutting down monitor...")
            self.worker.shutdown()
        event.accept()


def main() -> None:
    """Entry point: elevate if needed, then launch the GUI."""
    if not is_running_as_admin():
        if not relaunch_as_admin():
            print("Unable to relaunch as Administrator.")
        return

    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    window = MainWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
