"""What Answerable may post: the link allow-list, sensitive paths, and suggestions.

:class:`OutputPolicy` bundles the settings that decide how model-written text
is cleaned (:func:`answerable.sanitize.clean_model_text`) and whether a code
suggestion may be posted.  Build one with :meth:`OutputPolicy.from_settings`;
``OutputPolicy()`` is the policy of the built-in defaults (links to
github.com only, the built-in sensitive paths).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from answerable.paths import DEFAULT_SENSITIVE, PathMatcher, sensitive_matcher
from answerable.provider import github_host
from answerable.sanitize import (
    DEFAULT_LINK_HOSTS,
    clean_model_text,
    has_token,
)
from answerable.settings import FILE_OFF, Settings

# Characters that make code read differently from how it runs (Trojan Source).
_BIDI_AND_INVISIBLE = frozenset(
    [*range(0x200B, 0x2010), *range(0x202A, 0x202F), *range(0x2066, 0x206A), 0xFEFF]
)


@dataclass
class OutputPolicy:
    """How to clean model text, and which suggestions to post.

    ``rewritten`` counts the cleaned strings that changed, for the run report.
    """

    hosts: frozenset[str] = DEFAULT_LINK_HOSTS
    sensitive: PathMatcher = field(default=DEFAULT_SENSITIVE)
    rewritten: int = 0

    @classmethod
    def from_settings(cls, settings: Settings) -> OutputPolicy:
        """The GitHub host and ``allowed_link_domains`` for links;
        ``sensitive_paths``, ``config_path`` and the instructions and learnings
        files added to the built-in sensitive paths."""
        host = github_host(settings).split(":", 1)[0]
        hosts = frozenset({host, *(h.lower() for h in settings.get_list("allowed_link_domains"))})
        files = [
            "/" + path.lstrip("/")
            for path in (settings.get_str("instructions_file"), settings.get_str("learnings_file"))
            if path and path != FILE_OFF
        ]
        sensitive = sensitive_matcher(
            [*settings.get_list("sensitive_paths"), *files], settings.get_str("config_path"),
        )
        return cls(hosts=hosts, sensitive=sensitive)

    def clean(self, text: object, *, one_line: bool = False) -> str:
        """*text* cleaned for posting (``""`` for anything but text)."""
        if not isinstance(text, str):
            return ""
        cleaned = clean_model_text(text, one_line=one_line, allowed_hosts=self.hosts)
        if cleaned.changes:
            self.rewritten += 1
        return cleaned.text

    def reclean(self, text: object, one_line: bool = False) -> str:
        """*text* cleaned again, as before posting (``""`` for anything but
        text); not counted in ``rewritten``.

        Takes the same arguments as :data:`answerable.bodies.Clean`.
        """
        if not isinstance(text, str):
            return ""
        return clean_model_text(text, one_line=one_line, allowed_hosts=self.hosts).text

    def suggestion(self, code: object, file: str) -> str | None:
        """*code* if it may be posted as a one-click suggestion on *file*, else ``None``.

        Refused: a suggestion holding a code fence or ``<!--``, bidirectional
        or invisible characters, or a credential, and any suggestion on a
        sensitive path.  The finding then shows its fix plan instead.
        """
        if not isinstance(code, str) or not code.strip():
            return None
        if "```" in code or "<!--" in code or has_token(code):
            return None
        if any(ord(ch) in _BIDI_AND_INVISIBLE for ch in code):
            return None
        if self.sensitive.matches(file):
            return None
        return code
