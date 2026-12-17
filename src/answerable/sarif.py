"""The SARIF 2.1.0 file of a review (``sarif_file``), for code scanning.

One run, one result per finding the review stands behind
(:data:`~answerable.ledger.STANDING`): posted now, already on the pull
request, tracked by an issue or escalated.  Refuted findings, and those the
noise settings held back (``max_findings`` included), are left out, as they
are from the pull request.

Model text goes only into ``message.text``, never ``message.markdown``: entities
the cleaning wrote are decoded, credentials scrubbed, and square brackets
escaped, so no text becomes an embedded link.  Every result has a location:
its file is one the diff's file headers say it adds or changes (never a line
inside a hunk), so no URI comes from the model; the URI is percent-encoded.
Code scanning refuses a whole file that holds a result with no location, so
a finding on any other file is left out, and the run's
``properties.findingsWithoutLocation`` counts it.  Rule ids are the
categories (``answerable/<category>``); a result's level is its severity's
(``bug`` error, ``suggestion`` warning, ``nit`` note).
"""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import quote

from answerable.ledger import ExportMeta, FindingsLedger
from answerable.noise import normalize_category, normalize_confidence
from answerable.sanitize import scrub_secrets
from answerable.settings import CATEGORIES
from answerable.shard import git_name

SARIF_SCHEMA = "https://json.schemastore.org/sarif-2.1.0.json"
INFORMATION_URI = "https://github.com/thomas-sodon/answerable-ai-review"
# Most characters of one result's message.
MAX_MESSAGE_CHARS = 4000

LEVELS = {"bug": "error", "suggestion": "warning", "nit": "note"}

_RULE_TEXT: dict[str, str] = {
    "logic": "Logic error",
    "security": "Security issue",
    "concurrency": "Concurrency issue",
    "error-handling": "Error handling issue",
    "performance": "Performance issue",
    "data": "Data handling issue",
    "api": "API contract issue",
    "test": "Test issue",
    "other": "Other defect",
}
_RULE_HELP = (
    "Found by Answerable's AI review and checked by a second session that tried to "
    "disprove it. Answer it on the pull request: fix it, or reply why it is not a defect."
)

# Header lines naming a path a unified diff leaves in place after the change:
# added or changed ("+++ b/<path>"), renamed to, copied to.
_HEAD_PATH_RE = re.compile(r"^(\+\+\+|rename to|copy to) (.+)$")


def _plain_path(path: str) -> bool:
    """Whether *path* is a plain relative path: no leading ``/``, no
    backslash, and no empty, ``.`` or ``..`` segment."""
    return "\\" not in path and all(part not in ("", ".", "..") for part in path.split("/"))


def head_paths(diff: str) -> set[str]:
    """Every path *diff* adds, changes, renames to or copies to.

    Only a file's header lines count, those between its ``diff --git`` line
    and its first hunk: a line inside a hunk is the pull request's content,
    and an added line ``++ b/x`` shows as ``+++ b/x``.  A hunk line never
    starts with ``diff --git``.  Names are read as git writes them
    (:func:`~answerable.shard.git_name`): C-quoted ones decoded, without the
    tab after a ``+++`` name with a space.  Only plain relative paths count.
    """
    paths: set[str] = set()
    in_header = True
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            in_header = True
        elif line.startswith("@@"):
            in_header = False
        elif in_header and (m := _HEAD_PATH_RE.match(line)):
            name = git_name(m.group(2))
            if m.group(1) == "+++":
                name = name[2:] if name.startswith("b/") else ""
            if name and _plain_path(name):
                paths.add(name)
    return paths


def message_text(*parts: object) -> str:
    """*parts* (title, description, fix plan) as one plain-text SARIF message.

    Entities are decoded, credentials scrubbed, control characters but
    newline and tab dropped, and ``[`` and ``]`` escaped with a backslash
    (SARIF's embedded links).  At most :data:`MAX_MESSAGE_CHARS` characters.
    """
    texts = []
    for part in parts:
        if not isinstance(part, str) or not part.strip():
            continue
        text = html.unescape(part)
        text = "".join(ch for ch in text if ch in "\n\t" or (ord(ch) >= 32 and ord(ch) != 127))
        texts.append(scrub_secrets(text.strip()))
    joined = "\n\n".join(texts) or "Finding"
    if len(joined) > MAX_MESSAGE_CHARS:
        joined = joined[: MAX_MESSAGE_CHARS - 3].rstrip() + "..."
    return joined.replace("[", "\\[").replace("]", "\\]")


def _location(file: object, line: object, paths: set[str]) -> dict[str, Any] | None:
    if not isinstance(file, str) or file not in paths:
        return None
    physical: dict[str, Any] = {
        "artifactLocation": {"uri": quote(file, safe="/"), "uriBaseId": "%SRCROOT%"},
    }
    if isinstance(line, int) and not isinstance(line, bool) and line > 0:
        physical["region"] = {"startLine": line}
    return {"physicalLocation": physical}


def unlocated_findings(document: dict[str, Any]) -> int:
    """How many standing findings :func:`sarif_document` left out of *document*
    for want of a location."""
    count = document["runs"][0]["properties"]["findingsWithoutLocation"]
    return count if isinstance(count, int) else 0


def sarif_document(ledger: FindingsLedger, meta: ExportMeta) -> dict[str, Any]:
    """The SARIF log of *ledger*'s standing findings that have a location."""
    paths = head_paths(ledger.diff)
    results: list[dict[str, Any]] = []
    used: set[str] = set()
    unlocated = 0
    for entry in ledger.standing():
        finding = entry.finding
        location = _location(getattr(finding, "file", None), getattr(finding, "line", None), paths)
        if location is None:
            unlocated += 1
            continue
        category = normalize_category(getattr(finding, "category", None))
        severity = getattr(finding, "severity", None)
        used.add(category)
        fix = getattr(finding, "fix_plan", "")
        properties: dict[str, Any] = {
            "severity": severity if severity in LEVELS else "suggestion",
            "category": category,
            "preExisting": getattr(finding, "pre_existing", False) is True,
            "answerableStatus": entry.status,
        }
        confidence = normalize_confidence(getattr(finding, "confidence", None))
        if confidence is not None:
            properties["confidence"] = confidence
        result: dict[str, Any] = {
            "ruleId": f"answerable/{category}",
            "level": LEVELS.get(severity if isinstance(severity, str) else "", "warning"),
            "message": {"text": message_text(
                getattr(finding, "title", ""), getattr(finding, "description", ""),
                f"Fix: {fix}" if isinstance(fix, str) and fix.strip() else "",
            )},
            "properties": properties,
            "locations": [location],
        }
        results.append(result)
    rules = []
    for category in CATEGORIES:
        if category not in used:
            continue
        rule: dict[str, Any] = {
            "id": f"answerable/{category}",
            "name": category,
            "shortDescription": {"text": _RULE_TEXT[category]},
            "help": {"text": _RULE_HELP},
        }
        if category == "security":
            rule["properties"] = {"tags": ["security"]}
        rules.append(rule)
    return {
        "$schema": SARIF_SCHEMA,
        "version": "2.1.0",
        "runs": [{
            "tool": {"driver": {
                "name": "Answerable",
                "version": meta.version,
                "informationUri": INFORMATION_URI,
                "rules": rules,
            }},
            "results": results,
            "properties": {"findingsWithoutLocation": unlocated},
        }],
    }
