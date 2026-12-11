# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

import pytest

import pcre


@pytest.fixture(params=[pcre.Flag.NO_JIT, pcre.Flag.JIT], ids=["interpreted", "jit"])
def engine(request):
    if request.param == pcre.Flag.JIT:
        request.getfixturevalue("require_jit_backend")
    return request.param


@pytest.mark.parametrize("pattern", ["a", "(a)", "(a)(b)"])
@pytest.mark.parametrize("prefix", ["", "🙂"], ids=["ucs2", "ucs4"])
def test_literal_shortcuts_validate_unicode_subjects(engine, pattern, prefix):
    subject = prefix + b"ab\x80ab".decode("utf-8", "surrogateescape")
    compiled = pcre.compile(pattern, engine)

    operations = [
        lambda: compiled.findall(subject),
        lambda: compiled.findall(subject, pos=1),
        lambda: compiled.split(subject, 1),
        lambda: compiled.sub("_", subject),
        lambda: compiled.subn("_", subject, 1),
    ]
    for operation in operations:
        with pytest.raises(UnicodeEncodeError):
            operation()


@pytest.mark.parametrize("pattern", ["a", "(a)", "(a)(b)"])
def test_module_literal_shortcuts_validate_unicode_subjects(pattern):
    subject = b"ab\x80ab".decode("utf-8", "surrogateescape")
    for operation in (
        lambda: pcre.findall(pattern, subject),
        lambda: pcre.split(pattern, subject),
        lambda: pcre.sub(pattern, "_", subject),
        lambda: pcre.subn(pattern, "_", subject),
    ):
        with pytest.raises(UnicodeEncodeError):
            operation()


def test_literal_validation_preserves_valid_unicode_and_surrogate_replacements():
    pattern = pcre.compile("(日)(🙂)")
    assert pattern.findall("x日🙂日🙂") == [("日", "🙂"), ("日", "🙂")]
    assert pattern.split("x日🙂") == ["x", "日", "🙂", ""]
    assert pcre.sub("日", "\udc80", "日🙂") == "\udc80🙂"
