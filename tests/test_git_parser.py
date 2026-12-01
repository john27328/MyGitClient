from __future__ import annotations

import subprocess
from pathlib import Path

from mygitclient.git.parsers import (
    diff_paths,
    parse_branches,
    parse_commit_files,
    parse_commit_log,
    parse_stashes,
    parse_status_porcelain_v2,
    parse_tags,
    parse_unified_diff,
)


def test_parse_tags_distinguishes_annotated_and_lightweight_tags() -> None:
    snapshot = parse_tags(
        Path("repository"),
        b"v1.0\x00tag-object\x00tag\x00commit-one\x00Release 1.0\x1e\n"
        b"snapshot\x00commit-two\x00commit\x00\x00Snapshot\x1e\n",
    )

    assert [(tag.name, tag.annotated, tag.commit_oid) for tag in snapshot.tags] == [
        ("v1.0", True, "commit-one"),
        ("snapshot", False, "commit-two"),
    ]
    assert snapshot.tags[0].subject == "Release 1.0"


def test_parse_stashes_preserves_ref_oid_and_subject() -> None:
    snapshot = parse_stashes(
        Path("repository"),
        b"stash@{0}\x001234\x00On main: unfinished work\x1e\n",
    )

    assert len(snapshot.stashes) == 1
    assert snapshot.stashes[0].ref == "stash@{0}"
    assert snapshot.stashes[0].oid == "1234"
    assert snapshot.stashes[0].subject == "On main: unfinished work"


def test_parse_branches_includes_tracking_and_remote_refs() -> None:
    snapshot = parse_branches(
        Path("repository"),
        b"refs/heads/main\x00main\x001234\x00origin/main\x00[ahead 2, behind 1]"
        b"\x00*\x1e\nrefs/remotes/origin/topic\x00origin/topic\x005678\x00\x00\x00 \x1e\n",
    )

    assert len(snapshot.branches) == 2
    main, remote = snapshot.branches
    assert main.current
    assert main.upstream == "origin/main"
    assert (main.ahead, main.behind) == (2, 1)
    assert remote.remote
    assert remote.name == "origin/topic"


def test_parse_branches_marks_missing_upstream() -> None:
    snapshot = parse_branches(
        Path("repository"),
        b"refs/heads/old-feature\x00old-feature\x001234\x00origin/old-feature\x00[gone]"
        b"\x00 \x1e\n",
    )

    assert snapshot.branches[0].upstream == "origin/old-feature"
    assert snapshot.branches[0].upstream_gone


def test_parse_commit_files_supports_renames_and_regular_changes() -> None:
    files = parse_commit_files(
        b"M\x00changed.txt\x00R100\x00old name.txt\x00new name.txt\x00D\x00deleted.txt\x00"
    )

    assert [(file.status, file.path, file.original_path) for file in files] == [
        ("M", "changed.txt", None),
        ("R100", "new name.txt", "old name.txt"),
        ("D", "deleted.txt", None),
    ]


def test_parse_commit_log_preserves_commit_metadata() -> None:
    output = (
        b"\x1e0123456789\x00parent-one parent-two\x00Ada Lovelace\x00ada@example.com\x00"
        b"2026-07-16T12:30:00+03:00\x00Merge feature\n"
        b"\x1eabcdef0123\x00\x00Linus\x00linus@example.com\x00"
        b"2026-07-15T09:00:00+03:00\x00Initial commit"
    )

    commits = parse_commit_log(output)

    assert len(commits) == 2
    assert commits[0].oid == "0123456789"
    assert commits[0].parent_oids == ("parent-one", "parent-two")
    assert commits[0].subject == "Merge feature"
    assert commits[1].parent_oids == ()


def test_parse_commit_log_reads_the_commit_description() -> None:
    output = (
        b"\x1e0123456789\x00\x00Ada\x00ada@example.com\x002026-07-16T12:30:00+03:00\x00"
        b"Fix crash\x00Explain why.\n\nSecond paragraph.\n"
        b"\x1eabcdef0123\x00\x00Linus\x00linus@example.com\x002026-07-15T09:00:00+03:00\x00"
        b"No body\x00\n"
    )

    commits = parse_commit_log(output)

    assert commits[0].subject == "Fix crash"
    assert commits[0].body == "Explain why.\n\nSecond paragraph."
    assert commits[1].body == ""


def test_parse_unified_diff_classifies_lines() -> None:
    output = (
        b"diff --git a/example.txt b/example.txt\n"
        b"--- a/example.txt\n"
        b"+++ b/example.txt\n"
        b"@@ -1 +1 @@\n"
        b"-before\n"
        b"+after\n"
    )

    diff = parse_unified_diff(output, "example.txt", staged=False)

    assert diff.path == "example.txt"
    assert [line.kind for line in diff.lines] == [
        "header",
        "header",
        "header",
        "hunk",
        "deletion",
        "addition",
    ]
    assert diff.text.endswith("-before\n+after")
    assert len(diff.hunks) == 1
    assert diff.hunks[0].old_start == 1
    assert diff.hunks[0].new_start == 1
    assert diff.lines[4].old_line == 1
    assert diff.lines[4].new_line is None
    assert diff.lines[5].old_line is None
    assert diff.lines[5].new_line == 1
    assert diff.display_text.endswith("1   │ -before\n  1 │ +after")
    changed_row = diff.side_by_side_rows[-1]
    assert changed_row.old is not None
    assert changed_row.new is not None
    assert changed_row.old.text == "-before"
    assert changed_row.new.text == "+after"
    patch = diff.patch_for_hunk(0)
    assert patch.startswith(b"diff --git a/example.txt b/example.txt\n")
    assert patch.endswith(b"-before\n+after\n")
    selected_patch = diff.patch_for_lines({4, 5})
    assert b"@@ -1,1 +1,1 @@\n" in selected_patch
    assert selected_patch.endswith(b"-before\n+after\n")


def test_partial_patch_for_untracked_file_keeps_new_file_metadata(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(
        ["git", "init", "--initial-branch=main"],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    untracked = repository / "new.txt"
    untracked.write_text("first\nsecond\nthird\n", encoding="utf-8")
    result = subprocess.run(
        ["git", "diff", "--no-index", "--no-color", "--", "/dev/null", "new.txt"],
        cwd=repository,
        check=False,
        capture_output=True,
    )
    assert result.returncode == 1
    diff = parse_unified_diff(result.stdout, "new.txt", staged=False)
    selected_line = next(
        index
        for index, line in enumerate(diff.lines)
        if line.kind == "addition" and line.text == "+second"
    )

    patch = diff.patch_for_lines({selected_line})

    assert b"new file mode 100644\n" in patch
    assert b"--- /dev/null\n" in patch
    applied = subprocess.run(
        ["git", "apply", "--cached"],
        cwd=repository,
        input=patch,
        check=False,
        capture_output=True,
    )
    assert applied.returncode == 0, applied.stderr.decode(errors="replace")
    cached = subprocess.run(
        ["git", "show", ":new.txt"],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    assert cached.stdout == b"second\n"


def test_partial_patch_applies_multiple_non_adjacent_lines(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(
        ["git", "init", "--initial-branch=main"],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    tracked = repository / "schema.sql"
    original = "".join(f"line {number}\n" for number in range(1, 61))
    tracked.write_text(original, encoding="utf-8")
    subprocess.run(["git", "add", "schema.sql"], cwd=repository, check=True)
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
    changed = original.replace(
        "line 12\n",
        "line 12\nCREATE SCHEMA tmp\nGO\n",
    ).replace(
        "line 44\n",
        "line 44\nINSERT INTO tmp.items VALUES (1)\nGO\n",
    )
    tracked.write_text(changed, encoding="utf-8")
    result = subprocess.run(
        ["git", "diff", "--no-color", "--unified=3", "--", "schema.sql"],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    diff = parse_unified_diff(result.stdout, "schema.sql", staged=False)
    selected = {
        index
        for index, line in enumerate(diff.lines)
        if line.kind == "addition"
        and line.text
        in {"+CREATE SCHEMA tmp", "+INSERT INTO tmp.items VALUES (1)"}
    }
    assert len(selected) == 2

    patch = diff.patch_for_lines(selected)
    applied = subprocess.run(
        ["git", "apply", "--cached"],
        cwd=repository,
        input=patch,
        check=False,
        capture_output=True,
    )

    assert applied.returncode == 0, applied.stderr.decode(errors="replace")
    cached = subprocess.run(
        ["git", "show", ":schema.sql"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "CREATE SCHEMA tmp" in cached
    assert "INSERT INTO tmp.items VALUES (1)" in cached
    assert "\nGO\n" not in cached


def test_every_pair_of_changed_lines_builds_a_valid_patch(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(
        ["git", "init", "--initial-branch=main"],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    tracked = repository / "schema.sql"
    original_lines = [f"line {number}\n" for number in range(1, 45)]
    tracked.write_text("".join(original_lines), encoding="utf-8")
    subprocess.run(["git", "add", "schema.sql"], cwd=repository, check=True)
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
    changed_lines = list(original_lines)
    changed_lines[4:7] = ["replacement five\n", "replacement six\n"]
    changed_lines[19:20] = ["replacement twenty\n", "extra twenty\n"]
    changed_lines[34:37] = ["replacement thirty five\n"]
    tracked.write_text("".join(changed_lines), encoding="utf-8")
    result = subprocess.run(
        ["git", "diff", "--no-color", "--unified=3", "--", "schema.sql"],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    diff = parse_unified_diff(result.stdout, "schema.sql", staged=False)
    changed_indexes = [
        index
        for index, line in enumerate(diff.lines)
        if line.kind in {"addition", "deletion"}
    ]

    for first_position, first in enumerate(changed_indexes):
        for second in changed_indexes[first_position + 1 :]:
            patch = diff.patch_for_lines({first, second})
            checked = subprocess.run(
                ["git", "apply", "--check", "--cached"],
                cwd=repository,
                input=patch,
                check=False,
                capture_output=True,
            )
            assert checked.returncode == 0, (
                first,
                second,
                patch.decode(errors="replace"),
                checked.stderr.decode(errors="replace"),
            )


def test_side_by_side_rows_align_similar_lines_around_an_inserted_line() -> None:
    diff = parse_unified_diff(
        b"diff --git a/file.h b/file.h\n"
        b"--- a/file.h\n"
        b"+++ b/file.h\n"
        b"@@ -1,3 +1,4 @@\n"
        b"-mutable bool m_saved = false;\n"
        b"-mutable bool m_finished = false;\n"
        b"-mutable std::exception_ptr m_error;\n"
        b"+// synchronization state\n"
        b"+mutable std::atomic_bool m_saved = false;\n"
        b"+mutable std::atomic_bool m_finished = false;\n"
        b"+mutable std::exception_ptr m_error;\n",
        "file.h",
        staged=False,
    )

    changed = list(diff.side_by_side_rows[4:])
    assert changed[0].old is None
    assert changed[0].new is not None
    assert changed[0].new.text == "+// synchronization state"
    assert all(row.old is not None and row.new is not None for row in changed[1:])
    assert [row.old.text for row in changed[1:] if row.old is not None] == [
        "-mutable bool m_saved = false;",
        "-mutable bool m_finished = false;",
        "-mutable std::exception_ptr m_error;",
    ]
    assert [row.new.text for row in changed[1:] if row.new is not None] == [
        "+mutable std::atomic_bool m_saved = false;",
        "+mutable std::atomic_bool m_finished = false;",
        "+mutable std::exception_ptr m_error;",
    ]


def test_parse_unified_diff_tracks_context_and_multiple_hunks() -> None:
    output = (
        b"@@ -3,2 +3,2 @@\n"
        b" unchanged\n"
        b"-old\n"
        b"+new\n"
        b"@@ -10,0 +11,2 @@\n"
        b"+first\n"
        b"+second\n"
    )

    diff = parse_unified_diff(output, "example.txt", staged=True)

    assert len(diff.hunks) == 2
    assert [(line.old_line, line.new_line) for line in diff.hunks[0].lines] == [
        (3, 3),
        (4, None),
        (None, 4),
    ]
    assert [(line.old_line, line.new_line) for line in diff.hunks[1].lines] == [
        (None, 11),
        (None, 12),
    ]


def test_parse_unified_diff_keeps_header_like_lines_inside_hunks() -> None:
    output = (
        b"diff --git a/data.sql b/data.sql\n"
        b"index 1111111..2222222 100644\n"
        b"--- a/data.sql\n"
        b"+++ b/data.sql\n"
        b"@@ -1,4 +1,4 @@\n"
        b" -- keep\n"
        b"--- 2769-2999 free\n"
        b"+-- 2772-2999 free\n"
        b"+++ counter\n"
        b"-++ counter\n"
        b"  index \x0c form feed\r\n"
        b"\\ No newline at end of file\n"
        b"diff --git a/other.sql b/other.sql\n"
    )

    diff = parse_unified_diff(output, "data.sql", staged=False)

    assert [line.kind for line in diff.lines] == [
        "header",
        "header",
        "header",
        "header",
        "hunk",
        "context",
        "deletion",
        "addition",
        "addition",
        "deletion",
        "context",
        "metadata",
        "header",
    ]
    assert [(line.old_line, line.new_line) for line in diff.hunks[0].lines[:6]] == [
        (1, 1),
        (2, None),
        (None, 2),
        (None, 3),
        (3, None),
        (4, 4),
    ]
    assert diff.lines[10].text == "  index \x0c form feed"
    assert diff_paths(diff) == frozenset({"data.sql"})


def test_parse_binary_and_truncate_large_diff() -> None:
    binary = parse_unified_diff(
        b"diff --git a/image.png b/image.png\nBinary files a/image.png and b/image.png differ\n",
        "image.png",
        staged=False,
    )
    large = parse_unified_diff(b"metadata\n" * 100, "large.txt", staged=False, max_bytes=40)

    assert binary.binary
    assert not binary.truncated
    assert large.truncated
    assert large.text.endswith("Diff truncated because it exceeds the 2 MB display limit.")


def test_parse_branch_and_file_records() -> None:
    output = (
        b"# branch.oid abc123\0"
        b"# branch.head main\0"
        b"# branch.upstream origin/main\0"
        b"# branch.ab +2 -1\0"
        b"1 M. N... 100644 100644 100644 abc def staged.txt\0"
        b"1 .M N... 100644 100644 100644 abc def working tree.txt\0"
        b"? untracked.txt\0"
        b"! ignored.log\0"
    )

    status = parse_status_porcelain_v2(output)

    assert status.branch.head == "main"
    assert status.branch.upstream == "origin/main"
    assert status.branch.ahead == 2
    assert status.branch.behind == 1
    assert [file.path for file in status.files] == [
        "staged.txt",
        "working tree.txt",
        "untracked.txt",
    ]
    assert status.files[0].is_staged
    assert status.files[1].has_worktree_change
    assert status.ignored_count == 1


def test_parse_status_preserves_expected_submodule_commit() -> None:
    status = parse_status_porcelain_v2(
        b"1 .M SC.. 160000 160000 160000 parent expected123 plugins/module\0"
    )

    assert status.files[0].submodule_expected_oid == "expected123"


def test_parse_rename_record_with_nul_separated_original_path() -> None:
    output = b"2 R. N... 100644 100644 100644 abc def R100 new name.txt\0old name.txt\0"

    status = parse_status_porcelain_v2(output)

    assert status.files[0].path == "new name.txt"
    assert status.files[0].original_path == "old name.txt"


def test_diff_paths_decodes_git_quoted_utf8_paths() -> None:
    path = "notes/20 Области/Сериалы/Тест.md"

    def git_quote(value: str) -> str:
        return '"' + "".join(
            f"\\{byte:03o}" if byte >= 128 else chr(byte)
            for byte in value.encode("utf-8")
        ) + '"'

    old_path = git_quote(f"a/{path}")
    new_path = git_quote(f"b/{path}")
    output = (
        f"diff --git {old_path} {new_path}\n"
        f"--- {old_path}\n"
        f"+++ {new_path}\n"
        "@@ -1 +1 @@\n-old\n+new\n"
    ).encode("ascii")

    diff = parse_unified_diff(output, "HEAD", staged=True)

    assert diff_paths(diff) == {path}
