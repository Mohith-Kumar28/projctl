"""Tests for projctl.handlers.activity_all (discovery, gate, host list, merge, matching, shortfall)."""

import json
import logging
import math
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from projctl.cli import main
from projctl.exceptions import PlatformError
from projctl.handlers import activity_all
from projctl.handlers.activity_all import (
    EVIDENCE_FIELDS,
    INSTANCE_FIELDS,
    LOGGED_FIELDS,
    REPORT_FIELDS,
    REPOSITORY_FIELDS,
    TARGET_FIELDS,
    UNATTRIBUTED_FIELDS,
    WITHOUT_EVIDENCE_FIELDS,
    ActivityAllHandler,
    _classify_origin,
    validate_hours,
)
from tests.activity_all_support import FakeGlab, failing, git, make_repo, timelog_node

HOST = "gitlab.example.com"
TODAY = date.today().isoformat()
ORIGIN = f"https://{HOST}/group/alpha.git"


@pytest.fixture(name="glab")
def glab_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeGlab:
    return FakeGlab().with_user(HOST).install(monkeypatch)


@pytest.fixture(name="parent")
def parent_fixture(tmp_path: Path) -> Path:
    root = tmp_path / "parent"
    root.mkdir()
    return root


def _run(anchor: Path, hours: float = 8.0):
    return ActivityAllHandler(cwd=anchor).run(TODAY, hours)


def _cli(
    anchor: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> Tuple[int, Dict[str, Any]]:
    monkeypatch.chdir(anchor)
    code = main(["activity", "--all", "--json", TODAY])
    return code, json.loads(capsys.readouterr().out)


class TestDiscovery:
    def test_children_are_scanned_in_name_order_and_children_without_git_are_skipped(
        self, parent: Path, glab: FakeGlab, caplog: pytest.LogCaptureFixture
    ) -> None:
        make_repo(parent / "zeta", ORIGIN)
        make_repo(parent / "alpha", ORIGIN)
        (parent / "docs").mkdir()
        (parent / "file.txt").write_text("x", encoding="utf-8")
        caplog.set_level(logging.DEBUG)

        report = _run(parent / "alpha")

        assert [r.name for r in report.repositories] == ["alpha", "zeta"]
        assert "skipping docs" in caplog.text

    def test_a_git_file_counts_as_a_repository(self, parent: Path, glab: FakeGlab) -> None:
        alpha = make_repo(parent / "alpha", ORIGIN)
        git(alpha, "worktree", "add", "-q", str(parent / "alpha-wt"), "-b", "side")

        report = _run(alpha)

        assert [r.name for r in report.repositories] == ["alpha", "alpha-wt"]

    def test_a_symlink_to_a_sibling_is_scanned_once_under_the_first_name(
        self, parent: Path, glab: FakeGlab
    ) -> None:
        make_repo(parent / "alpha", ORIGIN)
        (parent / "alpha-link").symlink_to(parent / "alpha")

        report = _run(parent / "alpha")

        assert [r.name for r in report.repositories] == ["alpha"]

    def test_run_from_a_linked_worktree_uses_the_main_checkouts_parent(
        self, parent: Path, glab: FakeGlab
    ) -> None:
        alpha = make_repo(parent / "alpha", ORIGIN)
        git(alpha, "worktree", "add", "-q", str(parent / "alpha-wt"), "-b", "side")

        report = _run(parent / "alpha-wt")

        assert report.root == str(parent)


class TestClassification:
    @pytest.mark.parametrize(
        "origin,reason",
        [
            ("/srv/git/alpha.git", "local-path"),
            ("../alpha", "local-path"),
            ("file:///srv/git/alpha.git", "local-path"),
            ("ssh://git@gitlab.example.com/group/alpha.git", "unsupported-scheme"),
            ("git://gitlab.example.com/group/alpha.git", "unsupported-scheme"),
            (
                "https://user:token@gitlab.example.com/group/alpha.git",  # pragma: allowlist secret
                "credentials-in-url",
            ),
            ("https://user@gitlab.example.com/group/alpha.git", "credentials-in-url"),
            ("https://gitlab.example.com", "unparseable"),
            ("https://gitlab.example.com/", "unparseable"),
            ("https:///group/alpha.git", "unparseable"),
            ("git@gitlab.example.com:", "local-path"),
            ("https://gitlab.example.com/group/alpha.git?x=1", "unparseable"),
            ("https://gitlab.example.com/group/alpha.git#frag", "unparseable"),
            (
                "user:pass@gitlab.example.com:group/alpha.git",  # pragma: allowlist secret
                "credentials-in-url",
            ),
        ],
    )
    def test_origin_outside_the_loggable_forms_yields_its_reason_code(
        self, origin: str, reason: str
    ) -> None:
        assert _classify_origin(origin) == (None, reason)

    @pytest.mark.parametrize(
        "origin,expected",
        [
            (
                "https://Gitlab.Example.com/group/sub/alpha.git",
                ("gitlab.example.com", "group/sub/alpha"),
            ),
            (
                "http://gitlab.example.com:8080/group/alpha",
                ("gitlab.example.com:8080", "group/alpha"),
            ),
            ("git@gitlab.example.com:group/alpha.git", ("gitlab.example.com", "group/alpha")),
            (
                "HTTPS://GitLab.Example.com/group/alpha.git",
                ("gitlab.example.com", "group/alpha"),
            ),
            ("https://gitlab.example.com/group/alpha/", ("gitlab.example.com", "group/alpha")),
        ],
    )
    def test_loggable_forms_parse_to_host_and_project_path(
        self, origin: str, expected: Any
    ) -> None:
        assert _classify_origin(origin) == (expected, None)

    def test_repository_without_origin_is_no_origin_and_keeps_its_evidence(
        self, parent: Path, glab: FakeGlab
    ) -> None:
        make_repo(parent / "alpha", None, ("Work Ref #4",))

        report = _run(parent / "alpha")

        assert report.repositories[0].reason == "no-origin"
        assert [t.iid for t in report.targets] == [4]
        assert not report.targets[0].loggable

    @pytest.mark.parametrize(
        "template",
        [
            "https://{user}:{password}@{host}/{path}/alpha.git",
            "https://{user}@{host}/{path}/alpha.git",
            "https://{host}/{path}/alpha.git?token={password}",
            "{user}:{password}@{host}:{path}/alpha.git",
            "ssh://{user}@{host}/{path}/alpha.git",
        ],
    )
    def test_rejected_origin_text_appears_nowhere_in_output_logs_or_glab_arguments(
        self,
        parent: Path,
        glab: FakeGlab,
        caplog: pytest.LogCaptureFixture,
        capsys: pytest.CaptureFixture,
        template: str,
    ) -> None:
        markers = {"user": "u5erMARKER", "password": "p4ssMARKER", "path": "p4thMARKER"}
        origin = template.format(host=HOST, **markers)
        make_repo(parent / "alpha", origin, ("Work Ref #4",))
        caplog.set_level(logging.DEBUG)

        report = _run(parent / "alpha")
        report.print_table()
        print(json.dumps(report.to_dict()))

        captured = capsys.readouterr()
        everything = captured.out + captured.err + caplog.text + json.dumps(glab.calls)
        assert not report.repositories[0].loggable
        assert origin not in everything
        for name, marker in markers.items():
            if "{" + name + "}" in template:
                assert marker not in everything

    def test_unreadable_origin_names_the_repository_and_leaves_the_rest_and_the_shortfall_intact(
        self, parent: Path, glab: FakeGlab, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #4",))
        make_repo(parent / "beta", ORIGIN, ("Work Ref #5",))
        real = activity_all._read_origin  # pylint: disable=protected-access

        def read(directory: Path):
            if directory.name == "beta":
                return None, "origin-unreadable", "origin read failed: boom"
            return real(directory)

        monkeypatch.setattr(activity_all, "_read_origin", read)

        report = _run(parent / "alpha")

        beta = report.repositories[1]
        assert (beta.reason, beta.error) == ("origin-unreadable", "origin read failed: boom")
        assert {t.iid for t in report.targets} == {4, 5}
        assert report.shortfall_seconds == 8 * 3600
        assert not report.complete

    def test_undecodable_origin_output_fails_that_repository_only_and_keeps_the_shortfall(
        self, parent: Path, glab: FakeGlab, monkeypatch: pytest.MonkeyPatch, capsys
    ) -> None:
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #4",))
        make_repo(parent / "beta", ORIGIN, ("Work Ref #5",))
        real_run = activity_all.subprocess.run

        def run(cmd, *args, **kwargs):
            if "remote" in cmd and str(parent / "beta") in cmd:
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
            return real_run(cmd, *args, **kwargs)

        monkeypatch.setattr(activity_all.subprocess, "run", run)

        code, report = _cli(parent / "alpha", monkeypatch, capsys)

        repos = {r["name"]: r for r in report["repositories"]}
        assert (code, report["complete"]) == (1, False)
        assert repos["beta"]["reason"] == "origin-unreadable" and repos["beta"]["error"]
        assert repos["alpha"]["error"] is None
        assert {t["id"] for t in report["targets"]} == {4, 5}
        assert report["shortfall_seconds"] == 8 * 3600


class TestHostList:
    def test_host_list_is_read_from_stdout_at_exit_1_and_none_or_absent_token_means_no_token(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGlab(hosts={HOST: "config_file", "other.example.com": "none"})
        fake.identities[HOST] = ("alice", f"https://{HOST}/alice")
        fake.install(monkeypatch)
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #4",))
        make_repo(parent / "beta", "https://other.example.com/group/beta.git")
        make_repo(parent / "gamma", "https://unlisted.example.com/group/gamma.git")

        report = _run(parent / "alpha")

        reasons = {r.name: r.reason for r in report.repositories}
        assert reasons == {"alpha": None, "beta": "no-glab-login", "gamma": "no-glab-login"}
        assert fake.hostnames_used() == [HOST, HOST]

    def test_output_without_a_host_list_blocks_every_read_but_keeps_evidence(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGlab(status_stdout="not json").install(monkeypatch)
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #4",))

        report = _run(parent / "alpha")

        assert report.logged.error and "host list" in report.logged.error
        assert report.repositories[0].reason == "unconfirmed-host"
        assert [t.iid for t in report.targets] == [4]
        assert report.shortfall_seconds is None
        assert fake.hostnames_used() == []
        assert not report.complete

    def test_environment_default_host_missing_from_the_list_is_read_in_casefolded_form(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGlab(
            hosts={"gitlab.com": "environment"}, default_host="https://Env.Example.com/"
        )
        fake.identities["env.example.com"] = ("alice", "https://env.example.com/alice")
        fake.identities["gitlab.com"] = ("alice", "https://gitlab.com/alice")
        fake.entries["env.example.com"] = [timelog_node("group/z", 3, 1200)]
        fake.install(monkeypatch)
        make_repo(parent / "alpha", "https://env.example.com/group/alpha.git")

        report = _run(parent / "alpha")

        assert "env.example.com" in fake.hostnames_used()
        assert report.logged.total_seconds == 1200
        assert report.shortfall_seconds == 8 * 3600 - 1200
        assert report.repositories[0].loggable

    def test_default_host_is_not_asked_for_when_every_source_is_a_config_file(
        self, parent: Path, glab: FakeGlab
    ) -> None:
        make_repo(parent / "alpha", ORIGIN)

        _run(parent / "alpha")

        assert not any(call[:2] == ["config", "get"] for call in glab.calls)

    def test_failed_default_host_call_makes_the_list_unreadable(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGlab(hosts={HOST: "environment"}, default_host_fails=True).install(monkeypatch)
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #4",))

        report = _run(parent / "alpha")

        assert report.logged.error
        assert report.shortfall_seconds is None
        assert fake.hostnames_used() == []

    @pytest.mark.parametrize(
        "value", ["Env.Example.com/path", "user@env.example.com", "env example.com"]
    )
    def test_unusable_default_host_value_leaves_the_list_unreadable_without_quoting_it(
        self,
        parent: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
        value: str,
    ) -> None:
        fake = FakeGlab(hosts={HOST: "environment"}, default_host=value).install(monkeypatch)
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #4",))

        code, report = _cli(parent / "alpha", monkeypatch, capsys)

        assert (code, report["complete"]) == (1, False)
        assert report["logged"]["error"]
        assert value.casefold() not in report["logged"]["error"].casefold()
        assert fake.hostnames_used() == []
        assert report["repositories"][0]["reason"] == "unconfirmed-host"
        assert [t["id"] for t in report["targets"]] == [4]
        assert report["shortfall_seconds"] is None

    @pytest.mark.parametrize("listed", ["", "host/path", "a b"])
    def test_unusable_listed_host_leaves_the_list_unreadable_without_quoting_it(
        self,
        parent: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
        listed: str,
    ) -> None:
        fake = FakeGlab(hosts={listed: "config_file"}).install(monkeypatch)
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #4",))

        code, report = _cli(parent / "alpha", monkeypatch, capsys)

        assert (code, report["complete"]) == (1, False)
        assert report["logged"]["error"]
        assert not listed or listed not in report["logged"]["error"]
        assert report["shortfall_seconds"] is None
        assert fake.hostnames_used() == []
        assert [t["id"] for t in report["targets"]] == [4]


class TestConfirmation:
    def test_sibling_on_a_host_without_a_token_is_not_loggable_and_the_shortfall_is_computed(
        self, parent: Path, glab: FakeGlab, capsys: pytest.CaptureFixture
    ) -> None:
        make_repo(parent / "alpha", "https://forge.example.org/group/alpha.git", ("Work Ref #4",))

        report = _run(parent / "alpha")

        assert report.repositories[0].reason == "no-glab-login"
        assert [(t.iid, t.loggable) for t in report.targets] == [(4, False)]
        assert glab.hostnames_used() == [HOST, HOST]
        assert report.shortfall_seconds == 8 * 3600
        assert report.complete

    def test_host_with_a_token_whose_identity_is_null_is_unconfirmed_and_blocks_the_shortfall(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        fake = FakeGlab(hosts={"forge.example.org": "config_file"}).install(monkeypatch)
        fake.identities["forge.example.org"] = None
        make_repo(parent / "alpha", "https://forge.example.org/group/alpha.git", ("Work Ref #4",))

        code, report = _cli(parent / "alpha", monkeypatch, capsys)

        assert (code, report["complete"]) == (1, False)
        assert report["repositories"][0]["reason"] == "unconfirmed-host"
        assert "currentUser" in report["logged"]["instances"][0]["error"]
        assert [t["id"] for t in report["targets"]] == [4]
        assert report["shortfall_seconds"] is None


class TestMerge:
    def test_issue_and_mr_with_one_number_stay_apart(self, parent: Path, glab: FakeGlab) -> None:
        alpha = make_repo(parent / "alpha", ORIGIN, ("Work Ref #7",))
        review = alpha / "planning" / "g" / "reviews" / "MR7-review.yaml"
        review.parent.mkdir(parents=True)
        review.write_text("x: 1\n", encoding="utf-8")

        report = _run(alpha)

        assert [(t.kind, t.iid, t.ref) for t in report.targets] == [
            ("issue", 7, "7"),
            ("mr", 7, "!7"),
        ]

    def test_one_number_in_two_projects_gives_two_rows(self, parent: Path, glab: FakeGlab) -> None:
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #7",))
        make_repo(parent / "beta", f"https://{HOST}/group/beta.git", ("Work Ref #7",))

        report = _run(parent / "alpha")

        assert [t.project for t in report.targets] == ["group/alpha", "group/beta"]

    def test_same_project_path_on_two_instances_gives_two_rows(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        FakeGlab().with_user("a.example.com").with_user("b.example.com").install(monkeypatch)
        make_repo(parent / "alpha", "https://a.example.com/group/alpha.git", ("Work Ref #7",))
        make_repo(parent / "beta", "https://b.example.com/group/alpha.git", ("Work Ref #7",))

        report = _run(parent / "alpha")

        assert [(t.host, t.project, t.iid) for t in report.targets] == [
            ("a.example.com", "group/alpha", 7),
            ("b.example.com", "group/alpha", 7),
        ]

    def test_non_loggable_rows_key_on_the_directory(self, parent: Path, glab: FakeGlab) -> None:
        make_repo(parent / "one", "/srv/git/x.git", ("Work Ref #7",))
        make_repo(parent / "two", "/srv/git/x.git", ("Work Ref #7",))

        report = _run(parent / "one")

        assert [(t.repository, t.loggable) for t in report.targets] == [
            ("one", False),
            ("two", False),
        ]

    def test_one_project_through_two_hostnames_of_one_instance_gives_one_row_and_one_read(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGlab()
        fake.with_user("a.example.com", web_url="https://a.example.com/alice")
        fake.with_user("b.example.com", web_url="https://a.example.com/alice")
        fake.entries["a.example.com"] = [timelog_node("group/alpha", 7, 600)]
        fake.entries["b.example.com"] = [timelog_node("group/alpha", 7, 600)]
        fake.install(monkeypatch)
        make_repo(parent / "alpha", "https://a.example.com/group/alpha.git", ("Work Ref #7",))
        make_repo(parent / "alpha2", "https://b.example.com/group/alpha.git", ("Work Ref #7",))

        report = _run(parent / "alpha")

        assert len(report.targets) == 1
        assert [e.repository for e in report.targets[0].evidence] == ["alpha", "alpha2"]
        assert report.targets[0].logged_seconds == 600
        assert report.logged.instances[0].hosts == ["a.example.com", "b.example.com"]
        reads = [c for c in fake.calls if "timelogs" in " ".join(c)]
        assert len(reads) == 1

    def test_evidence_counts_survive_the_merge_in_scan_order(
        self, parent: Path, glab: FakeGlab
    ) -> None:
        alpha = make_repo(parent / "alpha", ORIGIN, ("One Ref #7", "Two Ref #7"))
        make_repo(parent / "beta", ORIGIN, ("One Ref #7", "Two Ref #7", "Three Ref #7"))
        note = alpha / "planning" / "g" / "issues" / "7-x" / "design.md"
        note.parent.mkdir(parents=True)
        note.write_text("x\n", encoding="utf-8")

        report = _run(alpha)

        assert [e.to_dict() for e in report.targets[0].evidence] == [
            {"repository": "alpha", "via": "reflog", "count": 2},
            {"repository": "alpha", "via": "planning", "count": 1},
            {"repository": "beta", "via": "reflog", "count": 3},
        ]

    def test_row_order_and_posting_directory_follow_the_sorted_scan(
        self, parent: Path, glab: FakeGlab
    ) -> None:
        make_repo(parent / "b-repo", ORIGIN, ("Work Ref #9",))
        make_repo(parent / "a-repo", ORIGIN, ("Work Ref #8", "More Ref #9"))

        report = _run(parent / "a-repo")

        assert [t.iid for t in report.targets] == [8, 9]
        assert report.targets[1].repository == "a-repo"
        assert report.targets[1].path == str(parent / "a-repo")


class TestMatching:
    def _setup(self, parent: Path, monkeypatch: pytest.MonkeyPatch, nodes: List[Dict[str, Any]]):
        fake = FakeGlab().with_user(HOST)
        fake.entries[HOST] = nodes
        fake.install(monkeypatch)
        make_repo(parent / "alpha", f"https://{HOST}/Group/Alpha.git", ("Work Ref #7",))
        return _run(parent / "alpha")

    def test_uppercase_scheme_origin_is_loggable_and_matches_its_logged_time(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGlab().with_user(HOST)
        fake.entries[HOST] = [timelog_node("group/alpha", 7, 900)]
        fake.install(monkeypatch)
        make_repo(parent / "alpha", f"HTTPS://{HOST.title()}/group/alpha.git", ("Work Ref #7",))

        report = _run(parent / "alpha")

        assert (report.repositories[0].loggable, report.repositories[0].project) == (
            True,
            "group/alpha",
        )
        assert (report.targets[0].loggable, report.targets[0].logged_seconds) == (True, 900)

    def test_entries_attach_by_instance_casefolded_path_kind_and_iid(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        report = self._setup(parent, monkeypatch, [timelog_node("group/alpha", 7, 900)])

        assert report.targets[0].logged_seconds == 900
        assert report.logged.without_evidence == []

    def test_entry_on_another_instance_never_attaches_to_the_same_path_row(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGlab().with_user("a.example.com").with_user("b.example.com")
        fake.entries["b.example.com"] = [timelog_node("group/alpha", 7, 900)]
        fake.install(monkeypatch)
        make_repo(parent / "alpha", "https://a.example.com/group/alpha.git", ("Work Ref #7",))

        report = _run(parent / "alpha")

        assert report.targets[0].logged_seconds == 0
        assert [(e.instance, e.project, e.seconds) for e in report.logged.without_evidence] == [
            ("b.example.com", "group/alpha", 900)
        ]

    def test_mr_entry_never_attaches_to_the_issue_row_with_its_number(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        report = self._setup(parent, monkeypatch, [timelog_node("group/alpha", 7, 900, kind="mr")])

        assert report.targets[0].logged_seconds == 0
        assert [(e.kind, e.iid) for e in report.logged.without_evidence] == [("mr", 7)]

    def test_project_level_entry_lands_in_without_evidence(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        report = self._setup(parent, monkeypatch, [timelog_node("group/alpha", None, 300)])

        entry = report.logged.without_evidence[0]
        assert (entry.kind, entry.iid, entry.seconds) == ("project", None, 300)

    def test_identical_entries_both_count_and_the_total_equals_rows_plus_without_evidence(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        nodes = [timelog_node("group/alpha", 7, 600)] * 2 + [timelog_node("group/z", 1, 100)]

        report = self._setup(parent, monkeypatch, nodes)

        rows = sum(t.logged_seconds or 0 for t in report.targets)
        extra = sum(e.seconds for e in report.logged.without_evidence)
        assert report.targets[0].logged_seconds == 1200
        assert report.logged.total_seconds == rows + extra == 1300


class TestHostReads:
    def test_every_glab_command_of_a_host_read_carries_a_listed_hostname(
        self, parent: Path, glab: FakeGlab
    ) -> None:
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #7",))

        _run(parent / "alpha")

        graphql = [c for c in glab.calls if c[:2] == ["api", "graphql"]]
        assert graphql and all(c[2:4] == ["--hostname", HOST] for c in graphql)

    def test_entry_on_a_token_host_no_repository_names_reduces_the_shortfall(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGlab().with_user(HOST).with_user("second.example.com", "carol")
        fake.entries["second.example.com"] = [timelog_node("group/q", 2, 1800)]
        fake.install(monkeypatch)
        make_repo(parent / "alpha", ORIGIN)

        report = _run(parent / "alpha")

        assert [e.seconds for e in report.logged.without_evidence] == [1800]
        assert report.shortfall_seconds == 8 * 3600 - 1800

    def test_two_instances_give_two_users(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGlab().with_user("a.example.com", "alice").with_user("b.example.com", "bob")
        fake.install(monkeypatch)
        make_repo(parent / "alpha", ORIGIN)

        report = _run(parent / "alpha")

        assert [(i.instance, i.user) for i in report.logged.instances] == [
            ("a.example.com", "alice"),
            ("b.example.com", "bob"),
        ]


class TestShortfallAndFlags:
    def test_shortfall_is_hours_minus_logged_and_may_be_negative(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGlab().with_user(HOST)
        fake.entries[HOST] = [timelog_node("group/alpha", 7, 10 * 3600)]
        fake.install(monkeypatch)
        make_repo(parent / "alpha", ORIGIN)

        assert _run(parent / "alpha").shortfall_seconds == -2 * 3600
        assert _run(parent / "alpha", hours=12.5).shortfall_seconds == 2.5 * 3600

    def test_no_token_host_gives_the_whole_day_as_shortfall(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        FakeGlab().install(monkeypatch)
        make_repo(parent / "alpha", ORIGIN)

        report = _run(parent / "alpha", hours=6)

        assert (report.logged.total_seconds, report.shortfall_seconds) == (0, 6 * 3600)

    @pytest.mark.parametrize("hours", [0, -1, 24.5, math.nan, math.inf, -math.inf])
    def test_hours_outside_zero_to_twenty_four_are_refused(self, hours: float) -> None:
        with pytest.raises(ValueError, match="--hours"):
            validate_hours(hours)

    def test_hours_at_the_upper_bound_is_accepted(self) -> None:
        assert validate_hours(24) == 24

    def test_cli_refuses_a_non_numeric_or_out_of_range_hours_with_exit_2(self) -> None:
        for bad in ("nan", "0", "25", "abc"):
            with pytest.raises(SystemExit) as exc:
                main(["activity", "--all", "--hours", bad])
            assert exc.value.code == 2

    def test_hours_without_all_exits_2_and_prints_nothing(
        self, capsys: pytest.CaptureFixture
    ) -> None:
        code = main(["activity", "--hours", "6"])

        assert (code, capsys.readouterr().out) == (2, "")


class TestFailureAggregation:
    @pytest.mark.parametrize(
        "web_url",
        [None, "/alice", "http://", "ftp://gitlab.example.invalid/", "https://[::1"],
    )
    def test_identity_with_an_unusable_web_url_fails_that_host_only(
        self,
        parent: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
        web_url: Any,
    ) -> None:
        fake = FakeGlab(hosts={"Bad.Example.com": "config_file"}).install(monkeypatch)
        fake.identities["bad.example.com"] = ("alice", web_url)
        make_repo(parent / "alpha", "https://bad.example.com/group/alpha.git", ("Work Ref #7",))

        code, report = _cli(parent / "alpha", monkeypatch, capsys)

        inst = report["logged"]["instances"][0]
        assert (inst["instance"], inst["user"], inst["error"] is not None) == (
            "bad.example.com",
            None,
            True,
        )
        assert (code, report["complete"]) == (1, False)
        assert not any("timelogs" in " ".join(c) for c in fake.calls)
        assert report["repositories"][0]["reason"] == "unconfirmed-host"
        assert (report["targets"][0]["loggable"], report["targets"][0]["id"]) == (False, 7)
        assert report["shortfall_seconds"] is None

    def test_failing_identity_call_exits_1_with_the_full_report_on_stdout(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        fake = FakeGlab().with_user(HOST).install(monkeypatch)
        fake.identities[HOST] = failing("dial tcp: lookup gitlab.example.com")
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #7",))
        monkeypatch.chdir(parent / "alpha")

        code = main(["activity", "--all", "--json", TODAY])

        report = json.loads(capsys.readouterr().out)
        assert code == 1
        assert "lookup" in report["logged"]["instances"][0]["error"]
        assert report["targets"][0]["id"] == 7

    @pytest.mark.parametrize("failure", ["error", "paging"])
    def test_entries_read_failure_nulls_the_rows_and_the_shortfall_and_exits_1(
        self,
        parent: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
        failure: str,
    ) -> None:
        fake = FakeGlab().with_user(HOST).install(monkeypatch)
        if failure == "error":
            fake.entry_errors[HOST] = failing("glab exploded")
        else:
            fake.paging_fault = (HOST,)
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #7",))
        monkeypatch.chdir(parent / "alpha")

        code = main(["activity", "--all", "--json", TODAY])

        report = json.loads(capsys.readouterr().out)
        assert code == 1
        assert report["targets"][0]["logged_seconds"] is None
        assert report["shortfall_seconds"] is None
        assert report["logged"]["instances"][0]["seconds"] is None

    def test_scan_failure_names_the_repository_keeps_the_rest_and_the_shortfall(
        self,
        parent: Path,
        glab: FakeGlab,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #7",))
        empty = parent / "empty"
        empty.mkdir()
        git(empty, "init", "-q")
        monkeypatch.chdir(parent / "alpha")

        code = main(["activity", "--all", "--json", TODAY])

        report = json.loads(capsys.readouterr().out)
        broken = next(r for r in report["repositories"] if r["name"] == "empty")
        assert code == 1
        assert broken["error"].startswith("scan failed")
        assert report["targets"][0]["id"] == 7
        assert report["shortfall_seconds"] == 8 * 3600

    def test_outside_a_git_repository_exits_2_with_empty_stdout(
        self,
        tmp_path: Path,
        glab: FakeGlab,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        monkeypatch.chdir(tmp_path)

        code = main(["activity", "--all", "--json"])

        assert (code, capsys.readouterr().out) == (2, "")

    def test_malformed_date_exits_2_with_empty_stdout(
        self,
        parent: Path,
        glab: FakeGlab,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        make_repo(parent / "alpha", ORIGIN)
        monkeypatch.chdir(parent / "alpha")

        code = main(["activity", "--all", "not-a-date"])

        assert (code, capsys.readouterr().out) == (2, "")

    def test_run_raises_for_a_directory_with_no_main_checkout(
        self, tmp_path: Path, glab: FakeGlab
    ) -> None:
        with pytest.raises(PlatformError):
            ActivityAllHandler(cwd=tmp_path).run(TODAY)


class TestMalformedGlabData:
    @pytest.mark.parametrize(
        "entry",
        [{"token_source": "config_file"}, {"host": 7, "token_source": "config_file"}, "not-a-dict"],
    )
    def test_host_list_entry_without_a_usable_host_fails_the_list_and_blocks_the_shortfall(
        self,
        parent: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
        entry: Any,
    ) -> None:
        fake = FakeGlab(status_stdout=json.dumps({"hosts": [entry]})).install(monkeypatch)
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #7",))

        code, report = _cli(parent / "alpha", monkeypatch, capsys)

        assert (code, report["complete"], report["shortfall_seconds"]) == (1, False, None)
        assert report["logged"]["error"]
        assert report["logged"]["instances"] == []
        assert fake.hostnames_used() == []
        assert [t["id"] for t in report["targets"]] == [7]

    def test_failed_host_and_a_confirmed_host_sharing_its_name_stay_separate_reads(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        fake = FakeGlab(hosts={"alias.example": "config_file", "canonical.example": "config_file"})
        fake.identities["alias.example"] = ("alice", "https://canonical.example/alice")
        fake.identities["canonical.example"] = failing("dial tcp: lookup canonical.example")
        fake.entries["alias.example"] = [timelog_node("group/alpha", 7, 600)]
        fake.install(monkeypatch)
        make_repo(parent / "alpha", "https://alias.example/group/alpha.git", ("Work Ref #7",))

        code, report = _cli(parent / "alpha", monkeypatch, capsys)

        reads = report["logged"]["instances"]
        assert [(r["hosts"], r["error"] is None) for r in reads] == [
            (["alias.example"], True),
            (["canonical.example"], False),
        ]
        assert report["targets"][0]["logged_seconds"] == 600
        assert (code, report["shortfall_seconds"]) == (1, None)

    @pytest.mark.parametrize(
        "failure", ["current-user-shape", "x", None, "", [], True, "missing"], ids=repr
    )
    def test_malformed_graphql_data_fails_that_host_only_and_keeps_the_healthy_hosts_data(
        self,
        parent: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
        failure: Any,
    ) -> None:
        fake = FakeGlab().with_user(HOST).with_user("bad.example.com", "bob")
        fake.entries[HOST] = [timelog_node("group/alpha", 7, 600)]
        if failure == "current-user-shape":
            fake.identity_payloads["bad.example.com"] = ["broken"]
        else:
            node = timelog_node("group/beta", 3, failure)
            if failure == "missing":
                del node["timeSpent"]
            fake.entries["bad.example.com"] = [node]
        fake.install(monkeypatch)
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #7",))
        make_repo(parent / "beta", "https://bad.example.com/group/beta.git", ("Work Ref #3",))

        code, report = _cli(parent / "alpha", monkeypatch, capsys)

        bad = next(r for r in report["logged"]["instances"] if "bad.example.com" in r["hosts"])
        assert bad["error"]
        assert next(t for t in report["targets"] if t["id"] == 7)["logged_seconds"] == 600
        assert next(t for t in report["targets"] if t["id"] == 3)["logged_seconds"] is None
        assert (code, report["complete"], report["shortfall_seconds"]) == (1, False, None)


class TestContract:
    def test_every_object_key_set_equals_its_module_tuple(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = FakeGlab().with_user(HOST)
        fake.entries[HOST] = [timelog_node("group/alpha", 7, 60), timelog_node("group/x", 1, 60)]
        fake.install(monkeypatch)
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #7",))

        data = _run(parent / "alpha").to_dict()

        repo = data["repositories"][0]
        assert tuple(data) == REPORT_FIELDS
        assert tuple(repo) == REPOSITORY_FIELDS
        assert tuple(repo["unattributed"]) == UNATTRIBUTED_FIELDS
        assert tuple(data["targets"][0]) == TARGET_FIELDS
        assert tuple(data["targets"][0]["evidence"][0]) == EVIDENCE_FIELDS
        assert tuple(data["logged"]) == LOGGED_FIELDS
        assert tuple(data["logged"]["instances"][0]) == INSTANCE_FIELDS
        assert tuple(data["logged"]["without_evidence"][0]) == WITHOUT_EVIDENCE_FIELDS

    def test_plain_activity_json_is_unchanged_and_makes_no_glab_call(
        self, parent: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        def forbidden(*_args: Any, **_kwargs: Any):
            raise AssertionError("plain activity must not call glab")

        monkeypatch.setattr(activity_all, "run_glab_command_status", forbidden)
        monkeypatch.setattr("projctl.handlers.timelog.run_glab_command", forbidden)
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #7",))
        monkeypatch.chdir(parent / "alpha")

        code = main(["activity", "--json", TODAY])

        out = json.loads(capsys.readouterr().out)
        assert code == 0
        assert tuple(out) == ("date", "repo", "issues", "unattributed")
        assert out["issues"] == [{"id": 7, "via": "reflog", "count": 1}]

    def test_table_output_names_rows_failures_and_the_shortfall(
        self, parent: Path, glab: FakeGlab, capsys: pytest.CaptureFixture
    ) -> None:
        make_repo(parent / "alpha", ORIGIN, ("Work Ref #7",))
        make_repo(parent / "beta", "/srv/git/b.git", ("Work Ref #3",))

        _run(parent / "alpha").print_table()

        out = capsys.readouterr().out
        assert "#7" in out and "beta (local-path)" in out and "Shortfall: 8h" in out
