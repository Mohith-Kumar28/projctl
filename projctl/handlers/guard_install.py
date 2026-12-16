"""`projctl guard install`: write the hook shims and seed the denylist."""

import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

from ..config import ConfigurationError, resolve_guard_state
from ..utils.guard_rules import GuardError, denylist_path, load_denylist, parse_denylist
from .guard import EXIT_CLEAN, EXIT_UNSCANNABLE, git_output

logger = logging.getLogger(__name__)

HOOK_NAMES = ("pre-commit", "commit-msg", "pre-push")
SHIM_MARKER = "projctl-managed-hook-shim"

DENYLIST_TEMPLATE = """\
# Literal terms no guarded repository may publish, one per line.
# This file lives outside every repository; keep it owner-only (mode 600).
#
# Matching is case-insensitive and whole-word; '_' and punctuation end a word.
# A '#' followed by a space or the end of the line opens a comment.
#
#   host.internal.example      # internal hostnames
#   example-employer           # company or group names
#   example-group/telemetry    # internal project namespaces
#   Example Client Ltd         # client names
#   #example-private-channel   # a term that itself begins with '#'
"""


def shim_text(hook: str) -> str:
    """The shim is a function of the hook name alone, so it is identical on every machine."""
    return (
        "#!/bin/sh\n"
        f"# {SHIM_MARKER}\n"
        "command -v projctl >/dev/null 2>&1 || "
        f'{{ echo "{hook}: projctl is not on PATH" >&2; exit 2; }}\n'
        f'exec projctl guard hook {hook} "$@"\n'
    )


def _write_atomically(target: Path, data: bytes, mode: int) -> None:
    """Replace `target` in one step so a failed write leaves it as it was."""
    try:
        descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
            os.chmod(temporary, mode)
            os.replace(temporary, target)
        finally:
            if os.path.lexists(temporary):
                os.unlink(temporary)
    except OSError as err:
        raise GuardError(f"cannot write {target}: {err.strerror}") from err


def _is_managed(hook: Path) -> bool:
    try:
        return SHIM_MARKER.encode() in hook.read_bytes()
    except FileNotFoundError:
        return False


def _backup_path(hook: Path) -> Path:
    candidate = hook.with_name(f"{hook.name}.local.bak")
    number = 0
    while os.path.lexists(candidate):
        number += 1
        candidate = hook.with_name(f"{hook.name}.local.bak.{number}")
    return candidate


# pylint: disable-next=too-few-public-methods  # one command; the class carries dry_run
class GuardInstaller:
    """Installs into the current repository; `dry_run` prints every write and performs none."""

    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run

    def install(self) -> int:
        try:
            hooks, common_dir = self._locate()
            self._warn_if_off()
            for name in HOOK_NAMES:
                self._install_hook(hooks / name)
            self._seed_denylist(common_dir / "proprietary-terms")
        except (GuardError, OSError) as err:
            print(f"guard install: {err}", file=sys.stderr)
            return EXIT_UNSCANNABLE
        return EXIT_CLEAN

    def _say(self, done: str, planned: str) -> None:
        print(f"[DRY RUN] {planned}" if self.dry_run else done)

    def _locate(self) -> "tuple[Path, Path]":
        inside = git_output("rev-parse", "--is-inside-work-tree").strip()
        if inside != b"true":
            raise GuardError("not inside a git work tree")
        common_dir, hooks = (
            Path(os.fsdecode(git_output("rev-parse", "--path-format=absolute", *query)[:-1]))
            for query in (("--git-common-dir",), ("--git-path", "hooks"))
        )
        if common_dir.resolve() not in hooks.resolve().parents:
            raise GuardError(
                f"hooks directory {hooks} is outside {common_dir} (core.hooksPath); shims there "
                "would run in other repositories or be committed. Nothing was written."
            )
        return hooks, common_dir

    def _warn_if_off(self) -> None:
        try:
            state = resolve_guard_state()
        except ConfigurationError as err:
            print(f"! The installed hooks will refuse until this is fixed: {err}", file=sys.stderr)
            return
        if not state.enabled:
            print(
                f"! {state.config_path} sets is_public: false; the installed hooks will stand down",
                file=sys.stderr,
            )

    def _install_hook(self, hook: Path) -> None:
        if os.path.lexists(hook) and not _is_managed(hook):
            backup = _backup_path(hook)
            if not self.dry_run:
                shutil.copy2(hook, backup, follow_symlinks=False)
            self._say(
                f"! Preserved your existing {hook.name} hook at {backup}; it no longer runs",
                f"would preserve the existing {hook.name} hook at {backup}",
            )
        if not self.dry_run:
            hook.parent.mkdir(parents=True, exist_ok=True)
            _write_atomically(hook, shim_text(hook.name).encode(), 0o755)
        self._say(f"✓ Installed {hook}", f"would write {hook}")

    def _seed_denylist(self, per_clone: Path) -> None:
        denylist = denylist_path()
        if os.path.lexists(denylist):
            self._compare_denylists(denylist, per_clone)
            return
        source = per_clone if per_clone.is_file() else None
        origin = str(source) if source else "a comment-only template"
        if not self.dry_run:
            data = source.read_bytes() if source else DENYLIST_TEMPLATE.encode()
            if not denylist.parent.is_dir():
                denylist.parent.mkdir(parents=True, exist_ok=True)
                denylist.parent.chmod(0o700)
            _write_atomically(denylist, data, 0o600)
        self._say(f"✓ Seeded {denylist} from {origin}", f"would seed {denylist} from {origin}")

    @staticmethod
    def _compare_denylists(denylist: Path, per_clone: Path) -> None:
        # Outside the try: a denylist the hooks cannot read must fail the install.
        known = set(load_denylist(denylist))
        if not per_clone.is_file():
            return
        try:
            missing = set(parse_denylist(per_clone.read_text(encoding="utf-8"))) - known
        except (GuardError, OSError, UnicodeDecodeError) as err:
            print(f"! Could not compare {per_clone} with the denylist: {err}", file=sys.stderr)
            return
        if missing:
            print(
                f"! {per_clone} holds {len(missing)} term(s) that {denylist} lacks; "
                "add them by hand",
                file=sys.stderr,
            )
