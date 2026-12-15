from __future__ import annotations

import subprocess
from pathlib import Path

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QCheckBox, QMessageBox
from pytest import MonkeyPatch, mark
from pytestqt.qtbot import QtBot

from mygitclient.git.models import BranchesSnapshot, BranchInfo
from mygitclient.git.operation_queue import GitOperationQueue, OperationQueueSnapshot
from mygitclient.git.runner import GitRunner
from mygitclient.git.service import GitService
from mygitclient.theme import Theme
from mygitclient.ui.main_window import MainWindow
from mygitclient.ui.refs_panel import RefsPanel


def _git(repository: Path, *arguments: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *arguments],
        cwd=repository, stderr=subprocess.PIPE,
    ).decode().strip()


def _exists(repository: Path, ref: str) -> bool:
    return subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", ref], cwd=repository, check=False
    ).returncode == 0


@mark.parametrize("scenario", [
    "safe", "force", "unmerged", "changed-upstream", "rejected",
    "cancel-before-local", "cancel-before-remote",
])
def test_delete_local_and_actual_upstream_branch(
    qtbot: QtBot, tmp_path: Path, scenario: str
) -> None:
    repository = tmp_path / "repository"
    remote = tmp_path / "remote.git"
    repository.mkdir()
    _git(repository, "init", "--initial-branch=main")
    _git(tmp_path, "init", "--bare", str(remote))
    _git(repository, "commit", "--allow-empty", "-m", "initial")
    _git(repository, "remote", "add", "backup", str(remote))
    _git(repository, "switch", "-c", "local/topic")
    _git(repository, "push", "-u", "backup", "HEAD:refs/heads/server/topic")
    if scenario in {"force", "unmerged"}:
        _git(repository, "commit", "--allow-empty", "-m", "unpublished")
    oid = _git(repository, "rev-parse", "HEAD")
    _git(repository, "switch", "main")
    branch = BranchInfo(
        "refs/heads/local/topic", "local/topic", oid, False, upstream="backup/server/topic"
    )
    if scenario == "changed-upstream":
        _git(repository, "config", "branch.local/topic.merge", "refs/heads/different")
    if scenario == "rejected":
        _git(remote, "config", "receive.denyDeletes", "true")
    service = GitService()
    errors: list[str] = []
    mutations: list[str] = []
    cancellations: list[bool] = []
    service.operation_failed.connect(errors.append)
    service.mutation_ready.connect(mutations.append)
    service.operation_cancelled.connect(lambda: cancellations.append(True))
    queue = service.findChild(GitOperationQueue)
    assert queue is not None

    def cancel_pending(value: object) -> None:
        assert isinstance(value, OperationQueueSnapshot)
        step = scenario.removeprefix("cancel-before-")
        for operation in value.pending:
            if scenario.startswith("cancel-before-") and operation.operation.endswith(f": {step}"):
                queue.cancel(operation.operation_id)

    service.queue_changed.connect(cancel_pending)
    service.request_delete_local_and_remote_branch(repository, branch, force=scenario == "force")
    qtbot.waitUntil(lambda: bool(errors or mutations or cancellations), timeout=5000)
    qtbot.waitUntil(lambda: not service.findChildren(GitRunner), timeout=5000)
    if scenario in {"safe", "force"}:
        assert errors == []
        assert not _exists(repository, branch.full_name)
        assert not _exists(remote, "refs/heads/server/topic")
        assert not _exists(repository, "refs/remotes/backup/server/topic")
    elif scenario in {"rejected", "cancel-before-remote"}:
        qtbot.waitUntil(lambda: bool(errors), timeout=5000)
        assert not _exists(repository, branch.full_name)
        assert _exists(remote, "refs/heads/server/topic")
        assert "local branch was deleted" in errors[0]
        assert mutations == ["branches:deleted"]
    else:
        assert bool(cancellations) if scenario == "cancel-before-local" else bool(errors)
        assert _exists(repository, branch.full_name)
        assert _exists(remote, "refs/heads/server/topic")
        assert mutations == []


@mark.parametrize("force", [False, True])
@mark.parametrize("choice", ["local", "both", "cancel"])
def test_delete_branch_confirmation_offers_remote_as_opt_in(
    qtbot: QtBot, tmp_path: Path, monkeypatch: MonkeyPatch, force: bool, choice: str
) -> None:
    window = MainWindow(
        QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat), Theme.SYSTEM
    )
    qtbot.addWidget(window)
    window.__dict__["_repository"] = tmp_path
    branch = BranchInfo(
        "refs/heads/topic", "topic", "a" * 40, False, upstream="backup/server/topic"
    )
    requested: list[tuple[str, bool]] = []

    def confirm(box: QMessageBox) -> int:
        checkbox = box.findChild(QCheckBox, "deleteRemoteBranchCheckBox")
        assert checkbox is not None and not checkbox.isChecked()
        assert "backup/server/topic" in checkbox.text()
        assert box.defaultButton() == box.button(QMessageBox.StandardButton.Cancel)
        checkbox.setChecked(choice == "both")
        return int(QMessageBox.StandardButton.Cancel if choice == "cancel"
                   else QMessageBox.StandardButton.Yes)

    def delete_local(
        _service: GitService, _repository: Path, _branch: BranchInfo, *, force: bool = False
    ) -> None:
        requested.append(("local", force))

    def delete_both(
        _service: GitService, _repository: Path, _branch: BranchInfo, *,
        force: bool = False, token: str | None = None,
    ) -> None:
        requested.append(("both", force))

    monkeypatch.setattr(QMessageBox, "exec", confirm)
    monkeypatch.setattr(GitService, "request_delete_branch", delete_local)
    monkeypatch.setattr(GitService, "request_delete_local_and_remote_branch", delete_both)
    panel = window.findChild(RefsPanel)
    assert panel is not None
    panel.show_branches(BranchesSnapshot(tmp_path, (branch,)))
    root = panel.tree.topLevelItem(0)
    assert root is not None
    item = root.child(0)
    assert item is not None
    panel.tree.setCurrentItem(item)
    (panel.force_delete_action if force else panel.delete_action).trigger()
    assert requested == ([] if choice == "cancel" else [(choice, force)])
    window.close()
