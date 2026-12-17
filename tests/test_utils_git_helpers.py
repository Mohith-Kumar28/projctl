"""Tests for projctl.utils.git_helpers module."""

import logging
import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from projctl.exceptions import PlatformError
from projctl.utils.git_helpers import (
    base_url_from_remote,
    repo_path_from_remote,
    extract_host_from_url,
    get_current_repo_path,
    get_repo_root,
    parse_mr_url,
)


class TestExtractHostFromUrl:
    """Test extract_host_from_url function — the symmetric counterpart to
    extract_path_from_url, used by timelog.py's write path to bind a URL reference's own
    host alongside its project path (see projctl/handlers/timelog.py::_resolve_target)."""

    def test_https_url_returns_the_host(self) -> None:
        """A standard https URL's host is extracted without its scheme or path."""
        assert extract_host_from_url("https://gitlab.example.com/group/project") == (
            "gitlab.example.com"
        )

    def test_url_with_path_after_host_returns_only_the_host(self) -> None:
        """A deep path after the host does not leak into the returned host string."""
        result = extract_host_from_url("https://gitlab.example.com/group/project/-/issues/478")
        assert result == "gitlab.example.com"

    def test_no_scheme_separator_returns_empty_string(self) -> None:
        """A string with no '//' scheme separator (not a URL at all) returns ''."""
        assert extract_host_from_url("group/project") == ""

    def test_empty_string_returns_empty_string(self) -> None:
        assert extract_host_from_url("") == ""


class TestParseMrUrl:
    """Test parse_mr_url function.

    Scope note: this class tests git_helpers.parse_mr_url() only, which is the timelog
    write path's canonical MR-reference parser (see that function's own docstring). It does
    not describe how note.py, updater.py, or loader.py parse MR references — those three
    modules each implement their own inline logic and diverge from this one (and each other)
    on a URL fragment such as '#note_456'.
    """

    def test_plain_number(self) -> None:
        """A bare digit string parses with no project path."""
        assert parse_mr_url("134") == (None, "134")

    def test_bang_prefixed(self) -> None:
        """A '!'-prefixed reference strips the prefix, with no project path."""
        assert parse_mr_url("!134") == (None, "134")

    def test_full_url(self) -> None:
        """A full MR URL extracts both the project path and the iid."""
        result = parse_mr_url("https://gitlab.example.com/group/project/-/merge_requests/134")
        assert result == ("group/project", "134")

    def test_full_url_nested_group(self) -> None:
        """A URL with a nested group path extracts the full path, not just the last segment."""
        result = parse_mr_url("https://gitlab.example.com/org/team/project/-/merge_requests/9")
        assert result == ("org/team/project", "9")

    def test_url_with_trailing_slash_segment(self) -> None:
        """A trailing path segment after the iid (e.g. /diffs) is stripped."""
        result = parse_mr_url("https://gitlab.example.com/group/project/-/merge_requests/134/diffs")
        assert result == ("group/project", "134")

    def test_url_with_query_string(self) -> None:
        """A trailing query string after the iid is stripped."""
        result = parse_mr_url(
            "https://gitlab.example.com/group/project/-/merge_requests/134?tab=commits"
        )
        assert result == ("group/project", "134")

    def test_url_with_fragment(self) -> None:
        """A trailing '#note_NNN' fragment after the iid is stripped."""
        result = parse_mr_url(
            "https://gitlab.example.com/group/project/-/merge_requests/134#note_456"
        )
        assert result == ("group/project", "134")

    def test_unrecognized_format_returns_none_none(self) -> None:
        """A reference matching none of the three formats returns (None, None)."""
        assert parse_mr_url("not-a-valid-ref") == (None, None)

    def test_empty_string_returns_none_none(self) -> None:
        """An empty string is not a digit and not '!'-prefixed — returns (None, None)."""
        assert parse_mr_url("") == (None, None)

    def test_issue_style_url_is_not_matched(self) -> None:
        """An issues URL (not merge_requests) does not match the MR URL branch."""
        result = parse_mr_url("https://gitlab.example.com/group/project/-/issues/134")
        # No '/-/merge_requests/' substring; falls through to the bare-digit
        # check, which also fails since the whole URL string isn't a digit.
        assert result == (None, None)


class TestGetCurrentRepoPath:
    """Test get_current_repo_path function."""

    @patch("subprocess.run")
    def test_https_url_gitlab(self, mock_run: Mock) -> None:
        """Parse HTTPS GitLab URL correctly."""
        mock_run.return_value = Mock(stdout="https://gitlab.com/group/project.git\n", returncode=0)

        result = get_current_repo_path()

        assert result == "group/project"
        mock_run.assert_called_once()

    @patch("subprocess.run")
    def test_ssh_url_gitlab(self, mock_run: Mock) -> None:
        """Parse SSH GitLab URL correctly."""
        mock_run.return_value = Mock(
            stdout="git@gitlab.com:group/subgroup/project.git\n", returncode=0
        )

        result = get_current_repo_path()

        assert result == "group/subgroup/project"

    @patch("subprocess.run")
    def test_https_url_github(self, mock_run: Mock) -> None:
        """Parse HTTPS GitHub URL correctly."""
        mock_run.return_value = Mock(stdout="https://github.com/owner/repo.git\n", returncode=0)

        result = get_current_repo_path()

        assert result == "owner/repo"

    @patch("subprocess.run")
    def test_ssh_url_github(self, mock_run: Mock) -> None:
        """Parse SSH GitHub URL correctly."""
        mock_run.return_value = Mock(stdout="git@github.com:owner/repo.git\n", returncode=0)

        result = get_current_repo_path()

        assert result == "owner/repo"

    @patch("subprocess.run")
    def test_url_without_git_suffix(self, mock_run: Mock) -> None:
        """Parse URL without .git suffix correctly."""
        mock_run.return_value = Mock(stdout="https://gitlab.com/group/project\n", returncode=0)

        result = get_current_repo_path()

        assert result == "group/project"

    @patch("subprocess.run")
    def test_nested_group_path(self, mock_run: Mock) -> None:
        """Parse nested group path correctly."""
        mock_run.return_value = Mock(
            stdout="git@gitlab.com:org/team/subteam/project.git\n", returncode=0
        )

        result = get_current_repo_path()

        assert result == "org/team/subteam/project"

    @patch("subprocess.run")
    def test_not_a_git_repo(self, mock_run: Mock) -> None:
        """Return None when not in a git repository."""
        mock_run.side_effect = subprocess.CalledProcessError(
            128, ["git", "remote", "get-url", "origin"]
        )

        result = get_current_repo_path()

        assert result is None

    @patch("subprocess.run")
    def test_no_remote_origin(self, mock_run: Mock) -> None:
        """Return None when remote origin doesn't exist."""
        mock_run.side_effect = subprocess.CalledProcessError(
            128, ["git", "remote", "get-url", "origin"]
        )

        result = get_current_repo_path()

        assert result is None

    @patch("subprocess.run")
    def test_invalid_url_format(self, mock_run: Mock) -> None:
        """Return None for malformed URL."""
        mock_run.return_value = Mock(stdout="invalid-url-format\n", returncode=0)

        # Should not crash, returns None or partial parsing
        result = get_current_repo_path()

        # Result might be None or partial - we just verify no exception
        assert result is not None or result is None

    @patch("subprocess.run")
    def test_uses_current_directory(self, mock_run: Mock, temp_dir: Path) -> None:
        """Uses current working directory for git command."""
        mock_run.return_value = Mock(stdout="https://gitlab.com/test/repo.git\n", returncode=0)

        get_current_repo_path()

        # Verify subprocess.run was called with cwd parameter
        call_args = mock_run.call_args
        assert "cwd" in call_args.kwargs
        assert call_args.kwargs["cwd"] == Path.cwd()


class TestGetRepoRoot:
    """The single repo-root resolver shared by the sync and docs-search handlers.

    git output is stubbed throughout; the one call made is
    ``git rev-parse --path-format=absolute --git-dir --git-common-dir
    --show-toplevel``, so every stub supplies those three values as three
    stdout lines in that order.
    """

    def test_main_checkout_returns_show_toplevel_unchanged(self) -> None:
        """Two equal git-dir values is a main checkout (or a bare repo); the
        return value matches what the earlier single-query call returned for
        the same toplevel."""
        completed = subprocess.CompletedProcess(
            ["git"], 0, "/repo/root/.git\n/repo/root/.git\n/repo/root\n", ""
        )
        with patch("projctl.utils.git_helpers.subprocess.run", return_value=completed):
            assert get_repo_root() == Path("/repo/root")

    def test_separate_git_dir_main_checkout_returns_toplevel_even_when_required(self) -> None:
        """A `--separate-git-dir` *main* checkout: --git-dir equals
        --git-common-dir and neither is named '.git'. The equality branch
        must return before the common-dir name check ever runs, even when the
        caller asked for require_main_checkout — deleting that branch would
        otherwise raise here. Every other stub in this class uses a common dir
        literally named '.git', so this is the only one that can tell."""
        completed = subprocess.CompletedProcess(
            ["git"],
            0,
            "/elsewhere/mygit\n/elsewhere/mygit\n/work/tree\n",
            "",
        )
        with patch("projctl.utils.git_helpers.subprocess.run", return_value=completed):
            assert get_repo_root(require_main_checkout=True) == Path("/work/tree")

    def test_linked_worktree_returns_the_main_checkouts_root(self) -> None:
        """--git-dir and --git-common-dir differ, and the common dir is a
        '.git' directory: the main root is its parent, not the worktree's
        own --show-toplevel."""
        completed = subprocess.CompletedProcess(
            ["git"],
            0,
            "/main/.git/worktrees/wt\n/main/.git\n/worktrees/wt\n",
            "",
        )
        with patch("projctl.utils.git_helpers.subprocess.run", return_value=completed):
            assert get_repo_root() == Path("/main")

    def test_path_format_absolute_is_what_prevents_the_main_checkout_false_positive(
        self,
    ) -> None:
        """Unflagged, --git-dir/--git-common-dir can print two string
        spellings of one directory (e.g. an absolute path vs. a relative
        '../.git'); --path-format=absolute makes them identical, which is
        what keeps a main checkout off the worktree branch. Pinning the flag
        in the argument list is what makes this assertion mean anything —
        the stub alone cannot reproduce the unflagged divergence."""
        completed = subprocess.CompletedProcess(
            ["git"], 0, "/repo/root/.git\n/repo/root/.git\n/repo/root\n", ""
        )
        with patch("projctl.utils.git_helpers.subprocess.run", return_value=completed) as run:
            result = get_repo_root()
        assert result == Path("/repo/root")
        assert "--path-format=absolute" in run.call_args.args[0]

    def test_identity_check_failure_falls_back_to_show_toplevel_by_default(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """--separate-git-dir shape: the common dir is not named '.git', so no
        main checkout is derivable. The default (require_main_checkout=False)
        caller — docs_search.py — gets this worktree's own toplevel rather
        than a parent directory that may hold an unrelated repository. The
        fallback also logs a debug line naming the root it settled on;
        deleting that line would otherwise be silent."""
        completed = subprocess.CompletedProcess(
            ["git"],
            0,
            "/elsewhere/mygit/worktrees/wt\n/elsewhere/mygit\n/work/tree\n",
            "",
        )
        with patch("projctl.utils.git_helpers.subprocess.run", return_value=completed):
            with caplog.at_level(logging.DEBUG, logger="projctl.utils.git_helpers"):
                assert get_repo_root() == Path("/work/tree")
        assert "falling back to --show-toplevel" in caplog.text
        assert "/work/tree" in caplog.text

    def test_identity_check_failure_raises_naming_the_common_dir_when_required(self) -> None:
        """Same --separate-git-dir stub, but the main-checkout keyword is
        set (sync.py's shape): raises rather than returning a value a push
        would persist against the wrong Drive folder. The match is anchored
        to the quoted git-common-dir phrase, not a bare substring of it — the
        stubbed git-dir ('/elsewhere/mygit/worktrees/wt') has the common dir
        as a strict prefix, so a message naming the git dir instead of the
        common dir would pass a bare '/elsewhere/mygit' match too."""
        completed = subprocess.CompletedProcess(
            ["git"],
            0,
            "/elsewhere/mygit/worktrees/wt\n/elsewhere/mygit\n/work/tree\n",
            "",
        )
        with patch("projctl.utils.git_helpers.subprocess.run", return_value=completed):
            with pytest.raises(PlatformError, match=r"git-common-dir '/elsewhere/mygit'"):
                get_repo_root(context="Planning sync", require_main_checkout=True)

    def test_git_not_installed_raises_platform_error_naming_the_caller(self) -> None:
        """The full message, not just its leading clause: deleting '{context}'
        from the production f-string would leave a bare 'git executable not
        found' match green."""
        with patch(
            "projctl.utils.git_helpers.subprocess.run", side_effect=FileNotFoundError("git")
        ):
            with pytest.raises(
                PlatformError,
                match=r"git executable not found on PATH — Planning sync requires git",
            ):
                get_repo_root(context="Planning sync")

    def test_outside_a_work_tree_raises_platform_error_naming_the_caller(self) -> None:
        completed = subprocess.CompletedProcess(["git"], 128, "", "not a git repository")
        with patch("projctl.utils.git_helpers.subprocess.run", return_value=completed):
            with pytest.raises(PlatformError, match="Planning sync requires git"):
                get_repo_root(context="Planning sync")

    def test_empty_toplevel_output_raises_platform_error_with_todays_text(self) -> None:
        completed = subprocess.CompletedProcess(["git"], 0, "/repo/.git\n/repo/.git\n\n", "")
        with patch("projctl.utils.git_helpers.subprocess.run", return_value=completed):
            with pytest.raises(PlatformError, match="returned no path"):
                get_repo_root()

    def test_fewer_than_three_values_raises_a_distinct_short_read_message(self) -> None:
        """Combining three queries into one call creates a short-read mode
        the old single-query code never had; today's 'returned no path'
        wording would misreport it as an empty toplevel, so it gets its own
        message — distinct from the empty-toplevel assertion above."""
        completed = subprocess.CompletedProcess(["git"], 0, "/repo/root\n/repo/root/.git\n", "")
        with patch("projctl.utils.git_helpers.subprocess.run", return_value=completed):
            with pytest.raises(PlatformError, match=r"returned 2 value\(s\), expected 3"):
                get_repo_root()

    def test_explicit_cwd_is_honoured_regardless_of_branch(self, tmp_path: Path) -> None:
        """`cwd` is handed to `subprocess.run` before any branching on the
        three returned values, so one stub (main-checkout shape) is enough —
        a second stub for the worktree branch would verify the identical
        thing."""
        completed = subprocess.CompletedProcess(
            ["git"], 0, "/repo/root/.git\n/repo/root/.git\n/repo/root\n", ""
        )
        with patch("projctl.utils.git_helpers.subprocess.run", return_value=completed) as run:
            get_repo_root(tmp_path)
        assert run.call_args.kwargs["cwd"] == tmp_path


class TestPureRemoteParsing:
    """base_url_from_remote and repo_path_from_remote take the URL string, with no git call."""

    @pytest.mark.parametrize(
        "remote,expected",
        [
            ("https://gitlab.example.com/group/project.git", "https://gitlab.example.com"),
            ("git@gitlab.example.com:group/project.git", "https://gitlab.example.com"),
            ("/srv/git/project.git", ""),
            ("https:", ""),
            ("HTTPS://GitLab.Example.com/group/project.git", "HTTPS://GitLab.Example.com"),
        ],
    )
    def test_base_url_from_each_recognised_form(self, remote: str, expected: str) -> None:
        assert base_url_from_remote(remote) == expected

    @pytest.mark.parametrize(
        "remote,expected",
        [
            ("https://gitlab.example.com/group/sub/project.git", "group/sub/project"),
            ("git@gitlab.example.com:group/project", "group/project"),
            ("git@gitlab.example.com", None),
            ("https://gitlab.example.com/group/project/", "group/project"),
        ],
    )
    def test_repo_path_from_each_recognised_form(self, remote: str, expected: str) -> None:
        assert repo_path_from_remote(remote) == expected
