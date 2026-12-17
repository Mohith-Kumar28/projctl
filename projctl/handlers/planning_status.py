"""Read the planning tree's workflow state and verify its records; read-only, git is the only subprocess."""

import logging
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..exceptions import PlatformError
from ..utils.git_helpers import get_repo_root
from ..utils.planning_tree import (
    KIND_ISSUE,
    KIND_REJECTED,
    PLANNING_DIR,
    REJECT_DATE,
    REJECT_DIGIT_CAP,
    REJECT_NAME_SHAPE,
    REJECT_ZERO_ID,
    FileRecord,
    FolderRecord,
    UnlistableRecord,
    walk,
)

logger = logging.getLogger(__name__)

SCOPE_ACTIVE = "active"
SCOPE_ALL = "all"

REPORT_FIELDS = ("repo", "scope", "updated", "branch", "changed", "items")
ITEM_FIELDS = (
    "folder",
    "note",
    "phase",
    "design",
    "design_review",
    "code_review",
    "open_failures",
)

LEDGER_STATUSES = frozenset({"open", "covered", "waived", "out-of-scope"})
MARKER_WINDOW_LINES = 20
_STATUS_PREFIX = "**Status:**"
_LAST_UPDATED_PREFIX = "**Last Updated:**"
_FENCE_RE = re.compile(r"^(```|~~~)")
_SECTION_END_RE = re.compile(r"^#{1,2}(\s|$)")
_ENTRY_RE = re.compile(r"^- `(planning/[^`]*)`(.*)$")
_ACTIVE_HEADING = "## Active"
_RERUN = "projctl planning verify"

_ENTRY_FIX = "make it an entry, indent it under one, or move it out of the section"
_RENAME_FIX = (
    "rename it to a name with no leading digit, or inside issues/ to <N>-<slug> with N >= 1"
)
_DATE_FIX = (
    "rename it to a name with no leading digit, or move it under issues/ where no date guard "
    "applies; an issue id whose slug opens with a month, such as 2048-10-bit-color, "
    "collides with this guard"
)
_NOT_A_FILE_FIX = "remove the directory, then create the file"
_REJECTION_TEXT = {
    REJECT_ZERO_ID: ("folder id is 0, and issue ids start at 1", _RENAME_FIX),
    REJECT_DATE: ("folder name reads as a date, so it is not an issue folder", _DATE_FIX),
    REJECT_DIGIT_CAP: ("folder name opens with more than six digits", _RENAME_FIX),
    REJECT_NAME_SHAPE: ("folder name opens with a digit but is not <N>-<slug>", _RENAME_FIX),
}


@dataclass(frozen=True)
class Finding:
    """One malformed record: where it is, what is wrong and the fix to make."""

    rule: str
    path: str
    line: Optional[int]
    problem: str
    fix: str

    def render(self) -> str:
        """Return the one-line form printed for the caller."""
        location = self.path if self.line is None else f"{self.path}:{self.line}"
        return f"{location}: {self.problem} — {self.fix}"

    def _sort_key(self) -> Tuple[str, int, int]:
        return (self.path, self.line or 0, int(self.rule[1:]))


class PlanningRecordError(Exception):
    """Raised when the planning tree holds at least one malformed record."""

    def __init__(self, findings: List[Finding]) -> None:
        super().__init__(f"{len(findings)} malformed planning record(s)")
        self.findings = sorted(findings, key=Finding._sort_key)

    def render(self) -> str:
        """Return every finding line followed by the count and the re-check command."""
        count = len(self.findings)
        noun = "record" if count == 1 else "records"
        closing = f"{count} malformed planning {noun} — fix each, then run: {_RERUN}"
        return "\n".join([finding.render() for finding in self.findings] + [closing])


@dataclass(frozen=True)
class StatusItem:
    """The validated state of one planning folder."""

    folder: str
    note: Optional[str]
    phase: Optional[str]
    design: Optional[str]
    design_review: Optional[str]
    code_review: Optional[str]
    open_failures: int

    def to_dict(self) -> Dict[str, Any]:
        """Return the item as a JSON-serializable dict."""
        return {
            "folder": self.folder,
            "note": self.note,
            "phase": self.phase,
            "design": self.design,
            "design_review": self.design_review,
            "code_review": self.code_review,
            "open_failures": self.open_failures,
        }

    def print_block(self) -> None:
        """Print the item as one human-readable block."""
        print(self.folder)
        print(
            f"  phase: {_shown(self.phase)} · design: {_shown(self.design)}"
            f" · design-review: {_shown(self.design_review)}"
            f" · code-review: {_shown(self.code_review)}"
            f" · open failures: {self.open_failures}"
        )
        note_lines = _shown(self.note).split("\n")
        print(f"  note: {note_lines[0]}")
        for extra in note_lines[1:]:
            print(f"        {extra}")


@dataclass(frozen=True)
class Validation:
    """What the validation pass read from a tree with no malformed record."""

    updated: str
    active: List[str]
    items: List[StatusItem]


@dataclass(frozen=True)
class StatusReport:
    """The workflow state of the in-flight work and the working tree it sits in."""

    repo: str
    scope: str
    updated: str
    branch: Optional[str]
    changed: List[str]
    items: List[StatusItem] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Return the report as a JSON-serializable dict."""
        return {
            "repo": self.repo,
            "scope": self.scope,
            "updated": self.updated,
            "branch": self.branch,
            "changed": list(self.changed),
            "items": [item.to_dict() for item in self.items],
        }

    def print_table(self) -> None:
        """Print the report as a compact human-readable table."""
        print(
            f"{self.repo} · {self.scope} · branch {_shown(self.branch)}"
            f" · progress updated {self.updated}"
        )
        print(f"changed: {', '.join(self.changed) if self.changed else 'none'}")
        for item in self.items:
            item.print_block()


def _shown(value: Optional[str]) -> str:
    return "none" if value is None else value


@dataclass
class _Entry:
    line: int
    path: str
    text: str
    continuation: List[str] = field(default_factory=list)


def _entry_note(entry: _Entry) -> str:
    head = [entry.text] if entry.text else []
    return "\n".join(head + entry.continuation)


@dataclass
class _Progress:
    updated: Optional[str] = None
    entries: List[_Entry] = field(default_factory=list)
    active_valid: bool = False


def find_marker(text: str) -> Tuple[Optional[int], Optional[str]]:
    """Return (line, value) of the first `**Status:**` line within the first 20 lines.

    Reads the marker as the compaction gate does, `head -20 | grep -m 1`.
    """
    for number, line in enumerate(text.split("\n")[:MARKER_WINDOW_LINES], 1):
        if line.startswith(_STATUS_PREFIX):
            return number, line[len(_STATUS_PREFIX) :].strip()
    return None, None


Problem = Tuple[str, Optional[int], str, str]


def _ledger_entries(text: str, problems: List[Problem]) -> List[Tuple[int, str, List[str]]]:
    """Return (line, heading, status values) per entry; a heading inside a fence is R10."""
    entries: List[Tuple[int, str, List[str]]] = []
    fence = False
    for number, line in enumerate(text.split("\n"), 1):
        if _FENCE_RE.match(line):
            fence = not fence
        elif fence:
            if line.startswith("## "):
                problems.append(
                    (
                        "R10",
                        number,
                        "an entry heading sits inside a code fence",
                        "indent pasted output instead of fencing it",
                    )
                )
        elif line.startswith("## "):
            entries.append((number, line[3:], []))
        elif line.startswith(_STATUS_PREFIX) and entries:
            entries[-1][2].append(line[len(_STATUS_PREFIX) :].strip(" "))
    if fence:
        problems.append(("R10", None, "a code fence is never closed", "close the fence"))
    return entries


def _entry_problem(number: int, heading: str, values: List[str]) -> Optional[Problem]:
    fix = "give the entry one Status line valued open, covered, waived or out-of-scope"
    if not values:
        return ("R9", number, f'entry "{heading}" has no Status line', fix)
    if len(values) > 1:
        return ("R9", number, f'entry "{heading}" has {len(values)} Status lines', fix)
    if values[0] not in LEDGER_STATUSES:
        return ("R9", number, f'entry "{heading}" has unrecognized Status {values[0]!r}', fix)
    return None


def scan_ledger(text: str) -> Tuple[int, List[Problem]]:
    """Return (open entry count, problems); each problem is (rule, line, problem, fix)."""
    problems: List[Problem] = []
    entries = _ledger_entries(text, problems)
    if not entries:
        problems.append(
            ("R9", None, "the ledger records no entry", "add an entry, or delete an empty ledger")
        )
    for number, heading, values in entries:
        problem = _entry_problem(number, heading, values)
        if problem:
            problems.append(problem)
    open_count = sum(1 for _n, _h, values in entries if values == ["open"])
    return open_count, problems


def parse_porcelain_v2(output: str) -> Tuple[Optional[str], List[str]]:
    """Return (branch, changed paths) from `git status --porcelain=v2 --branch -z`.

    A detached HEAD gives a None branch and a rename lists only its new path.
    """
    branch: Optional[str] = None
    changed: List[str] = []
    fields = output.split("\0")
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if record.startswith("# branch.head "):
            head = record[len("# branch.head ") :]
            branch = None if head == "(detached)" else head
        elif record.startswith("1 "):
            changed.append(record.split(" ", 8)[8])
        elif record.startswith("2 "):
            changed.append(record.split(" ", 9)[9])
            index += 1  # the rename's original path follows as its own field
        elif record.startswith("u "):
            changed.append(record.split(" ", 10)[10])
        elif record.startswith("? "):
            changed.append(record[2:])
    return branch, changed


def _run_git(args: List[str], cwd: Path) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="backslashreplace",
        )
    except FileNotFoundError as err:
        raise PlatformError(
            "git executable not found on PATH — 'projctl planning' needs git."
        ) from err
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        raise PlatformError(f"git status failed: {detail}")
    return result.stdout


class _ValidationPass:  # pylint: disable=too-few-public-methods  # one-shot pass object, run() is its only entry
    """One read of the planning tree that collects every malformed record it can reach."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._planning = root / PLANNING_DIR
        self._findings: List[Finding] = []
        self._status_files: Dict[Path, Tuple[bool, Optional[str]]] = {}

    def run(self) -> Validation:
        """Validate the tree; raise PlanningRecordError when any record is malformed."""
        self._require_planning_dir()
        logger.debug("planning root: %s", self._planning)
        progress = self._read_progress()
        named, issue_folders = self._classify_folders(progress)
        folders = {**{path: None for path in issue_folders}, **named}
        items = [self._build_item(path, note) for path, note in sorted(folders.items())]
        if self._findings:
            raise PlanningRecordError(self._findings)
        active = list(named)
        return Validation(updated=progress.updated or "", active=active, items=items)

    def _require_planning_dir(self) -> None:
        try:
            exists = self._planning.is_dir()
        except OSError as err:
            raise PlatformError(f"cannot read {self._planning}: {err.strerror or err}") from err
        if not exists:
            raise PlatformError(f"planning directory not found: {self._planning}")

    def _add(self, rule: str, path: Path, line: Optional[int], problem: str, *, fix: str) -> None:
        self._findings.append(Finding(rule, self._rel(path), line, problem, fix))

    def _rel(self, path: Path) -> str:
        return path.relative_to(self._root).as_posix()

    def _read(self, path: Path, rule: str) -> Optional[str]:
        """Return the file decoded, or None when absent, not UTF-8 (R11) or not a regular file (`rule`)."""
        if path.exists() and not path.is_file():
            self._add(rule, path, None, "is not a regular file", fix=_NOT_A_FILE_FIX)
            return None
        try:
            data = path.read_bytes()
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as err:
            raise PlatformError(f"cannot read {path}: {err.strerror or err}") from err
        logger.debug("read %s", path)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as err:
            line = data[: err.start].count(b"\n") + 1
            self._add("R11", path, line, "the file is not valid UTF-8", fix="re-save it as UTF-8")
            return None

    def _read_progress(self) -> _Progress:
        path = self._planning / "progress.md"
        progress = _Progress()
        text = self._read(path, "R1")
        if text is None:
            if not path.exists():
                self._add(
                    "R1",
                    path,
                    None,
                    "the file does not exist",
                    fix="create it with a **Last Updated:** line and a ## Active section",
                )
            return progress
        lines = text.split("\n")
        updated_lines, active_lines, near_lines, fence_open = self._index_progress(lines)
        if fence_open:
            self._add("R10", path, None, "a code fence is never closed", fix="close the fence")
        self._check_updated(path, lines, updated_lines, progress)
        self._check_active_heading(path, active_lines, near_lines, progress)
        if progress.active_valid:
            self._read_active_entries(path, lines, active_lines[0], progress)
        return progress

    @staticmethod
    def _index_progress(lines: List[str]) -> Tuple[List[int], List[int], List[int], bool]:
        updated: List[int] = []
        active: List[int] = []
        near: List[int] = []
        fence = False
        for number, line in enumerate(lines, 1):
            if _FENCE_RE.match(line):
                fence = not fence
            elif fence:
                continue
            elif line.startswith(_LAST_UPDATED_PREFIX):
                updated.append(number)
            elif line.startswith(_ACTIVE_HEADING):
                near.append(number)
                if line.rstrip() == _ACTIVE_HEADING:
                    active.append(number)
        return updated, active, near, fence

    def _check_updated(
        self, path: Path, lines: List[str], updated_lines: List[int], progress: _Progress
    ) -> None:
        keep = "keep one line holding the date"
        if not updated_lines:
            self._add("R2", path, None, 'no "**Last Updated:**" line', fix=keep)
            return
        if len(updated_lines) > 1:
            where = ", ".join(str(number) for number in updated_lines)
            self._add("R2", path, None, f'"**Last Updated:**" appears on lines {where}', fix=keep)
            return
        value = lines[updated_lines[0] - 1][len(_LAST_UPDATED_PREFIX) :].strip()
        if not value:
            self._add("R2", path, updated_lines[0], '"**Last Updated:**" has no value', fix=keep)
            return
        progress.updated = value

    def _check_active_heading(
        self, path: Path, active_lines: List[int], near_lines: List[int], progress: _Progress
    ) -> None:
        if len(active_lines) == 1:
            progress.active_valid = True
            return
        fix = 'merge the in-flight headings into one "## Active"'
        where = ", ".join(str(number) for number in near_lines)
        if not active_lines:
            problem = 'no line reads "## Active"'
            if near_lines:
                problem += f' (lines {where} open with "## Active")'
        else:
            problem = f'{len(active_lines)} lines read "## Active" (lines {where})'
        self._add("R3", path, None, problem, fix=fix)

    def _read_active_entries(
        self, path: Path, lines: List[str], heading: int, progress: _Progress
    ) -> None:
        fence = False
        for number in range(heading + 1, len(lines) + 1):
            line = lines[number - 1]
            if _FENCE_RE.match(line):
                if not fence:
                    self._not_an_entry(path, number)
                fence = not fence
                continue
            if fence:
                continue
            if _SECTION_END_RE.match(line):
                break
            if not line.strip():
                continue
            match = _ENTRY_RE.match(line)
            if match:
                progress.entries.append(_Entry(number, match.group(1), match.group(2).strip()))
            elif line[0] in " \t" and progress.entries:
                progress.entries[-1].continuation.append(line.strip())
            else:
                self._not_an_entry(path, number)

    def _not_an_entry(self, path: Path, number: int) -> None:
        self._add(
            "R4",
            path,
            number,
            "not an entry (- `planning/<path>` — text) nor an indented line below one",
            fix=_ENTRY_FIX,
        )

    def _classify_folders(self, progress: _Progress) -> Tuple[Dict[str, Optional[str]], List[str]]:
        """Return (folders the Active entries name -> note, issue folders the walker found)."""
        issue_folders: List[str] = []
        for record in walk(self._root):
            if isinstance(record, UnlistableRecord):
                raise PlatformError(f"cannot list {self._root / record.path}: {record.error}")
            if isinstance(record, FolderRecord):
                if record.kind == KIND_ISSUE:
                    issue_folders.append(record.path)
                elif record.kind == KIND_REJECTED and record.reason:
                    problem, fix = _REJECTION_TEXT[record.reason]
                    self._add("R6", self._root / record.path, None, problem, fix=fix)
            elif not isinstance(record, FileRecord):  # pragma: no cover - exhaustive guard
                raise TypeError(record)
        return self._resolve_entries(progress), issue_folders

    def _resolve_entries(self, progress: _Progress) -> Dict[str, Optional[str]]:
        planning_real = self._planning.resolve()
        named: Dict[str, Optional[str]] = {}
        first_line: Dict[str, int] = {}
        for entry in progress.entries:
            problem, folder = self._entry_problem(entry, planning_real, first_line)
            if problem is not None:
                self._add(
                    "R5",
                    self._planning / "progress.md",
                    entry.line,
                    problem,
                    fix="correct the path or remove the entry",
                )
                continue
            first_line[folder] = entry.line
            named[folder] = _entry_note(entry)
        return named

    def _entry_problem(
        self, entry: _Entry, planning_real: Path, first_line: Dict[str, int]
    ) -> Tuple[Optional[str], str]:
        """Return (problem, "") for a bad entry, else (None, the folder it resolves to)."""
        try:
            resolved = (self._root / entry.path).resolve()
            is_dir = resolved.is_dir()
        except (OSError, RuntimeError):
            return f"path {entry.path} cannot be resolved", ""
        if planning_real not in resolved.parents:
            return f"path {entry.path} does not resolve to a folder inside planning/", ""
        if not is_dir:
            return f"path {entry.path} is not an existing folder", ""
        folder = f"{PLANNING_DIR}/{resolved.relative_to(planning_real).as_posix()}"
        if folder in first_line:
            line = first_line[folder]
            return f"path {entry.path} names the folder the entry on line {line} names", ""
        return None, folder

    def _build_item(self, folder: str, note: Optional[str]) -> StatusItem:
        directory = self._root / folder
        logger.debug("validating folder %s", folder)
        design = self._marker(directory / "design.md")
        design_review = self._marker(directory / "design-review.md")
        code_review = self._marker(directory / "code-review.md")
        return StatusItem(
            folder=folder,
            note=note,
            phase=self._phase(directory),
            design=design,
            design_review=design_review,
            code_review=code_review,
            open_failures=self._open_failures(directory / "observed-failures.md"),
        )

    def _marker(self, path: Path) -> Optional[str]:
        """Return a header file's `**Status:**` value; None when absent (R7 otherwise)."""
        text = self._read(path, "R7")
        if text is None:
            return None
        return self._marker_value(path, text, "R7", "add the header line")

    def _marker_value(self, path: Path, text: str, rule: str, fix: str) -> Optional[str]:
        line, value = find_marker(text)
        if line is None:
            self._add(
                rule, path, None, f'no "{_STATUS_PREFIX}" line within the first 20 lines', fix=fix
            )
            return None
        if not value:
            self._add(rule, path, line, f'"{_STATUS_PREFIX}" has no value', fix=fix)
            return None
        return value

    def _phase(self, directory: Path) -> Optional[str]:
        """Validate every status file from `directory` up to the goal folder; return the nearest."""
        phase: Optional[str] = None
        found = False
        current = directory
        while current != self._planning:
            exists, value = self._status_file(current / "status.md")
            if exists and not found:
                found = True
                phase = value
            current = current.parent
        return phase

    def _status_file(self, path: Path) -> Tuple[bool, Optional[str]]:
        if path not in self._status_files:
            text = self._read(path, "R8")
            if text is None:
                self._status_files[path] = (self._exists(path), None)
            else:
                value = self._marker_value(
                    path, text, "R8", "add the line, or rename **State:** to **Status:**"
                )
                self._status_files[path] = (True, value)
        return self._status_files[path]

    @staticmethod
    def _exists(path: Path) -> bool:
        try:
            return path.is_file()
        except OSError:
            return False

    def _open_failures(self, path: Path) -> int:
        text = self._read(path, "R9")
        if text is None:
            return 0
        open_count, problems = scan_ledger(text)
        for rule, line, problem, fix in problems:
            self._add(rule, path, line, problem, fix=fix)
        return open_count


class PlanningStatusHandler:
    """Validate the planning tree and report the work in flight; `verify()` is the validation alone."""

    def __init__(self, cwd: Optional[Path] = None) -> None:
        """Initialize with `cwd`, the directory git runs in (default Path.cwd())."""
        self._cwd = cwd or Path.cwd()

    def _validate(self) -> Tuple[Path, Validation]:
        root = get_repo_root(self._cwd, context="'projctl planning'")
        return root, _ValidationPass(root).run()

    def verify(self) -> Validation:
        """Validate every record; raise PlanningRecordError listing each malformed one."""
        return self._validate()[1]

    def report(self, scope: str = SCOPE_ACTIVE) -> StatusReport:
        """Validate, then report the Active entries' folders (SCOPE_ACTIVE) or every folder (SCOPE_ALL)."""
        root, validation = self._validate()
        if scope == SCOPE_ALL:
            items = list(validation.items)
        else:
            by_folder = {item.folder: item for item in validation.items}
            items = [by_folder[folder] for folder in validation.active]
        output = _run_git(
            ["--no-optional-locks", "status", "--porcelain=v2", "--branch", "-z"], self._cwd
        )
        branch, changed = parse_porcelain_v2(output)
        return StatusReport(
            repo=root.name,
            scope=scope,
            updated=validation.updated,
            branch=branch,
            changed=changed,
            items=items,
        )
