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
