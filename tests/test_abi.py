# SPDX-FileCopyrightText: 2025 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0

"""Exercise the stable native ABI consumed by Tokenicer."""

import ctypes

import pcre_ext_c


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


def test_abi_compiles_and_matches():
    api = _api()
    assert api.version == 2
    error = ctypes.create_string_buffer(256)
    pattern = api.compile(b"\\p{L}+", len(b"\\p{L}+"), 0, error, 256)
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


def test_abi_streams_every_match():
    api = _api()
    error = ctypes.create_string_buffer(256)
    pattern = api.compile(b"\\p{L}+", len(b"\\p{L}+"), 0, error, 256)
    assert pattern, error.value
    seen = []

    def visit(_context, start, end):
        seen.append((start, end))
        return 0

    callback = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t)(visit)
    try:
        subject = b"hello world"
        assert api.for_each_match(pattern, subject, len(subject), callback, None) == 0
        assert seen == [(0, 5), (6, 11)]
    finally:
        api.free(pattern)


def test_abi_reports_compile_errors():
    api = _api()
    error = ctypes.create_string_buffer(256)
    pattern = api.compile(b"(", 1, 0, error, 256)
    assert not pattern
    assert error.value
