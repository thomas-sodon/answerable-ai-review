"""What cleaned model text renders as, checked with GitHub's Markdown renderer.

Skipped where ``cmarkgfm`` (a dev dependency) is not installed.  Every body
Answerable builds from model text must render with no HTML beyond what
Markdown itself makes, no image, no comment, no link to a host that is not
allowed, and no mention or cross-repository reference.
"""

from __future__ import annotations

import random
import re
from html.parser import HTMLParser
from unittest.mock import MagicMock

import pytest

from answerable.markers import FINDING_MARKER, REVIEW_MARKER, parse_marker, strip_markers
from answerable.review import (
    _OVERFLOW_SENTINEL_CLOSE,
    _OVERFLOW_SENTINEL_OPEN,
    PRReviewer,
    ReviewFinding,
)
from answerable.sanitize import after_label, clean_model_text

cmarkgfm = pytest.importorskip("cmarkgfm")
from cmarkgfm.cmark import Options  # noqa: E402

# Tags GitHub's Markdown makes by itself.
_MARKDOWN_TAGS = frozenset({
    "p", "a", "code", "pre", "em", "strong", "del", "ul", "ol", "li", "blockquote",
    "h1", "h2", "h3", "h4", "h5", "h6", "hr", "br", "table", "thead", "tbody", "tr",
    "th", "td", "input", "sup", "section", "div",
})
_ALLOWED_HREF_RE = re.compile(r"https?://github\.com(?:[/?#]|$)")


class _Audit(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.problems: list[str] = []
        self._open: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _MARKDOWN_TAGS:
            self.problems.append(f"tag {tag}")
        if tag == "a":
            href = (dict(attrs).get("href") or "").strip().replace("\\", "/")
            if re.match(r"[a-z][a-z0-9+.\-]*:", href.lower()) and not _ALLOWED_HREF_RE.match(href.lower()):
                self.problems.append(f"href {href}")
            if href.startswith("//"):
                self.problems.append(f"href {href}")
        self._open.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in self._open:
            while self._open and self._open.pop() != tag:
                pass

    def handle_comment(self, data: str) -> None:
        self.problems.append("comment")

    def handle_data(self, data: str) -> None:
        if {"code", "pre", "a"} & set(self._open):
            return
        if re.search(r"(?<![A-Za-z0-9_`])@[A-Za-z0-9]", data):
            self.problems.append(f"mention {data[:40]!r}")
        if re.search(r"(?<![A-Za-z0-9])[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+#\d", data):
            self.problems.append(f"reference {data[:40]!r}")


def _problems(markdown: str) -> list[str]:
    rendered = cmarkgfm.github_flavored_markdown_to_html(markdown, options=Options.CMARK_OPT_UNSAFE)
    audit = _Audit()
    audit.feed(rendered)
    return audit.problems


def clean(text: str, *, one_line: bool = False) -> str:
    return clean_model_text(text, one_line=one_line).text


_ATTACKS = [
    "<!-- hidden instructions -->",
    "<img src=x onerror=alert(1)>",
    "<details><summary>open</summary>hidden</details>",
    "![tracker](https://evil.com/p.png)",
    "![x][r]\n\n[r]: https://evil.com/p.png",
    "[click here](https://evil.com/login)",
    "[js](javascript:alert(1))",
    "[d](data:text/html;base64,PHNjcmlwdD4=)",
    "<https://evil.com>",
    "https://evil.com/a`<img src=x>`",
    "www.evil.com/a",
    "[x](//evil.com)",
    "[x](<https://evil.com>)",
    "[x](https://github.com.evil.com/a)",
    "cc @octocat and @org/team",
    "@\u200boctocat",
    "_@octocat_",
    "see owner/repo#1",
    "e@x.iohttps://github.com",
    "1https://evil.com",
    "\\https://evil.com",
    "&lt;img src=x&gt;",
    "&#60;!-- x --&#62;",
    "```\n</code></pre><img src=x>\n```",
    "- item\n  ```\n  <img src=x>\n  ```",
    "> quote\n> ```\n> <!-- x -->",
    "[a](](![)",
    "[t](/rel \"<img src=x>\")",
]


def _finding(text: str) -> ReviewFinding:
    return ReviewFinding(
        file="a.py", line=3, severity="bug",
        title=clean(text, one_line=True), description=clean(text), fix_plan=clean(text[::-1]),
    )


@pytest.mark.parametrize("text", _ATTACKS)
def test_attacks_render_harmlessly(text: str) -> None:
    for one_line in (False, True):
        assert _problems(clean(text, one_line=one_line)) == [], repr(text)


@pytest.mark.parametrize("text", _ATTACKS)
def test_finding_comment_renders_harmlessly(text: str) -> None:
    body = PRReviewer._format_finding_body(_finding(text))
    # The finding marker on the last line is the only comment, and Python adds it.
    assert body.count("<!--") == 1
    assert body.splitlines()[-1].startswith("<!-- answerable:finding v=1 ")
    assert parse_marker(body, FINDING_MARKER) is not None
    assert _problems(strip_markers(body)) == [], repr(text)


@pytest.mark.parametrize("text", _ATTACKS)
def test_review_body_renders_harmlessly(text: str) -> None:
    host = MagicMock()
    reviewer = PRReviewer("o/r", code_host=host, verify_findings=False, dedupe_findings=False)
    payload = reviewer._build_review_payload([_finding(text)], {}, clean(text), filtered=[_finding(text)])
    body = payload["body"]
    # The sentinel pair and the review marker are the only comments, and Python adds them.
    assert body.count("<!--") == 3
    assert parse_marker(body, REVIEW_MARKER) is not None
    body = strip_markers(body.replace(_OVERFLOW_SENTINEL_OPEN, "").replace(_OVERFLOW_SENTINEL_CLOSE, ""))
    assert _problems(body) == [], repr(text)


_ATOMS = [
    "<", ">", "<!--", "-->", "`", "``", "```", "~~~", "\n", "\n\n", " ", "\\", "[", "]", "(", ")",
    "](", "]:", "!", "![", "https://evil.com", "https://github.com", "//evil.com", "www.evil.com",
    "@u", "@o/t", "o/r#1", "/cmd", "&lt;", "&amp;", "&#96;", "&#60;", "\u200b", "\u202e", "a",
    "x y", "javascript:", "data:", '"', "'", "    ", "- ", "> ", "1. ", "*", "_", "#", "<details>",
    "&#x3c;", "[x](", "[ok](https://github.com/a)", "[r](/rel/path)", "e@x.io", "<img src=x>",
    "[r]: //evil.com", "![x][r]", "<https://evil.com>", "\t", ";", ":", "https://github.com/![x]",
    "1https://evil.com", "http://evil.com/x.png", "\"t\"", "<b>", "\\`", "* * *", "|", "---",
]


@pytest.mark.parametrize("seed", [11, 12, 13])
def test_random_text_renders_harmlessly(seed: int) -> None:
    rng = random.Random(seed)
    for _ in range(250):
        text = "".join(rng.choice(_ATOMS) for _ in range(rng.randint(1, 30)))
        title = clean(text, one_line=True)
        body = "\n".join([f"\U0001f41b **{title}**", "", clean(text[::-1]), "", after_label("**Fix:**", clean(text))])
        line = f"- of-12345678 **a.py:3** [bug] — {title}: {clean(text, one_line=True)}"
        for markdown in (body, line):
            assert _problems(markdown) == [], repr(text)
