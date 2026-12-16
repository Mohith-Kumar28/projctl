"""`projctl guard install`: shims, backups, hooks-path refusal and denylist seeding."""

import os
from pathlib import Path

import pytest

from projctl.handlers.guard_install import GuardInstaller, shim_text
from tests.guard_harness import TERM_CLIENT, TERM_HOST, Sandbox

pytestmark = pytest.mark.integration

HOOKS = ("pre-commit", "commit-msg", "pre-push")


@pytest.fixture(name="repo")
def repo_fixture(sandbox: Sandbox) -> Path:
    return sandbox.init_repo()


def _foreign(repo: Path, body: str, name: str = "pre-commit") -> Path:
    hook = repo / ".git" / "hooks" / name
    Sandbox.write_executable(hook, f"#!/bin/sh\n{body}\n")
    return hook


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


class TestShims:
    def test_install_writes_the_three_shims_and_prints_each(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        result = sandbox.install_guard(repo)

        for name in HOOKS:
            hook = repo / ".git" / "hooks" / name
            assert hook.read_text(encoding="utf-8") == shim_text(name)
            assert _mode(hook) == 0o755
            assert str(hook) in result.stdout

    def test_reinstall_is_idempotent_and_makes_no_backup(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.install_guard(repo)
        sandbox.install_guard(repo)

        assert not list((repo / ".git" / "hooks").glob("*.bak*"))
        assert not list((repo / ".git" / "hooks").glob(".pre-*"))

    def test_a_marked_shim_is_overwritten_without_backup(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        hook = _foreign(repo, "# projctl-managed-hook-shim\nexec old-script")

        sandbox.install_guard(repo)

        assert hook.read_text(encoding="utf-8") == shim_text("pre-commit")
        assert not list(hook.parent.glob("*.bak*"))

    def test_each_foreign_hook_is_preserved_beside_the_earlier_one(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        hooks = repo / ".git" / "hooks"
        _foreign(repo, "echo HOOK-A")
        first = sandbox.install_guard(repo)
        _foreign(repo, "echo HOOK-B")
        second = sandbox.install_guard(repo)

        assert "Preserved" in first.stdout
        assert str(hooks / "pre-commit.local.bak") in first.stdout
        assert str(hooks / "pre-commit.local.bak.1") in second.stdout
        assert "HOOK-A" in (hooks / "pre-commit.local.bak").read_text(encoding="utf-8")
        assert "HOOK-B" in (hooks / "pre-commit.local.bak.1").read_text(encoding="utf-8")

    def test_a_backed_up_foreign_hook_no_longer_runs(self, sandbox: Sandbox, repo: Path) -> None:
        marker = sandbox.root / "ran"
        _foreign(repo, f'touch "{marker}"; exit 1')
        sandbox.install_guard(repo)
        sandbox.stage(repo, "a.py", "x = 1\n")

        result = sandbox.commit(repo)

        assert result.returncode == 0, result.stdout + result.stderr
        assert not marker.exists()

    def test_a_write_failing_after_the_backup_leaves_the_foreign_hook(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        hook = _foreign(repo, "echo MINE")
        original = hook.read_bytes()
        monkeypatch.chdir(repo)

        def refuse(*_args: object) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(os, "replace", refuse)

        code = GuardInstaller().install()

        assert code == 2
        assert str(hook) in capsys.readouterr().err
        assert hook.read_bytes() == original
        assert (hook.parent / "pre-commit.local.bak").read_bytes() == original
        assert not list(hook.parent.glob(".pre-commit.*"))

    def test_shim_bytes_do_not_depend_on_home_or_path(self, sandbox: Sandbox) -> None:
        first, second = sandbox.init_repo("one"), sandbox.init_repo("two")
        sandbox.install_guard(first)
        other_home = sandbox.root / "other-home"
        other_home.mkdir()
        sandbox.projctl(
            second,
            "guard",
            "install",
            check=True,
            env={"HOME": str(other_home), "PATH": f"{sandbox.bin}:/bin:/usr/bin:/opt"},
        )

        for name in HOOKS:
            assert (first / ".git" / "hooks" / name).read_bytes() == (
                second / ".git" / "hooks" / name
            ).read_bytes()


class TestHooksPath:
    def test_a_hooks_path_inside_the_git_directory_is_honoured(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        custom = repo / ".git" / "myhooks"
        sandbox.git(repo, "config", "core.hooksPath", str(custom))

        sandbox.install_guard(repo)

        assert (custom / "pre-push").read_text(encoding="utf-8") == shim_text("pre-push")

    @pytest.mark.parametrize("scope", ["--global", "--local"])
    def test_a_hooks_path_outside_the_git_directory_writes_nothing(
        self, sandbox: Sandbox, repo: Path, scope: str
    ) -> None:
        outside = sandbox.root / "shared-hooks"
        outside.mkdir()
        value = str(outside) if scope == "--global" else ".githooks"
        sandbox.git(repo, "config", scope, "core.hooksPath", value)

        result = sandbox.projctl(repo, "guard", "install")

        assert result.returncode == 2
        assert "core.hooksPath" in result.stderr
        assert not list(outside.iterdir())
        assert not (repo / ".githooks").exists()
        assert not sandbox.denylist_path.exists()

    def test_outside_a_work_tree_cannot_install(self, sandbox: Sandbox) -> None:
        outside = sandbox.root / "plain"
        outside.mkdir()

        assert sandbox.projctl(outside, "guard", "install").returncode == 2

    def test_install_from_a_linked_worktree_lands_in_the_common_directory(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.seed(repo)
        linked = sandbox.root / "linked"
        sandbox.git(repo, "worktree", "add", "-q", "-b", "wt", str(linked))

        sandbox.install_guard(linked)

        assert (repo / ".git" / "hooks" / "commit-msg").is_file()


class TestDenylistSeeding:
    def test_absent_denylist_is_seeded_from_the_per_clone_file(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        (repo / ".git" / "proprietary-terms").write_text(f"{TERM_HOST}\n", encoding="utf-8")

        sandbox.install_guard(repo)

        assert sandbox.denylist_path.read_text(encoding="utf-8") == f"{TERM_HOST}\n"
        assert _mode(sandbox.denylist_path) == 0o600
        assert _mode(sandbox.denylist_path.parent) == 0o700

    def test_absent_denylist_is_seeded_from_a_comment_only_template(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.install_guard(repo)

        lines = sandbox.denylist_path.read_text(encoding="utf-8").splitlines()
        assert lines and all(line.startswith("#") for line in lines)
        assert _mode(sandbox.denylist_path) == 0o600

    def test_present_denylist_is_left_alone_with_a_warning_for_missing_terms(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.denylist(TERM_HOST)
        (repo / ".git" / "proprietary-terms").write_text(
            f"{TERM_HOST}\n{TERM_CLIENT}\n", encoding="utf-8"
        )

        result = sandbox.install_guard(repo)

        assert sandbox.denylist_path.read_text(encoding="utf-8") == f"{TERM_HOST}\n"
        assert "1 term(s)" in result.stderr
        assert TERM_CLIENT not in result.stdout + result.stderr

    def test_a_denylist_the_hooks_cannot_read_fails_the_install(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.denylist_path.parent.mkdir(parents=True)
        sandbox.denylist_path.symlink_to(sandbox.root / "gone")

        result = sandbox.projctl(repo, "guard", "install")

        assert result.returncode == 2, result.stdout + result.stderr
        assert "dangling link" in result.stderr

    def test_dry_run_prints_every_write_and_performs_none(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        hook = _foreign(repo, "echo MINE")
        original = hook.read_bytes()

        result = sandbox.projctl(repo, "guard", "install", "--dry-run", check=True)

        for name in HOOKS:
            assert f"would write {repo / '.git' / 'hooks' / name}" in result.stdout
        assert "would seed" in result.stdout
        assert "would preserve" in result.stdout
        assert hook.read_bytes() == original
        assert sorted(p.name for p in hook.parent.glob("*") if p.suffix != ".sample") == [
            "pre-commit"
        ]
        assert not sandbox.denylist_path.exists()

    def test_an_opted_out_repository_gets_shims_and_a_warning(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.write(repo, "projctl.yaml", "is_public: false\n")

        result = sandbox.install_guard(repo)

        assert "stand down" in result.stderr
        assert (repo / ".git" / "hooks" / "pre-commit").is_file()
