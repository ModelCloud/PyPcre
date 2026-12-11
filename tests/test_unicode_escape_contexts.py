# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

import pytest

import pcre
from pcre import pcre as core
import pcre_ext_c as raw


@pytest.mark.parametrize(
    ("pattern", "expected", "subject", "flags"),
    [
        (r"\Q\u0041\E\u0042", r"\Q\u0041\E\x{0042}", r"\u0041B", 0),
        (r"\Q\U00110000", r"\Q\U00110000", r"\U00110000", 0),
        (r"[\Q]\E\u0041]", r"[\Q]\E\x{0041}]", "A", 0),
        (r"(?x)(*MARK:#\U00110000)\u0041", r"(?x)(*MARK:#\U00110000)\x{0041}", "A", 0),
        (r'(?x)(?C"#)\U00110000")\u0041', r'(?x)(?C"#)\U00110000")\x{0041}', "A", 0),
        (r"\#\u0041", r"\#\x{0041}", "#A", pcre.Flag.EXTENDED),
        (r"[#\u0041]", r"[#\x{0041}]", "A", pcre.Flag.EXTENDED),
        (r"[[:alpha:]#\u0041]", r"[[:alpha:]#\x{0041}]", "#", pcre.Flag.EXTENDED),
        (r"(?x)[[:incomplete]\u0041[[:alpha:]]", r"(?x)[[:incomplete]\x{0041}[[:alpha:]]", "[AB", 0),
        ("a # \\U00110000\n\\u0042", "a # \\U00110000\n\\x{0042}", "aB", pcre.Flag.EXTENDED),
        ("(?x)a # \\U00110000\n\\u0042", "(?x)a # \\U00110000\n\\x{0042}", "aB", 0),
        ("(?x:a # \\U00110000\n) #\\u0042", "(?x:a # \\U00110000\n) #\\x{0042}", "a #B", 0),
        (r"(?x)a(?-x:#\u0042)#\U00110000", r"(?x)a(?-x:#\x{0042})#\U00110000", "a#B", 0),
        ("(*CR)(?x)a # \\U00110000\r\\u0042", "(*CR)(?x)a # \\U00110000\r\\x{0042}", "aB", 0),
    ],
)
def test_unicode_compatibility_translates_only_active_escapes(pattern, expected, subject, flags):
    compiled = pcre.compile(pattern, flags | pcre.Flag.COMPAT_UNICODE_ESCAPE)
    assert compiled.pattern == expected
    assert compiled.fullmatch(subject)


def test_unicode_escape_translator_preserves_literal_mode():
    pattern = r"\U00110000"
    assert raw.translate_unicode_escapes(pattern, raw.PCRE2_LITERAL) == pattern


@pytest.mark.parametrize(
    ("source", "subject"),
    [
        (r"\u0061", "a"),
        (r"\U0010FFFF", "\U0010FFFF"),
        (r"[\u0023-\u002d]", "-"),
        (r"(?x)\u0023\u0020\U0001F600+", "# 😀😀"),
    ],
)
def test_unicode_compatibility_combines_with_alt_bsux(source, subject):
    flags = pcre.Flag.ALT_BSUX | pcre.Flag.COMPAT_UNICODE_ESCAPE
    assert pcre.fullmatch(source, subject, flags)


def test_global_unicode_compatibility_combines_with_alt_bsux():
    previous = core._DEFAULT_COMPAT_REGEX
    pcre.configure(compat_regex=True)
    try:
        assert pcre.fullmatch(r"\U000003c0", "π", pcre.Flag.ALT_BSUX)
    finally:
        pcre.configure(compat_regex=previous)


@pytest.mark.parametrize(
    ("source", "rewritten", "subject"),
    [
        (r"(*MARK:(?x)#\u0061", r"(*MARK:(?x)#\x{0061}", "#a"),
        (
            "(*MARK:[)(?x)# \\u0041\n\\u0061",
            "(*MARK:[)(?x)# \\u0041\n\\x{0061}",
            "a",
        ),
        (
            r"(*MARK:\Q)[(?x\E\u0041)#\u0061",
            r"(*MARK:\Q)[(?x\E\x{0041})#\x{0061}",
            "#a",
        ),
        (
            "(?x)(*MARK:A# \\u0041\nB)\\u0061",
            "(?x)(*MARK:A# \\u0041\nB)\\x{0061}",
            "a",
        ),
    ],
)
def test_unicode_escape_scanner_keeps_alt_verb_labels_in_their_own_context(
    source, rewritten, subject
):
    flags = pcre.Flag.ALT_VERBNAMES | pcre.Flag.COMPAT_UNICODE_ESCAPE
    compiled = pcre.compile(source, flags)
    assert compiled.pattern == rewritten
    assert compiled.fullmatch(subject)


@pytest.mark.parametrize("flags", [0, pcre.Flag.ALT_EXTENDED_CLASS])
def test_literal_bracket_inside_perl_set_keeps_following_comment_opaque(flags):
    source = "(?[[a[] | \\p{Greek}])(?x)# \\Q starts a quote\n\\u0042"
    expected = "(?[[a[] | \\p{Greek}])(?x)# \\Q starts a quote\n\\x{0042}"
    compiled = pcre.compile(source, flags | pcre.Flag.COMPAT_UNICODE_ESCAPE)
    assert compiled.pattern == expected
    assert compiled.fullmatch("[B")
    assert compiled.fullmatch("βB")


@pytest.mark.parametrize("separator", ["\u2028", "\u2029"])
def test_unicode_separators_terminate_comments_when_options_imply_utf(separator):
    source = "(*ANY)(?x)# comment" + separator + r"\u0041"
    expected = "(*ANY)(?x)# comment" + separator + r"\x{0041}"
    assert raw.translate_unicode_escapes(source, int(pcre.Flag.MATCH_INVALID_UTF)) == expected
    flags = (
        pcre.Flag.NO_UTF | pcre.Flag.MATCH_INVALID_UTF | pcre.Flag.COMPAT_UNICODE_ESCAPE
    )
    compiled = pcre.compile(source, flags)
    assert compiled.pattern == expected
    assert compiled.fullmatch("A")


@pytest.mark.parametrize(
    ("source", "rewritten", "subject"),
    [
        (r"(?xxx)[ ]#\u0041]", r"(?xxx)[ ]#\x{0041}]", "A"),
        (
            r"(?x:(?xxx:[ ]#\u0041])(?-x:#\u0042))",
            r"(?x:(?xxx:[ ]#\x{0041}])(?-x:#\x{0042}))",
            "A#B",
        ),
        (r"(?xxx-x)[ ]#\u0041", r"(?xxx-x)[ ]#\x{0041}", " #A"),
        (r"(?xxx)(?x)[ ]# \u0041]", r"(?xxx)(?x)[ ]# \u0041]", " "),
    ],
)
def test_repeated_extended_options_apply_within_one_scope(source, rewritten, subject):
    compiled = pcre.compile(source, pcre.Flag.COMPAT_UNICODE_ESCAPE)
    assert compiled.pattern == rewritten
    assert compiled.fullmatch(subject)


@pytest.mark.parametrize("directive", ["UTF", "UTF8"])
@pytest.mark.parametrize("separator", ["\u2028", "\u2029"])
def test_utf_directive_aliases_enable_unicode_comments_in_scoped_classes(
    directive, separator
):
    prefix = f"(*{directive})(*ANY)(?x:# note{separator}"
    source = prefix + r"[\u0041])"
    expected = prefix + r"[\x{0041}])"
    assert raw.translate_unicode_escapes(source, 0) == expected

    flags = pcre.Flag.NO_UTF | pcre.Flag.COMPAT_UNICODE_ESCAPE
    compiled = pcre.compile(source, flags)
    assert compiled.pattern == expected
    assert compiled.fullmatch("A")
