"""The three failures the leak guard was observed to have, reproduced through installed hooks."""

from pathlib import Path

import pytest

from tests.guard_harness import REPO_ROOT, TERMS, Sandbox, work_path

pytestmark = pytest.mark.integration

GUARD_MODULES = (
    "projctl/handlers/guard.py",
    "projctl/handlers/guard_install.py",
    "projctl/utils/guard_rules.py",
    "projctl/utils/outbound_guard.py",
    "projctl/utils/secret_scan.py",
    "tests/guard_harness.py",
)


def _guard_test_modules() -> list:
    return [
        p.relative_to(REPO_ROOT).as_posix() for p in (REPO_ROOT / "tests").rglob("test_guard*.py")
    ]


def _commit_scenario_with_unstaged_leak(sandbox: Sandbox, repo: Path) -> None:
    sandbox.stage(repo, "tools/agent-flow/flow.py", "y = 2\n")
    sandbox.write(repo, "platforms/codex/config.toml", f'path = "{work_path()}"\n')


class TestUnstagedContentNeverBlocks:
    @pytest.mark.parametrize("linked", [False, True], ids=["main-checkout", "linked-worktree"])
    def test_unstaged_leak_outside_the_commit_does_not_block_it(
        self, sandbox: Sandbox, linked: bool
    ) -> None:
        repo = sandbox.init_repo()
        sandbox.seed(repo, "platforms/codex/config.toml", "path = 1\n")
        sandbox.install_guard(repo)
        if linked:
            worktree = sandbox.root / "linked"
            sandbox.git(repo, "worktree", "add", "-q", "-b", "wt", str(worktree))
            repo = worktree
        before = sandbox.head(repo)
        _commit_scenario_with_unstaged_leak(sandbox, repo)

        result = sandbox.commit(repo)

        assert result.returncode == 0, result.stdout + result.stderr
        assert sandbox.head(repo) != before

    def test_hand_run_of_the_shim_ignores_unstaged_files(self, sandbox: Sandbox) -> None:
        repo = sandbox.init_repo()
        sandbox.seed(repo, "platforms/codex/config.toml", "path = 1\n")
        sandbox.install_guard(repo)
        _commit_scenario_with_unstaged_leak(sandbox, repo)

        result = sandbox.run(repo, ["bash", ".git/hooks/pre-commit"])

        assert result.returncode == 0, result.stdout + result.stderr


class TestStagedBytesAreScanned:
    def test_leak_staged_then_removed_on_disk_is_refused(self, sandbox: Sandbox) -> None:
        repo = sandbox.init_repo()
        sandbox.seed(repo)
        sandbox.install_guard(repo)
        sandbox.stage(repo, "platforms/notes.md", f"see {work_path()}\n")
        sandbox.write(repo, "platforms/notes.md", "clean now\n")
        before = sandbox.head(repo)

        result = sandbox.commit(repo)

        sandbox.assert_refused(repo, result, before, "platforms/notes.md:1:")


class TestGuardPassesItsOwnSources:
    def _copy_guard(self, sandbox: Sandbox) -> Path:
        repo = sandbox.init_repo()
        for name in (*GUARD_MODULES, *_guard_test_modules()):
            sandbox.write(repo, name, (REPO_ROOT / name).read_text(encoding="utf-8"))
        sandbox.git(repo, "add", "-A")
        sandbox.denylist(*TERMS)
        return repo

    def test_guard_sources_and_tests_pass_with_every_rule_on(self, sandbox: Sandbox) -> None:
        repo = self._copy_guard(sandbox)

        result = sandbox.projctl(repo, "guard", "scan")

        assert result.returncode == 0, result.stdout + result.stderr
        assert f"working tree clean ({len(TERMS)} denylist term(s) active)" in result.stdout

    @pytest.mark.parametrize(
        "literal", [TERMS[0], work_path()], ids=["denylisted-term", "work-path"]
    )
    def test_a_literal_in_a_test_module_is_refused(self, sandbox: Sandbox, literal: str) -> None:
        repo = self._copy_guard(sandbox)
        with open(repo / "tests/test_guard_observed.py", "a", encoding="utf-8") as module:
            module.write(f"FIXTURE = {literal!r}\n")

        result = sandbox.projctl(repo, "guard", "scan")

        assert result.returncode == 1, result.stdout + result.stderr
        assert "tests/test_guard_observed.py" in result.stdout
