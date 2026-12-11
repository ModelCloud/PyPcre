# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

import pcre
import pytest

_PCRE2_VERSION = tuple(
    int(part)
    for part in pcre.pcre_ext_c.PCRE2_VERSION.split()[0].partition("-")[0].split(".")[:2]
)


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


@pytest.mark.parametrize("method", ["match", "search", "fullmatch", "findall", "finditer", "split"])
def test_effective_non_utf_mode_rejects_non_ascii_text(method):
    compiled = pcre.compile(".", pcre.Flag.NO_UTF)
    with pytest.raises(pcre.PcreErrorUtfIsDisabled):
        result = getattr(compiled, method)("é")
        if method == "finditer":
            list(result)
    assert compiled.fullmatch("a").span() == (0, 1)


def test_utf_opt_in_and_byte_matches_still_work_with_no_utf_defaults():
    for source, flags in (
        ("(*UTF).", pcre.Flag.NO_UTF),
        (".", pcre.Flag.NO_UTF | pcre.Flag.UTF),
    ):
        assert pcre.compile(source, flags).fullmatch("é").group() == "é"
    assert pcre.compile(b".", pcre.Flag.NO_UTF).findall("é".encode()) == [b"\xc3", b"\xa9"]


def test_native_text_pattern_without_utf_rejects_non_ascii_substitution():
    compiled = pcre.pcre_ext_c.compile(".", jit=False)
    with pytest.raises(pcre.PcreErrorUtfIsDisabled):
        compiled.substitute("é", replacement="x", count=0)


@pytest.mark.parametrize("source", ["(?i)ABC", b"(?i)ABC"])
def test_inline_option_text_is_literal_in_literal_mode(source):
    compiled = pcre.compile(source, pcre.Flag.LITERAL)
    assert not compiled.flags & pcre.Flag.CASELESS
    assert compiled.fullmatch(source)
    assert compiled.fullmatch(source.lower()) is None
    caseless = pcre.compile(source, pcre.Flag.LITERAL | pcre.Flag.CASELESS)
    assert caseless.flags & pcre.Flag.CASELESS
    assert caseless.fullmatch(source.lower())


@pytest.mark.parametrize(
    ("source", "flags", "present", "absent", "subject"),
    [
        ("(?xx)[ ]A]", 0, pcre.Flag.EXTENDED | pcre.Flag.EXTENDED_MORE, 0, "A"),
        ("(?x)[ ]A", pcre.Flag.EXTENDED_MORE, pcre.Flag.EXTENDED, pcre.Flag.EXTENDED_MORE, " A"),
        ("(?-x)[ ]A", pcre.Flag.EXTENDED_MORE, 0, pcre.Flag.EXTENDED | pcre.Flag.EXTENDED_MORE, " A"),
        (
            "(?^)[ ]A",
            pcre.Flag.CASELESS | pcre.Flag.EXTENDED | pcre.Flag.MULTILINE | pcre.Flag.UNGREEDY,
            pcre.Flag.UNGREEDY,
            pcre.Flag.CASELESS | pcre.Flag.EXTENDED | pcre.Flag.MULTILINE,
            " A",
        ),
        ("(*UTF)(*CRLF)(?i)a", 0, pcre.Flag.CASELESS | pcre.Flag.UTF, 0, "A"),
        ("(*UTF)(?-i)a", pcre.Flag.CASELESS, pcre.Flag.UTF, pcre.Flag.CASELESS, "a"),
        pytest.param(
            "(?aT)(?r)(?)(?i)a",
            0,
            pcre.Flag.CASELESS,
            0,
            "A",
            marks=pytest.mark.skipif(
                _PCRE2_VERSION < (10, 43),
                reason="inline ASCII and caseless restrictions require PCRE2 10.43",
            ),
        ),
        ("(?i:a)", 0, 0, pcre.Flag.CASELESS, "A"),
    ],
)
def test_flags_follow_leading_compile_modes(source, flags, present, absent, subject):
    compiled = pcre.compile(source, flags)
    assert compiled.flags & present == present
    assert not compiled.flags & absent
    assert compiled.fullmatch(subject)


@pytest.mark.parametrize(
    ("source", "flags", "subject"),
    [
        ("(?#note)(?i)a", 0, "A"),
        (" \t(?i)a", pcre.X, "A"),
        ("(?x)# note\n(?i)a", 0, "A"),
        ("(*CRLF)(?x)# note\r\n(?i)a", 0, "A"),
        ("(*ANY)(?x)# note\u2028(?i)a", 0, "A"),
        ("(?x)\u0085\u200e(?i)a", 0, "A"),
        (b"(?x)\x85(?i)a", 0, b"A"),
        (r"\Q\E(?i)a", 0, "A"),
        (r"\E(?i)a", 0, "A"),
    ],
)
def test_ignored_pattern_prefixes_keep_effective_inline_flags(source, flags, subject):
    compiled = pcre.compile(source, flags)
    assert compiled.flags & pcre.I
    assert compiled.fullmatch(subject)


@pytest.mark.parametrize(
    ("pattern", "subject"),
    [(r"(?x)\Q \E(?i)a", " A"), (" (?i)a", " A"), ("(?#note)(?i:a)", "A")],
)
def test_flag_discovery_stops_at_a_real_token_or_scoped_group(pattern, subject):
    compiled = pcre.compile(pattern)
    assert not compiled.flags & pcre.I
    assert compiled.fullmatch(subject)


@pytest.mark.parametrize(
    ("source", "subject"),
    [("a # comment", "a"), (b"a # comment", b"a")],
)
def test_external_extended_more_reports_implied_extended_mode(source, subject):
    compiled = pcre.compile(source, pcre.Flag.EXTENDED_MORE)
    inline = b"(?xx)" if isinstance(source, bytes) else "(?xx)"
    assert compiled.flags == pcre.compile(inline + source).flags
    assert compiled.flags & pcre.Flag.EXTENDED
    assert compiled.fullmatch(subject)


@pytest.mark.parametrize("source", ["(*NO_START_OPT)a", "(*UTF)(*CRLF)(*NO_START_OPT)a"])
def test_jit_preserves_an_explicit_no_start_opt_directive(source):
    flags = pcre.Flag
    try:
        pcre.compile("jit-probe", flags.JIT)
    except pcre.PcreErrorJitBadoption:
        pytest.skip("The linked PCRE2 is unavailable for JIT matching")
    interpreted = pcre.compile(source, flags.NO_JIT)
    compiled = pcre.compile(source, flags.JIT)
    assert compiled.jit
    assert interpreted.flags & flags.NO_START_OPTIMIZE
    assert compiled.flags & flags.NO_START_OPTIMIZE
    assert compiled.fullmatch("a")
    assert not pcre.compile("a", flags.JIT).flags & flags.NO_START_OPTIMIZE
