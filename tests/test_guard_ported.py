"""The branch guard's behaviour, held by `projctl guard`: real git, real installed shims."""

import os
from pathlib import Path
from typing import Optional, Tuple

import pytest

from projctl.handlers.guard_install import DENYLIST_TEMPLATE
from tests.guard_harness import (
    TERM_BRACKETED,
    TERM_CLIENT,
    TERM_DOTTED,
    TERM_HASH,
    TERM_HOST,
    TERM_PHRASE,
    Sandbox,
    work_path,
)

pytestmark = pytest.mark.integration


@pytest.fixture(name="repo")
def repo_fixture(sandbox: Sandbox) -> Path:
    return sandbox.init_repo()


def _run(
    sandbox: Sandbox, repo: Path, *, staged: bool, cwd: Optional[Path] = None
) -> Tuple[int, str, str]:
    args = ("guard", "hook", "pre-commit") if staged else ("guard", "scan")
    result = sandbox.projctl(cwd or repo, *args)
    return result.returncode, result.stdout, result.stderr


class TestStructuralPattern:
    def test_clean_staged_file_passes(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.denylist(TERM_HOST)
        sandbox.stage(repo, "clean.py", "x = 1\n")

        code, out, err = _run(sandbox, repo, staged=True)

        assert (code, out, err) == (0, "", "")

    def test_work_path_blocks_and_names_file_and_line(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.stage(repo, "leak.py", f"# see {work_path(tail='secretproj/notes.md')}\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "leak.py:1:" in out
        assert work_path(tail="secretproj") in out

    @pytest.mark.parametrize(
        "path, blocked",
        [
            (work_path("alice", "x"), True),
            (work_path("bob-jr", "x"), True),
            (work_path("alice.smith", "x"), True),
            (work_path("1alice", "x"), True),
            (work_path("a_b", "x"), True),
            ("/home/alice/projects/x", False),
            ("/home/alice/workspace/x", False),
            ("/homeless/alice/" + "work/x", False),
        ],
    )
    def test_structural_pattern_boundaries(
        self, sandbox: Sandbox, repo: Path, path: str, blocked: bool
    ) -> None:
        sandbox.stage(repo, "f.py", f"{path}\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == (1 if blocked else 0), f"{path} -> {out}"

    @pytest.mark.parametrize("name", ["only.py", "my file.py", "--quiet"])
    def test_hit_names_the_file_whatever_its_name(
        self, sandbox: Sandbox, repo: Path, name: str
    ) -> None:
        sandbox.stage(repo, name, work_path("gina", "q") + "\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert f"{name}:1:" in out


class TestIndexIsScannedNotWorktree:
    def test_leak_staged_then_cleaned_in_worktree_is_blocked(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.stage(repo, "leak.py", work_path() + "\n")
        sandbox.write(repo, "leak.py", "totally clean\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "leak.py:1:" in out

    def test_clean_index_with_dirty_worktree_is_not_blocked(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.stage(repo, "f.py", "clean\n")
        sandbox.write(repo, "f.py", work_path(tail="notyetstaged") + "\n")

        code, out, err = _run(sandbox, repo, staged=True)

        assert code == 0, out + err

    def test_staged_symlink_is_judged_by_its_own_blob(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.write(repo, "real.txt", work_path("eve") + "\n")
        os.symlink("real.txt", repo / "link.txt")
        sandbox.git(repo, "add", "--", "link.txt")

        code, out, err = _run(sandbox, repo, staged=True)

        assert code == 0, out + err

    def test_symlink_whose_target_is_a_work_path_is_blocked(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        os.symlink(work_path("dan", "secretproj/config.yaml"), repo / "cfg.yaml")
        sandbox.git(repo, "add", "--", "cfg.yaml")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "cfg.yaml: symlink -> " in out

    def test_typechange_to_a_leaking_symlink_is_scanned(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.seed(repo, "t.txt", "harmless\n")
        (repo / "t.txt").unlink()
        os.symlink(work_path("dan", "secret/target.txt"), repo / "t.txt")
        sandbox.git(repo, "add", "--", "t.txt")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "t.txt" in out


class TestDenylistedTerms:
    def test_denylisted_term_blocks(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.denylist(TERM_HOST)
        sandbox.stage(repo, "handler.py", f"# verified against {TERM_HOST}\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "handler.py:1:" in out
        assert TERM_HOST in out

    def test_term_matching_is_case_insensitive(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.denylist(TERM_HOST)
        sandbox.stage(repo, "handler.py", f"# host: {TERM_HOST.upper()}\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert TERM_HOST.upper() in out

    def test_term_is_matched_literally_not_as_a_regex(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.denylist(TERM_DOTTED)
        sandbox.stage(repo, "a.py", f"{TERM_DOTTED.replace('.', 'X')} is unrelated\n")

        code, out, err = _run(sandbox, repo, staged=True)

        assert code == 0, out + err

    def test_a_bracketed_term_is_matched_literally(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.denylist(TERM_BRACKETED)
        sandbox.stage(repo, "b.py", f"the {TERM_BRACKETED} group\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "b.py:1:" in out

    def test_multi_word_term_matches_the_phrase_not_its_words(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.denylist(TERM_PHRASE)
        sandbox.stage(repo, "hit.py", f"reviewed by {TERM_PHRASE.lower()}\n")
        code, out, _ = _run(sandbox, repo, staged=True)
        assert code == 1
        assert "hit.py:1:" in out

        sandbox.git(repo, "rm", "-q", "-f", "--", "hit.py")
        first, second, third = TERM_PHRASE.split()
        sandbox.stage(repo, "miss.py", f"{first} skies for the {second} of {third}\n")

        code, out, err = _run(sandbox, repo, staged=True)
        assert code == 0, out + err

    def test_trailing_comment_is_stripped_from_a_term(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.denylist(f"{TERM_HOST}    # internal hostname")
        sandbox.stage(repo, "c.py", f"host = {TERM_HOST}\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "c.py:1:" in out

    def test_whole_line_comment_does_not_become_a_term(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.denylist("# TODO", TERM_HOST)
        sandbox.stage(repo, "d.py", "# TODO: refactor this\n")

        code, out, err = _run(sandbox, repo, staged=True)

        assert code == 0, out + err

    def test_a_term_beginning_with_a_hash_is_not_discarded(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.denylist(f"  {TERM_HASH}")
        sandbox.stage(repo, "e.py", f"see {TERM_HASH} for details\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "e.py:1:" in out

    def test_absent_denylist_warns_and_still_runs_the_structural_rule(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.stage(repo, "leak.py", work_path("bob", "thing") + "\n")

        code, out, err = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "leak.py:1:" in out
        assert "literal-term checking is OFF" in err

    @pytest.mark.parametrize(
        "body",
        ["", "# nothing configured yet\n\n   \n", DENYLIST_TEMPLATE],
        ids=["zero-byte", "comment-only", "seeded-template"],
    )
    def test_denylist_without_terms_warns_and_blocks_nothing(
        self, sandbox: Sandbox, repo: Path, body: str
    ) -> None:
        sandbox.denylist(raw=body.encode())
        sandbox.stage(repo, "clean.py", 'HOST = "host.example.org"\n')

        code, out, err = _run(sandbox, repo, staged=True)

        assert code == 0, out
        assert "literal-term checking is OFF" in err


class TestFileSelection:
    def test_sweep_scans_tracked_files(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.seed(repo, "tracked.py", work_path("carol", "x") + "\n")

        code, out, _ = _run(sandbox, repo, staged=False)

        assert code == 1
        assert "tracked.py:1:" in out
        assert "working tree" in out

    def test_sweep_scans_untracked_files(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.seed(repo)
        sandbox.write(repo, "brand-new.py", work_path("dave", "y") + "\n")

        code, out, _ = _run(sandbox, repo, staged=False)

        assert code == 1
        assert "brand-new.py:1:" in out

    @pytest.mark.parametrize("content", [work_path("frank", "notes"), TERM_HOST])
    def test_sweep_from_a_subdirectory_scans_the_whole_tree(
        self, sandbox: Sandbox, repo: Path, content: str
    ) -> None:
        sandbox.denylist(TERM_HOST)
        sandbox.seed(repo, "sub/dir/leaky.py", content + "\n")

        code, out, _ = _run(sandbox, repo, staged=False, cwd=repo / "sub" / "dir")

        assert code == 1
        assert "sub/dir/leaky.py:1:" in out

    def test_denylist_applies_in_a_linked_worktree(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.denylist(TERM_HOST)
        sandbox.seed(repo)
        linked = sandbox.root / "linked"
        sandbox.git(repo, "worktree", "add", "-q", "-b", "wt", str(linked))
        sandbox.stage(linked, "a.py", f"host {TERM_HOST}\n")

        code, out, _ = _run(sandbox, repo, staged=True, cwd=linked)

        assert code == 1
        assert "a.py:1:" in out

    def test_gitignored_file_is_not_swept(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.seed(repo, ".gitignore", "ignored-artifacts/\n")
        sandbox.write(repo, "ignored-artifacts/n.md", work_path("eve", "z") + "\n")

        code, out, err = _run(sandbox, repo, staged=False)

        assert code == 0, out + err

    def test_force_added_ignored_file_is_scanned_at_commit_time(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.seed(repo, ".gitignore", "ignored-artifacts/\n")
        sandbox.write(repo, "ignored-artifacts/n.md", work_path("eve", "z") + "\n")
        sandbox.git(repo, "add", "-f", "--", "ignored-artifacts/n.md")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "ignored-artifacts/n.md:1:" in out

    @pytest.mark.parametrize("content", [work_path("frank", "bin"), TERM_HOST])
    def test_binary_file_produces_no_report_on_either_stream(
        self, sandbox: Sandbox, repo: Path, content: str
    ) -> None:
        sandbox.denylist(TERM_HOST)
        (repo / "blob.bin").write_bytes(b"\x00\x01" + content.encode() + b"\x00")
        sandbox.git(repo, "add", "--", "blob.bin")

        code, out, err = _run(sandbox, repo, staged=True)

        assert (code, out, err) == (0, "", "")

    def test_binary_file_does_not_suppress_a_sibling_text_hit(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        (repo / "blob.bin").write_bytes(b"\x00\x01" + work_path().encode())
        sandbox.git(repo, "add", "--", "blob.bin")
        sandbox.stage(repo, "text.py", work_path("frank", "other") + "\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "text.py:1:" in out
        assert "blob.bin" not in out

    def test_staged_rename_of_a_leaking_file_is_scanned(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.seed(repo, "old.py", work_path("carol", "x") + "\n")
        sandbox.git(repo, "mv", "old.py", "new.py")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "new.py:1:" in out

    def test_index_only_deletion_is_not_scanned(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.denylist(TERM_HOST)
        sandbox.seed(repo, "gone.py", work_path("carol", "x") + "\n")
        sandbox.git(repo, "rm", "-q", "--", "gone.py")

        code, out, err = _run(sandbox, repo, staged=True)

        assert (code, err) == (0, ""), out

    def test_staged_file_removed_from_disk_is_scanned_from_the_index(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.stage(repo, "vanish.py", work_path("carol", "x") + "\n")
        (repo / "vanish.py").unlink()

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "vanish.py:1:" in out

    def test_a_modification_to_a_tracked_file_is_scanned(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.seed(repo, "cfg.py", "clean = True\n")
        sandbox.stage(repo, "cfg.py", f"clean = True\n# {work_path()}\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "cfg.py:2:" in out

    def test_every_path_of_a_large_staged_set_is_scanned(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        leaking = {0, 199, 399, 400, 401, 599, 799}
        for index in range(800):
            body = work_path(tail=f"at{index:03d}") if index in leaking else f"clean {index}"
            sandbox.write(repo, f"f{index:03d}.txt", body + "\n")
        sandbox.git(repo, "add", "-A")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert not [i for i in sorted(leaking) if f"f{i:03d}.txt:1:" not in out]

    def test_running_outside_a_git_worktree_cannot_scan(self, sandbox: Sandbox) -> None:
        outside = sandbox.root / "not-a-repo"
        outside.mkdir()

        code, out, err = _run(sandbox, outside, staged=False)

        assert (code, out) == (2, "")
        assert "could not scan" in err


class TestFilenamesThatLookLikeMagic:
    def test_a_file_named_like_exclude_magic_does_not_unguard_its_sibling(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.stage(repo, "handler.py", work_path() + "\n")
        sandbox.stage(repo, ":^handler.py", "")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "handler.py:1:" in out

    def test_a_file_whose_name_is_pathspec_magic_is_scanned(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.stage(repo, ":config.py", work_path() + "\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert ":config.py:1:" in out


class TestAttributesAndReadability:
    @pytest.mark.parametrize("attribute", ["-diff", "binary"])
    def test_text_marked_binary_by_gitattributes_is_still_matched(
        self, sandbox: Sandbox, repo: Path, attribute: str
    ) -> None:
        sandbox.seed(repo, ".gitattributes", f"*.md {attribute}\n")
        sandbox.stage(repo, "notes.md", work_path() + "\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "notes.md:1:" in out

    def test_an_ordinary_gitattributes_entry_does_not_block(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.seed(repo, ".gitattributes", "*.md text\n")
        sandbox.stage(repo, "n.md", "hello\n")

        code, out, err = _run(sandbox, repo, staged=True)

        assert code == 0, out + err

    def test_an_unreadable_file_cannot_be_scanned(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.seed(repo, "secret.md", "x\n")
        (repo / "secret.md").chmod(0o000)
        try:
            code, out, err = _run(sandbox, repo, staged=False)
        finally:
            (repo / "secret.md").chmod(0o644)

        assert code == 2
        assert "cannot read secret.md" in err
        assert "working tree clean" not in out


class TestSweepChecksSymlinks:
    def test_sweep_reports_a_committed_leaking_symlink(self, sandbox: Sandbox, repo: Path) -> None:
        os.symlink(work_path("dan", "secretproj/config.yaml"), repo / "cfg.yaml")
        sandbox.git(repo, "add", "-A")
        sandbox.git(repo, "commit", "-q", "-m", "seed")

        code, out, _ = _run(sandbox, repo, staged=False)

        assert code == 1
        assert "symlink target path" in out
        assert "cfg.yaml" in out
        assert "working tree clean" not in out

    def test_symlink_target_carrying_a_term_is_blocked(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.denylist(TERM_HOST)
        os.symlink(f"//{TERM_HOST}/share/notes.md", repo / "linky")
        sandbox.git(repo, "add", "-A")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "linky" in out


class TestReport:
    def test_both_rules_hitting_prints_one_header_and_the_remediation(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.denylist(TERM_HOST)
        sandbox.stage(repo, "s.py", work_path("bob", "thing") + "\n")
        sandbox.stage(repo, "d.py", f"host {TERM_HOST}\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert out.count("proprietary identifiers found") == 1
        assert "s.py:1:" in out and "d.py:1:" in out
        assert "work-path pattern (hardcoded in" in out
        assert "denylisted term (" in out
        assert "Add a denylist term:" in out

    def test_a_structural_hit_is_not_also_reported_as_a_term(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.denylist(TERM_CLIENT)
        sandbox.stage(repo, "s.py", work_path() + "\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "work-path pattern" in out
        assert "denylisted term (" not in out

    def test_a_term_hit_is_not_also_reported_as_a_work_path(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.denylist(TERM_HOST)
        sandbox.stage(repo, "d.py", f"host {TERM_HOST}\n")

        code, out, _ = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "denylisted term" in out
        assert "work-path pattern (hardcoded" not in out

    def test_a_clean_sweep_reports_the_active_term_count(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.denylist(TERM_CLIENT, TERM_HOST, TERM_PHRASE)
        sandbox.seed(repo, "ok.py")

        code, out, _ = _run(sandbox, repo, staged=False)

        assert code == 0
        assert "working tree clean (3 denylist term(s) active)" in out


class TestDenylistFile:
    @pytest.mark.parametrize(
        "raw",
        [
            f"{TERM_HOST}# internal hostname\n".encode(),
            b"\xef\xbb\xbf" + f"{TERM_HOST}\n".encode(),
            f"{TERM_HOST}\r\n".encode(),
            f"{TERM_HOST}   \n".encode(),
            TERM_HOST.encode(),
        ],
        ids=["glued-comment", "bom", "crlf", "trailing-space", "no-final-newline"],
    )
    def test_line_shapes_still_yield_the_term(
        self, sandbox: Sandbox, repo: Path, raw: bytes
    ) -> None:
        sandbox.denylist(raw=raw)
        sandbox.stage(repo, "b.py", f"host = {TERM_HOST}\n")

        code, out, err = _run(sandbox, repo, staged=True)

        assert code == 1
        assert "b.py:1:" in out
        assert "checking is OFF" not in err

    @pytest.mark.parametrize("mode", [0o000, 0o640, 0o604, 0o644])
    def test_a_denylist_that_cannot_be_trusted_stops_the_run(
        self, sandbox: Sandbox, repo: Path, mode: int
    ) -> None:
        path = sandbox.denylist(TERM_HOST)
        sandbox.stage(repo, "l.py", f"host = {TERM_HOST}\n")
        path.chmod(mode)

        code, _, err = _run(sandbox, repo, staged=True)

        assert code == 2
        assert str(path) in err
        assert "checking is OFF" not in err


class TestInstalledAsGitHook:
    def test_commit_is_blocked_and_head_does_not_move(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.install_guard(repo)
        sandbox.seed(repo)
        before = sandbox.head(repo)
        sandbox.stage(repo, "leak.py", work_path() + "\n")

        sandbox.assert_refused(repo, sandbox.commit(repo), before, "leak.py:1:")

    def test_commit_succeeds_once_the_identifier_is_replaced(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.install_guard(repo)
        sandbox.stage(repo, "leak.py", work_path() + "\n")
        sandbox.assert_refused(repo, sandbox.commit(repo), sandbox.head(repo), "leak.py:1:")

        sandbox.stage(repo, "leak.py", "/home/alice/projects/myproject/x\n")
        result = sandbox.commit(repo)

        assert result.returncode == 0, result.stdout + result.stderr

    @pytest.mark.parametrize("change", ["amend", "deletion"])
    def test_commit_with_no_new_content_ignores_untracked_files(
        self, sandbox: Sandbox, repo: Path, change: str
    ) -> None:
        sandbox.install_guard(repo)
        sandbox.seed(repo)
        sandbox.write(repo, "scratch.md", work_path("bob", "todo") + "\n")
        if change == "deletion":
            sandbox.git(repo, "rm", "-q", "--", "seed.py")
            args = ("-m", "delete only")
        else:
            args = ("--amend", "-m", "reworded")

        result = sandbox.commit(repo, *args)

        assert result.returncode == 0, result.stdout + result.stderr

    def test_commit_only_a_leaking_path_is_blocked(self, sandbox: Sandbox, repo: Path) -> None:
        sandbox.install_guard(repo)
        sandbox.seed(repo)
        sandbox.stage(repo, "leak.py", work_path() + "\n")
        before = sandbox.head(repo)

        result = sandbox.commit(repo, "--only", "leak.py", "-m", "only")

        sandbox.assert_refused(repo, result, before, "leak.py:1:")
