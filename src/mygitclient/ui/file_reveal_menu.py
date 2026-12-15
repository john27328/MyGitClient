from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from weakref import WeakMethod, ref

from PySide6.QtCore import QObject, QPoint, Qt, Slot
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu, QPlainTextEdit, QWidget


def nearest_existing_path(path: Path) -> Path | None:
    return next((candidate for candidate in (path, *path.parents) if candidate.exists()), None)


def add_open_with_action(menu: QMenu, *, enabled: bool = True) -> QAction:
    action = menu.addAction("Open with…")
    action.setObjectName("openFileWithAction")
    action.setEnabled(enabled and sys.platform == "win32")
    return action


class FileRevealMenu(QObject):
    """Add file navigation while keeping the editor's standard text actions."""

    def __init__(
        self, widget: QWidget, *, reveal: Callable[[], None], has_file: Callable[[], bool],
        open_with: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(widget)
        # The widget owns this QObject. Holding the widget or its controller's
        # bound methods here would form a Python cycle, delaying QWidget deletion
        # until cyclic GC (which can run inside a Qt paint callback).
        self._widget = ref(widget)
        self._reveal = WeakMethod(reveal)
        self._has_file = WeakMethod(has_file)
        self._open_with = WeakMethod(open_with) if open_with is not None else None
        widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        widget.customContextMenuRequested.connect(self._show_menu)

    @Slot(QPoint)
    def _show_menu(self, position: QPoint) -> None:
        widget = self._widget()
        reveal = self._reveal()
        has_file = self._has_file()
        if widget is None or reveal is None or has_file is None:
            return
        menu = (
            widget.createStandardContextMenu()
            if isinstance(widget, QPlainTextEdit) else QMenu(widget)
        )
        if menu.actions():
            menu.addSeparator()
        open_with = self._open_with() if self._open_with is not None else None
        if open_with is not None:
            open_action = add_open_with_action(menu, enabled=has_file())
            open_action.triggered.connect(open_with)
        action = menu.addAction("Show in File Manager")
        action.setObjectName("revealFileAction")
        action.setEnabled(has_file())
        action.triggered.connect(reveal)
        source = widget.viewport() if isinstance(widget, QPlainTextEdit) else widget
        try:
            menu.exec(source.mapToGlobal(position))
        finally:
            menu.deleteLater()
