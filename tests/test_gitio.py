"""Tests of muster.gitio: running git, the repository root, the merge base,
reading git output, and the changes since a base.

The repositories are built in temporary folders, with git's global and system
configuration switched off and a synthetic identity given per command.
Non-ASCII characters are built at run time with chr().
"""

import contextlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from muster.gitio import (
    added_lines,
    binary_counts_since,
    blob_at,
    blob_ids,
    count_file_lines,
    diff_since,
    find_repo_root,
    git,
    merge_base,
    numstat_since,
    parse_diff,
    records,
    ref_problem,
    renames_since,
    trailer_values,
    tree_files,
    unquote_git_path,
    untracked_under,
)
from muster.report import ReportError

IDENTITY = (
    "-c", "user.name=Test",
    "-c", "user.email=test@users.noreply.github.com",
    "-c", "commit.gpgsign=false",
)

ENGINE = "src/main/java/org/example/app/billing/internal/ledger/Engine.java"
TOKEN = "src/main/java/org/example/app/auth/Token.java"
KEY_PARSER = "src/main/java/org/example/app/codec/KeyParser.java"
DISPATCHER = "src/main/java/org/example/app/queue/Dispatcher.java"
TOKEN_CHECK = "src/test/java/org/example/app/auth/TokenCheck.java"
# Line breaks of str.splitlines() that are no line end for git: form feed,
# U+2028, NEL, file separator, vertical tab, U+2029.
ODD_BREAKS = [chr(code) for code in (0x0C, 0x2028, 0x85, 0x1C, 0x0B, 0x2029)]
# A folder whose name is a glob, a sibling folder "ac" and a sibling file "bc".
# git matches a glob pathspec against the whole path, so as a pattern the name
# would take in the file "bc" (the files in "ac" have a longer path).
GLOB_FOLDER = "src/main/java/org/example/app/[ab]c"
GLOB_FOLDER_FILE = GLOB_FOLDER + "/Token.java"
GLOB_SIBLINGS = ("src/main/java/org/example/app/ac/Token.java", "src/main/java/org/example/app/bc")


def same_path(first: Path, second: Path) -> bool:
    return os.path.normcase(str(first.resolve())) == os.path.normcase(str(second.resolve()))


def diff_text(*lines: str, end: str = "\n") -> str:
    return "".join(line + end for line in lines)


def file_header(path: str) -> tuple[str, ...]:
    return (
        f"diff --git a/{path} b/{path}",
        "index 1111111..2222222 100644",
        f"--- a/{path}",
        f"+++ b/{path}",
    )


def c_quote(path: str) -> str:
    """`path` as git quotes it: `"` and `\\` escaped, bytes above 0x7F in octal."""
    out = []
    for byte in path.encode("utf-8"):
        if byte >= 0x80:
            out.append(f"\\{byte:03o}")
        elif chr(byte) in '"\\':
            out.append("\\" + chr(byte))
        else:
            out.append(chr(byte))
    return '"' + "".join(out) + '"'


class GitRepoCase(unittest.TestCase):
    """A temporary folder, an environment without git variables or global and
    system configuration, and helpers to build a repository in it."""

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ))
        for key in [key for key in os.environ if key.startswith("GIT_")]:
            del os.environ[key]
        os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        self.root = Path(os.path.realpath(self.enterContext(tempfile.TemporaryDirectory())))
        # git looks for a repository no higher than the temporary folder itself.
        os.environ["GIT_CEILING_DIRECTORIES"] = str(self.root)

    def run_git(self, repo: Path, *args: str) -> str:
        proc = subprocess.run(["git", *IDENTITY, *args], cwd=repo, capture_output=True, check=True)
        return proc.stdout.decode("utf-8").strip()

    def make_repo(self, name: str = "repo") -> Path:
        repo = self.root / name
        repo.mkdir()
        self.run_git(repo, "init", "-q")
        self.run_git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
        return repo

    def commit(self, repo: Path, message: str) -> str:
        self.run_git(repo, "commit", "-q", "--allow-empty", "-m", message)
        return self.run_git(repo, "rev-parse", "HEAD")


class GitTest(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.head = self.commit(self.repo, "first")

    def test_returns_stdout(self):
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head + "\n")

    def test_failure_names_command_and_last_stderr_line(self):
        args = ("log", "-1", "--format=%H", "no-such-ref")
        proc = subprocess.run(["git", *args], cwd=self.repo, capture_output=True)
        last = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1]
        with self.assertRaises(ReportError) as ctx:
            git(self.repo, *args)
        self.assertEqual(str(ctx.exception), "git log -1 --format=%H failed: " + last)

    def test_failure_without_stderr_names_exit_code(self):
        (self.repo / "left.txt").write_bytes(b"left\n")
        (self.repo / "right.txt").write_bytes(b"right\n")
        with self.assertRaises(ReportError) as ctx:
            git(self.repo, "diff", "--no-index", "--quiet", "left.txt", "right.txt")
        self.assertEqual(str(ctx.exception), "git diff --no-index --quiet failed: 1")

    def test_no_check_returns_stdout_of_failed_command(self):
        self.assertEqual(git(self.repo, "rev-parse", "--verify", "-q", "no-such-ref", check=False), "")


class MergeBaseTest(GitRepoCase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.fork = self.commit(self.repo, "first")

    def test_common_ancestor(self):
        self.run_git(self.repo, "checkout", "-q", "-b", "feature")
        self.commit(self.repo, "on feature")
        self.run_git(self.repo, "checkout", "-q", "main")
        self.commit(self.repo, "on main")
        self.run_git(self.repo, "checkout", "-q", "feature")
        self.assertEqual(merge_base(self.repo, "main"), self.fork)

    def test_unrelated_histories(self):
        self.run_git(self.repo, "checkout", "-q", "--orphan", "other")
        self.commit(self.repo, "unrelated")
        self.assertIsNone(merge_base(self.repo, "main"))

    def test_missing_ref(self):
        self.assertIsNone(merge_base(self.repo, "no-such-ref"))

    def test_valid_ref_resolves(self):
        self.assertEqual(merge_base(self.repo, "main"), self.fork)

    def test_option_like_or_empty_ref_never_reaches_git(self):
        for ref in ("-x", "--all", ""):
            with self.subTest(ref=ref), mock.patch("muster.gitio.subprocess.run") as run:
                with self.assertRaises(ValueError) as ctx:
                    merge_base(self.repo, ref)
                run.assert_not_called()
                self.assertIn(repr(ref), str(ctx.exception))


class RefProblemTest(unittest.TestCase):
    def test_problems(self):
        cases = {"": "is empty", "-x": "starts with -", "--all": "starts with -", "main\0x": "has a NUL"}
        for ref, problem in cases.items():
            with self.subTest(ref=ref):
                self.assertEqual(ref_problem(ref), problem)

    def test_ordinary_refs_pass(self):
        for ref in ("main", "origin/main", "HEAD~2", "feature/retry-queue", "a" * 40):
            with self.subTest(ref=ref):
                self.assertIsNone(ref_problem(ref))


class FindRepoRootTest(GitRepoCase):
    def test_explicit_path_wins(self):
        repo = self.make_repo()
        with contextlib.chdir(repo):
            found = find_repo_root(str(self.root / "elsewhere"))
        self.assertTrue(same_path(found, self.root / "elsewhere"))

    def test_explicit_relative_path_resolved(self):
        with contextlib.chdir(self.root):
            found = find_repo_root(os.path.join("nested", "..", "other"))
        self.assertTrue(found.is_absolute())
        self.assertTrue(same_path(found, self.root / "other"))

    def test_top_level_of_enclosing_repo(self):
        repo = self.make_repo()
        inner = repo / "module" / "package"
        inner.mkdir(parents=True)
        with contextlib.chdir(inner):
            found = find_repo_root(None)
        self.assertTrue(same_path(found, repo))

    def test_outside_repo_falls_back_to_current_directory(self):
        outside = self.root / "plain"
        outside.mkdir()
        with contextlib.chdir(outside):
            found = find_repo_root(None)
        self.assertTrue(found.is_absolute())
        self.assertTrue(same_path(found, outside))


class UnquoteGitPathTest(unittest.TestCase):
    def test_unquoted_passes_through(self):
        self.assertEqual(unquote_git_path("org/example/app/Main.java"), "org/example/app/Main.java")

    def test_lone_quote_passes_through(self):
        self.assertEqual(unquote_git_path('"'), '"')

    def test_simple_escapes(self):
        self.assertEqual(unquote_git_path('"tab\\there\\nnew\\rret\\a\\b\\f\\v"'), "tab\there\nnew\rret\a\b\f\v")

    def test_octal_bytes_form_utf8(self):
        self.assertEqual(unquote_git_path('"docs/caf\\303\\251.md"'), "docs/caf" + chr(0xE9) + ".md")

    def test_octal_three_byte_character(self):
        self.assertEqual(unquote_git_path('"\\342\\202\\254.txt"'), chr(0x20AC) + ".txt")

    def test_escaped_quote_and_backslash(self):
        self.assertEqual(unquote_git_path('"say \\"hi\\" back\\\\slash"'), 'say "hi" back\\slash')

    def test_lone_trailing_backslash_kept(self):
        self.assertEqual(unquote_git_path('"ends\\"'), "ends\\")

    def test_unknown_escape_keeps_character(self):
        self.assertEqual(unquote_git_path('"\\q"'), "q")

    def test_invalid_utf8_replaced(self):
        self.assertEqual(unquote_git_path('"bad\\377"'), "bad" + chr(0xFFFD))


class RecordsTest(unittest.TestCase):
    def test_lf(self):
        self.assertEqual(records("one\ntwo\n"), ["one", "two"])

    def test_crlf(self):
        self.assertEqual(records("one\r\ntwo\r\n"), ["one", "two"])

    def test_only_one_trailing_cr_dropped(self):
        self.assertEqual(records("one\r\r\n"), ["one\r"])

    def test_lone_cr_inside_line_kept(self):
        self.assertEqual(records("one\rtwo\n"), ["one\rtwo"])

    def test_other_line_breaks_do_not_split(self):
        for code in (0x0C, 0x0B, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029):
            with self.subTest(code=hex(code)):
                text = "one" + chr(code) + "two"
                self.assertEqual(records(text + "\n"), [text])

    def test_empty_text_has_no_lines(self):
        self.assertEqual(records(""), [])

    def test_last_line_without_newline_counts(self):
        self.assertEqual(records("one\ntwo"), ["one", "two"])

    def test_trailing_empty_line(self):
        self.assertEqual(records("one\n\n"), ["one", ""])

    def test_single_newline_is_one_empty_line(self):
        self.assertEqual(records("\n"), [""])


class ParseDiffTest(unittest.TestCase):
    def test_hunk_without_counts_adds_one_line(self):
        text = diff_text(*file_header(ENGINE), "@@ -4 +5 @@", "-old", "+new")
        self.assertEqual(parse_diff(text, ""), {ENGINE: {5}})

    def test_pure_deletion_adds_nothing(self):
        text = diff_text(*file_header(ENGINE), "@@ -7,2 +6,0 @@", "-one", "-two")
        self.assertEqual(parse_diff(text, ""), {})

    def test_insertion_adds_every_new_line(self):
        text = diff_text(*file_header(ENGINE), "@@ -29,0 +30,3 @@", "+one", "+two", "+three")
        self.assertEqual(parse_diff(text, ""), {ENGINE: {30, 31, 32}})

    def test_deleted_file_adds_nothing(self):
        text = diff_text(
            f"diff --git a/{ENGINE} b/{ENGINE}",
            "deleted file mode 100644",
            "index 1111111..0000000",
            f"--- a/{ENGINE}",
            "+++ /dev/null",
            "@@ -1,2 +0,0 @@",
            "-one",
            "-two",
            *file_header(TOKEN),
            "@@ -1 +1 @@",
            "-old",
            "+new",
        )
        self.assertEqual(parse_diff(text, ""), {TOKEN: {1}})

    def test_quoted_path_is_unquoted(self):
        name = 'src/main/java/org/example/app/codec/Key"Parser' + chr(0x65E5) + chr(0x672C) + ".java"
        old, new = c_quote("a/" + name), c_quote("b/" + name)
        self.assertIn('\\"Parser\\346\\227\\245\\346\\234\\254.java"', new)
        text = diff_text(f"diff --git {old} {new}", f"--- {old}", f"+++ {new}", "@@ -2 +2 @@", "-old", "+new")
        self.assertEqual(parse_diff(text, ""), {name: {2}})

    def test_no_newline_marker_changes_no_count(self):
        text = diff_text(
            *file_header(ENGINE),
            "@@ -9 +9,2 @@",
            "-last",
            "\\ No newline at end of file",
            "+last",
            "+added",
            "\\ No newline at end of file",
            *file_header(TOKEN),
            "@@ -3 +3 @@",
            "-old",
            "+new",
        )
        self.assertEqual(parse_diff(text, ""), {ENGINE: {9, 10}, TOKEN: {3}})

    def test_prefix_is_stripped_and_files_outside_it_left_out(self):
        text = diff_text(
            *file_header(ENGINE),
            "@@ -1 +1 @@",
            "-old",
            "+new",
            *file_header(TOKEN_CHECK),
            "@@ -2 +2 @@",
            "-old",
            "+new",
            *file_header("build.gradle"),
            "@@ -3 +3 @@",
            "-old",
            "+new",
        )
        expected = {"org/example/app/billing/internal/ledger/Engine.java": {1}}
        self.assertEqual(parse_diff(text, "src/main/java/"), expected)

    def test_context_lines_of_merged_hunk_are_not_changes(self):
        text = diff_text(
            *file_header(ENGINE),
            "@@ -3,6 +3,6 @@",
            "-old three",
            "+new three",
            " four",
            " five",
            " six",
            " seven",
            "-old eight",
            "+new eight",
        )
        self.assertEqual(parse_diff(text, ""), {ENGINE: {3, 8}})

    def test_hunk_lines_that_look_like_file_headers(self):
        text = diff_text(
            *file_header(ENGINE),
            "@@ -2 +2 @@",
            "--- x",
            "+++ x",
            "@@ -10,0 +11 @@",
            "+later",
        )
        self.assertEqual(parse_diff(text, ""), {ENGINE: {2, 11}})

    def test_only_line_feed_ends_a_record(self):
        breaks = [*ODD_BREAKS, "\r"]
        lines = [
            *file_header(ENGINE),
            f"@@ -1,{len(breaks) + 1} +1,{len(breaks) + 1} @@",
            *(f" context{brk} more" for brk in breaks),
            "-old",
            "+new",
            f"@@ -20,0 +21,{len(breaks)} @@",
            *(f"+added{brk}+more" for brk in breaks),
        ]
        expected = {ENGINE: {len(breaks) + 1, *range(21, 21 + len(breaks))}}
        for end in ("\n", "\r\n"):
            with self.subTest(end=repr(end)):
                self.assertEqual(parse_diff(diff_text(*lines, end=end), ""), expected)

    def test_short_hunk_ends_at_next_file(self):
        text = diff_text(
            *file_header(ENGINE),
            "@@ -1,5 +1,5 @@",
            "-old",
            "+new",
            *file_header(TOKEN),
            "@@ -3 +3 @@",
            "-old",
            "+new",
        )
        self.assertEqual(parse_diff(text, ""), {ENGINE: {1}, TOKEN: {3}})


class AddedLinesTest(unittest.TestCase):
    def test_text_of_each_added_line_in_diff_order(self):
        lines = (
            *file_header(TOKEN_CHECK),
            "@@ -2 +2,2 @@",
            "-    old();",
            "+    @Disabled",
            "++ plus inside",
            "@@ -9,0 +11 @@",
            "+    last();",
            f"diff --git a/{ENGINE} b/{ENGINE}",
            "deleted file mode 100644",
            "index 1111111..0000000",
            f"--- a/{ENGINE}",
            "+++ /dev/null",
            "@@ -1 +0,0 @@",
            "-gone",
        )
        expected = {TOKEN_CHECK: [(2, "    @Disabled"), (3, "+ plus inside"), (11, "    last();")]}
        for end in ("\n", "\r\n"):
            with self.subTest(end=repr(end)):
                self.assertEqual(added_lines(diff_text(*lines, end=end), ""), expected)

    def test_only_one_trailing_cr_is_dropped(self):
        text = diff_text(*file_header(TOKEN_CHECK), "@@ -0,0 +1,2 @@", "+one\r\r", "+two\rmore", end="\r\n")
        self.assertEqual(added_lines(text, ""), {TOKEN_CHECK: [(1, "one\r\r"), (2, "two\rmore")]})

    def test_parse_diff_is_its_projection(self):
        text = diff_text(*file_header(ENGINE), "@@ -4 +5 @@", "-old", "+new", "@@ -9,0 +11,2 @@", "+a", "+b")
        self.assertEqual(added_lines(text, "src/"), {ENGINE[4:]: [(5, "new"), (11, "a"), (12, "b")]})
        self.assertEqual(parse_diff(text, "src/"), {ENGINE[4:]: {5, 11, 12}})


class CountFileLinesTest(unittest.TestCase):
    def test_counts_records(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        odd = ("one" + chr(0x0C) + chr(0x2028) + chr(0x85) + "\r" + "two").encode("utf-8")
        cases = [(b"", 0), (b"x", 1), (b"x\n", 1), (b"a\n\nb", 3), (b"a\r\nb\r\n", 2), (odd, 1)]
        for number, (data, expected) in enumerate(cases):
            with self.subTest(data=data):
                path = folder / f"sample{number}.txt"
                path.write_bytes(data)
                self.assertEqual(count_file_lines(path), expected)


class ChangesRepoCase(GitRepoCase):
    """A repository whose files are written and committed by path."""

    def write(self, root: Path, relative: str, data: str):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode("utf-8"))

    def commit_all(self, repo: Path, message: str) -> str:
        self.run_git(repo, "add", "-A")
        return self.commit(repo, message)


class DiffSinceTest(ChangesRepoCase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()

    def test_lines_with_other_line_breaks(self):
        # The text after each break starts with a space: split there, it would read as a context line.
        lines = [f"line{number}{brk} tail" for number, brk in enumerate(ODD_BREAKS, 1)]
        self.write(self.repo, ENGINE, "\n".join(lines) + "\n")
        base = self.commit_all(self.repo, "base")
        lines[1] = "edited" + ODD_BREAKS[1] + " tail"
        lines[4] = "edited" + ODD_BREAKS[4] + " tail"
        self.write(self.repo, ENGINE, "\n".join(lines) + "\n")
        self.assertEqual(parse_diff(diff_since(self.repo, base, ["src/main/java"]), ""), {ENGINE: {2, 5}})

    def test_inter_hunk_context_of_repo_config_adds_no_lines(self):
        self.run_git(self.repo, "config", "--local", "diff.interHunkContext", "10")
        lines = [f"line {number}" for number in range(1, 21)]
        self.write(self.repo, ENGINE, "\n".join(lines) + "\n")
        base = self.commit_all(self.repo, "base")
        lines[4] = "edited 5"
        lines[9] = "edited 10"
        self.write(self.repo, ENGINE, "\n".join(lines) + "\n")
        self.assertEqual(parse_diff(diff_since(self.repo, base, ["src/main/java"]), ""), {ENGINE: {5, 10}})

    def test_paths_relative_to_profile_root_in_subfolder(self):
        profile_root = self.repo / "app"
        self.write(profile_root, ENGINE, "one\n")
        self.write(self.repo, DISPATCHER, "one\n")
        base = self.commit_all(self.repo, "base")
        self.write(profile_root, ENGINE, "edited\n")
        self.write(self.repo, DISPATCHER, "edited\n")
        changed = parse_diff(diff_since(profile_root, base, ["src/main/java"]), "")
        self.assertEqual(changed, {ENGINE: {1}})

    def test_glob_characters_in_folder_match_literally(self):
        for path in (GLOB_FOLDER_FILE, *GLOB_SIBLINGS):
            self.write(self.repo, path, "one\n")
        base = self.commit_all(self.repo, "base")
        for path in (GLOB_FOLDER_FILE, *GLOB_SIBLINGS):
            self.write(self.repo, path, "edited\n")
        changed = parse_diff(diff_since(self.repo, base, [GLOB_FOLDER]), "")
        self.assertEqual(changed, {GLOB_FOLDER_FILE: {1}})


class NoFoldersTest(GitRepoCase):
    """Without folders the change helpers run no git, which with no pathspec would take the whole
    repository."""

    def test_diff_since_is_empty(self):
        with mock.patch("muster.gitio.subprocess.run") as run:
            self.assertEqual(diff_since(self.root, "HEAD", []), "")
        run.assert_not_called()

    def test_untracked_under_is_empty(self):
        with mock.patch("muster.gitio.subprocess.run") as run:
            self.assertEqual(untracked_under(self.root, []), [])
        run.assert_not_called()

    def test_numstat_since_is_empty(self):
        with mock.patch("muster.gitio.subprocess.run") as run:
            self.assertEqual(numstat_since(self.root, "HEAD", []), [])
        run.assert_not_called()

    def test_tree_readers_are_empty(self):
        calls = {
            "tree_files": lambda: tree_files(self.root, "HEAD", []),
            "renames_since": lambda: renames_since(self.root, "HEAD", []),
            "blob_ids": lambda: blob_ids(self.root, []),
        }
        for name, call in calls.items():
            with self.subTest(helper=name), mock.patch("muster.gitio.subprocess.run") as run:
                self.assertEqual(call(), {})
                run.assert_not_called()


class UntrackedUnderTest(ChangesRepoCase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.profile_root = self.repo / "app"
        self.write(self.profile_root, ".gitignore", "*.log\n")
        self.write(self.profile_root, ENGINE, "one\n")
        self.commit_all(self.repo, "base")

    def test_lists_untracked_files_under_folders(self):
        self.write(self.profile_root, TOKEN_CHECK, "one\n")
        self.write(self.profile_root, DISPATCHER, "one\n")
        self.write(self.profile_root, "src/main/java/org/example/app/queue/trace.log", "one\n")
        self.write(self.profile_root, "docs/notes.txt", "one\n")
        found = untracked_under(self.profile_root, ["src/test/java", "src/main/java"])
        self.assertEqual(found, [DISPATCHER, TOKEN_CHECK])

    def test_glob_characters_in_folder_match_literally(self):
        for path in (GLOB_FOLDER_FILE, *GLOB_SIBLINGS):
            self.write(self.profile_root, path, "one\n")
        self.assertEqual(untracked_under(self.profile_root, [GLOB_FOLDER]), [GLOB_FOLDER_FILE])


class PathspecVariableTest(ChangesRepoCase):
    """A pathspec variable in the environment (a git hook started with --literal-pathspecs passes
    one on) changes neither helper: the folders still match literally."""

    VARIABLES = ("GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS")

    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        for path in (ENGINE, GLOB_FOLDER_FILE, *GLOB_SIBLINGS):
            self.write(self.repo, path, "one\n")
        self.base = self.commit_all(self.repo, "base")
        for path in (ENGINE, GLOB_FOLDER_FILE, *GLOB_SIBLINGS):
            self.write(self.repo, path, "edited\n")
        self.write(self.repo, TOKEN, "one\n")
        self.write(self.repo, GLOB_FOLDER + "/Session.java", "one\n")
        self.write(self.repo, "src/main/java/org/example/app/ac/Session.java", "one\n")

    def test_change_under_a_root_is_seen(self):
        for variable in self.VARIABLES:
            with self.subTest(variable=variable), mock.patch.dict(os.environ, {variable: "1"}):
                changed = parse_diff(diff_since(self.repo, self.base, ["src/main/java"]), "")
                self.assertIn(ENGINE, changed)
                found = untracked_under(self.repo, ["src/main/java"])
                self.assertIn(TOKEN, found)

    def test_glob_characters_in_folder_still_match_literally(self):
        for variable in self.VARIABLES:
            with self.subTest(variable=variable), mock.patch.dict(os.environ, {variable: "1"}):
                changed = parse_diff(diff_since(self.repo, self.base, [GLOB_FOLDER]), "")
                self.assertEqual(changed, {GLOB_FOLDER_FILE: {1}})
                found = untracked_under(self.repo, [GLOB_FOLDER])
                self.assertEqual(found, [GLOB_FOLDER + "/Session.java"])


MOVED_CHECK = "src/main/java/org/example/app/auth/TokenCheck.java"


class NumstatSinceTest(ChangesRepoCase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()

    def test_added_modified_and_deleted_files(self):
        self.write(self.repo, ENGINE, "one\ntwo\nthree\n")
        self.write(self.repo, TOKEN, "one\ntwo\n")
        base = self.commit_all(self.repo, "base")
        self.write(self.repo, ENGINE, "one\nedited\nthree\nfour\nfive\n")
        (self.repo / TOKEN).unlink()
        self.write(self.repo, KEY_PARSER, "one\ntwo\nthree\n")
        self.run_git(self.repo, "add", "-N", KEY_PARSER)
        found = sorted(numstat_since(self.repo, base, ["src/main/java"]), key=lambda change: change[2])
        self.assertEqual(found, [(0, 2, TOKEN), (3, 1, ENGINE), (3, 0, KEY_PARSER)])

    def test_rename_across_folders_is_a_deletion_and_an_addition(self):
        self.write(self.repo, TOKEN_CHECK, "one\ntwo\nthree\nfour\n")
        base = self.commit_all(self.repo, "base")
        (self.repo / MOVED_CHECK).parent.mkdir(parents=True)
        self.run_git(self.repo, "mv", TOKEN_CHECK, MOVED_CHECK)
        self.run_git(self.repo, "config", "--local", "diff.renames", "true")
        found = numstat_since(self.repo, base, ["src/main/java", "src/test/java"])
        self.assertEqual(sorted(found, key=lambda change: change[2]), [(4, 0, MOVED_CHECK), (0, 4, TOKEN_CHECK)])

    def test_binary_file_has_no_counts(self):
        self.write(self.repo, DISPATCHER, "one\n")
        base = self.commit_all(self.repo, "base")
        (self.repo / DISPATCHER).write_bytes(b"one\n\0two\n")
        self.assertEqual(numstat_since(self.repo, base, ["src/main/java"]), [(None, None, DISPATCHER)])

    def test_paths_relative_to_profile_root_in_subfolder(self):
        profile_root = self.repo / "app"
        self.write(profile_root, ENGINE, "one\n")
        self.write(self.repo, DISPATCHER, "one\n")
        base = self.commit_all(self.repo, "base")
        self.write(profile_root, ENGINE, "edited\n")
        self.write(self.repo, DISPATCHER, "edited\n")
        self.assertEqual(numstat_since(profile_root, base, ["src/main/java"]), [(1, 1, ENGINE)])

    def test_glob_characters_in_folder_match_literally(self):
        for path in (GLOB_FOLDER_FILE, *GLOB_SIBLINGS):
            self.write(self.repo, path, "one\n")
        base = self.commit_all(self.repo, "base")
        for path in (GLOB_FOLDER_FILE, *GLOB_SIBLINGS):
            self.write(self.repo, path, "edited\nmore\n")
        self.assertEqual(numstat_since(self.repo, base, [GLOB_FOLDER]), [(2, 1, GLOB_FOLDER_FILE)])

    def test_path_with_non_ascii_characters_or_a_tab(self):
        name = "src/main/java/org/example/app/codec/Key" + chr(0x00E9) + chr(0x4E2D) + "Parser.java"
        self.write(self.repo, ENGINE, "one\n")
        base = self.commit_all(self.repo, "base")
        self.write(self.repo, name, "one\n")
        self.run_git(self.repo, "add", "-N", "--", name)
        self.assertEqual(numstat_since(self.repo, base, ["src/main/java"]), [(1, 0, name)])
        tabbed = "src/main/java/org/example/app/codec/Key" + chr(9) + "Parser.java"
        try:
            self.write(self.repo, tabbed, "one\ntwo\n")
        except OSError:
            self.skipTest("the file system takes no tab in a file name")
        self.run_git(self.repo, "add", "-N", "--", tabbed)
        self.assertEqual(sorted(numstat_since(self.repo, base, ["src/main/java"])), [(1, 0, name), (2, 0, tabbed)])

    def test_pathspec_variables_change_nothing(self):
        for path in (ENGINE, GLOB_FOLDER_FILE, *GLOB_SIBLINGS):
            self.write(self.repo, path, "one\n")
        base = self.commit_all(self.repo, "base")
        for path in (ENGINE, GLOB_FOLDER_FILE, *GLOB_SIBLINGS):
            self.write(self.repo, path, "edited\n")
        for variable in PathspecVariableTest.VARIABLES:
            with self.subTest(variable=variable), mock.patch.dict(os.environ, {variable: "1"}):
                self.assertEqual(numstat_since(self.repo, base, [GLOB_FOLDER]), [(1, 1, GLOB_FOLDER_FILE)])
                self.assertIn((1, 1, ENGINE), numstat_since(self.repo, base, ["src/main/java"]))

    def test_malformed_record_is_a_report_error(self):
        digit = chr(0x0663)  # ARABIC-INDIC DIGIT THREE: str.isdigit() takes it, int() too
        malformed = (
            f"1\t2\t{ENGINE}\0no tabs\0", f"one\ttwo\t{ENGINE}\0", "1\t2\0", f"-1\t2\t{ENGINE}\0",
            f"1_0\t2\t{ENGINE}\0", f"1\t+1\t{ENGINE}\0", f"{digit}\t2\t{ENGINE}\0", "1\t2\t\0", f"1\t--\t{ENGINE}\0",
            # more digits than int() converts by default (4300), and one more than a count may have
            "9" * 5000 + f"\t2\t{ENGINE}\0", f"1\t{'1' * 19}\t{ENGINE}\0",
        )  # fmt: skip
        for out in malformed:
            with self.subTest(out=out), mock.patch("muster.gitio._literal_git", return_value=out):
                with self.assertRaises(ReportError) as caught:
                    numstat_since(self.repo, "HEAD", ["src/main/java"])
                self.assertTrue(str(caught.exception).startswith("git diff --numstat gave an unexpected record: "))

    def test_record_keeps_the_tabs_of_its_path(self):
        out = f"1\t2\t{ENGINE}\0-\t-\tsrc/main/java/odd\tname.java\0"
        with mock.patch("muster.gitio._literal_git", return_value=out):
            found = numstat_since(self.repo, "HEAD", ["src/main/java"])
        self.assertEqual(found, [(1, 2, ENGINE), (None, None, "src/main/java/odd\tname.java")])


class BinaryCountsSinceTest(ChangesRepoCase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()

    def test_file_marked_as_no_diff(self):
        self.write(self.repo, "src/main/java/.gitattributes", "*.java -diff\n")
        self.write(self.repo, ENGINE, "one\ntwo\nthree\nfour\n")
        base = self.commit_all(self.repo, "base")
        self.write(self.repo, ENGINE, "one\nedited\nthree\nfour\nfive\nsix\n")
        self.assertEqual(numstat_since(self.repo, base, ["src/main/java"]), [(None, None, ENGINE)])
        self.assertEqual(binary_counts_since(self.repo, base, ENGINE), (3, 1))

    def test_file_with_a_nul_byte(self):
        self.write(self.repo, TOKEN, "one\ntwo\nthree\n")
        base = self.commit_all(self.repo, "base")
        (self.repo / TOKEN).write_bytes(b"one\nt\0wo\n")
        self.assertEqual(binary_counts_since(self.repo, base, TOKEN), (1, 2))

    def test_deleted_file(self):
        self.write(self.repo, TOKEN, "one\0\ntwo\nthree\n")
        base = self.commit_all(self.repo, "base")
        (self.repo / TOKEN).unlink()
        self.assertEqual(binary_counts_since(self.repo, base, TOKEN), (0, 3))

    def test_path_is_literal_and_relative_to_profile_root(self):
        profile_root = self.repo / "app"
        self.write(profile_root, GLOB_FOLDER_FILE, "one\0\n")
        self.write(profile_root, "src/main/java/org/example/app/ac/Token.java", "one\0\n")
        base = self.commit_all(self.repo, "base")
        self.write(profile_root, GLOB_FOLDER_FILE, "one\0\ntwo\n")
        self.write(profile_root, "src/main/java/org/example/app/ac/Token.java", "edited\0\nmore\nlines\n")
        self.assertEqual(binary_counts_since(profile_root, base, GLOB_FOLDER_FILE), (1, 0))
        with mock.patch.dict(os.environ, {"GIT_GLOB_PATHSPECS": "1"}):
            self.assertEqual(binary_counts_since(profile_root, base, GLOB_FOLDER_FILE), (1, 0))

    def test_file_replaced_by_a_folder_of_the_same_name(self):
        self.write(self.repo, TOKEN, "one\0\ntwo\n")
        base = self.commit_all(self.repo, "base")
        (self.repo / TOKEN).unlink()
        self.write(self.repo, TOKEN + "/Inner.java", "a\0\nb\nc\n")
        self.assertEqual(binary_counts_since(self.repo, base, TOKEN), (0, 2))  # Inner.java untracked
        self.run_git(self.repo, "add", "-A")
        self.assertEqual(binary_counts_since(self.repo, base, TOKEN), (0, 2))  # Inner.java tracked

    def test_context_lines_from_the_environment_are_not_counted(self):
        self.write(self.repo, ENGINE, "one\0\ntwo\nthree\nfour\nfive\n")
        base = self.commit_all(self.repo, "base")
        self.write(self.repo, ENGINE, "one\0\ntwo\nedited\nfour\nfive\nsix\n")
        self.assertEqual(binary_counts_since(self.repo, base, ENGINE), (2, 1))
        with mock.patch.dict(os.environ, {"GIT_DIFF_OPTS": "--unified=3"}):
            self.assertEqual(binary_counts_since(self.repo, base, ENGINE), (2, 1))

    def test_changed_lines_that_look_like_file_headers(self):
        self.write(self.repo, ENGINE, "one\0\n-- a/x\n++ b/x\n")
        base = self.commit_all(self.repo, "base")
        self.write(self.repo, ENGINE, "one\0\n++ b/y\n-- a/y\n")
        self.assertEqual(binary_counts_since(self.repo, base, ENGINE), (2, 2))

    def test_path_with_a_space_or_non_ascii_characters(self):
        for name in ("Key Parser.java", "Key" + chr(0x00E9) + "Parser.java"):
            path = "src/main/java/org/example/app/codec/" + name
            with self.subTest(name=name):
                self.write(self.repo, path, "one\0\ntwo\n")
                base = self.commit_all(self.repo, "base")
                self.write(self.repo, path, "one\0\nedited\nthree\n")
                self.assertEqual(binary_counts_since(self.repo, base, path), (2, 1))

    def test_link_replaced_by_a_binary_file(self):
        link = self.repo / TOKEN
        link.parent.mkdir(parents=True)
        try:
            os.symlink("Session.java", link)
        except (OSError, NotImplementedError):
            self.skipTest("cannot create a symbolic link here")
        base = self.commit_all(self.repo, "base")
        link.unlink()
        link.write_bytes(b"one\0\ntwo\nthree\n")
        # Two patches of the one path: the link's target deleted, the file's lines added.
        self.assertEqual(binary_counts_since(self.repo, base, TOKEN), (3, 1))


class TrailerValuesTest(GitRepoCase):
    """The values of one trailer key since a base, as git's trailer parser reads them."""

    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.base = self.commit(self.repo, "first")

    def commit_message(self, message: str) -> str:
        """An empty commit with `message`, given through a file outside the repository."""
        message_file = self.root / "message.txt"
        message_file.write_bytes(message.encode("ascii"))
        self.run_git(self.repo, "commit", "-q", "--allow-empty", "-F", str(message_file))
        return self.run_git(self.repo, "rev-parse", "HEAD")

    def test_values_in_the_order_of_the_commits(self):
        self.commit_message("Add the parser\n\nWhy it is needed.\n\nTest-Budget: a table of parser cases\nRefs: #12\n")
        self.commit_message("Tidy the parser\n\nRefs: #12\n")
        self.commit_message("Add the printer\n\ntest-budget: the printer has many shapes\nRefs: #12\n")
        values = trailer_values(self.repo, self.base, "HEAD", "Test-Budget")
        self.assertEqual(values, ["a table of parser cases", "the printer has many shapes"])

    def test_trailers_of_one_commit(self):
        cases = [
            ("two of the key", "Test-Budget: first reason\nRefs: #12\nTest-Budget: second reason\n",
             ["first reason", "second reason"]),
            ("a folded value", "Test-Budget: a reason that goes\n  on over two lines\nRefs: #12\n",
             ["a reason that goes on over two lines"]),
            ("an empty value", "Test-Budget:\nRefs: #12\nTest-Budget:   \n", []),
            ("not the last paragraph", "Test-Budget: too early\nRefs: #12\n\nA closing paragraph.\n", []),
        ]  # fmt: skip
        for case, trailers, expected in cases:
            with self.subTest(case=case):
                before = self.run_git(self.repo, "rev-parse", "HEAD")
                head = self.commit_message("Change the parser\n\nWhy it is needed.\n\n" + trailers)
                self.assertEqual(trailer_values(self.repo, before, head, "Test-Budget"), expected)

    def test_show_signature_of_the_repository_changes_nothing(self):
        self.commit_message("Add the parser\n\nTest-Budget: a table of parser cases\nRefs: #12\n")
        self.run_git(self.repo, "config", "log.showSignature", "true")
        self.assertEqual(trailer_values(self.repo, self.base, "HEAD", "Test-Budget"), ["a table of parser cases"])

    def test_log_output_encoding_of_the_repository_changes_nothing(self):
        self.commit_message("Add the reader\n\nTest-Budget: covers the reader\nRefs: #12\n")
        self.run_git(self.repo, "config", "i18n.logOutputEncoding", "UTF-16LE")
        self.assertEqual(trailer_values(self.repo, self.base, "HEAD", "Test-Budget"), ["covers the reader"])

    def test_no_commit_since_the_base(self):
        self.assertEqual(trailer_values(self.repo, self.base, self.base, "Test-Budget"), [])

    def test_git_failure_is_a_report_error(self):
        with self.assertRaises(ReportError):
            trailer_values(self.repo, self.base, "no-such-ref", "Test-Budget")

    def test_git_without_trailer_keys_is_a_report_error(self):
        record = chr(0) + "%(trailers:key=Test-Budget,valueonly,unfold)\n"
        for commits in (1, 2):
            with self.subTest(commits=commits), mock.patch("muster.gitio.git", return_value=record * commits):
                with self.assertRaises(ReportError) as caught:
                    trailer_values(self.repo, self.base, "HEAD", "Test-Budget")
                message = "git log does not support trailer keys (git 2.22 or newer is needed)"
                self.assertEqual(str(caught.exception), message)

    def test_value_that_names_the_placeholder_is_a_value(self):
        self.commit_message("Add the reader\n\nTest-Budget: covers the %(trailers:key=...) reader\nRefs: #12\n")
        values = trailer_values(self.repo, self.base, "HEAD", "Test-Budget")
        self.assertEqual(values, ["covers the %(trailers:key=...) reader"])
        stand_in = chr(0) + "covers the %(trailers:key=Test-Budget,valueonly,unfold) reader\n"
        with mock.patch("muster.gitio.git", return_value=stand_in):
            values = trailer_values(self.repo, self.base, "HEAD", "Test-Budget")
        self.assertEqual(values, ["covers the %(trailers:key=Test-Budget,valueonly,unfold) reader"])


LINK = "src/main/java/org/example/app/auth/TokenLink.java"
VENDOR = "src/main/java/org/example/app/vendor"


def lines_of(word: str) -> str:
    """Ten lines that no other word shares."""
    return "".join(f"{word} line {number}\n" for number in range(1, 11))


class TreeRepoCase(ChangesRepoCase):
    """A repository whose commits may also hold link and submodule entries."""

    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()

    def add_entry(self, mode: str, oid: str, path: str):
        """Stage an entry of `mode` without the work tree: no symbolic link or submodule is made."""
        self.run_git(self.repo, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}")

    def object_id(self, revision: str) -> str:
        return self.run_git(self.repo, "rev-parse", revision)


class BlobAtTest(TreeRepoCase):
    ENGINE_BYTES = b"one\r\ntwo \xff\xfe\n"
    TOKEN_BYTES = b"#!/bin/sh\nexit 0\n"

    def setUp(self):
        super().setUp()
        for path, data in ((ENGINE, self.ENGINE_BYTES), (TOKEN, self.TOKEN_BYTES)):
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_bytes(data)
        self.run_git(self.repo, "add", "-A")
        self.run_git(self.repo, "update-index", "--chmod=+x", TOKEN)
        self.base = self.commit(self.repo, "base")

    def test_regular_and_executable_files_as_stored(self):
        self.assertTrue(self.run_git(self.repo, "ls-tree", self.base, "--", TOKEN).startswith("100755 "))
        self.assertEqual(blob_at(self.repo, self.base, ENGINE), self.ENGINE_BYTES)
        self.assertEqual(blob_at(self.repo, self.base, TOKEN), self.TOKEN_BYTES)

    def test_absent_path_or_a_folder_of_another_spelling(self):
        for path in (KEY_PARSER, ENGINE.replace("/billing/", "/Billing/")):
            with self.subTest(path=path):
                self.assertIsNone(blob_at(self.repo, self.base, path))

    def test_link_folder_and_submodule_are_report_errors(self):
        self.add_entry("120000", self.object_id(f"{self.base}:{ENGINE}"), LINK)
        self.add_entry("160000", self.base, VENDOR)
        head = self.commit(self.repo, "entries")
        for path in (LINK, VENDOR, ENGINE.rpartition("/")[0]):
            with self.subTest(path=path), self.assertRaises(ReportError) as caught:
                blob_at(self.repo, head, path)
            self.assertEqual(str(caught.exception), f"{path} is not a regular file at the merge base")

    def test_unknown_commit_is_a_report_error(self):
        for commit in ("no-such-branch", "1" * 40):
            with self.subTest(commit=commit), self.assertRaises(ReportError):
                blob_at(self.repo, commit, ENGINE)

    def test_unexpected_tree_record_is_a_report_error(self):
        for out in (b"100644 blob\t" + ENGINE.encode() + b"\0", b"100644 blob 12ab\t\0", b"10064 blob 12ab\tOne.java\0"):
            with self.subTest(out=out), mock.patch("muster.gitio._literal_git_bytes", return_value=out):
                with self.assertRaises(ReportError) as caught:
                    blob_at(self.repo, self.base, ENGINE)
                self.assertTrue(str(caught.exception).startswith("git ls-tree gave an unexpected record: "))

    def test_name_that_is_not_utf8(self):
        if os.name == "nt":
            self.skipTest("a Windows file name is Unicode")
        name = os.fsdecode(b"Key" + bytes([0xFF]) + b".java")
        try:
            (self.repo / name).write_bytes(b"one\n")
        except OSError:  # a file system that takes only UTF-8 names (APFS, say)
            self.skipTest("the file system refuses the name")
        self.run_git(self.repo, "add", "-A")
        head = self.commit(self.repo, "odd name")
        self.assertEqual(blob_at(self.repo, head, name), b"one\n")
        self.assertEqual(blob_ids(self.repo, [name]), {name: self.object_id(f"{head}:{name}")})

    def test_path_relative_to_a_subfolder(self):
        self.write(self.repo / "app", ENGINE, "inner\n")
        head = self.commit_all(self.repo, "inner")
        self.assertEqual(blob_at(self.repo / "app", head, ENGINE), b"inner\n")
        self.assertEqual(blob_at(self.repo, head, ENGINE), self.ENGINE_BYTES)
        self.assertIsNone(blob_at(self.repo / "app", head, TOKEN))


class TreeFilesTest(TreeRepoCase):
    def test_regular_files_under_the_folders_relative_to_a_subfolder(self):
        first = self.commit(self.repo, "first")
        app = self.repo / "app"
        for path in (ENGINE, TOKEN, TOKEN_CHECK, "docs/notes.txt"):
            self.write(app, path, f"{path}\n")
        self.write(self.repo, DISPATCHER, "outside the subfolder\n")
        self.run_git(self.repo, "add", "-A")
        self.run_git(self.repo, "update-index", "--chmod=+x", f"app/{TOKEN}")
        self.add_entry("120000", self.object_id(f":app/{ENGINE}"), f"app/{LINK}")
        self.add_entry("160000", first, f"app/{VENDOR}")
        head = self.commit(self.repo, "files")
        expected = {path: self.object_id(f"{head}:app/{path}") for path in (ENGINE, TOKEN, TOKEN_CHECK)}
        self.assertEqual(tree_files(app, head, ["src/main/java", "src/test/java"]), expected)

    def test_glob_characters_in_folder_match_literally(self):
        for path in (GLOB_FOLDER_FILE, *GLOB_SIBLINGS):
            self.write(self.repo, path, "one\n")
        head = self.commit_all(self.repo, "base")
        self.assertEqual(list(tree_files(self.repo, head, [GLOB_FOLDER])), [GLOB_FOLDER_FILE])

    def test_only_entries_below_a_folder(self):
        for path in (ENGINE, TOKEN, TOKEN_CHECK):
            self.write(self.repo, path, f"{path}\n")
        head = self.commit_all(self.repo, "base")
        ids = {path: self.object_id(f"{head}:{path}") for path in (ENGINE, TOKEN, TOKEN_CHECK)}
        billing = ENGINE.split("/internal/")[0]
        self.assertEqual(tree_files(self.repo, head, [TOKEN, billing + "/"]), {ENGINE: ids[ENGINE]})
        self.assertEqual(tree_files(self.repo, head, [TOKEN]), {})
        root = {path: oid for path, oid in tree_files(self.repo, head, ["."]).items() if path in ids}
        self.assertEqual(root, ids)


class RenamesSinceTest(TreeRepoCase):
    def test_moved_edited_and_rewritten_files(self):
        moved = ENGINE.replace("Engine", "Kernel")
        edited = TOKEN.replace("Token", "Session")
        rewritten = KEY_PARSER.replace("KeyParser", "KeyReader")
        for path in (ENGINE, TOKEN, KEY_PARSER):
            self.write(self.repo, path, lines_of(path))
        base = self.commit_all(self.repo, "base")
        for old, new in ((ENGINE, moved), (TOKEN, edited), (KEY_PARSER, rewritten)):
            self.run_git(self.repo, "mv", old, new)
        self.write(self.repo, edited, lines_of(TOKEN).replace("line 5\n", "line five\n"))
        self.write(self.repo, rewritten, lines_of("rewritten"))
        self.assertEqual(renames_since(self.repo, base, ["src/main/java"]), {moved: ENGINE, edited: TOKEN})

    def test_copy_is_not_a_rename(self):
        self.run_git(self.repo, "config", "--local", "diff.renames", "copies")
        self.write(self.repo, TOKEN, lines_of("token"))
        base = self.commit_all(self.repo, "base")
        self.write(self.repo, KEY_PARSER, lines_of("token"))
        self.run_git(self.repo, "add", "-A")
        self.assertEqual(renames_since(self.repo, base, ["src/main/java"]), {})
        out = "C075\0app/One.java\0app/Two.java\0R100\0app/Old.java\0app/New.java\0M\0app/Six.java\0D\0app/Ten.java\0"
        with mock.patch("muster.gitio._literal_git", return_value=out):
            self.assertEqual(renames_since(self.repo, base, ["app"]), {"app/New.java": "app/Old.java"})

    def test_names_with_a_space_a_tab_and_non_ascii_characters(self):
        folder = "src/main/java/org/example/app/codec/"
        moves = {
            folder + "Key Parser.java": folder + "Key Reader.java",
            folder + "Key" + chr(0x00E9) + ".java": folder + "Key" + chr(0x4E2D) + ".java",
        }
        tabbed_old, tabbed_new = folder + "Signer.java", folder + "Sign" + chr(9) + "er.java"
        for path in (*moves, tabbed_old):
            self.write(self.repo, path, lines_of(path))
        base = self.commit_all(self.repo, "base")
        for old, new in moves.items():
            self.run_git(self.repo, "mv", "--", old, new)
        expected = {new: old for old, new in moves.items()}
        self.assertEqual(renames_since(self.repo, base, ["src/main/java"]), expected)
        try:
            (self.repo / tabbed_old).rename(self.repo / tabbed_new)
        except OSError:
            self.skipTest("the file system takes no tab in a file name")
        self.run_git(self.repo, "add", "-A")
        self.assertEqual(renames_since(self.repo, base, ["src/main/java"]), {**expected, tabbed_new: tabbed_old})

    def test_paths_relative_to_a_subfolder(self):
        app = self.repo / "app"
        self.write(app, ENGINE, lines_of("engine"))
        self.write(self.repo, DISPATCHER, lines_of("dispatcher"))
        base = self.commit_all(self.repo, "base")
        moved = ENGINE.replace("Engine", "Kernel")
        self.run_git(self.repo, "mv", f"app/{ENGINE}", f"app/{moved}")
        self.run_git(self.repo, "mv", DISPATCHER, DISPATCHER.replace("Dispatcher", "Router"))
        self.assertEqual(renames_since(app, base, ["src/main/java"]), {moved: ENGINE})

    def test_unexpected_record_is_a_report_error(self):
        malformed = (
            "Q\0app/One.java\0", f"R{100}\0app/One.java\0", "R\0app/One.java\0app/Two.java\0",
            "R1000\0app/One.java\0app/Two.java\0", "M\0", "M\0\0", "MM\0app/One.java\0",
        )  # fmt: skip
        for out in malformed:
            with self.subTest(out=out), mock.patch("muster.gitio._literal_git", return_value=out):
                with self.assertRaises(ReportError) as caught:
                    renames_since(self.repo, "HEAD", ["app"])
                self.assertTrue(str(caught.exception).startswith("git diff --name-status gave an unexpected record: "))


class BlobIdsTest(TreeRepoCase):
    def test_untracked_copy_gets_the_id_of_the_committed_file(self):
        self.write(self.repo, ENGINE, "one\ntwo\n")
        base = self.commit_all(self.repo, "base")
        self.write(self.repo, KEY_PARSER, "one\ntwo\n")
        self.assertEqual(blob_ids(self.repo, [KEY_PARSER]), {KEY_PARSER: self.object_id(f"{base}:{ENGINE}")})

    def test_crlf_copy_under_text_auto_from_a_subfolder(self):
        app = self.repo / "app"
        self.write(self.repo, ".gitattributes", "* text=auto\n")
        self.write(app, ENGINE, "one\ntwo\n")
        base = self.commit_all(self.repo, "base")
        self.write(app, KEY_PARSER, "one\r\ntwo\r\n")
        self.write(app, TOKEN, "one\ntwo\n")
        expected = self.object_id(f"{base}:app/{ENGINE}")
        self.assertEqual(blob_ids(app, [KEY_PARSER, TOKEN]), {KEY_PARSER: expected, TOKEN: expected})

    def test_names_with_a_space_a_quote_and_line_breaks(self):
        self.write(self.repo, ENGINE, "same\n")
        base = self.commit_all(self.repo, "base")
        names = []
        # A quote, a line feed and a carriage return are no file name characters on Windows.
        for name in ("Key Parser.java", '"Quoted.java', "Line" + chr(10) + "Feed.java", "Carriage" + chr(13) + ".java"):
            try:
                self.write(self.repo, name, "same\n")
            except OSError:
                continue
            names.append(name)
        self.assertIn("Key Parser.java", names)
        expected = self.object_id(f"{base}:{ENGINE}")
        self.assertEqual(blob_ids(self.repo, names), dict.fromkeys(names, expected))

    def test_from_a_subfolder_whose_name_is_not_utf8(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("a Linux file name keeps any byte")
        folder = self.repo / os.fsdecode(b"app" + bytes([0xFF]))
        try:
            self.write(folder, "One.java", "one\n")
        except OSError:  # a file system that takes only UTF-8 names
            self.skipTest("the file system refuses the name")
        head = self.commit_all(self.repo, "odd folder")
        expected = self.object_id(f"{head}:{folder.name}/One.java")
        self.assertEqual(blob_ids(folder, ["One.java"]), {"One.java": expected})

    def test_count_of_object_ids_must_match(self):
        with mock.patch("muster.gitio._literal_git_bytes", side_effect=[b"\n", b"1234abcd\n"]):
            with self.assertRaises(ReportError):
                blob_ids(self.repo, ["One.java", "Two.java"])


class GitNotRunnableTest(GitRepoCase):
    def test_tree_readers_give_the_reason_of_the_os_error(self):
        calls = [
            ("git ls-tree", lambda: blob_at(self.root, "HEAD", ENGINE)),
            ("git ls-tree", lambda: tree_files(self.root, "HEAD", ["src/main/java"])),
            ("git diff", lambda: renames_since(self.root, "HEAD", ["src/main/java"])),
            ("git hash-object", lambda: blob_ids(self.root, [ENGINE])),
        ]
        error = FileNotFoundError(2, "synthetic reason")
        for name, call in calls:
            with self.subTest(helper=name), mock.patch("muster.gitio.subprocess.run", side_effect=error):
                with self.assertRaises(ReportError) as caught:
                    call()
                self.assertEqual(str(caught.exception), f"{name} could not run: synthetic reason")

    def test_os_error_becomes_report_error(self):
        calls = {
            "diff_since": lambda: diff_since(self.root, "HEAD", ["src/main/java"]),
            "untracked_under": lambda: untracked_under(self.root, ["src/main/java"]),
        }
        for name, call in calls.items():
            with self.subTest(helper=name), mock.patch("muster.gitio.subprocess.run", side_effect=FileNotFoundError):
                with self.assertRaises(ReportError):
                    call()

    def test_message_gives_the_reason_of_the_os_error(self):
        calls = {
            "git diff": lambda: diff_since(self.root, "HEAD", ["src/main/java"]),
            "git ls-files": lambda: untracked_under(self.root, ["src/main/java"]),
        }
        error = FileNotFoundError(2, "synthetic reason")
        for name, call in calls.items():
            with self.subTest(helper=name), mock.patch("muster.gitio.subprocess.run", side_effect=error):
                with self.assertRaises(ReportError) as caught:
                    call()
                self.assertEqual(str(caught.exception), f"{name} could not run: synthetic reason")

    def test_line_count_helpers_give_the_reason_of_the_os_error(self):
        calls = {
            "numstat_since": lambda: numstat_since(self.root, "HEAD", ["src/main/java"]),
            "binary_counts_since": lambda: binary_counts_since(self.root, "HEAD", ENGINE),
        }
        error = FileNotFoundError(2, "synthetic reason")
        for name, call in calls.items():
            with self.subTest(helper=name), mock.patch("muster.gitio.subprocess.run", side_effect=error):
                with self.assertRaises(ReportError) as caught:
                    call()
                self.assertEqual(str(caught.exception), "git diff could not run: synthetic reason")

    def test_trailer_values_gives_the_reason_of_the_os_error(self):
        error = FileNotFoundError(2, "synthetic reason")
        with mock.patch("muster.gitio.subprocess.run", side_effect=error), self.assertRaises(ReportError) as caught:
            trailer_values(self.root, "HEAD~1", "HEAD", "Test-Budget")
        self.assertEqual(str(caught.exception), "git log could not run: synthetic reason")

    def test_missing_folder_becomes_report_error(self):
        gone = self.root / "gone"
        with self.assertRaises(ReportError):
            diff_since(gone, "HEAD", ["src/main/java"])
        with self.assertRaises(ReportError):
            untracked_under(gone, ["src/main/java"])


if __name__ == "__main__":
    unittest.main()
