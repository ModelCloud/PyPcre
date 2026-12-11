# SPDX-FileCopyrightText: 2025 ModelCloud.ai
# SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pcre
import pytest


_CANONICAL_FLAG_NAMES = sorted(
    name for name, flag in pcre.Flag.__members__.items() if flag.name == name
)

_ALIAS_FLAG_NAMES = sorted(
    name for name, flag in pcre.Flag.__members__.items() if flag.name != name
)


def test_zero_flag_fast_path_requires_an_integer():
    class ZeroLike:
        def __eq__(self, other):
            return other == 0

    for flags in (0.0, ZeroLike()):
        with pytest.raises(TypeError, match="flags must be"):
            pcre.compile("a", flags)
        with pytest.raises(TypeError, match="flags must be"):
            pcre.search("a", "a", flags)


def test_iterable_flags_are_parsed_without_an_equality_check():
    class Flags(list):
        def __eq__(self, other):
            raise AssertionError("flags iterable should be parsed directly")

    assert pcre.compile("y", Flags([pcre.I])).fullmatch("Y") is not None


@pytest.mark.parametrize("flag_name", _CANONICAL_FLAG_NAMES)
def test_compile_accepts_each_canonical_flag(
    flag_name: str, jit_backend_available: bool
) -> None:
    flag = pcre.Flag[flag_name]
    if flag is pcre.Flag.JIT and not jit_backend_available:
        with pytest.raises(pcre.PcreErrorJitBadoption):
            pcre.compile(b"a", flags=flag)
        return
    try:
        compiled = pcre.compile(b"a", flags=flag)
    except pcre.PcreError as exc:
        if getattr(exc, "macro", None) == "PCRE2_ERROR_BAD_OPTIONS":
            pytest.skip(f"flag {flag_name} unsupported by current PCRE build: {exc}")
        raise

    assert isinstance(compiled, pcre.Pattern)


@pytest.mark.parametrize("alias_name", _ALIAS_FLAG_NAMES)
def test_alias_flags_round_trip(alias_name: str) -> None:
    alias_flag = pcre.Flag[alias_name]
    canonical_flag = pcre.Flag[alias_flag.name]
    assert alias_flag is canonical_flag

    compiled = pcre.compile(b"a")
    try:
        compiled.search(b"a", options=alias_flag)
    except pcre.PcreError as exc:
        if getattr(exc, "macro", None) in {"PCRE2_ERROR_BADOPTION", "PCRE2_ERROR_BAD_OPTIONS"}:
            pytest.skip(f"match option {alias_name} unsupported by current PCRE build: {exc}")
        raise

