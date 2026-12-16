"""Unit tests of the matcher, the denylist parser, the secret rule, the report and messages."""

import socket
from pathlib import Path
from typing import List

import pytest
from detect_secrets.core.plugins.util import get_mapping_from_secret_type_to_class
from detect_secrets.settings import get_settings, transient_settings

from projctl.handlers.guard import message_text
from projctl.utils import secret_scan
from projctl.utils.guard_rules import (
    Finding,
    GuardError,
    LabelledText,
    build_rule_set,
    format_report,
    guarded_notice,
    load_denylist,
    parse_denylist,
)
from tests.guard_harness import (
    TERM_ACCENTED,
    TERM_CLIENT,
    TERM_FRENCH,
    TERM_GERMAN,
    TERM_HASH,
    TERM_HOST,
    TERM_PHRASE,
    TERM_RUSSIAN,
    Sandbox,
    secret_samples,
    work_path,
)

C = TERM_CLIENT


def _findings(tmp_path: Path, text: str, *terms: str) -> List[Finding]:
    denylist = tmp_path / "denylist"
    denylist.write_text("".join(f"{t}\n" for t in terms), encoding="utf-8")
    denylist.chmod(0o600)
    with build_rule_set(denylist) as rules:
        return rules.scan(LabelledText("sample", text))


class TestTermMatcher:
    @pytest.mark.parametrize(
        "text",
        [C, C.upper(), f"{C}_corp", f"{C}.io", f"({C})", f"see {C}", f"{C}-x", f"x/{C}/y"],
    )
    def test_whole_word_occurrences_match(self, tmp_path: Path, text: str) -> None:
        assert [f.rule for f in _findings(tmp_path, text, C)] == ["term"]

    @pytest.mark.parametrize("text", [f"{C}corp", f"{C}2", f"2{C}", f"x{C}"])
    def test_occurrences_inside_a_word_do_not_match(self, tmp_path: Path, text: str) -> None:
        assert not _findings(tmp_path, text, C)

    def test_a_later_whole_word_occurrence_is_found_past_a_glued_one(self, tmp_path: Path) -> None:
        assert _findings(tmp_path, f"{C}corp then {C}", C)

    def test_phrases_match_as_a_whole(self, tmp_path: Path) -> None:
        assert _findings(tmp_path, f"by {TERM_PHRASE.upper()}.", TERM_PHRASE)
        assert not _findings(tmp_path, TERM_PHRASE.split()[0], TERM_PHRASE)

    @pytest.mark.parametrize(
        "term, text",
        [
            (TERM_FRENCH, TERM_FRENCH.upper()),
            (TERM_RUSSIAN, TERM_RUSSIAN.upper()),
            (TERM_GERMAN, TERM_GERMAN.upper()),
            (TERM_ACCENTED, TERM_ACCENTED.replace("é", "é")),
            (TERM_ACCENTED.replace("é", "é"), TERM_ACCENTED),
        ],
    )
    def test_case_and_composition_are_folded(self, tmp_path: Path, term: str, text: str) -> None:
        assert _findings(tmp_path, f"the {text} file", term)

    def test_a_term_that_starts_with_a_hash_matches(self, tmp_path: Path) -> None:
        assert _findings(tmp_path, f"in{TERM_HASH}", TERM_HASH)

    def test_a_long_line_is_cut_around_the_match(self, tmp_path: Path) -> None:
        line = "ß" * 300 + f" {C} " + "y" * 300

        finding = _findings(tmp_path, line, C)[0]

        assert C in finding.detail
        assert len(finding.detail) == 120


class TestDenylistParser:
    def test_comment_and_blank_forms(self) -> None:
        content = (
            "﻿" + f"{C}\r\n\n   \n# whole line\n{TERM_HOST}  # trailing\n"
            f"{TERM_HASH}\nother# note # second\n{C.upper()}\nissue#42\n"
        )

        assert parse_denylist(content) == [C, TERM_HOST, TERM_HASH, "other", "issue#42"]

    def test_an_absent_file_yields_no_terms(self, tmp_path: Path) -> None:
        assert load_denylist(tmp_path / "none") == []

    @pytest.mark.parametrize("mode", [0o000, 0o640, 0o620, 0o610, 0o604, 0o602, 0o601])
    def test_unreadable_or_shared_files_raise(self, tmp_path: Path, mode: int) -> None:
        path = tmp_path / "denylist"
        path.write_text(f"{C}\n", encoding="utf-8")
        path.chmod(mode)

        with pytest.raises(GuardError):
            load_denylist(path)

    def test_a_dangling_link_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "denylist"
        path.symlink_to(tmp_path / "gone")

        with pytest.raises(GuardError):
            load_denylist(path)

    def test_text_that_is_not_utf8_raises(self, tmp_path: Path) -> None:
        path = tmp_path / "denylist"
        path.write_bytes(b"\xff\xfe\x00")
        path.chmod(0o600)

        with pytest.raises(GuardError):
            load_denylist(path)


class TestSecretRule:
    def test_every_curated_detector_has_a_sample(self) -> None:
        classes = get_mapping_from_secret_type_to_class()

        curated = {kind for kind, cls in classes.items() if cls.__name__ in secret_scan.PLUGINS}

        assert len(curated) == len(secret_scan.PLUGINS)
        assert set(secret_samples()) == curated

    @pytest.mark.parametrize("kind, line", sorted(secret_samples().items()))
    def test_each_family_is_found(self, tmp_path: Path, kind: str, line: str) -> None:
        details = [f.detail for f in _findings(tmp_path, line) if f.rule == "secret"]

        assert f"{kind}, value masked" in details

    @pytest.mark.parametrize(
        "line",
        [
            "commit 6080db6a1b2c3d4e5f60718293a4b5c6d7e8f901",
            "id = 123e4567-e89b-12d3-a456-426614174000",
            "blob = dGhlIHF1aWNrIGJyb3duIGZveCBqdW1wcyBvdmVyIHRoZSBsYXp5IGRvZw==",
        ],
    )
    def test_shas_uuids_and_base64_pass(self, tmp_path: Path, line: str) -> None:
        assert not _findings(tmp_path, line)

    def test_the_inline_allowlist_pragma_suppresses(self, tmp_path: Path) -> None:
        line = secret_samples()["GitHub Token"] + "  # pragma: allowlist " + "secret"

        assert not _findings(tmp_path, line)

    def test_a_missing_curated_plugin_cannot_scan(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(secret_scan, "PLUGINS", (*secret_scan.PLUGINS, "RenamedDetector"))

        with pytest.raises(GuardError, match="RenamedDetector"):
            _findings(tmp_path, "x")

    def test_global_settings_are_restored(self, tmp_path: Path) -> None:
        with transient_settings({"plugins_used": [{"name": "SlackDetector"}]}):
            before = get_settings().json()
            _findings(tmp_path, "x")

            assert get_settings().json() == before

    def test_no_socket_is_connected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        attempts: list = []

        def deny(*args: object) -> None:
            attempts.append(args)
            raise OSError("network denied")

        monkeypatch.setattr(socket.socket, "connect", deny)
        monkeypatch.setattr(socket, "getaddrinfo", deny)

        assert _findings(tmp_path, "\n".join(secret_samples().values()))
        assert not attempts


class TestReport:
    def test_secret_values_are_masked_in_every_group(self, tmp_path: Path) -> None:
        sample = secret_samples()["GitHub Token"]
        value = sample.split()[-1]
        text = f"{C} {work_path()} {sample}"

        findings = _findings(tmp_path, text, C)
        report = format_report("pre-commit", "staged content", findings, tmp_path / "denylist")

        assert {f.rule for f in findings} == {"structural", "term", "secret"}
        assert value not in report
        assert "GitHub Token, value masked" in report

    def test_refusal_names_the_key_the_config_and_the_user(self, tmp_path: Path) -> None:
        config = tmp_path / "projctl.yaml"
        config.write_text("search: {}\n", encoding="utf-8")

        notice = guarded_notice(config)

        assert f"{config} does not set is_public: false" in notice
        assert "user's decision" in notice


@pytest.mark.integration
class TestMessageText:
    @pytest.fixture(name="repo")
    def repo_fixture(self, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch) -> Path:
        repo = sandbox.init_repo()
        monkeypatch.chdir(repo)
        return repo

    def test_comments_and_the_scissors_section_are_dropped(self, repo: Path) -> None:
        scissors = "# " + "-" * 24 + " >8 " + "-" * 24
        message = repo / "MSG"
        message.write_text(f"subject\n# {C}\nbody\n{scissors}\n+{C}\n", encoding="utf-8")

        assert message_text(message).text == "subject\n\nbody"

    def test_the_configured_comment_character_is_honoured(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.git(repo, "config", "core.commentChar", ";")
        message = repo / "MSG"
        message.write_text(f"; skipped {C}\n# kept {C}\n", encoding="utf-8")

        assert message_text(message).text == f"\n# kept {C}\n"

    def test_an_unreadable_message_file_cannot_scan(self, repo: Path) -> None:
        with pytest.raises(GuardError):
            message_text(repo / "missing")
