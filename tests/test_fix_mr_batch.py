"""Tests for the /fix-mr batch emitter and its 'load mr --format' CLI wiring.

The emitted document is the whole contract with a consumer this repository does
not ship, so these tests assert on the bytes and on what a YAML parser reads
back from them — not on an intermediate dict.
"""

import io
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import Mock, patch

import pytest
import yaml

from projctl.cli import cmd_load, main
from projctl.formatters.fix_mr_batch import (
    _ANALYZER,
    DECISION_FIELDS,
    _quote,
    format_fix_mr_batch,
)
from projctl.handlers.loader import ENVELOPE_FIELDS, NOTE_RECORD_FIELDS, THREAD_RECORD_FIELDS

_MR_VIEW: Dict[str, Any] = {
    "iid": 235,
    "title": "Do the thing. Ref #42",
    "web_url": "https://gitlab.example.com/g/p/-/merge_requests/235",
    "author": {"username": "astavonin", "name": "Alex Stavonin"},
    "source_project_id": 10,
    "target_project_id": 10,
    "source_branch": "feature/42-fix",
    "target_branch": "main",
}


def _current_user(username: str = "astavonin") -> str:
    return json.dumps({"data": {"currentUser": {"username": username}}})


def _raw_note(note_id: int, body: str) -> Dict[str, Any]:
    """A note as glab returns it, before loader.py's fold."""
    return {
        "id": note_id,
        "system": False,
        "body": body,
        "author": {"username": "reviewer", "name": "Reviewer"},
        "resolvable": True,
        "resolved": False,
        "position": {"new_path": "src/thing.py", "new_line": 42},
        "created_at": "2026-12-01T06:49:22.768Z",
    }


def _write_platform_config(path: Path, platform: str = "gitlab") -> Path:
    cfg_path = path / "config.yaml"
    data: Dict[str, Any] = {"platform": platform}
    if platform == "github":
        data["github"] = {"repo": "owner/test-repo"}
    else:
        data["gitlab"] = {"default_group": "test/group"}
    with open(cfg_path, "w", encoding="utf-8") as fh:
        yaml.dump(data, fh)
    return cfg_path


def _args(**kwargs: Any) -> SimpleNamespace:
    defaults: Dict[str, Any] = {
        "config": None,
        "resource_type": "mr",
        "reference": "235",
        "comments": False,
        "json": False,
        "format": None,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _note(body: str = "a finding", **over: Any) -> Dict[str, Any]:
    note: Dict[str, Any] = {
        "id": 7001,
        "discussion_id": "d1",
        "author": "Reviewer Name",
        "author_username": "reviewer",
        "body": body,
        "resolvable": True,
        "resolved": False,
        "file_path": "src/thing.py",
        "line": 42,
        "created_at": "2026-12-01T06:49:22.768Z",
    }
    note.update(over)
    return note


def _thread(**over: Any) -> Dict[str, Any]:
    thread: Dict[str, Any] = {
        "discussion_id": "d1",
        "notes": [_note()],
        "resolvable": True,
        "resolved": False,
        "claim": "a finding",
        "file_path": "src/thing.py",
        "line": 42,
        "created_at": "2026-12-01T06:49:22.768Z",
        "skip": False,
        "skip_reason": "",
    }
    thread.update(over)
    return thread


def _payload(threads: List[Dict[str, Any]], **envelope: Any) -> Dict[str, Any]:
    mr: Dict[str, Any] = {
        "viewer": "astavonin",
        "author_username": "astavonin",
        "source_project_id": 10,
        "target_project_id": 10,
        "web_url": "https://gitlab.example.com/g/p/-/merge_requests/235",
        "title": "Do the thing. Ref #42",
        "source_branch": "bug/42-the-thing",
        "target_branch": "master",
    }
    mr.update(envelope)
    return {"mr": mr, "threads": threads}


class TestFixturesMatchTheFold:
    """The fixtures above stand in for what loader.py's fold emits, and this is
    the only thing joining the two contracts.

    Without these, a field added to the fold's own key tuples is picked up by
    `tests/handlers/test_loader.py` (its set-equality forces it) while these
    fixtures keep the old shape — so the emitter silently never carries the new
    key and both test files stay green until a live MR hits the consumer's floor.
    """

    def test_the_thread_fixture_carries_the_folds_thread_keys(self) -> None:
        assert set(_thread()) == set(THREAD_RECORD_FIELDS)

    def test_the_note_fixture_carries_the_folds_note_keys(self) -> None:
        assert set(_note()) == set(NOTE_RECORD_FIELDS)

    def test_the_envelope_fixture_carries_the_folds_envelope_keys(self) -> None:
        assert set(_payload([])["mr"]) == set(ENVELOPE_FIELDS)


class TestBatchStructure:
    """The document carries the envelope, one row per thread, and the null keys."""

    def test_the_envelope_carries_every_field_the_consumer_floor_checks(self) -> None:
        """The batch is the consumer's single read of MR state, so its floor and
        its three ownership conjuncts must be answerable from this document
        alone — a second load would validate a payload it then does not adjudicate."""
        doc = yaml.safe_load(format_fix_mr_batch(_payload([_thread()]), "235"))

        assert set(doc) == {
            "mr_number",
            "viewer",
            "author_username",
            "source_project_id",
            "target_project_id",
            "web_url",
            "title",
            "source_branch",
            "target_branch",
            "threads",
        }
        assert doc["mr_number"] == 235
        assert doc["viewer"] == "astavonin"
        assert doc["author_username"] == "astavonin"
        assert doc["web_url"].endswith("/merge_requests/235")
        assert doc["title"] == "Do the thing. Ref #42"
        assert doc["source_branch"] == "bug/42-the-thing"
        assert doc["target_branch"] == "master"

    def test_the_project_ids_read_back_as_integers(self) -> None:
        """Ownership conjunct 2 compares them; a quoted id compares as a string."""
        doc = yaml.safe_load(format_fix_mr_batch(_payload([_thread()]), "235"))

        assert doc["source_project_id"] == 10
        assert doc["target_project_id"] == 10
        assert isinstance(doc["source_project_id"], int)

    def test_an_absent_project_id_reads_back_as_null_not_zero(self) -> None:
        """The floor refuses an empty id rather than comparing it; "0" would pass
        the non-empty check and then compare equal to the other absent id."""
        payload = _payload([_thread()], source_project_id=None, target_project_id=None)

        doc = yaml.safe_load(format_fix_mr_batch(payload, "235"))

        assert doc["source_project_id"] is None
        assert doc["target_project_id"] is None

    def test_every_thread_becomes_one_row_numbered_from_one(self) -> None:
        threads = [_thread(discussion_id=f"d{n}") for n in range(1, 4)]

        doc = yaml.safe_load(format_fix_mr_batch(_payload(threads), "235"))

        assert [row["ordinal"] for row in doc["threads"]] == [1, 2, 3]
        assert [row["discussion_id"] for row in doc["threads"]] == ["d1", "d2", "d3"]

    def test_a_skipped_thread_is_carried_with_its_reason(self) -> None:
        """Step 4 presents the skipped census, so a skipped thread must not be dropped."""
        threads = [_thread(skip=True, skip_reason="answered_by_viewer")]

        row = yaml.safe_load(format_fix_mr_batch(_payload(threads), "235"))["threads"][0]

        assert row["skip"] is True
        assert row["skip_reason"] == "answered_by_viewer"

    def test_the_decision_field_list_matches_the_consumers_schema(self) -> None:
        """A literal, not a loop over the production tuple: the row is built by
        iterating that same tuple, so a membership or order change is invisible
        to any assertion derived from it. This list is the consumer's, and a
        key dropped here is a key its refusal set reads and cannot find."""
        assert DECISION_FIELDS == (
            "verdict",
            "split",
            "preconditions",
            "fix_adds",
            "reply",
            "thread_action",
            "disposition",
            "scope_decision",
            "branch_movement",
            "approved",
            "observed_failure",
            "test_answer",
            "end_state",
        )

    def test_the_row_carries_exactly_the_schemas_keys_in_order(self) -> None:
        """`list`, not `set`: the payload keys and the decision keys both have a
        stated order, and nothing else checks it."""
        row = yaml.safe_load(format_fix_mr_batch(_payload([_thread()]), "235"))["threads"][0]

        assert list(row) == [
            "ordinal",
            "discussion_id",
            "skip",
            "skip_reason",
            "claim",
            "notes",
            "file_path",
            "line",
            "created_at",
            "resolvable",
            *DECISION_FIELDS,
        ]

    def test_every_decision_key_is_seeded_null(self) -> None:
        """Null, never []: the consumer distinguishes "not yet decided" from
        every in-vocabulary value, and a seeded [] reads as "decided, empty"."""
        row = yaml.safe_load(format_fix_mr_batch(_payload([_thread()]), "235"))["threads"][0]

        for key in DECISION_FIELDS:
            assert row[key] is None, f"{key} seeded non-null as {row[key]!r}"

    def test_resolved_is_not_carried_into_the_row(self) -> None:
        """The fold already folds `resolved` into skip/skip_reason, which is what
        the command reads; carrying both invites a consumer to read the loser."""
        row = yaml.safe_load(format_fix_mr_batch(_payload([_thread()]), "235"))["threads"][0]

        assert "resolved" not in row

    def test_the_consumer_floor_keys_survive_on_every_note(self) -> None:
        row = yaml.safe_load(format_fix_mr_batch(_payload([_thread()]), "235"))["threads"][0]

        for key in ("body", "created_at", "file_path"):
            assert key in row["notes"][0], f"note missing floor key {key}"

    def test_every_note_field_carries_its_own_value(self) -> None:
        """Values, not presence: a per-note field read from the wrong key
        degrades to the empty string the consumer floor accepts, and `notes` is
        the evidence all three lenses adjudicate on. The fixture's fields are
        all distinct so no two can be confused for each other."""
        row = yaml.safe_load(format_fix_mr_batch(_payload([_thread()]), "235"))["threads"][0]

        assert row["notes"][0] == {
            "id": 7001,
            "discussion_id": "d1",
            "author": "Reviewer Name",
            "author_username": "reviewer",
            "body": "a finding",
            "resolvable": True,
            "resolved": False,
            "file_path": "src/thing.py",
            "line": 42,
            "created_at": "2026-12-01T06:49:22.768Z",
        }

    def test_the_note_carries_exactly_the_folds_keys_in_order(self) -> None:
        """`list`, not `set`. A hand-written literal, not the production tuples:
        the row is built by iterating those, so any assertion derived from them
        is a tautology. The consumer pins no note order — the emitter's own is
        structural-then-text, which differs from `NOTE_RECORD_FIELDS`' order —
        but whichever is chosen has to be pinned or a reordering is invisible."""
        row = yaml.safe_load(format_fix_mr_batch(_payload([_thread()]), "235"))["threads"][0]

        assert list(row["notes"][0]) == [
            "id",
            "resolvable",
            "resolved",
            "discussion_id",
            "author",
            "author_username",
            "body",
            "file_path",
            "created_at",
            "line",
        ]
        # Same keys as the fold record, whatever the order.
        assert set(row["notes"][0]) == set(NOTE_RECORD_FIELDS)

    def test_a_timestamp_reads_back_as_a_string_at_both_levels(self) -> None:
        """Quoting `created_at` is load-bearing, not cosmetic: YAML 1.1's
        timestamp resolver is live in SafeLoader, so a bare ISO-8601 value parses
        to `datetime` and the consumer's own `fromisoformat` parse then raises
        TypeError on it. A presence assertion cannot see that."""
        stamp = "2026-12-01T06:49:22.768Z"

        row = yaml.safe_load(format_fix_mr_batch(_payload([_thread()]), "235"))["threads"][0]

        assert row["created_at"] == stamp
        assert isinstance(row["created_at"], str)
        assert row["notes"][0]["created_at"] == stamp
        assert isinstance(row["notes"][0]["created_at"], str)

    def test_a_thread_with_no_notes_emits_an_empty_list(self) -> None:
        row = yaml.safe_load(format_fix_mr_batch(_payload([_thread(notes=[])]), "235"))
        assert row["threads"][0]["notes"] == []

    def test_no_threads_emits_an_empty_sequence_not_a_missing_key(self) -> None:
        doc = yaml.safe_load(format_fix_mr_batch(_payload([]), "235"))
        assert doc["threads"] == []


class TestScalarTyping:
    """Structural scalars stay bare; quoting one would make it a truthy string."""

    def test_skip_and_resolvable_read_back_as_booleans(self) -> None:
        row = yaml.safe_load(format_fix_mr_batch(_payload([_thread()]), "235"))["threads"][0]

        assert row["skip"] is False
        assert row["resolvable"] is True

    def test_a_line_number_reads_back_as_an_integer(self) -> None:
        row = yaml.safe_load(format_fix_mr_batch(_payload([_thread(line=671)]), "235"))["threads"][
            0
        ]

        assert row["line"] == 671
        assert isinstance(row["line"], int)

    def test_a_general_notes_empty_line_stays_an_empty_string(self) -> None:
        """The fold emits "" for a thread with no claim note; int() would be a lie."""
        threads = [_thread(line="", file_path="", claim="")]

        row = yaml.safe_load(format_fix_mr_batch(_payload(threads), "235"))["threads"][0]

        assert row["line"] == ""
        assert row["file_path"] == ""

    def test_a_bool_line_becomes_an_empty_string_not_a_truthy_token(self) -> None:
        """`True` is an `int` to Python but a line number to nobody; emitting it
        bare would put a truthy token where the consumer reads an integer or an
        empty string. Defensive — the fold cannot produce it."""
        threads = [_thread(line=True)]

        row = yaml.safe_load(format_fix_mr_batch(_payload(threads), "235"))["threads"][0]

        assert row["line"] == ""

    def test_a_zero_line_becomes_an_empty_string_at_both_levels(self) -> None:
        """Diff lines are 1-based, so `0` is no more a line number than `True`
        is, and the documented `never 0` guarantee has to hold here rather than
        resting on `loader.py`'s coercion — this function is exported."""
        threads = [_thread(line=0, notes=[_note(line=0)])]

        row = yaml.safe_load(format_fix_mr_batch(_payload(threads), "235"))["threads"][0]

        assert row["line"] == ""
        assert row["notes"][0]["line"] == ""

    @pytest.mark.parametrize("key", ["skip", "resolvable"])
    @pytest.mark.parametrize("value", ["false", "", 1, None, "true"])
    def test_a_non_boolean_flag_is_refused_rather_than_coerced(self, key: str, value: Any) -> None:
        """`bool()` would hide `projctl` version skew from the consumer floor —
        the one thing that floor exists to catch — and for `skip` it fails
        unsafe: any non-empty value collapses to `true`, dropping a live claim
        from adjudication with no diagnostic anywhere."""
        threads = [_thread(**{key: value})]

        with pytest.raises(ValueError, match=f"{key} must be a boolean"):
            format_fix_mr_batch(_payload(threads), "235")

    def test_the_refusal_names_the_offending_thread(self) -> None:
        """Which row is unusable is the actionable half on a 30-thread MR."""
        threads = [_thread(discussion_id="d1"), _thread(discussion_id="d2", skip="nope")]

        with pytest.raises(ValueError, match="thread 2: skip"):
            format_fix_mr_batch(_payload(threads), "235")

    def test_an_unnormalized_reference_is_refused_rather_than_echoed(self) -> None:
        """The field is an MR identity, and a reference form is not one. Echoing
        `'!235'` would refuse a batch that is in fact for the same MR, and could
        not be fed to `projctl comment`, whose own mr_number must be a number."""
        for reference in ("!235", "https://h/g/p/-/merge_requests/235", "", "abc"):
            with pytest.raises(ValueError, match="normalized iid"):
                format_fix_mr_batch(_payload([]), reference)

    def test_the_envelope_text_and_discussion_id_are_single_quoted(self) -> None:
        """The quoting rule names these alongside the claim and note body, and
        those two have style assertions while these had none. PyYAML quotes a
        type-ambiguous string on its own, so a round-trip test cannot see the
        difference — only the style can.

        No notes in the fixture: a note carries `discussion_id` and
        `author_username` of its own, and the one-line helper counts every
        emitted line opening with the key at any indent."""
        text = format_fix_mr_batch(_payload([_thread(notes=[])]), "235")

        for key, expected in (
            ("viewer", "astavonin"),
            ("title", "Do the thing. Ref #42"),
            ("source_branch", "bug/42-the-thing"),
            ("target_branch", "master"),
            ("web_url", "https://gitlab.example.com/g/p/-/merge_requests/235"),
            ("author_username", "astavonin"),
        ):
            _assert_single_quoted_one_liner(text, key, expected, key)

        # One thread, so `discussion_id` and `skip_reason` each emit one line.
        _assert_single_quoted_one_liner(text, "discussion_id", "d1", "discussion_id")
        _assert_single_quoted_one_liner(text, "skip_reason", "", "skip_reason")

    def test_the_header_names_the_tool_that_wrote_the_document(self) -> None:
        """The only thing telling a human opening the batch which tool produced
        it and that the null keys are theirs to fill."""
        text = format_fix_mr_batch(_payload([]), "235")

        assert text.startswith("# /fix-mr adjudication batch")


def _emitted_lines(text: str, key: str) -> List[str]:
    """Every emitted line opening with `key:`, at any indent."""
    return [ln for ln in text.splitlines() if ln.lstrip().startswith(f"{key}:")]


def _assert_single_quoted_one_liner(text: str, key: str, expected: str, label: str) -> None:
    """The emitted `key:` line is one line, single-quoted, carrying `expected`.

    The style assertion is the point: a substring check alone passes under
    double-quoted style too, for any fragment carrying no apostrophe.
    """
    lines = _emitted_lines(text, key)
    assert len(lines) == 1, label
    value = lines[0].split(":", 1)[1].strip()
    assert value.startswith("'") and value.endswith("'"), f"{label}: not single-quoted — {value!r}"
    # Single-quoted YAML escapes nothing but the quote itself, which is doubled.
    assert expected.replace("'", "''") in lines[0], label


# (label, fragment, expected) — `expected` is written out by hand rather than
# derived from the fragment, so it cannot mirror the production transform and
# pass whatever that transform happens to do.
@pytest.mark.parametrize(
    ("label", "fragment", "expected"),
    [
        (
            "apostrophe",
            "the device's own state can't be read",
            "the device's own state can't be read",
        ),
        ("colon", "note: the budget is 240 s, not 241 s", "note: the budget is 240 s, not 241 s"),
        (
            "leading dash",
            "- a bare sequence dash opens the body",
            "- a bare sequence dash opens the body",
        ),
        (
            "leading slash",
            "/close is a GitLab quick action",
            "/close is a GitLab quick action",
        ),
        (
            "double quote",
            'he said "fatal=False" and meant it',
            'he said "fatal=False" and meant it',
        ),
        (
            "backslash",
            "a path C:\\users and a regex \\d+ and a \\n sequence",
            "a path C:\\users and a regex \\d+ and a \\n sequence",
        ),
        (
            "em dash",
            "**[Major]** — the budget does not meet the rule",
            "**[Major]** — the budget does not meet the rule",
        ),
        ("yaml key lookalike", "verdict: real\napproved: true", "verdict: real approved: true"),
        ("document marker", "---\nnot a new document\n...", "--- not a new document ..."),
        (
            "unbalanced quote",
            "it's a 'quote that never closes",
            "it's a 'quote that never closes",
        ),
        ("backticks and fence", "```python\nsys.exit(1)\n```", "```python sys.exit(1) ```"),
        (
            "tabs and newlines",
            "line one\n\tline two\r\nline three",
            "line one line two line three",
        ),
        ("null lookalike", "null", "null"),
        ("bool lookalike", "true", "true"),
        ("number lookalike", "240", "240"),
        # The three below carry characters PyYAML's scalar analysis treats as
        # unprintable, which demote the scalar to double-quoted style unless the
        # emitter drops them. ANSI-coloured terminal output pasted into a review
        # note is the realistic source.
        (
            "ansi escape",
            "a \x1b[31mred\x1b[0m warning and a \\d regex",
            "a [31mred[0m warning and a \\d regex",
        ),
        ("del", "trailing\x7fchar", "trailingchar"),
        ("byte order mark", "a\ufeffb c", "ab c"),
        # The two noncharacters are `Cn`, not `Cc`/`Cf`, so a Unicode-category
        # filter leaves them in and PyYAML then demotes the scalar. They are
        # valid UTF-8 and storable in a GitLab note.
        ("noncharacter u+ffff", "a\uffffb warning", "ab warning"),
        ("noncharacter u+fffe", "a\ufffeb warning", "ab warning"),
        # Kept, not stripped: PyYAML accepts both, and a filter wide enough to
        # drop them deletes evidence \u2014 a ZWJ splits an emoji sequence and a soft
        # hyphen sits inside a word the reviewer wrote.
        ("zero width joiner", "a\u200db warning", "a\u200db warning"),
        ("soft hyphen", "a\u00adb warning", "a\u00adb warning"),
    ],
)
class TestAdversarialFragments:
    """A reviewer's note is arbitrary text. Each fragment must survive a parse
    round-trip, on one single-quoted line, in both the claim and a note body."""

    def test_the_claim_round_trips(self, label: str, fragment: str, expected: str) -> None:
        doc = yaml.safe_load(format_fix_mr_batch(_payload([_thread(claim=fragment)]), "235"))

        assert doc["threads"][0]["claim"] == expected, label

    def test_the_note_body_round_trips(self, label: str, fragment: str, expected: str) -> None:
        threads = [_thread(notes=[_note(body=fragment)])]

        doc = yaml.safe_load(format_fix_mr_batch(_payload(threads), "235"))

        assert doc["threads"][0]["notes"][0]["body"] == expected, label

    def test_the_claim_is_one_single_quoted_line(
        self, label: str, fragment: str, expected: str
    ) -> None:
        """A folded scalar scatters the fragment across continuation lines in a
        file whose real keys are spelled exactly like `verdict:`, and
        double-quoted style escapes the text into \\uXXXX sequences. Both still
        parse and both still round-trip; neither is readable, which is what this
        document is for."""
        text = format_fix_mr_batch(_payload([_thread(claim=fragment)]), "235")

        _assert_single_quoted_one_liner(text, "claim", expected, label)

    def test_the_note_body_is_one_single_quoted_line(
        self, label: str, fragment: str, expected: str
    ) -> None:
        """The quoting rule names the claim and every note body together; the
        round-trip test above passes under any style PyYAML considers safe."""
        threads = [_thread(notes=[_note(body=fragment)])]

        text = format_fix_mr_batch(_payload(threads), "235")

        _assert_single_quoted_one_liner(text, "body", expected, label)


class TestEmitterSettings:
    """The yaml.dump settings the one-line single-quoted guarantee rests on."""

    def test_a_non_ascii_claim_stays_single_quoted_rather_than_escaped(self) -> None:
        """`allow_unicode=True`: without it PyYAML escapes the em dash as a
        \\uXXXX sequence, which forces double-quoted style. The round trip is
        lossless either way — what is lost is the operator's ability to read the
        claim at the gate, which is what this document is for."""
        fragment = "**[Major]** — the budget does not meet the rule"

        text = format_fix_mr_batch(_payload([_thread(claim=fragment)]), "235")

        assert "—" in text
        assert "\\u2014" not in text
        _assert_single_quoted_one_liner(text, "claim", fragment, "em dash")

    def test_the_analyzer_and_the_dump_agree_on_allow_unicode(self) -> None:
        """The filter decides what to drop by asking `_ANALYZER` whether the
        style survives, so an analyzer built with a different `allow_unicode`
        than the dump would answer for a document that is not the one emitted —
        it would pass an em dash the dump then escapes."""
        assert _ANALYZER.allow_unicode is True

    @pytest.mark.parametrize(
        "ranges",
        [
            range(0x00, 0x400),  # C0/C1 controls, Latin, Greek
            range(0x2000, 0x2100),  # punctuation, separators, ZWJ/ZWNJ
            range(0xFE00, 0x10000),  # variation selectors, BOM, the noncharacters
            range(0xD7F0, 0xE010),  # the surrogate block and its two edges
        ],
    )
    def test_no_surviving_code_point_can_change_the_emitted_style(self, ranges: range) -> None:
        """The invariant the filter exists for, swept rather than sampled: for
        every code point in these blocks, whatever `_quote()` lets through must
        still emit single-quoted. This is the drift guard — it is derived from
        PyYAML's own analysis, so it keeps holding when PyYAML's printable set
        changes, which a hand-written character list would not."""
        fragment = "claim " + "".join(chr(cp) for cp in ranges) + " end"

        text = format_fix_mr_batch(_payload([_thread(claim=fragment)]), "235")

        emitted = _emitted_lines(text, "claim")
        assert len(emitted) == 1
        value = emitted[0].split(":", 1)[1].strip()
        assert value.startswith("'") and value.endswith("'"), f"demoted: {value[:80]!r}"
        assert yaml.safe_load(text)["threads"][0]["claim"] == str(_quote(fragment))


class TestNoFoldingOnLongText:
    """PyYAML's default width would fold a real claim; the emitter must not."""

    def test_a_long_claim_is_not_wrapped(self) -> None:
        fragment = "word " * 800

        text = format_fix_mr_batch(_payload([_thread(claim=fragment)]), "235")
        doc = yaml.safe_load(text)

        assert doc["threads"][0]["claim"] == fragment.strip()
        claim_lines = [ln for ln in text.splitlines() if ln.lstrip().startswith("claim:")]
        assert len(claim_lines) == 1
        assert len(claim_lines[0]) > 3000

    def test_the_whole_document_parses_with_many_adversarial_threads(self) -> None:
        threads = [
            _thread(
                discussion_id=f"d{n}",
                claim=f"it's note {n}: \"quoted\" --- /close\n\tand a 'dangling",
                notes=[_note(body="```\nx: y\n```", discussion_id=f"d{n}")],
            )
            for n in range(1, 21)
        ]

        doc = yaml.safe_load(format_fix_mr_batch(_payload(threads), "235"))

        assert len(doc["threads"]) == 20
        assert all(row[key] is None for row in doc["threads"] for key in DECISION_FIELDS)


class TestFormatCliWiring:
    """--format routes the one folded payload to the requested serializer."""

    def test_fix_mr_batch_prints_a_parsable_batch(self, tmp_path: Path, capsys) -> None:
        cfg = _write_platform_config(tmp_path)
        args = _args(config=str(cfg), comments=True, format="fix-mr-batch")

        with patch("projctl.cli.TicketLoader") as mock_loader_cls:
            instance = mock_loader_cls.return_value
            instance.load_mr_comments_json.return_value = _payload([_thread()])
            instance.normalize_mr_ref.return_value = "235"
            result = cmd_load(args)

        assert result == 0
        instance.load_mr_comments_json.assert_called_once_with("235")
        # The emitter is handed the resolved iid, not the reference as typed.
        instance.normalize_mr_ref.assert_called_once_with("235")
        doc = yaml.safe_load(capsys.readouterr().out)
        assert doc["mr_number"] == 235
        assert doc["threads"][0]["verdict"] is None

    def test_format_json_matches_the_legacy_json_flag(self, tmp_path: Path, capsys) -> None:
        cfg = _write_platform_config(tmp_path)
        payload = _payload([_thread()])

        outputs = []
        for args in (
            _args(config=str(cfg), comments=True, format="json"),
            _args(config=str(cfg), comments=True, json=True),
        ):
            with patch("projctl.cli.TicketLoader") as mock_loader_cls:
                mock_loader_cls.return_value.load_mr_comments_json.return_value = payload
                assert cmd_load(args) == 0
            outputs.append(capsys.readouterr().out)

        assert outputs[0] == outputs[1]

    def test_naming_both_flags_is_refused(self, tmp_path: Path, capsys) -> None:
        """Two stated intents; honouring one silently emits a document the
        caller did not ask for."""
        cfg = _write_platform_config(tmp_path)
        args = _args(config=str(cfg), comments=True, json=True, format="fix-mr-batch")

        with patch("projctl.cli.TicketLoader") as mock_loader_cls:
            result = cmd_load(args)
            mock_loader_cls.return_value.load_mr_comments_json.assert_not_called()

        assert result == 1
        assert "not both" in capsys.readouterr().err

    # (flag kwargs, the spelling the refusal must name). The two resolve to one
    # value, so nothing downstream can tell them apart — the message is the only
    # place the distinction survives, and naming the wrong one sends the operator
    # to the wrong section of the docs.
    _SPELLINGS = [
        ({"format": "fix-mr-batch"}, "--format fix-mr-batch"),
        ({"format": "json"}, "--format json"),
        ({"json": True}, "--json"),
    ]

    @pytest.mark.parametrize(("flags", "spelling"), _SPELLINGS)
    def test_a_format_without_comments_is_rejected_naming_the_flag_passed(
        self, tmp_path: Path, capsys, flags: Dict[str, Any], spelling: str
    ) -> None:
        cfg = _write_platform_config(tmp_path)
        args = _args(config=str(cfg), comments=False, **flags)

        result = cmd_load(args)

        assert result == 1
        err = capsys.readouterr().err
        assert "--comments" in err
        assert spelling in err

    @pytest.mark.parametrize(("flags", "spelling"), _SPELLINGS)
    def test_a_format_on_a_non_mr_resource_is_rejected_naming_the_flag_passed(
        self, tmp_path: Path, capsys, flags: Dict[str, Any], spelling: str
    ) -> None:
        cfg = _write_platform_config(tmp_path)
        args = _args(
            config=str(cfg),
            resource_type="issue",
            reference="42",
            comments=True,
            **flags,
        )

        result = cmd_load(args)

        assert result == 1
        err = capsys.readouterr().err
        assert "load mr --comments" in err
        assert spelling in err

    @pytest.mark.parametrize(("flags", "spelling"), _SPELLINGS)
    def test_a_format_on_github_is_rejected_naming_the_flag_passed(
        self, tmp_path: Path, capsys, flags: Dict[str, Any], spelling: str
    ) -> None:
        cfg = _write_platform_config(tmp_path, "github")
        args = _args(config=str(cfg), comments=True, **flags)

        result = cmd_load(args)

        assert result == 1
        err = capsys.readouterr().err
        assert "GitLab" in err
        assert spelling in err

    def test_an_unencodable_claim_reports_the_locale_rather_than_a_traceback(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """This is the first machine-readable `load` output that can carry
        non-ASCII — `--json` is ensure_ascii. Under a single-byte stdout the
        write raises, and /fix-mr redirects this to a file, so the operator must
        get the locale and the remedy rather than the bare codec message naming
        a byte offset in a document they never see. The exit code was always 1:
        UnicodeEncodeError is a ValueError subclass, so the arm below it already
        caught this — which is also why the ordering is load-bearing.

        A real encoder rather than a patched `print`: the encode *is* the
        boundary the failure crosses, so mocking it would assert the handler's
        reaction to a synthetic error object instead of to the production write.
        It also makes the no-partial-write property observable, which is what
        /fix-mr Step 1a's redirect depends on."""
        cfg = _write_platform_config(tmp_path)
        args = _args(config=str(cfg), comments=True, format="fix-mr-batch")
        claim = "**[Major]** — the budget does not meet the rule"
        buf = io.BytesIO()

        with patch("projctl.cli.TicketLoader") as mock_loader_cls:
            instance = mock_loader_cls.return_value
            instance.load_mr_comments_json.return_value = _payload([_thread(claim=claim)])
            instance.normalize_mr_ref.return_value = "235"
            stream = io.TextIOWrapper(buf, encoding="ascii", newline="")
            with patch.object(sys, "stdout", stream):
                with caplog.at_level(logging.ERROR, logger="projctl.cli"):
                    result = cmd_load(args)

        assert result == 1
        assert "cannot encode output" in caplog.text
        assert "UTF-8 locale" in caplog.text
        # Read from the stream, not from a mock's constructor argument.
        assert "(ascii)" in caplog.text
        assert buf.getvalue() == b"", "a partial batch reached the redirect target"

    def test_a_plain_load_is_untouched_by_the_format_guard(self, tmp_path: Path) -> None:
        cfg = _write_platform_config(tmp_path)
        args = _args(config=str(cfg), comments=True)

        with patch("projctl.cli.TicketLoader") as mock_loader_cls:
            instance = mock_loader_cls.return_value
            instance.load_mr_comments.return_value = {"mr": {}, "comments": []}
            result = cmd_load(args)

        assert result == 0
        instance.load_mr_comments.assert_called_once_with("235")
        instance.load_mr_comments_json.assert_not_called()


class TestFormatThroughMain:
    """Every other test here hand-builds a SimpleNamespace and so never touches
    the parser — a mutant deleting the --format registration would leave them
    all green. These drive argparse for real."""

    @patch("subprocess.run")
    def test_fix_mr_batch_through_main_emits_the_batch(
        self, mock_run: Mock, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        cfg = _write_platform_config(tmp_path)
        mock_run.side_effect = [
            Mock(stdout=json.dumps(_MR_VIEW), returncode=0),
            Mock(
                stdout=json.dumps([{"id": "d1", "notes": [_raw_note(1, "a claim")]}]), returncode=0
            ),
            Mock(stdout=_current_user(), returncode=0),
        ]

        rc = main(
            ["--config", str(cfg), "load", "mr", "235", "--comments", "--format", "fix-mr-batch"]
        )

        assert rc == 0
        doc = yaml.safe_load(capsys.readouterr().out)
        assert doc["mr_number"] == 235
        assert doc["source_branch"] == "feature/42-fix"
        assert doc["threads"][0]["discussion_id"] == "d1"
        assert doc["threads"][0]["claim"] == "a claim"
        assert doc["threads"][0]["approved"] is None

    @patch("subprocess.run")
    def test_fold_produced_shapes_reach_the_emitter_for_real(
        self, mock_run: Mock, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """The hand-built fixtures elsewhere encode what the fold is *believed*
        to emit. These three shapes only the fold can produce — a general note
        with no diff position, a thread the viewer answered last (skipped, with
        its reason), and a blank-discussion_id note — so they are driven through
        the real fold rather than asserted against a fixture."""
        cfg = _write_platform_config(tmp_path)
        general = _raw_note(1, "a general note")
        general["position"] = {}
        answered = _raw_note(2, "a reviewer question")
        viewer_reply = _raw_note(3, "answered, thanks")
        viewer_reply["author"] = {"username": "astavonin", "name": "Alex Stavonin"}
        mock_run.side_effect = [
            Mock(stdout=json.dumps(_MR_VIEW), returncode=0),
            Mock(
                stdout=json.dumps(
                    [
                        {"id": "", "notes": [general]},
                        {"id": "d2", "notes": [answered, viewer_reply]},
                    ]
                ),
                returncode=0,
            ),
            Mock(stdout=_current_user(), returncode=0),
        ]

        rc = main(
            ["--config", str(cfg), "load", "mr", "235", "--comments", "--format", "fix-mr-batch"]
        )

        assert rc == 0
        rows = yaml.safe_load(capsys.readouterr().out)["threads"]
        assert len(rows) == 2
        blank_id, viewer_answered = rows

        # A general note carries no diff position, so the fold emits "" for both
        # — the one case where `line` is legitimately not an integer.
        assert blank_id["line"] == ""
        assert blank_id["file_path"] == ""
        assert blank_id["skip"] is True
        assert blank_id["skip_reason"] == "blank_discussion_id"

        assert viewer_answered["skip"] is True
        assert viewer_answered["skip_reason"] == "answered_by_viewer"
        assert viewer_answered["discussion_id"] == "d2"
        # Still a full row: a skipped thread is carried for Step 4's census.
        assert all(viewer_answered[key] is None for key in DECISION_FIELDS)

    @patch("subprocess.run")
    def test_an_unnormalized_reference_still_emits_the_resolved_iid(
        self, mock_run: Mock, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """`235`, `!235` and a merge-request URL name one MR, so all three must
        emit one `mr_number` — the field is an identity the consumer compares."""
        cfg = _write_platform_config(tmp_path)
        emitted = []
        for reference in ("235", "!235", "https://gitlab.example.com/g/p/-/merge_requests/235"):
            mock_run.side_effect = [
                Mock(stdout=json.dumps(_MR_VIEW), returncode=0),
                Mock(
                    stdout=json.dumps([{"id": "d1", "notes": [_raw_note(1, "a claim")]}]),
                    returncode=0,
                ),
                Mock(stdout=_current_user(), returncode=0),
            ]

            rc = main(
                [
                    "--config",
                    str(cfg),
                    "load",
                    "mr",
                    reference,
                    "--comments",
                    "--format",
                    "fix-mr-batch",
                ]
            )

            assert rc == 0, reference
            emitted.append(yaml.safe_load(capsys.readouterr().out)["mr_number"])

        assert emitted == [235, 235, 235]

    def test_main_rejects_an_unknown_format(self, tmp_path: Path) -> None:
        cfg = _write_platform_config(tmp_path)

        with pytest.raises(SystemExit):
            main(["--config", str(cfg), "load", "mr", "235", "--comments", "--format", "toml"])
