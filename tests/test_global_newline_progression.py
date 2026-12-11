# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

import pytest

import pcre
from pcre import Flag


@pytest.fixture(params=[Flag.NO_JIT, Flag.JIT], ids=["interpreted", "jit"])
def engine(request):
    if request.param == Flag.JIT:
        request.getfixturevalue("require_jit_backend")
    return request.param


@pytest.mark.parametrize("newline", ["CRLF", "ANYCRLF", "ANY", "CR", "LF", "NUL"])
@pytest.mark.parametrize("as_bytes", [False, True], ids=["text", "bytes"])
def test_empty_global_matches_use_the_configured_newline(engine, newline, as_bytes):
    pattern = f"(*{newline})"
    subject = "é\r\nB"
    separator = "_"
    if as_bytes:
        pattern = pattern.encode()
        subject = b"A\r\nB"
        separator = b"_"
    empty = subject[:0]
    crlf_is_newline = newline in {"CRLF", "ANYCRLF", "ANY"}

    regex = pcre.compile(pattern, engine)
    positions = [0, 1, 3, 4] if crlf_is_newline else [0, 1, 2, 3, 4]
    assert [m.start() for m in regex.finditer(subject)] == positions
    assert regex.findall(subject) == [empty] * len(positions)
    expected_parts = [empty, subject[:1]]
    expected_parts += [subject[1:3]] if crlf_is_newline else [subject[1:2], subject[2:3]]
    expected_parts += [subject[3:], empty]
    assert regex.split(subject) == expected_parts
    assert regex.subn(lambda _: separator, subject) == (separator.join(expected_parts), len(positions))
    assert regex.subn(separator, subject) == (separator.join(expected_parts), len(positions))

    assert [m.start() for m in regex.finditer(subject, endpos=2)] == [0, 1, 2]
    assert len(regex.findall(subject, endpos=2)) == 3


def test_global_matching_retries_nonempty_before_advancing(engine):
    pattern = pcre.compile(r"(*CRLF)(?=\r\n)|\R", engine)

    matches = list(pattern.finditer("A\r\nB"))
    assert [m.span() for m in matches] == [(1, 1), (1, 3)]
    assert pattern.findall("A\r\nB") == ["", "\r\n"]


@pytest.mark.parametrize("as_bytes", [False, True], ids=["text", "bytes"])
def test_crlf_firstline_includes_end_of_subject(require_jit_backend, as_bytes):
    pattern, subject, replacement = ("(*CRLF)$", "a", "_")
    if as_bytes:
        pattern, subject, replacement = (b"(*CRLF)$", b"a", b"_")
    regex = pcre.compile(pattern, Flag.FIRSTLINE | Flag.JIT)

    assert regex.search(subject).span() == (1, 1)
    assert regex.search(subject, pos=1, endpos=1).span() == (1, 1)
    assert [m.span() for m in regex.finditer(subject)] == [(1, 1)]
    assert regex.findall(subject) == [subject[:0]]
    assert regex.split(subject) == [subject, subject[:0]]
    assert regex.subn(replacement, subject) == (subject + replacement, 1)


def test_global_iteration_retries_from_later_zero_width_match(engine):
    regex = pcre.compile(r"(?<=\G.)", engine)

    assert [m.start() for m in regex.finditer("abcd")] == [1, 2, 3, 4]
    assert [m.start() for m in regex.finditer("abcd", 1, 3)] == [2, 3]
    assert regex.findall("abcd") == ["", "", "", ""]
    assert regex.split("abcd") == ["a", "b", "c", "d", ""]
    assert regex.subn("_", "abcd") == ("a_b_c_d_", 4)
    assert regex.subn(lambda _: "_", "abcd") == ("a_b_c_d_", 4)


def test_nul_global_replacements_keep_both_crlf_positions():
    subject = "A\r\nB"

    assert pcre.subn("(*NUL)", "_", subject, count=3) == ("_A_\r_\nB", 3)
    assert pcre.sub("(*NUL)", "_", subject, count=3) == "_A_\r_\nB"
    assert pcre.subn("(*NUL)()", r"[\1]", subject, count=3) == ("[]A[]\r[]\nB", 3)
