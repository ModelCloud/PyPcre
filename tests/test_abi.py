# SPDX-FileCopyrightText: 2025 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

"""Exercise the stable native ABI consumed by Tokenicer."""

import ctypes
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pcre_ext_c
import pytest


class _Api(ctypes.Structure):
    _fields_ = [
        ("version", ctypes.c_int),
        (
            "compile",
            ctypes.CFUNCTYPE(
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_size_t,
                ctypes.c_uint32,
                ctypes.c_char_p,
                ctypes.c_size_t,
            ),
        ),
        ("free", ctypes.CFUNCTYPE(None, ctypes.c_void_p)),
        (
            "next_match",
            ctypes.CFUNCTYPE(
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_size_t,
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_size_t),
            ),
        ),
        ("capture_count", ctypes.CFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)),
        (
            "for_each_match",
            ctypes.CFUNCTYPE(
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_char_p,
                ctypes.c_size_t,
                ctypes.CFUNCTYPE(
                    ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t
                ),
                ctypes.c_void_p,
            ),
        ),
        (
            "iterator_create",
            ctypes.CFUNCTYPE(
                ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t
            ),
        ),
        (
            "iterator_next",
            ctypes.CFUNCTYPE(
                ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                ctypes.POINTER(ctypes.c_size_t),
            ),
        ),
        ("iterator_free", ctypes.CFUNCTYPE(None, ctypes.c_void_p)),
    ]


def _api():
    pointer = ctypes.pythonapi.PyCapsule_GetPointer
    pointer.restype = ctypes.c_void_p
    pointer.argtypes = [ctypes.py_object, ctypes.c_char_p]
    raw = pointer(pcre_ext_c._abi, b"pypcre._abi")
    assert raw
    return ctypes.cast(raw, ctypes.POINTER(_Api)).contents


def test_abi_capsule_is_present():
    assert pcre_ext_c._abi is not None


@pytest.mark.parametrize("source", [rb"\p{L}+", rb"(*NO_JIT)\p{L}+"])
def test_abi_compiles_and_matches(source):
    api = _api()
    assert api.version == 3
    error = ctypes.create_string_buffer(256)
    pattern = api.compile(source, len(source), 0, error, 256)
    assert pattern, error.value
    try:
        subject = b"hello world"
        offset = ctypes.c_size_t(0)
        start = ctypes.c_size_t(0)
        end = ctypes.c_size_t(0)
        assert api.next_match(
            pattern,
            subject,
            len(subject),
            ctypes.byref(offset),
            ctypes.byref(start),
            ctypes.byref(end),
        ) == 1
        assert (start.value, end.value) == (0, 5)
        assert api.next_match(
            pattern,
            subject,
            len(subject),
            ctypes.byref(offset),
            ctypes.byref(start),
            ctypes.byref(end),
        ) == 1
        assert (start.value, end.value) == (6, 11)
        assert api.next_match(
            pattern,
            subject,
            len(subject),
            ctypes.byref(offset),
            ctypes.byref(start),
            ctypes.byref(end),
        ) == 0
    finally:
        api.free(pattern)


_INVALID_UTF8 = [
    b"\xff",
    b"\x80",
    b"\xe2\x96",  # truncated 3-byte sequence
    b"\xf0\x9f\x98",  # truncated 4-byte sequence
    b"\xc0\x80",  # overlong 2-byte
    b"\xe0\x80\x80",  # overlong 3-byte
    b"\xed\xa0\x80",  # surrogate
    b"\xf4\x90\x80\x80",  # above U+10FFFF
    b"ok\xffok",
]


def test_abi_next_match_rejects_invalid_utf8():
    """The JIT entry point performs no UTF check, so the ABI must.

    A strict pattern over a truncated or overlong subject would let PCRE2 read
    past the subject; next_match reports failure instead.
    """
    api = _api()
    expression = rb"\p{L}+"
    pattern = api.compile(expression, len(expression), 0, None, 0)
    assert pattern
    try:
        for subject in _INVALID_UTF8:
            offset = ctypes.c_size_t(0)
            start = ctypes.c_size_t(0)
            end = ctypes.c_size_t(0)
            assert (
                api.next_match(
                    pattern,
                    subject,
                    len(subject),
                    ctypes.byref(offset),
                    ctypes.byref(start),
                    ctypes.byref(end),
                )
                == -1
            ), subject
        subject = "héllo 世界".encode()
        offset = ctypes.c_size_t(0)
        start = ctypes.c_size_t(0)
        end = ctypes.c_size_t(0)
        assert (
            api.next_match(
                pattern,
                subject,
                len(subject),
                ctypes.byref(offset),
                ctypes.byref(start),
                ctypes.byref(end),
            )
            == 1
        )
        assert (start.value, end.value) == (0, 6)
        # A start offset inside a multi-byte character is not a boundary.
        offset = ctypes.c_size_t(2)  # second byte of "é" in "héllo"
        start = ctypes.c_size_t(0)
        end = ctypes.c_size_t(0)
        assert (
            api.next_match(
                pattern,
                subject,
                len(subject),
                ctypes.byref(offset),
                ctypes.byref(start),
                ctypes.byref(end),
            )
            == -1
        )
    finally:
        api.free(pattern)


@pytest.mark.skipif(sys.platform == "win32", reason="needs mmap PROT_NONE")
def test_abi_next_match_does_not_read_past_subject():
    """End the subject at a PROT_NONE page boundary.

    Without the UTF-8 check, the JIT reads the byte after a truncated sequence
    and the process dies with SIGSEGV; the ABI must return -1 instead.
    """
    import mmap

    api = _api()
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_long,
    ]
    libc.mprotect.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    prot_read, prot_write, prot_none = 1, 2, 0
    map_private, map_anon = 2, 0x20
    page = mmap.PAGESIZE
    base = libc.mmap(
        None, 2 * page, prot_read | prot_write, map_private | map_anon, -1, 0
    )
    assert base not in (None, ctypes.c_void_p(-1).value)
    assert libc.mprotect(ctypes.c_void_p(base + page), page, prot_none) == 0
    payload = b"a\xe2\x96"
    address = base + page - len(payload)
    ctypes.memmove(address, payload, len(payload))

    expression = rb"\p{L}+"
    pattern = api.compile(expression, len(expression), 0, None, 0)
    assert pattern
    offset = ctypes.c_size_t(0)
    start = ctypes.c_size_t(1)
    end = ctypes.c_size_t(1)
    try:
        rc = api.next_match(
            pattern,
            ctypes.cast(ctypes.c_void_p(address), ctypes.c_char_p),
            len(payload),
            ctypes.byref(offset),
            ctypes.byref(start),
            ctypes.byref(end),
        )
    finally:
        api.free(pattern)
    assert rc == -1
    assert (start.value, end.value) == (1, 1)


def test_abi_utf8_check_matches_cpython_strict_decoder():
    """The ABI's accept/reject decision must equal Python's strict decoder."""
    import random

    api = _api()
    expression = rb"(?s)."
    pattern = api.compile(expression, len(expression), 0, None, 0)
    assert pattern
    rng = random.Random(20261213)
    samples = [
        b"",
        b"\x00",
        b"\x7f",
        b"\xc2\x80",
        b"\xdf\xbf",
        b"\xe0\xa0\x80",
        b"\xef\xbf\xbf",
        b"\xf0\x90\x80\x80",
        b"\xf4\x8f\xbf\xbf",
        b"\xed\x9f\xbf",
    ]
    samples += [rng.randbytes(rng.randrange(0, 8)) for _ in range(4000)]
    samples += [
        bytes(rng.choice([0x41, 0x80, 0xBF, 0xC0, 0xC2, 0xE0, 0xED, 0xF0, 0xF4, 0xF5])
              for _ in range(rng.randrange(1, 6)))
        for _ in range(4000)
    ]
    try:
        for subject in samples:
            try:
                subject.decode("utf-8")
                expected = 1
            except UnicodeDecodeError:
                expected = -1
            offset = ctypes.c_size_t(0)
            start = ctypes.c_size_t(0)
            end = ctypes.c_size_t(0)
            rc = api.next_match(
                pattern,
                subject,
                len(subject),
                ctypes.byref(offset),
                ctypes.byref(start),
                ctypes.byref(end),
            )
            if expected == 1:
                assert rc != -1, subject  # valid UTF-8 is never rejected
            else:
                assert rc == -1, subject  # invalid UTF-8 is always rejected
    finally:
        api.free(pattern)


@pytest.mark.parametrize("prefix", [b"", b"(*NO_JIT)"])
@pytest.mark.parametrize(
    ("subject", "expected", "status"),
    [
        (b"hello world", [(0, 5), (6, 11)], 0),
        ("élan Ελληνικά 漢字".encode(), [(0, 5), (6, 22), (23, 29)], 0),
        (b"", [], 0),
        (b"hello \xff", [], -1),
    ],
)
def test_abi_streams_every_match(prefix, subject, expected, status):
    api = _api()
    error = ctypes.create_string_buffer(256)
    source = prefix + rb"\p{L}+"
    pattern = api.compile(source, len(source), 0, error, 256)
    assert pattern, error.value
    seen = []

    def visit(_context, start, end):
        seen.append((start, end))
        return 0

    callback = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t)(visit)
    try:
        assert api.for_each_match(pattern, subject, len(subject), callback, None) == status
        assert seen == expected
    finally:
        api.free(pattern)


@pytest.mark.parametrize("prefix", [b"", b"(*NO_JIT)"])
def test_abi_stream_callback_can_stop_after_first_match(prefix):
    api = _api()
    error = ctypes.create_string_buffer(256)
    source = prefix + rb"\p{L}+"
    pattern = api.compile(source, len(source), 0, error, 256)
    assert pattern, error.value
    seen = []

    def visit(_context, start, end):
        seen.append((start, end))
        return 1

    callback = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t)(visit)
    try:
        subject = "élan 漢字".encode()
        assert api.for_each_match(pattern, subject, len(subject), callback, None) == 0
        assert seen == [(0, 5)]
    finally:
        api.free(pattern)


def test_abi_reports_compile_errors():
    api = _api()
    error = ctypes.create_string_buffer(256)
    pattern = api.compile(b"(", 1, 0, error, 256)
    assert not pattern
    assert error.value


def test_jit_capability_is_shared_and_warns_once():
    script = textwrap.dedent(r"""
        from concurrent.futures import ThreadPoolExecutor
        import pcre
        from test_abi import test_abi_compiles_and_matches

        def compile_and_match(index):
            text = f"token{index}"
            pattern = pcre.compile(text)
            assert pattern.fullmatch(text)
            test_abi_compiles_and_matches(text.encode() + rb"|\p{L}+")
            return pattern.jit

        with ThreadPoolExecutor(max_workers=8) as pool:
            states = set(pool.map(compile_and_match, range(32)))
        assert len(states) == 1
        print(int(states.pop()))
    """)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parent,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() in {"0", "1"}
    expected_warnings = int(result.stdout.strip() == "0")
    assert result.stderr.count("PyPcre warning: PCRE2 JIT is unavailable") == expected_warnings


@pytest.mark.parametrize("literal", [False, True])
def test_abi_no_jit_directive_does_not_consume_fallback_warning(
    jit_backend_available, literal
):
    script = textwrap.dedent(rf"""
        import ctypes
        import os
        import pcre_ext_c as raw
        from test_abi import _api

        api = _api()

        def check(source, options, subject, span):
            error = ctypes.create_string_buffer(256)
            pattern = api.compile(source, len(source), options, error, len(error))
            assert pattern, error.value
            try:
                offset = ctypes.c_size_t()
                start = ctypes.c_size_t()
                end = ctypes.c_size_t()
                assert api.next_match(
                    pattern, subject, len(subject), ctypes.byref(offset),
                    ctypes.byref(start), ctypes.byref(end)
                ) == 1
                assert (start.value, end.value) == span
            finally:
                api.free(pattern)

        check(b"(*UTF)(*LIMIT_MATCH=100)(*NO_JIT)[0-9]+", 0, b"record42", (6, 8))
        os.write(2, b"ordinary native compile\n")
        if {literal!r}:
            check(b"(*NO_JIT)", raw.PCRE2_LITERAL, b"x (*NO_JIT)", (2, 11))
        else:
            check(b"[0-9]+", 0, b"record42", (6, 8))
        check(b"[0-9]+", 0, b"record42", (6, 8))
    """)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parent,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    before, after = result.stderr.split("ordinary native compile\n", 1)
    warning = "PyPcre warning: PCRE2 JIT is unavailable"
    assert warning not in before
    assert after.count(warning) == int(not jit_backend_available)


def test_abi_literal_compile_works_with_each_scan_method():
    api = _api()
    source = b"a+b"
    error = ctypes.create_string_buffer(256)
    pattern = api.compile(source, len(source), pcre_ext_c.PCRE2_LITERAL, error, len(error))
    assert pattern, error.value
    offset = ctypes.c_size_t()
    start = ctypes.c_size_t()
    end = ctypes.c_size_t()
    subject = b"aaab a+b"
    spans = []
    callback_type = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t)

    @callback_type
    def visit(_context, left, right):
        spans.append((left, right))
        return 0

    try:
        assert api.next_match(
            pattern, subject, len(subject), ctypes.byref(offset),
            ctypes.byref(start), ctypes.byref(end)
        ) == 1
        assert (start.value, end.value) == (5, 8)
        assert api.for_each_match(pattern, subject, len(subject), visit, None) == 0
        assert spans == [(5, 8)]

        iterator = api.iterator_create(pattern, subject, len(subject))
        assert iterator
        try:
            assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 1
            assert (start.value, end.value) == (5, 8)
            assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 0
        finally:
            api.iterator_free(iterator)
    finally:
        api.free(pattern)


def test_abi_compiles_a_zero_length_pattern():
    api = _api()
    error = ctypes.create_string_buffer(256)
    pattern = api.compile(b"", 0, 0, error, len(error))
    assert pattern, error.value
    try:
        subject = b"ab"
        offset = ctypes.c_size_t()
        start = ctypes.c_size_t()
        end = ctypes.c_size_t()
        assert api.next_match(
            pattern, subject, len(subject), ctypes.byref(offset),
            ctypes.byref(start), ctypes.byref(end)
        ) == 0
    finally:
        api.free(pattern)


def _malloc_used():
    class Allocations(ctypes.Structure):
        _fields_ = [
            ("blocks", ctypes.c_uint),
            ("used", ctypes.c_size_t),
            ("touched", ctypes.c_size_t),
            ("allocated", ctypes.c_size_t),
        ]

    stats = ctypes.CDLL(None).malloc_zone_statistics
    stats.argtypes = [ctypes.c_void_p, ctypes.POINTER(Allocations)]
    stats.restype = None

    value = Allocations()
    stats(None, ctypes.byref(value))
    return value.used


@pytest.mark.skipif(sys.platform != "darwin", reason="needs malloc zone statistics")
def test_abi_releases_oversized_match_storage():
    from concurrent.futures import ThreadPoolExecutor

    def match_long_subject():
        api = _api()
        expression = rb"(*NO_JIT)(?:[a-z],?)*END"
        subject = b"a," * 50_000 + b"END"
        pattern = api.compile(expression, len(expression), 0, None, 0)
        assert pattern
        try:
            offset = ctypes.c_size_t()
            start = ctypes.c_size_t()
            end = ctypes.c_size_t()
            assert api.next_match(
                pattern, subject, len(subject), ctypes.byref(offset),
                ctypes.byref(start), ctypes.byref(end)
            ) == 1
            assert (start.value, end.value) == (0, len(subject))
        finally:
            api.free(pattern)

    with ThreadPoolExecutor(1) as pool:
        before = pool.submit(_malloc_used).result()
        pool.submit(match_long_subject).result()
        after = pool.submit(_malloc_used).result()
        assert after - before < 4 * 1024 * 1024



@pytest.mark.parametrize("prefix", [b"", b"(*NO_JIT)"])
def test_abi_pull_iterator_owns_pattern_and_subject(prefix):
    api = _api()
    pattern_bytes = prefix + rb"\p{L}+"
    pattern = api.compile(pattern_bytes, len(pattern_bytes), 0, None, 0)
    assert pattern
    subject = ctypes.create_string_buffer("café β".encode("utf-8"))
    iterator = api.iterator_create(pattern, subject, len(subject) - 1)
    api.free(pattern)
    assert iterator
    try:
        subject.value = b"x"
        start = ctypes.c_size_t()
        end = ctypes.c_size_t()
        for expected in ((0, 5), (6, 8)):
            assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 1
            assert (start.value, end.value) == expected
        for _ in range(2):
            assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 0
    finally:
        api.iterator_free(iterator)


def test_abi_independent_pull_iterators_share_a_pattern():
    from concurrent.futures import ThreadPoolExecutor

    api = _api()
    expression = rb"(*NO_JIT)\p{L}+"
    pattern = api.compile(expression, len(expression), 0, None, 0)
    assert pattern

    def scan(count):
        subject = "é ".encode("utf-8") * count
        iterator = api.iterator_create(pattern, subject, len(subject))
        assert iterator
        start = ctypes.c_size_t()
        end = ctypes.c_size_t()
        try:
            for index in range(count):
                assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 1
                assert (start.value, end.value) == (index * 3, index * 3 + 2)
            assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 0
        finally:
            api.iterator_free(iterator)

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(scan, range(100, 108)))
    finally:
        api.free(pattern)


def test_abi_jit_start_optimization_preserves_matches():
    api = _api()
    source = b"0?a[b ]{0,2}"
    subject = b" ab "
    error = ctypes.create_string_buffer(256)
    pattern = api.compile(source, len(source), 0, error, len(error))
    assert pattern, error.value
    try:
        offset = ctypes.c_size_t()
        start = ctypes.c_size_t()
        end = ctypes.c_size_t()
        assert api.next_match(
            pattern, subject, len(subject), ctypes.byref(offset),
            ctypes.byref(start), ctypes.byref(end)
        ) == 1
        assert (start.value, end.value) == (1, 4)

        iterator = api.iterator_create(pattern, subject, len(subject))
        assert iterator
        try:
            assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 1
            assert (start.value, end.value) == (1, 4)
        finally:
            api.iterator_free(iterator)
    finally:
        api.free(pattern)


@pytest.mark.skipif(sys.platform != "darwin", reason="needs malloc zone statistics")
def test_abi_iterator_releases_match_storage_before_resuming():
    api = _api()
    expression = rb"(*NO_JIT)(?:[a-z],?)*END|[0-9]+"
    first = b"a," * 50_000 + b"END"
    subject = first + b" id=42"
    pattern = api.compile(expression, len(expression), 0, None, 0)
    assert pattern
    iterator = api.iterator_create(pattern, subject, len(subject))
    api.free(pattern)
    assert iterator
    start = ctypes.c_size_t()
    end = ctypes.c_size_t()
    try:
        before = _malloc_used()
        assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 1
        assert (start.value, end.value) == (0, len(first))
        assert _malloc_used() - before < 4 * 1024 * 1024

        assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 1
        assert (start.value, end.value) == (len(subject) - 2, len(subject))
        for _ in range(2):
            assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 0
        assert _malloc_used() - before < 4 * 1024 * 1024
    finally:
        api.iterator_free(iterator)


@pytest.mark.skipif(sys.platform != "darwin", reason="needs malloc zone statistics")
@pytest.mark.parametrize(
    ("expression", "terminal"),
    [(rb"(*NO_JIT)^HEAD", 0), (rb"(*NO_JIT)(*LIMIT_MATCH=1)^(HEAD)", -1)],
)
def test_abi_terminal_iterator_releases_subject_snapshot(expression, terminal):
    api = _api()
    subject = b"HEAD" + b"x" * (2 * 1024 * 1024)
    pattern = api.compile(expression, len(expression), 0, None, 0)
    assert pattern
    before = _malloc_used()
    iterators = [api.iterator_create(pattern, subject, len(subject)) for _ in range(4)]
    api.free(pattern)
    assert all(iterators)

    start = ctypes.c_size_t()
    end = ctypes.c_size_t()
    try:
        for iterator in iterators:
            if terminal == 0:
                assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 1
                assert (start.value, end.value) == (0, 4)
            for _ in range(2):
                assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == terminal
        assert _malloc_used() - before < len(subject)
    finally:
        for iterator in iterators:
            api.iterator_free(iterator)


@pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS ps virtual-size counters")
def test_abi_unstarted_iterators_postpone_jit_reservations(require_jit_backend):
    def virtual_kib():
        command = ["ps", "-o", "vsz=", "-p", str(os.getpid())]
        return int(subprocess.check_output(command, timeout=5))

    api = _api()
    subject = b"record42"
    expression = rb"[0-9]+"
    pattern = api.compile(expression, len(expression), 0, None, 0)
    assert pattern
    before = virtual_kib()
    iterators = [api.iterator_create(pattern, subject, len(subject)) for _ in range(96)]
    api.free(pattern)
    assert all(iterators)

    start = ctypes.c_size_t()
    end = ctypes.c_size_t()
    try:
        assert virtual_kib() - before < 32 * 1024
        for iterator in iterators:
            assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 1
            assert (start.value, end.value) == (6, 8)
    finally:
        for iterator in iterators:
            api.iterator_free(iterator)


def test_abi_iterator_accepts_an_owned_empty_subject():
    api = _api()
    pattern = api.compile(b"x", 1, 0, None, 0)
    assert pattern
    iterator = api.iterator_create(pattern, b"", 0)
    api.free(pattern)
    assert iterator

    start = ctypes.c_size_t()
    end = ctypes.c_size_t()
    try:
        assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 0
        assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 0
    finally:
        api.iterator_free(iterator)


@pytest.mark.parametrize("prefix", [b"", b"(*NO_JIT)"])
@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("é β".encode("utf-8"), [(0, 2), (3, 5)]),
        (b"ab \xff cd", [(0, 2), (5, 7)]),
        (b"\x80 ab", [(2, 4)]),
    ],
)
def test_abi_tolerant_stream_handles_valid_and_invalid_utf(prefix, subject, expected):
    api = _api()
    expression = prefix + rb"\p{L}+"
    match_invalid_utf = 0x04000000
    pattern = api.compile(expression, len(expression), match_invalid_utf, None, 0)
    assert pattern
    streamed = []

    def visit(_context, start, end):
        streamed.append((start, end))
        return 0

    callback = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t)(visit)
    iterator = api.iterator_create(pattern, subject, len(subject))
    assert iterator
    start = ctypes.c_size_t()
    end = ctypes.c_size_t()
    try:
        assert api.for_each_match(pattern, subject, len(subject), callback, None) == 0
        assert streamed == expected
        for span in expected:
            assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 1
            assert (start.value, end.value) == span
        assert api.iterator_next(iterator, ctypes.byref(start), ctypes.byref(end)) == 0
    finally:
        api.iterator_free(iterator)
        api.free(pattern)


def test_abi_tolerant_interpreter_stream_scales_on_valid_utf():
    from time import process_time

    api = _api()
    expression = rb"(*NO_JIT)\w+"
    match_invalid_utf = 0x04000000
    pattern = api.compile(expression, len(expression), match_invalid_utf, None, 0)
    assert pattern

    def scan(count):
        subject = b"a " * count
        iterator = api.iterator_create(pattern, subject, len(subject))
        assert iterator
        start = ctypes.c_size_t()
        end = ctypes.c_size_t()
        start_out = ctypes.byref(start)
        end_out = ctypes.byref(end)
        try:
            before = process_time()
            for _ in range(count):
                assert api.iterator_next(iterator, start_out, end_out) == 1
            assert api.iterator_next(iterator, start_out, end_out) == 0
            assert (start.value, end.value) == (2 * count - 2, 2 * count - 1)
            return process_time() - before
        finally:
            api.iterator_free(iterator)

    try:
        small = min(scan(8_000) for _ in range(2))
        large = min(scan(32_000) for _ in range(2))
        assert large < small * 10
    finally:
        api.free(pattern)
