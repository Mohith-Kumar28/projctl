# pylint: disable=too-many-lines
# One handler class covering issue/epic/milestone/MR loading plus the --json
# fold; splitting it would scatter one resource type's load path across
# multiple files for no locality gain.
"""Ticket (issue/epic/milestone/MR) loader handler.

`load_mr_comments_json()` is the `--json` counterpart to `load_mr_comments()`:
it folds the same notes into one thread record per discussion and adds the
viewer identity, under the key contract ENVELOPE_FIELDS / THREAD_RECORD_FIELDS
/ NOTE_RECORD_FIELDS own — the whole cross-repo contract for a consumer this
repository does not ship, so the emitted keys are asserted against those
tuples rather than left to drift.
"""

import json
import logging
import re
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ..config import Config
from ..exceptions import PlatformError
from ..formatters import (
    print_epic,
    print_issue,
    print_milestone,
    print_mr,
    print_mr_comments,
)
from ..utils.git_helpers import extract_path_from_url, parse_epic_url, parse_issue_url
from ..utils.gitlab_identity import CURRENT_USER_QUERY, extract_current_username
from ..utils.glab_runner import parse_graphql_data, run_glab_command

logger = logging.getLogger(__name__)

# Each tuple owns one --json payload level's key set; a producer test asserts the built
# dict's keys equal it, so an added or dropped field cannot drift out of the contract.
ENVELOPE_FIELDS: Tuple[str, ...] = (
    "viewer",
    "author_username",
    "source_project_id",
    "target_project_id",
    "web_url",
    "title",
    "source_branch",
    "target_branch",
)

THREAD_RECORD_FIELDS: Tuple[str, ...] = (
    "discussion_id",
    "notes",
    "resolvable",
    "resolved",
    "claim",
    "file_path",
    "line",
    "created_at",
    "skip",
    "skip_reason",
)

NOTE_RECORD_FIELDS: Tuple[str, ...] = (
    "id",
    "discussion_id",
    "author",
    "author_username",
    "body",
    "resolvable",
    "resolved",
    "file_path",
    "line",
    "created_at",
)

# skip_reason values, evaluated against a thread in this order — the first
# arm to fire owns the reason.
_SKIP_RESOLVED = "resolved"
_SKIP_BLANK_DISCUSSION_ID = "blank_discussion_id"
_SKIP_UNUSABLE_CREATED_AT = "unusable_created_at"
_SKIP_ANSWERED_BY_VIEWER = "answered_by_viewer"
_SKIP_UNIDENTIFIABLE_AUTHOR = "unidentifiable_author"

# Sorts before every real GitLab timestamp, so a note with no usable
# created_at never silently wins "last note" — the thread's own
# unusable-created_at arm is what actually excludes it from adjudication.
_UNUSABLE_TIMESTAMP_SORT_FLOOR = datetime.min.replace(tzinfo=timezone.utc)


def _parse_note_timestamp(value: str) -> Optional[datetime]:
    """Parse a GitLab note's created_at, or None if empty, unparseable, or naive."""
    if not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # Naive parses but can't compare against an aware sibling or the
        # sort floor, so it is treated as unusable rather than assumed-UTC.
        return None
    return parsed


def _note_sort_key(note: Dict[str, Any]) -> Tuple[datetime, Any]:
    """Ascending (created_at, id) sort key — ties on id, unusable timestamps sort first."""
    parsed = _parse_note_timestamp(note["created_at"]) or _UNUSABLE_TIMESTAMP_SORT_FLOOR
    return (parsed, note["id"])


def _iter_filtered_notes(
    raw_discussions: List[Dict[str, Any]],
) -> Iterator[Tuple[str, Dict[str, Any]]]:
    """Yield (discussion_id, note) for every note load_mr_comments() would keep.

    Shared by the Markdown path and the --json fold so a system note or a
    blank-body note cannot be visible on one path and hidden on the other.
    """
    for discussion in raw_discussions or []:
        # dict.get(key, "") returns None for an explicit JSON null, which
        # would violate the str type documented above.
        discussion_id = discussion.get("id") or ""
        for note in discussion.get("notes") or []:
            if note.get("system"):
                continue
            # `.get(key, "")` returns None for an explicit JSON null, not just an
            # absent key — the same trap _project_envelope() guards above.
            if not (note.get("body") or "").strip():
                continue
            yield discussion_id, note


def _build_json_note(discussion_id: str, note: Dict[str, Any]) -> Dict[str, Any]:
    """Build one --json note record: load_mr_comments()'s fields plus author_username."""
    position = note.get("position") or {}
    author = note.get("author") or {}
    return {
        "id": note["id"],
        "discussion_id": discussion_id,
        # `.get(key, "Unknown")` returns None for an explicit JSON null, not just
        # an absent key — the same trap guarded elsewhere in this function.
        "author": author.get("name") or "Unknown",
        "author_username": author.get("username") or "",
        "body": (note.get("body") or "").strip(),
        "resolvable": note.get("resolvable", False),
        "resolved": note.get("resolved", False),
        "file_path": position.get("new_path") or "",
        "line": position.get("new_line") or "",
        "created_at": note.get("created_at") or "",
    }


def _build_json_notes(raw_discussions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Build the flat --json note-record list from raw discussion objects."""
    return [
        _build_json_note(discussion_id, note)
        for discussion_id, note in _iter_filtered_notes(raw_discussions)
    ]


def _group_notes(notes: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """Group note records into threads by discussion_id.

    A note whose discussion_id is blank forms its own single-note group —
    grouping blank ids together would merge unrelated notes under a key the
    reply/resolve endpoints reject (see loader module docstring).
    """
    groups: List[List[Dict[str, Any]]] = []
    index_by_discussion_id: Dict[str, int] = {}
    for note in notes:
        discussion_id = note["discussion_id"]
        if not discussion_id:
            groups.append([note])
            continue
        idx = index_by_discussion_id.get(discussion_id)
        if idx is None:
            index_by_discussion_id[discussion_id] = len(groups)
            groups.append([note])
        else:
            groups[idx].append(note)
    return groups


def _fold_thread(notes: List[Dict[str, Any]], viewer: str) -> Dict[str, Any]:
    """Fold one discussion's note records into a single thread record.

    Args:
        notes: Every note record sharing one discussion_id (or, for a blank
            discussion_id, the single note minted on its own — see
            `_group_notes`), in transport order.
        viewer: The authenticated username, compared against each note's
            `author_username`.

    Returns:
        One thread record carrying exactly THREAD_RECORD_FIELDS.
    """
    resolvable_notes = [n for n in notes if n["resolvable"]]
    resolvable = bool(resolvable_notes)
    resolved = resolvable and all(n["resolved"] for n in resolvable_notes)

    blank_discussion_id = notes[0]["discussion_id"] == ""
    unusable_created_at = any(_parse_note_timestamp(n["created_at"]) is None for n in notes)

    sorted_notes = sorted(notes, key=_note_sort_key)
    last_note = sorted_notes[-1]

    # The last note not authored by viewer, keeping a mid-thread reply from
    # us out of the claim and letting a reviewer's follow-up replace it.
    claim_note = None
    for note in sorted_notes:
        if note["author_username"] != viewer:
            claim_note = note

    if claim_note is not None:
        claim = claim_note["body"]
        file_path = claim_note["file_path"]
        line = claim_note["line"]
        created_at = claim_note["created_at"]
    else:
        claim = ""
        file_path = ""
        line = ""
        created_at = ""

    if resolved:
        skip, skip_reason = True, _SKIP_RESOLVED
    elif blank_discussion_id:
        skip, skip_reason = True, _SKIP_BLANK_DISCUSSION_ID
    elif unusable_created_at:
        skip, skip_reason = True, _SKIP_UNUSABLE_CREATED_AT
    elif last_note["author_username"] == viewer:
        skip, skip_reason = True, _SKIP_ANSWERED_BY_VIEWER
    elif last_note["author_username"] == "":
        skip, skip_reason = True, _SKIP_UNIDENTIFIABLE_AUTHOR
    else:
        skip, skip_reason = False, ""

    # A blank key groups nothing (see _group_notes); minting the id from the
    # note itself keeps two such threads distinguishable in the gate.
    discussion_id = str(notes[0]["id"]) if blank_discussion_id else notes[0]["discussion_id"]

    return {
        "discussion_id": discussion_id,
        "notes": sorted_notes,
        "resolvable": resolvable,
        "resolved": resolved,
        "claim": claim,
        "file_path": file_path,
        "line": line,
        "created_at": created_at,
        "skip": skip,
        "skip_reason": skip_reason,
    }


def _project_envelope(mr_data: Dict[str, Any], viewer: str) -> Dict[str, Any]:
    """Project glab's raw `mr view` payload onto the --json envelope's owned key set.

    `load_mr_comments()`'s `mr` key is glab's own output verbatim, a key set
    this repository does not own; --json emits a guarded projection instead.
    """
    author = mr_data.get("author") or {}
    return {
        "viewer": viewer,
        # `.get(key, "")` returns None for an explicit JSON null, not just an
        # absent key — the same trap _iter_filtered_notes() guards above.
        "author_username": author.get("username") or "",
        "source_project_id": mr_data.get("source_project_id"),
        "target_project_id": mr_data.get("target_project_id"),
        "web_url": mr_data.get("web_url") or "",
        "title": mr_data.get("title") or "",
        "source_branch": mr_data.get("source_branch") or "",
        "target_branch": mr_data.get("target_branch") or "",
    }


class TicketLoader:
    """Loads GitLab issue and epic information using the glab CLI."""

    def __init__(self, config: Config) -> None:
        """Initialize the loader.

        Args:
            config: Configuration object with defaults.
        """
        self.config = config
        self.group = config.get_default_group()

    def _run_glab_command(self, cmd: List[str]) -> str:
        """Delegate to shared glab runner."""
        return run_glab_command(cmd)

    def _parse_issue_reference(self, issue_ref: str) -> tuple:
        """Parse issue reference to extract project path and iid.

        Args:
            issue_ref: Issue reference (number, URL, or #number format).

        Returns:
            Tuple of (project_path, iid). project_path may be None if not in URL.
        """
        project_path, iid = parse_issue_url(issue_ref)
        if iid is not None:
            return (project_path, iid)
        raise ValueError(f"Cannot parse issue reference: {issue_ref}")

    def _parse_epic_reference(self, epic_ref: str) -> tuple:
        """Parse epic reference to extract group path and iid.

        Args:
            epic_ref: Epic reference (number, URL, or &number format).

        Returns:
            Tuple of (group_path, iid). group_path may be None if not in URL.

        Raises:
            ValueError: If epic reference cannot be parsed.
        """
        group_path, iid = parse_epic_url(epic_ref)
        if iid is None:
            raise ValueError(f"Cannot parse epic reference: {epic_ref}")
        return (group_path, iid)

    def _parse_milestone_reference(self, milestone_ref: str) -> tuple:
        """Parse milestone reference to extract project/group path, iid, and milestone type.

        Args:
            milestone_ref: Milestone reference (number, URL, or %number format).

        Returns:
            Tuple of (project_or_group_path, iid, is_group_milestone).
            project_or_group_path may be None if not in URL.

        Raises:
            ValueError: If milestone reference cannot be parsed.
        """
        # URL format for group milestone: https://gitlab.../groups/mygroup/-/milestones/123
        if "/groups/" in milestone_ref and "/-/milestones/" in milestone_ref:
            parts = milestone_ref.split("/-/milestones/")
            if len(parts) == 2:
                group_url = parts[0]
                iid = parts[1].split("/")[0].split("?")[0]

                # Extract group path from URL
                # Format: https://gitlab.example.com/groups/mygroup/subgroup
                if "/groups/" in group_url:
                    group_path = group_url.split("/groups/")[-1]
                elif "//" in group_url:
                    # Fallback: take everything after the domain
                    group_path = "/".join(group_url.split("//")[1].split("/")[1:])
                else:
                    group_path = group_url

                return (group_path, iid, True)

        # URL format for project milestone: https://gitlab.../group/project/-/milestones/123
        if "/-/milestones/" in milestone_ref:
            parts = milestone_ref.split("/-/milestones/")
            if len(parts) == 2:
                project_url = parts[0]
                iid = parts[1].split("/")[0].split("?")[0]
                return (extract_path_from_url(project_url), iid, False)

        # %123 format (GitLab milestone reference)
        if milestone_ref.startswith("%"):
            return (None, milestone_ref[1:], None)

        # Plain number
        if milestone_ref.isdigit():
            return (None, milestone_ref, None)

        raise ValueError(f"Cannot parse milestone reference: {milestone_ref}")

    def parse_reference(self, reference: str) -> tuple:
        """Parse a resource reference string into its type, id, and optional project.

        Supported prefixes: # (issue), & (epic), % (milestone), ! (MR).
        Plain numbers are treated as issues.
        Full GitLab URLs are also accepted.

        Args:
            reference: Reference string such as "#123", "&21", "!5", "%10", or a URL.

        Returns:
            Tuple of (resource_type, resource_id, project_path).
            resource_type is one of "issue", "epic", "milestone", "mr".
            project_path is the extracted project/group path or None.

        Raises:
            ValueError: If the reference format is not recognised.
        """
        # URL-based detection
        if "://" in reference:
            if "/-/issues/" in reference:
                project_path, iid = parse_issue_url(reference)
                return ("issue", iid, project_path)
            if "/-/epics/" in reference:
                group_path, iid = self._parse_epic_reference(reference)
                return ("epic", iid, group_path)
            if "/-/milestones/" in reference:
                path, iid, _ = self._parse_milestone_reference(reference)
                return ("milestone", iid, path)
            if "/-/merge_requests/" in reference:
                mr_iid = reference.split("/-/merge_requests/")[-1].split("/")[0].split("?")[0]
                project_path_val = extract_path_from_url(reference.split("/-/merge_requests/")[0])
                return ("mr", mr_iid, project_path_val)

        prefix_map = {"#": "issue", "&": "epic", "%": "milestone", "!": "mr"}
        if reference[0] in prefix_map:
            return (prefix_map[reference[0]], reference[1:], None)

        if reference.isdigit():
            return ("issue", reference, None)

        raise ValueError(f"Invalid reference: {reference!r}")

    def _fetch_issue(self, issue_ref: str, project: Optional[str] = None) -> Dict[str, Any]:
        """Fetch raw issue data from GitLab without printing.

        Args:
            issue_ref: Issue reference (number, URL, or #number format).
            project: Optional project path override (e.g. "group/project").

        Returns:
            Dictionary containing issue data.

        Raises:
            PlatformError: If loading fails.
        """
        project_path, iid = self._parse_issue_reference(issue_ref)

        # The explicit project kwarg takes priority over the URL-parsed path.
        effective_project = project or project_path

        if effective_project:
            encoded_project = urllib.parse.quote(effective_project, safe="")
        else:
            # Use current repo via glab's :fullpath shorthand
            encoded_project = ":fullpath"

        api_endpoint = f"projects/{encoded_project}/issues/{iid}"

        output = self._run_glab_command(["api", api_endpoint])
        return json.loads(output)  # type: ignore[no-any-return]

    def load_issue(self, issue_ref: str, project: Optional[str] = None) -> Dict[str, Any]:
        """Load issue information from GitLab and print it.

        Args:
            issue_ref: Issue reference (number, URL, or #number format).
            project: Optional project path override (e.g. "group/project").

        Returns:
            Dictionary containing issue data.

        Raises:
            PlatformError: If loading fails.
        """
        issue_data = self._fetch_issue(issue_ref, project)

        timing: Dict[str, Any] = {}
        project_id = issue_data.get("project_id")
        issue_iid = issue_data.get("iid")
        if project_id and issue_iid:
            history = self._get_status_history(project_id, issue_iid)
            timing = self._compute_timing(history)

        # Print formatted issue info immediately for interactive use.
        self.print_ticket_info({"issue": issue_data, "epic": None, "links": None, "timing": timing})

        return issue_data  # type: ignore[no-any-return]

    def _fetch_epic(self, group_path: str, epic_iid: int) -> Dict[str, Any]:
        """Fetch epic data from GitLab API by group path and iid.

        Args:
            group_path: GitLab group path.
            epic_iid: Epic iid within the group.

        Returns:
            Dictionary containing epic data.

        Raises:
            PlatformError: If loading fails.
        """
        encoded_group = urllib.parse.quote(group_path, safe="")
        api_endpoint = f"groups/{encoded_group}/epics/{epic_iid}"

        output = self._run_glab_command(["api", api_endpoint])
        epic_data = json.loads(output)

        # Epic assignees are not exposed by the REST API; fetch via GraphQL WorkItem widgets.
        epic_data["assignees"] = self._fetch_epic_assignees(group_path, epic_iid)
        return epic_data  # type: ignore[no-any-return]

    def _fetch_epic_assignees(self, group_path: str, epic_iid: int) -> List[Dict[str, str]]:
        """Fetch epic assignees via GraphQL, which the REST API does not expose.

        Args:
            group_path: GitLab group full path.
            epic_iid: Epic IID within the group.

        Returns:
            List of assignee dicts with 'name' and 'username' keys. Empty if none or on error.
        """
        query = (
            "query($groupPath: ID!, $iid: String!) { "
            "group(fullPath: $groupPath) { workItem(iid: $iid) { widgets { type "
            "... on WorkItemWidgetAssignees { assignees { nodes { name username } } } } } } }"
        )
        try:
            output = self._run_glab_command(
                [
                    "api",
                    "graphql",
                    "-f",
                    f"query={query}",
                    "-f",
                    f"groupPath={group_path}",
                    "-f",
                    f"iid={epic_iid}",
                ]
            )
            data = json.loads(output)
            widgets = data.get("data", {}).get("group", {}).get("workItem", {}).get("widgets", [])
            for widget in widgets:
                if widget.get("type") == "ASSIGNEES":
                    nodes: List[Dict[str, str]] = widget.get("assignees", {}).get("nodes", [])
                    return nodes
        except (PlatformError, json.JSONDecodeError, KeyError, AttributeError) as err:
            logger.warning("Failed to fetch epic assignees for iid %s: %s", epic_iid, err)
        return []

    def load_epic(self, epic_ref: str) -> Dict[str, Any]:
        """Load epic information from GitLab.

        Args:
            epic_ref: Epic reference (e.g. "&21", plain number, or full URL).

        Returns:
            Dictionary containing epic data.

        Raises:
            PlatformError: If loading fails.
            ValueError: If the group path cannot be determined.
        """
        parsed_group, epic_iid = self._parse_epic_reference(epic_ref)
        final_group_path = parsed_group or self.config.get_default_group()

        if not final_group_path:
            raise ValueError(
                "Group path is required to load epic.\n"
                "Either include the group in the URL or set 'default_group' in config."
            )

        return self._fetch_epic(final_group_path, int(epic_iid))

    def _get_group_milestone_id(self, group_path: str, milestone_iid: str) -> Optional[str]:
        """Convert group milestone iid to id.

        Group milestone API requires id, not iid.
        List all milestones and find the one matching the iid.

        Args:
            group_path: GitLab group path.
            milestone_iid: Milestone iid within the group.

        Returns:
            Milestone id as string, or None if not found.

        Raises:
            PlatformError: If API call fails.
        """
        encoded_group = urllib.parse.quote(group_path, safe="")
        api_endpoint = f"groups/{encoded_group}/milestones?per_page=100"

        try:
            output = self._run_glab_command(["api", api_endpoint])
            milestones = json.loads(output) if output else []

            for ms in milestones:
                if str(ms.get("iid")) == str(milestone_iid):
                    return str(ms.get("id"))

            return None
        except (PlatformError, json.JSONDecodeError) as err:
            logger.warning("Failed to resolve milestone iid to id: %s", err)
            return None

    def load_epic_issues(self, group_path: str, epic_iid: int) -> List[Dict[str, Any]]:
        """Load all issues associated with an epic.

        Args:
            group_path: GitLab group path.
            epic_iid: Epic iid within the group.

        Returns:
            List of issue dictionaries.

        Raises:
            PlatformError: If loading fails.
        """
        encoded_group = urllib.parse.quote(group_path, safe="")
        api_endpoint = f"groups/{encoded_group}/epics/{epic_iid}/issues?per_page=100"

        try:
            output = self._run_glab_command(["api", api_endpoint])
            if not output:
                return []
            return json.loads(output)  # type: ignore[no-any-return]
        except PlatformError as err:
            logger.warning("Failed to load epic issues: %s", err)
            return []

    def load_epic_with_issues(self, epic_ref: str) -> Dict[str, Any]:
        """Load epic and all its associated issues.

        Args:
            epic_ref: Epic reference (number, URL, or &number format).

        Returns:
            Dictionary containing epic and issues data with structure:
            {
                'epic': {epic data},
                'issues': [list of issues]
            }

        Raises:
            PlatformError: If loading fails.
            ValueError: If group path cannot be determined.
        """
        # Parse epic reference
        parsed_group, epic_iid = self._parse_epic_reference(epic_ref)

        # Determine group path
        final_group_path = parsed_group or self.config.get_default_group()

        if not final_group_path:
            raise ValueError(
                "Group path is required to load epic.\n"
                "Either include the group in the URL or set 'default_group' in your glab_config.yaml file."
            )

        # Load epic data
        epic_data = self._fetch_epic(final_group_path, int(epic_iid))

        # Load epic issues and enrich each with its status timing.
        raw_issues = self.load_epic_issues(final_group_path, int(epic_iid))
        issues = []
        for issue in raw_issues:
            project_id = issue.get("project_id")
            issue_iid = issue.get("iid")
            timing: Dict[str, Any] = {}
            if project_id and issue_iid:
                history = self._get_status_history(project_id, issue_iid)
                timing = self._compute_timing(history)
            issues.append({**issue, "timing": timing})

        return {"epic": epic_data, "issues": issues}

    def _resolve_milestone_endpoints(
        self, parsed_path: Optional[str], milestone_iid: str, is_group_milestone: Optional[bool]
    ) -> tuple:
        """Resolve API endpoints for a milestone based on its type.

        Args:
            parsed_path: Group or project path, or None to use current project.
            milestone_iid: Milestone iid string.
            is_group_milestone: True for group milestone, False for project, None to auto-detect.

        Returns:
            Tuple of (api_endpoint, issues_endpoint).

        Raises:
            ValueError: If group path is required but missing.
            PlatformError: If milestone iid cannot be resolved to an id.
        """
        if is_group_milestone is None:
            is_group_milestone = bool(self.config.get_default_group())
            if is_group_milestone:
                parsed_path = self.config.get_default_group()

        if is_group_milestone:
            if not parsed_path:
                raise ValueError(
                    "Group path is required for group milestone.\n"
                    "Either include the group in the URL or set 'default_group' in your glab_config.yaml file."
                )
            encoded_path = urllib.parse.quote(parsed_path, safe="")
            milestone_id = self._get_group_milestone_id(parsed_path, milestone_iid)
            if not milestone_id:
                raise PlatformError(
                    f"Milestone iid {milestone_iid} not found in group {parsed_path}"
                )
            api_endpoint = f"groups/{encoded_path}/milestones/{milestone_id}"
            issues_endpoint = f"groups/{encoded_path}/milestones/{milestone_id}/issues?per_page=100"
        else:
            encoded_path = urllib.parse.quote(parsed_path, safe="") if parsed_path else ":fullpath"
            api_endpoint = f"projects/{encoded_path}/milestones/{milestone_iid}"
            issues_endpoint = (
                f"projects/{encoded_path}/milestones/{milestone_iid}/issues?per_page=100"
            )

        return api_endpoint, issues_endpoint

    def _load_epic_map(self, issues: List[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
        """Build a mapping from epic_iid to epic data for all issues.

        Args:
            issues: List of issue dictionaries that may have epic_iid fields.

        Returns:
            Mapping from epic iid to epic data dict.
        """
        epic_map: Dict[int, Dict[str, Any]] = {}
        for issue in issues:
            epic_iid = issue.get("epic_iid")
            if not epic_iid or epic_iid in epic_map:
                continue
            project_path = issue.get("references", {}).get("full", "").split("#")[0]
            if not project_path:
                continue
            group_path = "/".join(project_path.split("/")[:-1])
            if group_path:
                try:
                    epic_map[epic_iid] = self._fetch_epic(group_path, epic_iid)
                except PlatformError as err:
                    logger.warning("Failed to load epic %s: %s", epic_iid, err)
        return epic_map

    def load_milestone(self, milestone_ref: str) -> Dict[str, Any]:
        """Load milestone information from GitLab.

        Convenience wrapper around :meth:`load_milestone_with_issues` that
        returns the full milestone data dictionary (including issues and epic map).

        Args:
            milestone_ref: Milestone reference (number, URL, or %number format).

        Returns:
            Dictionary containing milestone, issues, and epic mapping.

        Raises:
            PlatformError: If loading fails.
        """
        return self.load_milestone_with_issues(milestone_ref)

    def load_milestone_with_issues(self, milestone_ref: str) -> Dict[str, Any]:
        """Load milestone and all its associated issues.

        Args:
            milestone_ref: Milestone reference (number, URL, or %number format).

        Returns:
            Dictionary containing milestone, issues, and epic mapping with structure:
            {
                'milestone': {milestone data},
                'issues': [list of issues],
                'epic_map': {epic_iid: epic_data}
            }

        Raises:
            PlatformError: If loading fails.
        """
        parsed_path, milestone_iid, is_group_milestone = self._parse_milestone_reference(
            milestone_ref
        )
        api_endpoint, issues_endpoint = self._resolve_milestone_endpoints(
            parsed_path, milestone_iid, is_group_milestone
        )

        output = self._run_glab_command(["api", api_endpoint])
        milestone_data = json.loads(output)

        try:
            issues_output = self._run_glab_command(["api", issues_endpoint])
            issues = json.loads(issues_output) if issues_output else []
        except PlatformError as err:
            logger.warning("Failed to load milestone issues: %s", err)
            issues = []

        return {
            "milestone": milestone_data,
            "issues": issues,
            "epic_map": self._load_epic_map(issues),
        }

    def load_issue_links(self, project_path: str, issue_iid: str) -> Dict[str, List[Dict]]:
        """Load issue dependency links (blocking and blocked relationships).

        Args:
            project_path: GitLab project path.
            issue_iid: Issue iid within the project.

        Returns:
            Dictionary with 'blocking' and 'blocked' lists.

        Raises:
            PlatformError: If loading fails.
        """
        encoded_project = urllib.parse.quote(project_path, safe="")
        api_endpoint = f"projects/{encoded_project}/issues/{issue_iid}/links"

        try:
            output = self._run_glab_command(["api", api_endpoint])
            if not output:
                return {"blocking": [], "blocked": []}

            links = json.loads(output)

            # Separate into blocking (this issue blocks others) and blocked (this issue is blocked by others)
            blocking = []
            blocked_by = []

            for link in links:
                link_type = link.get("link_type")
                if link_type == "blocks":
                    # This issue blocks the linked issue
                    blocking.append(link)
                elif link_type == "is_blocked_by":
                    # This issue is blocked by the linked issue
                    blocked_by.append(link)

            return {"blocking": blocking, "blocked_by": blocked_by}
        except PlatformError as err:
            logger.warning("Failed to load issue links: %s", err)
            return {"blocking": [], "blocked_by": []}

    def load_ticket_with_epic(self, issue_ref: str) -> Dict[str, Any]:
        """Load issue and its related epic information.

        Args:
            issue_ref: Issue reference (number, URL, or #number format).

        Returns:
            Dictionary containing issue and epic data.

        Raises:
            PlatformError: If loading fails.
        """
        # Use _fetch_issue to avoid printing here; print_ticket_info is called by the caller.
        issue_data = self._fetch_issue(issue_ref)

        timing: Dict[str, Any] = {}
        project_id = issue_data.get("project_id")
        issue_iid_val = issue_data.get("iid")
        if project_id and issue_iid_val:
            history = self._get_status_history(project_id, issue_iid_val)
            timing = self._compute_timing(history)

        result: Dict[str, Any] = {
            "issue": issue_data,
            "epic": None,
            "links": {"blocking": [], "blocked_by": []},
            "timing": timing,
        }

        # Check if issue has an associated epic
        epic_iid = issue_data.get("epic_iid")
        if epic_iid:
            # Extract group path from issue's project
            # The epic belongs to the parent group of the project
            project_path = issue_data.get("references", {}).get("full", "")
            if project_path:
                # Remove issue reference part and project name to get group
                # Format: group/subgroup/project#123
                project_full = project_path.split("#")[0]
                group_path = "/".join(project_full.split("/")[:-1])

                if group_path:
                    try:
                        epic_data = self._fetch_epic(group_path, epic_iid)
                        result["epic"] = epic_data
                    except PlatformError as err:
                        logger.warning("Failed to load epic %s: %s", epic_iid, err)
        # Load issue dependency links
        project_path = issue_data.get("references", {}).get("full", "").split("#")[0]
        if project_path:
            issue_iid = issue_data.get("iid")
            result["links"] = self.load_issue_links(project_path, str(issue_iid))

        return result

    def print_ticket_info(self, data: Dict[str, Any]) -> None:
        """Print ticket information in markdown format.

        Args:
            data: Dictionary containing issue and epic data.
        """
        print_issue(
            data["issue"],
            epic=data.get("epic"),
            links=data.get("links"),
            timing=data.get("timing", {}),
        )

    # Status values that mean the issue was rejected and no work should be counted.
    _REJECTED_STATUSES: frozenset = frozenset({"duplicate", "won't do", "wouldn't do"})
    _IN_PROGRESS_STATUS = "in progress"
    _DONE_STATUS = "done"

    def _get_status_history(self, project_id: int, issue_iid: int) -> List[Dict[str, str]]:
        """Return chronological list of status transitions from issue system notes.

        Each entry has 'status' (raw value from GitLab) and 'timestamp' (ISO 8601 string).
        GitLab returns notes newest-first; this method reverses them so callers get
        oldest-first ordering, which makes timeline reasoning straightforward.

        Args:
            project_id: GitLab project ID (numeric).
            issue_iid: Issue IID within the project.

        Returns:
            List of {'status': str, 'timestamp': str} dicts, oldest first.
            Empty list if notes cannot be fetched or no status transitions exist.
        """
        api_endpoint = f"projects/{project_id}/issues/{issue_iid}/notes?per_page=100"
        pattern = re.compile(r"set status to \*\*(.+?)\*\*", re.IGNORECASE)

        try:
            output = self._run_glab_command(["api", api_endpoint])
            notes = json.loads(output) if output else []
        except (PlatformError, json.JSONDecodeError) as err:
            logger.warning("Failed to fetch status history for issue %s: %s", issue_iid, err)
            return []

        history = []
        for note in notes:
            if not note.get("system"):
                continue
            match = pattern.search(note.get("body", ""))
            if match:
                history.append({"status": match.group(1), "timestamp": note.get("created_at", "")})

        # Notes arrive newest-first; reverse so callers see oldest-first.
        history.reverse()
        return history

    def _compute_timing(self, history: List[Dict[str, str]]) -> Dict[str, Any]:
        """Derive issue timing from a chronological status history.

        Rules:
        - start_date: timestamp of the first "In progress" transition, or None if
          the issue moved directly from "To do" to "Done" without an in-progress step.
        - end_date: timestamp of the last "Done" transition, or None.
        - is_rejected: True when the final status is "Duplicate" or "Won't do".
          Rejected issues have neither start_date nor end_date (no work counted).
        - current_status: the most recent status string, or None if no history.

        Args:
            history: Chronological list from _get_status_history (oldest first).

        Returns:
            Dict with keys: current_status, start_date, end_date, is_rejected.
        """
        if not history:
            return {
                "current_status": None,
                "start_date": None,
                "end_date": None,
                "is_rejected": False,
            }

        current_status = history[-1]["status"]
        is_rejected = current_status.lower() in self._REJECTED_STATUSES

        if is_rejected:
            return {
                "current_status": current_status,
                "start_date": None,
                "end_date": None,
                "is_rejected": True,
            }

        start_date: Optional[str] = None
        end_date: Optional[str] = None

        for entry in history:
            status_lower = entry["status"].lower()
            if start_date is None and status_lower == self._IN_PROGRESS_STATUS:
                start_date = entry["timestamp"]
            if status_lower == self._DONE_STATUS:
                # Keep updating so we capture the *last* Done transition.
                end_date = entry["timestamp"]

        return {
            "current_status": current_status,
            "start_date": start_date,
            "end_date": end_date,
            "is_rejected": False,
        }

    def print_epic_info(self, data: Dict[str, Any]) -> None:
        """Print epic information in markdown format.

        Args:
            data: Dictionary containing epic and issues data.
        """
        print_epic(
            data["epic"],
            data.get("issues", []),
            derived_dates=self._derive_epic_dates(data.get("issues", [])),
        )

    @staticmethod
    def _derive_epic_dates(
        issues: List[Dict[str, Any]],
    ) -> Dict[str, Optional[str]]:
        """Derive epic start and end dates purely from issue status flows.

        Only non-rejected issues contribute. Start is the earliest first-"In progress"
        timestamp; end is the latest last-"Done" timestamp, or None if any contributing
        issue has not yet reached "Done".

        Args:
            issues: Issues enriched with a 'timing' dict from _compute_timing.

        Returns:
            Dict with 'start_date' and 'end_date', either an ISO timestamp or None.
        """
        start_timestamps: List[str] = []
        end_timestamps: List[str] = []
        any_unfinished = False

        for issue in issues:
            timing = issue.get("timing", {})
            if timing.get("is_rejected"):
                continue
            start = timing.get("start_date")
            end = timing.get("end_date")
            if start:
                start_timestamps.append(start)
            if end:
                end_timestamps.append(end)
            else:
                any_unfinished = True

        return {
            "start_date": min(start_timestamps) if start_timestamps else None,
            "end_date": (
                None if any_unfinished else (max(end_timestamps) if end_timestamps else None)
            ),
        }

    def print_milestone_info(self, data: Dict[str, Any]) -> None:
        """Print milestone information in markdown format.

        Args:
            data: Dictionary containing milestone, issues, and epic mapping.
        """
        print_milestone(
            data["milestone"],
            data.get("issues", []),
            data.get("epic_map", {}),
        )

    def normalize_mr_ref(self, mr_ref: str) -> str:
        """Reduce any accepted MR reference form to a bare iid string.

        Public because a caller that needs the MR's *identity* rather than its
        text cannot get it from the reference it was handed: `235`, `!235` and a
        merge-request URL all name one MR.

        Args:
            mr_ref: MR reference — a number, `!number`, or a merge-request URL.

        Returns:
            The iid as a bare digit string.

        Raises:
            ValueError: If the reference is not a recognized form.
        """
        if mr_ref.startswith("!"):
            mr_ref = mr_ref[1:]
        if "://" in mr_ref:
            if "/-/merge_requests/" in mr_ref:
                mr_ref = mr_ref.split("/-/merge_requests/")[-1].split("/")[0].split("?")[0]
            else:
                raise ValueError(f"Invalid MR URL format: {mr_ref}")
        if not mr_ref.isdigit():
            raise ValueError(f"Invalid MR reference: {mr_ref}")
        return mr_ref

    def load_mr(self, mr_ref: str, project: Optional[str] = None) -> Dict[str, Any]:
        """Load merge request information from GitLab.

        Args:
            mr_ref: MR reference (number, URL, or !number format).
            project: Optional project path override (e.g. "group/project").
                     Currently informational; glab infers the project from git context.

        Returns:
            Dictionary containing MR data.

        Raises:
            PlatformError: If loading fails.
        """
        mr_ref = self.normalize_mr_ref(mr_ref)
        logger.debug("Loading MR !%s (project=%s)", mr_ref, project)
        cmd = ["mr", "view", mr_ref, "--output", "json"]
        output = self._run_glab_command(cmd)
        mr_data = json.loads(output)
        return {"mr": mr_data}

    def _fetch_mr_view_and_discussions(
        self, mr_ref: str
    ) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
        """Fetch raw MR metadata and raw discussion objects for one normalized MR ref.

        The one shared network boundary behind both load_mr_comments() and
        load_mr_comments_json() — each folds these same discussions
        differently rather than issuing the fetch twice.

        Args:
            mr_ref: Already-normalized (bare digit string) MR reference.

        Returns:
            Tuple of (mr metadata dict, list of raw discussion objects).

        Raises:
            PlatformError: If either glab call fails.
        """
        mr_data = json.loads(self._run_glab_command(["mr", "view", mr_ref, "--output", "json"]))
        raw_discussions = json.loads(
            self._run_glab_command(["mr", "note", "list", mr_ref, "--output", "json"])
        )
        return mr_data, raw_discussions

    def load_mr_comments(self, mr_ref: str) -> Dict[str, Any]:
        """Load MR metadata and non-system review comments (notes/discussions).

        Filters out system notes (auto-merge, reviewer assignments, etc.) and returns
        only human-authored comments, preserving discussion threading and inline position.

        Args:
            mr_ref: MR reference (number, URL, or !number format).

        Returns:
            Dictionary with keys ``mr`` (metadata) and ``comments`` (list of dicts with
            keys: id, discussion_id, author, body, resolvable, resolved, file_path, line,
            created_at).

            ``discussion_id`` (str) — the enclosing thread's id, not the note's. It is
            what the ``resolve:`` and ``replies:`` entries of a review YAML take (see
            ``handlers/comment.py``); ``id`` identifies a single note and is rejected
            by those endpoints, so both are returned rather than one standing in for
            the other.

            ``note["id"]`` is read without a default and ``discussion.get("id")``
            degrades to ``""``; the ``KeyError`` this makes possible is documented
            below rather than converted.

        Raises:
            PlatformError: If loading fails.
            KeyError: If a note payload omits its own ``id``.
        """
        mr_ref = self.normalize_mr_ref(mr_ref)
        logger.debug("Loading MR !%s comments", mr_ref)

        mr_data, raw_discussions = self._fetch_mr_view_and_discussions(mr_ref)

        comments: List[Dict[str, Any]] = []
        for discussion_id, note in _iter_filtered_notes(raw_discussions):
            position = note.get("position") or {}
            comments.append(
                {
                    "id": note["id"],
                    "discussion_id": discussion_id,
                    "author": (note.get("author") or {}).get("name") or "Unknown",
                    # A null body here is unreachable: _iter_filtered_notes() already
                    # filters it out above, the same way it filters an empty one.
                    "body": note.get("body", "").strip(),
                    "resolvable": note.get("resolvable", False),
                    "resolved": note.get("resolved", False),
                    # `.get(key, "")` returns None for an explicit JSON null, matching
                    # the guard _build_json_note() already uses for the same fields.
                    "file_path": position.get("new_path") or "",
                    "line": position.get("new_line") or "",
                    "created_at": note.get("created_at") or "",
                }
            )

        return {"mr": mr_data, "comments": comments}

    def _resolve_viewer(self) -> str:
        """Resolve the authenticated GitLab username for the --json envelope's `viewer` field.

        Raises:
            PlatformError: If currentUser resolves to null, or the request fails.
        """
        cmd = ["api", "graphql", "-f", f"query={CURRENT_USER_QUERY}"]
        data = parse_graphql_data(self._run_glab_command(cmd))
        return extract_current_username(data)

    def load_mr_comments_json(self, mr_ref: str) -> Dict[str, Any]:
        """Load MR metadata, the authenticated viewer, and folded discussion threads.

        The --json counterpart to load_mr_comments(): the same one `mr view`
        and `mr note list` call, folded into one thread record per
        discussion rather than one record per note, plus the viewer
        identity and a projected envelope.

        Args:
            mr_ref: MR reference (number, URL, or !number format).

        Returns:
            Dict with keys ``mr`` (ENVELOPE_FIELDS) and ``threads`` (a list
            of THREAD_RECORD_FIELDS records, each carrying ``notes``: a list
            of NOTE_RECORD_FIELDS records).

        Raises:
            PlatformError: If loading fails, or currentUser resolves to null.
            KeyError: If a note payload omits its own ``id``.
        """
        mr_ref = self.normalize_mr_ref(mr_ref)
        # Names the fold, not the flag: every --format value is served from this
        # one payload, so naming --json here would misreport a fix-mr-batch run.
        logger.debug("Loading MR !%s comments (folded thread payload)", mr_ref)

        mr_data, raw_discussions = self._fetch_mr_view_and_discussions(mr_ref)
        viewer = self._resolve_viewer()

        flat_notes = _build_json_notes(raw_discussions)
        threads = [_fold_thread(group, viewer) for group in _group_notes(flat_notes)]

        return {"mr": _project_envelope(mr_data, viewer), "threads": threads}

    def print_mr_info(self, data: Dict[str, Any], with_comments: bool = False) -> None:
        """Print merge request information in markdown format.

        Args:
            data: Dictionary containing MR data (and optionally comments).
            with_comments: When True, also prints review comments.
        """
        print_mr(data["mr"])
        if with_comments and "comments" in data:
            print_mr_comments(data["comments"])
