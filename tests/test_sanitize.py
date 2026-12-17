"""Escaping for annotations and log lines."""

from __future__ import annotations

from answerable.sanitize import escape_annotation, safe_log


def test_annotation_data_escapes_percent_and_line_breaks() -> None:
    assert escape_annotation("50% a\r\nb") == "50%25 a%0D%0Ab"
    # A forged command on a second line stays on the first.
    assert "\n" not in escape_annotation("x\n::error::forged")


def test_annotation_properties_also_escape_colon_and_comma() -> None:
    assert escape_annotation("a:b,c%", prop=True) == "a%3Ab%2Cc%25"
    assert escape_annotation("a:b,c") == "a:b,c"


def test_safe_log_is_one_line_that_cannot_start_a_command() -> None:
    assert safe_log("a\nb\r\nc\u2028d") == "a b c d"
    assert safe_log("::error::x") == " ::error::x"
    assert safe_log("  ::warning::x") == "   ::warning::x"
    assert safe_log("x\n::error::y") == "x ::error::y"
    assert safe_log("plain") == "plain"
