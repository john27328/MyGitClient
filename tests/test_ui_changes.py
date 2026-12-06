from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QProcess, QSettings, Qt, QUrl
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QTreeWidget,
)
from pytest import MonkeyPatch
from pytestqt.qtbot import QtBot

from mygitclient.git.models import CommitFileChange
from mygitclient.theme import Theme
from mygitclient.ui.diff_gutter import DiffGutter
from mygitclient.ui.main_window import MainWindow
from mygitclient.ui.review_panel import ReviewPanel


def test_git_clean_saves_options_and_removes_ignored_files(
    qapp: QApplication,
    qtbot: QtBot,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    repository = tmp_path / "clean-repository"
    repository.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=repository, check=True)
    ignored = repository / "ignored.txt"
    (repository / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=repository, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=MyGitClient Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "initial",
        ],
        cwd=repository,
        check=True,
    )
    ignored.write_text("remove\n", encoding="utf-8")
    settings = QSettings(str(tmp_path / "clean.ini"), QSettings.Format.IniFormat)
    window = MainWindow(settings, Theme.SYSTEM)
    clean = window.findChild(QAction, "cleanUntrackedAction")
    assert clean is not None

    def accept_clean_options(dialog: QDialog) -> QDialog.DialogCode:
        include_ignored = dialog.findChild(QRadioButton, "cleanAllFilesRadio")
        assert include_ignored is not None
        include_ignored.setChecked(True)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(QDialog, "exec", accept_clean_options)
    def confirm_clean(*_args: object, **_kwargs: object) -> QMessageBox.StandardButton:
        return QMessageBox.StandardButton.Discard

    monkeypatch.setattr(QMessageBox, "question", confirm_clean)
    window.open_repository(repository)
    qtbot.waitUntil(lambda: clean.isEnabled(), timeout=5000)
    clean.trigger()
    qtbot.waitUntil(lambda: not ignored.exists(), timeout=5000)

    assert settings.value("clean/removeDirectories") is True
    assert settings.value("clean/includeIgnored") is True
    assert settings.value("clean/mode") == "all"
    window.close()


def test_changed_file_can_be_opened_with_the_system_application(
    qapp: QApplication,
    qtbot: QtBot,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    repository = tmp_path / "open-file"
    repository.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=repository, check=True)
    tracked = repository / "tracked.txt"
    tracked.write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repository, check=True)
    tracked.write_text("after\n", encoding="utf-8")
    settings = QSettings(str(tmp_path / "open.ini"), QSettings.Format.IniFormat)
    window = MainWindow(settings, Theme.SYSTEM)
    changes = window.findChild(QTreeWidget, "changesTree")
    open_action = window.findChild(QAction, "openChangedFileAction")
    open_with_action = window.findChild(QAction, "openChangedFileWithAction")
    reveal_action = window.findChild(QAction, "revealChangedFileAction")
    assert changes is not None
    assert open_action is not None
    assert open_with_action is not None
    assert reveal_action is not None
    opened: list[str] = []
    detached: list[tuple[str, list[str], str]] = []

    def open_url(url: QUrl) -> bool:
        opened.append(url.toLocalFile())
        return True

    monkeypatch.setattr(QDesktopServices, "openUrl", open_url)

    def start_detached(
        program: str, arguments: list[str], working_directory: str
    ) -> tuple[bool, int]:
        detached.append((program, arguments, working_directory))
        return True, 1

    monkeypatch.setattr(QProcess, "startDetached", start_detached)
    window.open_repository(repository)
    qtbot.waitUntil(lambda: changes.topLevelItemCount() == 1, timeout=5000)
    item = changes.topLevelItem(0)
    assert item is not None
    changes.setCurrentItem(item)

    assert open_action.isEnabled()
    assert open_with_action.isEnabled() is (sys.platform == "win32")
    assert reveal_action.isEnabled()
    open_action.trigger()
    assert [Path(path) for path in opened] == [tracked.resolve()]
    reveal_action.trigger()
    if sys.platform == "win32":
        assert detached == [
            (
                "explorer.exe",
                ["/select,", str(tracked.resolve())],
                str(repository.resolve()),
            )
        ]
    else:
        assert [Path(path) for path in opened] == [
            tracked.resolve(),
            repository.resolve(),
        ]
    detached.clear()
    open_with_action.trigger()
    review_panel = window.findChild(ReviewPanel, "reviewPanel")
    assert review_panel is not None
    review_panel.file_open_with_requested.emit(CommitFileChange("M", "tracked.txt"))
    if sys.platform == "win32":
        chooser = (
            "rundll32.exe",
            ["shell32.dll,OpenAs_RunDLL", str(tracked.resolve())],
            str(repository.resolve()),
        )
        assert detached == [chooser, chooser]
    else:
        assert detached == []
    window.close()


def test_file_checkbox_selects_then_buttons_stage_and_unstage_changes(
    qapp: QApplication, qtbot: QtBot, tmp_path: Path
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=repository, check=True)
    tracked = repository / "tracked.txt"
    tracked.write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repository, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=MyGitClient Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "initial",
        ],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    tracked.write_text("after\n", encoding="utf-8")
    settings = QSettings(str(tmp_path / "stage.ini"), QSettings.Format.IniFormat)
    window = MainWindow(settings, Theme.SYSTEM)
    changes = window.findChild(QTreeWidget, "changesTree")
    gutter = window.findChild(DiffGutter, "diffGutter")
    stage_button = window.findChild(QPushButton, "stageSelectedButton")
    unstage_button = window.findChild(QPushButton, "unstageSelectedButton")
    assert changes is not None
    assert gutter is not None
    assert stage_button is not None and unstage_button is not None
    window.open_repository(repository)
    qtbot.waitUntil(lambda: changes.topLevelItemCount() == 1, timeout=5000)
    item = changes.topLevelItem(0)
    assert item is not None
    assert item.checkState(0) is Qt.CheckState.Unchecked
    changes.setCurrentItem(item)

    def file_is_staged(expected: bool) -> bool:
        current = changes.topLevelItem(0)
        if current is None:
            return False
        tooltip = current.toolTip(0)
        if expected:
            return "Staged: Modified" in tooltip and "Not staged:" not in tooltip
        return "Staged:" not in tooltip and "Not staged: Modified" in tooltip

    item.setCheckState(0, Qt.CheckState.Checked)
    assert not file_is_staged(True)
    stage_button.click()
    qtbot.waitUntil(lambda: file_is_staged(True), timeout=5000)
    staged_item = changes.topLevelItem(0)
    assert staged_item is not None
    assert staged_item.checkState(0) is Qt.CheckState.Unchecked
    staged_item.setCheckState(0, Qt.CheckState.Checked)
    unstage_button.click()
    qtbot.waitUntil(lambda: file_is_staged(False), timeout=5000)
    unstaged_item = changes.topLevelItem(0)
    assert unstaged_item is not None
    assert unstaged_item.checkState(0) is Qt.CheckState.Unchecked
    window.close()


def test_stage_all_checkbox_updates_every_file(
    qapp: QApplication, qtbot: QtBot, tmp_path: Path
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=repository, check=True)
    for name in ("first.txt", "second.txt"):
        (repository / name).write_text("before\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repository, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=MyGitClient Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "initial",
        ],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    for name in ("first.txt", "second.txt"):
        (repository / name).write_text("after\n", encoding="utf-8")
    settings = QSettings(str(tmp_path / "stage-all.ini"), QSettings.Format.IniFormat)
    window = MainWindow(settings, Theme.SYSTEM)
    changes = window.findChild(QTreeWidget, "changesTree")
    stage_all = window.findChild(QCheckBox, "stageAllCheckBox")
    assert changes is not None
    assert stage_all is not None
    window.open_repository(repository)
    qtbot.waitUntil(lambda: changes.topLevelItemCount() == 2, timeout=5000)

    def every_file_has_state(expected: Qt.CheckState) -> bool:
        return all(
            (item := changes.topLevelItem(index)) is not None and item.checkState(0) is expected
            for index in range(changes.topLevelItemCount())
        )

    assert stage_all.checkState() is Qt.CheckState.Unchecked
    stage_all.click()
    qtbot.waitUntil(lambda: every_file_has_state(Qt.CheckState.Checked), timeout=5000)
    assert stage_all.checkState() is Qt.CheckState.Checked

    stage_all.setCheckState(Qt.CheckState.Unchecked)
    qtbot.waitUntil(lambda: every_file_has_state(Qt.CheckState.Unchecked), timeout=5000)
    assert stage_all.checkState() is Qt.CheckState.Unchecked
    window.close()


def test_split_commit_clears_diff_when_file_leaves_both_trees(
    qapp: QApplication, qtbot: QtBot, tmp_path: Path
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=repository, check=True)
    tracked = repository / "tracked.txt"
    tracked.write_text("content\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "MyGitClient Test"], cwd=repository, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"], cwd=repository, check=True
    )
    settings = QSettings(str(tmp_path / "split-commit.ini"), QSettings.Format.IniFormat)
    settings.setValue("changes/presentationMode", "split")
    window = MainWindow(settings, Theme.SYSTEM)
    unstaged = window.findChild(QTreeWidget, "unstagedChangesTree")
    staged = window.findChild(QTreeWidget, "stagedChangesTree")
    message = window.findChild(QPlainTextEdit, "commitMessageEdit")
    commit_button = window.findChild(QPushButton, "commitButton")
    diff_panel = window.findChild(QPlainTextEdit, "diffPanel")
    assert unstaged is not None and staged is not None
    assert message is not None and commit_button is not None and diff_panel is not None

    window.open_repository(repository)
    qtbot.waitUntil(lambda: staged.topLevelItemCount() == 1, timeout=5000)
    item = staged.topLevelItem(0)
    assert item is not None
    staged.setFocus()
    staged.setCurrentItem(item)
    qtbot.waitUntil(lambda: "+content" in diff_panel.toPlainText(), timeout=5000)
    message.setPlainText("initial commit")
    commit_button.click()

    qtbot.waitUntil(
        lambda: unstaged.topLevelItemCount() == 0 and staged.topLevelItemCount() == 0,
        timeout=5000,
    )
    qtbot.waitUntil(lambda: diff_panel.toPlainText() == "", timeout=5000)
    window.close()


def test_commit_with_nothing_staged_commits_every_change(
    qapp: QApplication, qtbot: QtBot, tmp_path: Path
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "MyGitClient Test"], cwd=repository, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"], cwd=repository, check=True
    )
    tracked = repository / "tracked.txt"
    tracked.write_text("content\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repository, check=True)
    tracked.write_text("changed\n", encoding="utf-8")
    (repository / "new.txt").write_text("new\n", encoding="utf-8")
    settings = QSettings(str(tmp_path / "commit-all.ini"), QSettings.Format.IniFormat)
    window = MainWindow(settings, Theme.SYSTEM)
    changes = window.findChild(QTreeWidget, "changesTree")
    message = window.findChild(QPlainTextEdit, "commitMessageEdit")
    commit_button = window.findChild(QPushButton, "commitButton")
    assert changes is not None and message is not None and commit_button is not None

    window.open_repository(repository)
    qtbot.waitUntil(lambda: changes.topLevelItemCount() == 2, timeout=5000)
    assert commit_button.isEnabled()
    assert commit_button.text() == "Commit All"
    assert message.toPlainText() != ""
    message.setPlainText("commit everything")
    commit_button.click()

    qtbot.waitUntil(lambda: changes.topLevelItemCount() == 0, timeout=5000)
    committed = subprocess.run(
        ["git", "show", "--name-only", "--format=", "HEAD"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    )
    assert sorted(committed.stdout.split()) == ["new.txt", "tracked.txt"]
    qtbot.waitUntil(lambda: commit_button.text() == "Commit", timeout=5000)
    window.close()


def test_commit_and_amend_from_commit_panel(
    qapp: QApplication, qtbot: QtBot, tmp_path: Path
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=repository, check=True)
    tracked = repository / "tracked.txt"
    tracked.write_text("content\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "MyGitClient Test"], cwd=repository, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"], cwd=repository, check=True
    )
    settings = QSettings(str(tmp_path / "commit.ini"), QSettings.Format.IniFormat)
    window = MainWindow(settings, Theme.SYSTEM)
    changes = window.findChild(QTreeWidget, "changesTree")
    history = window.findChild(QTreeWidget, "historyTree")
    message = window.findChild(QPlainTextEdit, "commitMessageEdit")
    description = window.findChild(QPlainTextEdit, "commitDescriptionEdit")
    commit_button = window.findChild(QPushButton, "commitButton")
    diff_panel = window.findChild(QPlainTextEdit, "diffPanel")
    diff_header = window.findChild(QLabel, "diffFileHeader")
    amend = window.findChild(QCheckBox, "amendCheckBox")
    stage_button = window.findChild(QPushButton, "stageSelectedButton")
    unstage_button = window.findChild(QPushButton, "unstageSelectedButton")
    assert changes is not None
    assert history is not None
    assert message is not None
    assert description is not None
    assert commit_button is not None
    assert diff_panel is not None
    assert diff_header is not None
    assert amend is not None
    assert stage_button is not None and unstage_button is not None
    window.open_repository(repository)
    qtbot.waitUntil(lambda: changes.topLevelItemCount() == 1, timeout=5000)
    assert message.toPlainText() == "Add tracked.txt"
    assert description.toPlainText() == "- Add tracked.txt"
    assert commit_button.isEnabled()
    changed_item = changes.topLevelItem(0)
    assert changed_item is not None
    changes.setCurrentItem(changed_item)
    qtbot.waitUntil(lambda: diff_header.text().startswith("tracked.txt"), timeout=5000)

    message.setPlainText("initial commit")
    assert commit_button.isEnabled()
    commit_button.click()
    qtbot.waitUntil(lambda: changes.topLevelItemCount() == 0, timeout=5000)
    qtbot.waitUntil(lambda: diff_panel.toPlainText() == "", timeout=5000)
    qtbot.waitUntil(lambda: history.topLevelItemCount() == 1, timeout=5000)
    history_item = history.topLevelItem(0)
    assert history_item is not None and history_item.text(2) == "initial commit"
    log = subprocess.run(
        ["git", "log", "-1", "--pretty=%s"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    )
    assert log.stdout.strip() == "initial commit"
    body = subprocess.run(
        ["git", "log", "-1", "--pretty=%b"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    )
    assert body.stdout.strip() == "- Add tracked.txt"

    amend.setChecked(True)
    qtbot.waitUntil(lambda: changes.topLevelItemCount() == 1, timeout=5000)
    clean_amend_item = changes.topLevelItem(0)
    assert clean_amend_item is not None
    assert clean_amend_item.checkState(0) is Qt.CheckState.Unchecked
    amend.setChecked(False)
    qtbot.waitUntil(lambda: changes.topLevelItemCount() == 0, timeout=5000)

    def first_item_has(*, working_status: str | None = None) -> bool:
        item = changes.topLevelItem(0)
        if changes.topLevelItemCount() != 1 or item is None:
            return False
        return not (
            working_status is not None
            and f"Not staged: {working_status}" not in item.toolTip(0)
        )

    tracked.write_text("content plus unstaged\n", encoding="utf-8")
    qtbot.waitUntil(
        lambda: first_item_has(working_status="Modified"),
        timeout=5000,
    )
    amend.setChecked(True)
    qtbot.waitUntil(lambda: message.toPlainText() == "initial commit", timeout=5000)
    assert description.toPlainText() == "- Add tracked.txt"
    qtbot.waitUntil(lambda: "+content" in diff_panel.toPlainText(), timeout=5000)
    assert "diff --git" not in diff_panel.toPlainText()
    qtbot.waitUntil(first_item_has, timeout=5000)
    amend_item = changes.topLevelItem(0)
    assert amend_item is not None
    assert amend_item.checkState(0) is Qt.CheckState.Unchecked
    assert diff_panel.toPlainText() != "Loading diff…"

    assert changes.isEnabled()
    amend_item.setCheckState(0, Qt.CheckState.Checked)
    qtbot.waitUntil(unstage_button.isEnabled, timeout=5000)
    unstage_button.click()

    def cached_amend_diff() -> str:
        return subprocess.run(
            [
                "git",
                "diff",
                "--cached",
                "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
                "--",
                "tracked.txt",
            ],
            cwd=repository,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    qtbot.waitUntil(
        lambda: cached_amend_diff() == "", timeout=5000
    )
    assert tracked.read_text(encoding="utf-8") == "content plus unstaged\n"

    amend_item = changes.topLevelItem(0)
    assert amend_item is not None
    amend_item.setCheckState(0, Qt.CheckState.Checked)
    qtbot.waitUntil(stage_button.isEnabled, timeout=5000)
    stage_button.click()
    qtbot.waitUntil(
        lambda: "+content plus unstaged" in cached_amend_diff(), timeout=15000
    )
    amend_item = changes.topLevelItem(0)
    assert amend_item is not None
    changes.setCurrentItem(amend_item)
    qtbot.waitUntil(lambda: not diff_panel.toPlainText().startswith("Loading"), timeout=5000)
    assert "diff --git" not in diff_panel.toPlainText()
    message.setPlainText("amended commit")
    assert commit_button.isEnabled()
    commit_button.click()
    qtbot.waitUntil(lambda: message.toPlainText() == "", timeout=5000)
    amended_log = subprocess.run(
        ["git", "log", "-1", "--pretty=%s"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    )
    assert amended_log.stdout.strip() == "amended commit"
    window.close()


def test_context_discard_uses_current_file_when_no_checkboxes_are_selected(
    qapp: QApplication, qtbot: QtBot, monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=repository, check=True)
    tracked = repository / "tracked.txt"
    second = repository / "second.txt"
    tracked.write_text("before\n", encoding="utf-8")
    second.write_text("second before\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.txt", "second.txt"], cwd=repository, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=MyGitClient Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-m",
            "initial",
        ],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    tracked.write_text("after\n", encoding="utf-8")
    second.write_text("second after\n", encoding="utf-8")
    settings = QSettings(str(tmp_path / "discard.ini"), QSettings.Format.IniFormat)
    window = MainWindow(settings, Theme.SYSTEM)
    changes = window.findChild(QTreeWidget, "changesTree")
    discard = window.findChild(QAction, "discardChangesAction")
    assert changes is not None
    assert discard is not None
    window.open_repository(repository)
    qtbot.waitUntil(lambda: changes.topLevelItemCount() == 2, timeout=5000)
    tracked_item = next(
        item
        for index in range(changes.topLevelItemCount())
        if (item := changes.topLevelItem(index)) is not None
        and item.text(0) == "tracked.txt"
    )
    changes.setCurrentItem(tracked_item)

    def confirm_discard(*_args: object, **_kwargs: object) -> QMessageBox.StandardButton:
        return QMessageBox.StandardButton.Discard

    monkeypatch.setattr(QMessageBox, "question", confirm_discard)
    discard.trigger()

    def restored_text(path: Path) -> str | None:
        try:
            return path.read_text(encoding="utf-8")
        except (FileNotFoundError, PermissionError):
            # git restore replaces a file through filesystem operations that can be
            # observed as a missing or briefly locked path on Windows runners.
            return None

    qtbot.waitUntil(
        lambda: restored_text(tracked) == "before\n",
        timeout=5000,
    )
    assert restored_text(second) == "second after\n"
    window.close()


def test_untracked_file_can_be_added_to_gitignore(
    qapp: QApplication, qtbot: QtBot, tmp_path: Path
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=repository, check=True)
    untracked = repository / "generated.log"
    untracked.write_text("noise\n", encoding="utf-8")
    settings = QSettings(str(tmp_path / "ignore.ini"), QSettings.Format.IniFormat)
    window = MainWindow(settings, Theme.SYSTEM)
    changes = window.findChild(QTreeWidget, "changesTree")
    ignore = window.findChild(QAction, "ignoreFileAction")
    assert changes is not None
    assert ignore is not None
    window.open_repository(repository)
    qtbot.waitUntil(lambda: changes.topLevelItemCount() == 1, timeout=5000)
    item = changes.topLevelItem(0)
    assert item is not None
    changes.setCurrentItem(item)
    assert ignore.isEnabled()
    ignore.trigger()
    qtbot.waitUntil(lambda: (repository / ".gitignore").exists(), timeout=5000)
    assert (repository / ".gitignore").read_text(encoding="utf-8") == "generated.log\n"
    window.close()
