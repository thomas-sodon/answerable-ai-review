"""Make text safe for the places Answerable writes it.

GitHub Actions reads any stdout line that starts with ``::`` as a workflow
command, so a file name or title that reaches the log could forge an
annotation or a ``::stop-commands::``.  These helpers escape such text.
"""

from __future__ import annotations

import re

_LINE_BREAKS_RE = re.compile(r"[\r\n\u0085\u2028\u2029]+")


def escape_annotation(text: str, *, prop: bool = False) -> str:
    """Escape *text* for a workflow command, as the Actions toolkit does.

    Message data escapes ``%``, CR and LF; a property value (``prop=True``),
    such as ``title=``, also escapes ``:`` and ``,``.
    """
    out = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if prop:
        out = out.replace(":", "%3A").replace(",", "%2C")
    return out


def safe_log(text: str) -> str:
    """One line of *text* that cannot start a workflow command.

    Line breaks become spaces, and a leading ``::`` (after any spaces) gets a
    space before it.
    """
    flat = _LINE_BREAKS_RE.sub(" ", text)
    if flat.lstrip().startswith("::"):
        flat = " " + flat
    return flat
