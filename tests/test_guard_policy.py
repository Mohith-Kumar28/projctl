"""`is_public` resolution and the config search's handling of an opt-out-only project file."""

import re
from pathlib import Path

import pytest

from projctl.config import Config, ConfigurationError, resolve_guard_state
from tests.guard_harness import Sandbox, work_path

pytestmark = pytest.mark.integration


@pytest.fixture(name="repo")
def repo_fixture(sandbox: Sandbox) -> Path:
    return sandbox.init_repo()


def _config(repo: Path, text: str, name: str = "projctl.yaml") -> Path:
    path = repo / name
    path.write_text(text, encoding="utf-8")
    return path


class TestResolveGuardState:
    @pytest.mark.parametrize(
        "text, enabled",
        [
            (None, True),
            ("search: {}\n", True),
            ("is_public: true\n", True),
            ("is_public: yes\n", True),
            ("is_public: on\n", True),
            ("is_public: false\n", False),
            ("is_public: no\n", False),
            ("is_public: off\n", False),
        ],
    )
    def test_boolean_rows(self, repo: Path, text: str, enabled: bool) -> None:
        if text is not None:
            _config(repo, text)

        assert resolve_guard_state(repo).enabled is enabled

    @pytest.mark.parametrize(
        "value, kind",
        [('"false"', "str"), ("0", "int"), ("", "NoneType"), ("[false]", "list"), ("{}", "dict")],
    )
    def test_a_non_boolean_value_names_the_key_type_and_file(
        self, repo: Path, value: str, kind: str
    ) -> None:
        path = _config(repo, f"is_public: {value}\n")

        with pytest.raises(ConfigurationError) as caught:
            resolve_guard_state(repo)

        assert all(part in str(caught.value) for part in ("is_public", kind, str(path)))

    @pytest.mark.parametrize("text", ["is_public: [\n", "- a\n- b\n", "42\n"])
    def test_an_unusable_file_cannot_be_resolved(self, repo: Path, text: str) -> None:
        _config(repo, text)

        with pytest.raises(ConfigurationError):
            resolve_guard_state(repo)

    def test_an_unreadable_file_cannot_be_resolved(self, repo: Path) -> None:
        path = _config(repo, "is_public: false\n")
        path.chmod(0o000)

        with pytest.raises(ConfigurationError):
            resolve_guard_state(repo)

    def test_a_legacy_shape_file_keeps_the_key(self, repo: Path) -> None:
        _config(repo, "labels:\n  default: []\nis_public: false\n", "glab_config.yaml")

        assert resolve_guard_state(repo).enabled is False

    def test_outside_a_repository_is_guarded(self, sandbox: Sandbox) -> None:
        plain = sandbox.root / "plain"
        plain.mkdir()
        _config(plain, "is_public: false\n")

        state = resolve_guard_state(plain)

        assert state.enabled and state.config_path is None

    @pytest.mark.parametrize("source", ["explicit-flag", "user-wide"])
    def test_only_the_project_file_can_turn_the_guard_off(
        self, sandbox: Sandbox, repo: Path, source: str
    ) -> None:
        sandbox.write(repo, "leak.txt", work_path() + "\n")
        args = ["guard", "scan"]
        if source == "explicit-flag":
            elsewhere = sandbox.write(sandbox.root, "off.yaml", "is_public: false\n")
            args = ["--config", str(elsewhere), *args]
        else:
            sandbox.write(sandbox.home, ".config/projctl/config.yaml", "is_public: false\n")

        assert sandbox.projctl(repo, *args).returncode == 1


class TestOptOutOnlyProjectFile:
    USER_CONFIG = (
        "platform: gitlab\ngitlab:\n  default_group: g/p\n  labels:\n    default: [from-user]\n"
    )

    @pytest.fixture(autouse=True)
    def _user_config(self, repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        user = Path.home() / ".config" / "projctl" / "config.yaml"
        user.parent.mkdir(parents=True)
        user.write_text(self.USER_CONFIG, encoding="utf-8")
        monkeypatch.chdir(repo)

    @pytest.mark.parametrize("name", ["projctl.yaml", "glab_config.yaml"])
    def test_search_falls_through_to_the_user_config(self, repo: Path, name: str) -> None:
        _config(repo, "is_public: false\n", name)

        config = Config()

        assert config.loaded_config_path == Path.home() / ".config" / "projctl" / "config.yaml"
        assert config.get_default_labels() == ["from-user"]

    def test_help_marks_the_user_config_active_past_an_opt_out_only_file(
        self, sandbox: Sandbox, repo: Path
    ) -> None:
        sandbox.write(sandbox.home, ".config/projctl/config.yaml", self.USER_CONFIG)
        _config(repo, "is_public: false\n")

        out = sandbox.projctl(repo, "--help", check=True).stdout

        user = sandbox.home / ".config" / "projctl" / "config.yaml"
        assert f"Active: {user.resolve()}" in out
        assert re.search(r"config\.yaml \(user config\)\s+← active", out)

    def test_a_project_file_with_any_other_key_wins(self, repo: Path) -> None:
        path = _config(repo, "is_public: false\nsearch: {}\n")

        assert Config().loaded_config_path == path

    def test_an_explicit_path_is_loaded_as_given(self, repo: Path) -> None:
        path = _config(repo, "is_public: false\n")

        assert Config(path).loaded_config_path == path
