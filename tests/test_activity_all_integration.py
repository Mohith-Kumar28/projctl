"""Integration tests for 'projctl activity --all': real git repositories, glab stubbed at its runner."""

import json
import os
import shutil
import stat
import subprocess
from datetime import date
from pathlib import Path
from typing import Any, Dict, Iterator, Tuple

import pytest

from projctl.cli import main
from tests.activity_all_support import FakeGlab, git, make_repo, timelog_node

pytestmark = pytest.mark.integration

HOST = "gitlab.example.com"
ALPHA_ORIGIN = f"https://{HOST}/group/alpha.git"
TODAY = date.today().isoformat()
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


@pytest.fixture(name="parent")
def parent_fixture(tmp_path: Path) -> Iterator[Path]:
    """A parent directory holding every shape of child the report must handle."""
    root = tmp_path / "parent"
    root.mkdir()
    alpha = make_repo(root / "alpha", ALPHA_ORIGIN, ("Fix parser Ref #7",))
    design = alpha / "planning" / "goal" / "milestone-01-x" / "issues" / "7-parser" / "design.md"
    design.parent.mkdir(parents=True)
    design.write_text("# design\n", encoding="utf-8")
    worktree = root / "alpha-wt"
    git(alpha, "worktree", "add", "-q", str(worktree), "-b", "side")
    git(worktree, "commit", "-q", "--allow-empty", "-m", "More parser work Ref #7")
    make_repo(root / "beta", "https://github.com/example/beta.git", ("Add beta feature Ref #3",))
    empty = root / "empty"
    empty.mkdir()
    git(empty, "init", "-q")
    git(empty, "remote", "add", "origin", f"https://{HOST}/group/empty.git")
    (root / "plain").mkdir()
    (root / "plain" / "notes.txt").write_text("x\n", encoding="utf-8")
    locked = root / "locked"
    (locked / ".git").mkdir(parents=True)
    if not IS_ROOT:
        locked.chmod(0)
    yield root
    locked.chmod(stat.S_IRWXU)


@pytest.fixture(name="glab")
def glab_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeGlab:
    fake = FakeGlab().with_user(HOST)
    fake.entries[HOST] = [
        timelog_node("group/alpha", 7, 3600),
        timelog_node("group/other", 9, 1800),
    ]
    return fake.install(monkeypatch)


def _run(
    argv: Tuple[str, ...], cwd: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> Tuple[int, str]:
    monkeypatch.chdir(cwd)
    code = main(list(argv))
    return code, capsys.readouterr().out


def _report(
    cwd: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> Tuple[int, Dict[str, Any]]:
    code, out = _run(("activity", "--all", "--json", TODAY), cwd, monkeypatch, capsys)
    return code, json.loads(out)


class TestTemporaryParent:
    def test_temporary_parent_gives_one_merged_row_with_logged_total_and_shortfall(
        self, parent: Path, glab: FakeGlab, monkeypatch, capsys
    ) -> None:
        code, report = _report(parent / "alpha", monkeypatch, capsys)

        merged = [t for t in report["targets"] if t["project"] == "group/alpha"]
        assert len(merged) == 1
        row = merged[0]
        assert (row["kind"], row["id"], row["ref"], row["repository"]) == ("issue", 7, "7", "alpha")
        assert {(e["repository"], e["via"]) for e in row["evidence"]} == {
            ("alpha", "reflog"),
            ("alpha", "planning"),
            ("alpha-wt", "reflog"),
        }
        assert row["logged_seconds"] == 3600
        assert report["logged"]["total_seconds"] == 5400
        assert report["logged"]["without_evidence"] == [
            {"instance": HOST, "project": "group/other", "kind": "issue", "id": 9, "seconds": 1800}
        ]
        assert report["shortfall_seconds"] == 8 * 3600 - 5400
        assert code == 1
        assert report["complete"] is False

    def test_failing_and_non_loggable_children_are_named_without_hiding_the_rest(
        self, parent: Path, glab: FakeGlab, monkeypatch, capsys
    ) -> None:
        _, report = _report(parent / "alpha", monkeypatch, capsys)

        repos = {r["name"]: r for r in report["repositories"]}
        assert "plain" not in repos
        assert repos["beta"]["loggable"] is False
        assert repos["beta"]["reason"] == "no-glab-login"
        assert "does not have any commits" in repos["empty"]["error"]
        assert repos["empty"]["unattributed"] is None
        beta_row = next(t for t in report["targets"] if t["repository"] == "beta")
        assert beta_row["loggable"] is False and beta_row["logged_seconds"] is None

    @pytest.mark.skipif(IS_ROOT, reason="root can read a mode-000 directory")
    def test_unreadable_child_is_origin_unreadable_with_origin_error_before_scan_error(
        self, parent: Path, glab: FakeGlab, monkeypatch, capsys
    ) -> None:
        _, report = _report(parent / "alpha", monkeypatch, capsys)

        locked = next(r for r in report["repositories"] if r["name"] == "locked")
        assert locked["reason"] == "origin-unreadable"
        assert locked["unattributed"] is None
        assert locked["error"].index("origin read failed") < locked["error"].index("scan failed")

    def test_scanning_from_the_linked_worktree_gives_the_same_report(
        self, parent: Path, glab: FakeGlab, monkeypatch, capsys
    ) -> None:
        _, from_main = _report(parent / "alpha", monkeypatch, capsys)
        _, from_worktree = _report(parent / "alpha-wt", monkeypatch, capsys)

        assert from_worktree == from_main
        assert from_main["root"] == str(parent)


class TestUndecodableRepository:
    def test_non_utf8_file_name_fails_that_repository_only_and_keeps_the_others(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        FakeGlab().with_user(HOST).install(monkeypatch)
        root = tmp_path / "parent"
        root.mkdir()
        make_repo(root / "alpha", ALPHA_ORIGIN, ("Work Ref #7",))
        broken = make_repo(root / "beta", f"https://{HOST}/group/beta.git")
        with open(os.path.join(os.fsencode(broken), b"caf\xe9.txt"), "wb") as handle:
            handle.write(b"x")

        code, report = _report(root / "alpha", monkeypatch, capsys)

        repos = {r["name"]: r for r in report["repositories"]}
        assert (code, report["complete"]) == (1, False)
        assert repos["beta"]["error"] and repos["alpha"]["error"] is None
        assert [t["id"] for t in report["targets"]] == [7]


class TestSeparateGitDirWorktree:
    def test_worktree_of_a_separate_git_dir_repository_exits_2_without_scanning(
        self, tmp_path: Path, monkeypatch, capsys
    ) -> None:
        fake = FakeGlab().with_user(HOST).install(monkeypatch)
        parent = tmp_path / "parent"
        parent.mkdir()
        main_repo = parent / "main"
        main_repo.mkdir()
        subprocess.run(
            ["git", "init", "-q", f"--separate-git-dir={tmp_path / 'store'}", str(main_repo)],
            check=True,
            capture_output=True,
        )
        git(main_repo, "commit", "-q", "--allow-empty", "-m", "init")
        worktree = parent / "main-wt"
        git(main_repo, "worktree", "add", "-q", str(worktree), "-b", "side")

        code, out = _run(("activity", "--all", "--json", TODAY), worktree, monkeypatch, capsys)

        assert (code, out) == (2, "")
        assert fake.calls == []


@pytest.mark.skipif(shutil.which("glab") is None, reason="glab CLI not installed")
class TestRealGlab:
    @pytest.fixture(name="isolated")
    def isolated_fixture(self, tmp_path: Path, monkeypatch) -> Path:
        config_dir = tmp_path / "glab-config"
        config_dir.mkdir()
        config_file = config_dir / "config.yml"
        config_file.write_text(
            "hosts:\n  first.invalid:\n    token: dummy-token\n    api_protocol: https\n",
            encoding="utf-8",
        )
        config_file.chmod(0o600)
        monkeypatch.setenv("GLAB_CONFIG_DIR", str(config_dir))
        for name in (
            "GITLAB_HOST",
            "GITLAB_URI",
            "GL_HOST",
            "GITLAB_TOKEN",
            "GITLAB_URL",
            "GITLAB_REPO",
        ):
            monkeypatch.delenv(name, raising=False)
        parent = tmp_path / "parent"
        parent.mkdir()
        make_repo(parent / "one", "https://first.invalid/group/one.git", ("Work Ref #1",))
        make_repo(parent / "two", "https://second.invalid/group/two.git", ("Work Ref #2",))
        return parent

    def test_host_without_a_stored_token_is_never_read_and_a_failing_host_blocks_the_shortfall(
        self, isolated: Path, monkeypatch, capsys
    ) -> None:
        code, report = _report(isolated / "one", monkeypatch, capsys)

        repos = {r["name"]: r for r in report["repositories"]}
        assert repos["two"]["reason"] == "no-glab-login"
        assert repos["one"]["reason"] == "unconfirmed-host"
        assert [i["hosts"] for i in report["logged"]["instances"]] == [["first.invalid"]]
        assert "lookup first.invalid" in report["logged"]["instances"][0]["error"]
        assert report["shortfall_seconds"] is None
        assert (code, report["complete"]) == (1, False)
        assert any(t["repository"] == "one" for t in report["targets"])

    def test_environment_default_host_is_read_too(
        self, isolated: Path, monkeypatch, capsys
    ) -> None:
        monkeypatch.setenv("GITLAB_HOST", "second.invalid")
        monkeypatch.setenv("GITLAB_TOKEN", "dummy-token")

        _, report = _report(isolated / "one", monkeypatch, capsys)

        instances = {i["hosts"][0]: i for i in report["logged"]["instances"]}
        assert "lookup second.invalid" in instances["second.invalid"]["error"]
        repos = {r["name"]: r for r in report["repositories"]}
        assert repos["two"]["reason"] == "unconfirmed-host"
