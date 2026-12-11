# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0


import re

import pytest

import pcre


@pytest.mark.parametrize("pattern", [r"(?P<word>\w+)|\W", r"é*|🙂"])
def test_iterator_matches_retain_unicode_character_spans(pattern):
    text = "α🙂éa !é🙂Ω"
    expected = list(re.compile(pattern).finditer(text, 1, 8))
    matches = list(pcre.compile(pattern).finditer(text, 1, 8))

    assert [match.regs for match in matches] == [match.regs for match in expected]
    for match, wanted in zip(reversed(matches), reversed(expected), strict=True):
        assert match.span() == match.span(0) == wanted.span()
        assert (match.start(), match.end()) == wanted.span()
        assert match.group() == wanted.group()


def test_callback_substitution_uses_unicode_character_spans():
    text = "éa 🙂!b\n" * 8
    pattern = r"\w+|\W"

    def replace(match):
        return f"{match.start()}:{match.group()}"

    assert pcre.compile(pattern).sub(replace, text) == re.sub(pattern, replace, text)
