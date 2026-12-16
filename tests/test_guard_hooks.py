"""The three hooks end to end: what they refuse, what they let through, and how they fail."""

import os
import re
import shutil
from pathlib import Path

import pytest

from projctl.handlers.guard import GuardHandler
from projctl.utils import secret_scan
from tests.guard_harness import (
    TERM_CLIENT,
    TERM_FRENCH,
    TERM_GERMAN,
    TERM_RUSSIAN,
    Sandbox,
    work_path,
)

pytestmark = pytest.mark.integration


@pytest.fixture(name="repo")
def repo_fixture(sandbox: Sandbox) -> Path:
    sandbox.denylist(TERM_CLIENT)
    repo = sandbox.init_repo()
    sandbox.seed(repo)
    return repo


@pytest.fixture(name="remote")
def remote_fixture(sandbox: Sandbox, repo: Path) -> Path:
    remote = sandbox.init_repo("remote.git", "--bare")
    sandbox.git(repo, "remote", "add", "origin", str(remote))
    sandbox.git(repo, "push", "-q", "origin", "main")
    return remote


def _remote_ref(sandbox: Sandbox, remote: Path, ref: str) -> str:
    return sandbox.git(remote, "rev-parse", "--verify", "-q", ref, check=False).stdout.strip()


def _push(sandbox: Sandbox, repo: Path, *refs: str, **kwargs):
    return sandbox.git(repo, "push", "origin", *refs, check=False, **kwargs)


def _commit_unchecked(sandbox: Sandbox, repo: Path, name: str, content: str) -> None:
    sandbox.stage(repo, name, content)
    sandbox.git(repo, "commit", "-q", "--no-verify", "-m", f"add {name}")


class TestWholeBlob:
    def test_rename_with_an_edit_is_refused(self, sandbox: Sandbox, repo: Path) -> None:
        body = "".join(f"line {i}\n" for i in range(30))
        _commit_unchecked(sandbox, repo, "old.py", body)
        sandbox.install_guard(repo)
        before = sandbox.head(repo)
        sandbox.git(repo, "mv", "old.py", "new.py")
        sandbox.stage(repo, "new.py", body + f"{TERM_CLIENT}\n")

        sandbox.assert_refused(repo, sandbox.commit(repo), before, "new.py:31:")

    def test_typechange_to_a_symlink_is_refused(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.install_guard(repo)
        before = sandbox.head(repo)
        (repo / "seed.py").unlink()
        os.symlink(work_path(), repo / "seed.py")
        sandbox.git(repo, "add", "--", "seed.py")

        sandbox.assert_refused(repo, sandbox.commit(repo), before, "seed.py: symlink ->")

    def test_new_symlink_to_a_work_path_is_refused(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.install_guard(repo)
        before = sandbox.head(repo)
        os.symlink(work_path(), repo / "link")
        sandbox.git(repo, "add", "--", "link")

        sandbox.assert_refused(repo, sandbox.commit(repo), before, "link: symlink ->")

    def test_leak_already_in_a_touched_file_is_refused(self, sandbox: Sandbox, repo: Path) -> None:
        _commit_unchecked(sandbox, repo, "f.py", f"{TERM_CLIENT}\n")
        sandbox.install_guard(repo)
        before = sandbox.head(repo)
        sandbox.stage(repo, "f.py", f"{TERM_CLIENT}\nunrelated = 1\n")

        sandbox.assert_refused(repo, sandbox.commit(repo), before, "f.py:1:")

    def test_path_name_holding_a_term_is_refused(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.install_guard(repo)
        sandbox.stage(repo, f"docs/{TERM_CLIENT}.md", "nothing here\n")

        before = sandbox.head(repo)

        result = sandbox.commit(repo)

        sandbox.assert_refused(repo, result, before, f"file name docs/{TERM_CLIENT}.md")


class TestRecordedIndex:
    def test_commit_all_refuses_an_unstaged_leak_in_a_tracked_file(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.install_guard(repo)
        sandbox.write(repo, "seed.py", work_path() + "\n")
        before = sandbox.head(repo)

        result = sandbox.commit(repo, "-a", "-m", "all")

        sandbox.assert_refused(repo, result, before, "seed.py:1:")

    def test_commit_of_a_clean_path_ignores_another_staged_leak(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.install_guard(repo)
        sandbox.stage(repo, "leak.py", work_path() + "\n")
        sandbox.write(repo, "seed.py", "x = 2\n")

        result = sandbox.commit(repo, "seed.py", "-m", "clean path")

        assert result.returncode == 0, result.stdout + result.stderr


class TestPolicyAcrossWorktrees:
    def _linked(self, sandbox: Sandbox, repo: Path) -> Path:
        linked = sandbox.root / "linked"
        sandbox.git(repo, "worktree", "add", "-q", "-b", "wt", str(linked))
        return linked

    def test_opt_out_in_the_main_checkout_turns_every_hook_off(
        self, sandbox: Sandbox, repo: Path, remote: Path
    ) -> None:
        sandbox.write(repo, "projctl.yaml", "is_public: false\n")
        sandbox.install_guard(repo)
        linked = self._linked(sandbox, repo)
        sandbox.stage(linked, "leak.py", work_path() + "\n")

        commit = sandbox.commit(linked, "-m", f"about {TERM_CLIENT}")
        push = _push(sandbox, linked, "wt")

        assert commit.returncode == 0, commit.stderr
        assert push.returncode == 0, push.stderr
        assert _remote_ref(sandbox, remote, "refs/heads/wt")
        assert "is_public: false" in commit.stderr

    def test_without_the_key_a_linked_worktree_is_guarded(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.install_guard(repo)
        linked = self._linked(sandbox, repo)
        sandbox.stage(linked, "leak.py", work_path() + "\n")

        before = sandbox.head(linked)

        sandbox.assert_refused(linked, sandbox.commit(linked), before, "leak.py:1:")

    def test_a_worktree_local_opt_out_does_not_count_without_a_main_checkout(
        self, sandbox: Sandbox
    ) -> None:
        repo = sandbox.init_repo("separate", f"--separate-git-dir={sandbox.root / 'separate.git'}")
        sandbox.seed(repo)
        sandbox.install_guard(repo)
        linked = self._linked(sandbox, repo)
        sandbox.write(linked, "projctl.yaml", "is_public: false\n")
        sandbox.stage(linked, "leak.py", work_path() + "\n")

        before = sandbox.head(linked)

        sandbox.assert_refused(linked, sandbox.commit(linked), before, "leak.py:1:")


class TestCommitMessage:
    def _editor(self, sandbox: Sandbox, line: str) -> dict:
        script = sandbox.bin / "editor"
        sandbox.write_executable(
            script,
            '#!/bin/sh\n{ echo "' + line + '"; cat "$1"; } > "$1.new" && mv "$1.new" "$1"\n',
        )
        return {"GIT_EDITOR": str(script)}

    def test_a_term_in_the_message_is_refused(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.install_guard(repo)
        sandbox.stage(repo, "a.py", "a = 1\n")
        before = sandbox.head(repo)

        result = sandbox.commit(repo, "-m", f"fix for {TERM_CLIENT}")

        sandbox.assert_refused(repo, result, before, "message:1:")

    @pytest.mark.parametrize("key, value", [("commentChar", "auto"), ("commentString", ";")])
    def test_the_effective_comment_prefix_hides_the_status_template(
        self, sandbox: Sandbox, repo: Path, key: str, value: str
    ) -> None:
        sandbox.git(repo, "config", f"core.{key}", value)
        sandbox.install_guard(repo)
        sandbox.write(repo, f"{TERM_CLIENT}-notes.md", "untracked\n")
        sandbox.stage(repo, "a.py", "a = 1\n")

        result = sandbox.git(repo, "commit", check=False, env=self._editor(sandbox, "add a module"))

        assert result.returncode == 0, result.stdout + result.stderr

    def test_a_term_in_the_message_body_is_refused_under_an_auto_comment_char(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.git(repo, "config", "core.commentChar", "auto")
        sandbox.install_guard(repo)
        sandbox.stage(repo, "a.py", "a = 1\n")
        before = sandbox.head(repo)
        env = self._editor(sandbox, f"fix for {TERM_CLIENT}")

        result = sandbox.git(repo, "commit", check=False, env=env)

        sandbox.assert_refused(repo, result, before, "message:1:")

    def test_status_template_naming_an_untracked_file_does_not_block(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.install_guard(repo)
        sandbox.write(repo, f"{TERM_CLIENT}-notes.md", "untracked\n")
        sandbox.stage(repo, "a.py", "a = 1\n")

        result = sandbox.git(repo, "commit", check=False, env=self._editor(sandbox, "add a module"))

        assert result.returncode == 0, result.stdout + result.stderr

    def test_a_recorded_comment_line_is_refused_at_push(
        self, sandbox: Sandbox, repo: Path, remote: Path
    ) -> None:
        sandbox.install_guard(repo)
        sandbox.stage(repo, "a.py", "a = 1\n")
        before = _remote_ref(sandbox, remote, "refs/heads/main")

        commit = sandbox.commit(repo, "-m", "subject", "-m", f"# {TERM_CLIENT}")
        push = _push(sandbox, repo, "main")

        assert commit.returncode == 0, commit.stderr
        assert push.returncode != 0
        assert "proprietary identifiers found" in push.stdout + push.stderr
        assert "message:3:" in push.stdout + push.stderr
        assert _remote_ref(sandbox, remote, "refs/heads/main") == before

    def test_the_verbose_diff_below_the_scissors_is_not_matched(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.install_guard(repo)
        (repo / ".git" / "hooks" / "pre-commit").unlink()
        sandbox.stage(repo, "a.py", f"{TERM_CLIENT} = 1\n")

        result = sandbox.git(
            repo, "commit", "-v", check=False, env=self._editor(sandbox, "add a module")
        )

        assert result.returncode == 0, result.stdout + result.stderr


class TestPrePush:
    @pytest.fixture(autouse=True)
    def _installed(self, sandbox: Sandbox, repo: Path, remote: Path) -> None:
        sandbox.install_guard(repo)

    def _assert_refused(self, sandbox: Sandbox, repo: Path, remote: Path, ref: str, **kwargs):
        target = ref.split(":")[-1]
        full = target if target.startswith("refs/") else f"refs/heads/{target}"
        before = _remote_ref(sandbox, remote, full)

        result = _push(sandbox, repo, ref, **kwargs)

        assert result.returncode != 0, result.stdout + result.stderr
        assert "proprietary identifiers found" in result.stdout + result.stderr
        assert _remote_ref(sandbox, remote, full) == before

    @pytest.mark.parametrize("operation", ["cherry-pick", "rebase"])
    def test_a_commit_that_skipped_pre_commit_is_refused(
        self, sandbox: Sandbox, repo: Path, remote: Path, operation: str
    ) -> None:
        sandbox.git(repo, "checkout", "-q", "-b", "side")
        _commit_unchecked(sandbox, repo, "leak.py", work_path() + "\n")
        sandbox.git(repo, "checkout", "-q", "main")
        _commit_unchecked(sandbox, repo, "other.py", "o = 1\n")
        if operation == "cherry-pick":
            sandbox.git(repo, "cherry-pick", "side")
        else:
            sandbox.git(repo, "checkout", "-q", "side")
            sandbox.git(repo, "rebase", "-q", "main")
            sandbox.git(repo, "checkout", "-q", "main")
            sandbox.git(repo, "merge", "-q", "--ff-only", "side")

        self._assert_refused(sandbox, repo, remote, "main")

    def test_a_leak_added_then_removed_in_unpushed_commits_is_refused(
        self, sandbox: Sandbox, repo: Path, remote: Path
    ) -> None:
        _commit_unchecked(sandbox, repo, "f.py", work_path() + "\n")
        _commit_unchecked(sandbox, repo, "f.py", "clean\n")

        self._assert_refused(sandbox, repo, remote, "main")

    def test_a_deletion_push_passes(self, sandbox: Sandbox, repo: Path, remote: Path) -> None:
        sandbox.git(repo, "push", "-q", "origin", "main:doomed")

        result = _push(sandbox, repo, ":doomed")

        assert result.returncode == 0, result.stdout + result.stderr
        assert not _remote_ref(sandbox, remote, "refs/heads/doomed")

    def test_commits_already_on_a_remote_are_not_reread(self, sandbox: Sandbox, repo: Path) -> None:
        _commit_unchecked(sandbox, repo, "old.py", work_path() + "\n")
        sandbox.git(repo, "push", "-q", "--no-verify", "origin", "main")
        _commit_unchecked(sandbox, repo, "new.py", "n = 1\n")

        result = _push(sandbox, repo, "main")

        assert result.returncode == 0, result.stdout + result.stderr

    def test_a_ref_name_holding_a_term_is_refused(
        self, sandbox: Sandbox, repo: Path, remote: Path
    ) -> None:
        self._assert_refused(sandbox, repo, remote, f"main:{TERM_CLIENT}-branch")

    def test_an_author_email_holding_a_term_is_refused(
        self, sandbox: Sandbox, repo: Path, remote: Path
    ) -> None:
        sandbox.stage(repo, "a.py", "a = 1\n")
        sandbox.git(
            repo,
            "commit",
            "-q",
            "--no-verify",
            "-m",
            "m",
            env={"GIT_AUTHOR_EMAIL": f"dev@{TERM_CLIENT}.example"},
        )

        self._assert_refused(sandbox, repo, remote, "main")

    def test_an_annotated_tag_message_holding_a_term_is_refused(
        self, sandbox: Sandbox, repo: Path, remote: Path
    ) -> None:
        sandbox.git(repo, "tag", "-a", "v1", "-m", f"release for {TERM_CLIENT}")

        self._assert_refused(sandbox, repo, remote, "refs/tags/v1")

    @pytest.mark.parametrize("target", ["HEAD^{tree}", "HEAD:seed.py"], ids=["tree", "blob"])
    def test_a_clean_tag_of_a_non_commit_is_pushed(
        self, sandbox: Sandbox, repo: Path, remote: Path, target: str
    ) -> None:
        sandbox.git(repo, "tag", "-a", "v1", target, "-m", "snapshot")

        result = _push(sandbox, repo, "refs/tags/v1")

        assert result.returncode == 0, result.stdout + result.stderr
        assert _remote_ref(sandbox, remote, "refs/tags/v1")

    @pytest.mark.parametrize("target", ["HEAD^{tree}", "HEAD:seed.py"], ids=["tree", "blob"])
    def test_a_denylisted_tag_of_a_non_commit_is_a_finding(
        self, sandbox: Sandbox, repo: Path, remote: Path, target: str
    ) -> None:
        sandbox.git(repo, "tag", "-a", "v1", target, "-m", f"for {TERM_CLIENT}")

        result = _push(sandbox, repo, "refs/tags/v1")

        assert result.returncode != 0
        assert "proprietary identifiers found" in result.stdout + result.stderr
        assert re.search(r"tag \w{8} message:1:", result.stdout + result.stderr)
        assert not _remote_ref(sandbox, remote, "refs/tags/v1")

    def test_a_blob_shared_by_commits_and_paths_is_reported_at_each(
        self, sandbox: Sandbox, repo: Path, remote: Path
    ) -> None:
        _commit_unchecked(sandbox, repo, "a.py", f"{TERM_CLIENT}\n")
        first = sandbox.head(repo)[:8]
        _commit_unchecked(sandbox, repo, "b.py", f"{TERM_CLIENT}\n")
        second = sandbox.head(repo)[:8]

        result = _push(sandbox, repo, "main")

        assert result.returncode != 0
        assert "proprietary identifiers found" in result.stdout + result.stderr
        assert f"{first} a.py:1:" in result.stdout + result.stderr
        assert f"{second} b.py:1:" in result.stdout + result.stderr

    def test_an_unchanged_line_is_scanned_for_secrets_once_per_push(
        self, sandbox: Sandbox, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        body = "".join(f"value_{i} = {i}\n" for i in range(20))
        _commit_unchecked(sandbox, repo, "f.py", body)
        _commit_unchecked(sandbox, repo, "f.py", body + "extra = 1\n")
        seen: list = []
        real = secret_scan.scan_line

        def counting(line: str):
            seen.append(line)
            return real(line)

        monkeypatch.setattr(secret_scan, "scan_line", counting)
        monkeypatch.setenv("HOME", str(sandbox.home))
        monkeypatch.chdir(repo)
        tip = sandbox.head(repo)

        code = GuardHandler().pre_push(f"refs/heads/main {tip} refs/heads/main {'0' * 40}\n")

        assert code == 0
        assert seen.count("value_7 = 7") == 1

    def test_an_orphan_root_commit_is_scanned(
        self, sandbox: Sandbox, repo: Path, remote: Path
    ) -> None:
        sandbox.git(repo, "checkout", "-q", "--orphan", "fresh")
        sandbox.git(repo, "rm", "-q", "-rf", ".")
        _commit_unchecked(sandbox, repo, "root.py", f"{TERM_CLIENT}\n")

        self._assert_refused(sandbox, repo, remote, "fresh")
        assert not _remote_ref(sandbox, remote, "refs/heads/fresh")


_HIDDEN = f"\0{TERM_CLIENT}\n"
_VISIBLE = f"{TERM_CLIENT}\n" + " " * 8000 + "\0"


@pytest.mark.parametrize("mode", ["index", "sweep", "push"])
@pytest.mark.parametrize(
    "content, code", [(_HIDDEN, 0), (_VISIBLE, 1)], ids=["nul-early", "nul-late"]
)
def test_binary_is_decided_by_the_first_8000_bytes(
    sandbox: Sandbox, repo: Path, remote: Path, mode: str, content: str, code: int
) -> None:
    sandbox.stage(repo, "data.bin", content)

    if mode == "index":
        result = sandbox.projctl(repo, "guard", "hook", "pre-commit")
    elif mode == "sweep":
        result = sandbox.projctl(repo, "guard", "scan")
    else:
        sandbox.git(repo, "commit", "-q", "-m", "data")
        sha = sandbox.head(repo)
        result = sandbox.projctl(
            repo,
            "guard",
            "hook",
            "pre-push",
            "origin",
            str(remote),
            stdin=f"refs/heads/main {sha} refs/heads/main {'0' * 40}\n",
        )

    assert result.returncode == code, result.stdout + result.stderr


def test_every_staged_path_sharing_a_leaking_blob_is_reported(sandbox: Sandbox, repo: Path) -> None:
    sandbox.stage(repo, "one.py", work_path() + "\n")
    sandbox.stage(repo, "two.py", work_path() + "\n")

    result = sandbox.projctl(repo, "guard", "hook", "pre-commit")

    assert result.returncode == 1
    assert "one.py:1:" in result.stdout
    assert "two.py:1:" in result.stdout


def test_sweep_refuses_an_untracked_leak(sandbox: Sandbox, repo: Path) -> None:
    sandbox.write(repo, "scratch.txt", work_path() + "\n")

    assert sandbox.projctl(repo, "guard", "scan").returncode == 1


class TestUnreadableGit:
    def _fault(self, sandbox: Sandbox, subcommand: str) -> dict:
        """A git that fails one subcommand, visible to the guard but not to the outer git."""
        directory = sandbox.root / "fault"
        directory.mkdir(exist_ok=True)
        sandbox.write_executable(
            directory / "git",
            "#!/bin/sh\n"
            f'for a in "$@"; do [ "$a" = "{subcommand}" ] && '
            '{ echo "injected failure" >&2; exit 128; }; done\n'
            f'exec {shutil.which("git")} "$@"\n',
        )
        return {"GUARD_FAULT_BIN": str(directory)}

    @pytest.mark.parametrize("subcommand", ["diff-index", "cat-file"])
    def test_a_failing_read_stops_the_commit(
        self, sandbox: Sandbox, repo: Path, subcommand: str
    ) -> None:
        sandbox.install_guard(repo)
        sandbox.stage(repo, "a.py", "a = 1\n")
        before = sandbox.head(repo)
        env = self._fault(sandbox, subcommand)

        hook = sandbox.projctl(repo, "guard", "hook", "pre-commit", env=env)
        commit = sandbox.commit(repo, env=env)

        assert hook.returncode == 2
        assert f"git {subcommand} failed" in hook.stderr
        assert commit.returncode != 0
        assert sandbox.head(repo) == before

    def test_a_failing_listing_stops_the_sweep(self, sandbox: Sandbox, repo: Path) -> None:
        result = sandbox.projctl(repo, "guard", "scan", env=self._fault(sandbox, "ls-files"))

        assert result.returncode == 2
        assert "git ls-files failed" in result.stderr
        assert "working tree clean" not in result.stdout

    @pytest.mark.parametrize("subcommand", ["rev-list", "diff-tree", "cat-file"])
    def test_a_failing_read_stops_the_push(
        self, sandbox: Sandbox, repo: Path, remote: Path, subcommand: str
    ) -> None:
        sandbox.install_guard(repo)
        _commit_unchecked(sandbox, repo, "a.py", "a = 1\n")
        before = _remote_ref(sandbox, remote, "refs/heads/main")

        result = _push(sandbox, repo, "main", env=self._fault(sandbox, subcommand))

        assert result.returncode != 0
        assert f"git {subcommand} failed" in result.stderr
        assert _remote_ref(sandbox, remote, "refs/heads/main") == before

    def _drop_object(self, sandbox: Sandbox, repo: Path, spec: str) -> None:
        oid = sandbox.git(repo, "rev-parse", spec).stdout.strip()
        (repo / ".git" / "objects" / oid[:2] / oid[2:]).unlink()

    def test_a_missing_staged_object_stops_the_commit(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.install_guard(repo)
        sandbox.stage(repo, "a.py", "a = 1\n")
        self._drop_object(sandbox, repo, ":a.py")
        before = sandbox.head(repo)

        hook = sandbox.projctl(repo, "guard", "hook", "pre-commit")
        commit = sandbox.commit(repo)

        assert hook.returncode == 2
        assert "is missing" in hook.stderr
        assert commit.returncode != 0
        assert sandbox.head(repo) == before

    def test_a_missing_pushed_object_stops_the_push(
        self, sandbox: Sandbox, repo: Path, remote: Path
    ) -> None:
        sandbox.install_guard(repo)
        _commit_unchecked(sandbox, repo, "a.py", "a = 1\n")
        self._drop_object(sandbox, repo, "HEAD:a.py")
        before = _remote_ref(sandbox, remote, "refs/heads/main")

        result = _push(sandbox, repo, "main")

        assert result.returncode != 0
        assert "is missing" in result.stderr
        assert _remote_ref(sandbox, remote, "refs/heads/main") == before


@pytest.mark.parametrize("ref_line", ["refs/heads/main", "a b c d e"])
def test_a_malformed_pre_push_ref_line_cannot_scan(
    sandbox: Sandbox, repo: Path, ref_line: str
) -> None:
    result = sandbox.projctl(
        repo, "guard", "hook", "pre-push", "origin", "url", stdin=f"{ref_line}\n"
    )

    assert result.returncode == 2
    assert "unrecognized pre-push ref line" in result.stderr


def test_a_tracked_path_that_is_not_a_regular_file_cannot_be_swept(
    sandbox: Sandbox, repo: Path
) -> None:
    (repo / "seed.py").unlink()
    os.mkfifo(repo / "seed.py")

    result = sandbox.projctl(repo, "guard", "scan")

    assert result.returncode == 2
    assert "not a regular file" in result.stderr


class TestShimWithoutAGuard:
    def test_projctl_missing_from_path_exits_2_and_blocks(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.install_guard(repo)
        sandbox.stage(repo, "a.py", "a = 1\n")
        before = sandbox.head(repo)
        env = {"PATH": "/usr/bin:/bin"}

        shim = sandbox.run(repo, ["sh", ".git/hooks/pre-commit"], env=env)
        commit = sandbox.commit(repo, env=env)

        assert shim.returncode == 2
        assert "projctl is not on PATH" in shim.stderr
        assert commit.returncode != 0
        assert sandbox.head(repo) == before

    def test_a_projctl_without_guard_exits_2_and_blocks(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.install_guard(repo)
        sandbox.stage(repo, "a.py", "a = 1\n")
        before = sandbox.head(repo)
        sandbox.write_executable(
            sandbox.bin / "projctl",
            "#!/usr/bin/env python3\n"
            "import argparse\n"
            "p = argparse.ArgumentParser(prog='projctl')\n"
            "p.add_subparsers(dest='command').add_parser('create')\n"
            "p.parse_args()\n",
        )

        shim = sandbox.run(repo, ["sh", ".git/hooks/pre-commit"])
        commit = sandbox.commit(repo)

        assert shim.returncode == 2
        assert "invalid choice" in shim.stderr
        assert commit.returncode != 0
        assert sandbox.head(repo) == before


@pytest.mark.parametrize("term", [TERM_FRENCH, TERM_RUSSIAN, TERM_GERMAN])
def test_a_non_ascii_term_is_refused_under_the_c_locale(
    sandbox: Sandbox, repo: Path, term: str
) -> None:
    sandbox.denylist(term)
    sandbox.install_guard(repo)
    sandbox.stage(repo, "a.md", f"{term.upper()}\n")
    before = sandbox.head(repo)

    # Without these two, Python turns UTF-8 mode on under LC_ALL=C and hides the locale.
    env = {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}

    sandbox.assert_refused(repo, sandbox.commit(repo, env=env), before, "a.md:1:")
