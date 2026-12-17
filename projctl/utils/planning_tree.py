"""Resolve which planning paths belong to which issue, MR or issue folder, for `activity` and `planning status`."""

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, List, Optional, Tuple, Union

PLANNING_DIR = "planning"

# The issue id is the digits right after "issues/", at any depth below it; int() strips zero-padding.
_ISSUE_FOLDER_RE = re.compile(r"(?:^|/)issues/(\d+)-[^/]+/")

# The literal "reviews/" keeps hand-managed "reviews-orphan/" from matching.
_MR_REVIEW_FILE_RE = re.compile(r"(?:^|/)reviews/MR(\d+)-review\.yaml$")

# Only the component directly inside the goal folder is eligible; a deeper <N>-<slug> is
# indistinguishable from "step N" by name.
# The \d{1,6} cap is the only barrier against a compact date ("20261012-notes"); do not widen it.
_FLAT_ISSUE_COMPONENT_RE = re.compile(r"^(\d{1,6})-[^/]+$")

# Rejects a hyphenated date folder ("2026-10-12-incident") that would read as issue 2026.
# An id in 1900-2099 whose slug opens with 1-12 ("2048-10-bit-color") collides; no rule on the text can split them.
_DATE_PREFIXED_COMPONENT_RE = re.compile(r"^(?:19|20)\d{2}-(?:0?[1-9]|1[0-2])(?:$|[^0-9])")

# Checked only at the goal-level slot: a match deeper, such as a legacy reviews/ left inside an
# issue folder, must not leave that folder's files unattributed.
_PLANNING_NON_ISSUE_DIRS = frozenset({"reviews", "reviews-orphan", "tickets"})
# Matches a name that is digits, a hyphen and a slug — the <N>-<slug> shape.
_NUMBERED_NAME_RE = re.compile(r"^\d+-[^/]+$")

KIND_ISSUE = "issue"
KIND_REJECTED = "rejected"

REJECT_ZERO_ID = "zero-id"
REJECT_DATE = "date-shaped"
REJECT_DIGIT_CAP = "more-than-six-digits"
REJECT_NAME_SHAPE = "digit-led-not-numbered-slug"


@dataclass(frozen=True)
class FileRecord:
    """A planning file and the issue or MR id it counts toward, if any."""

    path: str
    issue_id: Optional[int]
    mr_id: Optional[int]


@dataclass(frozen=True)
class FolderRecord:
    """A candidate issue folder, or a folder a guard or name shape rejected."""

    path: str
    kind: str
    reason: Optional[str]


@dataclass(frozen=True)
class UnlistableRecord:
    """A directory the walker could not list."""

    path: str
    error: str


Record = Union[FileRecord, FolderRecord, UnlistableRecord]


@dataclass(frozen=True)
class _Declaration:
    depth: int
    kind: str
    issue_id: Optional[int]
    reason: Optional[str]


def _in_non_issue_dir(parts: Tuple[str, ...]) -> bool:
    """Return whether the path sits under a blocklisted goal-level directory."""
    return len(parts) > 1 and parts[1] in _PLANNING_NON_ISSUE_DIRS


def _issues_declaration(rel: str, parts: Tuple[str, ...]) -> Optional[_Declaration]:
    """Match the 3-layer issues/<N>-<slug>/ shape; `rel` must end in "/" or a file name."""
    if _in_non_issue_dir(parts):
        return None
    match = _ISSUE_FOLDER_RE.search(rel)
    if not match:
        return None
    issue_id = int(match.group(1))
    depth = rel[: match.end()].count("/")
    # GitLab iids are 1-based, so the zero floor applies wherever an id is read.
    if issue_id >= 1:
        return _Declaration(depth, KIND_ISSUE, issue_id, None)
    return _Declaration(depth, KIND_REJECTED, None, REJECT_ZERO_ID)


def _flat_declaration(parts: Tuple[str, ...]) -> Optional[_Declaration]:
    """Match the 2-layer <goal>/<N>-<slug>/ shape; the outer component's id wins over any deeper one."""
    if len(parts) < 3 or _in_non_issue_dir(parts):
        return None
    candidate = parts[2]
    if _DATE_PREFIXED_COMPONENT_RE.match(candidate):
        return _Declaration(3, KIND_REJECTED, None, REJECT_DATE)
    if not _NUMBERED_NAME_RE.match(candidate):
        return None
    match = _FLAT_ISSUE_COMPONENT_RE.match(candidate)
    if not match:
        return _Declaration(3, KIND_REJECTED, None, REJECT_DIGIT_CAP)
    issue_id = int(match.group(1))
    # Issue 0 cannot exist, so "0-triage" is rejected rather than attributed.
    if issue_id < 1:
        return _Declaration(3, KIND_REJECTED, None, REJECT_ZERO_ID)
    return _Declaration(3, KIND_ISSUE, issue_id, None)


def _unnumbered_declaration(parts: Tuple[str, ...]) -> Optional[_Declaration]:
    """Match a folder directly inside issues/ whose name is not <N>-<slug>."""
    if _in_non_issue_dir(parts):
        return None
    for index in range(2, len(parts) - 1):
        if parts[index] != "issues":
            continue
        name = parts[index + 1]
        depth = index + 2
        if re.match(r"\d", name):
            return _Declaration(depth, KIND_REJECTED, None, REJECT_NAME_SHAPE)
        return _Declaration(depth, KIND_ISSUE, None, None)
    return None


def _declaration(parts: Tuple[str, ...]) -> Optional[_Declaration]:
    """Return the folder the first matching row declares for a directory path."""
    rel = "/".join(parts) + "/"
    return (
        _issues_declaration(rel, parts)
        or _flat_declaration(parts)
        or _unnumbered_declaration(parts)
    )


def _file_record(parts: Tuple[str, ...]) -> FileRecord:
    rel = "/".join(parts)
    # Most specific first; the bare <N>-<slug> matcher is the most permissive and must stay last.
    declared = _issues_declaration(rel, parts)
    if declared:
        return FileRecord(rel, declared.issue_id, None)
    mr_match = _MR_REVIEW_FILE_RE.search(rel)
    if mr_match:
        return FileRecord(rel, None, int(mr_match.group(1)))
    flat = _flat_declaration(parts[:-1])
    return FileRecord(rel, flat.issue_id if flat else None, None)


def walk(root: Path) -> Iterator[Record]:
    """Yield every file, candidate folder and unlistable directory under <root>/planning, in name order."""
    yield from _walk_dir(root / PLANNING_DIR, (PLANNING_DIR,))


def _walk_dir(directory: Path, parts: Tuple[str, ...]) -> Iterator[Record]:
    if len(parts) > 1:
        declared = _declaration(parts)
        if declared and declared.depth == len(parts):
            yield FolderRecord("/".join(parts), declared.kind, declared.reason)
    try:
        with os.scandir(directory) as scanner:
            entries: List["os.DirEntry[str]"] = sorted(scanner, key=lambda entry: entry.name)
    except OSError as err:
        yield UnlistableRecord("/".join(parts), err.strerror or str(err))
        return
    for entry in entries:
        child = parts + (entry.name,)
        try:
            is_dir = entry.is_dir(follow_symlinks=False)
            is_file = not is_dir and entry.is_file()
        except OSError:
            continue
        if is_dir:
            yield from _walk_dir(Path(entry.path), child)
        elif is_file:
            yield _file_record(child)
