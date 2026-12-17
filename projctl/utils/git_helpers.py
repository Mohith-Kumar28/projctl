"""Git repository utilities."""

import logging
import subprocess
from pathlib import Path
import urllib.parse
from typing import Optional, Tuple

from ..exceptions import PlatformError

logger = logging.getLogger(__name__)


def extract_path_from_url(url: str) -> str:
    """Extract the repository/group path from a GitLab URL.

    Strips the scheme and host, returning the path component.

    Args:
        url: A GitLab URL such as ``https://gitlab.com/group/project``.

    Returns:
        The path portion, e.g. ``group/project``.
    """
    if "//" in url:
        return "/".join(url.split("//")[1].split("/")[1:])
    return url


def extract_host_from_url(url: str) -> str:
    """Extract the host component from a GitLab URL.

    Symmetric counterpart to extract_path_from_url(): that function strips
    scheme+host and keeps the path; this one keeps only the host. Needed
    wherever a URL-derived project path is used to build an API request —
    the host the URL names must travel alongside the path (e.g. as glab's
    --hostname), not be silently discarded in favor of whatever host glab
    would otherwise pick as its ambient default.

    Args:
        url: A GitLab URL such as ``https://gitlab.example.com/group/project``.

    Returns:
        The host portion, e.g. ``gitlab.example.com``, or an empty string if
        the URL has no ``//`` scheme separator to locate the host after.
    """
    if "//" in url:
        return url.split("//")[1].split("/")[0]
    return ""


def encoded_issue_target(issue_ref: str) -> Tuple[Optional[str], str]:
    """Parse an issue reference into (URL-encoded project path, iid).

    Wraps parse_issue_url with the two steps every caller of a per-issue API
    endpoint repeats: reject a reference that yields no numeric iid, and
    percent-encode the project path so it can sit in a path segment. The path
    is None for a local ref (#N or plain N), which glab resolves itself via
    `:fullpath`.

    Args:
        issue_ref: Issue reference (#N, N, or a full URL).

    Returns:
        Tuple of (encoded project path or None, numeric iid string).

    Raises:
        ValueError: If the reference cannot be parsed to a numeric iid.
    """
    project_path, iid = parse_issue_url(issue_ref)
    if not iid or not iid.isdigit():
        raise ValueError(f"Cannot parse issue reference: {issue_ref!r}")
    encoded = urllib.parse.quote(project_path, safe="") if project_path else None
    return encoded, iid


def parse_issue_url(issue_ref: str) -> Tuple[Optional[str], Optional[str]]:
    """Parse a GitLab issue URL or reference to extract project path and iid.

    Supports three formats:
    - Full URL:  https://gitlab.../group/project/-/issues/123
    - Prefixed:  #123
    - Plain:     123

    Args:
        issue_ref: Issue reference string.

    Returns:
        Tuple of (project_path, iid). project_path is None when not in a URL.
        Both values are None when the reference format is not recognised.
    """
    if "/-/issues/" in issue_ref:
        parts = issue_ref.split("/-/issues/")
        if len(parts) == 2:
            project_url = parts[0]
            iid = parts[1].split("/")[0].split("?")[0].split("#")[0]

            # Extract project path from URL
            # Format: https://gitlab.example.com/group/subgroup/project
            project_path = extract_path_from_url(project_url)

            return (project_path, iid)

    # GitLab work_items URL format: https://gitlab.../group/project/-/work_items/123
    if "/-/work_items/" in issue_ref:
        parts = issue_ref.split("/-/work_items/")
        if len(parts) == 2:
            project_url = parts[0]
            iid = parts[1].split("/")[0].split("?")[0].split("#")[0]
            project_path = extract_path_from_url(project_url)
            return (project_path, iid)

    if issue_ref.startswith("#"):
        return (None, issue_ref[1:])

    if issue_ref.isdigit():
        return (None, issue_ref)

    return (None, None)


def parse_epic_url(epic_ref: str) -> Tuple[Optional[str], Optional[str]]:
    """Parse a GitLab epic URL or reference to extract group path and iid.

    Supports three formats:
    - Full URL:  https://gitlab.../groups/mygroup/-/epics/21
    - Prefixed:  &21
    - Plain:     21

    Args:
        epic_ref: Epic reference string.

    Returns:
        Tuple of (group_path, iid). group_path is None when not in a URL.
        Both values are None when the reference format is not recognised.
    """
    if "/-/epics/" in epic_ref:
        parts = epic_ref.split("/-/epics/")
        if len(parts) == 2:
            group_url = parts[0]
            iid = parts[1].split("/")[0].split("?")[0].split("#")[0]
            if "/groups/" in group_url:
                group_path = group_url.split("/groups/")[-1]
            else:
                group_path = extract_path_from_url(group_url)
            return (group_path, iid)

    if epic_ref.startswith("&"):
        return (None, epic_ref[1:])

    if epic_ref.isdigit():
        return (None, epic_ref)

    return (None, None)


def parse_mr_url(mr_ref: str) -> Tuple[Optional[str], Optional[str]]:
    """Parse a GitLab MR URL or reference to extract project path and iid.

    Supports three formats:
    - Full URL:  https://gitlab.../group/project/-/merge_requests/123
    - Prefixed:  !123
    - Plain:     123

    Scope: this is the canonical parser for timelog.py's write path
    (TimelogHandler._resolve_target()) only. note.py, updater.py, and
    loader.py each parse MR references with their own inline logic and
    diverge from this one and each other on a URL fragment such as
    "#note_456" appended after the iid — e.g. note.py's _normalize_mr_ref()
    URL-encodes the project path where this function does not, and
    loader.py's two inline sites do not strip the fragment at all. Converging
    all four onto this helper would touch three already-hardened,
    unrelated modules outside the timelog write path's review scope;
    TestParseMrUrl below is scoped to this function alone and does not
    imply the other three sites share its behavior.

    Args:
        mr_ref: MR reference string.

    Returns:
        Tuple of (project_path, iid). project_path is None when not in a URL.
        Both values are None when the reference format is not recognised.
    """
    if "/-/merge_requests/" in mr_ref:
        parts = mr_ref.split("/-/merge_requests/")
        if len(parts) == 2:
            project_url = parts[0]
            iid = parts[1].split("/")[0].split("?")[0].split("#")[0]
            project_path = extract_path_from_url(project_url)
            return (project_path, iid)

    if mr_ref.startswith("!"):
        return (None, mr_ref[1:])

    if mr_ref.isdigit():
        return (None, mr_ref)

    return (None, None)


def base_url_from_remote(remote: str) -> str:
    """Derive ``scheme://host`` from a remote URL string, or '' when it has no recognised form.

    Pure counterpart of get_gitlab_base_url(), so a caller holding the URL
    already gets the same answer without a second git call. Does not strip
    userinfo; callers handling untrusted origins must gate credentialed forms first.
    """
    try:
        if remote.lower().startswith("http"):
            # https://gitlab.example.com/group/project.git
            parts = remote.split("/")
            return f"{parts[0]}//{parts[2]}"
        if "@" in remote:
            # git@gitlab.example.com:group/project.git
            host = remote.split("@")[1].split(":")[0]
            return f"https://{host}"
    except IndexError:
        pass
    return ""


def repo_path_from_remote(remote_url: str) -> Optional[str]:
    """Derive the ``group/project`` path from a remote URL string, or None.

    Pure counterpart of get_current_repo_path(): the same two forms
    (``user@host:path`` and ``scheme://host/path``) and the same ``.git`` strip.
    """
    # Examples:
    #   https://gitlab.com/group/project.git
    #   git@gitlab.com:group/project.git
    try:
        if "@" in remote_url:
            path = remote_url.split(":", 1)[1]
        else:
            path = remote_url.split("/", 3)[-1]
    except IndexError:
        return None
    path = path.rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    return path


def get_gitlab_base_url() -> str:
    """Derive the GitLab base URL from the git remote origin.

    Returns:
        Base URL such as ``https://gitlab.example.com``, or empty string
        if it cannot be determined.
    """
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=True,
            cwd=Path.cwd(),
        )
    except subprocess.CalledProcessError:
        return ""
    return base_url_from_remote(result.stdout.strip())


def get_repo_root(
    cwd: Optional[Path] = None,
    *,
    context: str = "this command",
    require_main_checkout: bool = False,
) -> Path:
    """Resolve the enclosing git repository's root directory.

    From a linked worktree this resolves to the *main checkout's* root
    rather than the worktree's own: a worktree and its
    main checkout share one `--git-common-dir`, and the main root is that
    directory's parent — but only where the common dir is itself a `.git`
    directory. A bare repository reports `--git-dir` and `--git-common-dir`
    equal, so it never reaches that check; a `--separate-git-dir` checkout's
    common dir is not named `.git`, so it fails it, and `require_main_checkout`
    decides what happens then.

    Args:
        cwd: Directory to resolve from; None uses the process's own.
        context: Names the caller in every error message, e.g. "Planning sync"
            or "'projctl search docs'".
        require_main_checkout: When the two values differ but no main
            checkout is derivable, raise instead of falling back to this
            work tree's own `--show-toplevel`. Set by callers that persist
            the resolved root (e.g. a Google Drive target folder), since a
            silently wrong value there outlives the command that produced it;
            callers that only read stay with the fallback.

    Returns:
        Path to the repository root: the main checkout's root from a linked
        worktree whose common dir is derivable, or `--show-toplevel`
        everywhere else (a main checkout, a bare repository, or — unless
        require_main_checkout — a worktree with no derivable main checkout).

    Raises:
        PlatformError: git is not installed, `cwd` is not inside a work
            tree, git returned fewer values than requested, `--show-toplevel`
            came back empty, or (require_main_checkout) the common dir is not
            a `.git` directory so no main checkout can be derived from it.
    """
    try:
        result = subprocess.run(
            [
                "git",
                "rev-parse",
                "--path-format=absolute",
                "--git-dir",
                "--git-common-dir",
                "--show-toplevel",
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd=cwd,
        )
    except FileNotFoundError as err:
        raise PlatformError(f"git executable not found on PATH — {context} requires git.") from err
    if result.returncode != 0:
        raise PlatformError(f"Not in a git repository. {context} requires git.")

    # splitlines() rather than strip().split("\n") — a genuinely empty
    # --show-toplevel line (the "no path" case below) must still count as
    # one returned value, not vanish along with a stripped trailing newline.
    values = result.stdout.splitlines()
    if len(values) < 3:
        raise PlatformError(
            f"'git rev-parse' returned {len(values)} value(s), expected 3 "
            "(--git-dir, --git-common-dir, --show-toplevel)."
        )
    git_dir, git_common_dir, toplevel = values[0], values[1], values[2]
    if not toplevel:
        raise PlatformError("'git rev-parse --show-toplevel' returned no path")

    if git_dir == git_common_dir:
        # Main checkout, or a bare repository — both report the two equal.
        return Path(toplevel)

    common_dir_path = Path(git_common_dir)
    if common_dir_path.name == ".git":
        return common_dir_path.parent

    if require_main_checkout:
        raise PlatformError(
            f"{context}: cannot derive a main checkout from git-common-dir " f"{git_common_dir!r}."
        )
    logger.debug(
        "get_repo_root: git-common-dir %s is not a .git directory — "
        "falling back to --show-toplevel %s",
        git_common_dir,
        toplevel,
    )
    return Path(toplevel)


def get_current_branch() -> str:
    """Get the checked-out branch name.

    Returns:
        Branch name, or the literal "HEAD" when the checkout is detached.
        Callers that cannot act on a detached HEAD must reject that value
        themselves; this helper reports what git reports.

    Raises:
        PlatformError: If git fails or is not installed.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as err:
        detail = getattr(err, "stderr", None) or err
        raise PlatformError(f"Failed to get current branch: {detail}") from err
    return result.stdout.strip()


def get_current_repo_path() -> Optional[str]:
    """Get current repository full path from git remote.

    Returns:
        Repository path (e.g., 'group/project') or None if not in a repo.
    """
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=True,
            cwd=Path.cwd(),
        )
    except subprocess.CalledProcessError:
        return None
    return repo_path_from_remote(result.stdout.strip())
