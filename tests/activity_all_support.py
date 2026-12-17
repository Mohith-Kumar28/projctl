"""Shared helpers for the multi-repository activity tests: a scripted glab and real-git builders."""

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import pytest

from projctl.exceptions import PlatformError

Identity = Optional[Tuple[str, Optional[str]]]


def git(repo: Path, *args: str) -> None:
    """Run git in `repo` with a fixed committer identity."""
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def make_repo(path: Path, origin: Optional[str] = None, commits: Tuple[str, ...] = ()) -> Path:
    """Create a repository with a throwaway first commit, then one commit per subject.

    The first commit is a "commit (initial)" reflog entry, which the scanner
    deliberately ignores, so the given subjects are the only evidence.
    """
    path.mkdir(parents=True)
    git(path, "init", "-q")
    if origin:
        git(path, "remote", "add", "origin", origin)
    for subject in ("init", *commits):
        git(path, "commit", "-q", "--allow-empty", "-m", subject)
    return path


def timelog_node(
    project: str, iid: Optional[int], seconds: Any, kind: str = "issue"
) -> Dict[str, Any]:
    """Build one GraphQL timelog node; `iid` None makes it project-level."""
    node: Dict[str, Any] = {
        "spentAt": "2026-01-01T09:00:00Z",
        "timeSpent": seconds,
        "issue": None,
        "mergeRequest": None,
        "project": {"name": project.rsplit("/", 1)[-1], "fullPath": project},
    }
    if iid is not None:
        node["issue" if kind == "issue" else "mergeRequest"] = {"iid": str(iid), "title": "t"}
    return node


@dataclass
class FakeGlab:
    """A scripted glab covering the host list, default host, identity and timelog calls."""

    hosts: Dict[str, str] = field(default_factory=dict)
    identities: Dict[str, Union[Identity, Exception]] = field(default_factory=dict)
    entries: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    entry_errors: Dict[str, Exception] = field(default_factory=dict)
    identity_payloads: Dict[str, Any] = field(default_factory=dict)
    paging_fault: Tuple[str, ...] = ()
    default_host: str = "gitlab.example.com"
    default_host_fails: bool = False
    status_stdout: Optional[str] = None
    calls: List[List[str]] = field(default_factory=list)

    def with_user(
        self, host: str, username: str = "alice", web_url: Optional[str] = None
    ) -> "FakeGlab":
        """Register `host` as a config-file token host whose token authenticates `username`."""
        self.hosts[host] = "config_file"
        self.identities[host] = (username, web_url or f"https://{host}/{username}")
        return self

    def status(self, cmd: List[str]) -> Tuple[int, str, str]:
        """Stand in for run_glab_command_status."""
        self.calls.append(cmd)
        if cmd[:2] == ["config", "get"]:
            return (1, "", "boom") if self.default_host_fails else (0, self.default_host + "\n", "")
        if self.status_stdout is not None:
            return 1, self.status_stdout, ""
        listing = [{"host": h, "token_source": src} for h, src in self.hosts.items()]
        return 1, json.dumps({"hosts": listing}), ""

    def command(self, cmd: List[str]) -> str:
        """Stand in for run_glab_command on graphql calls."""
        self.calls.append(cmd)
        host = cmd[cmd.index("--hostname") + 1] if "--hostname" in cmd else ""
        query = next(arg for arg in cmd if arg.startswith("query="))
        if "currentUser" in query:
            return self._identity(host)
        if host in self.entry_errors:
            raise self.entry_errors[host]
        connection: Dict[str, Any] = {
            "totalSpentTime": "0",
            "pageInfo": {"hasNextPage": host in self.paging_fault, "endCursor": None},
            "nodes": self.entries.get(host, []),
        }
        return json.dumps({"data": {"timelogs": connection}})

    def _identity(self, host: str) -> str:
        if host in self.identity_payloads:
            return json.dumps({"data": {"currentUser": self.identity_payloads[host]}})
        outcome = self.identities.get(host)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is None:
            return json.dumps({"data": {"currentUser": None}})
        username, web_url = outcome
        user: Dict[str, Any] = {"username": username}
        if web_url is not None:
            user["webUrl"] = web_url
        return json.dumps({"data": {"currentUser": user}})

    def install(self, monkeypatch: pytest.MonkeyPatch) -> "FakeGlab":
        """Route both composed handlers' glab calls to this fake."""
        monkeypatch.setattr("projctl.handlers.activity_all.run_glab_command_status", self.status)
        monkeypatch.setattr("projctl.handlers.timelog.run_glab_command", self.command)
        return self

    def hostnames_used(self) -> List[str]:
        """Return the --hostname value of every graphql call, in order."""
        return [c[c.index("--hostname") + 1] for c in self.calls if "--hostname" in c]


def failing(message: str = "glab: exit 1") -> PlatformError:
    """Build the error a failing glab call raises."""
    return PlatformError(message)
