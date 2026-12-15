from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QPoint, QProcess, QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QWidget
from pytest import MonkeyPatch, mark
from pytestqt.qtbot import QtBot

from mygitclient.git.models import CommitFileChange, StashFilesSnapshot, StashInfo
from mygitclient.git.parsers import parse_unified_diff
from mygitclient.git.service import GitService
from mygitclient.theme import Theme
from mygitclient.ui import file_reveal_menu, main_window
from mygitclient.ui.conflict_editor import ConflictEditor
from mygitclient.ui.diff_study_panel import DiffStudyPanel
from mygitclient.ui.diff_view import DiffView
from mygitclient.ui.history_panel import HistoryPanel
from mygitclient.ui.inline_diff import InlineDiffWidget
from mygitclient.ui.main_window import MainWindow
from mygitclient.ui.review_panel import ReviewPanel
from mygitclient.workspace.reviews import ReviewSession


def _choose_open_with(widget: QWidget, position: QPoint | None = None) -> None:
    shown: list[bool] = []

    def choose() -> None:
        popup = QApplication.activePopupWidget()
        assert isinstance(popup, QMenu)
        try:
            action = next(a for a in popup.actions() if a.objectName() == "openFileWithAction")
            assert action.isEnabled()
            assert any(a.text() == "Show in File Manager" for a in popup.actions())
            shown.append(True)
            QTest.mouseClick(
                popup, Qt.MouseButton.LeftButton, pos=popup.actionGeometry(action).center()
            )
        finally:
            popup.close()

    QTimer.singleShot(0, choose)
    widget.customContextMenuRequested.emit(position if position is not None else QPoint(2, 2))
    assert shown == [True]


@mark.parametrize("surface", [
    "diff", "side_old", "side_new", "file_header", "gutter", "side_old_gutter", "side_new_gutter",
    "file_label", "result_edit", "current_edit", "incoming_edit",
    "binary_current", "binary_incoming",
])
def test_open_with_is_available_on_diff_and_conflict_surfaces(
    qtbot: QtBot, tmp_path: Path, monkeypatch: MonkeyPatch, surface: str
) -> None:
    monkeypatch.setattr(file_reveal_menu, "sys", SimpleNamespace(platform="win32"))
    settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    opened: list[object] = []
    if surface in {"file_label", "result_edit", "current_edit", "incoming_edit",
                   "binary_current", "binary_incoming"}:
        path = tmp_path / "conflict.txt"
        original = "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> topic\n"
        path.write_text(original, encoding="utf-8")
        editor = ConflictEditor()
        qtbot.addWidget(editor)
        editor.load_file(path, path.name)
        editor.file_open_with_requested.connect(opened.append)
        widget = getattr(editor, surface)
        assert isinstance(widget, QWidget)
        _choose_open_with(widget)
        assert opened == [path]
        assert path.read_text(encoding="utf-8") == original
    else:
        view = DiffView(settings)
        qtbot.addWidget(view)
        view.display_diff(
            parse_unified_diff(b"@@ -1 +1 @@\n-old\n+new\n", "folder/file.cs", staged=False),
            selection_key=None, preserve_scroll=False, whole_file_staged=False, interactive=False,
        )
        view.file_open_with_requested.connect(opened.append)
        widget = getattr(view, surface)
        assert isinstance(widget, QWidget)
        _choose_open_with(widget)
        assert opened == ["folder/file.cs"]


@mark.parametrize("kind", ["history", "study", "review", "inline"])
def test_file_lists_and_inline_preview_offer_open_with(
    qtbot: QtBot, tmp_path: Path, monkeypatch: MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(file_reveal_menu, "sys", SimpleNamespace(platform="win32"))
    change = CommitFileChange("M", "folder/file.cs")
    opened: list[object] = []
    if kind == "review":
        review = ReviewPanel()
        qtbot.addWidget(review)
        session = ReviewSession(tmp_path, "refs/heads/topic", "a" * 40, "base")
        review.show_sessions((session,))
        review.select_session(session)
        review.show_files(session, (change,))
        review.file_open_with_requested.connect(opened.append)
        tree = review.files
        panel: QWidget = review
    else:
        history = DiffStudyPanel() if kind == "study" else HistoryPanel()
        qtbot.addWidget(history)
        stash = StashInfo("stash@{0}", "a" * 40, "Saved")
        history.show_stash(stash)
        history.show_stash_files(StashFilesSnapshot(tmp_path, stash, (change,)))
        history.file_open_with_requested.connect(opened.append)
        tree = history.files
        panel = history
    panel.resize(500, 400)
    panel.show()
    item = tree.topLevelItem(0)
    assert item is not None
    if kind == "inline":
        item.setExpanded(True)
        preview = panel.findChild(InlineDiffWidget)
        assert preview is not None
        _choose_open_with(preview)
    else:
        _choose_open_with(tree, tree.visualItemRect(item).center())
    assert opened == [change]


@mark.parametrize("source", [
    "historyPanel", "diffStudyPanel", "reviewPanel", "diffView", "reviewDiffView", "studyDiffView",
    "conflictEditor",
])
def test_all_open_with_routes_use_the_working_tree_file(
    qtbot: QtBot, tmp_path: Path, monkeypatch: MonkeyPatch, source: str
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main", str(repository)],
                   check=True, capture_output=True)
    path = repository / "file name.cs"
    path.write_text("content\n", encoding="utf-8")
    window = MainWindow(
        QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat), Theme.SYSTEM
    )
    qtbot.addWidget(window)
    service = window.findChild(GitService)
    assert service is not None
    with qtbot.waitSignal(service.status_ready, timeout=5000):
        window.open_repository(repository)
    monkeypatch.setattr(main_window, "sys", SimpleNamespace(platform="win32"))
    started: list[tuple[str, list[str], str]] = []

    def start(program: str, arguments: list[str], directory: str) -> tuple[bool, int]:
        started.append((program, arguments, directory))
        return True, 1

    monkeypatch.setattr(QProcess, "startDetached", start)
    widget = (window.findChild(HistoryPanel) if source == "historyPanel"
              else window.findChild(QWidget, source))
    assert widget is not None
    if isinstance(widget, (HistoryPanel, DiffStudyPanel, ReviewPanel)):
        widget.file_open_with_requested.emit(CommitFileChange("M", path.name))
        widget.file_open_with_requested.emit(CommitFileChange("M", "../../outside.cs"))
    elif isinstance(widget, DiffView):
        widget.file_open_with_requested.emit(path.name)
        widget.file_open_with_requested.emit("../../outside.cs")
    else:
        assert isinstance(widget, ConflictEditor)
        widget.file_open_with_requested.emit(path)
    assert started == [
        ("rundll32.exe", ["shell32.dll,OpenAs_RunDLL", str(path)], str(repository))
    ]
    window.close()
