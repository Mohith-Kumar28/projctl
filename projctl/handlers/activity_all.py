"""Report one day's evidence across every git repository beside the current project.

Composes ActivityHandler (one local scan per directory) with TimelogHandler
(logged time per GitLab host glab holds a token for), so `/log-time` reads one
merged report instead of re-deriving the merge, the match and the shortfall.
"""

import json
import logging
import math
import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import date, datetime, timezone, tzinfo
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlsplit

from ..exceptions import PlatformError
from ..utils.git_helpers import (
    base_url_from_remote,
    extract_host_from_url,
    get_repo_root,
    repo_path_from_remote,
)
from ..utils.glab_runner import run_glab_command_status
from .activity import ActivityHandler, ActivityReport
from .timelog import TimelogHandler, _format_duration

logger = logging.getLogger(__name__)

REPORT_FIELDS = (
    "date",
    "root",
    "hours",
    "complete",
    "shortfall_seconds",
    "repositories",
    "targets",
    "logged",
)
REPOSITORY_FIELDS = (
    "name",
    "path",
    "loggable",
    "reason",
    "host",
    "project",
    "error",
    "unattributed",
)
UNATTRIBUTED_FIELDS = ("events", "files", "branch")
TARGET_FIELDS = (
    "kind",
    "id",
    "ref",
    "loggable",
    "host",
    "project",
    "repository",
    "path",
    "logged_seconds",
    "evidence",
)
EVIDENCE_FIELDS = ("repository", "via", "count")
LOGGED_FIELDS = ("total_seconds", "error", "instances", "without_evidence")
INSTANCE_FIELDS = ("instance", "hosts", "user", "seconds", "error")
WITHOUT_EVIDENCE_FIELDS = ("instance", "project", "kind", "id", "seconds")

DEFAULT_HOURS = 8.0
MAX_HOURS = 24.0

_SCP_LIKE_RE = re.compile(r"^[^/@:\s]+@[^/@:\s]+:.+$")
_SCP_PASSWORD_RE = re.compile(r"^[^/@\s]+:[^/@\s]*@")
_GIT_REMOTE_NO_SUCH_REMOTE = 2
_NO_TOKEN = "none"
_ENV_TOKEN = "environment"
_URL_PREFIX_RE = re.compile(r"^https?://", re.IGNORECASE)
_UNUSABLE_HOST_CHARS_RE = re.compile(r"[/@\s]")


def validate_hours(hours: float) -> float:
    """Return `hours` when it lies in (0, 24], else raise ValueError (NaN and infinity fail)."""
    if not math.isfinite(hours) or not 0 < hours <= MAX_HOURS:
        raise ValueError(f"--hours must be a number greater than 0 and at most {MAX_HOURS:g}")
    return hours


@dataclass
class Unattributed:
    """Evidence on a repository that carries no issue number."""

    events: int
    files: int
    branch: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        """Render with the UNATTRIBUTED_FIELDS keys."""
        return {"events": self.events, "files": self.files, "branch": self.branch}


@dataclass
class Repository:  # pylint: disable=too-many-instance-attributes  # mirrors the documented JSON object
    """One scanned directory, its loggability and the failure that hit it, if any."""

    name: str
    path: str
    loggable: bool = False
    reason: Optional[str] = None
    host: Optional[str] = None
    project: Optional[str] = None
    error: Optional[str] = None
    unattributed: Optional[Unattributed] = None

    def to_dict(self) -> Dict[str, Any]:
        """Render with the REPOSITORY_FIELDS keys."""
        return {
            "name": self.name,
            "path": self.path,
            "loggable": self.loggable,
            "reason": self.reason,
            "host": self.host,
            "project": self.project,
            "error": self.error,
            "unattributed": self.unattributed.to_dict() if self.unattributed else None,
        }


@dataclass
class Evidence:
    """One directory's contribution to a target: how it was seen and how many times."""

    repository: str
    via: str
    count: int

    def to_dict(self) -> Dict[str, Any]:
        """Render with the EVIDENCE_FIELDS keys."""
        return {"repository": self.repository, "via": self.via, "count": self.count}


@dataclass
class Target:  # pylint: disable=too-many-instance-attributes  # mirrors the documented JSON object
    """One posting target: an issue or MR with the evidence of every directory that saw it."""

    kind: str
    iid: int
    loggable: bool
    host: Optional[str]
    project: Optional[str]
    repository: str
    path: str
    evidence: List[Evidence] = field(default_factory=list)
    logged_seconds: Optional[int] = None

    @property
    def ref(self) -> str:
        """The target as `timelog add` takes it: `42` for an issue, `!42` for an MR."""
        return f"!{self.iid}" if self.kind == "mr" else str(self.iid)

    def to_dict(self) -> Dict[str, Any]:
        """Render with the TARGET_FIELDS keys."""
        return {
            "kind": self.kind,
            "id": self.iid,
            "ref": self.ref,
            "loggable": self.loggable,
            "host": self.host,
            "project": self.project,
            "repository": self.repository,
            "path": self.path,
            "logged_seconds": self.logged_seconds,
            "evidence": [item.to_dict() for item in self.evidence],
        }


@dataclass
class InstanceRead:
    """One GitLab instance's logged-time read, through the hosts that reach it."""

    instance: str
    hosts: List[str]
    user: Optional[str] = None
    seconds: Optional[int] = None
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Render with the INSTANCE_FIELDS keys."""
        return {
            "instance": self.instance,
            "hosts": self.hosts,
            "user": self.user,
            "seconds": self.seconds,
            "error": self.error,
        }


@dataclass
class EntryWithoutEvidence:
    """Logged time on a target no scanned repository showed evidence for."""

    instance: str
    project: str
    kind: str
    iid: Optional[int]
    seconds: int

    def to_dict(self) -> Dict[str, Any]:
        """Render with the WITHOUT_EVIDENCE_FIELDS keys."""
        return {
            "instance": self.instance,
            "project": self.project,
            "kind": self.kind,
            "id": self.iid,
            "seconds": self.seconds,
        }


@dataclass
class Logged:
    """Time already logged on the date, across every instance read."""

    total_seconds: int = 0
    error: Optional[str] = None
    instances: List[InstanceRead] = field(default_factory=list)
    without_evidence: List[EntryWithoutEvidence] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Render with the LOGGED_FIELDS keys."""
        return {
            "total_seconds": self.total_seconds,
            "error": self.error,
            "instances": [item.to_dict() for item in self.instances],
            "without_evidence": [item.to_dict() for item in self.without_evidence],
        }


@dataclass
class ActivityAllReport:
    """The full result of one `projctl activity --all` run."""

    activity_date: date
    root: str
    hours: float
    repositories: List[Repository]
    targets: List[Target]
    logged: Logged
    shortfall_seconds: Optional[int]

    @property
    def complete(self) -> bool:
        """False when any repository or instance carries an error, or glab's host list failed."""
        return not (
            self.logged.error
            or any(repo.error for repo in self.repositories)
            or any(inst.error for inst in self.logged.instances)
        )

    def to_dict(self) -> Dict[str, Any]:
        """Render the report in the JSON shape documented for `activity --all --json`."""
        return {
            "date": self.activity_date.isoformat(),
            "root": self.root,
            "hours": self.hours,
            "complete": self.complete,
            "shortfall_seconds": self.shortfall_seconds,
            "repositories": [repo.to_dict() for repo in self.repositories],
            "targets": [target.to_dict() for target in self.targets],
            "logged": self.logged.to_dict(),
        }

    def print_table(self) -> None:
        """Print a human-readable summary to stdout; the layout is not a contract."""
        print(
            f"Activity on {self.activity_date.isoformat()} under {self.root} ({self.hours:g}h day)"
        )
        print()
        self._print_targets()
        self._print_repository_notes()
        self._print_logged()
        failures = [f"{r.name}: {r.error}" for r in self.repositories if r.error]
        failures += [f"{i.instance}: {i.error}" for i in self.logged.instances if i.error]
        if self.logged.error:
            failures.append(f"glab hosts: {self.logged.error}")
        if failures:
            print()
            print("Failures:")
            for failure in failures:
                print(f"  {failure}")
        print()
        if self.shortfall_seconds is None:
            print("Shortfall: unknown (a logged-time read failed)")
        else:
            print(f"Shortfall: {_format_duration(self.shortfall_seconds)}")

    def _print_targets(self) -> None:
        if not self.targets:
            print("No attributed issues or merge requests.")
            return
        for target in self.targets:
            sources = ", ".join(f"{e.via} x{e.count} ({e.repository})" for e in target.evidence)
            logged = (
                "not loggable"
                if not target.loggable
                else (
                    "logged unknown"
                    if target.logged_seconds is None
                    else f"logged {_format_duration(target.logged_seconds)}"
                )
            )
            sigil = "!" if target.kind == "mr" else "#"
            where = target.project or target.repository
            print(f"  {sigil}{target.iid}  {where}  [{logged}]  {sources}")

    def _print_repository_notes(self) -> None:
        for repo in self.repositories:
            if repo.unattributed and (repo.unattributed.events or repo.unattributed.files):
                print()
                print(
                    f"Unattributed in {repo.name}: {repo.unattributed.events} reflog event(s), "
                    f"{repo.unattributed.files} modified file(s)"
                )
        skipped = [repo for repo in self.repositories if not repo.loggable]
        if skipped:
            print()
            print("Not loggable:")
            for repo in skipped:
                print(f"  {repo.name} ({repo.reason})")

    def _print_logged(self) -> None:
        print()
        print(f"Logged: {_format_duration(self.logged.total_seconds)}")
        for inst in self.logged.instances:
            seconds = "unknown" if inst.seconds is None else _format_duration(inst.seconds)
            print(f"  {inst.instance} as {inst.user or '?'} via {', '.join(inst.hosts)}: {seconds}")
        for entry in self.logged.without_evidence:
            label = entry.kind if entry.iid is None else f"{entry.kind} {entry.iid}"
            print(
                f"  no evidence: {entry.project} {label} on {entry.instance}: "
                f"{_format_duration(entry.seconds)}"
            )


@dataclass
class _Hosts:
    """What glab's host list and identity calls established."""

    token_hosts: Set[str] = field(default_factory=set)
    confirmed: Dict[str, str] = field(default_factory=dict)
    instances: Dict[str, InstanceRead] = field(default_factory=dict)
    reads: List[InstanceRead] = field(default_factory=list)
    list_error: Optional[str] = None


def _scp_rejection_reason(url: str) -> Optional[str]:
    if _SCP_PASSWORD_RE.match(url):
        return "credentials-in-url"
    return None if _SCP_LIKE_RE.match(url) else "local-path"


def _rejection_reason(url: str) -> Optional[str]:
    """Return why `url` is outside the loggable forms, or None when it is inside them."""
    if url.startswith("file://"):
        return "local-path"
    if "://" not in url:
        return _scp_rejection_reason(url)
    if url.split("://", 1)[0].lower() not in ("http", "https"):
        return "unsupported-scheme"
    if "?" in url or "#" in url:
        return "unparseable"
    try:
        parts = urlsplit(url)
        if "@" in parts.netloc:
            return "credentials-in-url"
        unparseable = not parts.hostname or not parts.path.strip("/")
    except ValueError:
        unparseable = True
    return "unparseable" if unparseable else None


def _classify_origin(url: str) -> Tuple[Optional[Tuple[str, str]], Optional[str]]:
    """Return ((host, project), None) for a loggable-form origin, else (None, reason).

    The form gate runs before any parsing because the shared parsers copy
    userinfo into what they return.
    """
    reason = _rejection_reason(url)
    if reason:
        return None, reason
    host = extract_host_from_url(base_url_from_remote(url)).casefold()
    project = repo_path_from_remote(url)
    if not host or not project:
        return None, "unparseable"
    return (host, project), None


def _is_plain_host(value: Any) -> bool:
    """Return whether `value` is a non-empty string free of path, user-info and space characters."""
    return isinstance(value, str) and bool(value) and not _UNUSABLE_HOST_CHARS_RE.search(value)


def _read_origin(directory: Path) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Return (url, reason, error) for a directory's origin; url is None unless readable."""
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, UnicodeDecodeError) as exc:
        return None, "origin-unreadable", f"origin read failed: {exc}"
    if result.returncode == _GIT_REMOTE_NO_SUCH_REMOTE:
        return None, "no-origin", None
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        return None, "origin-unreadable", f"origin read failed: {detail}"
    return result.stdout.strip(), None, None


def _has_git_entry(directory: Path) -> bool:
    """Return whether `directory/.git` exists; an entry that cannot be checked counts as present."""
    try:
        os.lstat(directory / ".git")
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def _entry_kind(node: Dict[str, Any]) -> Tuple[str, Optional[int]]:
    """Return (kind, iid) for a timelog node: mr, issue, or project when it names neither."""
    merge_request = node.get("mergeRequest")
    if merge_request:
        return "mr", int(merge_request["iid"])
    issue = node.get("issue")
    if issue:
        return "issue", int(issue["iid"])
    return "project", None


# pylint: disable=too-few-public-methods
# Single public entry point (run()), as ActivityHandler documents for report().
class ActivityAllHandler:
    """Builds the multi-repository activity report for one local day."""

    def __init__(self, tz: Optional[tzinfo] = None, cwd: Optional[Path] = None) -> None:
        """Initialize the handler.

        Args:
            tz: Local timezone handed to both composed handlers so the scan's
                day and the logged-time window agree; None means system local.
            cwd: Directory the anchor repository is resolved from; None means
                the process's working directory.
        """
        self._tz = tz
        self._cwd = cwd
        self._timelog = TimelogHandler(tz=tz)

    def run(
        self, date_str: Optional[str] = None, hours: float = DEFAULT_HOURS
    ) -> ActivityAllReport:
        """Scan every sibling repository and attach logged time and the shortfall.

        Args:
            date_str: Date as YYYY-MM-DD; defaults to today, local.
            hours: The day's hours, in (0, 24].

        Raises:
            ValueError: If the date or hours are invalid.
            PlatformError: If the working directory has no derivable main checkout.
        """
        validate_hours(hours)
        day = self._parse_day(date_str)
        anchor = get_repo_root(
            self._cwd, context="'projctl activity --all'", require_main_checkout=True
        )
        root = anchor.parent
        logger.debug("activity --all root: %s", root)

        hosts = self._read_hosts()
        repositories, targets = self._scan(root, day, hosts)
        logged = self._attach_logged(day, hosts, targets)
        shortfall = None
        if not logged.error and not any(inst.error for inst in logged.instances):
            shortfall = round(hours * 3600) - logged.total_seconds
        return ActivityAllReport(day, str(root), hours, repositories, targets, logged, shortfall)

    def _parse_day(self, date_str: Optional[str]) -> date:
        if not date_str:
            return datetime.now(timezone.utc).astimezone(self._tz).date()
        try:
            return datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError(f"Invalid date {date_str!r}; expected YYYY-MM-DD") from exc

    # ------------------------------------------------------------------
    # glab hosts and identity
    # ------------------------------------------------------------------

    def _read_hosts(self) -> _Hosts:
        hosts = _Hosts()
        try:
            names = self._token_host_names()
        except PlatformError as exc:
            hosts.list_error = str(exc)
            logger.debug("glab host list unreadable: %s", exc)
            return hosts
        hosts.token_hosts = set(names)
        for host in sorted(names):
            self._confirm_host(hosts, host)
        return hosts

    @staticmethod
    def _token_host_names() -> List[str]:
        """Return the casefolded hosts glab holds a token for, the environment default included."""
        _, out, err = run_glab_command_status(["auth", "status", "--all", "--output", "json"])
        try:
            entries = json.loads(out)["hosts"]
            if not isinstance(entries, list):
                raise TypeError("hosts is not a list")
        except (ValueError, KeyError, TypeError) as exc:
            detail = err.strip()[:200] or "no host list on stdout"
            raise PlatformError(f"glab auth status gave no readable host list: {detail}") from exc
        names: Set[str] = set()
        environment_seen = False
        for entry in entries:
            if not isinstance(entry, dict) or not _is_plain_host(entry.get("host")):
                raise PlatformError("glab auth status listed a host entry without a host name")
            source = str(entry.get("token_source") or _NO_TOKEN).casefold()
            logger.debug("glab host %s token source %s", entry["host"], source)
            if source != _NO_TOKEN:
                names.add(entry["host"].casefold())
            environment_seen = environment_seen or source == _ENV_TOKEN
        if environment_seen:
            names.add(ActivityAllHandler._default_host())
        return sorted(names)

    @staticmethod
    def _default_host() -> str:
        code, out, _ = run_glab_command_status(["config", "get", "host"])
        value = _URL_PREFIX_RE.sub("", out.strip()).rstrip("/").casefold()
        if code != 0 or not _is_plain_host(value):
            raise PlatformError("glab's default host could not be read as a plain host name")
        return value

    def _confirm_host(self, hosts: _Hosts, host: str) -> None:
        try:
            identity = self._timelog.resolve_identity(host)
        except PlatformError as exc:
            hosts.reads.append(InstanceRead(host, [host], error=str(exc)))
            logger.debug("identity failed on %s: %s", host, exc)
            return
        instance = hosts.instances.get(identity.instance)
        if instance is None:
            instance = InstanceRead(identity.instance, [], user=identity.username)
            hosts.instances[identity.instance] = instance
            hosts.reads.append(instance)
        instance.hosts.append(host)
        hosts.confirmed[host] = identity.instance

    # ------------------------------------------------------------------
    # Discovery, classification and the per-directory scan
    # ------------------------------------------------------------------

    @staticmethod
    def _candidates(root: Path) -> List[Path]:
        seen: Set[Path] = set()
        found: List[Path] = []
        try:
            children = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            raise PlatformError(f"Cannot list {root}: {exc}") from exc
        for child in children:
            if not child.is_dir() or not _has_git_entry(child):
                logger.debug("skipping %s: no git repository", child.name)
                continue
            resolved = child.resolve()
            if resolved in seen:
                logger.debug("skipping %s: duplicate of an earlier directory", child.name)
                continue
            seen.add(resolved)
            found.append(child)
        return found

    def _scan(self, root: Path, day: date, hosts: _Hosts) -> Tuple[List[Repository], List[Target]]:
        repositories: List[Repository] = []
        rows: Dict[Tuple[Any, ...], Target] = {}
        for directory in self._candidates(root):
            repo = Repository(directory.name, str(directory))
            repositories.append(repo)
            instance = self._classify(repo, directory, hosts)
            report, scan_error = self._scan_directory(directory, day)
            repo.error = (
                "; ".join(
                    part
                    for part in (repo.error, scan_error and f"scan failed: {scan_error}")
                    if part
                )
                or None
            )
            logger.debug("repository %s: reason %s", repo.name, repo.reason)
            if report is None:
                continue
            repo.unattributed = Unattributed(
                report.unattributed_events, report.unattributed_files, report.unattributed_branch
            )
            self._merge(rows, repo, instance, report)
        return repositories, list(rows.values())

    def _scan_directory(
        self, directory: Path, day: date
    ) -> Tuple[Optional[ActivityReport], Optional[str]]:
        try:
            handler = ActivityHandler(tz=self._tz, cwd=directory)
            return handler.report(day.isoformat()), None
        except (PlatformError, OSError) as exc:
            return None, str(exc)

    @staticmethod
    def _classify(repo: Repository, directory: Path, hosts: _Hosts) -> Optional[str]:
        """Fill the repo's loggability fields; return its instance when loggable."""
        url, reason, error = _read_origin(directory)
        repo.error = error
        if url is None:
            repo.reason = reason
            return None
        parsed, reason = _classify_origin(url)
        if parsed is None:
            repo.reason = reason
            return None
        host, project = parsed
        if not hosts.list_error and host in hosts.confirmed:
            repo.loggable, repo.host, repo.project = True, host, project
            return hosts.confirmed[host]
        listed = host in hosts.token_hosts
        repo.reason = "unconfirmed-host" if hosts.list_error or listed else "no-glab-login"
        return None

    @staticmethod
    def _merge(
        rows: Dict[Tuple[Any, ...], Target],
        repo: Repository,
        instance: Optional[str],
        report: ActivityReport,
    ) -> None:
        for issue in report.issues:
            kind = "mr" if issue.via == "review" else "issue"
            if instance and repo.project:
                key: Tuple[Any, ...] = (instance, repo.project.casefold(), kind, issue.issue_id)
            else:
                key = (repo.path, kind, issue.issue_id)
            target = rows.get(key)
            if target is None:
                target = Target(
                    kind,
                    issue.issue_id,
                    instance is not None,
                    repo.host,
                    repo.project,
                    repo.name,
                    repo.path,
                )
                rows[key] = target
            target.evidence.append(Evidence(repo.name, issue.via, issue.count))

    # ------------------------------------------------------------------
    # Logged time, matching and totals
    # ------------------------------------------------------------------

    def _attach_logged(self, day: date, hosts: _Hosts, targets: List[Target]) -> Logged:
        logged = Logged(error=hosts.list_error, instances=list(hosts.reads))
        by_key: Dict[Tuple[Any, ...], Target] = {}
        for target in targets:
            if not target.loggable:
                continue
            instance = hosts.confirmed[str(target.host)]
            by_key[(instance, str(target.project).casefold(), target.kind, target.iid)] = target
            target.logged_seconds = 0
        unmatched: Dict[Tuple[Any, ...], EntryWithoutEvidence] = {}
        for inst in logged.instances:
            if inst.error:
                continue
            try:
                nodes = self._timelog.day_entries(inst.hosts[0], str(inst.user), day)
            except PlatformError as exc:
                inst.error = str(exc)
                continue
            inst.seconds = sum(int(node["timeSpent"]) for node in nodes)
            logged.total_seconds += inst.seconds
            logger.debug(
                "instance %s hosts %s user %s entries %d",
                inst.instance,
                inst.hosts,
                inst.user,
                len(nodes),
            )
            for node in nodes:
                self._place_entry(inst.instance, node, by_key, unmatched)
        self._null_failed_instances(hosts, targets)
        logged.without_evidence = list(unmatched.values())
        return logged

    @staticmethod
    def _place_entry(
        instance: str,
        node: Dict[str, Any],
        by_key: Dict[Tuple[Any, ...], Target],
        unmatched: Dict[Tuple[Any, ...], EntryWithoutEvidence],
    ) -> None:
        seconds = int(node["timeSpent"])
        project = str((node.get("project") or {}).get("fullPath") or "unknown")
        kind, iid = _entry_kind(node)
        target = by_key.get((instance, project.casefold(), kind, iid))
        if target is not None:
            target.logged_seconds = (target.logged_seconds or 0) + seconds
            return
        key = (instance, project.casefold(), kind, iid)
        entry = unmatched.setdefault(key, EntryWithoutEvidence(instance, project, kind, iid, 0))
        entry.seconds += seconds

    @staticmethod
    def _null_failed_instances(hosts: _Hosts, targets: List[Target]) -> None:
        failed = {inst.instance for inst in hosts.instances.values() if inst.error}
        for target in targets:
            if target.loggable and hosts.confirmed[str(target.host)] in failed:
                target.logged_seconds = None
