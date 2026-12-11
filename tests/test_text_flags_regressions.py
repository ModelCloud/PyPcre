# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

import pcre
import pytest


def test_ascii_classes_leave_text_wildcards_unicode_aware():
    assert pcre.compile(".", pcre.ASCII).findall("é") == ["é"]
    assert pcre.compile(r"\w", pcre.ASCII).findall("éa") == ["a"]


@pytest.mark.parametrize("text", ["a.b", "é.+", r"\C"])
def test_literal_text_preserves_unicode_and_metacharacters(text):
    match = pcre.compile(text, pcre.Flag.LITERAL).fullmatch(text)
    assert match is not None
    assert match.group() == text


@pytest.mark.parametrize("name", ["sub", "subn"])
def test_callable_substitution_stops_at_requested_count(name):
    pattern = pcre.compile("a|bc?", pcre.Flag.NO_JIT)
    old_limits = pcre.configure_match_limits()
    try:
        pcre.configure_match_limits(match_limit=2)
        result = getattr(pattern, name)(lambda _: "A", "ab", count=1)
        assert result == ("Ab" if name == "sub" else ("Ab", 1))
    finally:
        pcre.configure_match_limits(**old_limits)


def test_prefix_match_declines_reversed_bounds():
    pattern = pcre.compile("")
    assert pattern.match("abc", 2, 1) is None
    assert pattern.prefixmatch("abc", 2, 1) is None


@pytest.mark.parametrize("flag", [pcre.Flag.PARTIAL_HARD, pcre.Flag.PARTIAL_SOFT])
def test_python_partial_match_flags_report_exceptions(flag):
    pattern = pcre.compile("abc", pcre.Flag.NO_JIT)
    with pytest.raises(pcre.PcreErrorPartial):
        pattern.search("ab", options=flag)
    with pytest.raises(pcre.PcreErrorBadoption):
        pattern.fullmatch("ab", options=flag)
