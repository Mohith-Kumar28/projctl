"""Secret detection through detect-secrets; the only module that imports it."""

from types import TracebackType
from typing import Any, ContextManager, Dict, List, Optional, Tuple, Type

from detect_secrets.core.plugins.util import get_mapping_from_secret_type_to_class
from detect_secrets.core.scan import scan_line
from detect_secrets.settings import transient_settings

from .guard_rules import GuardError

# The entropy, keyword and public-IP plugins are left out: they flag SHAs and prose.
PLUGINS = (
    "ArtifactoryDetector",
    "AWSKeyDetector",
    "AzureStorageKeyDetector",
    "BasicAuthDetector",
    "CloudantDetector",
    "DiscordBotTokenDetector",
    "GitHubTokenDetector",
    "GitLabTokenDetector",
    "IbmCloudIamDetector",
    "IbmCosHmacDetector",
    "JwtTokenDetector",
    "MailchimpDetector",
    "NpmDetector",
    "OpenAIDetector",
    "PrivateKeyDetector",
    "PypiTokenDetector",
    "SendGridDetector",
    "SlackDetector",
    "SoftlayerDetector",
    "SquareOAuthDetector",
    "StripeDetector",
    "TelegramBotTokenDetector",
    "TwilioKeyDetector",
)


class SecretScanner:
    """Scans lines inside one detect-secrets settings scope, restored on exit."""

    def __init__(self) -> None:
        self.plugins = PLUGINS
        self._scope: Optional[ContextManager[Any]] = None
        # A push repeats most lines once per commit that touched their file.
        self._found: Dict[str, List[Tuple[str, Optional[str]]]] = {}

    def __enter__(self) -> "SecretScanner":
        classes: List[type] = list(get_mapping_from_secret_type_to_class().values())
        registered = {cls.__name__ for cls in classes}
        missing = sorted(set(self.plugins) - registered)
        if missing:
            raise GuardError(f"detect-secrets is missing plugin(s): {', '.join(missing)}")
        # No filters_used: the default filters stay, and the verifying (network) one is not among them.
        self._scope = transient_settings({"plugins_used": [{"name": n} for n in self.plugins]})
        self._scope.__enter__()
        self._found.clear()
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        if self._scope is not None:
            scope, self._scope = self._scope, None
            scope.__exit__(exc_type, exc, traceback)

    def scan(self, line: str) -> List[Tuple[str, Optional[str]]]:
        """Return (secret type, secret value) for every secret on the line."""
        if line not in self._found:
            self._found[line] = [(found.type, found.secret_value) for found in scan_line(line)]
        return self._found[line]
