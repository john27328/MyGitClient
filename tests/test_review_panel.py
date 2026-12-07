from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QDateTime, QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu
from pytestqt.qtbot import QtBot

from mygitclient.git.models import CommitFileChange, CommitSummary
from mygitclient.ui.change_file_tree import status_color
from mygitclient.ui.review_panel import ReviewPanel
from mygitclient.workspace.reviews import ReviewSession


def test_refreshing_review_files_does_not_reselect_the_current_file(
    qtbot: QtBot, tmp_path: Path
) -> None:
    panel = ReviewPanel()
    qtbot.addWidget(panel)
    session = ReviewSession(tmp_path, "refs/heads/topic", "a" * 40, "Start point")
    change = CommitFileChange("M", "src/example.py")
    selected: list[CommitFileChange] = []
    panel.file_selected.connect(selected.append)
    panel.show_sessions((session,))
    panel.select_session(session)
    panel.show_files(session, (change,))
    item = panel.files.topLevelItem(0)

    assert item is not None
    panel.files.setCurrentItem(item)
    panel.show_files(session, (change,))

    assert selected == [change]


def test_refreshing_review_files_preserves_scroll_position(qtbot: QtBot, tmp_path: Path) -> None:
    panel = ReviewPanel()
    qtbot.addWidget(panel)
    panel.resize(640, 360)
    panel.show()
    session = ReviewSession(tmp_path, "refs/heads/topic", "a" * 40, "Start point")
    changes = tuple(CommitFileChange("M", f"src/file_{index:03}.py") for index in range(100))
    panel.show_sessions((session,))
    panel.select_session(session)
    panel.show_files(session, changes)
    scrollbar = panel.files.verticalScrollBar()
    qtbot.waitUntil(lambda: scrollbar.maximum() > 0)
    scrollbar.setValue(scrollbar.maximum() // 2)
    expected = scrollbar.value()

    panel.update_file_state(changes[0].path, True)
    qtbot.wait(10)

    assert scrollbar.value() == expected


def test_repeated_identical_review_files_do_not_rebuild_the_list(
    qtbot: QtBot, tmp_path: Path
) -> None:
    panel = ReviewPanel()
    qtbot.addWidget(panel)
    session = ReviewSession(tmp_path, "refs/heads/topic", "a" * 40, "Start point")
    changes = (CommitFileChange("M", "src/a.py"), CommitFileChange("A", "src/b.py"))
    panel.show_sessions((session,))
    panel.select_session(session)
    panel.show_files(session, changes)
    first = panel.files.file_items()

    panel.show_files(session, tuple(changes))
    assert panel.files.file_items() == first

    changed = (*changes, CommitFileChange("M", "src/c.py"))
    panel.show_files(session, changed)
    assert [item.text(0) for item in panel.files.file_items()] == [
        change.path for change in changed
    ]


def test_review_boundaries_are_shown_with_local_date_and_time(qtbot: QtBot) -> None:
    panel = ReviewPanel()
    qtbot.addWidget(panel)
    commits = (
        CommitSummary(
            "a" * 40,
            (),
            "Author",
            "author@example.invalid",
            "2026-08-27T12:30:00+03:00",
            "First boundary",
        ),
        CommitSummary(
            "b" * 40,
            (),
            "Author",
            "author@example.invalid",
            "2026-08-27T13:30:00+03:00",
            "Second boundary",
        ),
    )
    selected: list[object] = []
    panel.boundary_selected.connect(selected.append)

    panel.show_boundaries(commits, commits[0].oid)

    assert panel.boundary_combo.count() == 2
    assert "T" not in panel.boundary_combo.itemText(0)
    panel.boundary_combo.setCurrentIndex(1)
    assert selected == [commits[1]]


def test_review_file_checkbox_requests_review_state_change(qtbot: QtBot, tmp_path: Path) -> None:
    panel = ReviewPanel()
    qtbot.addWidget(panel)
    session = ReviewSession(tmp_path, "refs/heads/topic", "a" * 40, "Start point")
    change = CommitFileChange("M", "src/example.py")
    panel.show_sessions((session,))
    panel.select_session(session)
    panel.show_files(session, (change,))
    item = panel.files.topLevelItem(0)
    assert item is not None
    assert item.checkState(0) == Qt.CheckState.Unchecked
    toggled: list[tuple[object, bool]] = []

    def record(value: object, reviewed: bool) -> None:
        toggled.append((value, reviewed))

    panel.file_review_toggled.connect(record)

    item.setCheckState(0, Qt.CheckState.Checked)
    qtbot.waitUntil(lambda: len(toggled) == 1)

    assert toggled == [(change, True)]
    assert panel.selected_file == change
    panel.update_file_state(change.path, True)
    reviewed_item = panel.files.topLevelItem(0)
    assert reviewed_item is not None
    assert reviewed_item.checkState(0) == Qt.CheckState.Checked

    reviewed_item.setCheckState(0, Qt.CheckState.Unchecked)
    qtbot.waitUntil(lambda: len(toggled) == 2)
    assert toggled[1] == (change, False)


def test_review_session_displays_local_start_date_and_time(qtbot: QtBot, tmp_path: Path) -> None:
    panel = ReviewPanel()
    qtbot.addWidget(panel)
    session = ReviewSession(
        tmp_path,
        "refs/heads/topic",
        "a" * 40,
        "Start point",
        "b" * 40,
        "2026-08-27T13:02:00+03:00",
    )

    panel.show_sessions((session,))

    item = panel.sessions.topLevelItem(0)
    assert item is not None
    expected_time = QDateTime.fromString(session.start_at, Qt.DateFormat.ISODate).toLocalTime()
    assert expected_time.toString("dd.MM.yyyy HH:mm") in item.text(0)


def test_review_file_context_menu_opens_and_reveals_the_file(qtbot: QtBot, tmp_path: Path) -> None:
    panel = ReviewPanel()
    qtbot.addWidget(panel)
    panel.resize(500, 400)
    panel.show()
    session = ReviewSession(tmp_path, "refs/heads/topic", "a" * 40, "Start point")
    change = CommitFileChange("M", "src/example.py")
    panel.show_sessions((session,))
    panel.select_session(session)
    panel.show_files(session, (change,))
    file_item = panel.files.topLevelItem(0)
    assert file_item is not None
    opened: list[object] = []
    revealed: list[object] = []
    opened_with: list[object] = []
    panel.file_open_requested.connect(opened.append)
    panel.file_open_with_requested.connect(opened_with.append)
    panel.file_reveal_requested.connect(revealed.append)
    labels: list[str] = []

    def choose(label: str) -> None:
        popup = QApplication.activePopupWidget()
        if not isinstance(popup, QMenu):
            return
        try:
            labels[:] = [action.text() for action in popup.actions() if action.text()]
            action = next(action for action in popup.actions() if action.text() == label)
            popup.setActiveAction(action)
            QTest.keyClick(popup, Qt.Key.Key_Return)
        finally:
            popup.close()

    position = panel.files.visualItemRect(file_item).center()
    QTimer.singleShot(0, lambda: choose("Open"))
    panel.files.customContextMenuRequested.emit(position)
    if sys.platform == "win32":
        QTimer.singleShot(0, lambda: choose("Open with…"))
        panel.files.customContextMenuRequested.emit(position)
    QTimer.singleShot(0, lambda: choose("Show in File Manager"))
    panel.files.customContextMenuRequested.emit(position)
    panel.files.customContextMenuRequested.emit(panel.files.viewport().rect().bottomRight())

    assert labels == ["Open", "Open with…", "Show in File Manager"]
    assert opened == [change]
    assert opened_with == ([change] if sys.platform == "win32" else [])
    assert revealed == [change]


def test_review_files_are_a_flat_checkbox_list_that_keeps_its_order(
    qtbot: QtBot, tmp_path: Path
) -> None:
    panel = ReviewPanel()
    qtbot.addWidget(panel)
    session = ReviewSession(tmp_path, "refs/heads/topic", "a" * 40, "Start point")
    files = tuple(CommitFileChange("M", name) for name in ("a.py", "b.py", "c.py"))
    panel.show_sessions((session,))
    panel.select_session(session)
    panel.show_files(session, files)
    panel.update_file_state("a.py", True)

    items = [panel.files.topLevelItem(index) for index in range(panel.files.topLevelItemCount())]
    assert panel.files.isHeaderHidden()
    assert not panel.files.rootIsDecorated()
    assert [item.text(0) for item in items if item is not None] == ["a.py", "b.py", "c.py"]
    assert [item.childCount() for item in items if item is not None] == [0, 0, 0]
    assert [item.checkState(0) for item in items if item is not None] == [
        Qt.CheckState.Checked,
        Qt.CheckState.Unchecked,
        Qt.CheckState.Unchecked,
    ]


def test_long_boundary_commit_subject_does_not_widen_the_review_panel(qtbot: QtBot) -> None:
    panel = ReviewPanel()
    qtbot.addWidget(panel)
    commits = tuple(
        CommitSummary(
            oid=str(index) * 40,
            parent_oids=(),
            author_name="Author",
            author_email="author@example.invalid",
            authored_at="2026-10-02T11:18:00+03:00",
            subject="A very long commit subject " * 8,
        )
        for index in range(2)
    )

    panel.show_boundaries(commits, commits[0].oid)

    assert panel.minimumSizeHint().width() < 500
    assert "A very long commit subject" in panel.boundary_combo.itemData(
        0, Qt.ItemDataRole.ToolTipRole
    )


def test_review_files_show_change_status_with_colour(qtbot: QtBot, tmp_path: Path) -> None:
    panel = ReviewPanel()
    qtbot.addWidget(panel)
    session = ReviewSession(tmp_path, "refs/heads/topic", "a" * 40, "Start point")
    files = (
        CommitFileChange("M", "changed.py"),
        CommitFileChange("A", "added.py"),
        CommitFileChange("D", "deleted.py"),
        CommitFileChange("R100", "new.py", "old.py"),
    )
    panel.show_sessions((session,))
    panel.select_session(session)
    panel.show_files(session, files)

    items = [panel.files.topLevelItem(index) for index in range(panel.files.topLevelItemCount())]
    changed, added, deleted, renamed = (item for item in items if item is not None)
    dark = panel.files.palette().base().color().lightness() < 128

    assert [item.text(0) for item in (changed, added, deleted, renamed)] == [
        "changed.py",
        "added.py",
        "deleted.py",
        "new.py",
    ]
    assert all(not item.icon(0).isNull() for item in (changed, added, deleted, renamed))
    assert changed.foreground(0).style() == Qt.BrushStyle.NoBrush
    deleted_color = status_color(files[2], dark)
    added_color = status_color(files[1], dark)
    assert deleted_color is not None and added_color is not None
    assert deleted.foreground(0).color() == deleted_color
    assert added.foreground(0).color() == added_color
    assert deleted_color.red() > deleted_color.green()
    assert deleted.toolTip(0) == "Deleted: deleted.py"
    assert renamed.toolTip(0) == "Renamed: new.py\nfrom old.py"


def test_review_files_switch_to_tree_and_keep_review_marks(qtbot: QtBot, tmp_path: Path) -> None:
    settings = QSettings(str(tmp_path / "review.ini"), QSettings.Format.IniFormat)
    panel = ReviewPanel(settings)
    qtbot.addWidget(panel)
    session = ReviewSession(tmp_path, "refs/heads/topic", "a" * 40, "Start point")
    files = (CommitFileChange("M", "src/a.py"), CommitFileChange("D", "src/b.py"))
    panel.show_sessions((session,))
    panel.select_session(session)
    panel.show_files(session, files)
    panel.update_file_state("src/a.py", True)
    first = panel.files.topLevelItem(0)
    assert first is not None
    panel.files.setCurrentItem(first)

    panel.view_mode.setCurrentIndex(panel.view_mode.findData("tree"))

    folder = panel.files.topLevelItem(0)
    assert folder is not None
    assert panel.files.topLevelItemCount() == 1
    assert folder.text(0) == "src"
    assert not folder.flags() & Qt.ItemFlag.ItemIsUserCheckable
    assert [item.text(0) for item in panel.files.file_items()] == ["a.py", "b.py"]
    assert [item.checkState(0) for item in panel.files.file_items()] == [
        Qt.CheckState.Checked,
        Qt.CheckState.Unchecked,
    ]
    assert panel.selected_file == files[0]
    assert settings.value("review/filesViewMode") == "tree"
