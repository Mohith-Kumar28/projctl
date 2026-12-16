"""Every posting command, on each platform, checked before anything reaches glab or gh."""

from pathlib import Path
from typing import Callable, Dict, List, Tuple

import pytest
import yaml

from projctl.utils.outbound_guard import OutboundBlocked, check_outbound
from tests.guard_harness import TERM_CLIENT, TERM_FRENCH, TERM_PHRASE, Sandbox

pytestmark = pytest.mark.integration

GITLAB = (
    "platform: gitlab\ngitlab:\n  default_group: g/p\n  labels:\n    default: []\n"
    "common:\n  issue_template:\n    required_sections: []\n    required_fields: []\n"
    "  mr_template:\n    required_sections: []\n"
)
GITHUB = (
    "platform: github\ngithub:\n  repo: o/r\n"
    "common:\n  issue_template:\n    required_sections: []\n"
    "  mr_template:\n    required_sections: []\n"
)

CASES = [
    (platform, command)
    for command in ("create", "create-mr", "update")
    for platform in ("gitlab", "github")
] + [("gitlab", command) for command in ("comment", "note", "wiki-create", "wiki-update")]


def _arguments(sandbox: Sandbox, repo: Path, command: str, text: str) -> List[str]:
    if command == "create":
        path = sandbox.write(
            repo,
            "epic.yaml",
            f"epic:\n  id: 1\nissues:\n  - title: {text}\n    description: d\n",
        )
        return ["create", str(path)]
    if command == "create-mr":
        return ["create-mr", "--title", "t", "--description", text]
    if command == "update":
        return ["update", "issue", "1", "--title", text]
    if command == "comment":
        path = sandbox.write(
            repo, "review.yaml", f"replies:\n  - discussion_id: abc\n    body: {text}\n"
        )
        return ["comment", str(path), "--mr", "1"]
    if command == "note":
        return ["note", "issue", "1", "--body", text]
    content = sandbox.write(repo, "page.md", f"{text}\n")
    if command == "wiki-create":
        return ["wiki", "create", "Page", "--content", str(content)]
    return ["wiki", "update", "page", "--content", str(content)]


@pytest.fixture(name="repo")
def repo_fixture(sandbox: Sandbox) -> Path:
    sandbox.denylist(TERM_CLIENT)
    repo = sandbox.init_repo()
    sandbox.git(repo, "remote", "add", "origin", "https://gitlab.example.com/g/p.git")
    for tool in ("glab", "gh"):
        sandbox.write_executable(
            sandbox.bin / tool,
            f'#!/bin/sh\necho "{tool} $*" >> "{sandbox.root}/calls"\necho "{{}}"\n',
        )
    return repo


def _calls(sandbox: Sandbox) -> str:
    log = sandbox.root / "calls"
    return log.read_text(encoding="utf-8") if log.exists() else ""


def _configure(sandbox: Sandbox, repo: Path, platform: str, extra: str = "") -> None:
    sandbox.write(repo, "projctl.yaml", (GITLAB if platform == "gitlab" else GITHUB) + extra)


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "live"])
@pytest.mark.parametrize("platform, command", CASES)
def test_a_term_is_refused_before_any_api_call(
    sandbox: Sandbox, repo: Path, platform: str, command: str, dry_run: bool
) -> None:
    _configure(sandbox, repo, platform)
    args = _arguments(sandbox, repo, command, f"about {TERM_CLIENT}")

    result = sandbox.projctl(repo, *args, *(["--dry-run"] if dry_run else []))

    assert result.returncode == 1, result.stdout + result.stderr
    assert "proprietary identifiers found" in result.stderr
    assert "is_public: false" in result.stderr
    assert "Nothing was posted" in result.stderr
    assert not _calls(sandbox)


@pytest.mark.parametrize("platform, command", CASES)
def test_an_opted_out_repository_posts_as_before_with_one_notice(
    sandbox: Sandbox, repo: Path, platform: str, command: str
) -> None:
    _configure(sandbox, repo, platform, "is_public: false\n")
    args = _arguments(sandbox, repo, command, f"about {TERM_CLIENT}")

    result = sandbox.projctl(repo, *args, "--dry-run")

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr.count("projctl guard: off") == 1
    assert str(repo / "projctl.yaml") in result.stderr
    assert "proprietary" not in result.stderr


@pytest.mark.parametrize("platform, command", CASES)
def test_a_could_not_scan_cause_exits_1_without_a_traceback(
    sandbox: Sandbox, repo: Path, platform: str, command: str
) -> None:
    _configure(sandbox, repo, platform)
    sandbox.denylist_path.chmod(0o644)
    args = _arguments(sandbox, repo, command, "harmless")

    result = sandbox.projctl(repo, *args)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "could not scan" in result.stderr
    assert "Traceback" not in result.stderr
    assert not _calls(sandbox)


@pytest.mark.parametrize("command", ["comment", "note", "wiki-create"])
def test_a_clean_post_reaches_the_forge_and_stays_quiet_without_a_denylist(
    sandbox: Sandbox, repo: Path, command: str
) -> None:
    _configure(sandbox, repo, "gitlab")
    sandbox.denylist_path.unlink()
    args = _arguments(sandbox, repo, command, "harmless")

    result = sandbox.projctl(repo, *args)

    assert _calls(sandbox).startswith("glab"), result.stderr
    assert "denylist" not in result.stderr


def test_create_mr_with_fill_still_checks_a_given_title(sandbox: Sandbox, repo: Path) -> None:
    _configure(sandbox, repo, "gitlab")

    result = sandbox.projctl(repo, "create-mr", "--fill", "--title", TERM_CLIENT)

    assert result.returncode == 1
    assert not _calls(sandbox)


_ESCAPED = 'title: "zorb\\x6catt"'
_DUMPED = yaml.safe_dump({"title": TERM_FRENCH}).strip()
_FOLDED = "title: " + TERM_PHRASE.replace(" ", "\n      ", 1)


@pytest.mark.parametrize("command", ["create", "comment"])
@pytest.mark.parametrize(
    "scalar", [_ESCAPED, _DUMPED, _FOLDED], ids=["hex-escape", "dumped-non-ascii", "folded"]
)
def test_a_term_spelled_only_in_the_parsed_yaml_is_refused(
    sandbox: Sandbox, repo: Path, command: str, scalar: str
) -> None:
    sandbox.denylist(TERM_CLIENT, TERM_FRENCH, TERM_PHRASE)
    _configure(sandbox, repo, "gitlab")
    if command == "create":
        body = f"epic:\n  id: 1\nissues:\n  - {scalar}\n    description: d\n"
        args = ["create", str(sandbox.write(repo, "epic.yaml", body))]
    else:
        body = f"findings:\n  - {scalar}\n    severity: Low\n    description: d\n"
        args = ["comment", str(sandbox.write(repo, "review.yaml", body)), "--mr", "1"]

    result = sandbox.projctl(repo, *args)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "proprietary identifiers found" in result.stderr
    assert not _calls(sandbox)


def _bad_config(sandbox: Sandbox, repo: Path) -> Tuple[Dict[str, str], str]:
    _configure(sandbox, repo, "gitlab", 'is_public: "false"\n')
    return {}, "is_public must be true or false"


def _missing_plugin(sandbox: Sandbox, repo: Path) -> Tuple[Dict[str, str], str]:
    _configure(sandbox, repo, "gitlab")
    site = sandbox.write(
        sandbox.root,
        "site/sitecustomize.py",
        "from detect_secrets.core.plugins import util\n"
        "real = util.get_mapping_from_secret_type_to_class\n"
        "util.get_mapping_from_secret_type_to_class = lambda: {\n"
        "    k: v for k, v in real().items() if v.__name__ != 'SlackDetector'\n"
        "}\n",
    )
    return {"PYTHONPATH": str(site.parent)}, "missing plugin(s): SlackDetector"


@pytest.mark.parametrize("fault", [_bad_config, _missing_plugin])
def test_a_could_not_scan_cause_stops_both_a_hook_and_a_posting_command(
    sandbox: Sandbox, repo: Path, fault: Callable
) -> None:
    env, message = fault(sandbox, repo)
    sandbox.stage(repo, "a.py", "a = 1\n")

    hook = sandbox.projctl(repo, "guard", "hook", "pre-commit", env=env)
    post = sandbox.projctl(repo, "note", "issue", "1", "--body", "harmless", env=env)

    assert (hook.returncode, post.returncode) == (2, 1), hook.stderr + post.stderr
    assert message in hook.stderr
    assert message in post.stderr
    assert not _calls(sandbox)


class TestCheckOutbound:
    def test_nothing_to_send_resolves_nothing(self, tmp_path: Path) -> None:
        check_outbound({"--title": None, "file": tmp_path / "absent"})

    def test_an_unexpected_fault_becomes_a_refusal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom() -> None:
            raise RuntimeError("boom")

        monkeypatch.setattr("projctl.utils.outbound_guard.resolve_guard_state", boom)

        with pytest.raises(OutboundBlocked, match="boom"):
            check_outbound({"--body": "x"})

    def test_a_finding_raises_a_value_error(
        self, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sandbox.denylist(TERM_CLIENT)
        monkeypatch.setenv("HOME", str(sandbox.home))

        with pytest.raises(ValueError, match="proprietary identifiers found"):
            check_outbound({"--body": TERM_CLIENT})
