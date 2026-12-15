from __future__ import annotations

import re
import shutil
import sys
from dataclasses import dataclass
from itertools import count
from pathlib import Path

from PySide6.QtCore import QObject, Signal, Slot

from mygitclient.git.conflicts import parse_conflict_blocks
from mygitclient.git.credentials import github_extraheader_arguments
from mygitclient.git.errors import format_git_error, is_credential_failure
from mygitclient.git.models import (
    AmendDiffSnapshot,
    AmendPreview,
    BranchInfo,
    BranchPointSnapshot,
    CherryPickPreviewSnapshot,
    CommitDiffSnapshot,
    CommitFilesSnapshot,
    CommitPage,
    CommitSummary,
    ConflictVersionsSnapshot,
    DiffSnapshot,
    FileStatus,
    GitCommand,
    GitResult,
    IncomingCommitsSnapshot,
    MergePreviewSnapshot,
    RebasePreviewSnapshot,
    RebaseRangeSnapshot,
    RebaseTodoItem,
    RefComparisonDiffSnapshot,
    RefComparisonSnapshot,
    ReflogSnapshot,
    RepositoryOperation,
    RepositoryOperationSnapshot,
    RepositoryStatusSnapshot,
    RevertPreviewSnapshot,
    ReviewCommitSnapshot,
    StashDiffSnapshot,
    StashesSnapshot,
    StashFilesSnapshot,
    StashInfo,
    TagsSnapshot,
    UnifiedDiff,
)
from mygitclient.git.operation_queue import GitOperationQueue
from mygitclient.git.parsers import (
    diff_paths,
    parse_amend_preview,
    parse_branches,
    parse_commit_files,
    parse_commit_log,
    parse_path_diff,
    parse_stashes,
    parse_status_porcelain_v2,
    parse_tags,
    parse_unified_diff,
)
from mygitclient.git.runner import GitRunner
from mygitclient.git.stashes import (
    DEFAULT_STASH_MESSAGE,
    renamed_stash_commit,
    validate_stash_message,
)

HISTORY_PAGE_SIZE = 1000
COMMIT_LOG_FORMAT = "--pretty=format:%x1e%H%x00%P%x00%an%x00%ae%x00%aI%x00%s%x00%b"
"""Record layout that :func:`~mygitclient.git.parsers.parse_commit_log` reads."""


@dataclass(slots=True)
class _StashRenameWorkflow:
    repository: Path
    stash: StashInfo
    message: str
    old_ref: str
    step: str = "verify"
    new_oid: str = ""
    stored: bool = False


@dataclass(slots=True)
class _CheckoutWorkflow:
    repository: Path
    branch: BranchInfo
    step: str
    stashed: bool = False
    pending_error: str | None = None


@dataclass(slots=True)
class _CherryPickWorkflow:
    repository: Path
    commits: tuple[CommitSummary, ...]
    step: str
    stashed: bool = False


@dataclass(slots=True)
class _RevertWorkflow:
    repository: Path
    commits: tuple[CommitSummary, ...]


@dataclass(slots=True)
class _RebasePreviewWorkflow:
    repository: Path
    target: BranchInfo
    request_id: int
    step: str = "head"
    head_oid: str = ""
    base_oid: str = ""
    commits: tuple[CommitSummary, ...] = ()


@dataclass(slots=True)
class _MergePreviewWorkflow:
    repository: Path
    target: BranchInfo
    request_id: int
    step: str = "base"
    base_oid: str = ""
    commits: tuple[CommitSummary, ...] = ()


@dataclass(slots=True)
class _ConflictVersionsWorkflow:
    repository: Path
    file: FileStatus
    request_id: int
    stage: int = 0
    contents: list[bytes] | None = None
    attributes: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class _ConflictSideWorkflow:
    repository: Path
    file: FileStatus
    side: str


@dataclass(slots=True)
class _DiscardBatch:
    remaining: int
    failed: bool = False


@dataclass(slots=True)
class _PublishRepositoryWorkflow:
    repository: Path
    remote_url: str
    branch: str
    step: str = "remote"


@dataclass(slots=True)
class _ResetToUpstreamWorkflow:
    repository: Path
    recurse_submodules: bool
    step: str = "fetch"


@dataclass(slots=True)
class _RemoteRenameWorkflow:
    repository: Path
    branch: BranchInfo
    remote: str
    old_name: str
    new_name: str
    token: str | None
    step: str = "validate"
    tracking_branches: tuple[str, ...] = ()


@dataclass(slots=True)
class _BranchDeleteWorkflow:
    repository: Path
    branch: BranchInfo
    force: bool
    token: str | None
    step: str = "upstream"
    remote: str = ""
    remote_ref: str = ""
    local_deleted: bool = False


class GitService(QObject):
    amend_diff_ready = Signal(object)
    amend_preview_ready = Signal(object)
    history_ready = Signal(object)
    review_commits_ready = Signal(object)
    branches_ready = Signal(object)
    incoming_commits_ready = Signal(object)
    branch_point_ready = Signal(object)
    cherry_pick_preview_ready = Signal(object)
    commit_files_ready = Signal(object)
    commit_diff_ready = Signal(object)
    comparison_ready = Signal(object)
    comparison_diff_ready = Signal(object)
    status_ready = Signal(object)
    repository_operation_ready = Signal(object)
    revert_preview_ready = Signal(object)
    rebase_preview_ready = Signal(object)
    rebase_range_ready = Signal(object)
    merge_preview_ready = Signal(object)
    reflog_ready = Signal(object)
    conflict_versions_ready = Signal(object)
    diff_ready = Signal(object)
    mutation_ready = Signal(str)
    operation_cancelled = Signal()
    operation_failed = Signal(str)
    queue_changed = Signal(object)
    tags_ready = Signal(object)
    stashes_ready = Signal(object)
    stash_files_ready = Signal(object)
    stash_diff_ready = Signal(object)

    EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._runners: set[GitRunner] = set()
        self._pending_reads: dict[GitCommand, GitRunner] = {}
        self._stash_rename_workflows: dict[GitRunner, _StashRenameWorkflow] = {}
        self._request_ids = count(1)
        self._status_requests: dict[GitRunner, tuple[Path, int]] = {}
        self._latest_status_request: dict[Path, int] = {}
        self._operation_state_requests: dict[GitRunner, tuple[Path, int]] = {}
        self._latest_operation_state_request: dict[Path, int] = {}
        self._diff_requests: dict[GitRunner, tuple[Path, str, bool, bool, int]] = {}
        self._latest_diff_request: dict[tuple[Path, str, bool], int] = {}
        self._mutation_requests: dict[GitRunner, str] = {}
        self._credential_retry_tokens: dict[GitRunner, str] = {}
        self._discard_batches: dict[GitRunner, _DiscardBatch] = {}
        self._publish_repository_workflows: dict[GitRunner, _PublishRepositoryWorkflow] = {}
        self._reset_to_upstream_workflows: dict[GitRunner, _ResetToUpstreamWorkflow] = {}
        self._remote_rename_workflows: dict[GitRunner, _RemoteRenameWorkflow] = {}
        self._branch_delete_workflows: dict[GitRunner, _BranchDeleteWorkflow] = {}
        self._history_requests: dict[GitRunner, tuple[Path, int, int, int]] = {}
        self._latest_history_request: dict[Path, int] = {}
        self._review_commit_requests: dict[GitRunner, tuple[Path, str, str, int]] = {}
        self._latest_review_commit_request: dict[tuple[Path, str, str], int] = {}
        self._incoming_commit_requests: dict[GitRunner, tuple[Path, str, str, int, int]] = {}
        self._latest_incoming_commit_request: dict[tuple[Path, str], int] = {}
        self._branch_requests: dict[GitRunner, tuple[Path, int]] = {}
        self._latest_branch_request: dict[Path, int] = {}
        self._branch_point_requests: dict[GitRunner, tuple[Path, str, str, int]] = {}
        self._latest_branch_point_request: dict[Path, int] = {}
        self._tag_requests: dict[GitRunner, tuple[Path, int]] = {}
        self._latest_tag_request: dict[Path, int] = {}
        self._stash_requests: dict[GitRunner, tuple[Path, int]] = {}
        self._latest_stash_request: dict[Path, int] = {}
        self._stash_files_requests: dict[GitRunner, tuple[Path, StashInfo, int]] = {}
        self._latest_stash_files_request: dict[Path, int] = {}
        self._stash_diff_requests: dict[GitRunner, tuple[Path, StashInfo, str, int]] = {}
        self._latest_stash_diff_request: dict[tuple[Path, str, str], int] = {}
        self._commit_files_requests: dict[GitRunner, tuple[Path, str, int]] = {}
        self._latest_commit_files_request: dict[Path, int] = {}
        self._commit_diff_requests: dict[GitRunner, tuple[Path, str, str, int]] = {}
        self._latest_commit_diff_request: dict[tuple[Path, str, str], int] = {}
        self._comparison_requests: dict[GitRunner, tuple[Path, str, str, int]] = {}
        self._latest_comparison_request: dict[tuple[Path, str, str], int] = {}
        self._comparison_diff_requests: dict[GitRunner, tuple[Path, str, str, str, int]] = {}
        self._latest_comparison_diff_request: dict[tuple[Path, str, str, str], int] = {}
        self._amend_preview_requests: dict[GitRunner, tuple[Path, str, int]] = {}
        self._latest_amend_preview_request: dict[Path, int] = {}
        self._amend_diff_requests: dict[GitRunner, tuple[Path, str, str | None, int]] = {}
        self._latest_amend_diff_request: dict[tuple[Path, str | None], int] = {}
        self._checkout_workflows: dict[GitRunner, _CheckoutWorkflow] = {}
        self._cherry_pick_preview_requests: dict[
            GitRunner, tuple[Path, tuple[CommitSummary, ...], int]
        ] = {}
        self._latest_cherry_pick_preview_request: dict[Path, int] = {}
        self._cherry_pick_workflows: dict[GitRunner, _CherryPickWorkflow] = {}
        self._pending_cherry_pick_autostash: set[Path] = set()
        self._revert_preview_requests: dict[
            GitRunner, tuple[Path, tuple[CommitSummary, ...], int]
        ] = {}
        self._latest_revert_preview_request: dict[Path, int] = {}
        self._revert_workflows: dict[GitRunner, _RevertWorkflow] = {}
        self._rebase_preview_workflows: dict[GitRunner, _RebasePreviewWorkflow] = {}
        self._latest_rebase_preview_request: dict[Path, int] = {}
        self._rebase_requests: dict[GitRunner, tuple[Path, BranchInfo | None]] = {}
        self._rebase_range_requests: dict[GitRunner, tuple[Path, CommitSummary]] = {}
        self._merge_preview_workflows: dict[GitRunner, _MergePreviewWorkflow] = {}
        self._latest_merge_preview_request: dict[Path, int] = {}
        self._operation_action_requests: dict[GitRunner, tuple[Path, str, str]] = {}
        self._reflog_requests: dict[GitRunner, Path] = {}
        self._conflict_versions_workflows: dict[GitRunner, _ConflictVersionsWorkflow] = {}
        self._conflict_side_workflows: dict[GitRunner, _ConflictSideWorkflow] = {}
        self._commit_after_stage: dict[GitRunner, tuple[Path, str]] = {}
        self._latest_conflict_versions_request: dict[tuple[Path, str], int] = {}
        self._operation_queue = GitOperationQueue(self)
        self._operation_queue.changed.connect(self.queue_changed)

    def request_branches(self, repository: Path) -> GitRunner:
        command = GitCommand(
            (
                "for-each-ref",
                "--sort=refname",
                "--format=%(refname)%00%(refname:short)%00%(objectname)%00"
                "%(upstream:short)%00%(upstream:track)%00%(HEAD)%1e",
                "refs/heads",
                "refs/remotes",
            ),
            repository,
            "read branches",
        )
        if pending := self._pending_reads.get(command):
            return pending
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_branch_request[repository] = request_id
        self._branch_requests[runner] = (repository, request_id)
        runner.completed.connect(self._handle_branches)
        runner.failed_to_start.connect(self._handle_start_error)
        self._pending_reads[command] = runner
        runner.run(command)
        return runner

    def request_tags(self, repository: Path) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_tag_request[repository] = request_id
        self._tag_requests[runner] = (repository, request_id)
        runner.completed.connect(self._handle_tags)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                (
                    "for-each-ref",
                    "--sort=-creatordate",
                    "--format=%(refname:short)%00%(objectname)%00%(objecttype)%00"
                    "%(*objectname)%00%(subject)%1e",
                    "refs/tags",
                ),
                repository,
                "read tags",
            )
        )
        return runner

    def request_branch_point(self, repository: Path, branch_ref: str, base_ref: str) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_branch_point_request[repository] = request_id
        self._branch_point_requests[runner] = (
            repository,
            branch_ref,
            base_ref,
            request_id,
        )
        runner.completed.connect(self._handle_branch_point)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                ("merge-base", branch_ref, base_ref),
                repository,
                "find branch point",
            )
        )
        return runner

    def request_stashes(self, repository: Path) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_stash_request[repository] = request_id
        self._stash_requests[runner] = (repository, request_id)
        runner.completed.connect(self._handle_stashes)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                (
                    "stash",
                    "list",
                    "--format=%gd%x00%H%x00%gs%x1e",
                ),
                repository,
                "read stashes",
            )
        )
        return runner

    def request_stash_action(self, repository: Path, stash: StashInfo, *, action: str) -> GitRunner:
        if action not in {"apply", "pop", "drop"}:
            raise ValueError(f"Unsupported stash action: {action}")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = "stashes:changed"
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(
                ("stash", action, stash.ref),
                repository,
                f"{action} stash",
            ),
        )
        return runner

    def request_rename_stash(self, repository: Path, stash: StashInfo, message: str) -> GitRunner:
        message = validate_stash_message(message)
        match = re.fullmatch(r"stash@\{(\d+)\}", stash.ref)
        if match is None:
            raise ValueError("Select a stash from the stash list.")
        workflow = _StashRenameWorkflow(
            repository, stash, message, f"stash@{{{int(match[1]) + 1}}}"
        )
        return self._run_stash_rename(
            workflow, ("rev-parse", "--verify", "--end-of-options", stash.ref)
        )

    def _run_stash_rename(
        self, workflow: _StashRenameWorkflow, arguments: tuple[str, ...],
        input_data: bytes | None = None,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._stash_rename_workflows[runner] = workflow
        runner.completed.connect(self._handle_stash_rename)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner, GitCommand(arguments, workflow.repository, "rename stash"), input_data,
            continuation=workflow.step != "verify",
        )
        return runner

    @Slot(object)
    def _handle_stash_rename(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            return
        workflow = self._stash_rename_workflows.pop(runner, None)
        self._release_runner(runner)
        if workflow is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected stash rename result.")
            return
        if result.cancelled or not result.succeeded:
            detail = result.error_text or "Stash rename was cancelled or could not finish."
            self._stash_rename_failed(workflow, detail)
            return
        if workflow.step == "verify":
            if result.stdout.strip().decode("ascii", errors="replace") != workflow.stash.oid:
                self._stash_rename_failed(workflow, "The stash list changed. Try again.")
                return
            workflow.step = "read"
            self._run_stash_rename(workflow, ("cat-file", "commit", workflow.stash.oid))
        elif workflow.step == "read":
            try:
                content = renamed_stash_commit(result.stdout, workflow.message)
            except ValueError as error:
                self.operation_failed.emit(str(error))
                return
            workflow.step = "hash"
            self._run_stash_rename(
                workflow, ("hash-object", "-t", "commit", "-w", "--stdin"), content
            )
        elif workflow.step == "hash":
            workflow.new_oid = result.stdout.strip().decode("ascii", errors="replace")
            if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", workflow.new_oid):
                self.operation_failed.emit("Git returned an invalid renamed stash identifier.")
                return
            if workflow.new_oid == workflow.stash.oid:
                self.mutation_ready.emit("stashes:changed")
                return
            workflow.step = "store"
            self._run_stash_rename(
                workflow, ("stash", "store", "-m", workflow.message, workflow.new_oid)
            )
        elif workflow.step == "store":
            workflow.stored = True
            workflow.step = "verify-copy"
            self._run_stash_rename(
                workflow, ("rev-parse", "--revs-only", "refs/stash", workflow.old_ref)
            )
        elif workflow.step == "verify-copy":
            expected = [workflow.new_oid.encode("ascii"), workflow.stash.oid.encode("ascii")]
            if result.stdout.splitlines() != expected:
                self._stash_rename_failed(workflow, "The stash list changed during rename.")
                return
            workflow.step = "drop-original"
            self._run_stash_rename(workflow, ("stash", "drop", workflow.old_ref))
        else:
            self.mutation_ready.emit("stashes:changed")

    def _stash_rename_failed(self, workflow: _StashRenameWorkflow, detail: str) -> None:
        if workflow.stored or workflow.step == "store":
            detail += " Your stashed changes are kept. The list may contain both names."
        self.request_stashes(workflow.repository)
        self.operation_failed.emit(detail)

    def request_create_tag(
        self, repository: Path, name: str, target: str, message: str = ""
    ) -> GitRunner:
        arguments = ("tag", "-a", name, target, "-m", message) if message else ("tag", name, target)
        return self._request_simple_mutation(repository, arguments, "tags:changed", "create tag")

    def request_delete_tag(self, repository: Path, name: str) -> GitRunner:
        return self._request_simple_mutation(
            repository, ("tag", "-d", name), "tags:changed", "delete tag"
        )

    def request_push_tag(self, repository: Path, name: str) -> GitRunner:
        return self._request_simple_mutation(
            repository,
            ("push", "--progress", "origin", f"refs/tags/{name}"),
            "tags:changed",
            "push tag",
        )

    def _request_simple_mutation(
        self,
        repository: Path,
        arguments: tuple[str, ...],
        result: str,
        operation: str,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = result
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(runner, GitCommand(arguments, repository, operation))
        return runner

    def request_checkout(
        self, repository: Path, branch: BranchInfo, *, autostash: bool = False
    ) -> GitRunner:
        if autostash:
            workflow = _CheckoutWorkflow(repository, branch, "stash")
            return self._run_checkout_workflow(
                workflow,
                (
                    "stash",
                    "push",
                    "-u",
                    "-m",
                    f"MyGitClient automatic stash before checkout {branch.name}",
                ),
                "stash changes before checkout",
            )
        arguments = ("switch", "--track", branch.name) if branch.remote else ("switch", branch.name)
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = f"branch:{branch.name}"
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(runner, GitCommand(arguments, repository, "checkout branch"))
        return runner

    def request_checkout_discarding_changes(
        self, repository: Path, branch: BranchInfo
    ) -> GitRunner:
        arguments = ["switch", "--discard-changes"]
        if branch.remote:
            arguments.extend(("--track", branch.name))
        else:
            arguments.append(branch.name)
        return self._request_simple_mutation(
            repository,
            tuple(arguments),
            f"branch:{branch.name}",
            "checkout branch and discard changes",
        )

    def request_checkout_commit(self, repository: Path, commit: CommitSummary) -> GitRunner:
        return self._request_simple_mutation(
            repository,
            ("switch", "--detach", commit.oid),
            f"commit:{commit.oid[:8]}",
            "checkout commit",
        )

    def _run_checkout_workflow(
        self,
        workflow: _CheckoutWorkflow,
        arguments: tuple[str, ...],
        operation: str,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._checkout_workflows[runner] = workflow
        runner.completed.connect(self._handle_checkout_workflow)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(arguments, workflow.repository, operation),
            continuation=workflow.step != "stash",
        )
        return runner

    def request_create_branch(self, repository: Path, name: str) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = f"branch:{name}"
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner, GitCommand(("switch", "-c", name), repository, "create branch")
        )
        return runner

    def request_create_branch_from(
        self, repository: Path, name: str, start_point: BranchInfo
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = f"branch:{name}"
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(
                ("switch", "-c", name, start_point.name),
                repository,
                "create branch from ref",
            ),
        )
        return runner

    def request_create_worktree(
        self, repository: Path, path: Path, branch: BranchInfo
    ) -> GitRunner:
        return self._request_simple_mutation(
            repository,
            ("worktree", "add", str(path), branch.name),
            "worktrees:changed",
            f"create worktree for {branch.name}",
        )

    def request_rename_branch(
        self, repository: Path, branch: BranchInfo, new_name: str
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = "branches:renamed"
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner, GitCommand(("branch", "-m", branch.name, new_name), repository, "rename branch")
        )
        return runner

    def request_rename_remote_branch(
        self, repository: Path, branch: BranchInfo, new_name: str, *, token: str | None = None
    ) -> GitRunner:
        remote, separator, old_name = branch.name.partition("/")
        if not branch.remote or not separator or not remote or not old_name:
            raise ValueError("Remote branch must include a remote and branch name")
        if new_name == old_name:
            raise ValueError("The new branch name must be different")
        workflow = _RemoteRenameWorkflow(repository, branch, remote, old_name, new_name, token)
        return self._run_remote_rename(workflow, ("check-ref-format", f"refs/heads/{new_name}"))

    def _run_remote_rename(
        self,
        workflow: _RemoteRenameWorkflow,
        arguments: tuple[str, ...],
        *,
        allow_retry: bool = True,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._remote_rename_workflows[runner] = workflow
        if allow_retry and workflow.step in {"inspect", "push"}:
            self._remember_credential_retry(runner, workflow.token)
        runner.completed.connect(self._handle_remote_rename)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(arguments, workflow.repository, f"rename remote branch: {workflow.step}"),
            continuation=workflow.step != "validate",
        )
        return runner

    @Slot(object)
    def _handle_remote_rename(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            return
        workflow = self._remote_rename_workflows.pop(runner, None)
        retry_token = self._credential_retry_tokens.pop(runner, None)
        self._release_runner(runner)
        if workflow is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected remote rename result")
            return
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            if retry_token is not None and is_credential_failure(result.error_text):
                self._run_remote_rename(
                    workflow,
                    self._authenticated_retry_command(result.command, retry_token).arguments,
                    allow_retry=False,
                )
                return
            detail = result.error_text or "Invalid branch name or remote rename rejected"
            if workflow.step in {"tracking", "configure"}:
                detail = (
                    "The remote branch was renamed, but local upstream update failed. " + detail
                )
            self.operation_failed.emit(detail)
            return
        if workflow.step == "validate":
            workflow.step = "inspect"
            self._run_remote_rename(
                workflow,
                (
                    "ls-remote", "--heads", "--", workflow.remote,
                    f"refs/heads/{workflow.old_name}", f"refs/heads/{workflow.new_name}",
                ),
            )
            return
        if workflow.step == "inspect":
            refs = dict(
                (ref, oid)
                for oid, ref in (
                    line.split("\t", 1)
                    for line in result.stdout.decode("utf-8", errors="surrogateescape").splitlines()
                )
            )
            if f"refs/heads/{workflow.new_name}" in refs:
                self.operation_failed.emit("A remote branch with the new name already exists.")
                return
            if refs.get(f"refs/heads/{workflow.old_name}") != workflow.branch.oid:
                self.operation_failed.emit(
                    "The remote branch changed or was deleted. Fetch and retry."
                )
                return
            workflow.step = "push"
            old_ref = f"refs/heads/{workflow.old_name}"
            new_ref = f"refs/heads/{workflow.new_name}"
            self._run_remote_rename(
                workflow,
                (
                    "push", "--progress", "--atomic",
                    f"--force-with-lease={old_ref}:{workflow.branch.oid}",
                    f"--force-with-lease={new_ref}:",
                    "--", workflow.remote,
                    f"{workflow.branch.oid}:{new_ref}", f":{old_ref}",
                ),
            )
            return
        if workflow.step == "push":
            workflow.step = "tracking"
            self._run_remote_rename(
                workflow,
                (
                    "for-each-ref",
                    "--format=%(refname:strip=2)%00%(upstream:remotename)%00"
                    "%(upstream:remoteref)",
                    "refs/heads/",
                ),
            )
            return
        if workflow.step == "tracking":
            tracking: list[str] = []
            for line in result.stdout.decode("utf-8", errors="surrogateescape").splitlines():
                name, remote, ref = line.split("\0")
                if remote == workflow.remote and ref == f"refs/heads/{workflow.old_name}":
                    tracking.append(name)
            workflow.tracking_branches = tuple(tracking)
            workflow.step = "configure"
        if workflow.tracking_branches:
            name, *remaining = workflow.tracking_branches
            workflow.tracking_branches = tuple(remaining)
            self._run_remote_rename(
                workflow,
                ("config", f"branch.{name}.merge", f"refs/heads/{workflow.new_name}"),
            )
            return
        self.mutation_ready.emit("branches:renamed")

    def request_delete_branch(
        self, repository: Path, branch: BranchInfo, *, force: bool = False
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = "branches:deleted"
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        flag = "-D" if force else "-d"
        self._operation_queue.enqueue(
            runner,
            GitCommand(("branch", flag, branch.name), repository, "delete branch"),
        )
        return runner

    def request_delete_local_and_remote_branch(
        self, repository: Path, branch: BranchInfo, *, force: bool = False,
        token: str | None = None,
    ) -> GitRunner:
        if branch.remote or branch.current or not branch.upstream or branch.upstream_gone:
            raise ValueError("Select an inactive local branch with an existing upstream")
        workflow = _BranchDeleteWorkflow(repository, branch, force, token)
        return self._run_branch_delete(
            workflow,
            (
                "for-each-ref",
                "--format=%(refname)%00%(upstream:remotename)%00"
                "%(upstream:remoteref)%00%(upstream:short)",
                branch.full_name,
            ),
        )

    def _run_branch_delete(
        self, workflow: _BranchDeleteWorkflow, arguments: tuple[str, ...], *,
        allow_retry: bool = True,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._branch_delete_workflows[runner] = workflow
        if workflow.step == "remote" and allow_retry:
            self._remember_credential_retry(runner, workflow.token)
        runner.completed.connect(self._handle_branch_delete)
        runner.failed_to_start.connect(self._handle_branch_delete_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(
                arguments, workflow.repository, f"delete local and remote branch: {workflow.step}"
            ),
            continuation=workflow.step != "upstream",
        )
        return runner

    @Slot(str)
    def _handle_branch_delete_start_error(self, message: str) -> None:
        runner = self.sender()
        if isinstance(runner, GitRunner):
            workflow = self._branch_delete_workflows.pop(runner, None)
            if workflow is not None and workflow.local_deleted:
                self.mutation_ready.emit("branches:deleted")
                message = (
                    "The local branch was deleted, but remote deletion could not start. " + message
                )
        self._handle_start_error(message)

    @Slot(object)
    def _handle_branch_delete(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            return
        workflow = self._branch_delete_workflows.pop(runner, None)
        retry_token = self._credential_retry_tokens.pop(runner, None)
        self._release_runner(runner)
        if workflow is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected branch deletion result")
            return
        if result.cancelled or not result.succeeded:
            if workflow.step == "local" and result.succeeded:
                workflow.local_deleted = True
            if (
                not result.cancelled and retry_token is not None
                and is_credential_failure(result.error_text)
            ):
                self._run_branch_delete(
                    workflow,
                    self._authenticated_retry_command(result.command, retry_token).arguments,
                    allow_retry=False,
                )
                return
            if workflow.local_deleted:
                self.mutation_ready.emit("branches:deleted")
                detail = "Remote deletion was cancelled." if result.cancelled else result.error_text
                name = workflow.remote_ref.removeprefix("refs/heads/")
                self.operation_failed.emit(
                    "The local branch was deleted. Could not delete remote branch "
                    f"'{workflow.remote}/{name}': {detail}"
                )
            elif result.cancelled:
                self.operation_cancelled.emit()
            else:
                self.operation_failed.emit(result.error_text or "Could not delete branch")
            return
        if workflow.step == "upstream":
            records = (
                line.split("\0")
                for line in result.stdout.decode("utf-8", errors="surrogateescape").splitlines()
            )
            record = next(
                (
                    record for record in records
                    if len(record) == 4 and record[0] == workflow.branch.full_name
                ),
                None,
            )
            if (
                record is None or record[1] in {"", "."}
                or not record[2].startswith("refs/heads/")
                or record[3] != workflow.branch.upstream
            ):
                self.operation_failed.emit(
                    "The branch upstream changed or is not a remote branch. Refresh and retry."
                )
                return
            workflow.remote, workflow.remote_ref = record[1:3]
            workflow.step = "local"
            self._run_branch_delete(
                workflow, ("branch", "-D" if workflow.force else "-d", "--", workflow.branch.name)
            )
        elif workflow.step == "local":
            workflow.local_deleted = True
            workflow.step = "remote"
            self._run_branch_delete(
                workflow,
                ("push", "--progress", "--delete", "--", workflow.remote, workflow.remote_ref),
            )
        else:
            self.mutation_ready.emit("branches:remote-deleted")

    def request_delete_remote_branch(self, repository: Path, branch: BranchInfo) -> GitRunner:
        remote, separator, branch_name = branch.name.partition("/")
        if not branch.remote or not separator or not remote or not branch_name:
            raise ValueError("Remote branch must include a remote and branch name")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = "branches:remote-deleted"
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(
                ("push", "--progress", remote, "--delete", branch_name),
                repository,
                "delete remote branch",
            ),
        )
        return runner

    def request_pull(
        self,
        repository: Path,
        *,
        rebase: bool,
        autostash: bool,
        recurse_submodules: bool = False,
        token: str | None = None,
    ) -> GitRunner:
        arguments = ["pull", "--progress", "--rebase" if rebase else "--no-rebase"]
        if autostash:
            arguments.append("--autostash")
        if recurse_submodules:
            arguments.append("--recurse-submodules")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = "pull"
        self._remember_credential_retry(runner, token)
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner, GitCommand(tuple(arguments), repository, "pull changes")
        )
        return runner

    def request_reset_to_upstream(
        self,
        repository: Path,
        *,
        recurse_submodules: bool = False,
        token: str | None = None,
    ) -> GitRunner:
        workflow = _ResetToUpstreamWorkflow(repository, recurse_submodules)
        arguments = ["fetch", "--progress", "--prune"]
        if recurse_submodules:
            arguments.append("--recurse-submodules")
        runner = self._run_reset_to_upstream_workflow(
            workflow, tuple(arguments), "fetch before resetting to upstream"
        )
        self._remember_credential_retry(runner, token)
        return runner

    def _run_reset_to_upstream_workflow(
        self,
        workflow: _ResetToUpstreamWorkflow,
        arguments: tuple[str, ...],
        operation: str,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._reset_to_upstream_workflows[runner] = workflow
        runner.completed.connect(self._handle_reset_to_upstream_workflow)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(arguments, workflow.repository, operation),
            continuation=workflow.step != "fetch",
        )
        return runner

    def request_fetch(
        self,
        repository: Path,
        *,
        recurse_submodules: bool = False,
        token: str | None = None,
    ) -> GitRunner:
        arguments = ["fetch", "--progress", "--prune"]
        if recurse_submodules:
            arguments.append("--recurse-submodules")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = "fetch"
        self._remember_credential_retry(runner, token)
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(tuple(arguments), repository, "fetch changes"),
        )
        return runner

    def request_push(
        self,
        repository: Path,
        *,
        branch: str,
        set_upstream: bool,
        force_with_lease: bool = False,
        recurse_submodules: bool = False,
        token: str | None = None,
    ) -> GitRunner:
        arguments = ["push", "--progress"]
        if force_with_lease:
            arguments.append("--force-with-lease")
        if recurse_submodules:
            arguments.append("--recurse-submodules=on-demand")
        if set_upstream:
            arguments.extend(("--set-upstream", "origin", branch))
        else:
            # A local rename preserves the upstream's old name. Git's default
            # "simple" push refuses that valid mapping; honor the configured upstream.
            arguments[:0] = ["-c", "push.default=upstream"]
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = "push"
        self._remember_credential_retry(runner, token)
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner, GitCommand(tuple(arguments), repository, "push changes")
        )
        return runner

    def request_publish_repository(
        self, repository: Path, remote_url: str, branch: str
    ) -> GitRunner:
        workflow = _PublishRepositoryWorkflow(repository, remote_url, branch)
        return self._run_publish_repository_workflow(
            workflow,
            ("remote", "add", "origin", remote_url),
            "add GitHub remote",
        )

    def _run_publish_repository_workflow(
        self,
        workflow: _PublishRepositoryWorkflow,
        arguments: tuple[str, ...],
        operation: str,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._publish_repository_workflows[runner] = workflow
        runner.completed.connect(self._handle_publish_repository_workflow)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(arguments, workflow.repository, operation),
            continuation=workflow.step != "remote",
        )
        return runner

    def request_commit_files(self, repository: Path, commit_oid: str) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_commit_files_request[repository] = request_id
        self._commit_files_requests[runner] = (repository, commit_oid, request_id)
        runner.completed.connect(self._handle_commit_files)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                (
                    "diff-tree",
                    "--root",
                    "--no-commit-id",
                    "--name-status",
                    "--find-renames",
                    "-r",
                    "-z",
                    commit_oid,
                ),
                repository,
                "read commit files",
            )
        )
        return runner

    def request_cherry_pick_preview(
        self, repository: Path, commits: tuple[CommitSummary, ...]
    ) -> GitRunner:
        if not commits:
            raise ValueError("At least one commit is required")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_cherry_pick_preview_request[repository] = request_id
        self._cherry_pick_preview_requests[runner] = (
            repository,
            commits,
            request_id,
        )
        runner.completed.connect(self._handle_cherry_pick_preview)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                (
                    "show",
                    "--format=",
                    "--name-only",
                    "--find-renames",
                    "-z",
                    *(commit.oid for commit in commits),
                ),
                repository,
                "preview cherry-pick",
            )
        )
        return runner

    def request_cherry_pick(
        self,
        repository: Path,
        commits: tuple[CommitSummary, ...],
        *,
        autostash: bool,
    ) -> GitRunner:
        if not commits:
            raise ValueError("At least one commit is required")
        if any(len(commit.parent_oids) > 1 for commit in commits):
            raise ValueError("Merge commits require an explicit mainline parent")
        workflow = _CherryPickWorkflow(
            repository,
            commits,
            "stash" if autostash else "cherry-pick",
        )
        if autostash:
            return self._run_cherry_pick_workflow(
                workflow,
                (
                    "stash",
                    "push",
                    "-u",
                    "-m",
                    "MyGitClient automatic stash before cherry-pick",
                ),
                "stash changes before cherry-pick",
            )
        return self._run_cherry_pick_workflow(
            workflow,
            ("cherry-pick", "--", *(commit.oid for commit in commits)),
            "cherry-pick commits",
        )

    def _run_cherry_pick_workflow(
        self,
        workflow: _CherryPickWorkflow,
        arguments: tuple[str, ...],
        operation: str,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._cherry_pick_workflows[runner] = workflow
        runner.completed.connect(self._handle_cherry_pick_workflow)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(arguments, workflow.repository, operation),
            continuation=workflow.step != "stash",
        )
        return runner

    def request_revert_preview(
        self, repository: Path, commits: tuple[CommitSummary, ...]
    ) -> GitRunner:
        if not commits:
            raise ValueError("At least one commit is required")
        if any(len(commit.parent_oids) > 1 for commit in commits):
            raise ValueError("Merge commits require an explicit mainline parent")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_revert_preview_request[repository] = request_id
        self._revert_preview_requests[runner] = (repository, commits, request_id)
        runner.completed.connect(self._handle_revert_preview)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                (
                    "show",
                    "--format=",
                    "--no-color",
                    "--find-renames",
                    *(commit.oid for commit in commits),
                ),
                repository,
                "preview revert",
            )
        )
        return runner

    def request_revert(self, repository: Path, commits: tuple[CommitSummary, ...]) -> GitRunner:
        if not commits:
            raise ValueError("At least one commit is required")
        if any(len(commit.parent_oids) > 1 for commit in commits):
            raise ValueError("Merge commits require an explicit mainline parent")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._revert_workflows[runner] = _RevertWorkflow(repository, commits)
        runner.completed.connect(self._handle_revert_workflow)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(
                ("revert", "--no-edit", "--", *(commit.oid for commit in commits)),
                repository,
                "revert commits",
            ),
        )
        return runner

    def request_rebase_preview(self, repository: Path, target: BranchInfo) -> GitRunner:
        if target.current:
            raise ValueError("Cannot rebase a branch onto itself")
        request_id = next(self._request_ids)
        self._latest_rebase_preview_request[repository] = request_id
        workflow = _RebasePreviewWorkflow(repository, target, request_id)
        return self._run_rebase_preview(
            workflow,
            ("rev-parse", "HEAD"),
            "read rebase recovery point",
        )

    def _run_rebase_preview(
        self,
        workflow: _RebasePreviewWorkflow,
        arguments: tuple[str, ...],
        operation: str,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._rebase_preview_workflows[runner] = workflow
        runner.completed.connect(self._handle_rebase_preview)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(GitCommand(arguments, workflow.repository, operation))
        return runner

    def request_rebase(self, repository: Path, target: BranchInfo, *, autostash: bool) -> GitRunner:
        if target.current:
            raise ValueError("Cannot rebase a branch onto itself")
        arguments = ["rebase"]
        if autostash:
            arguments.append("--autostash")
        arguments.append(target.full_name)
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._rebase_requests[runner] = (repository, target)
        runner.completed.connect(self._handle_rebase)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(tuple(arguments), repository, f"rebase onto {target.name}"),
        )
        return runner

    def request_interactive_rebase(
        self,
        repository: Path,
        target: BranchInfo,
        base_oid: str,
        items: tuple[RebaseTodoItem, ...],
        *,
        autostash: bool,
    ) -> GitRunner:
        if target.current or not items:
            raise ValueError("Interactive rebase needs a target and at least one commit")
        environment = _write_interactive_todo(repository, items)
        arguments = ["rebase", "-i"]
        if autostash:
            arguments.append("--autostash")
        arguments.extend(("--onto", target.full_name, base_oid))
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._rebase_requests[runner] = (repository, target)
        runner.completed.connect(self._handle_rebase)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(
                tuple(arguments), repository, f"interactive rebase onto {target.name}", environment
            ),
        )
        return runner

    def request_reword_commit(
        self, repository: Path, commit: CommitSummary, message: str, *, autostash: bool
    ) -> GitRunner:
        """Replace one commit's message and replay the commits after it unchanged."""

        if len(commit.parent_oids) > 1:
            raise ValueError("Merge commits cannot be reworded")
        state = resolve_git_dir(repository) / "mygitclient-rebase-state"
        if state.exists():
            shutil.rmtree(state)
        state.mkdir(parents=True)
        (state / "message-0.txt").write_text(message.rstrip() + "\n", encoding="utf-8")
        helper = Path(__file__).with_name("rebase_editor.py")
        python = str(Path(sys.executable))
        environment = (
            ("MYGITCLIENT_REBASE_STATE", str(state)),
            ("MYGITCLIENT_REWORD_OID", commit.oid),
            ("GIT_SEQUENCE_EDITOR", f'"{python}" "{helper}" reword-first'),
            ("GIT_EDITOR", "true"),
        )
        arguments = ["rebase", "-i", "--rebase-merges"]
        if autostash:
            arguments.append("--autostash")
        arguments.append(commit.parent_oids[0] if commit.parent_oids else "--root")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._rebase_requests[runner] = (repository, None)
        runner.completed.connect(self._handle_rebase)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(
                tuple(arguments), repository, f"edit message of {commit.oid[:8]}", environment
            ),
        )
        return runner

    def request_rebase_range(self, repository: Path, start: CommitSummary) -> GitRunner:
        """List ``start`` and every later commit up to HEAD for a rebase from ``start``."""

        base = f"{start.parent_oids[0]}..HEAD" if start.parent_oids else "HEAD"
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._rebase_range_requests[runner] = (repository, start)
        runner.completed.connect(self._handle_rebase_range)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                ("log", "--reverse", "--date=iso-strict", COMMIT_LOG_FORMAT, base),
                repository,
                "read commits to rebase",
            )
        )
        return runner

    def request_interactive_rebase_from(
        self,
        repository: Path,
        start: CommitSummary,
        items: tuple[RebaseTodoItem, ...],
        *,
        autostash: bool,
    ) -> GitRunner:
        """Replay ``items`` (``start`` up to HEAD) on top of ``start``'s parent."""

        if not items:
            raise ValueError("Interactive rebase needs at least one commit")
        environment = _write_interactive_todo(repository, items)
        arguments = ["rebase", "-i"]
        if autostash:
            arguments.append("--autostash")
        arguments.append(start.parent_oids[0] if start.parent_oids else "--root")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._rebase_requests[runner] = (repository, None)
        runner.completed.connect(self._handle_rebase)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(
                tuple(arguments),
                repository,
                f"interactive rebase from {start.oid[:8]}",
                environment,
            ),
        )
        return runner

    def request_drop_commits(
        self, repository: Path, commits: tuple[CommitSummary, ...], *, autostash: bool
    ) -> GitRunner:
        """Remove ``commits`` (oldest first) from the current branch, keeping later ones."""

        return self._request_rewrite_commits(
            repository,
            commits,
            (("MYGITCLIENT_DROP_OIDS", " ".join(commit.oid for commit in commits)),),
            None,
            f"drop {len(commits)} commit(s)",
            autostash=autostash,
        )

    def request_squash_commits(
        self,
        repository: Path,
        commits: tuple[CommitSummary, ...],
        message: str,
        *,
        autostash: bool,
    ) -> GitRunner:
        """Fold adjacent ``commits`` (oldest first) into one commit with ``message``."""

        if len(commits) < 2:
            raise ValueError("Squash needs at least two commits")
        return self._request_rewrite_commits(
            repository,
            commits,
            (("MYGITCLIENT_SQUASH_OIDS", " ".join(commit.oid for commit in commits)),),
            message,
            f"squash {len(commits)} commits",
            autostash=autostash,
        )

    def _request_rewrite_commits(
        self,
        repository: Path,
        commits: tuple[CommitSummary, ...],
        selection: tuple[tuple[str, str], ...],
        message: str | None,
        operation: str,
        *,
        autostash: bool,
    ) -> GitRunner:
        if not commits:
            raise ValueError("Select at least one commit")
        if any(len(commit.parent_oids) > 1 for commit in commits):
            raise ValueError("Merge commits cannot be dropped or squashed")
        state = resolve_git_dir(repository) / "mygitclient-rebase-state"
        if state.exists():
            shutil.rmtree(state)
        state.mkdir(parents=True)
        if message is not None:
            (state / "message-0.txt").write_text(message.rstrip() + "\n", encoding="utf-8")
        helper = Path(__file__).with_name("rebase_editor.py")
        python = str(Path(sys.executable))
        environment = (
            ("MYGITCLIENT_REBASE_STATE", str(state)),
            *selection,
            ("GIT_SEQUENCE_EDITOR", f'"{python}" "{helper}" rewrite'),
            ("GIT_EDITOR", "true"),
        )
        oldest = commits[0]
        arguments = ["rebase", "-i", "--rebase-merges"]
        if autostash:
            arguments.append("--autostash")
        arguments.append(oldest.parent_oids[0] if oldest.parent_oids else "--root")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._rebase_requests[runner] = (repository, None)
        runner.completed.connect(self._handle_rebase)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner, GitCommand(tuple(arguments), repository, operation, environment)
        )
        return runner

    def request_merge_preview(self, repository: Path, target: BranchInfo) -> GitRunner:
        if target.current:
            raise ValueError("Cannot merge a branch into itself")
        request_id = next(self._request_ids)
        self._latest_merge_preview_request[repository] = request_id
        workflow = _MergePreviewWorkflow(repository, target, request_id)
        return self._run_merge_preview(
            workflow, ("merge-base", "HEAD", target.full_name), "find merge base"
        )

    def _run_merge_preview(
        self,
        workflow: _MergePreviewWorkflow,
        arguments: tuple[str, ...],
        operation: str,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._merge_preview_workflows[runner] = workflow
        runner.completed.connect(self._handle_merge_preview)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(GitCommand(arguments, workflow.repository, operation))
        return runner

    def request_merge(self, repository: Path, target: BranchInfo, *, autostash: bool) -> GitRunner:
        arguments = ["merge", "--no-edit"]
        if autostash:
            arguments.append("--autostash")
        arguments.append(target.full_name)
        return self._request_simple_mutation(
            repository, tuple(arguments), "merge", f"merge {target.name}"
        )

    def request_reflog(self, repository: Path) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._reflog_requests[runner] = repository
        runner.completed.connect(self._handle_reflog)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                ("reflog", "-n", "100", "--date=iso", "--format=%h  %gd  %cd  %gs"),
                repository,
                "read reflog",
            )
        )
        return runner

    def request_amend_preview(self, repository: Path, commit_oid: str) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_amend_preview_request[repository] = request_id
        self._amend_preview_requests[runner] = (repository, commit_oid, request_id)
        runner.completed.connect(self._handle_amend_preview)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                (
                    "show",
                    "--format=%B%x00%P%x00",
                    "--root",
                    "--no-ext-diff",
                    "--no-color",
                    commit_oid,
                ),
                repository,
                "read amend preview",
            )
        )
        return runner

    def request_amend_diff(
        self,
        repository: Path,
        commit_oid: str,
        *,
        parent_oid: str | None,
        path: str | None = None,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        key = (repository, path)
        self._latest_amend_diff_request[key] = request_id
        self._amend_diff_requests[runner] = (repository, commit_oid, path, request_id)
        runner.completed.connect(self._handle_amend_diff)
        runner.failed_to_start.connect(self._handle_start_error)
        arguments = [
            "diff",
            "--cached",
            "--no-ext-diff",
            "--no-color",
            parent_oid or self.EMPTY_TREE,
        ]
        if path is not None:
            arguments.extend(("--", path))
        runner.run(
            GitCommand(
                tuple(arguments),
                repository,
                "read amended commit diff",
            )
        )
        return runner

    def request_amend_file(
        self,
        repository: Path,
        commit_oid: str,
        parent_oid: str | None,
        path: str,
        *,
        included: bool,
    ) -> GitRunner:
        if included:
            arguments = ("add", "-A", "--", path)
            operation = "include file in amended commit"
        else:
            arguments = ("reset", "-q", parent_oid or self.EMPTY_TREE, "--", path)
            operation = "exclude file from amended commit"
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = path
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(runner, GitCommand(arguments, repository, operation))
        return runner

    def request_commit_diff(
        self,
        repository: Path,
        commit_oid: str,
        path: str,
        *,
        parent_oid: str | None,
        ignore_whitespace: bool = False,
        context_lines: int = 3,
    ) -> GitRunner:
        if context_lines < 0:
            raise ValueError("Diff context cannot be negative")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_commit_diff_request[(repository, commit_oid, path)] = request_id
        self._commit_diff_requests[runner] = (repository, commit_oid, path, request_id)
        runner.completed.connect(self._handle_commit_diff)
        runner.failed_to_start.connect(self._handle_start_error)
        arguments = list(
            ("diff", "--no-ext-diff", "--no-color", parent_oid, commit_oid, "--", path)
            if parent_oid is not None
            else (
                "show",
                "--format=",
                "--root",
                "--no-ext-diff",
                "--no-color",
                commit_oid,
                "--",
                path,
            )
        )
        if ignore_whitespace:
            arguments.insert(1, "--ignore-all-space")
        arguments.insert(1, f"--unified={context_lines}")
        runner.run(GitCommand(tuple(arguments), repository, "read commit diff"))
        return runner

    def request_history(
        self,
        repository: Path,
        *,
        offset: int = 0,
        limit: int = HISTORY_PAGE_SIZE,
        refs: tuple[str, ...] = (),
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_history_request[repository] = request_id
        self._history_requests[runner] = (repository, offset, limit, request_id)
        runner.completed.connect(self._handle_history)
        runner.failed_to_start.connect(self._handle_start_error)
        revisions = refs or ("--branches", "--remotes", "--tags")
        arguments = (
            "log",
            f"--skip={offset}",
            f"--max-count={limit + 1}",
            "--date=iso-strict",
            COMMIT_LOG_FORMAT,
            *revisions,
        )
        runner.run(GitCommand(arguments, repository, "read commit history"))
        return runner

    def request_review_commits(
        self, repository: Path, branch: str, target_branch: str, *, limit: int = 200
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        key = (repository, branch, target_branch)
        self._latest_review_commit_request[key] = request_id
        self._review_commit_requests[runner] = (repository, branch, target_branch, request_id)
        runner.completed.connect(self._handle_review_commits)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                (
                    "log",
                    f"--max-count={limit}",
                    "--date=iso-strict",
                    COMMIT_LOG_FORMAT,
                    branch,
                    "--not",
                    target_branch,
                ),
                repository,
                "read review commit history",
            )
        )
        return runner

    def request_incoming_commits(
        self,
        repository: Path,
        branch_ref: str,
        upstream_ref: str,
        *,
        limit: int = 20,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        key = (repository, branch_ref)
        self._latest_incoming_commit_request[key] = request_id
        self._incoming_commit_requests[runner] = (
            repository,
            branch_ref,
            upstream_ref,
            limit,
            request_id,
        )
        runner.completed.connect(self._handle_incoming_commits)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                (
                    "log",
                    f"--max-count={limit + 1}",
                    "--date=iso-strict",
                    COMMIT_LOG_FORMAT,
                    f"{branch_ref}..{upstream_ref}",
                ),
                repository,
                "read incoming commits",
            )
        )
        return runner

    def request_ref_comparison(
        self, repository: Path, base_ref: str, compare_ref: str, *, merge_base: bool = True
    ) -> GitRunner:
        command = GitCommand(
            (
                "diff", "--name-status", "-z", "--find-renames",
                f"{base_ref}{'...' if merge_base else '..'}{compare_ref}",
            ),
            repository,
            "compare refs",
        )
        if pending := self._pending_reads.get(command):
            self._latest_comparison_request[(repository, base_ref, compare_ref)] = (
                self._comparison_requests[pending][-1]
            )
            return pending
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_comparison_request[(repository, base_ref, compare_ref)] = request_id
        self._comparison_requests[runner] = (
            repository,
            base_ref,
            compare_ref,
            request_id,
        )
        runner.completed.connect(self._handle_ref_comparison)
        runner.failed_to_start.connect(self._handle_start_error)
        self._pending_reads[command] = runner
        runner.run(command)
        return runner

    def request_ref_comparison_diff(
        self,
        repository: Path,
        base_ref: str,
        compare_ref: str,
        path: str,
        *,
        ignore_whitespace: bool = False,
        context_lines: int = 3,
        merge_base: bool = True,
    ) -> GitRunner:
        if context_lines < 0:
            raise ValueError("Diff context cannot be negative")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_comparison_diff_request[(repository, base_ref, compare_ref, path)] = request_id
        self._comparison_diff_requests[runner] = (
            repository,
            base_ref,
            compare_ref,
            path,
            request_id,
        )
        runner.completed.connect(self._handle_ref_comparison_diff)
        runner.failed_to_start.connect(self._handle_start_error)
        arguments = [
            "diff",
            "--no-ext-diff",
            "--no-color",
            f"{base_ref}{'...' if merge_base else '..'}{compare_ref}",
            "--",
            path,
        ]
        if ignore_whitespace:
            arguments.insert(1, "--ignore-all-space")
        arguments.insert(1, f"--unified={context_lines}")
        runner.run(
            GitCommand(
                tuple(arguments),
                repository,
                "read ref comparison diff",
            )
        )
        return runner

    def request_status(self, repository: Path) -> GitRunner:
        command = GitCommand(
            arguments=(
                "status", "--porcelain=v2", "--branch", "--untracked-files=all", "-z",
            ),
            working_directory=repository,
            operation="read repository status",
            environment=(("GIT_OPTIONAL_LOCKS", "0"),),
        )
        if pending := self._pending_reads.get(command):
            return pending
        self.repository_operation_ready.emit(
            RepositoryOperationSnapshot(
                repository,
                detect_repository_operation(resolve_git_dir(repository)),
            )
        )
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_status_request[repository] = request_id
        self._status_requests[runner] = (repository, request_id)
        runner.completed.connect(self._handle_status)
        runner.failed_to_start.connect(self._handle_start_error)
        self._pending_reads[command] = runner
        runner.run(command)
        return runner

    def request_repository_operation(self, repository: Path) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_operation_state_request[repository] = request_id
        self._operation_state_requests[runner] = (repository, request_id)
        runner.completed.connect(self._handle_repository_operation)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                ("rev-parse", "--absolute-git-dir"),
                repository,
                "read repository operation",
            )
        )
        return runner

    def request_repository_operation_action(
        self, repository: Path, *, kind: str, action: str
    ) -> GitRunner:
        supported: dict[str, frozenset[str]] = {
            "merge": frozenset({"continue", "abort"}),
            "rebase": frozenset({"continue", "skip", "abort"}),
            "cherry-pick": frozenset({"continue", "skip", "abort"}),
            "revert": frozenset({"continue", "skip", "abort"}),
        }
        if kind not in supported or action not in supported[kind]:
            raise ValueError(f"Unsupported {kind} action: {action}")
        arguments = (kind, f"--{action}")
        environment: tuple[tuple[str, str], ...] = ()
        if action == "continue":
            arguments = ("-c", "core.editor=true", *arguments)
            state = resolve_git_dir(repository) / "mygitclient-rebase-state"
            if kind == "rebase" and state.is_dir():
                helper = Path(__file__).with_name("rebase_editor.py")
                environment = _interactive_rebase_environment(
                    state, str(Path(sys.executable)), helper
                )
                arguments = (kind, f"--{action}")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._operation_action_requests[runner] = (repository, kind, action)
        runner.completed.connect(self._handle_repository_operation_action)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(arguments, repository, f"{action} {kind}", environment),
        )
        return runner

    def request_diff(
        self,
        repository: Path,
        file: FileStatus,
        *,
        staged: bool,
        ignore_whitespace: bool = False,
        context_lines: int = 3,
    ) -> GitRunner:
        if context_lines < 0:
            raise ValueError("Diff context cannot be negative")
        untracked = file.index_status == "?"
        if untracked:
            arguments = ["diff", "--no-index", "--no-color", "--", "/dev/null", file.path]
        else:
            arguments = ["diff", "--no-ext-diff", "--no-color"]
            if staged:
                arguments.append("--cached")
        if ignore_whitespace:
            arguments.insert(1, "--ignore-all-space")
        arguments.insert(1, f"--unified={context_lines}")
        if not untracked:
            arguments.extend(("--", file.path))

        command = GitCommand(tuple(arguments), repository, "read file diff")
        if pending := self._pending_reads.get(command):
            self._latest_diff_request[(repository, file.path, staged)] = (
                self._diff_requests[pending][-1]
            )
            return pending
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        key = (repository, file.path, staged)
        self._latest_diff_request[key] = request_id
        self._diff_requests[runner] = (
            repository,
            file.path,
            staged,
            untracked,
            request_id,
        )
        runner.completed.connect(self._handle_diff)
        runner.failed_to_start.connect(self._handle_start_error)
        self._pending_reads[command] = runner
        runner.run(command)
        return runner

    def request_stage(self, repository: Path, file: FileStatus, *, staged: bool) -> GitRunner:
        if staged:
            arguments = ("add", "--", file.path)
            operation = "stage file"
        elif file.index_status == "A":
            arguments = ("rm", "--cached", "--", file.path)
            operation = "unstage new file"
        else:
            arguments = ("restore", "--staged", "--", file.path)
            operation = "unstage file"
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = file.path
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(runner, GitCommand(arguments, repository, operation))
        return runner

    @Slot(object)
    def _handle_conflict_side_checkout(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            return
        workflow = self._conflict_side_workflows.pop(runner, None)
        self._release_runner(runner)
        if workflow is None or not isinstance(result, GitResult):
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not select conflict side")
            return
        stage_runner = GitRunner(parent=self)
        self._runners.add(stage_runner)
        self._mutation_requests[stage_runner] = workflow.file.path
        stage_runner.completed.connect(self._handle_mutation)
        stage_runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            stage_runner,
            GitCommand(
                ("add", "--", workflow.file.path),
                workflow.repository,
                f"mark {workflow.side} conflict side resolved",
            ),
        )

    def request_conflict_side(self, repository: Path, file: FileStatus, *, side: str) -> GitRunner:
        if not file.unmerged:
            raise ValueError("Conflict sides are available only for unmerged files")
        if side not in {"ours", "theirs"}:
            raise ValueError(f"Unsupported conflict side: {side}")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._conflict_side_workflows[runner] = _ConflictSideWorkflow(repository, file, side)
        runner.completed.connect(self._handle_conflict_side_checkout)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(
                ("checkout", f"--{side}", "--", file.path),
                repository,
                f"use {side} conflict side",
            ),
        )
        return runner

    def request_conflict_versions(self, repository: Path, file: FileStatus) -> GitRunner:
        if not file.unmerged:
            raise ValueError("Conflict versions are available only for unmerged files")
        request_id = next(self._request_ids)
        self._latest_conflict_versions_request[(repository, file.path)] = request_id
        workflow = _ConflictVersionsWorkflow(repository, file, request_id, contents=[])
        return self._run_conflict_version(workflow)

    def request_delete_conflict(self, repository: Path, file: FileStatus) -> GitRunner:
        if not file.unmerged:
            raise ValueError("Only an unmerged file can be deleted as a resolution")
        return self._request_simple_mutation(
            repository,
            ("rm", "--", file.path),
            file.path,
            "delete conflicted file",
        )

    def _run_conflict_version(self, workflow: _ConflictVersionsWorkflow) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._conflict_versions_workflows[runner] = workflow
        runner.completed.connect(self._handle_conflict_version)
        runner.failed_to_start.connect(self._handle_start_error)
        arguments = (
            ("check-attr", "-z", "binary", "diff", "merge", "--", workflow.file.path)
            if workflow.stage == 0
            else ("show", f":{workflow.stage}:{workflow.file.path}")
        )
        runner.run(
            GitCommand(
                arguments,
                workflow.repository,
                "read conflict attributes"
                if workflow.stage == 0
                else f"read conflict stage {workflow.stage}",
            )
        )
        return runner

    def request_mergetool(self, repository: Path, file: FileStatus) -> GitRunner:
        if not file.unmerged:
            raise ValueError("Merge tool can be launched only for an unmerged file")
        return self._request_simple_mutation(
            repository,
            ("mergetool", "--no-prompt", "--", file.path),
            "mergetool",
            f"run merge tool for {file.path}",
        )

    def request_resolve_conflict(
        self, repository: Path, file: FileStatus, content: str
    ) -> GitRunner | None:
        if not file.unmerged:
            raise ValueError("Only unmerged files can be marked resolved")
        if parse_conflict_blocks(content):
            raise ValueError("Conflict result still contains unresolved blocks")
        repository = repository.resolve()
        path = (repository / file.path).resolve()
        if not path.is_relative_to(repository):
            raise ValueError("Conflict path is outside the repository")
        try:
            path.write_text(content, encoding="utf-8", newline="")
        except OSError as error:
            self.operation_failed.emit(f"Could not save resolved file: {error}")
            return None
        return self.request_stage(repository, file, staged=True)

    def request_stage_all(self, repository: Path, *, staged: bool, has_head: bool) -> GitRunner:
        if staged:
            arguments = ("add", "-A", "--", ".")
            operation = "stage all files"
        elif has_head:
            arguments = ("reset", "-q", "HEAD", "--", ".")
            operation = "unstage all files"
        else:
            arguments = ("rm", "-r", "--cached", "--", ".")
            operation = "unstage all new files"
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = "."
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(runner, GitCommand(arguments, repository, operation))
        return runner

    def request_stage_files(
        self,
        repository: Path,
        files: tuple[FileStatus, ...],
        *,
        staged: bool,
        has_head: bool,
    ) -> GitRunner:
        paths = tuple(file.path for file in files)
        if staged:
            arguments = ("add", "--", *paths)
            operation = "stage selected files"
        elif has_head:
            arguments = ("restore", "--staged", "--", *paths)
            operation = "unstage selected files"
        else:
            arguments = ("rm", "-r", "--cached", "--", *paths)
            operation = "unstage selected new files"
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = paths[0] if len(paths) == 1 else "."
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(runner, GitCommand(arguments, repository, operation))
        return runner

    def request_submodule_init(
        self, repository: Path, path: str, *, recursive: bool = False
    ) -> GitRunner:
        arguments = ["submodule", "update", "--init"]
        if recursive:
            arguments.append("--recursive")
        arguments.extend(("--", path))
        return self._request_simple_mutation(
            repository,
            tuple(arguments),
            f"submodule:init:{path}",
            f"initialize submodule {path}",
        )

    def request_submodule_update(
        self, repository: Path, path: str, *, recursive: bool = False
    ) -> GitRunner:
        arguments = ["submodule", "update"]
        if recursive:
            arguments.append("--recursive")
        arguments.extend(("--", path))
        return self._request_simple_mutation(
            repository,
            tuple(arguments),
            f"submodule:update:{path}",
            f"update submodule {path}",
        )

    def request_submodule_sync(
        self, repository: Path, path: str, *, recursive: bool = False
    ) -> GitRunner:
        arguments = ["submodule", "sync"]
        if recursive:
            arguments.append("--recursive")
        arguments.extend(("--", path))
        return self._request_simple_mutation(
            repository,
            tuple(arguments),
            f"submodule:sync:{path}",
            f"sync submodule {path}",
        )

    def request_commit(
        self,
        repository: Path,
        message: str,
        description: str,
        *,
        amend: bool,
        message_only: bool = False,
        stage_all: bool = False,
    ) -> GitRunner:
        """Create a commit; ``stage_all`` first stages every change, untracked files included."""
        arguments = ["commit"]
        if amend:
            arguments.append("--amend")
        if message_only:
            # Keep whatever is staged out of the amended commit.
            arguments.append("--only")
        arguments.extend(("-F", "-"))
        commit_text = message if not description else f"{message}\n\n{description}"
        if stage_all:
            runner = GitRunner(parent=self)
            self._runners.add(runner)
            self._commit_after_stage[runner] = (repository, commit_text)
            runner.completed.connect(self._handle_commit_stage_all)
            runner.failed_to_start.connect(self._handle_start_error)
            self._operation_queue.enqueue(
                runner,
                GitCommand(("add", "-A", "--", "."), repository, "stage all files for commit"),
            )
            return runner
        return self._enqueue_commit(repository, tuple(arguments), commit_text)

    def _enqueue_commit(
        self,
        repository: Path,
        arguments: tuple[str, ...],
        commit_text: str,
        *,
        continuation: bool = False,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = "commit"
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(arguments, repository, "create commit"),
            f"{commit_text}\n".encode("utf-8", errors="surrogateescape"),
            continuation=continuation,
        )
        return runner

    @Slot(object)
    def _handle_commit_stage_all(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            return
        pending = self._commit_after_stage.pop(runner, None)
        self._release_runner(runner)
        if pending is None or not isinstance(result, GitResult):
            return
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(
                format_git_error(result.error_text, operation=result.command.operation)
            )
            return
        repository, commit_text = pending
        self._enqueue_commit(repository, ("commit", "-F", "-"), commit_text, continuation=True)

    def request_hunk(
        self, repository: Path, diff: UnifiedDiff, hunk_index: int, *, stage: bool
    ) -> GitRunner:
        arguments = ["apply", "--cached"]
        if not stage:
            arguments.append("--reverse")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = diff.path
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(tuple(arguments), repository, "update staged hunk"),
            diff.patch_for_hunk(hunk_index),
        )
        return runner

    def request_lines(
        self, repository: Path, diff: UnifiedDiff, selected_lines: set[int], *, stage: bool
    ) -> GitRunner:
        arguments = ["apply", "--cached"]
        if not stage:
            arguments.append("--reverse")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = diff.path
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(tuple(arguments), repository, "update selected diff lines"),
            diff.patch_for_lines(selected_lines),
        )
        return runner

    def request_discard(self, repository: Path, file: FileStatus) -> GitRunner:
        if file.index_status == "?":
            arguments = ("clean", "-f", "--", file.path)
        elif file.index_status == "A":
            arguments = ("rm", "-f", "--", file.path)
        elif file.is_staged:
            arguments = ("restore", "--source=HEAD", "--staged", "--worktree", "--", file.path)
        else:
            arguments = ("restore", "--worktree", "--", file.path)
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = file.path
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner, GitCommand(arguments, repository, "discard file changes")
        )
        return runner

    def request_discard_files(
        self, repository: Path, files: tuple[FileStatus, ...]
    ) -> tuple[GitRunner, ...]:
        commands: list[tuple[str, ...]] = []
        groups = (
            ((file.path for file in files if file.index_status == "?"), ("clean", "-f")),
            ((file.path for file in files if file.index_status == "A"), ("rm", "-f")),
            (
                (
                    file.path
                    for file in files
                    if file.index_status not in {"?", "A"} and file.is_staged
                ),
                ("restore", "--source=HEAD", "--staged", "--worktree"),
            ),
            (
                (
                    file.path
                    for file in files
                    if file.index_status not in {"?", "A"} and not file.is_staged
                ),
                ("restore", "--worktree"),
            ),
        )
        for paths_iter, prefix in groups:
            paths = tuple(paths_iter)
            if paths:
                commands.append((*prefix, "--", *paths))
        batch = _DiscardBatch(len(commands))
        runners: list[GitRunner] = []
        for arguments in commands:
            runner = GitRunner(parent=self)
            self._runners.add(runner)
            self._discard_batches[runner] = batch
            runner.completed.connect(self._handle_discard_batch)
            runner.failed_to_start.connect(self._handle_discard_batch_start_error)
            self._operation_queue.enqueue(
                runner, GitCommand(arguments, repository, "discard selected changes")
            )
            runners.append(runner)
        return tuple(runners)

    def request_discard_all_changes(self, repository: Path) -> GitRunner:
        return self._request_simple_mutation(
            repository,
            ("reset", "--hard"),
            "discard-all",
            "discard all tracked changes",
        )

    def request_clean_untracked(
        self,
        repository: Path,
        *,
        remove_directories: bool,
        include_ignored: bool,
        ignored_only: bool = False,
    ) -> GitRunner:
        arguments = ["clean", "-f"]
        if remove_directories:
            arguments.append("-d")
        if ignored_only:
            arguments.append("-X")
        elif include_ignored:
            arguments.append("-x")
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = "clean"
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(tuple(arguments), repository, "remove untracked files"),
        )
        return runner

    def request_stash_files(
        self, repository: Path, files: tuple[FileStatus, ...], *,
        message: str = DEFAULT_STASH_MESSAGE,
    ) -> GitRunner:
        message = validate_stash_message(message)
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = "stash"
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner,
            GitCommand(
                (
                    "stash",
                    "push",
                    "-u",
                    "-m",
                    message,
                    "--",
                    *(file.path for file in files),
                ),
                repository,
                "stash selected files",
            ),
        )
        return runner

    def request_stash_contents(self, repository: Path, stash: StashInfo) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_stash_files_request[repository] = request_id
        self._stash_files_requests[runner] = (repository, stash, request_id)
        runner.completed.connect(self._handle_stash_files)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                ("stash", "show", "--name-status", "-z", "--include-untracked", stash.ref),
                repository,
                "read stash files",
            )
        )
        return runner

    def request_stash_diff(self, repository: Path, stash: StashInfo, path: str) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        request_id = next(self._request_ids)
        self._latest_stash_diff_request[(repository, stash.oid, path)] = request_id
        self._stash_diff_requests[runner] = (repository, stash, path, request_id)
        runner.completed.connect(self._handle_stash_diff)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                (
                    "stash",
                    "show",
                    "-p",
                    "--include-untracked",
                    "--no-ext-diff",
                    "--no-color",
                    stash.ref,
                ),
                repository,
                "read stash diff",
            )
        )
        return runner

    def request_restore_commit_file(
        self,
        repository: Path,
        revision: str | None,
        path: str,
    ) -> GitRunner:
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = path
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        runner.run(
            GitCommand(
                ("restore", f"--source={revision or self.EMPTY_TREE}", "--worktree", "--", path),
                repository,
                "restore file from commit",
            )
        )
        return runner

    def ignore_path(self, repository: Path, path: str) -> None:
        if "\n" in path or "\r" in path:
            self.operation_failed.emit("Paths containing newlines cannot be added to .gitignore")
            return
        ignore_file = repository / ".gitignore"
        existing = (
            ignore_file.read_text(encoding="utf-8", errors="surrogateescape")
            if ignore_file.exists()
            else ""
        )
        lines = existing.splitlines()
        if path not in lines:
            prefix = "" if not existing or existing.endswith("\n") else "\n"
            ignore_file.write_text(
                f"{existing}{prefix}{path}\n",
                encoding="utf-8",
                errors="surrogateescape",
            )
        self.mutation_ready.emit(path)

    def cancel_operation(self, operation_id: int) -> None:
        self._operation_queue.cancel(operation_id)

    def shutdown(self) -> None:
        for runner in tuple(self._runners):
            runner.shutdown()
        self._runners.clear()
        self._pending_reads.clear()
        self._stash_rename_workflows.clear()
        self._branch_delete_workflows.clear()

    def _release_runner(self, runner: GitRunner) -> None:
        self._runners.discard(runner)
        self._pending_reads = {
            command: pending for command, pending in self._pending_reads.items()
            if pending is not runner
        }
        runner.deleteLater()

    def _remember_credential_retry(self, runner: GitRunner, token: str | None) -> None:
        """Hold a GitHub token back as a fallback for one remote command.

        Remote commands run without it first so Git's own credential helper stays in
        charge; a stored token that has since expired must not break credentials that
        still work. Only if Git cannot authenticate is the token worth a second try.
        """
        if token:
            self._credential_retry_tokens[runner] = token

    def _authenticated_retry_command(self, command: GitCommand, token: str) -> GitCommand:
        return GitCommand(
            (*github_extraheader_arguments(token), *command.arguments),
            command.working_directory,
            command.operation,
            command.environment,
        )

    @Slot(object)
    def _handle_status(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned a result from an unknown operation")
            return
        request = self._status_requests.pop(runner, None)
        self._release_runner(runner)
        if not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected result")
            return
        if request is None:
            self.operation_failed.emit("Git returned status without a repository")
            return
        repository, request_id = request
        if self._latest_status_request.get(repository) != request_id:
            return
        self._latest_status_request.pop(repository, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read repository status")
            return
        try:
            status = parse_status_porcelain_v2(result.stdout)
        except (ValueError, RuntimeError) as error:
            self.operation_failed.emit(str(error))
            return
        self.status_ready.emit(RepositoryStatusSnapshot(repository, status))

    @Slot(object)
    def _handle_repository_operation(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an operation state from an unknown request")
            return
        request = self._operation_state_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected operation state")
            return
        repository, request_id = request
        if self._latest_operation_state_request.get(repository) != request_id:
            return
        self._latest_operation_state_request.pop(repository, None)
        if result.cancelled:
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read repository operation")
            return
        git_dir = Path(result.stdout.decode("utf-8", errors="surrogateescape").strip())
        operation = detect_repository_operation(git_dir)
        self.repository_operation_ready.emit(RepositoryOperationSnapshot(repository, operation))

    @Slot(object)
    def _handle_repository_operation_action(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an unknown operation action")
            return
        request = self._operation_action_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected operation action")
            return
        repository, kind, action = request
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(
                format_git_error(result.error_text, operation=f"{action} {kind}")
            )
            return
        operation = detect_repository_operation(resolve_git_dir(repository))
        if kind == "rebase" and (operation is None or action == "abort"):
            _remove_interactive_rebase_state(repository)
        if operation is None and repository in self._pending_cherry_pick_autostash:
            workflow = _CherryPickWorkflow(repository, (), "restore-stash", stashed=True)
            self._run_cherry_pick_workflow(
                workflow,
                ("stash", "pop", "--index"),
                "restore automatic stash",
            )
            return
        if kind == "rebase" and operation is None:
            self.mutation_ready.emit("rebase")
            return
        self.mutation_ready.emit("repository-operation:changed")

    @Slot(str)
    def _handle_start_error(self, message: str) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            return
        self._release_runner(runner)
        self._status_requests.pop(runner, None)
        self._operation_state_requests.pop(runner, None)
        self._diff_requests.pop(runner, None)
        self._mutation_requests.pop(runner, None)
        self._credential_retry_tokens.pop(runner, None)
        publish = self._publish_repository_workflows.pop(runner, None)
        reset_to_upstream = self._reset_to_upstream_workflows.pop(runner, None)
        remote_rename = self._remote_rename_workflows.pop(runner, None)
        stash_rename = self._stash_rename_workflows.pop(runner, None)
        self._operation_action_requests.pop(runner, None)
        self._history_requests.pop(runner, None)
        self._review_commit_requests.pop(runner, None)
        self._incoming_commit_requests.pop(runner, None)
        self._branch_requests.pop(runner, None)
        self._tag_requests.pop(runner, None)
        checkout = self._checkout_workflows.pop(runner, None)
        self._commit_files_requests.pop(runner, None)
        self._commit_diff_requests.pop(runner, None)
        self._comparison_requests.pop(runner, None)
        self._comparison_diff_requests.pop(runner, None)
        self._cherry_pick_preview_requests.pop(runner, None)
        self._cherry_pick_workflows.pop(runner, None)
        self._revert_preview_requests.pop(runner, None)
        self._revert_workflows.pop(runner, None)
        self._rebase_preview_workflows.pop(runner, None)
        self._rebase_requests.pop(runner, None)
        self._merge_preview_workflows.pop(runner, None)
        self._reflog_requests.pop(runner, None)
        self._conflict_versions_workflows.pop(runner, None)
        self._commit_after_stage.pop(runner, None)
        if stash_rename is not None:
            self._stash_rename_failed(stash_rename, f"Could not rename stash: {message}")
            return
        if checkout is not None:
            self.operation_failed.emit(f"Could not {checkout.step} during checkout: {message}")
            return
        if remote_rename is not None:
            prefix = "Could not rename remote branch"
            if remote_rename.step in {"tracking", "configure"}:
                prefix = "Remote branch renamed, but local upstream update failed"
            self.operation_failed.emit(f"{prefix}: {message}")
            return
        if publish is not None:
            self.operation_failed.emit(f"Could not publish to GitHub: {message}")
            return
        if reset_to_upstream is not None:
            self.operation_failed.emit(
                f"Could not {reset_to_upstream.step} while resetting to upstream: {message}"
            )
            return
        self.operation_failed.emit(message)

    @Slot(object)
    def _handle_publish_repository_workflow(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an unknown publish result")
            return
        workflow = self._publish_repository_workflows.pop(runner, None)
        self._release_runner(runner)
        if workflow is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected publish result")
            return
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(
                format_git_error(result.error_text, operation="publish to GitHub")
            )
            return
        if workflow.step == "remote":
            workflow.step = "push"
            self._run_publish_repository_workflow(
                workflow,
                ("push", "--progress", "--set-upstream", "origin", workflow.branch),
                "publish current branch",
            )
            return
        self.mutation_ready.emit("github:published")

    @Slot(object)
    def _handle_reset_to_upstream_workflow(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an unknown reset-to-upstream result")
            return
        workflow = self._reset_to_upstream_workflows.pop(runner, None)
        retry_token = self._credential_retry_tokens.pop(runner, None)
        self._release_runner(runner)
        if workflow is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected reset-to-upstream result")
            return
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            if retry_token is not None and is_credential_failure(result.error_text):
                self._run_reset_to_upstream_workflow(
                    workflow,
                    self._authenticated_retry_command(result.command, retry_token).arguments,
                    result.command.operation,
                )
                return
            self.operation_failed.emit(
                format_git_error(result.error_text, operation=result.command.operation)
            )
            return
        if workflow.step == "fetch":
            workflow.step = "reset"
            arguments = ["reset", "--hard"]
            if workflow.recurse_submodules:
                arguments.append("--recurse-submodules")
            arguments.append("@{upstream}")
            self._run_reset_to_upstream_workflow(
                workflow, tuple(arguments), "reset current branch to upstream"
            )
            return
        self.mutation_ready.emit("reset-to-upstream")

    @Slot(object)
    def _handle_history(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned history from an unknown operation")
            return
        request = self._history_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected history result")
            return
        repository, offset, limit, request_id = request
        if self._latest_history_request.get(repository) != request_id:
            return
        self._latest_history_request.pop(repository, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read commit history")
            return
        try:
            commits = parse_commit_log(result.stdout)
        except (ValueError, RuntimeError) as error:
            self.operation_failed.emit(str(error))
            return
        page = CommitPage(repository, commits[:limit], offset, len(commits) > limit)
        self.history_ready.emit(page)

    @Slot(object)
    def _handle_review_commits(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned review history from an unknown operation")
            return
        request = self._review_commit_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected review history result")
            return
        repository, branch, target_branch, request_id = request
        key = (repository, branch, target_branch)
        if self._latest_review_commit_request.get(key) != request_id:
            return
        self._latest_review_commit_request.pop(key, None)
        if result.cancelled:
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read review commit history")
            return
        try:
            commits = parse_commit_log(result.stdout)
        except (ValueError, RuntimeError) as error:
            self.operation_failed.emit(str(error))
            return
        self.review_commits_ready.emit(
            ReviewCommitSnapshot(repository, branch, target_branch, commits)
        )

    @Slot(object)
    def _handle_incoming_commits(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned incoming commits from an unknown operation")
            return
        request = self._incoming_commit_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected incoming commit result")
            return
        repository, branch_ref, upstream_ref, limit, request_id = request
        key = (repository, branch_ref)
        if self._latest_incoming_commit_request.get(key) != request_id:
            return
        self._latest_incoming_commit_request.pop(key, None)
        if result.cancelled:
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read incoming commits")
            return
        try:
            commits = parse_commit_log(result.stdout)
        except (ValueError, RuntimeError) as error:
            self.operation_failed.emit(str(error))
            return
        self.incoming_commits_ready.emit(
            IncomingCommitsSnapshot(
                repository,
                branch_ref,
                upstream_ref,
                commits[:limit],
                len(commits) > limit,
            )
        )

    @Slot(object)
    def _handle_ref_comparison(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned comparison from an unknown operation")
            return
        request = self._comparison_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected comparison result")
            return
        repository, base_ref, compare_ref, request_id = request
        key = (repository, base_ref, compare_ref)
        if self._latest_comparison_request.get(key) != request_id:
            return
        self._latest_comparison_request.pop(key, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not compare refs")
            return
        try:
            files = parse_commit_files(result.stdout)
        except (ValueError, RuntimeError) as error:
            self.operation_failed.emit(str(error))
            return
        self.comparison_ready.emit(RefComparisonSnapshot(repository, base_ref, compare_ref, files))

    @Slot(object)
    def _handle_ref_comparison_diff(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned comparison diff from an unknown operation")
            return
        request = self._comparison_diff_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected comparison diff")
            return
        repository, base_ref, compare_ref, path, request_id = request
        key = (repository, base_ref, compare_ref, path)
        if self._latest_comparison_diff_request.get(key) != request_id:
            return
        self._latest_comparison_diff_request.pop(key, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read comparison diff")
            return
        diff = parse_unified_diff(result.stdout, path, staged=False)
        self.comparison_diff_ready.emit(
            RefComparisonDiffSnapshot(repository, base_ref, compare_ref, diff)
        )

    @Slot(object)
    def _handle_branches(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned branches from an unknown operation")
            return
        request = self._branch_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected branch result")
            return
        repository, request_id = request
        if self._latest_branch_request.get(repository) != request_id:
            return
        self._latest_branch_request.pop(repository, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read branches")
            return
        try:
            snapshot = parse_branches(repository, result.stdout)
        except (ValueError, RuntimeError) as error:
            self.operation_failed.emit(str(error))
            return
        self.branches_ready.emit(snapshot)

    @Slot(object)
    def _handle_branch_point(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned a branch point from an unknown operation")
            return
        request = self._branch_point_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected branch point result")
            return
        repository, branch_ref, base_ref, request_id = request
        if self._latest_branch_point_request.get(repository) != request_id:
            return
        self._latest_branch_point_request.pop(repository, None)
        if result.cancelled:
            return
        if not result.succeeded:
            return
        commit_oid = result.stdout.decode("ascii", errors="replace").strip()
        if commit_oid:
            self.branch_point_ready.emit(
                BranchPointSnapshot(repository, branch_ref, base_ref, commit_oid)
            )

    @Slot(object)
    def _handle_tags(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned tags from an unknown operation")
            return
        request = self._tag_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected tag result")
            return
        repository, request_id = request
        if self._latest_tag_request.get(repository) != request_id:
            return
        self._latest_tag_request.pop(repository, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read tags")
            return
        try:
            snapshot: TagsSnapshot = parse_tags(repository, result.stdout)
        except (ValueError, RuntimeError) as error:
            self.operation_failed.emit(str(error))
            return
        self.tags_ready.emit(snapshot)

    @Slot(object)
    def _handle_stashes(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned stashes from an unknown operation")
            return
        request = self._stash_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected stash result")
            return
        repository, request_id = request
        if self._latest_stash_request.get(repository) != request_id:
            return
        self._latest_stash_request.pop(repository, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read stashes")
            return
        try:
            snapshot: StashesSnapshot = parse_stashes(repository, result.stdout)
        except (ValueError, RuntimeError) as error:
            self.operation_failed.emit(str(error))
            return
        self.stashes_ready.emit(snapshot)

    @Slot(object)
    def _handle_checkout_workflow(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an unknown checkout workflow result")
            return
        workflow = self._checkout_workflows.pop(runner, None)
        self._release_runner(runner)
        if workflow is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected checkout workflow result")
            return
        if result.cancelled:
            if workflow.stashed:
                self.operation_failed.emit(
                    "Checkout was cancelled. The automatic stash was kept so no local "
                    "changes are lost."
                )
            else:
                self.operation_cancelled.emit()
            return
        if workflow.step == "stash":
            if not result.succeeded:
                self.operation_failed.emit(
                    format_git_error(result.error_text, operation="stash local changes")
                )
                return
            workflow.stashed = b"No local changes to save" not in result.stdout
            workflow.step = "verify-stash"
            self._run_checkout_workflow(
                workflow,
                ("status", "--porcelain=v2", "-z"),
                "verify automatic stash",
            )
            return
        if workflow.step == "verify-stash":
            if not result.succeeded:
                self.operation_failed.emit(
                    format_git_error(result.error_text, operation="verify automatic stash")
                )
                return
            if result.stdout:
                stash_note = (
                    " The automatic stash was kept so no local changes are lost."
                    if workflow.stashed
                    else ""
                )
                self.operation_failed.emit(
                    "Checkout was not started because the working tree still contains "
                    "changes after stashing. This can happen when .gitattributes or Git "
                    "line-ending settings rewrite a file. Fix the repository attributes, "
                    f"then refresh and try again.{stash_note}"
                )
                return
            workflow.step = "checkout"
            arguments = (
                ("switch", "--track", workflow.branch.name)
                if workflow.branch.remote
                else ("switch", workflow.branch.name)
            )
            self._run_checkout_workflow(workflow, arguments, "checkout branch")
            return
        if workflow.step == "checkout":
            if not result.succeeded:
                workflow.pending_error = format_git_error(
                    result.error_text, operation="checkout branch"
                )
            if workflow.stashed:
                workflow.step = "restore"
                self._run_checkout_workflow(workflow, ("stash", "pop"), "restore automatic stash")
                return
            if workflow.pending_error is not None:
                self.operation_failed.emit(workflow.pending_error)
            else:
                self.mutation_ready.emit(f"branch:{workflow.branch.name}")
            return
        if not result.succeeded:
            restore_error = format_git_error(result.error_text, operation="restore automatic stash")
            prefix = f"{workflow.pending_error}\n\n" if workflow.pending_error is not None else ""
            self.operation_failed.emit(
                f"{prefix}The automatic stash was kept because it could not be restored:\n"
                f"{restore_error}"
            )
        elif workflow.pending_error is not None:
            self.operation_failed.emit(workflow.pending_error)
        else:
            self.mutation_ready.emit(f"branch:{workflow.branch.name}")

    @Slot(object)
    def _handle_cherry_pick_workflow(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an unknown cherry-pick result")
            return
        workflow = self._cherry_pick_workflows.pop(runner, None)
        self._release_runner(runner)
        if workflow is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected cherry-pick result")
            return
        if result.cancelled:
            if workflow.stashed:
                self.operation_failed.emit(
                    "Cherry-pick was cancelled. The automatic stash was kept so no "
                    "local changes are lost."
                )
            else:
                self.operation_cancelled.emit()
            return
        if workflow.step == "stash":
            if not result.succeeded:
                self.operation_failed.emit(
                    format_git_error(result.error_text, operation="stash local changes")
                )
                return
            workflow.stashed = b"No local changes to save" not in result.stdout
            workflow.step = "cherry-pick"
            self._run_cherry_pick_workflow(
                workflow,
                ("cherry-pick", "--", *(commit.oid for commit in workflow.commits)),
                "cherry-pick commits",
            )
            return
        if workflow.step == "cherry-pick":
            if not result.succeeded:
                if workflow.stashed:
                    self._pending_cherry_pick_autostash.add(workflow.repository)
                self.operation_failed.emit(
                    format_git_error(result.error_text, operation="cherry-pick commits")
                )
                self.mutation_ready.emit("repository-operation:changed")
                return
            if workflow.stashed:
                workflow.step = "restore-stash"
                self._run_cherry_pick_workflow(
                    workflow,
                    ("stash", "pop", "--index"),
                    "restore automatic stash",
                )
                return
            self.mutation_ready.emit("cherry-pick")
            return
        if not result.succeeded:
            self.operation_failed.emit(
                "Cherry-pick completed, but the automatic stash could not be restored. "
                "It was kept in the stash list.\n\n"
                + format_git_error(result.error_text, operation="restore automatic stash")
            )
        else:
            self._pending_cherry_pick_autostash.discard(workflow.repository)
        self.mutation_ready.emit("cherry-pick")

    @Slot(object)
    def _handle_cherry_pick_preview(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an unknown cherry-pick preview")
            return
        request = self._cherry_pick_preview_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected cherry-pick preview")
            return
        repository, commits, request_id = request
        if self._latest_cherry_pick_preview_request.get(repository) != request_id:
            return
        self._latest_cherry_pick_preview_request.pop(repository, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not preview cherry-pick")
            return
        files = tuple(
            sorted(
                {
                    part.decode("utf-8", errors="surrogateescape")
                    for part in result.stdout.split(b"\0")
                    if part
                }
            )
        )
        self.cherry_pick_preview_ready.emit(CherryPickPreviewSnapshot(repository, commits, files))

    @Slot(object)
    def _handle_revert_workflow(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an unknown revert result")
            return
        workflow = self._revert_workflows.pop(runner, None)
        self._release_runner(runner)
        if workflow is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected revert result")
            return
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(
                format_git_error(result.error_text, operation="revert commits")
            )
            self.mutation_ready.emit("repository-operation:changed")
            return
        self.mutation_ready.emit("revert")

    @Slot(object)
    def _handle_revert_preview(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an unknown revert preview")
            return
        request = self._revert_preview_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected revert preview")
            return
        repository, commits, request_id = request
        if self._latest_revert_preview_request.get(repository) != request_id:
            return
        self._latest_revert_preview_request.pop(repository, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not preview revert")
            return
        diff = parse_unified_diff(result.stdout, "", staged=True)
        self.revert_preview_ready.emit(
            RevertPreviewSnapshot(
                repository,
                commits,
                tuple(sorted(diff_paths(diff))),
                diff,
            )
        )

    @Slot(object)
    def _handle_rebase_range(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned commits from an unknown operation")
            return
        request = self._rebase_range_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected commit list")
            return
        repository, start = request
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read commits to rebase")
            return
        try:
            commits = parse_commit_log(result.stdout)
        except (ValueError, RuntimeError) as error:
            self.operation_failed.emit(str(error))
            return
        if all(commit.oid != start.oid for commit in commits):
            self.operation_failed.emit("The selected commit is not part of the current branch.")
            return
        self.rebase_range_ready.emit(RebaseRangeSnapshot(repository, start, commits))

    @Slot(object)
    def _handle_rebase(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an unknown rebase result")
            return
        request = self._rebase_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected rebase result")
            return
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(
                format_git_error(result.error_text, operation="rebase branch")
            )
            self.mutation_ready.emit("repository-operation:changed")
            return
        _remove_interactive_rebase_state(request[0])
        self.mutation_ready.emit("rebase")

    @Slot(object)
    def _handle_rebase_preview(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an unknown rebase preview")
            return
        workflow = self._rebase_preview_workflows.pop(runner, None)
        self._release_runner(runner)
        if workflow is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected rebase preview")
            return
        if self._latest_rebase_preview_request.get(workflow.repository) != workflow.request_id:
            return
        if result.cancelled:
            self._latest_rebase_preview_request.pop(workflow.repository, None)
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self._latest_rebase_preview_request.pop(workflow.repository, None)
            self.operation_failed.emit(result.error_text or "Could not prepare rebase preview")
            return
        if workflow.step == "head":
            workflow.head_oid = result.stdout.decode("ascii", errors="replace").strip()
            workflow.step = "base"
            self._run_rebase_preview(
                workflow,
                ("merge-base", "HEAD", workflow.target.full_name),
                "find rebase base",
            )
            return
        if workflow.step == "base":
            workflow.base_oid = result.stdout.decode("ascii", errors="replace").strip()
            workflow.step = "commits"
            self._run_rebase_preview(
                workflow,
                (
                    "log",
                    "--reverse",
                    "--date=iso-strict",
                    COMMIT_LOG_FORMAT,
                    f"{workflow.target.full_name}..HEAD",
                ),
                "read commits to rebase",
            )
            return
        if workflow.step == "commits":
            try:
                workflow.commits = parse_commit_log(result.stdout)
            except (ValueError, RuntimeError) as error:
                self._latest_rebase_preview_request.pop(workflow.repository, None)
                self.operation_failed.emit(str(error))
                return
            workflow.step = "files"
            self._run_rebase_preview(
                workflow,
                (
                    "diff",
                    "--name-only",
                    "-z",
                    f"{workflow.target.full_name}...HEAD",
                ),
                "read files to rebase",
            )
            return
        self._latest_rebase_preview_request.pop(workflow.repository, None)
        files = tuple(
            sorted(
                part.decode("utf-8", errors="surrogateescape")
                for part in result.stdout.split(b"\0")
                if part
            )
        )
        self.rebase_preview_ready.emit(
            RebasePreviewSnapshot(
                workflow.repository,
                workflow.target,
                workflow.base_oid,
                workflow.commits,
                files,
                workflow.head_oid,
            )
        )

    @Slot(object)
    def _handle_merge_preview(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an unknown merge preview")
            return
        workflow = self._merge_preview_workflows.pop(runner, None)
        self._release_runner(runner)
        if workflow is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected merge preview")
            return
        if self._latest_merge_preview_request.get(workflow.repository) != workflow.request_id:
            return
        if result.cancelled or not result.succeeded:
            self._latest_merge_preview_request.pop(workflow.repository, None)
            if result.cancelled:
                self.operation_cancelled.emit()
            else:
                self.operation_failed.emit(result.error_text or "Could not prepare merge preview")
            return
        if workflow.step == "base":
            workflow.base_oid = result.stdout.decode("ascii", errors="replace").strip()
            workflow.step = "commits"
            self._run_merge_preview(
                workflow,
                (
                    "log",
                    "--reverse",
                    "--date=iso-strict",
                    COMMIT_LOG_FORMAT,
                    f"HEAD..{workflow.target.full_name}",
                ),
                "read incoming merge commits",
            )
            return
        if workflow.step == "commits":
            workflow.commits = parse_commit_log(result.stdout)
            workflow.step = "files"
            self._run_merge_preview(
                workflow,
                ("diff", "--name-only", "-z", f"HEAD...{workflow.target.full_name}"),
                "read incoming merge files",
            )
            return
        self._latest_merge_preview_request.pop(workflow.repository, None)
        files = tuple(
            sorted(
                part.decode("utf-8", errors="surrogateescape")
                for part in result.stdout.split(b"\0")
                if part
            )
        )
        self.merge_preview_ready.emit(
            MergePreviewSnapshot(
                workflow.repository,
                workflow.target,
                workflow.base_oid,
                workflow.commits,
                files,
            )
        )

    @Slot(object)
    def _handle_reflog(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            return
        repository = self._reflog_requests.pop(runner, None)
        self._release_runner(runner)
        if repository is None or not isinstance(result, GitResult):
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read reflog")
            return
        entries = tuple(
            line for line in result.stdout.decode("utf-8", errors="replace").splitlines() if line
        )
        self.reflog_ready.emit(ReflogSnapshot(repository, entries))

    @Slot(object)
    def _handle_conflict_version(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            return
        workflow = self._conflict_versions_workflows.pop(runner, None)
        self._release_runner(runner)
        if workflow is None or not isinstance(result, GitResult):
            return
        key = (workflow.repository, workflow.file.path)
        if self._latest_conflict_versions_request.get(key) != workflow.request_id:
            return
        if result.cancelled:
            self._latest_conflict_versions_request.pop(key, None)
            return
        contents = workflow.contents if workflow.contents is not None else []
        if workflow.stage == 0:
            if result.succeeded:
                fields = result.stdout.decode("utf-8", errors="surrogateescape").split("\0")
                workflow.attributes = tuple(
                    (fields[index + 1], fields[index + 2]) for index in range(0, len(fields) - 2, 3)
                )
            workflow.stage = 1
            self._run_conflict_version(workflow)
            return
        if result.succeeded:
            contents.append(result.stdout)
        else:
            error = result.error_text.casefold()
            if "does not exist" in error or "not at stage" in error:
                contents.append(b"")
            else:
                self._latest_conflict_versions_request.pop(key, None)
                self.operation_failed.emit(result.error_text or "Could not read conflict version")
                return
        if workflow.stage < 3:
            workflow.stage += 1
            workflow.contents = contents
            self._run_conflict_version(workflow)
            return
        self._latest_conflict_versions_request.pop(key, None)
        base, current, incoming = contents
        self.conflict_versions_ready.emit(
            ConflictVersionsSnapshot(
                workflow.repository,
                workflow.file.path,
                base,
                current,
                incoming,
                workflow.attributes,
            )
        )

    @Slot(object)
    def _handle_commit_files(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned commit files from an unknown operation")
            return
        request = self._commit_files_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected commit file result")
            return
        repository, commit_oid, request_id = request
        if self._latest_commit_files_request.get(repository) != request_id:
            return
        self._latest_commit_files_request.pop(repository, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read commit files")
            return
        try:
            files = parse_commit_files(result.stdout)
        except (ValueError, RuntimeError) as error:
            self.operation_failed.emit(str(error))
            return
        self.commit_files_ready.emit(CommitFilesSnapshot(repository, commit_oid, files))

    @Slot(object)
    def _handle_stash_files(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned stash files from an unknown operation")
            return
        request = self._stash_files_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected stash file result")
            return
        repository, stash, request_id = request
        if self._latest_stash_files_request.get(repository) != request_id:
            return
        self._latest_stash_files_request.pop(repository, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read stash files")
            return
        try:
            files = parse_commit_files(result.stdout)
        except (ValueError, RuntimeError) as error:
            self.operation_failed.emit(str(error))
            return
        self.stash_files_ready.emit(StashFilesSnapshot(repository, stash, files))

    @Slot(object)
    def _handle_stash_diff(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned a stash diff from an unknown operation")
            return
        request = self._stash_diff_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected stash diff result")
            return
        repository, stash, path, request_id = request
        key = (repository, stash.oid, path)
        if self._latest_stash_diff_request.get(key) != request_id:
            return
        self._latest_stash_diff_request.pop(key, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read stash diff")
            return
        try:
            diff = parse_path_diff(result.stdout, path, staged=False)
        except (ValueError, RuntimeError) as error:
            self.operation_failed.emit(str(error))
            return
        self.stash_diff_ready.emit(StashDiffSnapshot(repository, stash, diff))

    @Slot(object)
    def _handle_amend_preview(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an amend preview from an unknown operation")
            return
        request = self._amend_preview_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected amend preview result")
            return
        repository, commit_oid, request_id = request
        if self._latest_amend_preview_request.get(repository) != request_id:
            return
        self._latest_amend_preview_request.pop(repository, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read amend preview")
            return
        try:
            subject, parent_oid, description, diff = parse_amend_preview(result.stdout)
        except (ValueError, RuntimeError) as error:
            self.operation_failed.emit(str(error))
            return
        self.amend_preview_ready.emit(
            AmendPreview(repository, commit_oid, parent_oid, subject, description, diff)
        )

    @Slot(object)
    def _handle_amend_diff(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned an amend diff from an unknown operation")
            return
        request = self._amend_diff_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected amend diff result")
            return
        repository, commit_oid, path, request_id = request
        key = (repository, path)
        if self._latest_amend_diff_request.get(key) != request_id:
            return
        self._latest_amend_diff_request.pop(key, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read amend diff")
            return
        diff = parse_unified_diff(result.stdout, path or "HEAD", staged=True)
        self.amend_diff_ready.emit(
            AmendDiffSnapshot(repository, commit_oid, path, diff, diff_paths(diff))
        )

    @Slot(object)
    def _handle_commit_diff(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned a commit diff from an unknown operation")
            return
        request = self._commit_diff_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected commit diff result")
            return
        repository, commit_oid, path, request_id = request
        key = (repository, commit_oid, path)
        if self._latest_commit_diff_request.get(key) != request_id:
            return
        self._latest_commit_diff_request.pop(key, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            self.operation_failed.emit(result.error_text or "Could not read commit diff")
            return
        diff = parse_unified_diff(result.stdout, path, staged=False)
        self.commit_diff_ready.emit(CommitDiffSnapshot(repository, commit_oid, diff))

    @Slot(object)
    def _handle_diff(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned a diff from an unknown operation")
            return
        request = self._diff_requests.pop(runner, None)
        self._release_runner(runner)
        if request is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected diff result")
            return
        repository, path, staged, accepts_difference, request_id = request
        key = (repository, path, staged)
        if self._latest_diff_request.get(key) != request_id:
            return
        self._latest_diff_request.pop(key, None)
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded and not (accepts_difference and result.exit_code == 1):
            self.operation_failed.emit(result.error_text or "Could not read file diff")
            return
        diff = parse_unified_diff(result.stdout, path, staged=staged)
        self.diff_ready.emit(DiffSnapshot(repository, diff))

    @Slot(object)
    def _handle_mutation(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            self.operation_failed.emit("Git returned a result from an unknown mutation")
            return
        path = self._mutation_requests.pop(runner, None)
        retry_token = self._credential_retry_tokens.pop(runner, None)
        self._release_runner(runner)
        if path is None or not isinstance(result, GitResult):
            self.operation_failed.emit("Git returned an unexpected mutation result")
            return
        if result.cancelled:
            self.operation_cancelled.emit()
            return
        if not result.succeeded:
            if retry_token is not None and is_credential_failure(result.error_text):
                self._retry_mutation_with_token(result.command, path, retry_token)
                return
            self.operation_failed.emit(
                format_git_error(result.error_text, operation=result.command.operation)
            )
            return
        self.mutation_ready.emit(path)

    def _retry_mutation_with_token(
        self, command: GitCommand, path: str, token: str
    ) -> GitRunner:
        """Run a remote command again with the stored GitHub token.

        No retry token is registered for this runner, so a second failure is reported
        instead of looping.
        """
        runner = GitRunner(parent=self)
        self._runners.add(runner)
        self._mutation_requests[runner] = path
        runner.completed.connect(self._handle_mutation)
        runner.failed_to_start.connect(self._handle_start_error)
        self._operation_queue.enqueue(
            runner, self._authenticated_retry_command(command, token), continuation=True
        )
        return runner

    @Slot(object)
    def _handle_discard_batch(self, result: object) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            return
        batch = self._discard_batches.pop(runner, None)
        self._release_runner(runner)
        if batch is None or not isinstance(result, GitResult):
            return
        if result.cancelled:
            batch.failed = True
            self.operation_cancelled.emit()
        elif not result.succeeded:
            batch.failed = True
            self.operation_failed.emit(
                format_git_error(result.error_text, operation=result.command.operation)
            )
        self._finish_discard_batch(batch)

    @Slot(str)
    def _handle_discard_batch_start_error(self, message: str) -> None:
        runner = self.sender()
        if not isinstance(runner, GitRunner):
            return
        batch = self._discard_batches.pop(runner, None)
        self._release_runner(runner)
        if batch is None:
            return
        batch.failed = True
        self.operation_failed.emit(message)
        self._finish_discard_batch(batch)

    def _finish_discard_batch(self, batch: _DiscardBatch) -> None:
        batch.remaining -= 1
        if batch.remaining == 0 and not batch.failed:
            self.mutation_ready.emit("discard")


def detect_repository_operation(git_dir: Path) -> RepositoryOperation | None:
    for directory_name in ("rebase-merge", "rebase-apply"):
        directory = git_dir / directory_name
        if directory.is_dir():
            remaining = _read_operation_todo(directory / "git-rebase-todo")
            current = _read_first_line(directory / "message")
            return RepositoryOperation(
                "rebase",
                _read_operation_number(directory / "msgnum", directory / "next"),
                _read_operation_number(directory / "end", directory / "last"),
                current,
                remaining,
            )
    if (git_dir / "CHERRY_PICK_HEAD").is_file():
        remaining = _read_operation_todo(git_dir / "sequencer" / "todo")
        total = len(remaining) or None
        return RepositoryOperation(
            "cherry-pick",
            1 if total else None,
            total,
            remaining[0] if remaining else None,
            remaining[1:] if remaining else (),
        )
    if (git_dir / "REVERT_HEAD").is_file():
        return RepositoryOperation("revert")
    if (git_dir / "MERGE_HEAD").is_file():
        return RepositoryOperation("merge")
    return None


def resolve_git_dir(repository: Path) -> Path:
    dot_git = repository / ".git"
    if dot_git.is_dir():
        return dot_git
    try:
        marker = dot_git.read_text(encoding="utf-8", errors="surrogateescape").strip()
    except OSError:
        return dot_git
    prefix = "gitdir:"
    if not marker.casefold().startswith(prefix):
        return dot_git
    path = Path(marker[len(prefix) :].strip())
    return path if path.is_absolute() else (repository / path).resolve()


def _read_operation_number(*paths: Path) -> int | None:
    for path in paths:
        try:
            return int(path.read_text(encoding="ascii").strip())
        except (OSError, ValueError):
            continue
    return None


def _read_first_line(path: Path) -> str | None:
    try:
        return next(
            (
                line.strip()
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ),
            None,
        )
    except OSError:
        return None


def _read_operation_todo(path: Path) -> tuple[str, ...]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ()
    subjects: list[str] = []
    for line in lines:
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        parts = value.split(maxsplit=2)
        subjects.append(parts[2] if len(parts) == 3 else value)
    return tuple(subjects)


def _write_interactive_todo(
    repository: Path, items: tuple[RebaseTodoItem, ...]
) -> tuple[tuple[str, str], ...]:
    """Validate ``items``, store them as the rebase todo and return the editor environment."""

    actions = {"pick", "reword", "edit", "squash", "fixup", "drop"}
    if any(item.action not in actions for item in items):
        raise ValueError("Unsupported interactive rebase action")
    first_kept = next((item for item in items if item.action != "drop"), None)
    if first_kept is not None and first_kept.action in {"squash", "fixup"}:
        raise ValueError("The first retained commit cannot be squashed or fixed up")
    if len({item.oid for item in items}) != len(items):
        raise ValueError("Every commit must appear exactly once")

    state = resolve_git_dir(repository) / "mygitclient-rebase-state"
    if state.exists():
        shutil.rmtree(state)
    state.mkdir(parents=True)
    helper = Path(__file__).with_name("rebase_editor.py")
    python = str(Path(sys.executable))
    todo: list[str] = []
    reword_index = 0
    for item in items:
        todo.append(f"{item.action} {item.oid} {item.subject}")
        if item.action == "reword":
            (state / f"message-{reword_index}.txt").write_text(
                item.subject.rstrip() + "\n", encoding="utf-8"
            )
            todo.append(f'exec "{python}" "{helper}" amend {reword_index}')
            reword_index += 1
    (state / "todo").write_text("\n".join(todo) + "\n", encoding="utf-8")
    return _interactive_rebase_environment(state, python, helper)


def _interactive_rebase_environment(
    state: Path, python: str, helper: Path
) -> tuple[tuple[str, str], ...]:
    return (
        ("MYGITCLIENT_REBASE_STATE", str(state)),
        ("GIT_SEQUENCE_EDITOR", f'"{python}" "{helper}" sequence'),
        ("GIT_EDITOR", "true"),
    )


def _remove_interactive_rebase_state(repository: Path) -> None:
    state = resolve_git_dir(repository) / "mygitclient-rebase-state"
    if state.is_dir():
        shutil.rmtree(state, ignore_errors=True)
