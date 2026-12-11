# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

import pytest

import pcre
from pcre import Flag


def test_execution_anchors_are_respected(require_jit_backend):
    pattern = pcre.compile(r"a.*?", Flag.JIT)

    assert pattern.search("ba", options=Flag.ANCHORED) is None
    assert list(pattern.finditer("ba", options=Flag.ANCHORED)) == []
    assert pattern.findall("ba", options=Flag.ANCHORED) == []

    assert pattern.match("ab", options=Flag.ENDANCHORED).group() == "ab"
    assert pattern.search("ab", options=Flag.ENDANCHORED).group() == "ab"
    assert [m.group() for m in pattern.finditer(
        "ab", options=Flag.ENDANCHORED
    )] == ["ab"]
    assert pattern.findall("ab", options=Flag.ENDANCHORED) == ["ab"]
    assert pattern.jit


@pytest.mark.parametrize(
    "expression,subject",
    [(r"(*NOTEMPTY)a*", "ab"), (r"(*UCP)(*NOTEMPTY_ATSTART)a*", "ba")],
)
def test_inline_nonempty_directives_match_interpreter(require_jit_backend, expression, subject):
    expected = pcre.compile(expression, Flag.NO_JIT)
    pattern = pcre.compile(expression, Flag.JIT)

    for method in ("match", "search", "fullmatch"):
        ordinary = getattr(expected, method)("")
        jitted = getattr(pattern, method)("")
        assert jitted is ordinary is None
    assert [m.span() for m in pattern.finditer(subject)] == [
        m.span() for m in expected.finditer(subject)
    ]
    assert pattern.findall(subject) == expected.findall(subject)
    assert pattern.split(subject) == expected.split(subject)
    assert pattern.subn("_", subject) == expected.subn("_", subject)
    assert pattern.jit


def test_implicit_anchors_allow_resetting_the_reported_start(require_jit_backend):
    pattern = pcre.compile(r"a\K.", Flag.JIT)

    assert pattern.match("ab").span() == (1, 2)
    assert pattern.fullmatch("ab").span() == (1, 2)
    assert pattern.match("zab") is None
    assert pattern.fullmatch("zab") is None
    assert pattern.match("zab", pos=1).span() == (2, 3)


@pytest.mark.parametrize("option", [Flag.PARTIAL_SOFT, Flag.PARTIAL_HARD])
@pytest.mark.parametrize("method", ["search", "match", "findall", "finditer"])
def test_partial_options_keep_interpreted_compile_behavior(require_jit_backend, option, method):
    expression = r"(?:(?=a)|a)"
    def result(pattern):
        try:
            match = getattr(pattern, method)("", options=option)
            return list(match) if method == "finditer" else match
        except pcre.PcreErrorPartial:
            return "partial"

    interpreted = pcre.compile(expression, Flag.NO_JIT)
    jitted = pcre.compile(expression, Flag.JIT)
    assert result(jitted) == result(interpreted)
    assert jitted.jit


def test_partial_result_preserves_jit_code(require_jit_backend):
    pattern = pcre.compile(r"ab", Flag.JIT)

    with pytest.raises(pcre.PcreErrorPartial):
        pattern.search("a", options=Flag.PARTIAL_SOFT)

    assert pattern.jit
    assert pattern.search("ab").group() == "ab"


@pytest.mark.parametrize("option", [Flag.PARTIAL_SOFT, Flag.PARTIAL_HARD])
def test_fullmatch_rejects_partial_options_before_literal_prescan(option):
    pattern = pcre.compile(r"a.*?", Flag.NO_JIT)

    with pytest.raises(pcre.PcreErrorBadoption):
        pattern.fullmatch("", options=option)


@pytest.mark.parametrize("method", ["match", "search", "fullmatch", "findall", "finditer"])
@pytest.mark.parametrize(
    "options", [Flag.DFA_RESTART, Flag.ENDANCHORED | Flag.PARTIAL_SOFT]
)
def test_invalid_options_raise_even_when_no_result_is_possible(method, options):
    pattern = pcre.compile("a", Flag.NO_JIT)
    for args in [("a",), ("z",), ("a", 1, 0)]:
        with pytest.raises(pcre.PcreErrorBadoption):
            result = getattr(pattern, method)(*args, options=options)
            if method == "finditer":
                list(result)


@pytest.mark.parametrize("mode", [Flag.NO_JIT, Flag.JIT])
def test_copy_matched_subject_preserves_python_matches(request, mode):
    if mode == Flag.JIT:
        request.getfixturevalue("require_jit_backend")
    pattern = pcre.compile(r"(?P<word>日.)", mode)
    subject = "日本"
    options = Flag.COPY_MATCHED_SUBJECT

    for match in (
        pattern.search(subject, options=options),
        pattern.match(subject, options=options),
        pattern.fullmatch(subject, options=options),
        next(pattern.finditer(subject, options=options)),
    ):
        assert match is not None
        assert match.string is subject
        assert match.span("word") == (0, 2)
        assert match["word"] == subject

    assert pattern.findall(subject, options=options) == [subject]


@pytest.mark.parametrize("mode", [Flag.NO_JIT, Flag.JIT])
def test_copy_matched_subject_preserves_mutable_buffer_snapshots(request, mode):
    if mode == Flag.JIT:
        request.getfixturevalue("require_jit_backend")
    pattern = pcre.compile(rb"(?P<word>[a-z]+)", mode)
    subject = bytearray(b"orange")
    match = pattern.search(subject, options=Flag.COPY_MATCHED_SUBJECT)
    subject[:] = b"banana"

    assert match is not None
    assert match.string is subject
    assert match.span("word") == (0, 6)
    assert match["word"] == b"orange"
