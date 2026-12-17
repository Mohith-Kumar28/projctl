"""`projctl planning status` and `planning verify` against real git and committed fixture trees."""

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Dict, List, Set, Tuple

import pytest

from projctl.cli import main
from tests.guard_harness import TERM_CLIENT, TERMS, Sandbox

pytestmark = pytest.mark.integration

FIXTURES = Path(__file__).parent / "fixtures" / "planning_status"
PARSER = "planning/widgets/milestone-01-build/issues/parser"
SNAPSHOTS = [
    "projctl_snapshot",
    "no_progress",
    "active_work",
    "prose_lines",
    "state_only",
    "ledger_malformed",
]


def _repo(sandbox: Sandbox, fixture: str, name: str = "repo") -> Path:
    repo = sandbox.init_repo(name)
    shutil.copytree(FIXTURES / fixture, repo, dirs_exist_ok=True)
    _commit(sandbox, repo)
    return repo


def _commit(sandbox: Sandbox, repo: Path) -> None:
    (repo / ".gitignore").write_text("planning/\n", encoding="utf-8")
    sandbox.git(repo, "add", "-A")
    sandbox.git(repo, "commit", "-q", "-m", "fixture")


def _run(sandbox: Sandbox, cwd: Path, *args: str) -> "subprocess.CompletedProcess[str]":
    return sandbox.projctl(cwd, "planning", *args)


class TestValidTree:
    def test_status_reports_every_entry_in_order_with_branch_and_changed_paths(
        self, sandbox: Sandbox
    ) -> None:
        repo = _repo(sandbox, "valid")
        (repo / "scratch.txt").write_text("x", encoding="utf-8")

        result = _run(sandbox, repo, "status", "--json")

        data = json.loads(result.stdout)
        assert (result.returncode, result.stderr) == (0, "")
        assert (
            data["repo"] == "repo"
            and data["branch"] == "main"
            and data["changed"] == ["scratch.txt"]
        )
        assert data["updated"] == "2026-12-17"
        assert [i["folder"] for i in data["items"]] == [
            PARSER,
            "planning/gadgets/7-single-issue",
            "planning/gizmos/rollout",
        ]
        parser = data["items"][0]
        assert parser["note"] == "— design under review\n- on-device: run"
        assert parser["phase"] == "Active"
        assert (parser["design"], parser["design_review"], parser["code_review"]) == (
            "Approved",
            "APPROVED",
            None,
        )
        assert parser["open_failures"] == 1
        assert data["items"][2]["phase"] == "Step 1 of 2"

    def test_all_adds_the_folders_no_entry_names(self, sandbox: Sandbox) -> None:
        repo = _repo(sandbox, "valid")

        data = json.loads(_run(sandbox, repo, "status", "--all", "--json").stdout)

        assert [i["folder"] for i in data["items"]] == [
            "planning/gadgets/7-single-issue",
            "planning/gizmos/rollout",
            "planning/widgets/milestone-01-build/issues/12-lexer",
            PARSER,
        ]
        assert data["scope"] == "all"

    def test_table_and_verify_exit_0(self, sandbox: Sandbox) -> None:
        repo = _repo(sandbox, "valid")

        table = _run(sandbox, repo, "status")
        verify = _run(sandbox, repo, "verify")

        assert table.returncode == 0 and "branch main" in table.stdout
        assert (verify.returncode, verify.stdout) == (0, "planning valid: 4 folders validated\n")

    def test_runs_start_no_process_but_git(
        self, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = _repo(sandbox, "valid")
        started: List[str] = []
        real_popen = subprocess.Popen

        def spy(cmd, *args, **kwargs):
            started.append(cmd[0])
            return real_popen(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", spy)
        monkeypatch.chdir(repo)
        monkeypatch.setenv("HOME", str(sandbox.home))
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(sandbox.home / ".gitconfig"))

        assert main(["planning", "status"]) == 0
        assert main(["planning", "verify"]) == 0
        assert started and set(started) == {"git"}


def _break_r2(repo: Path) -> None:
    path = repo / "planning/progress.md"
    path.write_text(
        path.read_text().replace("**Last Updated:** 2026-12-17\n", ""), encoding="utf-8"
    )


def _append(rel: str, text: str) -> Callable[[Path], None]:
    def apply(repo: Path) -> None:
        with (repo / rel).open("a", encoding="utf-8") as handle:
            handle.write(text)

    return apply


def _replace(rel: str, old: str, new: str) -> Callable[[Path], None]:
    def apply(repo: Path) -> None:
        path = repo / rel
        path.write_text(path.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")

    return apply


def _write_bytes(rel: str, data: bytes) -> Callable[[Path], None]:
    def apply(repo: Path) -> None:
        (repo / rel).write_bytes(data)

    return apply


BREAKS: Dict[str, Callable[[Path], None]] = {
    "R2": _break_r2,
    "R3": _replace("planning/progress.md", "## Active\n", "## Active Work\n"),
    "R4": _replace("planning/progress.md", "## Active\n\n", "## Active\n\nprose\n\n"),
    "R6": lambda repo: (repo / "planning/widgets/0-triage").mkdir(),
    "R7": _replace(f"{PARSER}/design.md", "**Status:** Approved", "no marker"),
    "R8": _replace("planning/widgets/status.md", "**Status:**", "**State:**"),
    "R9": _append(f"{PARSER}/observed-failures.md", "\n## 2026-12-05 bare\n"),
    "R10": _append("planning/progress.md", "```\n"),
    "R11": _write_bytes(f"{PARSER}/design-review.md", b"**Status:** \xff\n"),
}
BREAKS["R5"] = _replace("planning/progress.md", "gadgets/7-single-issue", "gadgets/missing")


class TestMalformedTrees:
    @pytest.mark.parametrize("rule", sorted(BREAKS))
    def test_both_commands_print_identical_findings_on_their_own_streams(
        self, sandbox: Sandbox, rule: str
    ) -> None:
        repo = _repo(sandbox, "valid")
        BREAKS[rule](repo)

        status = _run(sandbox, repo, "status")
        verify = _run(sandbox, repo, "verify")

        assert (status.returncode, status.stdout) == (1, "")
        assert verify.returncode == 1 and verify.stderr == ""
        assert status.stderr == verify.stdout
        assert status.stderr.count("\n") == 2
        assert status.stderr.splitlines()[-1].startswith("1 malformed planning record")


def _fix(repo: Path, finding: str) -> None:
    """Apply the fix a finding asks for, as the calling LLM would."""
    match = re.match(r"(?P<path>[^:]+?)(?::(?P<line>\d+))?: (?P<problem>.*?) — ", finding)
    assert match, finding
    path, line, problem = match["path"], match["line"], match["problem"]
    target = repo / path
    if "does not exist" in problem and path.endswith("progress.md"):
        target.write_text("**Last Updated:** 2026-12-17\n\n## Active\n", encoding="utf-8")
    elif "Last Updated" in problem:
        text = target.read_text(encoding="utf-8").replace("**Updated:**", "**Last Updated:**")
        target.write_text(text, encoding="utf-8")
    elif 'no line reads "## Active"' in problem:
        target.write_text(_merge_active_sections(target.read_text(encoding="utf-8")), "utf-8")
    elif problem.startswith("not an entry"):
        lines = target.read_text(encoding="utf-8").split("\n")
        del lines[int(line) - 1]
        target.write_text("\n".join(lines), encoding="utf-8")
    elif "Status" in problem and "status.md" in path:
        target.write_text(target.read_text().replace("**State:**", "**Status:**"), encoding="utf-8")
    elif 'no "**Status:**" line' in problem:
        target.write_text(
            "**Status:** Draft\n" + target.read_text(encoding="utf-8"), encoding="utf-8"
        )
    elif path.endswith("observed-failures.md"):
        _fix_ledger(target)
    else:
        pytest.fail(f"no fix for: {finding}")


def _merge_active_sections(text: str) -> str:
    """Keep one `## Active` holding the body of every `## Active…` section, in file order."""
    head, *sections = re.split(r"^(?=## )", text, flags=re.M)
    active: List[str] = []
    others: List[str] = []
    for section in sections:
        title, _sep, body = section.partition("\n")
        if title.startswith("## Active"):
            active.append(body)
        else:
            others.append(section)
    return head + "## Active\n" + "".join(active) + "".join(others)


def _fix_ledger(path: Path) -> None:
    out: List[str] = []
    seen_status = True
    for line in path.read_text(encoding="utf-8").split("\n"):
        if line.startswith("## "):
            if not seen_status:
                out.append("**Status:** open")
            seen_status = False
            out.append(line)
        elif line.startswith("**Status:**"):
            if not seen_status:
                out.append(line)
            seen_status = True
        else:
            out.append(line)
    if not seen_status:
        out.append("**Status:** open")
    path.write_text("\n".join(out), encoding="utf-8")


class TestSnapshots:
    def test_projctl_snapshot_gives_the_six_findings_of_the_design_example(
        self, sandbox: Sandbox
    ) -> None:
        repo = _repo(sandbox, "projctl_snapshot")

        result = _run(sandbox, repo, "verify")

        base = "planning/widget-goal/milestone-01-build/issues"
        marker = 'no "**Status:**" line within the first 20 lines — add the header line'
        assert result.returncode == 1
        assert result.stdout.splitlines() == [
            'planning/progress.md: no "**Last Updated:**" line — keep one line holding the date',
            'planning/progress.md: no line reads "## Active" (lines 5, 17, 25 open with "## Active")'
            ' — merge the in-flight headings into one "## Active"',
            f"{base}/required-fields/code-review.md: {marker}",
            f"{base}/required-fields/design-review.md: {marker}",
            f"{base}/required-fields/design.md: {marker}",
            f"{base}/template-checks/design.md: {marker}",
            "6 malformed planning records — fix each, then run: projctl planning verify",
        ]

    @pytest.mark.parametrize(
        "fixture, rule_text",
        [
            ("no_progress", "the file does not exist"),
            ("active_work", 'no line reads "## Active"'),
            ("prose_lines", "not an entry"),
            ("state_only", "rename **State:** to **Status:**"),
            ("ledger_malformed", "2 Status lines"),
            ("ledger_malformed", "has no Status line"),
        ],
    )
    def test_snapshot_gives_its_rules_finding(
        self, sandbox: Sandbox, fixture: str, rule_text: str
    ) -> None:
        repo = _repo(sandbox, fixture)

        result = _run(sandbox, repo, "verify")

        assert result.returncode == 1 and rule_text in result.stdout

    @pytest.mark.parametrize("fixture", SNAPSHOTS)
    def test_fixing_each_finding_as_asked_ends_at_exit_0(
        self, sandbox: Sandbox, fixture: str
    ) -> None:
        repo = _repo(sandbox, fixture)

        for _attempt in range(6):
            result = _run(sandbox, repo, "verify")
            if result.returncode == 0:
                break
            for finding in reversed(result.stdout.splitlines()[:-1]):
                _fix(repo, finding)
        else:
            pytest.fail("never reached exit 0")

        assert result.returncode == 0


class TestActiveMerge:
    def test_merging_the_active_sections_exposes_their_prose_as_r4_findings(
        self, sandbox: Sandbox
    ) -> None:
        repo = _repo(sandbox, "projctl_snapshot")
        for finding in _run(sandbox, repo, "verify").stdout.splitlines()[:-1]:
            if "Last Updated" in finding or "## Active" in finding:
                _fix(repo, finding)

        second = _run(sandbox, repo, "verify").stdout.splitlines()

        progress = [line for line in second if line.startswith("planning/progress.md")]
        assert len(progress) == 3 and all(": not an entry" in line for line in progress)

    def test_applying_simultaneous_r4_findings_removes_exactly_the_flagged_lines(
        self, sandbox: Sandbox
    ) -> None:
        repo = _repo(sandbox, "projctl_snapshot")
        for finding in _run(sandbox, repo, "verify").stdout.splitlines()[:-1]:
            if "Last Updated" in finding or "## Active" in finding:
                _fix(repo, finding)
        progress = repo / "planning/progress.md"
        before = progress.read_text(encoding="utf-8").split("\n")
        findings = [
            line
            for line in _run(sandbox, repo, "verify").stdout.splitlines()
            if ": not an entry" in line
        ]
        flagged = {int(line.split(":")[1]) for line in findings}

        for finding in reversed(findings):
            _fix(repo, finding)

        after = progress.read_text(encoding="utf-8").split("\n")
        assert after == [text for number, text in enumerate(before, 1) if number not in flagged]


class TestFixtureHygiene:
    def test_every_fixture_passes_the_guard_with_every_harness_term_listed(
        self, sandbox: Sandbox
    ) -> None:
        sandbox.denylist(*TERMS)
        repo = sandbox.init_repo("guarded")
        shutil.copytree(FIXTURES, repo / "fixtures")

        result = sandbox.projctl(repo, "guard", "scan")

        assert result.returncode == 0, result.stdout

    def test_a_denylisted_term_in_a_fixture_makes_the_guard_name_the_file(
        self, sandbox: Sandbox
    ) -> None:
        sandbox.denylist(TERM_CLIENT)
        repo = sandbox.init_repo("guarded")
        shutil.copytree(FIXTURES, repo / "fixtures")
        leaked = repo / "fixtures/valid/planning/progress.md"
        leaked.write_text(leaked.read_text() + f"\nclient: {TERM_CLIENT}\n", encoding="utf-8")

        result = sandbox.projctl(repo, "guard", "scan")

        assert result.returncode == 1 and "fixtures/valid/planning/progress.md" in result.stdout


class TestWorktrees:
    def test_linked_worktree_reads_main_planning_and_its_own_branch_and_changes(
        self, sandbox: Sandbox, tmp_path: Path
    ) -> None:
        repo = _repo(sandbox, "valid")
        worktree = tmp_path / "wt"
        sandbox.git(repo, "worktree", "add", "-q", "-b", "topic", str(worktree))
        (worktree / "wip.txt").write_text("x", encoding="utf-8")

        data = json.loads(_run(sandbox, worktree, "status", "--json").stdout)

        assert data["repo"] == "repo"
        assert data["branch"] == "topic" and data["changed"] == ["wip.txt"]
        assert len(data["items"]) == 3

    def test_worktree_of_a_separate_git_dir_repository_exits_2_naming_its_planning_path(
        self, sandbox: Sandbox, tmp_path: Path
    ) -> None:
        repo = sandbox.init_repo("sep", "--separate-git-dir", str(tmp_path / "sep.gitdir"))
        shutil.copytree(FIXTURES / "valid", repo, dirs_exist_ok=True)
        _commit(sandbox, repo)
        worktree = tmp_path / "wt"
        sandbox.git(repo, "worktree", "add", "-q", "-b", "topic", str(worktree))

        for command in ("status", "verify"):
            result = _run(sandbox, worktree, command)
            assert result.returncode == 2 and result.stdout == ""
            assert f"{worktree}/planning" in result.stderr


class TestNonUtf8Filename:
    def test_status_exits_0_with_the_path_escaped_in_changed(self, sandbox: Sandbox) -> None:
        repo = _repo(sandbox, "valid")
        Path(os.fsdecode(os.fsencode(repo) + b"/bad\xff.txt")).write_bytes(b"x")

        result = _run(sandbox, repo, "status", "--json")

        assert result.returncode == 0
        assert json.loads(result.stdout)["changed"] == ["bad\\xff.txt"]


class TestCorruptIndex:
    def test_status_exits_2_with_gits_error_while_verify_exits_0(self, sandbox: Sandbox) -> None:
        repo = _repo(sandbox, "valid")
        (repo / ".git/index").write_bytes(b"not an index")

        status = _run(sandbox, repo, "status")
        verify = _run(sandbox, repo, "verify")

        assert (status.returncode, status.stdout) == (2, "")
        assert "git status failed" in status.stderr
        assert verify.returncode == 0


def _snapshot(repo: Path) -> Set[Tuple[str, int, int, str]]:
    files = set()
    for path in repo.rglob("*"):
        if path.is_file():
            stat = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            files.add((path.relative_to(repo).as_posix(), stat.st_size, stat.st_mtime_ns, digest))
    return files


class TestReadOnly:
    @pytest.mark.parametrize("fixture", ["valid", *SNAPSHOTS])
    def test_no_command_changes_any_file_including_git_internals(
        self, sandbox: Sandbox, fixture: str
    ) -> None:
        repo = _repo(sandbox, fixture)
        before = _snapshot(repo)

        for args in (["verify"], ["status"], ["status", "--all", "--json"]):
            _run(sandbox, repo, *args)

        assert _snapshot(repo) == before
