# pylint: disable=too-many-lines
# The module is intentionally large — it is the single CLI wiring point for
# all subcommands. Splitting it would reduce locality without a clear benefit.
"""Command-line interface for CI Platform Manager."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any, Tuple

try:
    import yaml
except ImportError:
    print("Error: PyYAML is required. Install with: pip install PyYAML")
    sys.exit(1)

from .config import Config, ConfigurationError, config_search_paths, find_config_file
from .exceptions import PlatformError
from .formatters import format_fix_mr_batch
from .handlers.activity import ActivityHandler
from .handlers.activity_all import DEFAULT_HOURS, ActivityAllHandler, validate_hours
from .handlers.planning_status import (
    SCOPE_ACTIVE,
    SCOPE_ALL,
    PlanningRecordError,
    PlanningStatusHandler,
)
from .handlers.artifacts_handler import ArtifactsHandler
from .handlers.comment import cmd_comment
from .handlers.ci_lint import CiLintHandler
from .handlers.ci_run import cmd_ci_run
from .handlers.docs_search import DocsSearchHandler
from .handlers.guard import GuardHandler
from .handlers.guard_install import HOOK_NAMES, GuardInstaller
from .handlers.label_history import LabelHistoryHandler
from .handlers.labels import LabelsHandler
from .handlers.note import NoteHandler
from .handlers.merge import cmd_merge
from .handlers.resolve import ResolveHandler
from .handlers.creator import EpicIssueCreator
from .handlers.github_creator import GithubIssueCreator
from .handlers.github_loader import GithubLoader
from .handlers.github_mr_handler import cmd_create_pr
from .handlers.github_search import GithubSearchHandler
from .handlers.github_updater import GithubUpdater
from .handlers.loader import TicketLoader
from .handlers.mr_handler import cmd_create_mr
from .handlers.pipeline_handler import PipelineHandler
from .handlers.search import SearchHandler
from .handlers.sync import PlanningSyncHandler
from .handlers.timelog import TimelogHandler
from .handlers.updater import TicketUpdater
from .handlers.wiki import WikiHandler
from .utils.outbound_guard import check_outbound

logger = logging.getLogger(__name__)

# Machine-readable shapes of the `load mr --comments` thread fold. Both
# serialize the one payload loader.py builds; "fix-mr-batch" adds that
# command's null decision keys so it can write its verdicts straight back.
_FORMAT_JSON = "json"
_FORMAT_FIX_MR_BATCH = "fix-mr-batch"
LOAD_OUTPUT_FORMATS: Tuple[str, ...] = (_FORMAT_JSON, _FORMAT_FIX_MR_BATCH)


def cmd_create(args) -> int:
    """Handle the 'create' subcommand.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    if not args.yaml_file.exists():
        logger.error("YAML file not found: %s", args.yaml_file)
        return 1

    try:
        # Load configuration
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)
        check_outbound({str(args.yaml_file): args.yaml_file})

        if config.platform == "github":
            github_creator = GithubIssueCreator(config=config, dry_run=args.dry_run)
            github_creator.process_yaml_file(args.yaml_file)
        else:
            creator = EpicIssueCreator(config=config, dry_run=args.dry_run)
            creator.process_yaml_file(args.yaml_file)
            creator.print_summary()
        return 0
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except (PlatformError, ValueError, yaml.YAMLError) as err:
        logger.error("Error: %s", err)
        return 1


def _dispatch_github_load(loader: GithubLoader, resource_type: str, reference: str) -> None:
    """Dispatch a GitHub load call based on resource type.

    Args:
        loader: The GithubLoader instance.
        resource_type: One of "mr", "milestone", "issue".
        reference: The resource reference string.
    """
    if resource_type == "mr":
        loader.load_pr(reference)
    elif resource_type == "milestone":
        loader.load_milestone(reference)
    else:
        loader.load_issue(reference)


def _dispatch_load(
    loader: TicketLoader,
    resource_type: str,
    reference: str,
    comments: bool = False,
    output_format: str | None = None,
) -> None:
    """Dispatch a load + print call based on resource type.

    Args:
        loader: The TicketLoader instance.
        resource_type: One of "mr", "epic", "milestone", "issue".
        reference: The resource reference string.
        comments: When True and resource_type is "mr", also fetch and print review comments.
        output_format: One of LOAD_OUTPUT_FORMATS (mr + comments only — validated
            by the caller), or None to print markdown. Both machine-readable
            formats serialize the one folded payload; only the encoding differs.

    Raises:
        PlatformError: If loading fails, including a malformed mr --json note
            payload (any other failure propagates from the loader itself).
    """
    if resource_type == "mr":
        if output_format:
            try:
                payload = loader.load_mr_comments_json(reference)
            except KeyError as err:
                # A missing key here is malformed upstream data, not a programming
                # error, and this is the only load path that can raise it.
                raise PlatformError(
                    f"malformed note payload in MR comments — missing key {err}"
                ) from err
            if output_format == _FORMAT_FIX_MR_BATCH:
                # The iid, not the reference as typed: the batch's consumer
                # compares this field to decide whether a run's approval marks
                # were given against the MR it is now acting on.
                print(format_fix_mr_batch(payload, loader.normalize_mr_ref(reference)), end="")
            else:
                print(json.dumps(payload, indent=2))
            return
        if comments:
            data = loader.load_mr_comments(reference)
        else:
            data = loader.load_mr(reference)
        loader.print_mr_info(data, with_comments=comments)
    elif resource_type == "epic":
        loader.print_epic_info(loader.load_epic_with_issues(reference))
    elif resource_type == "milestone":
        loader.print_milestone_info(loader.load_milestone_with_issues(reference))
    else:
        loader.print_ticket_info(loader.load_ticket_with_epic(reference))


def _resolve_load_output_format(args) -> Tuple[str | None, str | None, str | None]:
    """Return (output_format, flag_as_typed, error) for load's two format flags.

    --json predates --format and stays as its alias, so a script written against
    either keeps working. Naming both is refused rather than ranked: a caller who
    passes `--json --format fix-mr-batch` has stated two different intents, and
    silently honouring one of them would emit a document they did not ask for.

    The flag spelling travels with the resolved value because it cannot be
    recovered from it — `--json` and `--format json` resolve alike — and a
    refusal naming a flag the caller never typed sends them to the wrong
    documentation.
    """
    explicit = getattr(args, "format", None)
    legacy = bool(getattr(args, "json", False))
    if explicit and legacy:
        return None, None, "pass either --json or --format, not both"
    if explicit:
        return explicit, f"--format {explicit}", None
    if legacy:
        return _FORMAT_JSON, "--json", None
    return None, None, None


def _validate_load_format_args(config: Config, args, flag: str | None) -> str | None:
    """Return an error message if the requested format cannot be honoured.

    Args:
        config: Resolved configuration, read for the active platform.
        args: Parsed arguments, read for the resource type and --comments.
        flag: The format flag as the caller spelled it, or None when no
            machine-readable format was requested.

    Both machine-readable formats are scoped to 'load mr --comments' on GitLab:
    the folded thread payload loader.py builds, which both serialize, has no
    GitHub or non-comment-MR counterpart.
    """
    if not flag:
        return None
    if config.platform != "gitlab":
        return f"{flag} is only supported on GitLab"
    if args.resource_type != "mr" or not getattr(args, "comments", False):
        return f"{flag} is only supported for 'load mr --comments'"
    return None


def cmd_load(args) -> int:
    """Handle the 'load' subcommand.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    try:
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)

        output_format, format_flag, error = _resolve_load_output_format(args)
        if not error:
            error = _validate_load_format_args(config, args, format_flag)
        if error:
            print(f"Error: {error}", file=sys.stderr)
            return 1

        if config.platform == "github":
            gh_loader = GithubLoader(config=config)
            _dispatch_github_load(gh_loader, args.resource_type, args.reference)
        else:
            loader = TicketLoader(config=config)
            _dispatch_load(
                loader,
                args.resource_type,
                args.reference,
                comments=getattr(args, "comments", False),
                output_format=output_format,
            )
        return 0
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except UnicodeEncodeError as err:
        # --format is what made this reachable: it emits non-ASCII
        # (allow_unicode) where the ASCII-only --json path never could.
        #
        # This arm buys the message, not the exit. UnicodeEncodeError is a
        # ValueError subclass, so the arm below already caught it and already
        # exited 1 — with the bare codec text ("'ascii' codec can't encode
        # character '—' in position 29"), which names a character and a
        # byte offset in a document the operator never sees, because /fix-mr
        # redirects this to a file. Naming the locale and the remedy is the
        # whole point. It must stay above that arm to be reached at all, and it
        # covers every load path, including print_mr_comments() on the markdown
        # path, where the cause and the remedy are the same.
        logger.error(
            "Error: cannot encode output for stdout (%s) — rerun under a UTF-8 "
            "locale, e.g. LC_ALL=C.UTF-8: %s",
            sys.stdout.encoding,
            err,
        )
        return 1
    except (PlatformError, ValueError, json.JSONDecodeError) as err:
        logger.error("Error: %s", err)
        return 1


def _validate_label_for_gitlab_search(search_type: str, labels: list | None) -> str | None:
    """Return an error message if the label filter cannot be applied, or None when valid.

    Args:
        search_type: The search resource type (issues, epics, milestones).
        labels: The list of label names, or None when not provided.

    Returns:
        An error message string if validation fails, otherwise None.
    """
    if not labels:
        return None
    if search_type == "milestones":
        return "--label filter is not supported for milestones"
    return None


def _dispatch_gitlab_search(searcher: SearchHandler, args) -> int:
    """Dispatch a GitLab search call based on resource type.

    Args:
        searcher: The SearchHandler instance.
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    # --state/--limit moved to default=None on the subparser so docs can tell
    # "not given" from "given as the default" (§5.1); the three existing
    # types reapply their own documented defaults here, at the top.
    state = args.state if args.state is not None else "all"
    limit = args.limit if args.limit is not None else 20

    labels = None
    if getattr(args, "label", None):
        labels = [lbl for lbl in args.label if lbl.strip()]
        if not labels:
            print("Error: --label requires a non-empty label name", file=sys.stderr)
            return 1

    label_error = _validate_label_for_gitlab_search(args.type, labels)
    if label_error:
        print(f"Error: {label_error}", file=sys.stderr)
        return 1

    if args.type == "issues":
        searcher.search_issues(query=args.query, state=state, limit=limit, labels=labels)
    elif args.type == "epics":
        searcher.search_epics(query=args.query, state=state, limit=limit, labels=labels)
    elif args.type == "milestones":
        searcher.search_milestones(query=args.query, state=state, limit=limit)
    else:
        logger.error("Unknown search type: %s", args.type)
        return 1

    return 0


def _dispatch_github_search(gh_searcher: GithubSearchHandler, args) -> int:
    """Dispatch a GitHub search call based on resource type.

    Args:
        gh_searcher: The GithubSearchHandler instance.
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    # See _dispatch_gitlab_search — --state moved to default=None on the
    # subparser; GitHub reapplies only its own default ("all"), never a
    # --limit, so GithubSearchHandler.search_issues()'s own limit=50 default
    # still governs, unchanged from before this default-value move.
    state = args.state if args.state is not None else "all"

    if getattr(args, "label", None):
        print("Error: --label filter is not supported for GitHub (GitLab only)", file=sys.stderr)
        return 1
    if args.type == "issues":
        if state == "active":
            print(
                "Error: --state active is not supported for GitHub (milestone-only state)",
                file=sys.stderr,
            )
            return 1
        # GitLab uses "opened"; the gh CLI expects "open"
        gh_state = "open" if state == "opened" else state
        gh_searcher.search_issues(query=args.query, state=gh_state)
    elif args.type == "milestones":
        gh_searcher.search_milestones(query=args.query)
    else:
        logger.error("Search type '%s' is not supported on GitHub", args.type)
        return 1
    return 0


def _validate_docs_search_args(args) -> str | None:
    """Return an error message naming the offending flag/query, or None when valid.

    docs takes no --state/--limit/--label (they parse successfully because
    they are declared on the shared subparser, then mean nothing for a
    corpus that has no platform) and rejects an empty or whitespace-only
    query, in the same validation shape _validate_label_for_gitlab_search()
    uses for the three existing types.
    """
    if args.state is not None:
        return "--state is not supported for 'docs' search"
    if args.limit is not None:
        return "--limit is not supported for 'docs' search"
    if getattr(args, "label", None):
        return "--label is not supported for 'docs' search"
    if not args.query or not args.query.strip():
        return "search docs requires a non-empty, non-whitespace-only query"
    return None


def cmd_search_docs(args) -> int:
    """Handle 'search docs' — network-free, platform-independent, no Config gate.

    Branches ahead of Config() construction in cmd_search() (before this
    function is ever reached), so a purely local operation never inherits
    the three existing types' hard FileNotFoundError or platform gate.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    error = _validate_docs_search_args(args)
    if error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    try:
        config_path = Path(args.config) if args.config else None
        DocsSearchHandler().search(query=args.query, related=args.related, config_path=config_path)
        return 0
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    # OSError covers the whole read-fault family for the caller's own config
    # — unreadable, a directory, a dead symlink — rather than the one member
    # an enumeration would name; yaml.YAMLError is listed beside it because
    # it derives from Exception, not ValueError, and Config does not wrap it.
    # Either would otherwise reach the user as a traceback rather than the
    # exit 1 §5.7 specifies.
    except (OSError, PlatformError, ConfigurationError, ValueError, yaml.YAMLError) as err:
        logger.error("Error: %s", err)
        return 1


def cmd_search(args) -> int:
    """Handle the 'search' subcommand.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    if args.type == "docs":
        return cmd_search_docs(args)

    if getattr(args, "related", False):
        print(f"Error: --related is not supported for '{args.type}' search", file=sys.stderr)
        return 1

    try:
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)

        if config.platform == "github":
            return _dispatch_github_search(GithubSearchHandler(config=config), args)

        return _dispatch_gitlab_search(SearchHandler(config=config), args)

    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except (PlatformError, ValueError, json.JSONDecodeError) as err:
        logger.error("Error: %s", err)
        return 1


def cmd_sync(args) -> int:
    """Handle the 'sync' subcommand - sync planning folder with Google Drive.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    try:
        # Load configuration
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)

        # Use getattr so the status sub-subparser (which has no --dry-run flag)
        # does not cause an AttributeError here.
        handler = PlanningSyncHandler(config, dry_run=getattr(args, "dry_run", False))

        if args.sync_command == "push":
            handler.push()
        elif args.sync_command == "pull":
            handler.pull()
        elif args.sync_command == "status":
            handler.status()
        else:
            logger.error("Unknown sync command: %s", args.sync_command)
            return 1

        return 0
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 1


def _print_job_with_logs(job: dict, logs: str) -> None:
    """Print header and pre-fetched logs for a single pipeline job.

    Args:
        job: Job data dictionary from the pipeline API.
        logs: Pre-fetched job log content.
    """
    job_name = job.get("name")
    job_stage = job.get("stage")
    job_status = job.get("status")
    job_duration = job.get("duration") or 0
    print(f"### Job: {job_name}\n")
    print(f"- **Stage:** {job_stage}")
    print(f"- **Status:** {job_status}")
    print(f"- **Duration:** {job_duration:.1f}s\n")
    print("**Logs:**\n```")
    print(logs)
    print("```\n")


def _print_job_logs(handler: PipelineHandler, job: dict) -> None:
    """Print header and logs for a single failed pipeline job.

    Args:
        handler: PipelineHandler used to fetch job logs.
        job: Job data dictionary from the pipeline API.
    """
    job_id = job.get("id")
    job_name = job.get("name")
    job_stage = job.get("stage")
    job_status = job.get("status")
    job_duration = job.get("duration") or 0

    print(f"### Job: {job_name}\n")
    print(f"- **Job ID:** {job_id}")
    print(f"- **Stage:** {job_stage}")
    print(f"- **Status:** {job_status}")
    print(f"- **Duration:** {job_duration:.1f}s\n")
    print("**Logs:**\n```")

    if not isinstance(job_id, int):
        logger.warning("Invalid job ID for job %s: %s", job_name, job_id)
        print("(Job ID unavailable)")
    else:
        try:
            print(handler.get_job_logs(job_id))
        except PlatformError as err:
            logger.warning("Failed to fetch logs for job %s: %s", job_name, err)
            print(f"Error fetching logs: {err}")

    print("```\n")


def _cmd_pipeline_debug_by_job_id(args) -> int:
    """Fetch and print logs for a single job given by --job-id.

    Args:
        args: Parsed command-line arguments (requires args.config, args.job_id).

    Returns:
        Exit code (0 for success, 1 for error).
    """
    try:
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)
        handler = PipelineHandler(config)
        job = handler.get_job_info(args.job_id)
        logs = handler.get_job_logs(args.job_id)
        print("\n# Job Debug Results\n")
        print(f"**Job ID:** {args.job_id}\n")
        _print_job_with_logs(job, logs)
        return 0
    except (FileNotFoundError, PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 1


def _print_named_jobs(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    handler: PipelineHandler,
    pipeline_id: int,
    job_name: str,
    branch: str,
    pipeline_status: Any,
    pipeline_url: Any,
) -> None:
    """Print every job matching *job_name*, with its log, whatever its status.

    Args:
        handler: PipelineHandler used to fetch jobs and logs.
        pipeline_id: Pipeline to search.
        job_name: Exact job name to match.
        branch: Branch the pipeline belongs to, for the report header.
        pipeline_status: Pipeline status, for the report header.
        pipeline_url: Pipeline URL, for the report header.
    """
    named_jobs = handler.get_jobs_by_name(pipeline_id, job_name)

    print("\n# Pipeline Debug Results\n")
    print(f"**Branch:** {branch}")
    print(f"**Pipeline:** #{pipeline_id} - {pipeline_status}")
    print(f"**URL:** {pipeline_url}\n")

    if not named_jobs:
        # A job gated out by `rules:` never ran at all, and reporting that as an
        # empty log would read as a clean run.
        print(f"## No job named {job_name!r} in pipeline #{pipeline_id}\n")
        return

    print(f"## Jobs named {job_name!r} ({len(named_jobs)})\n")
    for job in named_jobs:
        _print_job_logs(handler, job)


def _print_failed_jobs(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    handler: PipelineHandler,
    pipeline_id: int,
    branch: str,
    pipeline_status: Any,
    pipeline_url: Any,
) -> None:
    """Print each failed job in the pipeline, with its log.

    Args:
        handler: PipelineHandler used to fetch jobs and logs.
        pipeline_id: Pipeline to search.
        branch: Branch the pipeline belongs to, for the report header.
        pipeline_status: Pipeline status, for the report header.
        pipeline_url: Pipeline URL, for the report header.
    """
    failed_jobs = handler.get_failed_jobs(pipeline_id)

    if not failed_jobs:
        print(f"\n✓ No failed jobs in pipeline #{pipeline_id}")
        print(f"Pipeline status: {pipeline_status}")
        print(f"URL: {pipeline_url}\n")
        return

    print("\n# Pipeline Debug Results\n")
    print(f"**Branch:** {branch}")
    print(f"**Pipeline:** #{pipeline_id} - {pipeline_status}")
    print(f"**URL:** {pipeline_url}\n")
    print(f"## Failed Jobs ({len(failed_jobs)})\n")

    for job in failed_jobs:
        _print_job_logs(handler, job)


def cmd_pipeline_debug(args) -> int:
    """Handle the 'pipeline-debug' subcommand - debug pipeline jobs.

    Selects failed jobs by default; --job-name selects by name at any status, and
    --job-id bypasses discovery entirely.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    if args.job_id:
        return _cmd_pipeline_debug_by_job_id(args)

    job_name = args.job_name

    try:
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)
        handler = PipelineHandler(config)

        branch = args.branch if args.branch else handler.get_current_branch()
        logger.info("Debugging pipeline for branch: %s", branch)

        pipeline = handler.get_current_pipeline(branch)
        pipeline_id = pipeline.get("id")
        pipeline_status = pipeline.get("status")
        pipeline_url = pipeline.get("web_url")

        if not isinstance(pipeline_id, int):
            logger.error("Invalid pipeline ID: %s", pipeline_id)
            return 1

        if job_name:
            _print_named_jobs(handler, pipeline_id, job_name, branch, pipeline_status, pipeline_url)
        else:
            _print_failed_jobs(handler, pipeline_id, branch, pipeline_status, pipeline_url)

        return 0

    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 1


# pylint: disable=too-many-return-statements,too-many-branches
# cmd_update validates resource-type-specific flags and at least one update
# field before delegating, making multiple early returns and branches necessary.
def _cmd_update_github(args, config) -> int:
    """Handle the 'update' subcommand for GitHub platform.

    Supports issue and pr resource types with state, title, label, assignee,
    reviewer, and milestone fields.  Epic and milestone resource types are not
    supported on GitHub.

    Args:
        args: Parsed command-line arguments.
        config: Loaded Config object with platform == 'github'.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    resource_type = args.update_type
    ref = args.reference

    if resource_type in ("epic", "milestone"):
        logger.error("'%s' resource type is not supported on GitHub", resource_type)
        return 1

    if args.state == "activate":
        logger.error("--state activate is only valid for GitLab milestones")
        return 1

    if getattr(args, "status", None) is not None:
        logger.error("--status (work-item Status field) is not supported on GitHub")
        return 1

    # Rejected rather than ignored: `gh issue edit` has no milestone-clear flag, so
    # GithubUpdater cannot honour this. Falling through would make the flag a no-op
    # that still prints "✓ Updated issue" — a success line over an unchanged issue.
    if getattr(args, "no_milestone", False):
        logger.error("--no-milestone (clear milestone) is not supported on GitHub")
        return 1

    updater = GithubUpdater(config=config, dry_run=args.dry_run)

    try:
        if resource_type == "issue":
            updater.update_issue(
                ref,
                state=args.state,
                title=args.title,
                description=args.description,
                labels_add=args.add_label,
                labels_remove=args.remove_label,
                assignee=args.assignee,
                milestone=args.milestone,
            )
        elif resource_type in ("mr", "pr"):
            updater.update_pr(
                ref,
                state=args.state,
                title=args.title,
                description=args.description,
                labels_add=args.add_label,
                labels_remove=args.remove_label,
                assignee=args.assignee,
                reviewer=args.reviewer,
                milestone=args.milestone,
            )
        else:
            logger.error("Unknown resource type: %s", resource_type)
            return 1

        logger.info("✓ Updated %s %s", resource_type, ref)
        return 0

    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 1


# cmd_update is a linear dispatcher: per-flag validation, per-resource-type
# field checks, and per-resource-type handler dispatch. Splitting it would
# fragment the argparse contract without simplifying anything.
def cmd_update(args) -> int:  # pylint: disable=too-many-statements
    """Handle the 'update' subcommand.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    try:
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)
        check_outbound({"--title": args.title, "--description": args.description})

        if config.platform == "github":
            return _cmd_update_github(args, config)

        updater = TicketUpdater(config=config, dry_run=args.dry_run)

        resource_type = args.update_type
        ref = args.reference

        # --- L1: Validate state values per resource type ---
        if args.state == "activate" and resource_type != "milestone":
            logger.error("--state activate is only valid for milestone resources")
            return 1
        if args.state == "reopen" and resource_type == "milestone":
            logger.error("--state reopen is not valid for milestones; use 'activate' instead")
            return 1

        # --- L2: Reject type-specific flags used on the wrong resource type ---
        if resource_type != "mr" and (args.reviewer or args.target_branch):
            logger.error("--reviewer and --target-branch are only valid for MR resources")
            return 1
        if resource_type not in ("milestone", "issue") and args.due_date:
            logger.error("--due-date is only valid for issue and milestone resources")
            return 1
        if resource_type in ("epic", "milestone") and args.assignee:
            logger.error("--assignee is not valid for %s resources", resource_type)
            return 1
        if resource_type == "milestone" and args.milestone:
            logger.error("--milestone is not valid for milestone resources")
            return 1
        if resource_type != "issue" and args.epic:
            logger.error("--epic is only valid for issue resources")
            return 1
        if resource_type != "issue" and getattr(args, "no_milestone", False):
            logger.error("--no-milestone is only valid for issue resources")
            return 1
        # Both given is a contradiction, not a precedence question — refuse rather than
        # pick a winner, since either guess silently discards what the caller asked for.
        # Checked by hand rather than via add_mutually_exclusive_group (used for
        # pipeline-debug's --job-id/--job-name) to keep `update`'s uniform exit-1
        # contract: argparse would exit 2 with a usage dump instead.
        if getattr(args, "no_milestone", False) and args.milestone:
            logger.error("--milestone and --no-milestone are mutually exclusive")
            return 1
        if resource_type != "issue" and getattr(args, "weight", None) is not None:
            logger.error("--weight is only valid for issue resources")
            return 1
        if resource_type != "issue" and (
            getattr(args, "add_blocker", None) or getattr(args, "remove_blocker", None)
        ):
            logger.error("--add-blocker and --remove-blocker are only valid for issue resources")
            return 1
        if resource_type != "issue" and getattr(args, "status", None) is not None:
            logger.error("--status is only valid for issue resources")
            return 1
        # Rejected here rather than at the resolver: an empty value reaches GitLab as
        # "Unknown status ''", which reads like a server verdict on a name the user
        # never typed. Reachable from any script doing --status "$VAR" unset.
        if getattr(args, "status", None) is not None and not args.status.strip():
            logger.error("--status requires a non-empty status name")
            return 1

        # --- M3: Require at least one field to update ---
        if resource_type == "issue":
            has_update = any(
                [
                    args.title,
                    args.description,
                    args.add_label,
                    args.remove_label,
                    args.assignee,
                    args.milestone,
                    getattr(args, "no_milestone", False),
                    args.state,
                    args.epic,
                    args.due_date,
                    getattr(args, "weight", None) is not None,
                    getattr(args, "add_blocker", None),
                    getattr(args, "remove_blocker", None),
                    getattr(args, "status", None) is not None,
                ]
            )
        elif resource_type == "mr":
            has_update = any(
                [
                    args.title,
                    args.description,
                    args.add_label,
                    args.remove_label,
                    args.assignee,
                    args.reviewer,
                    args.milestone,
                    args.target_branch,
                    args.state,
                ]
            )
        elif resource_type == "epic":
            has_update = any(
                [
                    args.title,
                    args.description,
                    args.add_label,
                    args.remove_label,
                    args.state,
                    args.milestone,
                ]
            )
        else:  # milestone
            has_update = any(
                [
                    args.title,
                    args.description,
                    args.due_date,
                    args.state,
                ]
            )

        if not has_update:
            logger.error("No fields to update — specify at least one option.")
            return 1

        if resource_type == "issue":
            add_blocker = getattr(args, "add_blocker", None)
            remove_blocker = getattr(args, "remove_blocker", None)
            # Only call update_issue when there are non-link fields to update.
            non_link_update = any(
                [
                    args.title,
                    args.description,
                    args.add_label,
                    args.remove_label,
                    args.assignee,
                    args.milestone,
                    getattr(args, "no_milestone", False),
                    args.state,
                    args.epic,
                    args.due_date,
                    getattr(args, "weight", None) is not None,
                    getattr(args, "status", None) is not None,
                ]
            )
            if non_link_update:
                updater.update_issue(
                    issue_ref=ref,
                    title=args.title,
                    description=args.description,
                    # L4: pass None directly when no labels given, not an empty list
                    labels_add=args.add_label,
                    labels_remove=args.remove_label,
                    assignee=args.assignee,
                    milestone=args.milestone,
                    clear_milestone=getattr(args, "no_milestone", False),
                    state_event=args.state,
                    epic=args.epic,
                    weight=getattr(args, "weight", None),
                    due_date=args.due_date,
                    status=getattr(args, "status", None),
                )
            if remove_blocker:
                updater.remove_issue_link(ref, remove_blocker)
            if add_blocker:
                updater.add_issue_link(ref, add_blocker, link_type="is_blocked_by")
        elif resource_type == "mr":
            updater.update_mr(
                mr_ref=ref,
                title=args.title,
                description=args.description,
                # L4: pass None directly when no labels given, not an empty list
                labels_add=args.add_label,
                labels_remove=args.remove_label,
                assignee=args.assignee,
                reviewer=args.reviewer,
                milestone=args.milestone,
                target_branch=args.target_branch,
                state_event=args.state,
            )
        elif resource_type == "epic":
            updater.update_epic(
                epic_ref=ref,
                title=args.title,
                description=args.description,
                # L4: pass None directly when no labels given, not an empty list
                labels_add=args.add_label,
                labels_remove=args.remove_label,
                state_event=args.state,
                milestone=args.milestone,
            )
        elif resource_type == "milestone":
            updater.update_milestone(
                milestone_ref=ref,
                title=args.title,
                description=args.description,
                due_date=args.due_date,
                state_event=args.state,
            )
        else:
            logger.error("Unknown update type: %s", resource_type)
            return 1

        return 0

    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 1


def cmd_create_milestone(args) -> int:
    """Handle the 'create-milestone' subcommand.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    try:
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)

        creator = EpicIssueCreator(config=config, dry_run=args.dry_run)
        result = creator.create_milestone(
            title=args.title,
            description=args.description or "",
            due_date=args.due_date or "",
        )

        print(f"Created milestone %{result['iid']}: {args.title}")
        print(f"URL: {result['web_url']}")
        return 0
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 1


def _add_create_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'create' subcommand."""
    p = subparsers.add_parser(
        "create",
        help="Create milestone, epic, and/or issues from YAML",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
YAML format:
  milestone:  # optional
    title: "My Milestone"
    description: "..."
    due_date: "2026-12-31"

  epic:
    title: "My Epic Title"
    description: "Epic description"
    # OR use existing epic:
    # id: 123

  issues:
    - title: "Issue 1"
      description: "Description"
      labels:
        - "bug"
        - "priority::high"
      assignee: "username"
      milestone: "v1.0"
      due_date: "2025-01-15"
        """,
    )
    p.add_argument(
        "yaml_file", type=Path, help="Path to YAML file containing epic and issue definitions"
    )
    p.add_argument("--dry-run", action="store_true", help="Preview commands without executing them")


def _add_load_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'load' subcommand."""
    p = subparsers.add_parser(
        "load",
        help="Load ticket (issue), epic, or milestone information from GitLab",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  load issue 113
  load issue #113
  load epic &21
  load milestone %123
  load mr !134
  load mr 134 --comments --json
  load mr 134 --comments --format fix-mr-batch
  load issue https://gitlab.com/group/project/-/issues/113
        """,
    )
    p.add_argument(
        "resource_type",
        choices=["issue", "epic", "milestone", "mr"],
        help="Type of resource to load",
    )
    p.add_argument(
        "reference",
        type=str,
        help=(
            "Resource reference: number, URL, #number (issue), "
            "&number (epic), or %%number (milestone)"
        ),
    )
    p.add_argument(
        "--comments",
        action="store_true",
        default=False,
        help="Also load and display review comments (MR only)",
    )
    p.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit folded discussion threads as JSON instead of markdown "
        "(GitLab 'load mr --comments' only); alias for --format json",
    )
    p.add_argument(
        "--format",
        choices=LOAD_OUTPUT_FORMATS,
        default=None,
        help="Machine-readable output shape for the folded discussion threads "
        "(GitLab 'load mr --comments' only): 'json' for the raw payload, "
        "'fix-mr-batch' for a /fix-mr adjudication batch document",
    )


def _add_search_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'search' subcommand."""
    p = subparsers.add_parser(
        "search",
        help="Search for issues, epics, milestones, or the local docs/planning corpus",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "type",
        choices=["issues", "epics", "milestones", "docs"],
        help="Type of resource to search. 'docs' searches the local planning/docs corpus"
        " (network-free, no config file required).",
    )
    p.add_argument(
        "query",
        type=str,
        nargs="?",
        default="",
        help="Search query text (searches title and description). Optional when --label is used.",
    )
    p.add_argument(
        "--state",
        choices=["opened", "closed", "active", "all"],
        default=None,
        help='Filter by state (default: all; not supported for docs). Use "active" for milestones.',
    )
    p.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of results (default: 20; not" " supported for docs)",
    )
    p.add_argument(
        "--label",
        action="append",
        dest="label",
        metavar="LABEL",
        help="Filter by label (can be repeated for multiple labels; issues and epics only)",
    )
    p.add_argument(
        "--related",
        action="store_true",
        help="docs only: also search every project declared in this repo's search.related",
    )


def _add_comment_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'comment' subcommand."""
    p = subparsers.add_parser(
        "comment",
        help="Post review comment from YAML file to merge request",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "review_file",
        type=str,
        help="Path to review YAML file (e.g., planning/reviews/MR134-review.yaml)",
    )
    p.add_argument("--mr", dest="mr_number", type=int, help="MR number (overrides value from YAML)")
    p.add_argument("--dry-run", action="store_true", help="Preview comment without posting")


def _add_create_mr_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'create-mr' subcommand."""
    p = subparsers.add_parser(
        "create-mr",
        help="Create merge request from current branch",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--title", type=str, help="MR title")
    p.add_argument("--description", type=str, help="MR description")
    p.add_argument("--draft", action="store_true", help="Mark MR as draft")
    p.add_argument("--assignee", action="append", help="Assignee username (can be repeated)")
    p.add_argument("--reviewer", action="append", help="Reviewer username (can be repeated)")
    p.add_argument("--label", action="append", help="Label to add (can be repeated)")
    p.add_argument("--milestone", type=str, help="Milestone title")
    p.add_argument("--target-branch", type=str, help="Target branch (default: default branch)")
    p.add_argument("--fill", action="store_true", help="Fill in title and description from commits")
    p.add_argument("--web", action="store_true", help="Open MR in web browser after creation")
    p.add_argument("--dry-run", action="store_true", help="Preview command without creating MR")


def _add_sync_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'sync' subcommand with push/pull/status sub-subcommands."""
    p = subparsers.add_parser(
        "sync",
        help="Sync planning folder for current repository with Google Drive",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="sync_command", required=True)
    push_p = sub.add_parser("push", help="Push local planning folder to Google Drive")
    push_p.add_argument("--dry-run", action="store_true", help="Preview sync without executing")
    pull_p = sub.add_parser("pull", help="Pull planning folder from Google Drive to local")
    pull_p.add_argument("--dry-run", action="store_true", help="Preview sync without executing")
    sub.add_parser(
        "status",
        help="Report drift (in-sync | local-ahead | remote-ahead | diverged) — read-only",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Classify drift between ./planning/ and the Google Drive backup without "
            "modifying either side."
        ),
        epilog=(
            "States:\n"
            "  in-sync       local and remote contain identical content\n"
            "  local-ahead   local has changes; safe to run 'projctl sync push'\n"
            "  remote-ahead  remote has changes; safe to run 'projctl sync pull'\n"
            "  diverged      both sides changed; manual reconciliation required\n"
            "\n"
            "Exit codes:\n"
            "  0    classification succeeded (any drift state)\n"
            "  1    genuine error (not in a git repo, rsync missing, Google Drive\n"
            "       unmounted, partial rsync failure, etc.)\n"
            "\n"
            "Drift oracle: what 'sync push'/'sync pull' would transfer or delete,\n"
            "using rsync's default size+mtime comparison (no content checksum).\n"
            "Files with identical content but different timestamps are reported\n"
            "as drift; see the note emitted in the detail section when that occurs."
        ),
    )


def _add_update_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'update' subcommand."""
    p = subparsers.add_parser(
        "update",
        help="Update an existing issue, MR, epic, or milestone",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  update issue 231 --title "New title"
  update issue 376 --add-blocker 385
  update issue 376 --remove-blocker 252
  update mr 144 --state close
  update epic 37 --add-label "epic::active"
  update milestone 10 --due-date 2026-04-01
  update issue 231 --status "In progress"
        """,
    )
    p.add_argument(
        "update_type",
        choices=["issue", "mr", "epic", "milestone"],
        help="Type of resource to update",
    )
    p.add_argument(
        "reference", type=str, help="Resource reference (number, URL, or prefixed format)"
    )
    p.add_argument("--title", type=str, help="New title")
    p.add_argument("--description", type=str, help="New description")
    p.add_argument(
        "--add-label", action="append", metavar="LABEL", help="Label to add (can be repeated)"
    )
    p.add_argument(
        "--remove-label", action="append", metavar="LABEL", help="Label to remove (can be repeated)"
    )
    p.add_argument("--assignee", type=str, help="Assignee username (issue and MR only)")
    p.add_argument("--reviewer", type=str, help="Reviewer username (MR only)")
    p.add_argument("--milestone", type=str, help="Milestone title or iid (issue, MR, and epic)")
    p.add_argument(
        "--no-milestone",
        action="store_true",
        help="Clear the milestone, leaving none (issue only)",
    )
    p.add_argument("--target-branch", type=str, help="Target branch (MR only)")
    p.add_argument(
        "--due-date", type=str, metavar="YYYY-MM-DD", help="Due date (issue and milestone only)"
    )
    p.add_argument(
        "--state",
        choices=["close", "reopen", "activate"],
        help="State event: close or reopen (issue/MR/epic); activate (milestone)",
    )
    p.add_argument("--epic", type=str, help="Assign issue to epic (e.g. &47) — issue only")
    p.add_argument(
        "--weight", type=int, metavar="N", help="Story-point weight in hours (issue only)"
    )
    p.add_argument(
        "--add-blocker",
        type=str,
        metavar="ISSUE",
        help="Add 'blocked by' link to ISSUE (issue only, e.g. 252 or #252)",
    )
    p.add_argument(
        "--remove-blocker",
        type=str,
        metavar="ISSUE",
        help="Remove 'blocked by' link to ISSUE (issue only, e.g. 252 or #252)",
    )
    p.add_argument(
        "--status",
        type=str,
        metavar="STATUS",
        help="Set the work-item Status field (GitLab Premium; issues only)",
    )
    p.add_argument("--dry-run", action="store_true", help="Preview changes without executing")


def _add_wiki_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'wiki' subcommand with list/load/create/update sub-subcommands."""
    p = subparsers.add_parser(
        "wiki",
        help="Manage GitLab project wiki pages",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  wiki list
  wiki load my-page-slug
  wiki create "My Page" --content page.md
  wiki update my-page-slug --content updated.md --dry-run
        """,
    )
    sub = p.add_subparsers(dest="wiki_command", required=True)

    # list: no positional args
    sub.add_parser("list", help="List all wiki pages (slug + title)")

    # load: positional slug
    load_p = sub.add_parser("load", help="Load and print a wiki page by slug")
    load_p.add_argument("slug", type=str, help="Wiki page slug")

    # create: positional title, required --content, optional --dry-run
    create_p = sub.add_parser("create", help="Create a new wiki page")
    create_p.add_argument("title", type=str, help="Page title")
    create_p.add_argument(
        "--content",
        metavar="FILE",
        required=True,
        help="Path to Markdown file with page content",
    )
    create_p.add_argument("--dry-run", action="store_true", help="Preview without making API calls")

    # update: positional slug, required --content, optional --dry-run
    update_p = sub.add_parser("update", help="Update an existing wiki page")
    update_p.add_argument("slug", type=str, help="Wiki page slug to update")
    update_p.add_argument(
        "--content",
        metavar="FILE",
        required=True,
        help="Path to Markdown file with new page content",
    )
    update_p.add_argument("--dry-run", action="store_true", help="Preview without making API calls")


def cmd_wiki(args) -> int:
    """Handle the 'wiki' subcommand.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    try:
        handler = WikiHandler()

        if args.wiki_command == "list":
            handler.list_pages()
        elif args.wiki_command == "load":
            handler.load_page(args.slug)
        elif args.wiki_command == "create":
            content_path = Path(args.content)
            if not content_path.exists():
                logger.error("Content file not found: %s", content_path)
                return 1
            content = content_path.read_text(encoding="utf-8")
            check_outbound({"title": args.title, str(content_path): content})
            handler.create_page(title=args.title, content=content, dry_run=args.dry_run)
        elif args.wiki_command == "update":
            content_path = Path(args.content)
            if not content_path.exists():
                logger.error("Content file not found: %s", content_path)
                return 1
            content = content_path.read_text(encoding="utf-8")
            check_outbound({str(content_path): content})
            handler.update_page(
                slug=args.slug,
                content=content,
                dry_run=args.dry_run,
            )
        else:
            logger.error("Unknown wiki command: %s", args.wiki_command)
            return 1

        return 0
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 1


def _add_note_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'note' subcommand."""
    p = subparsers.add_parser(
        "note",
        help="Post a note (comment) to a GitLab issue, MR, or epic",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  note issue 340 --body "Closing as false-positive; passes after clean rebuild."
  note mr !194 --body "LGTM"
  note epic &64 --body "Superseded by new approach."
  note issue #340 --body "See also #341" --dry-run
        """,
    )
    p.add_argument(
        "resource_type",
        choices=["issue", "mr", "epic"],
        help="Type of resource to comment on",
    )
    p.add_argument(
        "reference",
        type=str,
        help="Resource reference (number, #number/!number/&number, or URL)",
    )
    p.add_argument("--body", type=str, required=True, help="Note body text")
    p.add_argument("--dry-run", action="store_true", help="Preview without posting")


def cmd_note(args) -> int:
    """Handle the 'note' subcommand.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    try:
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)

        if config.platform != "gitlab":
            logger.error("Error: 'note' command is only supported for GitLab")
            return 1

        check_outbound({"--body": args.body})
        handler = NoteHandler(config, dry_run=args.dry_run)

        if args.resource_type == "issue":
            handler.add_issue_note(args.reference, args.body)
        elif args.resource_type == "mr":
            handler.add_mr_note(args.reference, args.body)
        else:
            handler.add_epic_note(args.reference, args.body)

        return 0
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 1


def _add_history_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'history' subcommand."""
    p = subparsers.add_parser(
        "history",
        help="Show an issue's label add/remove history (GitLab only)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  history issue 565
  history issue 565 --label-prefix "Iteration::"
  history issue 565 --left "Iteration::2"
  history issue <url> --json

Epics are rejected: GitLab serves no resource_label_events endpoint for group
epics. Query the epic's issues instead.
        """,
    )
    p.add_argument(
        "resource_type",
        choices=["issue", "epic"],
        help="Type of resource to read history for",
    )
    p.add_argument(
        "reference",
        type=str,
        help="Resource reference (number, #number/&number, or URL)",
    )
    p.add_argument(
        "--label-prefix",
        type=str,
        default="",
        help='Keep only labels starting with this string (e.g. "Iteration::")',
    )
    p.add_argument(
        "--left",
        type=str,
        metavar="LABEL",
        help="Report only whether and when this exact label was removed; " "exit 2 if it never was",
    )
    p.add_argument("--json", action="store_true", help="Emit JSON instead of a table")


def cmd_history(args) -> int:
    """Handle the 'history' subcommand.

    Args:
        args: Parsed command-line arguments.

    Returns:
        0 on success, 1 on error, 2 when --left found no removal.
    """
    try:
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)

        if config.platform != "gitlab":
            logger.error("Error: 'history' command is only supported for GitLab")
            return 1

        handler = LabelHistoryHandler(config)

        if args.resource_type == "epic":
            iid = args.reference.lstrip("&").split("/")[-1]
            logger.error("Error: %s", handler.epic_unsupported_message(iid))
            return 1

        # --left asks about one exact label, so the prefix filter would only
        # narrow the set it searches; pass the label itself to keep the fetch
        # small without hiding the event being looked for.
        prefix = args.left if args.left else args.label_prefix
        events = handler.issue_events(args.reference, label_prefix=prefix)

        if args.left:
            removal = handler.find_removal(events, args.left)
            if not removal:
                # "not removed" covers two different states, and conflating them
                # hides a re-add: an issue that lost the label and regained it
                # reads identically to one that never had it.
                touched = any(e.label == args.left for e in events)
                state = "still carries" if touched else "never carried"
                if not args.json:
                    print(f"{state} {args.left}")
                else:
                    print(json.dumps({"label": args.left, "removed": None, "state": state}))
                return 2
            if args.json:
                print(json.dumps({"label": args.left, "removed": removal.as_dict()}))
            else:
                print(f"{removal.date}  removed {args.left}  by {removal.username}")
            return 0

        if args.json:
            print(json.dumps([e.as_dict() for e in events], indent=2))
            return 0

        if not events:
            print("No matching label events")
            return 0
        for event in events:
            sign = "+" if event.action == "add" else "-"
            print(f"{event.date}  {sign}{event.label}  {event.username}")
        return 0
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 1


def _add_merge_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'merge' subcommand."""
    p = subparsers.add_parser(
        "merge",
        help="Merge one merge request, or a stacked chain in order",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  merge 264
  merge 264 --dry-run
  merge 264 263 265 266            # stacked chain, base first
  merge 266 --allow-failed-pipeline
  merge 264 263 --keep-branch --squash

Every MR is gated before merging: it must be opened, not a draft, mergeable,
free of unresolved threads, and its head pipeline must have succeeded. The last
two gates can be waived with --allow-unresolved / --allow-failed-pipeline.

For a chain, MRs merge in the order given, and a next MR that targets the branch
just merged is gated only after GitLab retargets it. Any blockage stops the run
rather than merging the rest into the wrong base.

--dry-run does not stop early: nothing is being merged, so it reports every gate
for every MR at once. A pipeline whose only failures carry allow_failure reports
'success' and passes the gate; those jobs are listed as 'masked' so a green
rollup is not mistaken for a green run.
        """,
    )
    p.add_argument(
        "mr",
        nargs="+",
        metavar="MR",
        help="MR reference(s) (number, !number, or URL), base first for a chain",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Report every gate for every MR without merging; exits 0 only if all can merge",
    )
    p.add_argument(
        "--allow-unresolved", action="store_true", help="Merge despite unresolved threads"
    )
    p.add_argument(
        "--allow-failed-pipeline",
        action="store_true",
        help="Merge even when the head pipeline did not succeed",
    )
    p.add_argument(
        "--keep-branch", action="store_true", help="Keep the source branch after merging"
    )
    p.add_argument("--squash", action="store_true", help="Squash commits when merging")
    p.add_argument(
        "--wait",
        action="store_true",
        help="Wait for a running pipeline to finish before gating, instead of refusing",
    )
    p.add_argument(
        "--rebase",
        action="store_true",
        help="Rebase each remaining MR after its parent merges, and wait for its "
        "pipeline (required for a stacked chain on a fast-forward-only project)",
    )


def _add_resolve_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'resolve' subcommand."""
    p = subparsers.add_parser(
        "resolve",
        help="Resolve (close) review discussion threads on a merge request",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  resolve mr 134 --list
  resolve mr 134 --match "race condition in cache invalidation"
  resolve mr !134 --match "SQL injection" --match "unused parameter"
  resolve mr 134 --discussion a1b2c3d4e5f6 --dry-run
  resolve mr 134 --match "missing unit test" --unresolve

A --match selector must hit exactly one resolvable thread; zero matches or an
ambiguous match is an error, never a silent no-op or a batch resolve.
        """,
    )
    p.add_argument("resource_type", choices=["mr"], help="Resource type (only 'mr' is resolvable)")
    p.add_argument(
        "reference",
        type=str,
        help="MR reference (number, !number, or URL)",
    )
    p.add_argument(
        "--list",
        dest="list_only",
        action="store_true",
        help="List discussions with ids and resolution state, then exit",
    )
    p.add_argument(
        "--discussion",
        action="append",
        default=[],
        metavar="ID",
        help="Discussion id or unique prefix (can be repeated)",
    )
    p.add_argument(
        "--match",
        action="append",
        default=[],
        metavar="TEXT",
        help="Substring matched against a thread's first note (can be repeated)",
    )
    p.add_argument(
        "--unresolve",
        action="store_true",
        help="Reopen the selected threads instead of resolving them",
    )
    p.add_argument("--dry-run", action="store_true", help="Preview without changing anything")


def cmd_merge_dispatch(args) -> int:
    """Handle the 'merge' subcommand.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    config_path = Path(args.config) if args.config else None
    config = Config(config_path)

    if config.platform != "gitlab":
        logger.error("Error: 'merge' command is only supported for GitLab")
        return 1

    return cmd_merge(args, config)


def cmd_resolve(args) -> int:
    """Handle the 'resolve' subcommand.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    try:
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)

        if config.platform != "gitlab":
            logger.error("Error: 'resolve' command is only supported for GitLab")
            return 1

        handler = ResolveHandler(config, dry_run=args.dry_run)

        if args.list_only:
            # Silently ignoring selectors here would look like a filtered list.
            if args.discussion or args.match or args.unresolve:
                logger.error(
                    "Error: --list cannot be combined with --discussion/--match/--unresolve"
                )
                return 1
            return handler.list_discussions(args.reference)

        return handler.set_resolution(
            args.reference,
            args.discussion,
            args.match,
            resolved=not args.unresolve,
        )
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 1


def _add_timelog_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'timelog' subcommand: report (default) plus the 'add' write form."""
    p = subparsers.add_parser(
        "timelog",
        help="Report your own logged time, or log a new entry (GitLab only)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  timelog
  timelog 2026-08-05
  timelog 2026-08-05 --to 2026-08-12
  timelog add 478 2h
  timelog add "#478" "1h 30m" --date 2026-08-05
  timelog add "!235" 30m --dry-run

Quoting: quote a '#'- or '!'-prefixed TARGET as shown above — unquoted,
'#' truncates the command at a shell comment (bash/zsh) and '!' triggers
history expansion (interactive bash/zsh). A bare 478 needs no quoting.

Flag placement: --date and --dry-run must appear before TARGET, or after
both TARGET and DURATION — 'add TARGET --dry-run DURATION' is rejected by
argparse as an unrecognized trailing argument, naming DURATION as the
problem rather than the flag's position.

Negative durations (GitLab '/spend -Nd' corrections) need a '--' separator
before DURATION, e.g. 'timelog add 478 -- -30m' — a leading '-' otherwise
looks like an unrecognized flag to argparse.
        """,
    )
    p.add_argument(
        "date",
        type=str,
        nargs="?",
        default=None,
        metavar="DATE",
        help=(
            "Date to report, YYYY-MM-DD (default: today, local time); "
            "or the literal 'add' to log time (see TARGET/DURATION below)"
        ),
    )
    p.add_argument(
        "target",
        type=str,
        nargs="?",
        default=None,
        metavar="TARGET",
        help="'timelog add' only: issue/MR to log time against — N/#N (issue), !N (MR), or a URL",
    )
    p.add_argument(
        "duration",
        type=str,
        nargs="?",
        default=None,
        metavar="DURATION",
        help="'timelog add' only: GitLab duration syntax, e.g. '2h', '30m', '1h 30m'",
    )
    p.add_argument(
        "--to",
        type=str,
        default=None,
        metavar="YYYY-MM-DD",
        help="Report form only: end date for an inclusive range (default: same as 'date')",
    )
    p.add_argument(
        "--date",
        dest="log_date",
        type=str,
        default=None,
        metavar="YYYY-MM-DD",
        help="'timelog add' only: local date the time was spent (default: today)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="'timelog add' only: preview without posting, zero API calls",
    )


def _cmd_timelog_add(args) -> int:
    """Handle 'timelog add TARGET DURATION [--date D] [--dry-run]'.

    Args:
        args: Parsed command-line arguments (see _add_timelog_subparser).

    Returns:
        Exit code (0 for success, 1 for error).
    """
    if args.to is not None:
        logger.error("--to is not valid with 'timelog add'")
        return 1
    if not args.target or not args.duration:
        logger.error("timelog add requires TARGET and DURATION, e.g.: projctl timelog add 478 2h")
        return 1

    handler = TimelogHandler()
    handler.add(args.target, args.duration, args.log_date, dry_run=args.dry_run)
    return 0


def cmd_timelog(args) -> int:
    """Handle the 'timelog' subcommand: report (default), or 'timelog add' to log time.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    try:
        config_path = Path(args.config) if args.config else None
        config: Config | None
        try:
            config = Config(config_path)
        except FileNotFoundError:
            if config_path is not None:
                # An explicitly-named --config path that doesn't exist is
                # still a hard error — only the auto-search case below is
                # forgiving.
                raise
            # Neither form needs a config file to exist. report() needs no
            # default_group or project scope to resolve, and is GitLab-only
            # by nature; add() resolves project scope from the git remote
            # instead of config (see TimelogHandler.add()). The platform
            # gate below exists purely as a fast, friendly rejection; when
            # no config file exists anywhere in the search order, there is
            # nothing to gate on, and each form has its own host guard
            # (report()'s currentUser null check; add()'s git-remote check).
            # Treating "no config found" as a hard error here made the
            # command unusable in every directory with no user-wide config
            # file — including every GitLab repo without a local projctl.yaml.
            config = None

        if config is not None and config.platform != "gitlab":
            logger.error("Error: 'timelog' command is only supported for GitLab")
            return 1

        # "add" is not a valid YYYY-MM-DD date, so it can't collide with a
        # real report date — reusing the existing DATE positional as the
        # dispatch sentinel (rather than a dedicated subcommand) is what
        # lets a single 'timelog' subparser serve both forms without a
        # nested sub-subparser.
        if args.date == "add":
            return _cmd_timelog_add(args)

        if args.target is not None or args.duration is not None:
            # argparse's left-to-right nargs='?' filling for date/target/
            # duration always populates target before duration, so duration
            # can never be the sole extra value when date != "add" — the
            # else arm is defensive against a future parser change, not
            # reachable today.
            extra = args.target if args.target is not None else args.duration
            logger.error("Unrecognized extra argument for 'timelog': %r", extra)
            return 1
        if args.log_date is not None or args.dry_run:
            logger.error("--date and --dry-run are only valid with 'timelog add'")
            return 1

        handler = TimelogHandler()
        handler.report(args.date, args.to)
        return 0
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 1


def _add_activity_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'activity' subcommand."""
    p = subparsers.add_parser(
        "activity",
        help="Report which issues/MRs show local evidence of work on a date (offline)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  activity
  activity 2026-08-05
  activity --json
  activity --all
  activity --all --json --hours 6 2026-12-15

Plain form is purely local — no GitLab API, no network, no config. Four evidence
sources, each reported when it fires (an issue can show up more than
once): the reflog ('commit:'/'commit (amend):' entries carrying
'Ref #<N>'); files modified on the date on a branch named
'<type>/<N>-<slug>' (only consulted when the reflog attributes no
issue); files under an issue folder modified on the date, in either
the 3-layer planning/**/issues/<N>-<slug>/ or the single-issue 2-layer
planning/<goal>/<N>-<slug>/ shape — attribution keys on the component
directly inside the goal folder, so a step folder one level deeper is
never read as an issue; and planning/**/reviews/MR<N>-review.yaml
modified on the date.

--all reports the parent directory's git repositories instead, merged into
one row per GitLab project and issue/MR, together with the time already
logged on the date and the shortfall against --hours. It reads glab's host
list and each listed host's GraphQL API, so it needs glab and a network.
Exit 0: complete; 1: report printed but a repository or host failed;
2: no report.

--verbose is a top-level flag, not an 'activity' option: use
'projctl --verbose activity', not 'projctl activity --verbose'.
        """,
    )
    p.add_argument(
        "date",
        type=str,
        nargs="?",
        default=None,
        metavar="DATE",
        help="Date to report, YYYY-MM-DD (default: today, local time)",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of a human-readable table",
    )
    p.add_argument(
        "--all",
        action="store_true",
        help="Report every git repository in the parent directory, with logged time and shortfall",
    )
    p.add_argument(
        "--hours",
        type=_hours_arg,
        default=None,
        metavar="H",
        help=f"Hours in the working day, 0 < H <= 24 (default: {DEFAULT_HOURS:g}); requires --all",
    )


def _hours_arg(value: str) -> float:
    """Argparse type for --hours: a number in (0, 24]."""
    try:
        return validate_hours(float(value))
    except ValueError as err:
        raise argparse.ArgumentTypeError(str(err)) from err


def _cmd_activity_all(args) -> int:
    """Run 'activity --all': 0 complete, 1 report printed with failures, 2 no report."""
    try:
        report = ActivityAllHandler().run(args.date, args.hours or DEFAULT_HOURS)
    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 2
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        report.print_table()
    return 0 if report.complete else 1


def cmd_activity(args) -> int:
    """Handle the 'activity' subcommand.

    Purely local git, so unlike most other subcommands this never touches
    Config — there is no platform to gate on and no default_group to
    resolve (see ActivityHandler's module docstring).

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error; with --all, 2 when no report
        could be built).
    """
    if args.all:
        return _cmd_activity_all(args)
    if args.hours is not None:
        logger.error("Error: --hours requires --all")
        return 2
    try:
        handler = ActivityHandler()
        activity_report = handler.report(args.date)
        if args.json:
            print(json.dumps(activity_report.to_dict(), indent=2))
        else:
            activity_report.print_table()
        return 0
    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 1


def _add_planning_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'planning' subcommand with status/verify sub-subcommands."""
    p = subparsers.add_parser(
        "planning",
        help="Read and verify the planning/ tree's workflow state (offline, read-only)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  planning verify
  planning status
  planning status --all --json

Both commands read the planning directory at the main checkout's root and write nothing;
git is the only subprocess and no config file is needed. 'status' reports one
item per entry of the '## Active' section of the progress file, or every
issue folder with --all, after running the same validation as 'verify'.

Exit 0: every record valid. Exit 1: a record is malformed; every finding is
printed ('status' on stderr, 'verify' on stdout) with the fix to make, and
'status' prints no report. Exit 2: could not read (usage error, git missing,
outside a git work tree, no planning/ directory, an unreadable path, or
'git status' failing).
        """,
    )
    sub = p.add_subparsers(dest="planning_command", required=True)
    status_p = sub.add_parser(
        "status",
        help="Report the workflow state of the in-flight work",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    status_p.add_argument(
        "--all", action="store_true", help="Report every issue folder, not only Active entries"
    )
    status_p.add_argument(
        "--json", action="store_true", help="Emit one JSON object instead of a table"
    )
    sub.add_parser(
        "verify",
        help="List every malformed planning record with the fix to make",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )


def cmd_planning(args) -> int:
    """Handle the 'planning' subcommand: 0 valid, 1 malformed record, 2 could not read."""
    handler = PlanningStatusHandler()
    verifying = args.planning_command == "verify"
    try:
        if verifying:
            validation = handler.verify()
            print(f"planning valid: {len(validation.items)} folders validated")
            return 0
        report = handler.report(SCOPE_ALL if args.all else SCOPE_ACTIVE)
    except PlanningRecordError as err:
        print(err.render(), file=sys.stdout if verifying else sys.stderr)
        return 1
    except PlatformError as err:
        logger.error("Error: %s", err)
        return 2
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        report.print_table()
    return 0


def _add_ci_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'ci' subcommand group."""
    p = subparsers.add_parser(
        "ci",
        help="CI configuration operations",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  ci lint
  ci lint path/to/.gitlab-ci.yml
  ci lint --dry-run --ref master
  ci run
  ci run --branch feature/my-branch
  ci run --branch master --variable RUN_SLOW_TESTS=true --wait

lint validates against the GitLab server-side linter, which is the only
authority on CI schema. A file can parse as valid YAML and still be
rejected:

  script:
    - echo "Version: $TAG"

parses as a list holding a mapping ({'echo "Version': '$TAG"'}) rather
than a list of strings, which the schema refuses. A local YAML parse
sees nothing wrong, so it cannot catch that class of error.

lint exit codes: 0 valid, 1 rejected by GitLab, 2 could not be checked.
Note lint's --dry-run is glab's flag — it asks GitLab to simulate
pipeline creation, and does NOT mean "skip API calls" as it does
elsewhere in projctl.

run creates a pipeline and, with --wait, polls it to a terminal status.
Its exit codes are 0 created (and succeeded, under --wait), 1 created
but did not succeed, 2 could not be created at all. Its --dry-run is
projctl's usual one: report the pipeline that would be created and make
no API call.
        """,
    )
    sub = p.add_subparsers(dest="ci_command", required=True, help="CI operations")

    lint_p = sub.add_parser("lint", help="Validate a GitLab CI configuration")
    lint_p.add_argument(
        "path",
        type=str,
        nargs="?",
        default=None,
        metavar="PATH",
        help="CI file to validate (default: .gitlab-ci.yml)",
    )
    lint_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Also simulate pipeline creation, not just schema validation",
    )
    lint_p.add_argument(
        "--ref",
        type=str,
        default=None,
        help="Branch or tag to use as the simulation context (requires --dry-run)",
    )

    run_p = sub.add_parser("run", help="Create a pipeline for a branch")
    run_p.add_argument(
        "--branch",
        type=str,
        default=None,
        help="Branch or tag to run against (default: the checked-out branch)",
    )
    run_p.add_argument(
        "--variable",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="Pipeline variable (can be repeated)",
    )
    run_p.add_argument(
        "--wait",
        action="store_true",
        help="Poll until the pipeline reaches a terminal status; exit 1 unless it succeeded",
    )
    run_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Report the pipeline that would be created, without creating it",
    )


def cmd_ci(args) -> int:
    """Handle the 'ci' subcommand.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code: 0 when the configuration is valid, 1 when GitLab rejects
        it, 2 when the check could not be performed at all (unusable flags, a
        missing file, or a glab failure such as an expired token). The last
        two are kept apart because scripts branch on this value, and "I could
        not check" must never read as "your configuration is broken".
    """
    if args.ci_command == "run":
        return cmd_ci_run(args)

    if args.ci_command != "lint":
        logger.error("Unknown ci subcommand: %s", args.ci_command)
        return 2

    try:
        handler = CiLintHandler(simulate=args.dry_run)
        return 0 if handler.lint(path=args.path, ref=args.ref) else 1
    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 2


def _add_labels_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'labels' subcommand."""
    subparsers.add_parser(
        "labels",
        help="Display configured labels from the project config",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )


def cmd_labels(args) -> int:
    """Handle the 'labels' subcommand.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    try:
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)
        LabelsHandler(config).print_labels()
        return 0
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except (PlatformError, ValueError) as err:
        logger.error("Error: %s", err)
        return 1


def cmd_artifacts(args) -> int:
    """Handle the 'artifacts' subcommand — download GitLab CI job artifacts.

    With --path, fetches that single file out of the job's archive. Without it,
    downloads the whole archive and extracts it, since a caller who does not
    know the archive's layout cannot name a path inside it.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    try:
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)
        handler = ArtifactsHandler(config)
        dest_dir = Path(args.dest) if args.dest else Path.cwd()

        if args.path:
            payload = handler.fetch_artifact_file(args.job_id, args.path)
            # Mirror the archive's own layout under dest_dir rather than
            # flattening to a basename: two artifacts can share a basename
            # across directories, and flattening would silently overwrite.
            out_file = dest_dir / args.path
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_bytes(payload)
            print(f"✓ Wrote {len(payload)} bytes to {out_file}")
            return 0

        archive = handler.download_archive(args.job_id, dest_dir)
        members = ArtifactsHandler.extract_archive(archive, dest_dir)
        print(f"✓ Extracted {len(members)} file(s) from job #{args.job_id} into {dest_dir}")
        return 0
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except (PlatformError, ValueError, OSError) as err:
        logger.error("Error: %s", err)
        return 1


def _add_artifacts_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'artifacts' subcommand."""
    p = subparsers.add_parser(
        "artifacts",
        help="Download GitLab CI job artifacts",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--job-id", type=int, required=True, help="GitLab CI job ID")
    p.add_argument(
        "--path",
        type=str,
        help="Path of a single file inside the archive; omit to download and extract everything",
    )
    p.add_argument("--dest", type=str, help="Directory to write into (default: current directory)")


def _add_pipeline_debug_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'pipeline-debug' subcommand."""
    p = subparsers.add_parser(
        "pipeline-debug",
        help="Debug pipeline jobs (failed ones by default; any job with --job-name)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--branch", type=str, help="Branch name (default: current git branch)")
    # Exclusive because --job-id skips pipeline discovery entirely: honouring both would
    # mean printing one job while the user named another, with nothing to say so.
    selector = p.add_mutually_exclusive_group()
    selector.add_argument(
        "--job-id",
        type=int,
        help="Job ID to fetch logs from directly, bypassing branch/pipeline discovery.",
    )
    selector.add_argument(
        "--job-name",
        type=str,
        help=(
            "Job name to fetch logs from, whatever its status. Reaches a job that "
            "passed, which --branch (failed jobs only) cannot."
        ),
    )


def cmd_create_mr_dispatch(args) -> int:
    """Handle the 'create-mr' subcommand, dispatching to the correct platform handler.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    try:
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1

    if config.platform == "github":
        return cmd_create_pr(args, config)
    return cmd_create_mr(args, config)


def _add_config_subparser(subparsers: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Register the 'config' subcommand."""
    subparsers.add_parser(
        "config",
        help="Show the active config file path and its assembled contents",
        description=(
            "Resolve and display the active projctl configuration.\n\n"
            "WARNING: Prints the full config file contents. "
            "Do not share this output if your config contains secrets."
        ),
    )


def cmd_config(args: argparse.Namespace) -> int:
    """Print the resolved config file path and its assembled contents."""
    try:
        config_path = Path(args.config) if args.config else None
        config = Config(config_path)
    except FileNotFoundError as err:
        logger.error(str(err))
        return 1
    except yaml.YAMLError as err:
        logger.error("Config file contains invalid YAML: %s", err)
        return 1

    print(f"Config file: {config.loaded_config_path}")
    print(f"Platform:    {config.platform}")
    print()
    print("Assembled config:")
    print(yaml.dump(config.config_data, default_flow_style=False, sort_keys=False), end="")
    return 0


def _add_guard_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the 'guard' subcommand."""
    p = subparsers.add_parser(
        "guard",
        help="Keep proprietary identifiers and secrets out of public repositories",
        description=(
            "Exit codes: 0 clean or off, 1 a finding, 2 could not scan. A repository is guarded "
            "unless its project config sets is_public: false."
        ),
    )
    sub = p.add_subparsers(dest="guard_command", required=True)
    sub.add_parser("scan", help="Sweep tracked and untracked files of the work tree")
    hook = sub.add_parser("hook", help="Run one git hook's check")
    hook.add_argument("hook_name", choices=HOOK_NAMES)
    hook.add_argument("hook_args", nargs="*", help="Arguments git passes to the hook")
    install = sub.add_parser("install", help="Install the hook shims into this repository")
    install.add_argument("--dry-run", action="store_true", help="Print every write, do none")


def cmd_guard(args) -> int:
    """Handle the 'guard' subcommand; 0 clean or off, 1 finding, 2 could not scan."""
    if args.guard_command == "install":
        return GuardInstaller(dry_run=args.dry_run).install()

    handler = GuardHandler()
    if args.guard_command == "scan":
        return handler.scan()
    if args.hook_name == "pre-commit":
        return handler.pre_commit()
    if args.hook_name == "pre-push":
        return handler.pre_push(sys.stdin.buffer.read().decode("utf-8", errors="replace"))
    if not args.hook_args:
        logger.error("commit-msg: the message file argument is missing")
        return 2
    return handler.commit_msg(Path(args.hook_args[0]))


def _register_subparsers(subparsers: argparse._SubParsersAction) -> None:
    """Register every subcommand on the parser."""
    _add_create_subparser(subparsers)
    _add_load_subparser(subparsers)
    _add_search_subparser(subparsers)
    _add_comment_subparser(subparsers)
    _add_create_mr_subparser(subparsers)
    _add_sync_subparser(subparsers)
    _add_update_subparser(subparsers)
    _add_pipeline_debug_subparser(subparsers)
    _add_artifacts_subparser(subparsers)
    _add_wiki_subparser(subparsers)
    _add_note_subparser(subparsers)
    _add_history_subparser(subparsers)
    _add_merge_subparser(subparsers)
    _add_resolve_subparser(subparsers)
    _add_timelog_subparser(subparsers)
    _add_activity_subparser(subparsers)
    _add_planning_subparser(subparsers)
    _add_ci_subparser(subparsers)
    _add_labels_subparser(subparsers)
    _add_config_subparser(subparsers)
    _add_guard_subparser(subparsers)


def main(argv: list[str] | None = None) -> int:
    """Main entry point for the script.

    Args:
        argv: Argument list for testing. When None, sys.argv is used.

    Returns:
        Exit code (0 for success, 1 for error).
    """
    claude_md_path = (Path(__file__).parent / "CLAUDE.md").resolve()

    _search_summary_lines = ["  1. --config <path>  (explicit override)"]
    _found_config = find_config_file()
    _active_config_path = _found_config.resolve() if _found_config else None
    for _i, (_path, _label) in enumerate(config_search_paths(), 2):
        if _path == _found_config:
            _status = "← active"
        elif _path.exists():
            _status = "(found, not used)"
        else:
            _status = "not found"
        _search_summary_lines.append(f"  {_i}. {_label}  {_status}")
    _search_summary = "\n".join(_search_summary_lines)
    _active_line = (
        f"  Active: {_active_config_path}"
        if _active_config_path
        else "  Active: none found (run from a directory with projctl.yaml, or use --config)"
    )

    parser = argparse.ArgumentParser(
        description="GitLab Epic and Issue management tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Config search order (first found wins):
{_search_summary}
{_active_line}

Examples:
  %(prog)s create epic_definition.yaml
  %(prog)s load 113
  %(prog)s load &21
  %(prog)s search issues "streaming"
  %(prog)s search epics --label "Iteration::1"
  %(prog)s search docs "cross toolchain sysroot"
  %(prog)s comment planning/reviews/MR134-review.yaml
  %(prog)s create-mr --title "Add feature X" --draft
  %(prog)s sync push
  %(prog)s sync status
  %(prog)s update issue 231 --title "New title"
  %(prog)s note issue 340 --body "Closing as false-positive."
  %(prog)s note epic &70 --body "Closed: different approach."
  %(prog)s timelog 2026-08-05 --to 2026-08-12
  %(prog)s timelog add 478 2h
  %(prog)s activity
  %(prog)s activity 2026-08-05 --json
  %(prog)s activity --all --json
  %(prog)s planning verify
  %(prog)s planning status --all --json
  %(prog)s pipeline-debug
  %(prog)s pipeline-debug --job-name ota-e2e
  %(prog)s artifacts --job-id 12345 --path .build-12345/server.stdout
  %(prog)s ci lint
  %(prog)s config

Documentation:
  {claude_md_path}
        """,
    )

    parser.add_argument("--verbose", action="store_true", help="Enable verbose logging")
    parser.add_argument(
        "--config",
        type=str,
        help="Path to config file (overrides automatic search order)",
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")
    _register_subparsers(subparsers)

    args = parser.parse_args(argv)

    if args.verbose:
        # Configure root logger so handler-level loggers (e.g. projctl.handlers.sync)
        # also surface debug/info output under --verbose, not just this module's logger.
        logging.basicConfig(level=logging.DEBUG, format="%(levelname)s: %(message)s")
    else:
        logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

    if not args.command:
        parser.print_help()
        return 1

    commands = {
        "create": cmd_create,
        "load": cmd_load,
        "search": cmd_search,
        "comment": cmd_comment,
        "create-mr": cmd_create_mr_dispatch,
        "sync": cmd_sync,
        "update": cmd_update,
        "pipeline-debug": cmd_pipeline_debug,
        "artifacts": cmd_artifacts,
        "wiki": cmd_wiki,
        "note": cmd_note,
        "history": cmd_history,
        "merge": cmd_merge_dispatch,
        "resolve": cmd_resolve,
        "timelog": cmd_timelog,
        "activity": cmd_activity,
        "planning": cmd_planning,
        "ci": cmd_ci,
        "labels": cmd_labels,
        "config": cmd_config,
        "guard": cmd_guard,
    }

    try:
        cmd_handler = commands.get(args.command)
        if cmd_handler:
            return cmd_handler(args)
        parser.print_help()
        return 1
    except KeyboardInterrupt:
        logger.info("\nOperation cancelled by user")
        return 130
