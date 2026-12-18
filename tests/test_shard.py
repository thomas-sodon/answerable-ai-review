"""Tests for the pure diff shard packer."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from answerable.review import PRReviewer
from answerable.sanitize import is_postable
from answerable.shard import (
    ShardPlan,
    Unreviewed,
    chunk_path,
    chunk_paths,
    display_name,
    file_name,
    file_paths,
    is_noise_chunk,
    omitted_note,
    plan_shards,
    shard_header,
    split_file_chunks,
    unreviewed_note,
)


def _file(path: str, body_lines: int = 1, tag: str = "x") -> str:
    lines = "".join(f"+{tag}{i}\n" for i in range(body_lines))
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1,0 +1,{body_lines} @@\n{lines}"
    )


def _hunks(path: str, count: int, lines_per_hunk: int = 3) -> str:
    header = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
    hunks = "".join(
        f"@@ -{i * 10 + 11},0 +{i * 10 + 11},{lines_per_hunk} @@\n"
        + "".join(f"+h{i}l{j}\n" for j in range(lines_per_hunk))
        for i in range(count)
    )
    return header + hunks


def test_helpers() -> None:
    chunk = _file("a.py")
    assert split_file_chunks(chunk + "\n  \n" + _file("b.py")) == [chunk + "\n  \n", _file("b.py")]
    assert chunk_path(chunk) == "a.py"
    assert chunk_path("preamble text\n") is None
    assert is_noise_chunk(_file("yarn.lock")) is True
    assert is_noise_chunk(chunk) is False
    assert is_noise_chunk("preamble\n") is False
    assert omitted_note(2) == "\n[2 file(s) omitted due to size limits]\n"


# File headers as git writes them (core.quotePath on), with the names a pull
# request may choose: a directory ending in " b", spaces, quotes, non-ASCII.
_HEADERS = {
    "mode only": (
        "diff --git a/.github/actions/run/entry.sh b/.github/actions/run/entry.sh\n"
        "old mode 100644\nnew mode 100755\n",
        (".github/actions/run/entry.sh", ".github/actions/run/entry.sh"),
    ),
    "new binary": (
        "diff --git a/tools b/vendor/blob.bin b/tools b/vendor/blob.bin\nnew file mode 100644\n"
        "index 0000000..207d0f5\nBinary files /dev/null and b/tools b/vendor/blob.bin differ\n",
        ("tools b/vendor/blob.bin", None),
    ),
    "new empty": (
        "diff --git a/tools b/empty.py b/tools b/empty.py\nnew file mode 100644\n"
        "index 0000000..e69de29\n",
        ("tools b/empty.py", None),
    ),
    "changed binary": (
        "diff --git a/bun.lockb b/bun.lockb\nindex b51ee0e..c4853ad 100644\n"
        "Binary files a/bun.lockb and b/bun.lockb differ\n",
        ("bun.lockb", "bun.lockb"),
    ),
    "deleted": (
        "diff --git a/x b/CODEOWNERS b/x b/CODEOWNERS\ndeleted file mode 100644\n"
        "index 7898192..0000000\n--- a/x b/CODEOWNERS\t\n+++ /dev/null\n@@ -1 +0,0 @@\n-a\n",
        (None, "x b/CODEOWNERS"),
    ),
    "new with a space": (
        "diff --git a/src/lib b/evil.js b/src/lib b/evil.js\nnew file mode 100644\n"
        "--- /dev/null\n+++ b/src/lib b/evil.js\t\n@@ -0,0 +1 @@\n+evil()\n",
        ("src/lib b/evil.js", None),
    ),
    "quoted": (
        'diff --git "a/src/qu\\"ote.py" "b/src/qu\\"ote.py"\nnew file mode 100644\n'
        '--- /dev/null\n+++ "b/src/qu\\"ote.py"\n@@ -0,0 +1 @@\n+q\n',
        ('src/qu"ote.py', None),
    ),
    "quoted with a space": (
        'diff --git "a/caf \\303\\251.py" b/a b/new name.py\nsimilarity index 89%\n'
        'rename from "caf \\303\\251.py"\nrename to a b/new name.py\nindex 0ff3bbb..6e28705 100644\n'
        '--- "a/caf \\303\\251.py"\t\n+++ b/a b/new name.py\t\n@@ -18,3 +18,4 @@\n+extra\n',
        ("a b/new name.py", "caf é.py"),
    ),
    "pure rename": (
        "diff --git a/x b/y.py b/x b/y2 b/x b/y.py\nsimilarity index 100%\n"
        "rename from x b/y.py\nrename to x b/y2 b/x b/y.py\n",
        ("x b/y2 b/x b/y.py", "x b/y.py"),
    ),
    "pure rename to a quoted name": (
        'diff --git a/a b/old name.py "b/caf \\303\\2512.py"\nsimilarity index 100%\n'
        'rename from a b/old name.py\nrename to "caf \\303\\2512.py"\n',
        ("caf é2.py", "a b/old name.py"),
    ),
    "copy": (
        "diff --git a/src.py b/copy b/dst.py\nsimilarity index 100%\n"
        "copy from src.py\ncopy to copy b/dst.py\n",
        ("copy b/dst.py", "src.py"),
    ),
    "unequal names and nothing else": (
        "diff --git a/x b/vendor/a.py b/y b/vendor/a.py\nold mode 100644\nnew mode 100755\n",
        (None, None),
    ),
    "not a git header": ("--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n+x\n", (None, None)),
    "unclosed quote": ('diff --git "a/x.py b/x.py\n', (None, None)),
}


@pytest.mark.parametrize("name", list(_HEADERS))
def test_file_paths_read_the_header_as_git_writes_it(name: str) -> None:
    chunk, paths = _HEADERS[name]
    assert file_paths(chunk) == paths
    new, old = paths
    assert chunk_path(chunk) == (new or old)
    assert chunk_paths(chunk) == tuple(dict.fromkeys(p for p in paths if p))


def test_a_header_line_inside_a_hunk_names_no_file() -> None:
    chunk = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1,2 @@\n x\n+++ b/evil\n"
    assert file_paths(chunk) == ("a.py", "a.py")


def test_plan_is_frozen() -> None:
    plan = plan_shards(_file("a.py"), max_diff_chars=1000, max_files=5, max_shards=2)
    with pytest.raises(FrozenInstanceError):
        plan.omitted = 3  # type: ignore[misc]


def test_empty_diff() -> None:
    assert plan_shards("", max_diff_chars=100, max_files=5, max_shards=3) == ShardPlan((), (), 0)


@pytest.mark.parametrize(
    ("chars", "files", "shards"), [(0, 5, 3), (-1, 5, 3), (100, 0, 3), (100, 5, 0)],
)
def test_non_positive_budget_yields_no_shards(chars: int, files: int, shards: int) -> None:
    diff = _file("a.py") + _file("b.py")
    plan = plan_shards(diff, max_diff_chars=chars, max_files=files, max_shards=shards)
    assert plan == ShardPlan(
        shards=(), files=(), omitted=2, omitted_files=("a.py", "b.py"),
    )


def test_fits_in_one_shard_equals_truncated_diff() -> None:
    diff = _file("a.py") + _file("b.py")
    plan = plan_shards(diff, max_diff_chars=10_000, max_files=50, max_shards=4)
    assert plan.shards == (diff,)
    assert plan.files == (frozenset({"a.py", "b.py"}),)
    assert plan.omitted == 0
    reviewer = PRReviewer("o/r", max_diff_chars=10_000, max_files=50)
    assert reviewer._truncate_diff(diff) == plan.shards[0]


def test_order_preserved_and_budget_respected() -> None:
    a, b, c = _file("a.py", 5), _file("b.py", 30), _file("c.py", 5)
    budget = len(b) + 1
    plan = plan_shards(a + b + c, max_diff_chars=budget, max_files=50, max_shards=5)
    assert plan.shards == (a, b, c)
    assert all(len(s) <= budget for s in plan.shards)
    assert plan.files == (frozenset({"a.py"}), frozenset({"b.py"}), frozenset({"c.py"}))


def test_next_fit_packs_adjacent_small_files() -> None:
    a, b, c = _file("a.py"), _file("b.py"), _file("c.py")
    plan = plan_shards(a + b + c, max_diff_chars=len(a) + len(b), max_files=50, max_shards=5)
    assert plan.shards == (a + b, c)


def test_max_files_per_shard() -> None:
    files = [_file(f"f{i}.py") for i in range(5)]
    plan = plan_shards("".join(files), max_diff_chars=100_000, max_files=2, max_shards=5)
    assert plan.shards == (files[0] + files[1], files[2] + files[3], files[4])


def test_noise_files_skipped() -> None:
    # A minified name is noise only with long added lines (up to 0.2.0 the name sufficed).
    real = _file("app.py")
    minified = _file("x.min.js", tag="x" * 400)
    diff = _file("package-lock.json") + real + minified
    plan = plan_shards(diff, max_diff_chars=len(real), max_files=50, max_shards=3)
    assert plan.shards == (real,)
    assert plan.omitted == 0


def test_noise_files_kept_when_asked() -> None:
    real, lock = _file("app.py"), _file("yarn.lock")
    plan = plan_shards(lock + real, max_diff_chars=10_000, max_files=50, max_shards=3, skip_noise=False)
    assert plan.shards == (lock + real,)


def test_short_minified_name_is_reviewed() -> None:
    real, short = _file("app.py"), _file("x.min.js")
    plan = plan_shards(real + short, max_diff_chars=10_000, max_files=50, max_shards=3)
    assert plan.shards == (real + short,)


def test_omitted_files_noted_on_last_shard() -> None:
    files = [_file(f"f{i}.py", 10) for i in range(4)]
    plan = plan_shards("".join(files), max_diff_chars=len(files[0]), max_files=50, max_shards=2)
    assert plan.omitted == 2
    assert plan.shards == (files[0], files[1] + omitted_note(2))


def test_oversized_file_split_by_hunk_with_header_repeated() -> None:
    big = _hunks("big.py", 4)
    header = "diff --git a/big.py b/big.py\n--- a/big.py\n+++ b/big.py\n"
    hunk_len = (len(big) - len(header)) // 4
    budget = len(header) + 2 * hunk_len
    plan = plan_shards(big, max_diff_chars=budget, max_files=50, max_shards=5)
    assert len(plan.shards) == 2
    assert all(s.startswith(header) for s in plan.shards)
    assert all(len(s) <= budget for s in plan.shards)
    assert plan.files == (frozenset({"big.py"}), frozenset({"big.py"}))
    # Every added line is attributed to big.py at its original line number.
    lines: set[int] = set()
    for shard in plan.shards:
        lines |= PRReviewer._parse_diff_lines(shard)["big.py"]
    assert lines == PRReviewer._parse_diff_lines(big)["big.py"]


def test_partially_included_file_is_truncated_not_omitted() -> None:
    big = _hunks("big.py", 4)
    header_len = len("diff --git a/big.py b/big.py\n--- a/big.py\n+++ b/big.py\n")
    hunk_len = (len(big) - header_len) // 4
    plan = plan_shards(
        big + _file("z.py"), max_diff_chars=header_len + hunk_len, max_files=50, max_shards=2,
    )
    assert len(plan.shards) == 2
    assert plan.omitted == 1
    # big.py goes on past part 2: marked truncated, then z.py noted omitted.
    assert plan.shards[-1].endswith("\n[truncated]\n" + omitted_note(1))
    assert "[truncated]" not in plan.shards[0]


def test_file_cut_short_without_omissions_is_marked_truncated() -> None:
    big = _hunks("big.py", 5)
    header = "diff --git a/big.py b/big.py\n--- a/big.py\n+++ b/big.py\n"
    hunk_len = (len(big) - len(header)) // 5
    plan = plan_shards(
        big, max_diff_chars=len(header) + 2 * hunk_len, max_files=50, max_shards=2,
    )
    assert plan.omitted == 0
    assert len(plan.shards) == 2
    assert plan.shards[-1].endswith("+h3l2\n\n[truncated]\n")
    assert "h4l0" not in "".join(plan.shards)


def test_file_ending_whole_at_shard_limit_is_not_marked() -> None:
    files = [_file(f"f{i}.py", 10) for i in range(2)]
    plan = plan_shards("".join(files), max_diff_chars=len(files[0]), max_files=50, max_shards=1)
    assert plan.shards == (files[0] + omitted_note(1),)


def test_cut_short_after_hard_cut_piece_keeps_one_marker() -> None:
    header = "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n"
    huge = "@@ -1,0 +1,40 @@\n" + "".join(f"+l{i}\n" for i in range(40))
    small = "@@ -90,0 +90,1 @@\n+s\n"
    budget = len(header) + len(small) + 20
    plan = plan_shards(header + huge + small, max_diff_chars=budget, max_files=50, max_shards=1)
    assert plan.shards == ((header + huge)[:budget] + "\n[truncated]\n",)


def test_oversized_hunk_hard_cut() -> None:
    big = _hunks("big.py", 2, lines_per_hunk=50)
    budget = 200
    plan = plan_shards(big, max_diff_chars=budget, max_files=50, max_shards=5)
    assert len(plan.shards) == 2
    for shard in plan.shards:
        assert shard.endswith("\n[truncated]\n")
        assert len(shard) == budget + len("\n[truncated]\n")


def test_oversized_hunk_followed_by_small_hunk() -> None:
    header = "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n"
    huge = "@@ -1,0 +1,40 @@\n" + "".join(f"+l{i}\n" for i in range(40))
    small = "@@ -90,0 +90,1 @@\n+s\n"
    budget = len(header) + len(small) + 20
    plan = plan_shards(header + huge + small, max_diff_chars=budget, max_files=50, max_shards=5)
    assert plan.shards == (
        (header + huge)[:budget] + "\n[truncated]\n",
        header + small,
    )


def test_oversized_file_without_hunks_hard_cut() -> None:
    binary = "diff --git a/img.png b/img.png\nBinary files differ " + "x" * 200 + "\n"
    plan = plan_shards(binary, max_diff_chars=50, max_files=50, max_shards=3)
    assert plan.shards == (binary[:50] + "\n[truncated]\n",)


def test_oversized_headerless_diff_hard_cut_not_split_by_hunk() -> None:
    diff = (
        "--- a/x.py\n+++ b/x.py\n@@ -1,1 +1,2 @@\n a\n+" + "x" * 60 + "\n"
        "--- a/y.py\n+++ b/y.py\n@@ -10,1 +10,2 @@\n b\n+" + "y" * 60 + "\n"
    )
    plan = plan_shards(diff, max_diff_chars=120, max_files=50, max_shards=4)
    assert plan.shards == (diff[:120] + "\n[truncated]\n",)
    assert plan.files == (frozenset(),)


def test_preamble_without_path_has_no_file() -> None:
    preamble = "From abc\nSubject: x\n"
    a = _file("a.py")
    plan = plan_shards(preamble + a, max_diff_chars=len(a), max_files=50, max_shards=3)
    assert plan.shards == (preamble, a)
    assert plan.files == (frozenset(), frozenset({"a.py"}))
    assert shard_header(plan, 1) == (
        "[Diff part 2 of 2. Other parts of this PR are reviewed separately; "
        "files in other parts: (none)]\n"
    )


def test_shard_header_lists_other_files() -> None:
    plan = ShardPlan(
        shards=("x", "y", "z"),
        files=(frozenset({"b.py", "a.py"}), frozenset({"c.py"}), frozenset({"a.py", "d.py"})),
        omitted=0,
    )
    assert shard_header(plan, 1) == (
        "[Diff part 2 of 3. Other parts of this PR are reviewed separately; "
        "files in other parts: a.py, b.py, d.py]\n"
    )


def test_shard_header_lists_a_quoted_name_on_one_line() -> None:
    named = (
        'diff --git "a/x\\n+++ b/auth.py" "b/x\\n+++ b/auth.py"\n--- "a/x\\n+++ b/auth.py"\n'
        '+++ "b/x\\n+++ b/auth.py"\n@@ -1 +1 @@\n+y\n'
    )
    plan = plan_shards(_file("a.py") + named, max_diff_chars=200, max_files=1, max_shards=2)
    assert plan.files == (frozenset({"a.py"}), frozenset({"x\n+++ b/auth.py"}))
    assert shard_header(plan, 0) == (
        "[Diff part 1 of 2. Other parts of this PR are reviewed separately; "
        "files in other parts: x\ufffd+++ b/auth.py]\n"
    )


def test_shard_header_caps_file_list() -> None:
    names = [f"f{i:02d}.py" for i in range(25)]
    plan = ShardPlan(shards=("x", "y"), files=(frozenset(), frozenset(names)), omitted=0)
    header = shard_header(plan, 0)
    assert ", ".join(names[:20]) + ", … (+5 more)]" in header
    assert "f20.py" not in header


def test_plan_names_omitted_files_but_not_noise() -> None:
    files = [_file(f"f{i}.py", 10) for i in range(4)]
    diff = _file("yarn.lock") + "".join(files) + _file("x.min.js")
    plan = plan_shards(diff, max_diff_chars=len(files[0]), max_files=50, max_shards=2)
    # x.min.js adds short lines, so it is not minified: a name alone never
    # makes a file noise (noise_reason; stricter than 0.3.0, P1).
    assert plan.omitted_files == ("f2.py", "f3.py", "x.min.js")
    assert plan.cut_files == ()
    none = plan_shards(diff, max_diff_chars=0, max_files=50, max_shards=2)
    assert none.omitted_files == ("f0.py", "f1.py", "f2.py", "f3.py", "x.min.js")


def test_plan_names_files_cut_short() -> None:
    """Both ways: a hunk over the budget, and packing that stops inside a file."""
    giant, hunky = _file("giant.py", 100), _hunks("hunky.py", 4)
    budget = len(_hunks("hunky.py", 1)) + 5
    plan = plan_shards(giant + hunky, max_diff_chars=budget, max_files=50, max_shards=3)
    assert plan.cut_files == ("giant.py", "hunky.py")
    assert plan.omitted_files == ()
    whole = plan_shards(giant + hunky, max_diff_chars=10_000, max_files=50, max_shards=3)
    assert whole.cut_files == ()


@pytest.mark.parametrize(("header", "name"), [
    ("diff --git a/a.py b/a.py", "a.py"),
    # A quoted name is read (chunk_path unquotes it), not shown as the header.
    (r'diff --git "a/\303\251.py" "b/\303\251.py"', "\u00e9.py"),
    ("diff --git ", "(unnamed file)"),
    ("--- a/a.py", "(unnamed file)"),
])
def test_file_name(header: str, name: str) -> None:
    assert file_name(f"{header}\n+x\n") == name


def test_display_name_is_inert() -> None:
    assert display_name("src/a-b_c (1)#@%.py") == "src/a-b_c (1)#@%.py"
    assert display_name("a`b*c<!--d-->\r\n\x1b\x85\u2028\u202e\u2066.py") == "a?b?c?!--d--????????.py"
    assert display_name("##[error]#[x]###[[y].py") == "##?error]#[x]###?[y].py"
    assert len(display_name("x" * 500)) == 200


def test_unreviewed_note() -> None:
    assert unreviewed_note(Unreviewed()) == ""
    assert unreviewed_note(Unreviewed(omitted=("big.py",), cut=("huge.py",))) == (
        "Not fully reviewed: the pull request is over the size limits. Left out: `big.py`. "
        "Cut short: `huge.py`. Raise max-diff-chars, max-files or max-shards to cover them."
    )
    many = Unreviewed(omitted=tuple(f"f{i}.py" for i in range(23)))
    assert "`f19.py` and 3 more." in unreviewed_note(many)
    assert "f20.py" not in unreviewed_note(many)
    assert "`f22.py`." in unreviewed_note(many, cap=None)


@pytest.mark.parametrize("hidden", [
    "\u200b", "\u200f", "\u061c", "\u2060", "\ufeff", "\U000e0041", "\ufe0f", "\ud800",
])
def test_display_name_replaces_hidden_characters(hidden: str) -> None:
    assert display_name(f"a{hidden}b.py") == "a?b.py"


def test_the_unreviewed_note_is_postable_whatever_the_file_names() -> None:
    refused = [chr(cp) for cp in range(0x110000) if not is_postable(f"a{chr(cp)}b")]
    assert refused
    for ch in refused:
        note = unreviewed_note(Unreviewed(omitted=(f"a{ch}b.py",), cut=(f"{ch}c.py",)))
        assert is_postable(note), f"U+{ord(ch):04X}"
