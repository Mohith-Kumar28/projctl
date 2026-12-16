"""`projctl guard scan` and `projctl guard hook`: collect texts from git or disk and judge them."""

import logging
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Sequence, TextIO, Tuple

from ..config import resolve_guard_state
from ..utils.guard_rules import (
    Finding,
    GuardError,
    LabelledText,
    build_rule_set,
    denylist_path,
    format_report,
    guarded_notice,
    off_notice,
)

logger = logging.getLogger(__name__)

EXIT_CLEAN = 0
EXIT_FINDING = 1
EXIT_UNSCANNABLE = 2

_BINARY_PROBE = 8000
_SYMLINK_MODE = "120000"
_GITLINK_MODE = "160000"
_SCISSORS = " ------------------------ >8 ------------------------"
# The characters git picks from under core.commentChar=auto.
_AUTO_COMMENT_CHARS = "#;@!$%^&|:"
_IDENTITY = re.compile(r"^(author|committer|tagger) ")

# (mode, object id, path) of one added, modified or typechanged entry.
_Change = Tuple[str, str, bytes]


def git_output(
    *args: str, stdin: Optional[bytes] = None, ok: Sequence[int] = (0,), cwd: Optional[bytes] = None
) -> bytes:
    """Run git and return stdout; a missing git or a status outside `ok` raises GuardError."""
    # Replace refs would make the guard read other bytes than git records and pushes.
    command = ["git", "--no-replace-objects", *args]
    try:
        result = subprocess.run(command, capture_output=True, input=stdin, check=False, cwd=cwd)
    except OSError as err:
        raise GuardError(f"git could not be run: {err}") from err
    if result.returncode not in ok:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise GuardError(f"git {args[0]} failed with status {result.returncode}: {detail}")
    return result.stdout


def _read_objects(object_ids: Sequence[str]) -> Iterator[Tuple[str, bytes]]:
    """Yield (object id, content) for each requested object, in order."""
    if not object_ids:
        return
    request = "".join(f"{oid}\n" for oid in object_ids).encode("ascii")
    output = git_output("cat-file", "--batch", stdin=request)
    offset = 0
    for oid in object_ids:
        end = output.find(b"\n", offset)
        header = output[offset:end].split() if end >= 0 else []
        if len(header) != 3:
            raise GuardError(f"git cat-file: object {oid} is missing")
        size = int(header[2])
        content = output[end + 1 : end + 1 + size]
        if len(content) != size:
            raise GuardError(f"git cat-file: object {oid} was truncated")
        offset = end + 1 + size + 1
        yield oid, content


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _is_binary(data: bytes) -> bool:
    return b"\0" in data[:_BINARY_PROBE]


def _empty_tree() -> str:
    return _decode(git_output("hash-object", "-t", "tree", "--stdin", stdin=b"")).strip()


def _parse_raw_diff(output: bytes) -> List[_Change]:
    """Parse `--raw -z --no-renames` records: metadata, NUL, path, NUL."""
    fields = output.split(b"\0")[:-1]
    changes = []
    for meta, path in zip(fields[::2], fields[1::2]):
        parts = meta.decode("ascii").split()
        changes.append((parts[1], parts[3], path))
    return changes


def _path_text(prefix: str, path: str) -> LabelledText:
    return LabelledText(f"{prefix}file name {path}", path, secrets=False, numbered=False)


def _blob_texts(prefix: str, changes: Sequence[_Change]) -> Iterator[LabelledText]:
    """Yield the path and the content of every change."""
    wanted = []
    for mode, oid, raw_path in changes:
        if mode == _GITLINK_MODE:
            continue
        path = _decode(raw_path)
        yield _path_text(prefix, path)
        wanted.append((mode, oid, path))
    for (mode, _, path), (_, content) in zip(wanted, _read_objects([w[1] for w in wanted])):
        if not _is_binary(content):
            yield LabelledText(f"{prefix}{path}", _decode(content), symlink=mode == _SYMLINK_MODE)


def index_texts() -> Iterator[LabelledText]:
    """Staged blobs and paths, from the index git names in GIT_INDEX_FILE."""
    head = _decode(git_output("rev-parse", "--verify", "-q", "HEAD", ok=(0, 1))).strip()
    changes = _parse_raw_diff(
        git_output(
            "diff-index", "--cached", "--raw", "--no-abbrev", "-z", "--no-renames",
            "--diff-filter=AMT", head or _empty_tree(), "--",
        )
    )  # fmt: skip
    logger.debug("guard: %d staged change(s)", len(changes))
    yield from _blob_texts("", changes)


def sweep_texts() -> Iterator[LabelledText]:
    """Tracked and untracked-not-ignored files under the worktree root, read from disk."""
    root = git_output("rev-parse", "--show-toplevel").rstrip(b"\n")
    listing = git_output("ls-files", "-z", "--cached", "--others", "--exclude-standard", cwd=root)
    paths = list(dict.fromkeys(listing.split(b"\0")[:-1]))
    logger.debug("guard: %d file(s) to sweep", len(paths))
    for raw_path in paths:
        path = _decode(raw_path)
        full = os.path.join(root, raw_path)
        try:
            mode = os.lstat(full).st_mode
            if stat.S_ISDIR(mode):
                continue
            if stat.S_ISLNK(mode):
                content, symlink = os.readlink(full), True
            elif stat.S_ISREG(mode):
                with open(full, "rb") as handle:
                    content, symlink = handle.read(), False
            else:
                raise GuardError(f"cannot read {path}: not a regular file")
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as err:
            raise GuardError(f"cannot read {path}: {err.strerror}") from err
        yield _path_text("", path)
        if not _is_binary(content):
            yield LabelledText(path, _decode(content), symlink=symlink)


def _comment_prefix(lines: Sequence[str]) -> str:
    """The prefix git strips from this message; empty when it added no comment lines."""
    configured = git_output(
        "config", "--get-regexp", "^core\\.comment(char|string)$", ok=(0, 1)
    ).splitlines()
    if not configured or configured[-1].split(b" ", 1)[-1].lower() != b"auto":
        # Asking git covers core.commentString on exactly the versions that honour it.
        return _decode(git_output("stripspace", "--comment-lines", stdin=b"x\n"))[: -len(" x\n")]
    # git does not report its automatic choice, so read it off the template it appended.
    for line in lines:
        head = line[:1]
        if head and head in _AUTO_COMMENT_CHARS and line.rstrip("\r") == head + _SCISSORS:
            return head
    last = next((line for line in reversed(lines) if line.strip()), "")
    return last[:1] if last[:1] in _AUTO_COMMENT_CHARS else ""


def message_text(message_file: Path) -> LabelledText:
    """The commit message as git will read it: no comment lines, nothing below the scissors."""
    try:
        content = message_file.read_bytes()
    except OSError as err:
        raise GuardError(f"cannot read the message file {message_file}: {err}") from err
    lines = _decode(content).split("\n")
    comment = _comment_prefix(lines)
    kept = []
    for line in lines:
        if comment and line.rstrip("\r") == comment + _SCISSORS:
            break
        # Blanked rather than dropped so reported line numbers match the file.
        kept.append("" if comment and line.startswith(comment) else line)
    return LabelledText("message", "\n".join(kept))


def _object_texts(label: str, content: str) -> Iterator[LabelledText]:
    """Identity lines and message of a commit or tag object."""
    headers, _, message = content.partition("\n\n")
    for line in headers.split("\n"):
        if _IDENTITY.match(line):
            kind, _, value = line.partition(" ")
            yield LabelledText(f"{label} {kind}", value, secrets=False, numbered=False)
        elif line.startswith("tag "):
            yield LabelledText(f"{label} name", line[4:], secrets=False, numbered=False)
    yield LabelledText(f"{label} message", message)


def _peel_tags(object_id: str) -> Tuple[List[LabelledText], str]:
    """Return the text of every annotated tag above a ref's target, and its commit if it has one.
    A ref naming a tree or blob with no tag object has nothing to scan and is refused."""
    texts: List[LabelledText] = []
    while True:
        kind = _decode(git_output("cat-file", "-t", object_id)).strip()
        if kind == "commit":
            return texts, object_id
        if kind != "tag":
            if texts:
                return texts, ""
            raise GuardError(f"cannot scan a pushed {kind} ({object_id})")
        _, content = next(_read_objects([object_id]))
        text = _decode(content)
        texts.extend(_object_texts(f"tag {object_id[:8]}", text))
        object_id = text.split("\n", 1)[0].split(" ", 1)[1]


def _commit_texts(oid: str, content: str) -> Iterator[LabelledText]:
    """One commit's identity and message lines, and what it adds against its first parent."""
    label = oid[:8]
    yield from _object_texts(label, content)
    headers = content.partition("\n\n")[0].split("\n")
    parent = next((h.split(" ")[1] for h in headers if h.startswith("parent ")), "")
    changes = _parse_raw_diff(
        git_output(
            "diff-tree", "-r", "--raw", "--no-abbrev", "-z", "--no-renames",
            "--diff-filter=AMT", parent or _empty_tree(), oid, "--",
        )
    )  # fmt: skip
    yield from _blob_texts(f"{label} ", changes)


def push_texts(ref_lines: str) -> Iterator[LabelledText]:
    """Ref names, tag text and every commit not yet on any remote, for each ref pushed."""
    scanned_commits: set = set()
    for ref_line in ref_lines.splitlines():
        fields = ref_line.split(" ")
        if len(fields) != 4:
            raise GuardError(f"unrecognized pre-push ref line: {ref_line!r}")
        local_ref, local_oid, remote_ref, _ = fields
        if not local_oid.strip("0"):
            continue
        for ref in (local_ref, remote_ref):
            yield LabelledText(f"ref {ref}", ref, secrets=False, numbered=False)
        tag_texts, tip = _peel_tags(local_oid)
        yield from tag_texts
        if not tip:
            continue
        listing = _decode(git_output("rev-list", tip, "--not", "--remotes", "--"))
        commits = [oid for oid in listing.split() if oid not in scanned_commits]
        scanned_commits.update(commits)
        for oid, content in list(_read_objects(commits)):
            yield from _commit_texts(oid, _decode(content))


def _emit(message: str, stream: TextIO) -> None:
    """Print without letting a narrow locale encoding turn a report into a traceback."""
    encoding = stream.encoding or "utf-8"
    print(message.encode(encoding, "replace").decode(encoding), file=stream)


class GuardHandler:
    """Runs one scan and maps the outcome to the exit code: 0 clean or off, 1 finding, 2 failed."""

    def scan(self) -> int:
        return self._run("pre-commit", "working tree", sweep_texts, announce_clean=True)

    def pre_commit(self) -> int:
        return self._run("pre-commit", "staged content", index_texts)

    def commit_msg(self, message_file: Path) -> int:
        return self._run("commit-msg", "commit message", lambda: [message_text(message_file)])

    def pre_push(self, ref_lines: str) -> int:
        return self._run("pre-push", "commits being pushed", lambda: push_texts(ref_lines))

    def _run(
        self,
        prefix: str,
        what: str,
        collect: Callable[[], "Iterator[LabelledText] | List[LabelledText]"],
        announce_clean: bool = False,
    ) -> int:
        try:
            state = resolve_guard_state()
            logger.debug(
                "guard: %s (%s), config %s",
                "on" if state.enabled else "off",
                state.reason,
                state.config_path,
            )
            if not state.enabled:
                _emit(off_notice(state.config_path), sys.stderr)
                return EXIT_CLEAN
            denylist = denylist_path()
            findings: List[Finding] = []
            with build_rule_set(denylist) as rules:
                term_count = len(rules.terms)
                if not term_count:
                    _emit(
                        f"{prefix}: no denylist terms at {denylist} — "
                        "literal-term checking is OFF",
                        sys.stderr,
                    )
                for item in collect():
                    findings.extend(rules.scan(item))
        except Exception as err:  # pylint: disable=broad-except  # exit 1 would claim a finding
            _emit(f"{prefix}: could not scan: {err}", sys.stderr)
            return EXIT_UNSCANNABLE

        if findings:
            report = format_report(prefix, what, findings, denylist)
            _emit(f"{report}\n{self._remediation(prefix, denylist)}", sys.stdout)
            _emit(guarded_notice(state.config_path), sys.stdout)
            return EXIT_FINDING
        if announce_clean:
            _emit(
                f"{prefix}: working tree clean ({term_count} denylist term(s) active)", sys.stdout
            )
        return EXIT_CLEAN

    @staticmethod
    def _remediation(prefix: str, denylist: Path) -> str:
        bypass = "git push --no-verify" if prefix == "pre-push" else "git commit --no-verify"
        return (
            "\nReplace the above with generic equivalents\n"
            "(gitlab.example.com, mygroup/myproject, /home/alice/projects/...) before\n"
            "publishing — a push makes the disclosure permanent in git history.\n\n"
            f"  Add a denylist term:  echo 'the-term' >> {denylist}\n"
            "  The work-path pattern is hardcoded; edit projctl/utils/guard_rules.py to change it.\n"
            "  To go ahead anyway, disabling EVERY check of this hook:\n"
            f"      {bypass}"
        )
