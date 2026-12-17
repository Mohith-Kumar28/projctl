"""Tests for the 'planning' subcommand (projctl.cli.cmd_planning), git stubbed."""

import json
import logging
from pathlib import Path
from typing import List

import pytest

from projctl.cli import main
from projctl.exceptions import PlatformError
from projctl.handlers import planning_status as ps
from projctl.handlers.planning_status import ITEM_FIELDS, REPORT_FIELDS

GIT = "# branch.head topic\0? new.txt\0"
FOLDER = "planning/g/m/issues/one"
PROGRESS = (
    "**Last Updated:** 2026-12-17\n\n## Active\n\n"
    f"- `{FOLDER}/` — in review\n  - on-device: run\n"
)


def _build(root: Path, order: List[str]) -> None:
    files = {
        "planning/progress.md": PROGRESS,
        f"{FOLDER}/design.md": "**Status:** Draft\n",
        f"{FOLDER}/design-review.md": "**Status:** APPROVED\n",
        "planning/g/m/issues/two/design.md": "**Status:** Approved\n",
    }
    for rel in order:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(files[rel], encoding="utf-8")


@pytest.fixture(name="repo")
def repo_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "myrepo"
    root.mkdir()
    monkeypatch.setattr(ps, "get_repo_root", lambda cwd=None, **_kw: root)
    monkeypatch.setattr(ps, "_run_git", lambda args, cwd: GIT)
    _build(root, list(_FILES))
    return root


_FILES = [
    "planning/progress.md",
    f"{FOLDER}/design.md",
    f"{FOLDER}/design-review.md",
    "planning/g/m/issues/two/design.md",
]


class TestStatus:
    def test_valid_tree_prints_the_table_and_exits_0(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = main(["planning", "status"])

        out, err = capsys.readouterr()
        assert code == 0 and err == ""
        assert out.splitlines()[:2] == [
            "myrepo · active · branch topic · progress updated 2026-12-17",
            "changed: new.txt",
        ]
        assert "phase: none · design: Draft · design-review: APPROVED" in out
        assert "  note: — in review\n        - on-device: run" in out

    def test_json_prints_one_object_with_the_declared_keys(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = main(["planning", "status", "--json"])

        data = json.loads(capsys.readouterr().out)
        assert code == 0
        assert tuple(data) == REPORT_FIELDS and tuple(data["items"][0]) == ITEM_FIELDS
        assert data["items"][0]["design_review"] == "APPROVED"

    def test_nulls_appear_only_where_a_file_or_entry_is_absent(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        main(["planning", "status", "--all", "--json"])

        items = {i["folder"]: i for i in json.loads(capsys.readouterr().out)["items"]}
        assert items[FOLDER]["note"] is not None
        assert items["planning/g/m/issues/two"]["note"] is None
        assert items[FOLDER]["code_review"] is None and items[FOLDER]["open_failures"] == 0

    def test_table_carries_every_json_field(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        main(["planning", "status", "--all", "--json"])
        data = json.loads(capsys.readouterr().out)
        main(["planning", "status", "--all"])
        table = capsys.readouterr().out

        for value in [
            data["repo"],
            data["scope"],
            data["updated"],
            data["branch"],
            *data["changed"],
        ]:
            assert value in table
        for item in data["items"]:
            assert item["folder"] in table
        assert "phase:" in table and "code-review:" in table and "open failures:" in table

    def test_all_flag_adds_unnamed_folders(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        main(["planning", "status", "--all", "--json"])

        assert len(json.loads(capsys.readouterr().out)["items"]) == 2

    def test_detached_head_prints_none_for_the_branch(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(ps, "_run_git", lambda args, cwd: "# branch.head (detached)\0")

        main(["planning", "status"])

        assert "branch none" in capsys.readouterr().out

    def test_malformed_record_prints_findings_on_stderr_and_nothing_on_stdout(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (repo / FOLDER / "design.md").write_text("no marker\n", encoding="utf-8")

        code = main(["planning", "status"])

        out, err = capsys.readouterr()
        assert (code, out) == (1, "")
        assert err.splitlines() == [
            f'{FOLDER}/design.md: no "**Status:**" line within the first 20 lines — add the header line',
            "1 malformed planning record — fix each, then run: projctl planning verify",
        ]

    def test_same_tree_built_in_opposite_orders_prints_identical_output(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        outputs = []
        for name, order in (("a", _FILES), ("b", list(reversed(_FILES)))):
            root = tmp_path / name / "myrepo"
            root.mkdir(parents=True)
            _build(root, order)
            monkeypatch.setattr(ps, "get_repo_root", lambda cwd=None, _r=root, **_kw: _r)
            monkeypatch.setattr(ps, "_run_git", lambda args, cwd: GIT)
            main(["planning", "status", "--all"])
            outputs.append(capsys.readouterr())

        assert outputs[0] == outputs[1]

    def test_findings_in_opposite_creation_orders_print_identically(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        outputs = []
        for name, order in (("a", ["x", "y"]), ("b", ["y", "x"])):
            root = tmp_path / name
            (root / "planning").mkdir(parents=True)
            for folder in order:
                (root / f"planning/g/0-{folder}").mkdir(parents=True)
            (root / "planning/progress.md").write_text(PROGRESS.replace(FOLDER, "planning/g"))
            monkeypatch.setattr(ps, "get_repo_root", lambda cwd=None, _r=root, **_kw: _r)
            main(["planning", "status"])
            outputs.append(capsys.readouterr())

        assert outputs[0] == outputs[1] and "folder id is 0" in outputs[0].err

    def test_verbose_run_logs_the_planning_root_at_debug(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.DEBUG, logger="projctl.handlers.planning_status"):
            main(["--verbose", "planning", "verify"])

        assert any("planning root" in r.message for r in caplog.records)

    def test_plain_run_logs_no_planning_root_and_leaves_stderr_empty(
        self, repo: Path, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with caplog.at_level(logging.INFO, logger="projctl.handlers.planning_status"):
            main(["planning", "verify"])

        assert not any("planning root" in r.message for r in caplog.records)
        assert capsys.readouterr().err == ""


class TestNonRegularProgress:
    def test_progress_md_as_a_directory_fails_verify_and_status(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (repo / "planning/progress.md").unlink()
        (repo / "planning/progress.md").mkdir()

        verify_code = main(["planning", "verify"])
        verify_out = capsys.readouterr().out
        status_code = main(["planning", "status"])
        status_out = capsys.readouterr().out

        assert (verify_code, status_code, status_out) == (1, 1, "")
        assert "planning/progress.md: is not a regular file" in verify_out


class TestVerify:
    def test_valid_tree_prints_one_line_counting_validated_folders(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code = main(["planning", "verify"])

        assert (code, capsys.readouterr().out) == (0, "planning valid: 2 folders validated\n")

    def test_malformed_record_prints_findings_on_stdout_and_exits_1(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (repo / "planning/g/0-bad").mkdir()

        code = main(["planning", "verify"])

        out, err = capsys.readouterr()
        assert code == 1 and err == ""
        assert out.startswith("planning/g/0-bad: folder id is 0")

    def test_verify_does_not_read_the_working_tree(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ps, "_run_git", lambda *_a: pytest.fail("git status ran"))

        assert main(["planning", "verify"]) == 0


class TestCouldNotRead:
    @pytest.mark.parametrize("command", [["status"], ["verify"]])
    def test_outside_a_git_work_tree_exits_2_with_nothing_on_stdout(
        self,
        repo: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
        command: List[str],
    ) -> None:
        def refuse(cwd=None, **_kw):
            raise PlatformError("Not in a git repository. 'projctl planning' requires git.")

        monkeypatch.setattr(ps, "get_repo_root", refuse)

        code = main(["planning", *command])

        assert (code, capsys.readouterr().out) == (2, "")
        assert "Not in a git repository" in caplog.text

    @pytest.mark.parametrize("command", [["status"], ["verify"]])
    def test_missing_planning_directory_exits_2(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, command: List[str]
    ) -> None:
        monkeypatch.setattr(ps, "get_repo_root", lambda cwd=None, **_kw: tmp_path)

        code = main(["planning", *command])

        assert code == 2 and "planning directory not found" in caplog.text

    def test_exit_2_takes_precedence_over_findings(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (repo / "planning/g/0-bad").mkdir()
        real = ps.walk

        def walk_with_error(root: Path):
            yield from real(root)
            yield ps.UnlistableRecord("planning/g/locked", "Permission denied")

        monkeypatch.setattr(ps, "walk", walk_with_error)

        code = main(["planning", "status"])

        out, err = capsys.readouterr()
        assert (code, out, err) == (2, "", "")

    def test_git_status_failure_exits_2_with_gits_error_and_no_report(
        self,
        repo: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def boom(args, cwd):
            raise PlatformError("git status failed: index corrupt")

        monkeypatch.setattr(ps, "_run_git", boom)

        code = main(["planning", "status"])

        assert (code, capsys.readouterr().out) == (2, "")
        assert "index corrupt" in caplog.text

    def test_missing_git_executable_exits_2_with_the_cause_logged(
        self,
        repo: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def missing(*_a, **_kw):
            raise FileNotFoundError(2, "No such file", "git")

        monkeypatch.undo()
        monkeypatch.setattr(ps, "get_repo_root", lambda cwd=None, **_kw: repo)
        monkeypatch.setattr(ps.subprocess, "run", missing)

        code = main(["planning", "status"])

        assert (code, capsys.readouterr().out) == (2, "")
        assert "git executable not found" in caplog.text

    @pytest.mark.parametrize(
        "argv", [["planning"], ["planning", "bogus"], ["planning", "verify", "--all"]]
    )
    def test_usage_errors_exit_2(self, argv: List[str], capsys: pytest.CaptureFixture[str]) -> None:
        with pytest.raises(SystemExit) as caught:
            main(argv)

        assert caught.value.code == 2

    def test_runs_with_no_config_file_present(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path / "emptyhome"))
        monkeypatch.chdir(tmp_path)

        assert main(["planning", "verify"]) == 0
