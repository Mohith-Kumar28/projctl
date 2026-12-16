"""Leak-guard rules: the denylist, the work-path pattern, findings and report text."""

import logging
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Iterable, List, Optional, Sequence, Type

if TYPE_CHECKING:
    from .secret_scan import SecretScanner

logger = logging.getLogger(__name__)

STRUCTURAL_PATTERN = re.compile(r"home/[a-zA-Z0-9][a-zA-Z0-9._-]*/work/")

_COMMENT = re.compile(r"#(?=\s|$)")
_EXCERPT_WIDTH = 120
_MASK = "****"


class GuardError(Exception):
    """The guard could not scan, so nothing may be treated as clean."""


@dataclass(frozen=True)
class LabelledText:
    """One text to match; `secrets` is off for path names, ref names and identity lines."""

    source: str
    text: str
    secrets: bool = True
    numbered: bool = True
    symlink: bool = False


@dataclass(frozen=True)
class Finding:
    """One rule hit; `detail` is already masked."""

    rule: str  # "structural", "term" or "secret"
    source: str
    line: Optional[int]
    detail: str
    symlink: bool = False


def denylist_path() -> Path:
    return Path.home() / ".config" / "projctl" / "denylist"


def fold(text: str) -> str:
    """Locale-independent caseless form used for both terms and scanned lines."""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return unicodedata.normalize("NFKC", normalized)


def parse_denylist(content: str) -> List[str]:
    """Return the folded, de-duplicated terms of a denylist's content."""
    terms: List[str] = []
    seen = set()
    for raw in content.lstrip("﻿").split("\n"):
        line = raw.strip()
        comment = _COMMENT.search(line)
        if comment:
            line = line[: comment.start()].strip()
        term = fold(line)
        if term and term not in seen:
            seen.add(term)
            terms.append(term)
    return terms


def load_denylist(path: Path) -> List[str]:
    """Load the terms (none if absent); an unreadable or shared file raises GuardError."""
    try:
        mode = path.stat().st_mode
    except FileNotFoundError as err:
        if path.is_symlink():
            raise GuardError(f"denylist {path} is a dangling link and cannot be read") from err
        return []
    except OSError as err:
        raise GuardError(f"denylist {path} cannot be read: {err.strerror}") from err
    if stat.S_IMODE(mode) & 0o077:
        raise GuardError(
            f"denylist {path} has mode {stat.S_IMODE(mode):o}; it must be owner-only (chmod 600)"
        )
    try:
        return parse_denylist(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as err:
        raise GuardError(f"denylist {path} cannot be read: {err}") from err


def _find_term(folded: str, term: str) -> int:
    """Return the offset of the first whole-word occurrence of `term`, or -1."""
    start = folded.find(term)
    while start >= 0:
        end = start + len(term)
        glued_before = term[0].isalnum() and start > 0 and folded[start - 1].isalnum()
        glued_after = term[-1].isalnum() and end < len(folded) and folded[end].isalnum()
        if not glued_before and not glued_after:
            return start
        start = folded.find(term, start + 1)
    return -1


def _original_offset(line: str, folded_offset: int) -> int:
    """Map an offset in fold(line) back to the original line; folding can change lengths."""
    low, high = 0, len(line)
    while low < high:
        mid = (low + high) // 2
        if len(fold(line[:mid])) < folded_offset:
            low = mid + 1
        else:
            high = mid
    return low


def _excerpt(line: str, offset: int) -> str:
    if len(line) <= _EXCERPT_WIDTH:
        return line
    start = max(0, min(offset - _EXCERPT_WIDTH // 2, len(line) - _EXCERPT_WIDTH))
    return line[start : start + _EXCERPT_WIDTH]


class RuleSet:
    """The three rules; used as a context manager so secret settings live for one run."""

    def __init__(self, terms: Sequence[str], scanner: "SecretScanner") -> None:
        self.terms = list(terms)
        self._scanner = scanner

    def __enter__(self) -> "RuleSet":
        self._scanner.__enter__()
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        self._scanner.__exit__(exc_type, exc, traceback)

    def scan(self, item: LabelledText) -> List[Finding]:
        """Return every finding in one labelled text."""
        folded_text = fold(item.text)
        terms = [term for term in self.terms if term in folded_text]
        structural = STRUCTURAL_PATTERN.search(item.text) is not None
        if not (terms or structural or item.secrets):
            return []
        findings: List[Finding] = []
        for number, raw in enumerate(item.text.split("\n"), start=1):
            line = raw.rstrip("\r")
            if line.strip():
                findings.extend(
                    self._scan_line(item, number if item.numbered else None, line, terms)
                )
        return findings

    def _scan_line(
        self, item: LabelledText, number: Optional[int], line: str, terms: Sequence[str]
    ) -> Iterable[Finding]:
        secrets = self._scanner.scan(line) if item.secrets else []
        masked = line
        for _, value in secrets:
            masked = masked.replace(value, _MASK) if value else _MASK

        def finding(rule: str, detail: str) -> Finding:
            return Finding(rule, item.source, number, detail, item.symlink)

        match = STRUCTURAL_PATTERN.search(line)
        if match:
            shown = STRUCTURAL_PATTERN.search(masked)
            yield finding("structural", _excerpt(masked, shown.start() if shown else 0))
        folded = fold(line)
        for term in terms:
            if _find_term(folded, term) >= 0:
                offset = _find_term(fold(masked), term)
                yield finding("term", _excerpt(masked, _original_offset(masked, max(offset, 0))))
                break
        for kind in dict.fromkeys(kind for kind, _ in secrets):
            yield finding("secret", f"{kind}, value masked")


def build_rule_set(denylist: Path) -> RuleSet:
    """Load every rule's inputs; raises GuardError if one cannot be used."""
    terms = load_denylist(denylist)
    try:
        # Imported here so a repository with the guard off never loads detect-secrets.
        from .secret_scan import SecretScanner  # pylint: disable=import-outside-toplevel
    except ImportError as err:
        raise GuardError(f"detect-secrets is not installed: {err}") from err
    scanner = SecretScanner()
    logger.debug("guard: %d denylist term(s), plugins: %s", len(terms), ", ".join(scanner.plugins))
    return RuleSet(terms, scanner)


def off_notice(config_path: Optional[Path]) -> str:
    return f"projctl guard: off — {config_path} sets is_public: false"


def guarded_notice(config_path: Optional[Path]) -> str:
    """Name where the opt-out would live and leave the choice to the user."""
    if config_path is None:
        where = "no main checkout is derivable, so no project config can turn the guard off."
    elif config_path.is_file():
        where = f"{config_path} does not set is_public: false."
    else:
        where = f"no project config at {config_path} sets is_public: false."
    return (
        f"This repository is guarded: {where}\n"
        "Whether to set it is the user's decision: report this refusal to them."
    )


def format_report(prefix: str, what: str, findings: Sequence[Finding], denylist: Path) -> str:
    """Render the findings grouped by rule."""
    groups = {
        "structural": "work-path pattern (hardcoded in projctl/utils/guard_rules.py):",
        "term": f"denylisted term ({denylist}):",
        "symlink": "symlink target path (the link text is what gets committed):",
        "secret": "secret (detect-secrets):",
    }
    grouped: dict = {key: [] for key in groups}
    for item in findings:
        where = item.source if item.line is None else f"{item.source}:{item.line}"
        if item.symlink and item.rule != "secret":
            entry = f"{item.source}: symlink -> {item.detail}"
            if entry not in grouped["symlink"]:
                grouped["symlink"].append(entry)
        else:
            grouped[item.rule].append(f"{where}: {item.detail}")
    lines = [f"{prefix}: proprietary identifiers found in the {what}:"]
    for key, header in groups.items():
        if grouped[key]:
            lines.append(f"  {header}")
            lines.extend(f"    {entry}" for entry in grouped[key])
    return "\n".join(lines)
