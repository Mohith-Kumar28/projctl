"""ActivityHandler counts exactly the file records the shared planning walker yields."""

import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, List

import pytest

from projctl.handlers import activity
from projctl.handlers.activity import ActivityHandler
from projctl.utils.planning_tree import FileRecord, FolderRecord, Record, UnlistableRecord

_TZ = timezone(timedelta(hours=6))
_DAY = date(2026, 8, 13)


def _touch_on_day(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x", encoding="utf-8")
    noon = datetime(_DAY.year, _DAY.month, _DAY.day, 12, tzinfo=_TZ).timestamp()
    os.utime(path, (noon, noon))


def _stub_walk(monkeypatch: pytest.MonkeyPatch, records: List[Record]) -> None:
    def fake(_root: Path) -> Iterator[Record]:
        return iter(records)

    monkeypatch.setattr(activity, "walk", fake)


def test_issue_record_for_a_file_no_matcher_claims_counts_toward_that_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _touch_on_day(tmp_path / "planning/anything/file.md")
    _stub_walk(monkeypatch, [FileRecord("planning/anything/file.md", 7, None)])

    counts = ActivityHandler(tz=_TZ, cwd=tmp_path)._scan_planning_tree(
        _DAY
    )  # noqa: SLF001 — the scan is private; no public seam takes a fixed day

    assert counts == ({7: 1}, {})


def test_real_issue_file_the_walker_omits_counts_toward_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _touch_on_day(tmp_path / "planning/g/5-x/file.md")
    _stub_walk(monkeypatch, [])

    counts = ActivityHandler(tz=_TZ, cwd=tmp_path)._scan_planning_tree(
        _DAY
    )  # noqa: SLF001 — the scan is private; no public seam takes a fixed day

    assert counts == ({}, {})


def test_folder_and_unlistable_records_are_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "planning").mkdir()
    _stub_walk(
        monkeypatch,
        [
            FolderRecord("planning/g/5-x", "issue", None),
            UnlistableRecord("planning/g", "denied"),
        ],
    )

    counts = ActivityHandler(tz=_TZ, cwd=tmp_path)._scan_planning_tree(
        _DAY
    )  # noqa: SLF001 — the scan is private; no public seam takes a fixed day

    assert counts == ({}, {})


def test_mr_record_counts_toward_the_mr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _touch_on_day(tmp_path / "planning/g/reviews/MR9-review.yaml")
    _stub_walk(monkeypatch, [FileRecord("planning/g/reviews/MR9-review.yaml", None, 9)])

    counts = ActivityHandler(tz=_TZ, cwd=tmp_path)._scan_planning_tree(
        _DAY
    )  # noqa: SLF001 — the scan is private; no public seam takes a fixed day

    assert counts == ({}, {9: 1})
