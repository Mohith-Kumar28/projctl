"""Tests for projctl.handlers.github_updater module."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from projctl.config import Config
from projctl.handlers.github_updater import GithubUpdater


def _config_with_allowed(tmp_path: Path) -> Config:
    """Write a GitHub config with a labels.allowed list and return a Config."""
    cfg_path = tmp_path / "config_allowed.yaml"
    cfg_path.write_text(
        "platform: github\n"
        "github:\n"
        "  repo: owner/repo\n"
        "  labels:\n"
        "    allowed:\n"
        "      - type::feature\n"
        "      - type::bug\n"
    )
    return Config(cfg_path)


def _config_without_allowed(tmp_path: Path) -> Config:
    """Write a GitHub config that omits labels.allowed → validation is a no-op."""
    cfg_path = tmp_path / "config_no_allowed.yaml"
    cfg_path.write_text("platform: github\n" "github:\n" "  repo: owner/repo\n")
    return Config(cfg_path)


class TestUpdateIssueLabelValidation:
    """GithubUpdater.update_issue rejects labels not in the configured allowed list."""

    @patch("subprocess.run")
    def test_unknown_add_label_raises_before_gh(self, mock_run: Mock, tmp_path: Path) -> None:
        """--add-label with a value not in allowed → ValueError before any gh call."""
        config = _config_with_allowed(tmp_path)
        updater = GithubUpdater(config, dry_run=False)

        with pytest.raises(ValueError, match="Infra & DevOps"):
            updater.update_issue("42", labels_add=["Infra & DevOps"])

        mock_run.assert_not_called()

    @patch("subprocess.run")
    def test_known_add_label_passes_validation(self, mock_run: Mock, tmp_path: Path) -> None:
        """--add-label with a value in allowed → no exception (dry-run so no subprocess)."""
        config = _config_with_allowed(tmp_path)
        updater = GithubUpdater(config, dry_run=True)

        # Act / Assert — validation must not raise for an allowed label
        updater.update_issue("42", labels_add=["type::feature"])

        # dry_run=True prints commands rather than invoking gh
        mock_run.assert_not_called()

    @patch("subprocess.run")
    def test_no_allowed_list_configured_any_label_passes(
        self, mock_run: Mock, tmp_path: Path
    ) -> None:
        """No labels.allowed key → validation is a no-op regardless of label content."""
        config = _config_without_allowed(tmp_path)
        updater = GithubUpdater(config, dry_run=True)

        # Act / Assert — no exception even with arbitrary label
        updater.update_issue("42", labels_add=["arbitrary::whatever"])
        mock_run.assert_not_called()


class TestUpdatePrLabelValidation:
    """GithubUpdater.update_pr rejects labels not in the configured allowed list."""

    @patch("subprocess.run")
    def test_unknown_add_label_raises_before_gh(self, mock_run: Mock, tmp_path: Path) -> None:
        """--add-label on a PR with a value not in allowed → ValueError before any gh call."""
        config = _config_with_allowed(tmp_path)
        updater = GithubUpdater(config, dry_run=False)

        with pytest.raises(ValueError, match="Infra & DevOps"):
            updater.update_pr("7", labels_add=["Infra & DevOps"])

        mock_run.assert_not_called()

    @patch("subprocess.run")
    def test_known_add_label_passes_validation(self, mock_run: Mock, tmp_path: Path) -> None:
        """--add-label on a PR with a value in allowed → no exception."""
        config = _config_with_allowed(tmp_path)
        updater = GithubUpdater(config, dry_run=True)

        # Act / Assert — validation must not raise for an allowed label
        updater.update_pr("7", labels_add=["type::bug"])
        mock_run.assert_not_called()


class TestUpdateDescription:
    """--description sets the issue or PR body, or says what it would set."""

    @patch("subprocess.run")
    def test_issue_description_sets_the_body(self, mock_run: Mock, tmp_path: Path) -> None:
        """`update issue N --description TEXT` reaches gh as --body TEXT."""
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")
        updater = GithubUpdater(_config_without_allowed(tmp_path), dry_run=False)

        updater.update_issue("42", description="A new body")

        command = mock_run.call_args[0][0]
        assert command[-3:] == ["edit", "42", "--body"] or "--body" in command
        assert command[command.index("--body") + 1] == "A new body"

    @patch("subprocess.run")
    def test_pr_description_sets_the_body(self, mock_run: Mock, tmp_path: Path) -> None:
        """The same flag works on a pull request."""
        mock_run.return_value = Mock(returncode=0, stdout="", stderr="")
        updater = GithubUpdater(_config_without_allowed(tmp_path), dry_run=False)

        updater.update_pr("7", description="A new body")

        command = mock_run.call_args[0][0]
        assert command[command.index("--body") + 1] == "A new body"

    @patch("subprocess.run")
    def test_empty_description_clears_the_body(
        self, mock_run: Mock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An empty description is a body the caller asked to set, not a no-op."""
        updater = GithubUpdater(_config_without_allowed(tmp_path), dry_run=True)

        updater.update_issue("42", description="")

        assert "--body" in capsys.readouterr().out
        mock_run.assert_not_called()

    @patch("subprocess.run")
    def test_dry_run_reports_the_description_change(
        self, mock_run: Mock, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """--dry-run prints the edit it would make instead of printing nothing."""
        updater = GithubUpdater(_config_without_allowed(tmp_path), dry_run=True)

        updater.update_issue("42", description="A new body")

        printed = capsys.readouterr().out
        assert "gh issue edit 42" in printed
        assert "--body" in printed
        mock_run.assert_not_called()
