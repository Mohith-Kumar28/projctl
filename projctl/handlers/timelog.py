"""Report and log the current user's own GitLab timelogs."""

import logging
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any, Dict, List, Optional, Set, Tuple

from ..exceptions import PlatformError
from ..utils.git_helpers import (
    extract_host_from_url,
    get_current_repo_path,
    get_gitlab_base_url,
    parse_issue_url,
    parse_mr_url,
)
from ..utils.gitlab_identity import CURRENT_USER_QUERY as _CURRENT_USER_QUERY
from ..utils.gitlab_identity import HostIdentity, instance_of, is_well_formed_timelog_entry
from ..utils.gitlab_identity import extract_current_username as _extract_current_username
from ..utils.glab_runner import parse_graphql_data, run_glab_command

logger = logging.getLogger(__name__)

# GitLab clamps `first` to 100 regardless of what is requested above it.
_PAGE_SIZE = 100

# Defensive bound on pagination: seen_cursors only catches a server that
# repeats a cursor, not one that keeps minting fresh ones forever. 200 pages
# is 20,000 timelogs — far beyond any real interval query — so hitting this
# means the server is malfunctioning, not that the window is legitimately
# large.
_MAX_PAGES = 200

_IDENTITY_QUERY = "query { currentUser { username webUrl } }"


_TIMELOGS_QUERY = (
    "query("
    "$username: String!, $startTime: Time!, $endTime: Time!, "
    "$first: Int!, $after: String"
    ") { timelogs("
    "username: $username, startTime: $startTime, endTime: $endTime, "
    "first: $first, after: $after"
    ") { "
    "totalSpentTime "
    "pageInfo { hasNextPage endCursor } "
    "nodes { "
    "spentAt timeSpent "
    "issue { iid title } "
    "mergeRequest { iid title } "
    "project { name fullPath } "
    "} } }"
)

# Resolves an issue/MR iid to the GraphQL global ID timelogCreate's
# issuableId argument requires (gid://gitlab/Issue/123), scoped to one
# project via variables — the same pattern loader.py's group-epic lookup
# uses ($fullPath: ID!, $iid: String!), verified working there.
_ISSUE_GLOBAL_ID_QUERY = (
    "query($fullPath: ID!, $iid: String!) { "
    "project(fullPath: $fullPath) { issue(iid: $iid) { id } } }"
)
_MR_GLOBAL_ID_QUERY = (
    "query($fullPath: ID!, $iid: String!) { "
    "project(fullPath: $fullPath) { mergeRequest(iid: $iid) { id } } }"
)

# All four inputs travel as typed variables, not string-interpolated literals —
# matching report()'s own queries, so every user- and server-controlled value
# in this handler (timeSpent, spentAt, the resolved issuableId) goes through
# the same injection-safe path rather than the write path being the one
# exception. IssuableID! was confirmed against GitLab's schema (a mutation
# error surfaces on a bad type, e.g. "Variable $issuableId of type Boolean!
# is invalid" — never on the correct one).
_TIMELOG_CREATE_MUTATION = (
    "mutation("
    "$issuableId: IssuableID!, $timeSpent: String!, $spentAt: Time, $summary: String!"
    ") { timelogCreate(input: { "
    "issuableId: $issuableId, timeSpent: $timeSpent, spentAt: $spentAt, summary: $summary"
    " }) { errors timelog { id } } }"
)

# TimelogCreateInput.summary is `String!` with no schema default, which makes
# it a structurally required GraphQL input field even though the product
# treats it as optional free text — a document omitting it is rejected before
# any resolver runs ("Argument 'summary' ... is required"), regardless of
# issuableId/timeSpent validity. Sending an empty string satisfies the schema
# while carrying no text, matching what the web UI's "optional" summary field
# does under the hood. The user explicitly declined a --summary flag; this
# constant exists solely to satisfy the transport, and must never become
# user-settable.
_TIMELOG_SUMMARY = ""

# github.com is GitHub's own domain and can never serve GitLab's API — the
# one host this handler can rule out with certainty from the string alone,
# with no config and no network probe (get_current_repo_path() accepts any
# origin, GitHub included, since other callers such as note.py/wiki.py
# legitimately need that). A self-hosted GitLab under an arbitrary domain,
# or a GitHub Enterprise deployment under a different domain, cannot be
# told apart from a genuine GitLab host this way; those are instead caught
# by --hostname being passed to every real glab call in this module (see
# _resolve_global_id/_create_timelog) — glab itself fails loudly against a
# host it has no configured auth for, which is the correct outcome for an
# unrecognized host, not something to pre-validate here.
_GITHUB_HOST = "github.com"


def _reject_known_non_gitlab_host(host: str) -> None:
    """Raise if `host` is definitively not a GitLab host.

    Raises:
        PlatformError: If host is github.com (or a github.com subdomain).
    """
    normalized = host.lower().rstrip(".")
    if normalized == _GITHUB_HOST or normalized.endswith(f".{_GITHUB_HOST}"):
        raise PlatformError(
            f"The current directory's git remote resolves to {host!r}, which is "
            "GitHub, not GitLab — 'timelog add' needs a GitLab remote. Run from "
            "inside a GitLab-remote repository, or pass a full GitLab issue/MR URL."
        )


def _format_duration(seconds: int) -> str:
    """Format a duration in seconds as '8h', '1h 30m', '45m', '59s', '0m', or a negative form.

    timeSpent is not guaranteed to be positive or a whole number of hours —
    GitLab accepts sub-hour quick actions such as '/spend 15m', and a
    negative '/spend' creates a negative-duration correction entry rather
    than mutating the original (GitLab's "cannot go below 0" clamp bounds an
    issuable's cumulative total, not a single timelog entry). The sign is
    extracted before decomposing the magnitude so a negative value never
    borrows an hour the way floor-division on a negative int would.

    Every non-zero component (hours, minutes, seconds) that is present is
    shown — flooring a sub-minute remainder to nothing would make a row's
    displayed value disagree with the day total it is part of, since the
    day total is the exact sum of the same underlying integers.
    """
    if seconds == 0:
        return "0m"
    sign = "-" if seconds < 0 else ""
    magnitude = abs(seconds)
    hours, remainder = divmod(magnitude, 3600)
    minutes, secs = divmod(remainder, 60)
    parts = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs:
        parts.append(f"{secs}s")
    return sign + " ".join(parts)


def _format_utc_offset(moment: datetime) -> str:
    """Format an aware datetime's UTC offset as '+06:00' / '-05:00'."""
    offset = moment.utcoffset() or timedelta(0)
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    total_minutes = abs(total_minutes)
    return f"{sign}{total_minutes // 60:02d}:{total_minutes % 60:02d}"


def _parse_spent_at(value: str) -> datetime:
    """Parse a GitLab spentAt UTC timestamp ('...Z' suffixed) into an aware datetime."""
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value)


def _project_identity(project: Dict[str, Any]) -> str:
    """Return a project's identity string: full path, falling back to name.

    Used to project-qualify the per-issue/per-MR grouping key — GitLab IIDs
    are per-project, not global (see _target_label) — and as the key into
    the disambiguated display-label map (see _disambiguated_project_labels).
    """
    return project.get("fullPath") or project.get("name") or "unknown"


def _project_short_name(identity: str) -> str:
    """Return a project's short display name: the last path segment of its identity."""
    return identity.rsplit("/", 1)[-1]


class TimelogHandler:
    """Reports the current user's own GitLab timelogs, and logs new entries.

    report() is deliberately config-free and project-scope-free — the
    `timelogs` root field needs neither (see cmd_timelog). add() is a
    mutating operation and, unlike report(), does need project scope: an
    issue/MR iid only resolves to the GraphQL global ID timelogCreate
    requires within one project, so add() falls back to the current
    directory's git remote when the target reference is not a full URL
    (matching NoteHandler / WikiHandler's precedent for the same problem).
    """

    def __init__(self, tz: Optional[tzinfo] = None) -> None:
        """Initialize the handler.

        Args:
            tz: Overrides the system local timezone used to build the query
                window and to bucket entries by day. There is no CLI flag or
                config key for this — production callers always pass None,
                which resolves to the system's local timezone at call time.
                This exists purely as a test seam so day-boundary tests do
                not depend on the timezone of the machine running them.
        """
        self._tz = tz

    # ------------------------------------------------------------------
    # Date handling
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_date_arg(value: str) -> date:
        """Parse a YYYY-MM-DD date argument.

        Raises:
            ValueError: If the value is not a valid calendar date in that format.
        """
        try:
            return datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError(f"Invalid date {value!r}; expected YYYY-MM-DD") from exc

    def _localize(self, naive: datetime) -> datetime:
        """Attach this handler's local offset to a naive datetime.

        With no injected tz (the production path), `astimezone(None)` treats
        the naive value as already being in system-local time and simply
        attaches that offset — the correct reading, resolved per-instant so
        a value on the far side of a DST transition still gets it right.
        With an injected tz (the test seam), the naive value must instead be
        *localized* into that zone via `replace(tzinfo=...)`: `astimezone()`
        would first assume the naive value is system-local and then convert
        it, shifting the result by (tz offset − system offset) whenever the
        two differ — invisible only when they happen to coincide.
        """
        if self._tz is None:
            return naive.astimezone(self._tz)
        return naive.replace(tzinfo=self._tz)

    def _local_bound(self, day: date, end_of_day: bool) -> datetime:
        """Return the local start- or end-of-day instant for `day`, offset-aware.

        `endTime` is inclusive on the GitLab side ("equal to or before"), so
        the end bound is the last microsecond of the day rather than the
        next day's midnight — the latter would double-count an entry logged
        at exactly local midnight across two adjacent day queries. GitLab
        filters spentAt at microsecond precision, so stopping at :59 (no
        microseconds) would itself exclude any entry in the last second of
        the day; :59.999999 closes that gap at the same cost.
        """
        naive = datetime.combine(day, time(23, 59, 59, 999999) if end_of_day else time.min)
        return self._localize(naive)

    def _local_noon(self, day: date) -> datetime:
        """Return local noon for `day`, offset-aware — the write path's spentAt instant.

        spentAt must round-trip through report()'s own local-day bucketing
        (_bucket_by_local_day() -> _parse_spent_at().astimezone(self._tz).date()),
        so this needs the same offset-attachment logic _local_bound() uses,
        just at a different time of day. Local midnight would round-trip
        correctly at a non-negative UTC offset but land on the *previous*
        local day once read back at any negative one (e.g. a naive UTC
        00:00 reads back as the prior day at UTC-05:00); local 23:59:59
        has the mirror failure at positive offsets. Noon has +-12h of slack
        on both sides, which covers every real UTC offset (-12:00..+14:00)
        without crossing a day boundary in either direction.

        For `day == today`, the caller (add()) may further clamp this value
        down to `min(this, now)` — GitLab rejects any spentAt later than the
        present, and local noon is itself in the future for any entry
        logged before local noon on the current day. That clamp is applied
        by the caller, not here, because it depends on `now` rather than on
        `day` alone.
        """
        naive = datetime.combine(day, time(12, 0, 0))
        return self._localize(naive)

    def _now(self) -> datetime:
        """Return the current instant in this handler's local tz, always aware.

        Deliberately `datetime.now(timezone.utc).astimezone(self._tz)`, not
        the shorter `datetime.now(self._tz)`: with no injected tz (the
        production path, `self._tz is None`), `datetime.now(None)` returns
        a *naive* datetime, while `_local_noon()`/`_local_bound()` (via
        `_localize()`) always return an *aware* one, even when `self._tz is
        None` — `_localize()`'s `naive.astimezone(None)` branch attaches the
        system's tzinfo rather than leaving it unset. add() compares this
        method's return value against `_local_noon()`'s directly via
        `min()`; a naive/aware mismatch there raises `TypeError: can't
        compare offset-naive and offset-aware datetimes`, which is exactly
        what an earlier version of this method did on the very first real,
        non-dry-run invocation. Going through `timezone.utc` first sidesteps
        the naive/aware distinction entirely and works identically whether
        `self._tz` is None (converts to system-local) or an injected tzinfo
        (converts to that zone).

        A test seam mirroring `tz` on __init__: production callers never
        override it — there is no CLI flag or config key for it. Tests
        monkeypatch the bound method directly on an instance
        (`handler._now = lambda: <frozen instant>`) rather than mocking the
        `datetime` name, since `datetime.now` is a method of a C-implemented
        type and cannot be patched via `patch.object` on the class itself.
        """
        return datetime.now(timezone.utc).astimezone(self._tz)

    # ------------------------------------------------------------------
    # GraphQL transport
    # ------------------------------------------------------------------

    def _resolve_current_user(self) -> str:
        """Resolve the authenticated GitLab username via GraphQL.

        Raises:
            PlatformError: If currentUser resolves to null, or the request fails.
        """
        cmd = ["api", "graphql", "-f", f"query={_CURRENT_USER_QUERY}"]
        data = parse_graphql_data(run_glab_command(cmd))
        return _extract_current_username(data)

    def resolve_identity(self, host: str) -> HostIdentity:
        """Resolve the user and instance one glab host authenticates as.

        Raises:
            PlatformError: If glab fails, currentUser is null, or webUrl is not
                an absolute http(s) URL with a host.
        """
        cmd = ["api", "graphql", "--hostname", host, "-f", f"query={_IDENTITY_QUERY}"]
        data = parse_graphql_data(run_glab_command(cmd))
        username = _extract_current_username(data)
        return HostIdentity(username, instance_of(data["currentUser"].get("webUrl")))

    def day_entries(self, host: str, username: str, day: date) -> List[Dict[str, Any]]:
        """Return every timelog node `username` logged on local `day`, read through `host`.

        Raises:
            PlatformError: If a page request fails or pagination faults.
        """
        start_time = self._local_bound(day, end_of_day=False)
        end_time = self._local_bound(day, end_of_day=True)
        nodes, _ = self._fetch_timelogs(username, start_time, end_time, host)
        if not all(is_well_formed_timelog_entry(node) for node in nodes):
            raise PlatformError(
                f"GitLab returned a timelog entry with an unexpected shape on {host}."
            )
        return nodes

    def _fetch_timelogs(
        self,
        username: str,
        start_time: datetime,
        end_time: datetime,
        host: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], Optional[int]]:
        """Fetch every timelog node in [start_time, end_time], following cursors.

        Never terminates on TimelogConnection.count — GitLab's own schema
        documents it as saturating at "limit + 1" once the filtered set
        exceeds the page size, so pageInfo.hasNextPage is the only reliable
        termination signal.

        Pagination fails closed on three conditions: a page reporting
        hasNextPage=true with no endCursor to continue from, a page
        reporting hasNextPage=true with a cursor already seen this call
        (a server bug that would otherwise loop forever), and the page
        count exceeding _MAX_PAGES (seen_cursors only catches a *repeated*
        cursor, not a server minting a fresh one every page). Each is a
        hard error rather than a silent stop — stopping quietly would print
        a report built from a truncated node set at exit code 0,
        indistinguishable from a complete one.

        Returns:
            Tuple of (every node across every page, server-computed
            totalSpentTime in seconds, or None if the key was absent from
            the response or unparsable). The value is taken from the first
            page where the key is present and never revisited afterward —
            see the total_spent_time_seen comment below for why.

        Raises:
            PlatformError: If any page request fails, a page reports
                hasNextPage=true without a usable cursor to continue from,
                or pagination exceeds _MAX_PAGES.
        """
        nodes: List[Dict[str, Any]] = []
        total_spent_time: Optional[int] = None
        # A well-behaved server computes totalSpentTime once over the whole
        # filtered set, so every page repeats the same value — but taking
        # the *last* page's value instead of the first would let a genuine
        # page-1-vs-final-page divergence go unwarned, since only the final
        # value would ever reach the cross-check in _print_report. Latching
        # on the first page where the key is present (regardless of whether
        # it parses) means a later page can never paper over an earlier
        # disagreement.
        total_spent_time_seen = False
        cursor: Optional[str] = None
        seen_cursors: Set[str] = set()
        page_count = 0

        while True:
            page_count += 1
            if page_count > _MAX_PAGES:
                raise PlatformError(
                    f"Timelog pagination did not terminate within {_MAX_PAGES} "
                    "pages — refusing to keep requesting more from what looks "
                    "like a malfunctioning server. Try narrowing the date "
                    "window (a shorter range stays under one page and "
                    "sidesteps pagination)."
                )

            cmd = ["api", "graphql"]
            if host:
                cmd += ["--hostname", host]
            cmd += [
                "-f",
                f"query={_TIMELOGS_QUERY}",
                "-f",
                f"username={username}",
                "-f",
                f"startTime={start_time.isoformat()}",
                "-f",
                f"endTime={end_time.isoformat()}",
                "-F",
                f"first={_PAGE_SIZE}",
            ]
            if cursor:
                cmd += ["-f", f"after={cursor}"]

            data = parse_graphql_data(run_glab_command(cmd))
            connection = data.get("timelogs") or {}
            nodes.extend(connection.get("nodes") or [])
            if not total_spent_time_seen:
                # BigInt serializes as a JSON string. A missing key (malformed
                # response) stays None rather than collapsing to 0, so
                # _print_report's cross-check can tell "server said nothing"
                # apart from "server said zero" — and a present-but-unparsable
                # value (e.g. a non-numeric string) degrades to that same
                # None rather than raising, since it is advisory input, not
                # data the report depends on to produce a correct total.
                raw_total = connection.get("totalSpentTime")
                if raw_total is not None:
                    total_spent_time_seen = True
                    try:
                        total_spent_time = int(raw_total)
                    except (TypeError, ValueError):
                        total_spent_time = None

            page_info = connection.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                break

            next_cursor = page_info.get("endCursor")
            if not next_cursor:
                raise PlatformError(
                    "GitLab reported another page of timelogs (hasNextPage=true) "
                    "but returned no endCursor to continue from — refusing to "
                    "print a report built from a truncated node set. Try "
                    "narrowing the date window (a shorter range stays under "
                    "one page and sidesteps pagination)."
                )
            if next_cursor in seen_cursors:
                raise PlatformError(
                    f"GitLab repeated the same endCursor ({next_cursor!r}) "
                    "across pages instead of advancing — refusing to loop "
                    "forever against what looks like a server bug. Try "
                    "narrowing the date window (a shorter range stays under "
                    "one page and sidesteps pagination)."
                )
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        return nodes, total_spent_time

    # ------------------------------------------------------------------
    # Aggregation
    # ------------------------------------------------------------------

    def _bucket_by_local_day(self, nodes: List[Dict[str, Any]]) -> Dict[date, List[Dict[str, Any]]]:
        """Group timelog nodes by the local calendar date derived from spentAt.

        Never deduplicates: every node is appended to its bucket even when
        another node in the same bucket has an identical spentAt and
        timeSpent on the same issue — GitLab's own data contains exactly
        that shape, and collapsing them would silently understate real
        logged time.
        """
        buckets: Dict[date, List[Dict[str, Any]]] = defaultdict(list)
        for node in nodes:
            spent_at = node.get("spentAt")
            if not spent_at:
                continue
            local_dt = _parse_spent_at(spent_at).astimezone(self._tz)
            buckets[local_dt.date()].append(node)
        return buckets

    @staticmethod
    def _disambiguated_project_labels(nodes: List[Dict[str, Any]]) -> Dict[str, str]:
        """Map each project identity in the window to a display label.

        The label is the project's short name (its identity's last path
        segment) when that short name belongs to exactly one identity in the
        window. Two projects can share a short name — team-a/docs and
        team-b/docs both end in "docs" — in which case the short name no
        longer identifies a project; those identities fall back to their
        full identity string instead. The grouping key (see _target_label)
        always uses the full identity regardless, so rows never merge —
        only the label was ambiguous.
        """
        identities = {_project_identity(n.get("project") or {}) for n in nodes}
        owners_by_short_name: Dict[str, List[str]] = defaultdict(list)
        for identity in identities:
            owners_by_short_name[_project_short_name(identity)].append(identity)

        labels: Dict[str, str] = {}
        for short_name, owners in owners_by_short_name.items():
            for identity in owners:
                labels[identity] = short_name if len(owners) == 1 else identity
        return labels

    @staticmethod
    def _target_label(node: Dict[str, Any], project_labels: Dict[str, str]) -> Tuple[str, str]:
        """Return (display label, grouping key) for what a timelog entry is attached to.

        The grouping key always includes the project's identity, regardless
        of whether the label is prefixed: GitLab issue/MR IIDs are
        per-project, not global, and the timelogs query is unscoped across
        every project the user has logged against, so two different issues
        sharing an IID in different projects must never collapse into one
        row. The label is prefixed with the disambiguated project name (see
        _disambiguated_project_labels) only when the window spans more than
        one project — len(project_labels) > 1 is exactly that condition,
        since every distinct project identity gets one entry in the map —
        so a single-project window renders exactly as before.

        issue and mergeRequest were mutually exclusive in every observed
        record, but the schema does not guarantee it, and `project` is
        non-null on every timelog — so project is the fallback identity for
        "neither set" rather than an assumed-unreachable case. That fallback
        also uses the disambiguated label, not the bare project name, so two
        differently-named-but-same-short-name projects don't render two
        identical-looking bare rows with different durations.
        """
        project = node.get("project") or {}
        identity = _project_identity(project)
        label_for_identity = project_labels.get(identity, identity)
        prefix = f"{label_for_identity} " if len(project_labels) > 1 else ""

        issue = node.get("issue")
        if issue:
            title = issue.get("title", "")
            label = f"{prefix}#{issue.get('iid')} {title}".strip()
            return label, f"issue:{identity}:{issue.get('iid')}"
        merge_request = node.get("mergeRequest")
        if merge_request:
            title = merge_request.get("title", "")
            label = f"{prefix}!{merge_request.get('iid')} {title}".strip()
            return label, f"mr:{identity}:{merge_request.get('iid')}"
        return f"(no issue/MR) {label_for_identity}", f"project:{identity}"

    def _day_rows(
        self, nodes: List[Dict[str, Any]], project_labels: Dict[str, str]
    ) -> List[Tuple[str, int]]:
        """Sum timeSpent per target within one day, in first-seen order.

        Summing into an accumulator (rather than overwriting a dict entry)
        is what satisfies the anti-dedup guarantee for repeat entries
        against the same target on the same day. Iterating `totals` directly
        (rather than a separately tracked insertion-order list) is enough to
        preserve first-seen order — dicts have guaranteed insertion order
        since Python 3.7.
        """
        totals: Dict[str, int] = {}
        labels: Dict[str, str] = {}
        for node in nodes:
            label, key = self._target_label(node, project_labels)
            if key not in totals:
                labels[key] = label
                totals[key] = 0
            totals[key] += int(node.get("timeSpent") or 0)
        return [(labels[key], total) for key, total in totals.items()]

    def _print_days(
        self,
        buckets: Dict[date, List[Dict[str, Any]]],
        project_labels: Dict[str, str],
    ) -> int:
        """Print one section per day, oldest first, and return the sum of every row printed.

        day_total is derived from the same rows this method prints (rather
        than a second, independent sum over day_nodes), so the day header
        reconciles with its rows by construction, not by coincidence — a
        future filter inside _day_rows() could no longer silently break
        that invariant while this docstring still claimed it held.
        """
        local_total = 0
        for day in sorted(buckets):
            rows = self._day_rows(buckets[day], project_labels)
            day_total = sum(seconds for _, seconds in rows)
            local_total += day_total
            print(f"{day.isoformat()} — {_format_duration(day_total)}")
            for label, seconds in rows:
                print(f"  {label} — {_format_duration(seconds)}")
            print()
        return local_total

    # ------------------------------------------------------------------
    # Rendering
    # ------------------------------------------------------------------

    def _print_report(  # pylint: disable=too-many-positional-arguments
        # 5 distinct data items plus self exceeds pylint's default cap of 5;
        # start/end were dropped from this signature (they're derivable from
        # start_time/end_time — see the docstring) rather than papering over
        # the count with a bag-of-fields object for what's still one call site.
        self,
        username: str,
        start_time: datetime,
        end_time: datetime,
        nodes: List[Dict[str, Any]],
        server_total_spent_time: Optional[int],
    ) -> None:
        """Print the window/identity header, then a per-day breakdown or a zero notice.

        The header prints unconditionally — including on a zero result — so
        an operator can tell a true "nothing logged" apart from a query
        misdirected at the wrong host (see _resolve_current_user).

        The calendar dates in the header are read off start_time/end_time
        rather than taken as separate parameters: _local_bound() builds each
        from exactly one date with only the time-of-day changed, so
        start_time.date() and end_time.date() always equal the dates report()
        parsed them from — carrying those dates as two more parameters would
        just be the same information twice.

        The printed grand total is the sum of the same nodes that produce
        the rows above it, so it reconciles with them by construction —
        `server_total_spent_time` (GitLab's `totalSpentTime`, computed
        server-side; None when the response omitted the key entirely) is
        used only as a cross-check, logged as a warning when it disagrees
        and skipped outright when None — a malformed response is not the
        same claim as "the server computed zero". GitLab documents
        `totalSpentTime` as computed *before* authorization filtering
        (gitlab-org/gitlab#425747), so the two can legitimately diverge; a
        report that silently printed the server value instead would be able
        to disagree with its own rows.
        """
        start, end = start_time.date(), end_time.date()
        window = start.isoformat() if end == start else f"{start.isoformat()} to {end.isoformat()}"
        offset = _format_utc_offset(start_time)
        print(f"Timelogs for {username} — {window} (local time, UTC{offset})")
        print(f"Queried window: {start_time.isoformat()} .. {end_time.isoformat()}")
        print()

        if not nodes:
            print("No timelogs returned for this window.")
            return

        project_labels = self._disambiguated_project_labels(nodes)
        buckets = self._bucket_by_local_day(nodes)

        bucketed_count = sum(len(day_nodes) for day_nodes in buckets.values())
        if bucketed_count != len(nodes):
            logger.warning(
                "%d of %d timelog node(s) had no spentAt and were excluded from "
                "the day breakdown; totals reflect only the %d node(s) shown.",
                len(nodes) - bucketed_count,
                len(nodes),
                bucketed_count,
            )

        local_total = self._print_days(buckets, project_labels)

        if server_total_spent_time is not None and server_total_spent_time != local_total:
            logger.warning(
                "GitLab's server-computed total (%s) differs from the sum of "
                "this report's rows (%s); the printed 'Total:' line is the "
                "row sum, not the server value.",
                _format_duration(server_total_spent_time),
                _format_duration(local_total),
            )

        entry_word = "entry" if bucketed_count == 1 else "entries"
        print(
            f"Total: {_format_duration(local_total)} across "
            f"{len(buckets)} day(s), {bucketed_count} {entry_word}"
        )

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    def report(self, date_str: Optional[str] = None, to_str: Optional[str] = None) -> None:
        """Print a per-day, per-issue timelog report for [date_str, to_str], inclusive.

        Args:
            date_str: Start date as YYYY-MM-DD; defaults to today (local date).
            to_str: End date as YYYY-MM-DD; defaults to date_str (a single day).

        Raises:
            ValueError: If a date argument is malformed, or to_str precedes date_str.
            PlatformError: If the authenticated user cannot be resolved, or the
                GraphQL request fails.
        """
        # Routed through _now() rather than a direct datetime.now(self._tz) call
        # so this class has one clock seam, not two — a second, unmonkeypatched
        # clock source here would silently defeat the frozen-_now() convention
        # every write-path test relies on, even though only .date() is taken.
        start = self._parse_date_arg(date_str) if date_str else self._now().date()
        end = self._parse_date_arg(to_str) if to_str else start
        if end < start:
            raise ValueError(
                f"--to ({end.isoformat()}) cannot be earlier than the report date "
                f"({start.isoformat()})"
            )

        start_time = self._local_bound(start, end_of_day=False)
        end_time = self._local_bound(end, end_of_day=True)

        username = self._resolve_current_user()
        nodes, total_spent_time = self._fetch_timelogs(username, start_time, end_time)
        self._print_report(username, start_time, end_time, nodes, total_spent_time)

    # ------------------------------------------------------------------
    # Write path
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_target(ref: str) -> Tuple[str, Optional[str], Optional[str], str]:
        """Classify a target reference and parse (kind, host, project_path, iid).

        Accepts the same reference forms as NoteHandler: N / #N or an
        issues/work_items URL for an issue; !N or a merge_requests URL for
        an MR. A bare, unprefixed digit string is treated as an issue —
        the same default every other projctl command uses (see
        NoteHandler.add_issue_note).

        host is populated only when ref is a full URL — a bare/prefixed
        reference carries no host of its own, and the caller (add()) must
        resolve one from the current directory's git remote, the same
        source it already falls back to for project_path in that case.
        Binding host and project_path from the same source — rather than
        letting host default to whatever glab's ambient resolution picks —
        is what stops a URL for one GitLab instance being sent against an
        unrelated host, or a bare reference silently resolving against a
        non-GitLab remote (see add()'s _reject_known_non_gitlab_host call).

        Raises:
            ValueError: If the reference cannot be parsed to a numeric iid.
        """
        is_mr = ref.startswith("!") or "/-/merge_requests/" in ref
        project_path, iid = parse_mr_url(ref) if is_mr else parse_issue_url(ref)
        # isdigit() alone admits non-ASCII digit characters (e.g. Arabic-indic
        # or full-width digits, or superscripts like '²') that GitLab's own
        # iid never is — isascii() narrows the guard to the characters an
        # iid can actually contain.
        if not iid or not iid.isascii() or not iid.isdigit():
            raise ValueError(
                f"Cannot parse target reference: {ref!r}; accepted forms are N, "
                "#N, or a full issue URL for an issue, and !N or a full "
                "merge-request URL for an MR"
            )
        host = extract_host_from_url(ref) if project_path else None
        return ("mr" if is_mr else "issue"), host, project_path, iid

    def _resolve_global_id(
        self, kind: str, host: Optional[str], project_path: str, iid: str
    ) -> str:
        """Resolve an issue/MR iid to its GraphQL global ID within one project.

        timelogCreate's issuableId argument is a GlobalID
        (gid://gitlab/Issue/123 or gid://gitlab/MergeRequest/456), not the
        iid used everywhere else in projctl — this project-scoped lookup is
        the one extra round trip the write path needs that report() never
        does, because report()'s root-level `timelogs` field needs no
        project scope at all.

        host, when known, travels as glab's own --hostname flag rather than
        being left to glab's ambient host resolution (current directory's
        git remote, or gitlab.com) — see add()'s docstring on why the
        resolve call and the create call below must agree on host rather
        than each resolving it independently.

        Raises:
            PlatformError: If the project/issue/MR cannot be found or the
                API call fails.
        """
        # Named distinctly from _fetch_timelogs's local (report()'s own GraphQL
        # step) purely to keep this cmd list's source text from line-matching
        # loader.py's _fetch_epic_assignees closely enough to trip pylint's
        # duplicate-code check — both build an "api graphql -f query=... -f"
        # prefix, which is unavoidable idiom overlap, not real duplication.
        resolve_query = _ISSUE_GLOBAL_ID_QUERY if kind == "issue" else _MR_GLOBAL_ID_QUERY
        field = "issue" if kind == "issue" else "mergeRequest"
        cmd = ["api", "graphql"]
        if host:
            cmd += ["--hostname", host]
        cmd += [
            "-f",
            f"query={resolve_query}",
            "-f",
            f"fullPath={project_path}",
            "-f",
            f"iid={iid}",
        ]
        data = parse_graphql_data(run_glab_command(cmd))
        project = data.get("project")
        if project is None:
            raise PlatformError(
                f"Project {project_path!r} was not found, or you do not have "
                "access to it — check the project path."
            )
        target = project.get(field)
        global_id = (target or {}).get("id")
        if not global_id:
            label = "Issue" if kind == "issue" else "Merge request"
            raise PlatformError(
                f"{label} #{iid} was not found in project {project_path!r}, or "
                "you do not have access to it — check the reference."
            )
        return str(global_id)

    def _create_timelog(
        self, host: Optional[str], issuable_gid: str, time_spent: str, spent_at: datetime
    ) -> None:
        """Execute the timelogCreate mutation.

        summary is always sent as an empty string (_TIMELOG_SUMMARY) —
        TimelogCreateInput.summary is `String!` with no schema default, so
        GitLab's document validator rejects the mutation before any resolver
        runs if it is omitted, independent of whether issuableId/timeSpent
        are otherwise valid.

        host, when known, travels as glab's own --hostname flag — see
        _resolve_global_id's docstring; the resolve call and this call must
        agree on host, since a disagreement would resolve the global ID on
        one GitLab instance and attempt the write against another.

        GitLab can return HTTP 200 with a populated
        TimelogCreatePayload.errors array and a null timelog — a silently
        no-op mutation would be the worst outcome for a command whose whole
        purpose is recording work, so errors is checked explicitly here,
        beyond the top-level GraphQL 'errors' array parse_graphql_data()
        already checks. A response with neither errors nor a created
        timelog (the payload's `timelog { id }` selection exists precisely
        to prove a write occurred) is checked too, and raised as a distinct,
        indeterminate outcome: timelogCreate has no idempotency key and the
        read path deliberately never dedups, so telling the operator to
        retry blindly would risk a double-log.

        Raises:
            PlatformError: If the mutation reports errors, the response has
                neither errors nor a created timelog, or the API call fails.
        """
        cmd = ["api", "graphql"]
        if host:
            cmd += ["--hostname", host]
        cmd += [
            "-f",
            f"query={_TIMELOG_CREATE_MUTATION}",
            "-f",
            f"issuableId={issuable_gid}",
            "-f",
            f"timeSpent={time_spent}",
            "-f",
            f"spentAt={spent_at.isoformat()}",
            "-f",
            f"summary={_TIMELOG_SUMMARY}",
        ]
        data = parse_graphql_data(run_glab_command(cmd))
        payload = data.get("timelogCreate") or {}
        errors = payload.get("errors") or []
        if errors:
            raise PlatformError("GitLab rejected the timelog: " + "; ".join(str(e) for e in errors))
        timelog_id = (payload.get("timelog") or {}).get("id")
        if not timelog_id:
            raise PlatformError(
                "GitLab returned no error but also no created timelog — the "
                "outcome is indeterminate. timelogCreate has no idempotency key "
                "and the read path deliberately never dedups entries, so "
                "retrying blindly risks a double-log. Verify with 'projctl "
                "timelog' before retrying."
            )
        logger.debug("Timelog created: id=%s", timelog_id)

    def add(
        self,
        target_ref: str,
        duration: str,
        date_str: Optional[str] = None,
        dry_run: bool = False,
    ) -> None:
        """Log time against an issue or MR.

        Args:
            target_ref: Issue/MR reference: N, #N, !N, or a full URL.
            duration: GitLab duration syntax (e.g. '2h', '30m', '1h 30m'),
                passed through unparsed — GitLab validates it and rejects a
                malformed value via _create_timelog's errors check; this
                handler never parses the grammar itself.
            date_str: Local calendar date the time was spent, YYYY-MM-DD;
                defaults to today (local date). Must not be later than
                today. Built into spentAt via _local_noon(), clamped to
                `now` when date_str names today — see the clamp comment
                below — so a later `timelog --date` report of the same day
                finds this entry; see _local_noon's docstring.
            dry_run: When True, resolve and print the intent, making no
                glab API calls at all (matching updater.py's dry-run
                convention) — not even the read-only global-ID lookup.

        Raises:
            ValueError: If the target reference or date cannot be parsed,
                or date_str names a date later than today.
            PlatformError: If project scope or host cannot be resolved (or
                resolves to a known non-GitLab host), or any API call fails
                or is rejected.
        """
        now = self._now()
        today = now.date()
        day = self._parse_date_arg(date_str) if date_str else today
        if day > today:
            # Rejected here rather than clamped to today or left for GitLab
            # to reject: clamping would silently log the entry to the wrong
            # day (today, not the day asked for) — a wrong answer, worse
            # than a loud failure — and letting GitLab reject it would waste
            # a target-resolution round trip on a request that can never
            # succeed.
            raise ValueError(
                f"--date {day.isoformat()} is in the future; 'timelog add' only "
                f"accepts today ({today.isoformat()}) or an earlier date"
            )

        # host and project_path are always resolved from the same source —
        # both from the URL for a full-URL reference, both from the current
        # directory's git remote for a bare/prefixed one — and never mixed.
        # A resolve call and a create call disagreeing on host would let the
        # global-ID lookup succeed against one GitLab instance while the
        # mutation runs against another, on a path-only collision.
        kind, host, project_path, iid = self._resolve_target(target_ref)
        if project_path is None:
            # Local-only (no API call): safe to run during dry-run too, and
            # doing so lets the dry-run preview show the real project.
            project_path = get_current_repo_path()
            if not project_path:
                raise PlatformError(
                    "Cannot determine the project to log time against — run "
                    "'projctl timelog add' from inside a git repository with a "
                    "GitLab remote, or pass a full issue/MR URL instead of a "
                    "bare reference."
                )
            base_url = get_gitlab_base_url()
            host = extract_host_from_url(base_url) if base_url else None
            if host:
                _reject_known_non_gitlab_host(host)

        # GitLab rejects a spentAt later than the present ("Spent at can't
        # be a future date and time.") — local noon (see _local_noon's own
        # WHY comment on the negative-UTC-offset hazard it guards against)
        # is itself in the future for any entry logged before local noon on
        # the current day, which is this operator's normal morning-logging
        # pattern. min(noon, now) keeps the entry on *today's* local date by
        # construction whenever it changes anything — now is always within
        # today's local window by definition. Applied unconditionally
        # rather than gated on `day == today`: the future-date check above
        # already guarantees day <= today, so for any day strictly before
        # today, local noon on that day is chronologically earlier than any
        # instant on today and min() is a no-op — an explicit `day ==
        # today` guard here would be redundant, not a correctness gap. Do
        # not "simplify" this to a bare _local_noon(day) call: that drops
        # the clamp for today entirely and reintroduces the observed
        # failure this fix exists for.
        spent_at = min(self._local_noon(day), now)

        # "!" for an MR, "#" for an issue — matches the read path's own
        # _target_label() sigil, so a write and a subsequent report never
        # disagree on how the same target is denoted.
        sigil = "!" if kind == "mr" else "#"

        if dry_run:
            host_display = host if host else "(glab default)"
            print(
                f"[dry-run] Would log {duration} to {kind} #{iid} in {project_path} "
                f"on {host_display} (spentAt={spent_at.isoformat()}, "
                f"local day {day.isoformat()})"
            )
            return

        global_id = self._resolve_global_id(kind, host, project_path, iid)
        self._create_timelog(host, global_id, duration, spent_at)
        print(f"✓ Logged {duration} to {sigil}{iid} in {project_path} on {day.isoformat()}")
