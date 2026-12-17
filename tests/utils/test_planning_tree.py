"""Tests for projctl.utils.planning_tree — the shared planning-shape walker."""

from pathlib import Path
from typing import Dict, List, Optional

import pytest

from projctl.utils import planning_tree
from projctl.utils.planning_tree import (
    KIND_ISSUE,
    KIND_REJECTED,
    REJECT_DATE,
    REJECT_DIGIT_CAP,
    REJECT_NAME_SHAPE,
    REJECT_ZERO_ID,
    FileRecord,
    FolderRecord,
    UnlistableRecord,
    walk,
)


def _touch(root: Path, rel: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n", encoding="utf-8")


def _files(root: Path) -> Dict[str, FileRecord]:
    return {r.path: r for r in walk(root) if isinstance(r, FileRecord)}


def _folders(root: Path) -> Dict[str, FolderRecord]:
    return {r.path: r for r in walk(root) if isinstance(r, FolderRecord)}


def _issue_of(root: Path, rel: str) -> Optional[int]:
    _touch(root, rel)
    return _files(root)[rel].issue_id


class TestFileRecords:
    @pytest.mark.parametrize(
        "rel, expected",
        [
            ("planning/g/m/issues/12-x/design.md", 12),
            ("planning/g/m/issues/054-x/a/b/design.md", 54),
            ("planning/g/1234-2fa-support/design.md", 1234),
            ("planning/g/issues/1234567-x/design.md", 1234567),
            ("planning/g/issues/2048-10-bit-color/design.md", 2048),
            ("planning/g/44-series/101-chapter-one/x.md", 44),
            ("planning/44-series/101-chapter-one/x.md", 101),
            ("planning/g/0-triage/x.md", None),
            ("planning/g/m/issues/0-triage/x.md", None),
            ("planning/g/2026-10-12-incident/x.md", None),
            ("planning/g/20261012-notes/x.md", None),
            ("planning/g/1234567-big/x.md", None),
            ("planning/reviews/archive/issues/42-real/x.md", None),
            ("planning/reviews-orphan/main-0e68987/9-x/x.md", None),
            ("planning/g/rollout/2-second-step/x.md", None),
            ("planning/g/5-x/issues/0-a/x.md", None),
            ("planning/g/issues/notes/x.md", None),
        ],
    )
    def test_file_counts_toward_the_issue_the_shape_names(
        self, tmp_path: Path, rel: str, expected: Optional[int]
    ) -> None:
        assert _issue_of(tmp_path, rel) == expected

    def test_mr_review_file_counts_toward_the_mr_and_not_the_enclosing_issue(
        self, tmp_path: Path
    ) -> None:
        _touch(tmp_path, "planning/g/5-x/reviews/MR9-review.yaml")

        record = _files(tmp_path)["planning/g/5-x/reviews/MR9-review.yaml"]

        assert (record.issue_id, record.mr_id) == (None, 9)

    def test_legacy_top_level_reviews_folder_still_yields_mr_records(self, tmp_path: Path) -> None:
        _touch(tmp_path, "planning/reviews/MR3-review.yaml")

        assert _files(tmp_path)["planning/reviews/MR3-review.yaml"].mr_id == 3

    def test_every_record_path_starts_with_planning(self, tmp_path: Path) -> None:
        _touch(tmp_path, "planning/g/m/issues/1-a/x.md")
        _touch(tmp_path, "planning/progress.md")

        assert all(r.path.startswith("planning/") for r in walk(tmp_path))

    def test_symlinked_file_counts_like_rglob_would(self, tmp_path: Path) -> None:
        _touch(tmp_path, "outside.md")
        link = tmp_path / "planning/g/3-x/link.md"
        link.parent.mkdir(parents=True)
        link.symlink_to(tmp_path / "outside.md")

        assert _files(tmp_path)["planning/g/3-x/link.md"].issue_id == 3

    def test_symlinked_directory_is_not_descended_into(self, tmp_path: Path) -> None:
        _touch(tmp_path, "elsewhere/5-x/a.md")
        (tmp_path / "planning/g").mkdir(parents=True)
        (tmp_path / "planning/g/linked").symlink_to(tmp_path / "elsewhere")

        assert _files(tmp_path) == {}

    def test_walk_yields_files_in_name_order(self, tmp_path: Path) -> None:
        names = ["m.md", "b.md", "z.md", "a.md", "q.md", "c.md", "x.md", "d.md"]
        for name in names:
            _touch(tmp_path, f"planning/{name}")

        paths = [r.path for r in walk(tmp_path)]

        assert paths == [f"planning/{name}" for name in sorted(names)]


class TestFolderRecords:
    @pytest.mark.parametrize(
        "rel",
        [
            "planning/g/m/issues/7-x",
            "planning/g/9-single",
            "planning/g/m/issues/notes",
            "planning/g/issues/2048-10-bit-color",
            "planning/g/issues/1234567-x",
        ],
    )
    def test_empty_candidate_folder_yields_a_record(self, tmp_path: Path, rel: str) -> None:
        (tmp_path / rel).mkdir(parents=True)

        record = _folders(tmp_path)[rel]

        assert (record.kind, record.reason) == (KIND_ISSUE, None)

    @pytest.mark.parametrize(
        "rel, reason",
        [
            ("planning/g/0-triage", REJECT_ZERO_ID),
            ("planning/g/2026-10-12-incident", REJECT_DATE),
            ("planning/g/2026-10", REJECT_DATE),
            ("planning/g/1234567-big", REJECT_DIGIT_CAP),
            ("planning/g/20261012-notes", REJECT_DIGIT_CAP),
            ("planning/g/m/issues/0-triage", REJECT_ZERO_ID),
            ("planning/g/m/issues/123", REJECT_NAME_SHAPE),
            ("planning/g/m/issues/12_fix", REJECT_NAME_SHAPE),
        ],
    )
    def test_empty_rejected_folder_yields_a_record_naming_the_guard(
        self, tmp_path: Path, rel: str, reason: str
    ) -> None:
        (tmp_path / rel).mkdir(parents=True)

        record = _folders(tmp_path)[rel]

        assert (record.kind, record.reason) == (KIND_REJECTED, reason)

    def test_folder_inside_a_numbered_goal_child_belongs_to_it(self, tmp_path: Path) -> None:
        (tmp_path / "planning/g/5-x/issues/notes").mkdir(parents=True)

        assert sorted(_folders(tmp_path)) == ["planning/g/5-x"]

    def test_folder_under_a_rejected_goal_child_belongs_to_it(self, tmp_path: Path) -> None:
        (tmp_path / "planning/g/0-triage/issues/notes").mkdir(parents=True)

        assert sorted(_folders(tmp_path)) == ["planning/g/0-triage"]

    @pytest.mark.parametrize("blocked", ["reviews", "reviews-orphan", "tickets"])
    def test_blocklisted_goal_yields_no_folder_records(self, tmp_path: Path, blocked: str) -> None:
        (tmp_path / f"planning/{blocked}/archive/issues/notes").mkdir(parents=True)
        (tmp_path / f"planning/{blocked}/9-x").mkdir(parents=True)
        (tmp_path / f"planning/{blocked}/archive/issues/0-x").mkdir(parents=True)

        assert _folders(tmp_path) == {}

    def test_milestone_and_goal_folders_are_not_candidates(self, tmp_path: Path) -> None:
        (tmp_path / "planning/g/milestone-01-x/issues").mkdir(parents=True)
        (tmp_path / "planning/g/work-slug/step").mkdir(parents=True)

        assert _folders(tmp_path) == {}

    def test_nested_issue_folder_and_its_goal_child_are_both_candidates(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "planning/g/5-x/issues/7-y").mkdir(parents=True)

        assert sorted(_folders(tmp_path)) == ["planning/g/5-x", "planning/g/5-x/issues/7-y"]


class TestUnlistable:
    def test_directory_that_cannot_be_listed_yields_its_own_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "planning/g/locked").mkdir(parents=True)
        real_scandir = planning_tree.os.scandir

        def deny(path):
            if Path(path).name == "locked":
                raise PermissionError(13, "Permission denied")
            return real_scandir(path)

        monkeypatch.setattr(planning_tree.os, "scandir", deny)

        records: List[UnlistableRecord] = [
            r for r in walk(tmp_path) if isinstance(r, UnlistableRecord)
        ]

        assert [(r.path, r.error) for r in records] == [("planning/g/locked", "Permission denied")]

    def test_missing_planning_directory_yields_an_unlistable_record(self, tmp_path: Path) -> None:
        records = list(walk(tmp_path))

        assert [type(r) for r in records] == [UnlistableRecord]
