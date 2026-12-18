"""Make text safe for the places Answerable writes it.

Model-written text (titles, descriptions, fix plans, summaries, reasons) goes
through :func:`clean_model_text` once when it is read from the model's answer
and again just before it is posted.  The result renders as ordinary Markdown
but holds no HTML, no image, no link to a host outside the allow-list, no
mention, no slash command, no cross-repository reference, no secret that a
token pattern recognises, and no ``<!--``, so the HTML-comment markers that
Answerable parses are always its own.  Python adds its own markup after the
cleaning.

GitHub Actions reads any output line that starts with ``::`` (after
whitespace) as a workflow command, and ``##[`` anywhere on a line as an older
one, so a file name or title that reaches the log could forge an annotation or
a ``::stop-commands::``.  :func:`safe_log`, :class:`SafeLogFormatter` and
:func:`escape_annotation` stop that.

:func:`strip_hidden` is for text going *into* a prompt only.  Never apply it to
text that markers, sentinels or acknowledgements are parsed from: it removes
HTML comments, and those markers are HTML comments.
"""

from __future__ import annotations

import html
import logging
import re
import unicodedata
from collections.abc import Callable, Iterable
from typing import NamedTuple
from urllib.parse import urlsplit

# -- Hidden characters ---------------------------------------------------------

_STRIP_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cn", "Cs"})
# Characters that render as nothing (or as blank space) but are letters or
# symbols, so the category test misses them.
_BLANK_LOOKING = frozenset({0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800})
_NEWLINES_RE = re.compile(r"\r\n?|[\x85\u2028\u2029]")
_ASCII_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _is_hidden(ch: str) -> bool:
    """Whether *ch* is invisible or a format/control character (not ``\\n``/``\\t``)."""
    if ch in "\n\t":
        return False
    cp = ord(ch)
    if (
        cp in _BLANK_LOOKING
        or 0xFE00 <= cp <= 0xFE0F
        or 0xE0000 <= cp <= 0xE007F
        or 0xE0100 <= cp <= 0xE01EF
    ):
        return True
    return unicodedata.category(ch) in _STRIP_CATEGORIES


def _strip_hidden_chars(text: str) -> str:
    """*text* with line breaks as ``\\n`` and every hidden character removed."""
    text = _NEWLINES_RE.sub("\n", text)
    if text.isascii():
        return _ASCII_CONTROL_RE.sub("", text)
    return "".join(ch for ch in text if not _is_hidden(ch))


def _decode(text: str) -> str:
    """HTML entities decoded, NFC, hidden characters removed, to a fixed point."""
    for _ in range(8):
        new = _strip_hidden_chars(unicodedata.normalize("NFC", html.unescape(text)))
        if new == text:
            break
        text = new
    return text


_HTML_COMMENT_RE = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)


def strip_hidden(text: str) -> str:
    """*text* without hidden characters or HTML comments, for a prompt.

    An unterminated ``<!--`` hides the rest of the text when rendered, so the
    rest is removed too.  Only for assembling prompts: never apply it to text
    that markers, sentinels or acknowledgements are parsed from.
    """
    text = _strip_hidden_chars(text)
    while True:
        new = _HTML_COMMENT_RE.sub("", text)
        if new == text:
            return new
        text = new


def reveal_hidden(text: str) -> str:
    """*text* with each hidden character shown as ``<U+XXXX>``, for a diff in a prompt.

    Line breaks become ``\\n``.  Unlike :func:`strip_hidden`, nothing is
    removed: in a diff, an HTML comment is code the reviewer must see, and a
    hidden character can be the defect itself (bidirectional controls that
    make code read differently from how it runs).
    """
    text = _NEWLINES_RE.sub("\n", text)
    if text.isascii() and not _ASCII_CONTROL_RE.search(text):
        return text
    return "".join(f"<U+{ord(ch):04X}>" if _is_hidden(ch) else ch for ch in text)


def has_hidden(text: str) -> bool:
    """Whether *text* holds a hidden character: one that cleaning removes.

    That is a control, format, private-use, unassigned or surrogate character
    (tab and line feed aside), a variation selector, a tag or a blank-looking
    letter: everything :func:`reveal_hidden` shows as ``<U+XXXX>``.
    """
    return any(_is_hidden(ch) for ch in text)


# -- Secrets -----------------------------------------------------------------------

REDACTED = "[redacted]"

# Patterns that are (almost) always a credential.
_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"-----BEGIN[A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END[A-Z0-9 ]*PRIVATE KEY-----|\Z)",
        re.DOTALL,
    ),
    # Prefixes distinctive enough to match even glued to other text.
    re.compile(r"(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})"),
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"xox[abprs]-[A-Za-z0-9\-]{8,}"),
    re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"),
    re.compile(r"(?<![A-Za-z0-9])eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]*"),
)
# Patterns whose first group is kept: the label stays, the value goes.
_LABELLED_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(\bAuthorization[ \t]*:[ \t]*(?:Basic|Bearer)[ \t]+)[^\s\[]\S*"),
)
_ASSIGNMENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)((?:key|token|secret|password)[ \t]*[:=][ \t]*)(?!\[redacted\])\S{16,}"),
)


def _scrub(text: str, *, assignments: bool) -> tuple[str, int]:
    count = 0
    for pattern in _TOKEN_PATTERNS:
        text, n = pattern.subn(REDACTED, text)
        count += n
    labelled = _LABELLED_TOKEN_PATTERNS + (_ASSIGNMENT_PATTERNS if assignments else ())
    for pattern in labelled:
        text, n = pattern.subn(lambda m: m.group(1) + REDACTED, text)
        count += n
    return text, count


def scrub_secrets(text: str) -> str:
    """*text* with every recognised credential replaced by ``[redacted]``.

    Recognised: GitHub tokens (``ghp_`` ``gho_`` ``ghu_`` ``ghs_`` ``ghr_``
    ``github_pat_``), Anthropic keys (``sk-ant-``), AWS key IDs, Slack tokens,
    PEM private keys, JWTs, ``Authorization: Basic|Bearer`` values and
    ``key``/``token``/``secret``/``password`` assignments of 16 or more
    characters.
    """
    return _scrub(text, assignments=True)[0]


def has_token(text: str) -> bool:
    """Whether *text* holds a credential that a token pattern recognises.

    Leaves out the ``key = value`` assignment pattern, which code matches far
    too often to be a reason to drop a code suggestion.
    """
    return any(p.search(text) for p in _TOKEN_PATTERNS + _LABELLED_TOKEN_PATTERNS)


# -- Links -------------------------------------------------------------------------

DEFAULT_LINK_HOSTS: frozenset[str] = frozenset({"github.com"})
_DROPPED_SCHEMES = frozenset({"javascript", "data", "vbscript"})
_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:")
_MD_ESCAPE_RE = re.compile(r"\\([!-/:-@\[-`{-~])")


def host_allowed(url: str, hosts: Iterable[str]) -> bool:
    """Whether *url*'s host is exactly one of *hosts*.

    The host must be ASCII, with no user information and no port; anything
    :func:`urllib.parse.urlsplit` cannot read is not allowed.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    netloc = parts.netloc
    if not host or not netloc or not netloc.isascii() or netloc.lower() != host:
        return False
    return host in {h.lower() for h in hosts}


def _link_verdict(dest: str, hosts: frozenset[str]) -> str:
    """``keep``, ``code`` or ``drop`` for a Markdown link destination."""
    target = _MD_ESCAPE_RE.sub(r"\1", dest)
    target = "".join(ch for ch in target if ch not in "\t\n\r").strip(" \x00-\x1f")
    target = target.replace("\\", "/")
    if "<" in target or ">" in target:
        return "code"
    scheme = _SCHEME_RE.match(target)
    if scheme:
        name = scheme.group(0)[:-1].lower()
        if name in _DROPPED_SCHEMES:
            return "drop"
        if name in ("http", "https"):
            return "keep" if host_allowed(target, hosts) else "code"
        return "code"
    if target.startswith("//"):
        return "keep" if host_allowed("https:" + target, hosts) else "code"
    return "keep"


# -- Markdown helpers --------------------------------------------------------------

_COMMENT_OPEN = "<!--"
_COMMENT_SAFE = "<! --"


def _defuse_comments(text: str) -> str:
    while _COMMENT_OPEN in text:
        text = text.replace(_COMMENT_OPEN, _COMMENT_SAFE)
    return text


def code_span(text: str) -> str:
    """*text* as one inline code span, on one line, holding no ``<!--``.

    The fence is one backtick longer than the longest run inside, padded with
    a space where content would touch it or would lose an edge space.
    """
    content = _defuse_comments(" ".join(text.splitlines()))
    if not content:
        return "` `"
    longest = max((len(run) for run in re.findall(r"`+", content)), default=0)
    fence = "`" * (longest + 1)
    if (
        content.startswith("`") or content.endswith("`")
        or (content.startswith(" ") and content.endswith(" ") and content.strip())
    ):
        content = f" {content} "
    return f"{fence}{content}{fence}"


# Characters a file path may show as plain text: none of them starts markup.
_PLAIN_PATH_RE = re.compile(r"[\w.\-/+=,~ ]+")


def markdown_path(path: str) -> str:
    """*path* as Markdown: plain when every character is harmless, else a code span.

    Plain means letters, digits, ``_ . - / + = , ~`` and inner spaces, with no
    ``www.`` (which GitHub turns into a link).  Anything else (``@``, ``#``,
    ``:``, brackets, backticks, line breaks, hidden characters) gets a code
    span, with hidden and control characters shown as U+FFFD.
    """
    shown = "".join("\ufffd" if (_is_hidden(ch) or ch in "\n\t") else ch for ch in path)
    if (
        shown and _PLAIN_PATH_RE.fullmatch(shown) and shown == shown.strip()
        and "www." not in shown.lower() and "  " not in shown
    ):
        return shown
    return code_span(shown)


def after_label(label: str, text: str) -> str:
    """``label text``, or *text* as a block of its own when it spans lines.

    Cleaned text is cleaned as if it starts a line; a multi-line text placed
    after a label would start mid-line, where a code fence is not a fence.
    """
    if "\n" in text:
        return f"{label}\n\n{text}"
    return f"{label} {text}" if text else label


# -- Cleaning ------------------------------------------------------------------------

class Cleaned(NamedTuple):
    """Cleaned text and how many rewrites made it (0 = unchanged)."""

    text: str
    changes: int


_FENCE_OPEN_RE = re.compile(r"( {0,3})(`{3,}|~{3,})(.*)")
_FENCE_CLOSE_RE = re.compile(r" {0,3}(`{3,}|~{3,})[ \t]*")
_REF_DEF_LINE_RE = re.compile(
    r"[ \t]*(?:(?:>|[-+*]|\d{1,9}[.)])[ \t]*)*\[(?:[^\]\\\n]|\\.)+\]:",
)
_ASCII_SPACE = " \t\n\r\f\v"
_ASCII_PUNCT = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
# Where GitHub starts an autolink that runs to the next ASCII whitespace,
# swallowing backticks and entities: a scheme (any, to be safe) or ``www.``.
_URL_START_RE = re.compile(r"(?<![A-Za-z])[A-Za-z][A-Za-z0-9+.\-]*://|(?<![A-Za-z0-9])www\.", re.I)
_URL_EXTENT_RE = re.compile(r"[^ \t\n\r\f\v]*")
# Where :func:`_split_line` has something to decide: a backslash, a backtick
# or the start of a URL.
_SPLIT_POINT_RE = re.compile(r"[\\`]|" + _URL_START_RE.pattern, re.IGNORECASE)
_TOKEN_RE = re.compile(
    r"(?P<esc>\\[\\`<>])"
    r"|(?P<bang>!+(?=\[))"
    r"|(?P<tail>\]\()"
    r"|(?P<refcolon>\]:)"
    r"|(?P<email>(?<![\w.%+\-])[\w.%+\-]+@[A-Za-z0-9\-_]+(?:\.[A-Za-z0-9\-_]+)+)"
    r"|(?P<mention>(?<![A-Za-z0-9])@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?"
    r"(?:/[A-Za-z0-9][A-Za-z0-9_.\-]*)?)"
    r"|(?P<xref>(?<![A-Za-z0-9])[A-Za-z0-9][A-Za-z0-9\-]*/[A-Za-z0-9_.\-]+"
    r"(?:\#\d+|@[0-9a-fA-F]{7,64}\b))"
    r"|(?P<lt><)|(?P<gt>>)|(?P<tick>`)"
)
_SLASH_LINE_RE = re.compile(r"((?:[ \t>*+\-_~#|\[(!]|\d{1,9}[.)])*)(/[^ \t`]*)")
_TRAILING_PUNCT = "?!.,:*_~'\";"
_EMAIL_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._%+-@")
# URL characters that are plain text in Markdown, should GitHub not link them.
_SAFE_URL_RE = re.compile(r"[A-Za-z0-9._~/?#&=%+,;:\-]+")
_XREF_IN_TEXT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-]*/[A-Za-z0-9_.\-]+(?:#\d|@)")
_AUTOLINK_IN_TEXT_RE = re.compile(
    r"@|www\.|://|[A-Za-z0-9][A-Za-z0-9\-]*/[A-Za-z0-9_.\-]+(?:#\d|@)", re.I,
)


def _autolinks_as_text(dest: str) -> bool:
    """Whether *dest*, shown as text should its ``[`` not match, would turn
    into a mention, an e-mail address, a link or a cross-repository reference."""
    return _AUTOLINK_IN_TEXT_RE.search(dest) is not None


def _trim_url(token: str) -> str:
    """*token* without the trailing punctuation GitHub leaves out of an autolink."""
    while token:
        last = token[-1]
        if last in _TRAILING_PUNCT or (last == ")" and token.count(")") > token.count("(")):
            token = token[:-1]
        else:
            break
    return token


def _bare_url_target(token: str) -> str:
    return token if "://" in token else "http://" + token


def _parse_link_tail(text: str, start: int) -> tuple[str, str, int] | None:
    """Read ``dest [title])`` from *text* at *start* (just after ``](``).

    Returns ``(dest, title, end)`` with *end* just past ``)``, or ``None``
    when it is not a well-formed inline link tail.  ``<`` is an ordinary
    character here, as it is once escaped in the output.
    """
    i = start
    n = len(text)
    while i < n and text[i] in " \t":
        i += 1
    dest_start = i
    depth = 0
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in _ASCII_SPACE or ord(ch) < 32:
            break
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                break
            depth -= 1
        i += 1
    if depth:
        return None
    dest = text[dest_start:i]
    while i < n and text[i] in " \t":
        i += 1
    title = ""
    if i < n and text[i] in "\"'(":
        close = ")" if text[i] == "(" else text[i]
        j = i + 1
        while j < n and text[j] != close:
            j += 2 if text[j] == "\\" else 1
        if j >= n:
            return None
        title = text[i:j + 1]
        i = j + 1
        while i < n and text[i] in " \t":
            i += 1
    if i < n and text[i] == ")":
        return dest, title, i + 1
    return None


def _escape_angles(text: str) -> str:
    return text.replace("<", "&lt;").replace(">", "&gt;")


_TICK_OR_ESCAPE_RE = re.compile(r"\\.|`", re.DOTALL)


def _inert(text: str) -> str:
    """*text* kept as Markdown text: ``<`` ``>`` escaped and every lone backtick escaped."""
    return _escape_angles(
        _TICK_OR_ESCAPE_RE.sub(lambda m: "\\`" if m.group(0) == "`" else m.group(0), text),
    )


class _Out:
    """Output pieces, kept so a code span never touches a backtick or a backslash."""

    def __init__(self) -> None:
        self.parts: list[str] = []

    def text(self, value: str) -> None:
        if value:
            self.parts.append(value)

    def code(self, value: str) -> None:
        tail = self._tail()
        if tail.endswith("`"):
            self.parts.append(" ")
        elif (len(tail) - len(tail.rstrip("\\"))) % 2:
            self.parts.append("\\")
        self.parts.append(value)

    def _tail(self) -> str:
        tail = ""
        for part in reversed(self.parts):
            tail = part + tail
            if len(tail) > 64 or part.strip("\\"):
                break
        return tail

    def tail_char(self) -> str:
        for part in reversed(self.parts):
            if part:
                return part[-1]
        return ""

    def value(self) -> str:
        return "".join(self.parts)


class _Cleaner:
    def __init__(self, hosts: frozenset[str]) -> None:
        self.hosts = hosts
        self.changes = 0

    # -- blocks ------------------------------------------------------------

    def clean(self, text: str, one_line: bool) -> str:
        if one_line:
            return self._line(text, at_line_start=True)
        lines = text.split("\n")
        out: list[str] = []
        fence: tuple[str, int, int] | None = None  # char, length, indent
        for line in lines:
            if fence is not None:
                char, length, indent = fence
                closer = _FENCE_CLOSE_RE.fullmatch(line)
                if closer and closer.group(1)[0] == char and len(closer.group(1)) >= length:
                    out.append(char * length)
                    fence = None
                    continue
                removable = min(indent, len(line) - len(line.lstrip(" ")))
                out.append(_defuse_comments(line[removable:]))
                continue
            opener = _FENCE_OPEN_RE.fullmatch(line)
            if opener and not (opener.group(2)[0] == "`" and "`" in opener.group(3)):
                indent, run, info = len(opener.group(1)), opener.group(2), opener.group(3)
                words = info.split()
                if words and words[0].lower().startswith("suggestion"):
                    info = "text"
                out.append(_defuse_comments(run + info))
                fence = (run[0], len(run), indent)
                continue
            if _REF_DEF_LINE_RE.match(line):
                self.changes += 1
                continue
            out.append(self._line(line, at_line_start=True))
        if fence is not None:
            out.append(fence[0] * fence[1])
        return "\n".join(out)

    # -- inline -----------------------------------------------------------

    def _line(self, line: str, *, at_line_start: bool) -> str:
        out = _Out()
        self._pieces(_split_line(line), out, at_line_start=at_line_start)
        return out.value()

    def _pieces(self, pieces: list[tuple[str, str]], out: _Out, *, at_line_start: bool) -> None:
        skip = False
        for index, (kind, piece) in enumerate(pieces):
            if skip:
                skip = False
                continue
            following = pieces[index + 1] if index + 1 < len(pieces) else None
            next_url = following[1] if following and following[0] == "url" else None
            if kind == "code":
                out.code(_defuse_comments(piece))
            elif kind == "url":
                self._url(piece, out)
            else:
                skip = self._prose(
                    piece, out, at_line_start=at_line_start and index == 0, next_url=next_url,
                )

    def _url(self, extent: str, out: _Out) -> None:
        """A bare URL: kept when it is a plain http(s) link to an allowed host, else code."""
        token = _trim_url(extent)
        if token and self._url_keepable(token, out):
            out.text(token)
        else:
            out.code(code_span(token or extent))
            self.changes += 1
            if not token:
                return
        if len(token) < len(extent):
            self._prose(extent[len(token):], out, at_line_start=False)

    def _url_keepable(self, token: str, out: _Out) -> bool:
        if not _SAFE_URL_RE.fullmatch(token):
            # Inside an unclosed ``[`` GitHub shows a URL as text, so it must
            # hold nothing that is markup as text.
            return False
        if out.tail_char() in _EMAIL_CHARS:
            # GitHub would read the text before as the start of an e-mail address.
            return False
        if "@" in token or _XREF_IN_TEXT_RE.search(token):
            # Inside an unclosed ``[`` GitHub shows a URL as text, and still
            # links e-mail addresses and references in it.
            return False
        target = _bare_url_target(token)
        scheme = target.split(":", 1)[0].lower()
        return scheme in ("http", "https") and host_allowed(target, self.hosts)

    def _prose(
        self, text: str, out: _Out, *, at_line_start: bool, next_url: str | None = None,
    ) -> bool:
        """Clean one text piece; returns whether it used *next_url* as a link destination."""
        pos = 0
        if at_line_start:
            slash = _SLASH_LINE_RE.match(text)
            if slash:
                self._prose(slash.group(1), out, at_line_start=False)
                out.code(code_span(slash.group(2)))
                self.changes += 1
                pos = slash.end()
        while pos < len(text):
            match = _TOKEN_RE.search(text, pos)
            if match is None:
                out.text(text[pos:])
                return False
            out.text(text[pos:match.start()])
            if match.lastgroup == "tail" and match.end() == len(text) and next_url is not None:
                self._link_into_url(next_url, out)
                return True
            pos = self._token(text, match, out)
        return False

    def _token(self, text: str, match: re.Match[str], out: _Out) -> int:
        kind = match.lastgroup
        value = match.group(0)
        end = match.end()
        if kind == "esc":
            if value[1] in "<>":
                out.text(_escape_angles(value[1]))
            else:
                out.text(value)
        elif kind == "bang":
            self.changes += 1
        elif kind == "refcolon":
            out.text("]\\:")
            self.changes += 1
        elif kind == "tail":
            return self._link_tail(text, end, out)
        elif kind in ("email", "mention", "xref"):
            out.code(code_span(value))
            self.changes += 1
        elif kind == "lt":
            out.text("&lt;")
        elif kind == "gt":
            out.text("&gt;")
        elif kind == "tick":
            out.text("\\`")
            self.changes += 1
        return end

    def _link_tail(self, text: str, start: int, out: _Out) -> int:
        """``](`` followed by a destination with no scheme://: relative, ``//host``,
        ``mailto:``, ``javascript:`` and the like."""
        parsed = _parse_link_tail(text, start)
        if parsed is None:
            out.text("]\\(")
            self.changes += 1
            return start
        dest, title, end = parsed
        verdict = _link_verdict(dest, self.hosts)
        if verdict == "keep" and _SAFE_URL_RE.fullmatch(dest or "x") and not _autolinks_as_text(dest):
            if title:
                self.changes += 1
            out.text("](" + _inert(dest) + ")")
            return end
        self.changes += 1
        if verdict == "drop":
            out.text("]")
            return end
        out.text("] (")
        out.code(code_span(dest))
        out.text(")")
        return end

    def _link_into_url(self, extent: str, out: _Out) -> None:
        """``](`` followed by a URL that runs to the next space.

        Kept as a link only when it is safe both ways GitHub may read it: as
        the link (the destination up to ``)``) and, should the ``[`` not
        match, as an autolink running to the next space.
        """
        parsed = _parse_link_tail(extent, 0)
        whole = _trim_url(extent)
        if parsed is not None:
            dest, title, end = parsed
            if (
                not title
                and _link_verdict(dest, self.hosts) == "keep"
                and _SAFE_URL_RE.fullmatch(dest)
                and whole and self._url_keepable(whole, _Out())
            ):
                out.text("](" + dest + ")")
                self._pieces(_split_line(extent[end:]), out, at_line_start=False)
                return
        out.text("]\\(")
        self.changes += 1
        self._url(extent, out)


def _split_line(line: str) -> list[tuple[str, str]]:
    """Split one line into ``text``, ``code`` and ``url`` pieces, left to right,
    as GitHub reads them.

    A backtick run opens a code span only when not backslash-escaped, and
    closes at the next run of the same length on the same line; a run with no
    closer stays text.  A URL (any ``scheme://`` or ``www.``) runs to the next
    ASCII whitespace, over backticks too, as GitHub's autolinks do, unless a
    code span opened first.
    """
    pieces: list[tuple[str, str]] = []
    i = 0
    text_start = 0
    n = len(line)
    while i < n:
        # Every position in between is plain text: jump to the next one that is not.
        found = _SPLIT_POINT_RE.search(line, i)
        if found is None:
            break
        i = found.start()
        ch = line[i]
        if ch == "\\":
            i += 2 if i + 1 < n and line[i + 1] in _ASCII_PUNCT else 1
            continue
        if ch != "`":
            end = _URL_EXTENT_RE.match(line, i).end()  # type: ignore[union-attr]
            pieces.append(("text", line[text_start:i]))
            pieces.append(("url", line[i:end]))
            i = text_start = end
            continue
        j = i
        while j < n and line[j] == "`":
            j += 1
        length = j - i
        k = j
        close = -1
        while True:
            k = line.find("`", k)
            if k == -1:
                break
            m = k
            while m < n and line[m] == "`":
                m += 1
            if m - k == length:
                close = k
                break
            k = m
        if close == -1:
            i = j
            continue
        pieces.append(("text", line[text_start:i]))
        pieces.append(("code", line[i:close + length]))
        i = close + length
        text_start = i
    pieces.append(("text", line[text_start:]))
    return [piece for piece in pieces if piece[1]]


def _clean_once(text: str, one_line: bool, hosts: frozenset[str]) -> tuple[str, int]:
    decoded = _decode(text)
    scrubbed, secrets = _scrub(decoded, assignments=True)
    if one_line:
        scrubbed = " ".join(scrubbed.split())
    cleaner = _Cleaner(hosts)
    out = cleaner.clean(scrubbed, one_line)
    trailing = len(out) - len(out.rstrip("\\"))
    if trailing % 2:
        out += "\\"
    return out, cleaner.changes + secrets


def clean_model_text(
    text: str,
    *,
    one_line: bool = False,
    allowed_hosts: Iterable[str] = DEFAULT_LINK_HOSTS,
) -> Cleaned:
    """Make model-written *text* safe to post as Markdown.  Idempotent.

    In order: HTML entities are decoded; the text is NFC-normalised; hidden
    and format characters are removed; credentials become ``[redacted]``;
    *one_line* text is flattened.  Then, outside code spans and fences,
    every ``<`` and ``>`` is escaped, ``!`` before ``[`` is dropped (no
    images), reference-definition lines are deleted, links and bare URLs to a
    host not in *allowed_hosts* become code spans (``javascript:`` and
    ``data:`` links are dropped), and mentions, slash commands and
    cross-repository references are put in code spans.  Inside code,
    ``<!--`` becomes ``<! --``.  A fence left open is closed, and a fence
    whose info string is ``suggestion`` becomes ``text``.
    """
    hosts = frozenset(h.lower() for h in allowed_hosts)
    current = text
    changes = 0
    for _ in range(6):
        new, count = _clean_once(current, one_line, hosts)
        changes += count
        if new == current:
            break
        current = new
    if current == text:
        return Cleaned(current, 0)
    return Cleaned(current, max(changes, 1))


# Unicode's direction controls (Bidi_Control: the Arabic letter mark, the
# left-to-right and right-to-left marks, embeddings, overrides and isolates),
# zero-width characters and tags.  Kept narrow on purpose: Python's own text,
# such as the nit icon's variation selector, must pass.
_DIRECTION_MARKS_RE = re.compile("[\u061c\u200b-\u200f\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]")


def is_postable(body: str, markers: Iterable[str] = ()) -> bool:
    """Whether *body* holds no ``<!--`` but *markers* and no hidden direction marks.

    The last check before a body is posted.  *markers* are the HTML-comment
    markers Python itself wrote.
    """
    rest = body
    for marker in markers:
        rest = rest.replace(marker, "")
    if _COMMENT_OPEN in rest:
        return False
    return _DIRECTION_MARKS_RE.search(rest) is None


# -- Workflow commands and logs ----------------------------------------------------

_LINE_BREAKS_RE = re.compile(r"[\r\n\x0b\x0c\x1c-\x1e\x85\u2028\u2029]+")
_V1_COMMAND = "##["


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
    """One line of *text* that the Actions runner cannot read as a command.

    Line breaks become spaces; hidden and control characters (but tabs) are
    removed; ``##[`` becomes ``# #[``; and a leading ``::`` (after any
    whitespace, which the runner skips) becomes ``: :``.
    """
    flat = _LINE_BREAKS_RE.sub(" ", text)
    flat = "".join(ch for ch in flat if ch == "\t" or not _is_hidden(ch))
    while _V1_COMMAND in flat:
        flat = flat.replace(_V1_COMMAND, "# #[")
    stripped = flat.lstrip()
    if stripped.startswith("::"):
        cut = len(flat) - len(stripped)
        flat = flat[:cut] + ": :" + flat[cut + 2:]
    return flat


def safe_lines(text: str) -> str:
    """*text* with each line made safe by :func:`safe_log`, keeping the lines."""
    return "\n".join(safe_log(line) for line in text.splitlines())


def safe_json(dumped: str) -> str:
    """*dumped* (:func:`json.dumps` output) with no ``##[`` the runner could
    read as a command, and the same data.

    ``##[`` can only be inside a JSON string, so it becomes ``#\\u0023[``,
    the same text once parsed.  One pass leaves none, as the ``#`` of a
    replacement is followed by a backslash.  A line of JSON never starts
    with ``::``, so the newer command form needs nothing.
    """
    return dumped.replace(_V1_COMMAND, "#\\u0023[")


class SafeLogFormatter(logging.Formatter):
    """A formatter whose every output line is :func:`safe_log`-safe and holds no token.

    Tracebacks keep their lines; each one is made safe on its own.
    """

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        text = _scrub(text, assignments=False)[0]
        return safe_lines(text)


def cleaner_for(hosts: Iterable[str]) -> Callable[..., str]:
    """A ``clean(text, one_line=False)`` function for *hosts*."""
    frozen = frozenset(h.lower() for h in hosts)

    def clean(text: str, one_line: bool = False) -> str:
        return clean_model_text(text, one_line=one_line, allowed_hosts=frozen).text

    return clean
