import subprocess
from pathlib import Path

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QMainWindow, QMenu, QToolBar
from pytest import MonkeyPatch
from pytestqt.qtbot import QtBot

from mygitclient.git.service import GitService
from mygitclient.github import GitHubProfile, GitHubTokenStore, SignInResult
from mygitclient.github.credential_flow import GitHubCredentialFlow
from mygitclient.theme import Theme
from mygitclient.ui.app_shell import AppShell, RepositorySessionTab
from mygitclient.ui.github_sign_in_dialog import GitHubSignInDialog


class _MemoryTokenBackend:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.values.pop((service, username), None)


class _TestAppShell(AppShell):
    def use_memory_github_tokens(self) -> None:
        self._github_tokens = GitHubTokenStore(_MemoryTokenBackend())

    def save_github_profile(self, profile: GitHubProfile) -> None:
        self._github_profiles.save(profile)

    def complete_new_github_connection(self, result: SignInResult) -> None:
        self._github_sign_in_add_new = True
        self._github_sign_in_completed(result)

    @property
    def github_profiles(self) -> tuple[GitHubProfile, ...]:
        return self._github_profiles.profiles()

    def has_github_token(self, login: str) -> bool:
        return self._github_tokens.has_token(login)

    def clone_token(self, url: str) -> str | None:
        return self._resolve_clone_token(url)

    def save_github_token(self, login: str, token: str) -> None:
        self._github_tokens.save(login, token)

    def reconnect_github(self, profile: GitHubProfile) -> None:
        self._connect_github(profile)


def _make_repository(path: Path) -> None:
    path.mkdir()
    subprocess.run(
        ["git", "init", "--initial-branch=main"],
        cwd=path,
        check=True,
        capture_output=True,
    )


def test_connect_github_opens_browser_flow_and_adds_account_automatically(
    qtbot: QtBot, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    settings = QSettings(str(tmp_path / "browser-login.ini"), QSettings.Format.IniFormat)
    shell = _TestAppShell(settings, Theme.SYSTEM)
    qtbot.addWidget(shell)
    shell.use_memory_github_tokens()
    flow = shell.findChild(GitHubCredentialFlow)
    assert flow is not None
    started: list[str] = []

    def begin(login_hint: str = "") -> None:
        started.append(login_hint)
        flow.status_changed.emit("Confirm access in your browser")

    monkeypatch.setattr(flow, "start", begin)
    shell.home.add_github_button.click()
    assert started == [""]
    dialog = shell.findChild(GitHubSignInDialog)
    assert dialog is not None and dialog.isVisible()
    assert dialog.advanced.isHidden()
    assert not dialog.progress.isHidden()
    assert not dialog.browser_button.isEnabled()
    flow.completed.emit(SignInResult("octocat", "test-browser-token"))
    assert shell.has_github_token("octocat")
    assert [profile.login for profile in shell.github_profiles] == ["octocat"]
    assert not dialog.isVisible()
    assert not settings.contains("github/oauthClientId")
    shell.close()


def test_closing_github_sign_in_cancels_the_pending_flow(
    qtbot: QtBot, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    shell = _TestAppShell(
        QSettings(str(tmp_path / "cancel-login.ini"), QSettings.Format.IniFormat), Theme.SYSTEM
    )
    qtbot.addWidget(shell)
    shell.use_memory_github_tokens()
    flow = shell.findChild(GitHubCredentialFlow)
    assert flow is not None

    def begin(_login_hint: str = "") -> None:
        flow.status_changed.emit("Waiting for GitHub")

    monkeypatch.setattr(flow, "start", begin)
    shell.home.add_github_button.click()
    dialog = shell.findChild(GitHubSignInDialog)
    assert dialog is not None
    cancelled: list[bool] = []
    monkeypatch.setattr(flow, "cancel", lambda: cancelled.append(True))
    dialog.reject()
    assert cancelled
    flow.completed.emit(SignInResult("late-user", "late-token"))
    assert shell.github_profiles == ()
    assert not shell.has_github_token("late-user")
    shell.close()


def test_browser_reconnect_preserves_account_identity(
    qtbot: QtBot, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    shell = _TestAppShell(
        QSettings(str(tmp_path / "reconnect.ini"), QSettings.Format.IniFormat), Theme.SYSTEM
    )
    qtbot.addWidget(shell)
    shell.use_memory_github_tokens()
    profile = GitHubProfile("Personal", "octocat")
    shell.save_github_profile(profile)
    shell.save_github_token("octocat", "old-token")
    flow = shell.findChild(GitHubCredentialFlow)
    assert flow is not None
    started: list[str] = []

    def begin(login_hint: str = "") -> None:
        started.append(login_hint)
        flow.status_changed.emit("Confirm access in your browser")

    monkeypatch.setattr(flow, "start", begin)
    shell.reconnect_github(profile)
    assert started == ["octocat"]
    flow.completed.emit(SignInResult("someone-else", "wrong-account-token"))
    assert shell.github_profiles == (profile,)
    assert not shell.has_github_token("someone-else")
    assert shell.clone_token("https://github.com/octocat/repository.git") == "old-token"
    dialog = shell.findChild(GitHubSignInDialog)
    assert dialog is not None
    assert "expects 'octocat'" in dialog.status.text()
    dialog.browser_button.click()
    flow.completed.emit(SignInResult("OctoCat", "new-token"))
    assert shell.github_profiles == (profile,)
    assert shell.clone_token("https://github.com/octocat/repository.git") == "new-token"
    shell.close()


def test_repositories_open_in_isolated_tabs(qtbot: QtBot, tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    _make_repository(first)
    _make_repository(second)
    settings = QSettings(str(tmp_path / "shell.ini"), QSettings.Format.IniFormat)
    shell = AppShell(settings, Theme.SYSTEM)
    qtbot.addWidget(shell)

    shell.open_repository(first)
    shell.open_repository(second)

    assert shell.tabs.count() == 3
    first_session = shell.tabs.widget(1)
    second_session = shell.tabs.widget(2)
    assert isinstance(first_session, RepositorySessionTab)
    assert isinstance(second_session, RepositorySessionTab)
    first_service = first_session.controller.findChild(GitService)
    second_service = second_session.controller.findChild(GitService)
    assert first_service is not None
    assert second_service is not None
    assert first_service is not second_service

    shell.open_repository(first)
    assert shell.tabs.count() == 3
    assert shell.tabs.currentWidget() is first_session
    shell.close()


def test_repository_request_from_session_opens_another_tab(
    qtbot: QtBot, tmp_path: Path
) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    _make_repository(first)
    _make_repository(second)
    settings = QSettings(str(tmp_path / "routing.ini"), QSettings.Format.IniFormat)
    shell = AppShell(settings, Theme.SYSTEM)
    qtbot.addWidget(shell)
    shell.open_repository(first)
    first_session = shell.tabs.widget(1)
    assert isinstance(first_session, RepositorySessionTab)

    first_session.open_repository(second)

    assert shell.tabs.count() == 3
    assert shell.tabs.tabText(2) == "second"
    shell.close()


def test_active_repository_exposes_its_menus(qtbot: QtBot, tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    _make_repository(repository)
    settings = QSettings(str(tmp_path / "menus.ini"), QSettings.Format.IniFormat)
    shell = AppShell(settings, Theme.SYSTEM)
    qtbot.addWidget(shell)

    assert [action.text().replace("&", "") for action in shell.menuBar().actions()] == [
        "File",
        "Workspace",
        "View",
        "Help",
    ]

    shell.open_repository(repository)
    repository_menus = {
        action.text().replace("&", "") for action in shell.menuBar().actions()
    }
    assert {"File", "Workspace", "View", "Help"} <= repository_menus

    shell.tabs.setCurrentIndex(0)
    home_menus = {
        action.text().replace("&", "") for action in shell.menuBar().actions()
    }
    assert {"File", "Workspace", "View", "Help"} <= home_menus
    shell.close()


def test_home_owns_global_menus_without_open_repository(
    qtbot: QtBot, tmp_path: Path
) -> None:
    settings = QSettings(str(tmp_path / "home-menus.ini"), QSettings.Format.IniFormat)
    shell = AppShell(settings, Theme.SYSTEM)
    qtbot.addWidget(shell)

    menus = {action.text().replace("&", "") for action in shell.menuBar().actions()}
    assert {"File", "Workspace", "View", "Help"} <= menus
    view_action = next(
        action for action in shell.menuBar().actions() if action.text().replace("&", "") == "View"
    )
    view_menu = view_action.menu()
    assert isinstance(view_menu, QMenu)
    assert any(action.text() == "Font Sizes…" for action in view_menu.actions())
    shell.close()


def test_repository_toolbar_stays_visible_with_previously_hidden_state(
    qtbot: QtBot, tmp_path: Path
) -> None:
    repository = tmp_path / "repository"
    _make_repository(repository)
    settings = QSettings(str(tmp_path / "toolbar.ini"), QSettings.Format.IniFormat)
    old_window = QMainWindow()
    old_toolbar = QToolBar("Repository", old_window)
    old_toolbar.setObjectName("repositoryToolbar")
    old_window.addToolBar(old_toolbar)
    old_toolbar.hide()
    settings.setValue("window/state", old_window.saveState())

    shell = AppShell(settings, Theme.SYSTEM)
    qtbot.addWidget(shell)
    shell.show()

    shell.open_repository(repository)
    session = shell.tabs.currentWidget()
    assert isinstance(session, RepositorySessionTab)
    toolbar = session.findChild(QToolBar, "repositoryToolbar")
    assert toolbar is not None
    assert toolbar.isVisibleTo(session)
    assert session.controller.createPopupMenu() is None
    shell.close()


def test_connecting_new_github_account_creates_profile_from_authorized_login(
    qtbot: QtBot, tmp_path: Path
) -> None:
    settings = QSettings(str(tmp_path / "github.ini"), QSettings.Format.IniFormat)
    shell = _TestAppShell(settings, Theme.SYSTEM)
    qtbot.addWidget(shell)
    shell.use_memory_github_tokens()

    shell.complete_new_github_connection(SignInResult("octocat", "secret-token"))

    assert shell.github_profiles == (GitHubProfile("octocat", "octocat"),)
    assert shell.has_github_token("octocat")
    shell.close()


def test_connecting_known_github_login_reuses_existing_profile(
    qtbot: QtBot, tmp_path: Path
) -> None:
    settings = QSettings(str(tmp_path / "github-existing.ini"), QSettings.Format.IniFormat)
    shell = _TestAppShell(settings, Theme.SYSTEM)
    qtbot.addWidget(shell)
    profile = GitHubProfile("Personal", "octocat", "ssh", "Octo", "octo@example.invalid")
    shell.save_github_profile(profile)
    shell.use_memory_github_tokens()

    shell.complete_new_github_connection(SignInResult("OctoCat", "secret-token"))

    assert shell.github_profiles == (profile,)
    assert shell.has_github_token("octocat")
    shell.close()


def test_clone_uses_saved_token_only_for_github_https(qtbot: QtBot, tmp_path: Path) -> None:
    settings = QSettings(str(tmp_path / "github-clone.ini"), QSettings.Format.IniFormat)
    shell = _TestAppShell(settings, Theme.SYSTEM)
    qtbot.addWidget(shell)
    shell.use_memory_github_tokens()
    profile = GitHubProfile("Octocat", "octocat")
    shell.save_github_profile(profile)
    shell.save_github_token(profile.login, "saved-token")

    assert shell.clone_token("https://github.com/octocat/private-repository.git") == "saved-token"
    assert shell.clone_token("git@github.com:octocat/private-repository.git") is None
    assert shell.clone_token("https://gitlab.com/octocat/private-repository.git") is None
    shell.close()
