"""The posting commands' guard check, run before their first API call."""

import sys
from pathlib import Path
from typing import Iterator, Mapping, Union

import yaml

from ..config import resolve_guard_state
from .guard_rules import (
    LabelledText,
    build_rule_set,
    denylist_path,
    format_report,
    guarded_notice,
    off_notice,
)


class OutboundBlocked(ValueError):
    """The text must not be posted; a ValueError so every posting command already exits 1."""


def _parsed_strings(content: str) -> Iterator[str]:
    """Every key and value string of a YAML document; nothing if it does not parse."""
    try:
        pending = [yaml.safe_load(content)]
    except yaml.YAMLError:
        return  # the command parses it too and posts nothing
    seen = set()  # anchors can make the document refer to itself
    while pending:
        node = pending.pop()
        if isinstance(node, str):
            yield node
        elif isinstance(node, (dict, list)) and id(node) not in seen:
            seen.add(id(node))
            pending.extend([*node, *node.values()] if isinstance(node, dict) else node)


def check_outbound(texts: Mapping[str, Union[str, Path, None]]) -> None:
    """Raise OutboundBlocked on a finding or a failed scan of text about to be sent.
    A Path is YAML, matched as written and parsed; None and missing files are skipped."""
    present = {
        label: value
        for label, value in texts.items()
        if value is not None and not (isinstance(value, Path) and not value.exists())
    }
    if not present:
        return
    try:
        state = resolve_guard_state()
        if not state.enabled:
            print(off_notice(state.config_path), file=sys.stderr)
            return
        denylist = denylist_path()
        findings = []
        with build_rule_set(denylist) as rules:
            for label, value in present.items():
                if not isinstance(value, Path):
                    findings.extend(rules.scan(LabelledText(label, value)))
                    continue
                content = value.read_bytes().decode("utf-8", errors="replace")
                found = rules.scan(LabelledText(label, content))
                # Escapes and folding can spell in the posted string what no file line shows.
                if not found:
                    for text in _parsed_strings(content):
                        item = LabelledText(f"{label} (parsed YAML)", text, numbered=False)
                        found.extend(rules.scan(item))
                findings.extend(found)
    except Exception as err:  # pylint: disable=broad-except  # any fault must refuse the post
        raise OutboundBlocked(f"guard could not scan, nothing was posted: {err}") from err
    if findings:
        report = format_report("guard", "text to be posted", findings, denylist)
        raise OutboundBlocked(f"{report}\nNothing was posted.\n{guarded_notice(state.config_path)}")
