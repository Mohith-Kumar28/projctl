"""Tests for projctl.handlers.planning_status — validation pass and status report."""

import os
import socket
import subprocess
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import pytest

from projctl.exceptions import PlatformError
from projctl.handlers import planning_status as ps
from projctl.utils import planning_tree
from projctl.handlers.planning_status import (
    ITEM_FIELDS,
    REPORT_FIELDS,
    SCOPE_ALL,
    PlanningRecordError,
    PlanningStatusHandler,
    parse_porcelain_v2,
    scan_ledger,
)

GIT_CLEAN = "# branch.oid abc\0# branch.head main\0"
FOLDER = "planning/g/m/issues/one"
PROGRESS = (
    "# Progress\n\n**Last Updated:** 2026-12-17\n\n## Active\n\n"
    f"- `{FOLDER}/` — in review\n  - on-device: run\n\n## Done\n"
)
LEDGER = "## 2026-12-01 symptom\n\n**Status:** open\n"


def _write(root: Path, rel: str, text: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _valid_tree(root: Path) -> None:
    _write(root, "planning/progress.md", PROGRESS)
    _write(root, f"{FOLDER}/design.md", "# D\n\n**Status:** Draft — v2\n")


@pytest.fixture(name="repo")
def repo_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(ps, "get_repo_root", lambda cwd=None, **_kw: tmp_path)
    monkeypatch.setattr(ps, "_run_git", lambda args, cwd: GIT_CLEAN)
    return tmp_path


def _findings(root: Path) -> List[Tuple[str, str, Optional[int]]]:
    with pytest.raises(PlanningRecordError) as caught:
        PlanningStatusHandler(root).verify()
    return [(f.rule, f.path, f.line) for f in caught.value.findings]


def _rules(root: Path) -> List[str]:
    return [rule for rule, _path, _line in _findings(root)]


def _progress_with(active_body: str, updated: str = "**Last Updated:** 2026-12-17") -> str:
    return f"# P\n\n{updated}\n\n## Active\n\n{active_body}\n"


class TestActiveSection:
    def test_entries_yield_items_in_entry_order(self, repo: Path) -> None:
        _write(repo, "planning/g/a/issues/b/x.md")
        _write(repo, "planning/g/a/issues/a/x.md")
        body = "- `planning/g/a/issues/b/` — second\n- `planning/g/a/issues/a/` — first\n"
        _write(repo, "planning/progress.md", _progress_with(body))

        report = PlanningStatusHandler(repo).report()

        assert [i.folder for i in report.items] == [
            "planning/g/a/issues/b",
            "planning/g/a/issues/a",
        ]

    def test_empty_section_is_valid_and_yields_no_items(self, repo: Path) -> None:
        _write(repo, "planning/progress.md", _progress_with(""))

        assert PlanningStatusHandler(repo).report().items == []

    def test_entry_text_and_indented_lines_reach_note_verbatim(self, repo: Path) -> None:
        _valid_tree(repo)

        item = PlanningStatusHandler(repo).report().items[0]

        assert item.note == "— in review\n- on-device: run"

    def test_entry_without_text_has_an_empty_note(self, repo: Path) -> None:
        _write(repo, "planning/g/a/x.md")
        _write(repo, "planning/progress.md", _progress_with("- `planning/g/a/`\n"))

        assert PlanningStatusHandler(repo).report().items[0].note == ""

    def test_section_ends_at_the_next_level_two_heading(self, repo: Path) -> None:
        _write(repo, "planning/progress.md", _progress_with("\n## Done\n\nprose is fine here\n"))

        assert PlanningStatusHandler(repo).verify().active == []

    @pytest.mark.parametrize(
        "text",
        [
            "## Active Work\n",
            "## Active Goal: x\n",
            "",
            "## Active\n\n## Active\n",
        ],
    )
    def test_wrong_number_of_active_headings_gives_r3_and_no_entry_findings(
        self, repo: Path, text: str
    ) -> None:
        body = "prose\n- `planning/missing/`\n"
        _write(repo, "planning/progress.md", f"**Last Updated:** x\n\n{text}{body}")

        assert _rules(repo) == ["R3"]

    def test_r3_names_every_near_miss_heading_line(self, repo: Path) -> None:
        _write(
            repo, "planning/progress.md", "**Last Updated:** x\n## Active Work\n## Active Goal\n"
        )

        with pytest.raises(PlanningRecordError) as caught:
            PlanningStatusHandler(repo).verify()

        assert "lines 2, 3 open with" in caught.value.findings[0].problem

    @pytest.mark.parametrize(
        "line",
        [
            "prose here",
            "### Sub heading",
            "* `planning/g/` — star bullet",
            "```",
            "  indented first",
        ],
    )
    def test_non_entry_line_in_section_gives_r4_at_its_line(self, repo: Path, line: str) -> None:
        _write(repo, "planning/progress.md", _progress_with(f"{line}\nx\n```\n"))

        findings = _findings(repo)

        assert ("R4", "planning/progress.md", 7) in findings

    def test_fenced_content_in_section_is_one_r4_finding(self, repo: Path) -> None:
        _write(repo, "planning/progress.md", _progress_with("```\nwhatever\n- not scanned\n```\n"))

        assert _findings(repo) == [("R4", "planning/progress.md", 7)]


class TestLastUpdated:
    @pytest.mark.parametrize(
        "updated",
        ["", "**Last Updated:** a\n**Last Updated:** b", "**Last Updated:**   "],
    )
    def test_missing_duplicated_or_empty_gives_r2(self, repo: Path, updated: str) -> None:
        _write(repo, "planning/progress.md", _progress_with("", updated=updated))

        assert _rules(repo) == ["R2"]

    def test_value_reaches_the_report_whole(self, repo: Path) -> None:
        _write(
            repo, "planning/progress.md", _progress_with("", "**Last Updated:** 2026-12-17 (Thu)")
        )

        assert PlanningStatusHandler(repo).report().updated == "2026-12-17 (Thu)"

    def test_progress_missing_gives_r1_alone(self, repo: Path) -> None:
        (repo / "planning").mkdir()

        assert _findings(repo) == [("R1", "planning/progress.md", None)]


class TestEntryPaths:
    @pytest.mark.parametrize(
        "path",
        [
            "planning/missing/",
            "planning/g/file.md",
            "planning/../outside/",
            "planning/",
            "planning/g/link/",
        ],
    )
    def test_unusable_path_gives_r5_at_the_entry_line(
        self, repo: Path, tmp_path: Path, path: str
    ) -> None:
        _write(repo, "planning/g/file.md")
        (tmp_path / "outside").mkdir(exist_ok=True)
        (tmp_path / "planning/g/link").symlink_to(tmp_path / "outside")
        _write(repo, "planning/progress.md", _progress_with(f"- `{path}`\n"))

        assert _findings(repo) == [("R5", "planning/progress.md", 7)]

    def test_second_entry_for_the_same_folder_gives_r5_on_the_second(self, repo: Path) -> None:
        _write(repo, "planning/g/a/x.md")
        _write(
            repo, "planning/progress.md", _progress_with("- `planning/g/a/`\n- `planning/g/a`\n")
        )

        with pytest.raises(PlanningRecordError) as caught:
            PlanningStatusHandler(repo).verify()
        assert caught.value.findings[0].problem == (
            "path planning/g/a names the folder the entry on line 7 names"
        )

    def test_unresolvable_entry_path_gives_r5_cannot_be_resolved(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write(repo, "planning/g/a/x.md")
        _write(repo, "planning/progress.md", _progress_with("- `planning/g/loop/`\n"))
        real_resolve = Path.resolve

        def loop_aware(self: Path, strict: bool = False) -> Path:
            if self.name == "loop":
                raise RuntimeError("Symlink loop from " + str(self))
            return real_resolve(self, strict)

        monkeypatch.setattr(Path, "resolve", loop_aware)

        with pytest.raises(PlanningRecordError) as caught:
            PlanningStatusHandler(repo).verify()

        assert [(f.rule, f.problem) for f in caught.value.findings] == [
            ("R5", "path planning/g/loop/ cannot be resolved")
        ]

    def test_symlink_inside_planning_resolves_to_its_target_folder(
        self, repo: Path, tmp_path: Path
    ) -> None:
        _write(repo, "planning/g/real/x.md")
        (tmp_path / "planning/g/alias").symlink_to(tmp_path / "planning/g/real")
        _write(repo, "planning/progress.md", _progress_with("- `planning/g/alias/` — n\n"))

        assert PlanningStatusHandler(repo).report().items[0].folder == "planning/g/real"


class TestMarkers:
    def _report_item(self, repo: Path):
        return PlanningStatusHandler(repo).report().items[0]

    def test_status_values_pass_through_whole(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(repo, f"{FOLDER}/design-review.md", "# R\n\n**Status:** APPROVED\n")
        _write(repo, f"{FOLDER}/code-review.md", "# R\n**Status:**   CHANGES REQUESTED  \n")

        item = self._report_item(repo)

        assert (item.design, item.design_review, item.code_review) == (
            "Draft — v2",
            "APPROVED",
            "CHANGES REQUESTED",
        )

    def test_missing_files_are_null_without_a_finding(self, repo: Path) -> None:
        _write(repo, "planning/progress.md", PROGRESS)
        (repo / FOLDER).mkdir(parents=True)

        item = self._report_item(repo)

        assert (item.design, item.design_review, item.code_review) == (None, None, None)

    def test_marker_on_line_21_gives_r7(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(repo, f"{FOLDER}/design-review.md", "x\n" * 20 + "**Status:** APPROVED\n")

        assert _findings(repo) == [("R7", f"{FOLDER}/design-review.md", None)]

    def test_marker_on_line_20_is_read(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(repo, f"{FOLDER}/design-review.md", "x\n" * 19 + "**Status:** APPROVED\n")

        assert self._report_item(repo).design_review == "APPROVED"

    def test_marker_after_non_heading_lines_is_read_as_the_gate_reads_it(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(repo, f"{FOLDER}/code-review.md", "# H\n\nprose\n**Status:** APPROVED\n")

        assert self._report_item(repo).code_review == "APPROVED"

    def test_empty_value_gives_r7_at_the_marker_line(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(repo, f"{FOLDER}/code-review.md", "# H\n**Status:**\n")

        assert _findings(repo) == [("R7", f"{FOLDER}/code-review.md", 2)]


class TestStatusFiles:
    def test_nearest_status_md_supplies_phase(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(repo, "planning/g/status.md", "**Status:** goal\n")
        _write(repo, "planning/g/m/status.md", "**Status:** milestone\n")
        _write(repo, f"{FOLDER}/status.md", "**Status:** issue\n")

        assert PlanningStatusHandler(repo).report().items[0].phase == "issue"

    def test_ancestor_status_md_is_the_phase_when_the_folder_has_none(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(repo, "planning/g/m/status.md", "**Status:** milestone\n")

        assert PlanningStatusHandler(repo).report().items[0].phase == "milestone"

    def test_no_status_md_anywhere_is_null(self, repo: Path) -> None:
        _valid_tree(repo)

        assert PlanningStatusHandler(repo).report().items[0].phase is None

    def test_state_only_status_md_gives_r8(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(repo, f"{FOLDER}/status.md", "**State:** active\n")

        assert _findings(repo) == [("R8", f"{FOLDER}/status.md", None)]

    def test_valid_issue_status_does_not_mask_a_state_only_ancestor(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(repo, f"{FOLDER}/status.md", "**Status:** issue\n")
        _write(repo, "planning/g/m/status.md", "**State:** active\n")

        assert _findings(repo) == [("R8", "planning/g/m/status.md", None)]

    def test_shared_ancestor_is_reported_once(self, repo: Path) -> None:
        _write(repo, "planning/progress.md", PROGRESS)
        _write(repo, f"{FOLDER}/x.md")
        _write(repo, "planning/g/m/issues/two/x.md")
        _write(repo, "planning/g/m/status.md", "no marker\n")

        assert _findings(repo) == [("R8", "planning/g/m/status.md", None)]


class TestLedger:
    @pytest.mark.parametrize("value", ["open", "covered", "waived", "out-of-scope"])
    def test_each_of_the_four_values_is_valid(self, value: str) -> None:
        assert scan_ledger(f"## e\n\n**Status:** {value}\n")[1] == []

    def test_only_open_entries_count(self) -> None:
        text = "## a\n**Status:** open\n## b\n**Status:** covered\n## c\n**Status:** open\n"

        assert scan_ledger(text)[0] == 2

    @pytest.mark.parametrize(
        "text, line",
        [
            ("## e\n**Status:** open — note\n", 1),
            ("## e\n**Status:** Covered\n", 1),
            ("## e\n**Status:** open\n**Status:** covered\n", 1),
            ("## e\nno status\n", 1),
            ("# no entries\n", None),
            ("## e\n**Status:** open\r\n", 1),
        ],
    )
    def test_malformed_entry_gives_r9(self, text: str, line: Optional[int]) -> None:
        assert [(r, ln) for r, ln, _p, _f in scan_ledger(text)[1]] == [("R9", line)]

    def test_status_line_inside_a_fence_is_ignored(self) -> None:
        text = "## e\n**Status:** open\n```\n**Status:** covered\n```\n"

        assert scan_ledger(text) == (1, [])

    def test_entry_heading_inside_a_fence_gives_r10_at_its_line(self) -> None:
        problems = scan_ledger("## e\n**Status:** open\n```\n## hidden\n```\n")[1]

        assert [(r, ln) for r, ln, _p, _f in problems] == [("R10", 4)]

    def test_unclosed_fence_gives_r10(self) -> None:
        problems = scan_ledger("## e\n**Status:** open\n```\ntext\n")[1]

        assert [r for r, _ln, _p, _f in problems] == ["R10"]

    def test_status_line_before_the_first_entry_is_ignored(self) -> None:
        assert scan_ledger("**Status:** junk\n## e\n**Status:** open\n") == (1, [])

    def test_ledger_through_the_handler_counts_open_failures(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(repo, f"{FOLDER}/observed-failures.md", LEDGER + "\n## b\n**Status:** covered\n")

        assert PlanningStatusHandler(repo).report().items[0].open_failures == 1

    def test_no_ledger_counts_zero(self, repo: Path) -> None:
        _valid_tree(repo)

        assert PlanningStatusHandler(repo).report().items[0].open_failures == 0

    def test_ledger_problem_reaches_the_handler_findings(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(repo, f"{FOLDER}/observed-failures.md", "## e\n")

        assert _findings(repo) == [("R9", f"{FOLDER}/observed-failures.md", 1)]


class TestProgressFences:
    def test_unclosed_fence_in_progress_gives_r10(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(repo, "planning/progress.md", PROGRESS + "```\nopen\n")

        assert _rules(repo) == ["R10"]

    def test_heading_inside_a_fence_is_not_a_second_active_heading(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(repo, "planning/progress.md", PROGRESS + "```\n## Active\n```\n")

        assert PlanningStatusHandler(repo).verify().active == [FOLDER]


class TestEncoding:
    def test_non_utf8_progress_gives_r11(self, repo: Path) -> None:
        (repo / "planning").mkdir()
        (repo / "planning/progress.md").write_bytes(b"**Last Updated:** \xff\n")

        assert _findings(repo) == [("R11", "planning/progress.md", 1)]

    def test_non_utf8_review_file_gives_r11(self, repo: Path) -> None:
        _valid_tree(repo)
        (repo / FOLDER / "design-review.md").write_bytes(b"**Status:** \xff\n")

        assert _findings(repo) == [("R11", f"{FOLDER}/design-review.md", 1)]

    def test_invalid_byte_on_line_21_gives_r11_at_that_line(self, repo: Path) -> None:
        _valid_tree(repo)
        (repo / FOLDER / "design-review.md").write_bytes(
            b"**Status:** APPROVED\n" + b"x\n" * 19 + b"\xff\n"
        )

        assert _findings(repo) == [("R11", f"{FOLDER}/design-review.md", 21)]

    def test_valid_non_ascii_after_line_20_is_not_a_finding(self, repo: Path) -> None:
        _valid_tree(repo)
        _write(
            repo, f"{FOLDER}/design-review.md", "**Status:** APPROVED\n" + "x\n" * 20 + "é — ✓\n"
        )

        assert PlanningStatusHandler(repo).report().items[0].design_review == "APPROVED"


class TestFolderRules:
    def test_empty_rejected_folder_gives_r6_alone(self, repo: Path) -> None:
        _valid_tree(repo)
        (repo / "planning/g/0-triage").mkdir()

        assert _findings(repo) == [("R6", "planning/g/0-triage", None)]

    def test_renaming_the_rejected_folder_clears_the_finding(self, repo: Path) -> None:
        _valid_tree(repo)
        (repo / "planning/g/0-triage").mkdir()
        assert _rules(repo) == ["R6"]

        (repo / "planning/g/0-triage").rename(repo / "planning/g/triage")

        assert PlanningStatusHandler(repo).verify().active == [FOLDER]

    def test_active_entry_naming_the_empty_rejected_folder_gives_r6_and_no_r5(
        self, repo: Path
    ) -> None:
        (repo / "planning/g/0-triage").mkdir(parents=True)
        _write(repo, "planning/progress.md", _progress_with("- `planning/g/0-triage/`\n"))

        assert _findings(repo) == [("R6", "planning/g/0-triage", None)]

    def test_date_folder_finding_names_the_collision_and_the_move(self, repo: Path) -> None:
        _valid_tree(repo)
        (repo / "planning/g/2026-10-12-incident").mkdir()

        with pytest.raises(PlanningRecordError) as caught:
            PlanningStatusHandler(repo).verify()

        fix = caught.value.findings[0].fix
        assert "2048-10-bit-color" in fix and "issues/" in fix

    def test_rejection_text_covers_every_rejection_reason(self) -> None:
        reasons = {
            value for name, value in vars(planning_tree).items() if name.startswith("REJECT_")
        }

        assert set(ps._REJECTION_TEXT) == reasons  # noqa: SLF001 — the table is the contract

    def test_seven_digit_goal_child_gives_the_digit_cap_r6_text(self, repo: Path) -> None:
        _valid_tree(repo)
        (repo / "planning/g/1234567-big").mkdir()

        with pytest.raises(PlanningRecordError) as caught:
            PlanningStatusHandler(repo).verify()

        finding = caught.value.findings[0]
        assert (finding.rule, finding.problem) == (
            "R6",
            "folder name opens with more than six digits",
        )

    def test_other_r6_findings_ask_for_a_rename_only(self, repo: Path) -> None:
        _valid_tree(repo)
        (repo / "planning/g/m/issues/12_fix").mkdir()

        with pytest.raises(PlanningRecordError) as caught:
            PlanningStatusHandler(repo).verify()

        assert "2048-10-bit-color" not in caught.value.findings[0].fix

    def test_numbered_folder_under_reviews_orphan_is_not_a_finding(self, repo: Path) -> None:
        _valid_tree(repo)
        (repo / "planning/reviews-orphan/0-x").mkdir(parents=True)

        assert PlanningStatusHandler(repo).verify().active == [FOLDER]

    def test_unreadable_directory_is_exit_2_and_no_finding(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write(repo, "planning/progress.md", "junk\n")
        real = ps.walk

        def walk_with_error(root: Path):
            yield from real(root)
            yield ps.UnlistableRecord("planning/g/locked", "Permission denied")

        monkeypatch.setattr(ps, "walk", walk_with_error)

        with pytest.raises(PlatformError, match="locked"):
            PlanningStatusHandler(repo).verify()

    def test_unreadable_file_is_exit_2(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _valid_tree(repo)
        real_read = Path.read_bytes

        def deny(self: Path) -> bytes:
            if self.name == "design.md":
                raise PermissionError(13, "Permission denied")
            return real_read(self)

        monkeypatch.setattr(Path, "read_bytes", deny)

        with pytest.raises(PlatformError, match="design.md"):
            PlanningStatusHandler(repo).verify()

    def test_missing_planning_directory_is_exit_2_naming_the_path(self, repo: Path) -> None:
        with pytest.raises(PlatformError, match="planning directory not found"):
            PlanningStatusHandler(repo).verify()


class TestScope:
    def _tree(self, repo: Path) -> None:
        _write(repo, "planning/g/m/issues/walker-only/x.md")
        _write(repo, "planning/g/multi-step/step-1/x.md")
        _write(repo, "planning/g/m/issues/both/x.md")
        _write(
            repo,
            "planning/progress.md",
            _progress_with(
                "- `planning/g/multi-step/` — only active\n- `planning/g/m/issues/both/` — both\n"
            ),
        )

    def test_default_scope_reports_the_named_folders_in_entry_order(self, repo: Path) -> None:
        self._tree(repo)

        report = PlanningStatusHandler(repo).report()

        assert [i.folder for i in report.items] == [
            "planning/g/multi-step",
            "planning/g/m/issues/both",
        ]

    def test_all_scope_reports_each_folder_once_with_the_entry_note(self, repo: Path) -> None:
        self._tree(repo)

        report = PlanningStatusHandler(repo).report(SCOPE_ALL)

        assert {i.folder: i.note for i in report.items} == {
            "planning/g/m/issues/both": "— both",
            "planning/g/m/issues/walker-only": None,
            "planning/g/multi-step": "— only active",
        }

    def test_all_scope_includes_empty_issue_folders_with_null_markers(self, repo: Path) -> None:
        _valid_tree(repo)
        (repo / "planning/g/m/issues/empty-id-less").mkdir()
        (repo / "planning/g/7-empty").mkdir()

        items = {i.folder: i for i in PlanningStatusHandler(repo).report(SCOPE_ALL).items}

        empty = items["planning/g/7-empty"]
        assert (empty.design, empty.phase, empty.open_failures) == (None, None, 0)
        assert "planning/g/m/issues/empty-id-less" in items

    def test_verify_counts_every_validated_folder(self, repo: Path) -> None:
        self._tree(repo)

        assert len(PlanningStatusHandler(repo).verify().items) == 3


class TestWorkingTree:
    def test_detached_head_gives_null_branch(self) -> None:
        assert parse_porcelain_v2("# branch.oid a\0# branch.head (detached)\0") == (None, [])

    def test_rename_lists_only_the_new_path(self) -> None:
        out = "# branch.head main\0" + "2 R. N... 100644 100644 100644 a b R100 new.py\0old.py\0"

        assert parse_porcelain_v2(out) == ("main", ["new.py"])

    def test_clean_tree_has_no_changed_paths(self) -> None:
        assert parse_porcelain_v2("# branch.head main\0") == ("main", [])

    def test_ordinary_unmerged_and_untracked_records_list_their_paths(self) -> None:
        out = (
            "# branch.head f\0"
            "1 .M N... 100644 100644 100644 a b dir/with space.py\0"
            "u UU N... 1 2 3 4 a b c conflict.py\0"
            "? new.txt\0"
        )

        assert parse_porcelain_v2(out)[1] == ["dir/with space.py", "conflict.py", "new.txt"]

    def test_report_carries_repo_name_branch_and_changed_paths(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _valid_tree(repo)
        monkeypatch.setattr(ps, "_run_git", lambda args, cwd: "# branch.head topic\0? a.txt\0")

        report = PlanningStatusHandler(repo).report()

        assert (report.repo, report.branch, report.changed) == (repo.name, "topic", ["a.txt"])

    def test_git_status_failure_is_a_platform_error_for_report_only(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _valid_tree(repo)

        def boom(args: List[str], cwd: Path) -> str:
            raise PlatformError("git status failed: index corrupt")

        monkeypatch.setattr(ps, "_run_git", boom)

        assert PlanningStatusHandler(repo).verify().active == [FOLDER]
        with pytest.raises(PlatformError, match="index corrupt"):
            PlanningStatusHandler(repo).report()

    def test_git_runs_with_no_optional_locks(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _valid_tree(repo)
        seen: List[List[str]] = []
        monkeypatch.setattr(ps, "_run_git", lambda args, cwd: seen.append(args) or GIT_CLEAN)

        PlanningStatusHandler(repo).report()

        assert seen == [["--no-optional-locks", "status", "--porcelain=v2", "--branch", "-z"]]

    def test_verify_never_runs_git_status(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _valid_tree(repo)
        monkeypatch.setattr(ps, "_run_git", lambda *_a: pytest.fail("git status ran"))

        PlanningStatusHandler(repo).verify()

    def test_run_git_failure_carries_gits_stderr(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        failed = subprocess.CompletedProcess(
            [], 128, stdout="", stderr="fatal: not a git repository\n"
        )
        monkeypatch.setattr(ps.subprocess, "run", lambda *_a, **_kw: failed)

        with pytest.raises(PlatformError, match="git status failed: fatal: not a git repository"):
            ps._run_git(["status"], tmp_path)  # noqa: SLF001 — drives the git seam directly

    def test_run_git_without_a_git_executable_names_the_cause(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def missing(*_a, **_kw):
            raise FileNotFoundError(2, "No such file", "git")

        monkeypatch.setattr(ps.subprocess, "run", missing)

        with pytest.raises(PlatformError, match="git executable not found"):
            ps._run_git(["status"], tmp_path)  # noqa: SLF001 — drives the git seam directly


class TestSpecialFileRecords:
    def test_fifo_at_progress_md_gives_r1_instead_of_blocking(self, repo: Path) -> None:
        (repo / "planning").mkdir()
        fifo = repo / "planning/progress.md"
        os.mkfifo(fifo)
        outcome: List[PlanningRecordError] = []

        def verify() -> None:
            try:
                PlanningStatusHandler(repo).verify()
            except PlanningRecordError as err:
                outcome.append(err)

        worker = threading.Thread(target=verify, daemon=True)
        worker.start()
        worker.join(timeout=5)
        hung = worker.is_alive()
        if hung:
            # Opening the write end releases the blocked reader so the thread can end.
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            worker.join(timeout=5)

        assert not hung
        assert [(f.rule, f.path, f.problem) for f in outcome[0].findings] == [
            ("R1", "planning/progress.md", "is not a regular file")
        ]


class TestSocketRecord:
    def test_unix_socket_at_a_design_record_gives_r7_not_a_platform_error(self, repo: Path) -> None:
        _valid_tree(repo)
        folder = repo / FOLDER
        (folder / "design.md").unlink()
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.bind(str(folder / "design.md"))

            with pytest.raises(PlanningRecordError) as caught:
                PlanningStatusHandler(repo).verify()
        finally:
            sock.close()

        assert [(f.rule, f.problem) for f in caught.value.findings] == [
            ("R7", "is not a regular file")
        ]


class TestNonRegularRecords:
    def test_progress_md_as_a_directory_gives_r1_not_validity(self, repo: Path) -> None:
        (repo / "planning/progress.md").mkdir(parents=True)

        with pytest.raises(PlanningRecordError) as caught:
            PlanningStatusHandler(repo).verify()

        assert [(f.rule, f.path, f.problem) for f in caught.value.findings] == [
            ("R1", "planning/progress.md", "is not a regular file")
        ]

    @pytest.mark.parametrize(
        "name, rule",
        [
            ("design.md", "R7"),
            ("design-review.md", "R7"),
            ("code-review.md", "R7"),
            ("status.md", "R8"),
            ("observed-failures.md", "R9"),
        ],
    )
    def test_directory_at_a_named_record_path_gives_a_finding(
        self, repo: Path, name: str, rule: str
    ) -> None:
        _valid_tree(repo)
        if name == "design.md":
            (repo / FOLDER / name).unlink()
        (repo / FOLDER / name).mkdir()

        with pytest.raises(PlanningRecordError) as caught:
            PlanningStatusHandler(repo).verify()

        assert [(f.rule, f.path, f.problem) for f in caught.value.findings] == [
            (rule, f"{FOLDER}/{name}", "is not a regular file")
        ]


class TestCompleteness:
    def test_a_tree_breaking_several_rules_lists_them_in_path_line_rule_order(
        self, repo: Path
    ) -> None:
        _valid_tree(repo)
        _write(repo, f"{FOLDER}/design.md", "no marker\n")
        _write(repo, f"{FOLDER}/status.md", "**State:** x\n")
        _write(repo, f"{FOLDER}/observed-failures.md", "## e\n```\n## x\n")
        (repo / "planning/g/0-bad").mkdir()

        findings = _findings(repo)

        assert findings == [
            ("R6", "planning/g/0-bad", None),
            ("R7", f"{FOLDER}/design.md", None),
            ("R10", f"{FOLDER}/observed-failures.md", None),
            ("R9", f"{FOLDER}/observed-failures.md", 1),
            ("R10", f"{FOLDER}/observed-failures.md", 3),
            ("R8", f"{FOLDER}/status.md", None),
        ]

    def test_findings_are_sorted_by_path_then_line_with_file_level_first(self) -> None:
        err = PlanningRecordError(
            [
                ps.Finding("R9", "b.md", 3, "p", "f"),
                ps.Finding("R9", "b.md", None, "p", "f"),
                ps.Finding("R7", "a.md", None, "p", "f"),
            ]
        )

        assert [(f.path, f.line) for f in err.findings] == [
            ("a.md", None),
            ("b.md", None),
            ("b.md", 3),
        ]

    def test_rendered_error_ends_with_the_count_and_the_recheck_command(self) -> None:
        err = PlanningRecordError([ps.Finding("R7", "a.md", 2, "problem", "fix")])

        assert err.render().splitlines() == [
            "a.md:2: problem — fix",
            "1 malformed planning record — fix each, then run: projctl planning verify",
        ]


class TestContract:
    def test_report_and_item_key_sets_equal_the_module_tuples(self, repo: Path) -> None:
        _valid_tree(repo)

        data = PlanningStatusHandler(repo).report().to_dict()

        assert tuple(data) == REPORT_FIELDS
        assert tuple(data["items"][0]) == ITEM_FIELDS

    @pytest.mark.parametrize(
        "rule, build",
        [
            ("R1", lambda r: (_valid_tree(r), (r / "planning/progress.md").unlink())),
            ("R2", lambda r: _write(r, "planning/progress.md", _progress_with("", ""))),
            ("R3", lambda r: _write(r, "planning/progress.md", "**Last Updated:** x\n")),
            ("R4", lambda r: _write(r, "planning/progress.md", _progress_with("prose\n"))),
            (
                "R5",
                lambda r: _write(r, "planning/progress.md", _progress_with("- `planning/zz/`\n")),
            ),
            ("R6", lambda r: (_valid_tree(r), (r / "planning/g/0-x").mkdir())),
            ("R7", lambda r: (_valid_tree(r), _write(r, f"{FOLDER}/design.md", "x\n"))),
            ("R8", lambda r: (_valid_tree(r), _write(r, f"{FOLDER}/status.md", "x\n"))),
            ("R9", lambda r: (_valid_tree(r), _write(r, f"{FOLDER}/observed-failures.md", "x\n"))),
            ("R10", lambda r: _write(r, "planning/progress.md", PROGRESS + "```\n")),
            ("R11", lambda r: _write(r, "planning/progress.md", "").write_bytes(b"\xff")),
        ],
    )
    def test_each_rule_fires_for_a_tree_breaking_it(
        self, repo: Path, rule: str, build: Callable[[Path], object]
    ) -> None:
        (repo / FOLDER).mkdir(parents=True)
        build(repo)

        assert rule in _rules(repo)
