"""Shared harness for the leak-guard tests: scratch HOME, a `projctl` wrapper and sample data.

Every sample that the guard would flag is assembled at runtime, so this module and the tests
that import it pass the guard themselves.
"""

import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent

TERM_CLIENT = "zorb" + "latt"
TERM_HOST = "quux" + "corp.example"
TERM_PHRASE = "Blue " + "Walrus Ltd"
TERM_HASH = "#" + "zorb-secret-tag"
TERM_DOTTED = "zorb" + ".corp"
TERM_BRACKETED = "zorb" + "[internal]"
TERM_FRENCH = "éco" + "le"
TERM_RUSSIAN = "ёж" + "ик"
TERM_GERMAN = "stra" + "ße"
TERM_ACCENTED = "Ren" + "é" + "ville"

TERMS = tuple(value for name, value in list(globals().items()) if name.startswith("TERM_"))


def work_path(user: str = "alice", tail: str = "secretproj/x") -> str:
    return "/".join(["", "home", user, "wo" + "rk", tail])


def secret_samples() -> Dict[str, str]:
    """One sample line per curated detector, keyed by the detector's secret type."""
    return {
        "GitHub Token": "token = " + "gh" + "p_" + "a1B2" * 9,
        "GitLab Token": "token = " + "gl" + "pat-" + "Ab1_" * 5,
        "AWS Access Key": "key = " + "AK" + "IA" + "ABCDEFGHIJKLMNOP",
        "Slack Token": "xo" + "xb-" + "123456789012-123456789012-" + "abcdEFGH" * 3,
        "Private Key": "-----BEGIN " + "RSA PRIVATE KEY-----",
        "Basic Auth Credentials": "url = https://user:" + "s3cretpw" + "@host.example.org/x",
        "JSON Web Token": "jwt = "
        + "eyJhbGciOiJIUzI1NiJ9"
        + "."
        + "eyJzdWIiOiIxMjM0NTY3ODkwIn0"
        + "."
        + "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "NPM tokens": "//registry.npmjs.org/:_authToken=" + "np" + "m_" + "A1b2" * 9,
        "Artifactory Credentials": "token = " + "AK" + "C" + "a1B2c3D4e5F6",
        "Azure Storage Account access key": "Account" + "Key=" + "Ab1+" * 22,
        "Cloudant Credentials": "cloudant_password = " + "0a1b" * 16,
        "Discord Bot Token": "M" + "aB1" * 8 + "." + "aB1cD2" + "." + "aB1" * 9,
        "IBM Cloud IAM Key": "ibm_cloud_iam_key = " + "aB1_" * 11,
        "IBM COS HMAC Credentials": "cos_secret_access_key = " + "0a1b" * 12,
        "Mailchimp Access Key": "0a1b" * 8 + "-us" + "12",
        "OpenAI Token": "s" + "k-" + "aB1c2" * 4 + "T3Blbk" + "FJ" + "dE3f4" * 4,
        "PyPI Token": "py" + "pi-" + "AgEIcHlwaS5vcmc" + "aB1c2" * 14,
        "SendGrid API Key": "S" + "G." + "a" * 22 + "." + "b" * 43,
        "SoftLayer Credentials": "softlayer_api_key = " + "a1b2" * 16,
        "Square OAuth Secret": "sq0" + "csp-" + "aB1" * 14 + "a",
        "Stripe Access Key": "sk" + "_live_" + "aB1c" * 6,
        "Telegram Bot Token": "123456789" + ":" + "aB1c2" * 7,
        "Twilio API Key": "S" + "K" + "0a1b" * 8,
    }


@dataclass
class Sandbox:
    """A scratch HOME plus the environment every git and projctl subprocess runs under."""

    root: Path
    home: Path = field(init=False)
    bin: Path = field(init=False)

    def __post_init__(self) -> None:
        self.home = self.root / "home"
        self.bin = self.root / "bin"
        self.home.mkdir(parents=True, exist_ok=True)
        self.bin.mkdir(parents=True, exist_ok=True)
        (self.home / ".gitconfig").write_text(
            "[user]\n\tname = Test\n\temail = test@example.com\n"
            "[init]\n\tdefaultBranch = main\n[commit]\n\tgpgsign = false\n",
            encoding="utf-8",
        )
        self.write_executable(
            self.bin / "projctl",
            "#!/bin/sh\n" '[ -n "$GUARD_FAULT_BIN" ] && PATH="$GUARD_FAULT_BIN:$PATH"\n'
            # -c puts the cwd on sys.path, so a scratch repository could shadow projctl.
            f'exec "{sys.executable}" -c \'import sys; sys.path[0] = "{REPO_ROOT}"; '
            'from projctl.cli import main; sys.exit(main())\' "$@"\n',
        )

    @staticmethod
    def write_executable(path: Path, text: str) -> None:
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)

    def env(self, extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("GIT_", "COV_CORE_", "XDG_"))
        }
        env.update(
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.home / ".config"),
                "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig"),
                "GIT_CONFIG_SYSTEM": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                # Only the wrapper: a user-installed projctl must never serve a hook here.
                "PATH": f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin",
            }
        )
        env.update(extra or {})
        return env

    def run(
        self,
        cwd: Path,
        args: List[str],
        *,
        check: bool = False,
        env: Optional[Mapping[str, str]] = None,
        stdin: Optional[str] = None,
    ) -> "subprocess.CompletedProcess[str]":
        return subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=check,
            env=self.env(env),
            input=stdin,
        )

    def git(self, repo: Path, *args: str, **kwargs) -> "subprocess.CompletedProcess[str]":
        kwargs.setdefault("check", True)
        return self.run(repo, ["git", *args], **kwargs)

    def projctl(self, cwd: Path, *args: str, **kwargs) -> "subprocess.CompletedProcess[str]":
        return self.run(cwd, [str(self.bin / "projctl"), *args], **kwargs)

    def init_repo(self, name: str = "repo", *extra: str) -> Path:
        repo = self.root / name
        repo.mkdir()
        self.git(repo, "init", "-q", *extra, ".")
        return repo

    def install_guard(self, repo: Path) -> "subprocess.CompletedProcess[str]":
        return self.projctl(repo, "guard", "install", check=True)

    @property
    def denylist_path(self) -> Path:
        return self.home / ".config" / "projctl" / "denylist"

    def denylist(self, *terms: str, raw: Optional[bytes] = None) -> Path:
        path = self.denylist_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw if raw is not None else "".join(f"{t}\n" for t in terms).encode())
        path.chmod(0o600)
        return path

    def write(self, repo: Path, name: str, content: str) -> Path:
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def stage(self, repo: Path, name: str, content: str) -> None:
        self.write(repo, name, content)
        self.git(repo, "add", "--", f"./{name}")

    def seed(self, repo: Path, name: str = "seed.py", content: str = "x = 1\n") -> None:
        self.stage(repo, name, content)
        self.git(repo, "commit", "-q", "--no-verify", "-m", "seed")

    def commit(self, repo: Path, *args: str, **kwargs) -> "subprocess.CompletedProcess[str]":
        return self.git(repo, "commit", *(args or ("-m", "change")), check=False, **kwargs)

    def assert_refused(
        self, repo: Path, result: "subprocess.CompletedProcess[str]", before: str, source: str
    ) -> None:
        """A refusal for a finding, not a hook that merely failed."""
        output = result.stdout + result.stderr
        assert result.returncode != 0, output
        assert "proprietary identifiers found" in output
        assert source in output
        assert self.head(repo) == before

    def head(self, repo: Path) -> str:
        return self.git(repo, "rev-parse", "--verify", "-q", "HEAD", check=False).stdout.strip()
