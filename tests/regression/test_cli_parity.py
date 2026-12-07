"""Regression tests for CLI command parity.

Ensures CLI commands produce identical output to old version.
"""

import re
import subprocess
import sys
from pathlib import Path
from typing import List
from unittest.mock import Mock, patch

import pytest

from projctl.cli import main


class TestCLICommandAvailability:
    """Test that all CLI commands are available."""

    def test_help_command_works(self) -> None:
        """Help command should work."""
        result = subprocess.run(
            [sys.executable, "-m", "projctl", "--help"],
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        assert "usage:" in result.stdout.lower()

    def test_create_command_exists(self) -> None:
        """Create command should be available."""
        result = subprocess.run(
            [sys.executable, "-m", "projctl", "create", "--help"],
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0
        assert "create" in result.stdout.lower()

    def test_load_command_exists(self) -> None:
        """Load command should be available."""
        result = subprocess.run(
            [sys.executable, "-m", "projctl", "load", "--help"],
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0

    def test_search_command_exists(self) -> None:
        """Search command should be available."""
        result = subprocess.run(
            [sys.executable, "-m", "projctl", "search", "--help"],
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0

    def test_comment_command_exists(self) -> None:
        """Comment command should be available."""
        result = subprocess.run(
            [sys.executable, "-m", "projctl", "comment", "--help"],
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0

    def test_create_mr_command_exists(self) -> None:
        """Create-mr command should be available."""
        result = subprocess.run(
            [sys.executable, "-m", "projctl", "create-mr", "--help"],
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0


class TestLegacyWrapperParity:
    """Test that legacy wrapper still works."""

    def test_old_script_wrapper_works(self) -> None:
        """Legacy glab_tasks_management.py should still work."""
        result = subprocess.run(
            [sys.executable, "glab-management/glab_tasks_management.py", "--help"],
            capture_output=True,
            text=True,
            cwd=Path(__file__).parent.parent.parent,
        )

        assert result.returncode == 0
        assert "usage:" in result.stdout.lower()

    def test_old_script_shows_deprecation(self) -> None:
        """Legacy script should show deprecation warning."""
        result = subprocess.run(
            [sys.executable, "glab-management/glab_tasks_management.py", "--help"],
            capture_output=True,
            text=True,
            cwd=Path(__file__).parent.parent.parent,
        )

        # Deprecation warning should be in stderr
        assert "deprecat" in result.stderr.lower() or "DEPRECAT" in result.stderr


class TestCLIOutputFormat:
    """Test CLI output format consistency."""

    @patch("subprocess.run")
    def test_load_issue_output_format(
        self, mock_run: Mock, new_config_path: Path, mock_glab_issue_view: str, capsys, monkeypatch
    ) -> None:
        """Load command should produce markdown format."""
        # Mock glab command
        mock_run.return_value = Mock(stdout=mock_glab_issue_view, stderr="", returncode=0)

        # Run CLI command
        monkeypatch.setattr(
            "sys.argv",
            ["projctl", "--config", str(new_config_path), "load", "issue", "#1"],
        )

        try:
            main()
        except SystemExit:
            pass

        captured = capsys.readouterr()

        # Check markdown format
        assert "State:" in captured.out or "Labels:" in captured.out
        assert "Description:" in captured.out or "#" in captured.out

    @patch("subprocess.run")
    def test_search_output_format(
        self, mock_run: Mock, new_config_path: Path, capsys, monkeypatch
    ) -> None:
        """Search command should produce text format."""
        import json

        search_results = [
            {
                "iid": 1,
                "title": "Test Issue",
                "state": "opened",
                "labels": ["type::feature"],
                "web_url": "https://gitlab.example.com/test/project/-/issues/1",
            }
        ]

        mock_run.return_value = Mock(stdout=json.dumps(search_results), returncode=0)

        monkeypatch.setattr(
            "sys.argv",
            ["projctl", "--config", str(new_config_path), "search", "issues", "test"],
        )

        try:
            main()
        except SystemExit:
            pass

        captured = capsys.readouterr()

        # Check text format output
        assert "Test Issue" in captured.out


class TestCLIOptions:
    """Test CLI option compatibility."""

    def test_config_option_works(self, new_config_path: Path) -> None:
        """--config option should work."""
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "projctl",
                "--config",
                str(new_config_path),
                "--help",
            ],
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0

    def test_dry_run_option_works(self, new_config_path: Path) -> None:
        """--dry-run option should work for create command."""
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "projctl",
                "--config",
                str(new_config_path),
                "create",
                "--dry-run",
                "--help",
            ],
            capture_output=True,
            text=True,
        )

        # Should not fail (help overrides dry-run)
        assert result.returncode == 0


class TestReferenceFormats:
    """Test that all reference formats are supported."""

    @patch("subprocess.run")
    def test_issue_number_reference(
        self, mock_run: Mock, new_config_path: Path, mock_glab_issue_view: str, monkeypatch
    ) -> None:
        """#123 reference format should work."""
        mock_run.return_value = Mock(stdout=mock_glab_issue_view, returncode=0)

        monkeypatch.setattr(
            "sys.argv",
            ["projctl", "--config", str(new_config_path), "load", "issue", "#123"],
        )

        try:
            main()
        except SystemExit:
            pass

        # Should have called glab
        mock_run.assert_called()

    @patch("subprocess.run")
    def test_epic_reference(self, mock_run: Mock, new_config_path: Path, monkeypatch) -> None:
        """&21 reference format should work."""
        # Mock: 1) epic REST data, 2) GraphQL assignees, 3) epic issues
        graphql_no_assignees = (
            '{"data": {"group": {"workItem": {"widgets": '
            '[{"type": "ASSIGNEES", "assignees": {"nodes": []}}]}}}}'
        )
        mock_run.side_effect = [
            Mock(stdout='{"iid": 21, "title": "Test Epic"}', returncode=0),
            Mock(stdout=graphql_no_assignees, returncode=0),
            Mock(stdout="[]", returncode=0),
        ]

        monkeypatch.setattr(
            "sys.argv",
            ["projctl", "--config", str(new_config_path), "load", "epic", "&21"],
        )

        try:
            main()
        except SystemExit:
            pass

        # Should have called glab API
        assert mock_run.call_count >= 1

    @patch("subprocess.run")
    def test_milestone_reference(self, mock_run: Mock, new_config_path: Path, monkeypatch) -> None:
        """%123 reference format should work."""
        import json

        # new_config has default_group set, so the group milestones list API is called
        # first (returns a list), then the individual milestone endpoint (returns a dict),
        # and finally the issues endpoint (returns an empty list).
        milestone_data = {"id": 999, "iid": 1, "title": "v1.0", "state": "active"}

        mock_run.side_effect = [
            Mock(stdout=json.dumps([milestone_data]), returncode=0),
            Mock(stdout=json.dumps(milestone_data), returncode=0),
            Mock(stdout="[]", returncode=0),
        ]

        monkeypatch.setattr(
            "sys.argv",
            ["projctl", "--config", str(new_config_path), "load", "milestone", "%123"],
        )

        try:
            main()
        except SystemExit:
            pass

        assert mock_run.call_count >= 1

    @patch("subprocess.run")
    def test_mr_reference(
        self, mock_run: Mock, new_config_path: Path, mock_glab_mr_view: str, monkeypatch
    ) -> None:
        """!134 reference format should work."""
        mock_run.return_value = Mock(stdout=mock_glab_mr_view, returncode=0)

        monkeypatch.setattr(
            "sys.argv",
            ["projctl", "--config", str(new_config_path), "load", "mr", "!134"],
        )

        try:
            main()
        except SystemExit:
            pass

        mock_run.assert_called()

    @patch("subprocess.run")
    def test_url_reference(
        self, mock_run: Mock, new_config_path: Path, mock_glab_issue_view: str, monkeypatch
    ) -> None:
        """Full URL reference should work."""
        mock_run.return_value = Mock(stdout=mock_glab_issue_view, returncode=0)

        monkeypatch.setattr(
            "sys.argv",
            [
                "projctl",
                "--config",
                str(new_config_path),
                "load",
                "issue",
                "https://gitlab.example.com/test/project/-/issues/123",
            ],
        )

        try:
            main()
        except SystemExit:
            pass

        mock_run.assert_called()


class TestErrorHandling:
    """Test error handling parity."""

    def test_missing_config_error(self, temp_dir: Path) -> None:
        """Missing config should show helpful error."""
        import os

        # Override HOME so the subprocess cannot find any user-level config, and
        # run from temp_dir which has no project-local config files either.
        env = {**os.environ, "HOME": str(temp_dir)}

        result = subprocess.run(
            [sys.executable, "-m", "projctl", "load", "issue", "#123"],
            capture_output=True,
            text=True,
            cwd=str(temp_dir),
            env=env,
        )

        # Should fail with error about missing config
        assert result.returncode != 0
        assert "config" in result.stderr.lower() or "not found" in result.stderr.lower()

    @patch("subprocess.run")
    def test_glab_not_found_error(self, mock_run: Mock, new_config_path: Path, monkeypatch) -> None:
        """Missing glab CLI should show helpful error."""
        mock_run.side_effect = FileNotFoundError()

        monkeypatch.setattr(
            "sys.argv",
            ["projctl", "--config", str(new_config_path), "load", "issue", "#123"],
        )

        # main() returns an exit code; sys.exit() is called by __main__.py.
        # A missing glab CLI is surfaced as a PlatformError, which cmd_load
        # catches and converts to a non-zero return code.
        result = main()
        assert result != 0


def _help_text(*argv: str) -> str:
    """Rendered --help for a parser, through argparse's real formatting path.

    `main()` exits via SystemExit on --help, which is the only route that runs
    `_format_text` on an epilog and `_expand_help` on an argument's help string.
    The two escape `%` differently, which is the whole point of these tests, so
    neither can be checked against the source literal.
    """
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        with pytest.raises(SystemExit) as exc:
            main([*argv, "--help"])
    assert exc.value.code == 0
    return buf.getvalue()


def _subcommands() -> List[str]:
    """Every subcommand name, scraped from the top-level choices block."""
    match = re.search(r"\{([a-z0-9,\-]+)\}", _help_text())
    assert match, "could not find the subcommand choices block in --help"
    names = match.group(1).split(",")
    assert "load" in names and len(names) > 10, names
    return names


class TestHelpPercentEscaping:
    """A `%` in help text is escaped differently depending on where it sits.

    An argument's `help=` string always goes through `% params`, so a literal
    percent must be written `%%` there. An epilog goes through `_format_text`,
    which applies `%`-formatting *only* when the text contains `%(prog)` — so in
    an epilog without one, `%%` is emitted verbatim and reaches the operator as
    two characters.

    `load milestone %%123` shipped in the `load` epilog and rendered as
    `load milestone %%123`, advertising a reference form that does not exist —
    `%` is the milestone sigil, as the same parser's `reference` help says
    correctly one screen above.
    """

    def test_the_load_epilog_shows_the_milestone_sigil_once(self) -> None:
        assert "load milestone %123" in _help_text("load")

    def test_the_reference_help_string_shows_the_sigil_once(self) -> None:
        """The same character, in the escaping context with the opposite rule:
        here `%%` in the source is correct, and a one-character "fix" to `%`
        would raise ValueError out of argparse rather than render wrong."""
        assert "%number (milestone)" in _help_text("load")

    @pytest.mark.parametrize("subcommand", _subcommands())
    def test_no_help_text_leaks_a_double_percent(self, subcommand: str) -> None:
        """Swept rather than asserted on the one known site: the bug class is an
        escape that renders wrong, and it can recur in any parser's epilog."""
        text = _help_text(subcommand)

        assert "%%" not in text, f"{subcommand} --help leaks a literal %%"

    def test_the_top_level_help_resolves_its_prog_token(self) -> None:
        """The top-level epilog does carry `%(prog)`, so it takes the formatting
        branch the subparsers' epilogs skip — which is why `%%` is right there
        and wrong in them. If this stops resolving, the sweep above has been
        reasoning about the wrong branch."""
        text = _help_text()

        # Substitution ran: the token is gone, replaced by whatever argv[0] is
        # (`pytest` under the suite, `projctl` when installed), so the assertion
        # is on the token's absence beside the surviving example text.
        assert "%(prog)s" not in text
        assert "load 113" in text
