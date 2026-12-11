# SPDX-FileCopyrightText: 2025 ModelCloud.ai
# SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
# SPDX-License-Identifier: Apache-2.0
# Contact: qubitium@modelcloud.ai, x.com/qubitium

"""High level operations for the :mod:`pcre` package."""

from __future__ import annotations

import os
import re as _std_re
import warnings as _warnings
from collections.abc import Iterable, Iterator, Mapping
from copy import deepcopy
from functools import lru_cache
from itertools import islice
from threading import RLock, local
from types import MemberDescriptorType, MethodType
from typing import Any, List

import pcre_ext_c as _pcre2

from . import cache as _cache
from . import threads as _threads
from ._stdlib_re import RE_TEMPLATE, RE_TEMPLATE_FLAG, RE_UNICODE_FLAG, _parser
from .cache import (
    cache_input_allowed,
    cached_compile,
    get_cache_epoch,
    get_effective_cache_limit,
    register_cache_control,
)
from .cache import clear_cache as _clear_cache
from .flags import Flag, strip_py_only_flags

# Cache frequently used flag values as plain integers to avoid the overhead of
# IntFlag arithmetic in hot paths such as module-level search helpers.
COMPAT_UNICODE_ESCAPE: int = int(Flag.COMPAT_UNICODE_ESCAPE)
THREADS: int = int(Flag.THREADS)
NO_THREADS: int = int(Flag.NO_THREADS)
JIT: int = int(Flag.JIT)
NO_JIT: int = int(Flag.NO_JIT)
NO_UTF: int = int(Flag.NO_UTF)
NO_UCP: int = int(Flag.NO_UCP)
from .re_compat import (
    Match as _CompatMatch,
)
from .re_compat import (
    TemplatePatternStub,
    _cached_expand_template,
    coerce_group_value,
    coerce_subject_slice,
    compute_next_pos,
    is_bytes_like,
    join_parts,
    maybe_infer_group_count,
    normalise_count,
    normalise_replacement,
    prepare_binary_template,
    prepare_subject,
    render_template,
    resolve_endpos,
    validate_count_size,
)
from .threads import (
    _determine_worker_count,
    _in_thread_pool_worker,
    ensure_thread_pool,
    get_auto_threshold,
    get_thread_default,
    get_thread_pool_size,
    register_thread_control,
    submit_thread_pool_tasks,
    threading_supported,
    validate_worker_count,
)

_CPattern = _pcre2.Pattern
_C_PATTERN_TYPE = _CPattern
# Method descriptors avoid repeated bound-method lookup on the dominant
# default-argument paths.  The exact-type guards below keep legacy backends,
# subclasses, and monkeypatched test doubles on the general wrapper path.
_RAW_MATCH_FAST = getattr(_C_PATTERN_TYPE, "_match_fast", None)
_RAW_SEARCH_FAST = getattr(_C_PATTERN_TYPE, "_search_fast", None)
_RAW_FULLMATCH_FAST = getattr(_C_PATTERN_TYPE, "_fullmatch_fast", None)
_RAW_FINDITER_FAST = getattr(_C_PATTERN_TYPE, "_finditer_fast", None)
_RAW_FINDITER_SNAPSHOT = getattr(_C_PATTERN_TYPE, "_finditer_snapshot", None)
_RAW_BUFFER_SIZE = getattr(_pcre2, "_buffer_size", None)
_RAW_FINDALL_FAST = getattr(_C_PATTERN_TYPE, "_findall_fast", None)
_RAW_SPLIT_FAST = getattr(_C_PATTERN_TYPE, "_split_fast", None)
_RAW_SPLIT_LITERAL_CAPTURE_FAST = getattr(
    _C_PATTERN_TYPE, "_split_literal_capture_fast", None
)
_RAW_SPLIT_LITERAL_CAPTURES_FAST = getattr(
    _C_PATTERN_TYPE, "_split_literal_captures_fast", None
)
_RAW_SUBSTITUTE_FAST = getattr(_C_PATTERN_TYPE, "_substitute_fast", None)
_RAW_SUBSTITUTE_PYTHON_FAST = getattr(
    _C_PATTERN_TYPE, "_substitute_python_fast", None
)
_validate_literal_subject = getattr(_pcre2, "_validate_literal_subject", None)
if _validate_literal_subject is None:
    def _validate_literal_subject(subject: str | bytes) -> None:
        if isinstance(subject, str):
            str.encode(subject)

_ORIGINAL_CACHED_COMPILE = cached_compile
PcreError = _pcre2.PcreError
Match = getattr(_pcre2, "Match", _CompatMatch)
_ATTACH_MATCH = getattr(_pcre2, "_attach_match", None)
_RAW_MATCH_TYPE = getattr(_pcre2, "Match", None)

FlagInput = int | _std_re.RegexFlag | Iterable[int | _std_re.RegexFlag]
_DEFAULT_FLAGS = 0

_DEFAULT_JIT = True
_DEFAULT_COMPAT_REGEX = False
# Compile defaults are published as one immutable tuple.  A module-global
# reference load is the hot-path read; configure() serializes writers and
# publishes the tuple after updating the legacy globals.  The legacy globals
# remain as a compatibility seam for tests and existing internal users that
# monkeypatch them directly.
_DEFAULT_CONFIG: tuple[bool, bool] = (True, False)
_DEFAULT_CONFIG_LOCK = RLock()
_THREAD_CACHE_DEFAULT_LOCK = RLock()
_THREAD_CACHE_DEFAULT = get_thread_default()
_DEFAULT_COMPILE_LOCAL = local()
_LOCAL_CACHE_NAMES = ("cache", "flagged_cache")


def _reset_wrapper_locks_after_fork() -> None:
    global _DEFAULT_CONFIG_LOCK, _THREAD_CACHE_DEFAULT_LOCK
    _DEFAULT_CONFIG_LOCK = RLock()
    _THREAD_CACHE_DEFAULT_LOCK = RLock()


if hasattr(os, "register_at_fork") and not globals().get("_WRAPPER_FORK_REGISTERED", False):
    os.register_at_fork(after_in_child=_reset_wrapper_locks_after_fork)
    _WRAPPER_FORK_REGISTERED = True


_THREAD_MODE_DISABLED = "disabled"
_THREAD_MODE_ENABLED = "enabled"
_THREAD_MODE_AUTO = "auto"
_THREAD_DISABLED_MESSAGE = (
    "Pattern not enabled for threaded execution. Compile with Flag.THREADS or "
    "call configure_threads(enabled=True) before compiling the pattern."
)

_MODULE_MATCH = 0
_MODULE_SEARCH = 1
_MODULE_FULLMATCH = 2
_MODULE_FINDITER = 3
_MODULE_FINDALL = 4
_MODULE_METHOD_NAMES = ("match", "search", "fullmatch", "finditer", "findall")


def _synchronize_local_caches() -> None:
    epoch = get_cache_epoch()
    if getattr(_DEFAULT_COMPILE_LOCAL, "epoch", -1) == epoch:
        return
    for name in ("module_lru", "replacement_lru"):
        cached = getattr(_DEFAULT_COMPILE_LOCAL, name, None)
        if cached is not None:
            cached.cache_clear()
        setattr(_DEFAULT_COMPILE_LOCAL, name, None)
    _DEFAULT_COMPILE_LOCAL.module_hot = None
    _DEFAULT_COMPILE_LOCAL.replacement_hot_key = None
    _DEFAULT_COMPILE_LOCAL.replacement_hot_value = None
    for name in _LOCAL_CACHE_NAMES:
        setattr(_DEFAULT_COMPILE_LOCAL, name, {})
    _DEFAULT_COMPILE_LOCAL.effective_limit = get_effective_cache_limit()
    _DEFAULT_COMPILE_LOCAL.epoch = epoch


def _local_cache(name: str) -> dict[Any, Any]:
    _synchronize_local_caches()
    cache = getattr(_DEFAULT_COMPILE_LOCAL, name, None)
    if cache is None:
        cache = {}
        setattr(_DEFAULT_COMPILE_LOCAL, name, cache)
    return cache


def _trim_local_cache(cache: dict[Any, Any]) -> None:
    limit = get_effective_cache_limit()
    if limit == 0:
        cache.clear()
        return
    while len(cache) > limit:
        cache.pop(next(iter(cache)))


def _cache_configuration_changed() -> None:
    _synchronize_local_caches()
    for name in _LOCAL_CACHE_NAMES:
        _trim_local_cache(_local_cache(name))
    for name in ("module_lru", "replacement_lru"):
        cached = getattr(_DEFAULT_COMPILE_LOCAL, name, None)
        if cached is not None:
            cached.cache_clear()
        setattr(_DEFAULT_COMPILE_LOCAL, name, None)
    _DEFAULT_COMPILE_LOCAL.module_hot = None
    _DEFAULT_COMPILE_LOCAL.replacement_hot_key = None
    _DEFAULT_COMPILE_LOCAL.replacement_hot_value = None
    _DEFAULT_COMPILE_LOCAL.effective_limit = get_effective_cache_limit()


def _thread_configuration_changed() -> None:
    global _THREAD_CACHE_DEFAULT

    with _THREAD_CACHE_DEFAULT_LOCK:
        enabled = get_thread_default()
        if enabled == _THREAD_CACHE_DEFAULT:
            return
        _THREAD_CACHE_DEFAULT = enabled
    _cache_configuration_changed()


register_cache_control(_cache_configuration_changed)
register_thread_control(_thread_configuration_changed)


def _can_attach_match(raw: Any) -> bool:
    return (
        _ATTACH_MATCH is not None
        and _RAW_MATCH_TYPE is not None
        and isinstance(raw, _RAW_MATCH_TYPE)
    )


def _resolve_jit_setting(jit: bool | None) -> bool:
    if jit is None:
        return _default_config_snapshot()[0]
    return bool(jit)


def _default_config_snapshot() -> tuple[bool, bool]:
    """Read the atomically published compile-default snapshot."""

    return _DEFAULT_CONFIG


def _extract_jit_override(flags: int) -> bool | None:
    override: bool | None = None
    if flags & JIT:
        override = True
    if flags & NO_JIT:
        if override is True:
            raise ValueError("Flag.JIT and Flag.NO_JIT cannot be combined")
        override = False
    return override


try:  # pragma: no cover - defensive fallback if backend lacks configure
    _DEFAULT_JIT = bool(_pcre2.configure())
except AttributeError:  # pragma: no cover - legacy backend without configure helper
    _DEFAULT_JIT = True
_DEFAULT_CONFIG = (bool(_DEFAULT_JIT), bool(_DEFAULT_COMPAT_REGEX))

_STD_RE_FLAG_MAP: dict[_std_re.RegexFlag, int] = {
    _std_re.RegexFlag.IGNORECASE: _pcre2.PCRE2_CASELESS,
    _std_re.RegexFlag.MULTILINE: _pcre2.PCRE2_MULTILINE,
    _std_re.RegexFlag.DOTALL: _pcre2.PCRE2_DOTALL,
    _std_re.RegexFlag.VERBOSE: _pcre2.PCRE2_EXTENDED,
}

# Keep the hot coercion loop on plain integers.  ``RegexFlag.__and__`` creates
# a new IntFlag object for every probe, which dominates cached compile calls.
_STD_RE_FLAG_PAIRS: tuple[tuple[int, int], ...] = tuple(
    (int(flag), native_value) for flag, native_value in _STD_RE_FLAG_MAP.items()
)

_STD_RE_FLAG_MASK = 0
for _flag_value, _native_value in _STD_RE_FLAG_PAIRS:
    _STD_RE_FLAG_MASK |= _flag_value


def _apply_regex_compat(pattern: Any, enabled: bool, flags: int = 0) -> Any:
    if not enabled or not isinstance(pattern, str):
        return pattern
    options = flags & int(
        Flag.EXTENDED | Flag.EXTENDED_MORE | Flag.LITERAL | Flag.ALT_BSUX |
        Flag.ALLOW_EMPTY_CLASS | Flag.ALT_EXTENDED_CLASS | Flag.ALT_VERBNAMES |
        Flag.MATCH_INVALID_UTF
    )
    options |= _apply_default_unicode_flags(pattern, flags) & _pcre2.PCRE2_UTF
    return _pcre2.translate_unicode_escapes(pattern, options)


def _apply_default_unicode_flags(pattern: Any, flags: int) -> int:
    if not isinstance(pattern, str):
        return flags

    # Mirror stdlib `re` defaults: text patterns assume Unicode semantics unless
    # the caller disables or forbids either option.
    if flags & (NO_UTF | int(Flag.NEVER_UTF) | _pcre2.PCRE2_UTF) == 0:
        flags |= _pcre2.PCRE2_UTF

    if flags & (NO_UCP | int(Flag.NEVER_UCP | Flag.LITERAL) | _pcre2.PCRE2_UCP) == 0:
        flags |= _pcre2.PCRE2_UCP

    return flags


def _coerce_stdlib_regexflag(flag: _std_re.RegexFlag) -> int:
    flag_value = int(flag)
    unsupported_bits = flag_value & ~(
        _STD_RE_FLAG_MASK | RE_TEMPLATE_FLAG | RE_UNICODE_FLAG
    )
    if unsupported_bits:
        unsupported = _std_re.RegexFlag(unsupported_bits)
        raise ValueError(
            f"Unsupported stdlib re flag {unsupported!r}: no equivalent PCRE option"
        )

    resolved = 0
    for std_flag_value, native_value in _STD_RE_FLAG_PAIRS:
        if flag_value & std_flag_value:
            resolved |= native_value
    return resolved


def _coerce_single_flag(flag: Any) -> int:
    if isinstance(flag, _std_re.RegexFlag):
        return _coerce_stdlib_regexflag(flag)
    if isinstance(flag, int):
        return int(flag)
    raise TypeError("flags must be ints, stdlib re flag values, or iterables thereof")


def _normalise_flags(flags: FlagInput) -> int:
    if isinstance(flags, _std_re.RegexFlag):
        return _coerce_stdlib_regexflag(flags)
    if isinstance(flags, int):
        return int(flags)
    if isinstance(flags, (str, bytes, bytearray)):
        raise TypeError("flags must be an int, stdlib re flag, or an iterable of those")
    if isinstance(flags, Iterable):
        resolved = 0
        for flag in flags:
            resolved |= _coerce_single_flag(flag)
        return resolved
    raise TypeError("flags must be an int, stdlib re flag, or an iterable of those")


def _pcre2_replacement_from_parsed(parsed: Any, is_bytes: bool) -> Any:
    """Convert a parsed Python replacement template to a PCRE2 replacement string.

    Emit references as ``${n}`` or ``${name}``, supported by every PCRE2 runtime
    we support. Escape literal dollar signs and backslashes.
    """

    if (
        isinstance(parsed, tuple)
        and len(parsed) == 2
        and isinstance(parsed[0], list)
        and isinstance(parsed[1], list)
    ):
        group_slots, literals = parsed
        slot_to_group = {slot: group for slot, group in group_slots}
        if is_bytes:
            parts = []
            for i, lit in enumerate(literals):
                if i in slot_to_group:
                    parts.append(("${" + str(slot_to_group[i]) + "}").encode("utf-8"))
                if lit is not None:
                    parts.append(lit.replace(b"\\", b"\\\\").replace(b"$", b"$$"))
            return b"".join(parts)

        parts = []
        for i, lit in enumerate(literals):
            if i in slot_to_group:
                parts.append("${" + str(slot_to_group[i]) + "}")
            if lit is not None:
                parts.append(lit.replace("\\", "\\\\").replace("$", "$$"))
        return "".join(parts)

    if is_bytes:
        parts = []
        for item in parsed:
            if isinstance(item, int):
                parts.append(("${" + str(item) + "}").encode("utf-8"))
            else:
                parts.append(item.replace(b"\\", b"\\\\").replace(b"$", b"$$"))
        return b"".join(parts)

    parts = []
    for item in parsed:
        if isinstance(item, int):
            parts.append("${" + str(item) + "}")
        else:
            parts.append(item.replace("\\", "\\\\").replace("$", "$$"))
    return "".join(parts)


class _OffsetMatch:
    """Present a match found inside ``subject[offset:]`` with absolute offsets."""

    __slots__ = ("_match", "_offset")

    def __init__(self, match: Match, offset: int) -> None:
        self._match = match
        self._offset = offset

    def __getitem__(self, item: Any) -> Any:
        return self._match[item]

    def __repr__(self) -> str:  # pragma: no cover - delegated repr
        return repr(self._match)

    def group(self, *indices: Any) -> Any:
        return self._match.group(*indices)

    def groups(self, default: Any = None) -> tuple[Any, ...]:
        return self._match.groups(default)

    def groupdict(self, default: Any = None) -> dict[str, Any]:
        return self._match.groupdict(default)

    def expand(self, template: Any) -> Any:
        return self._match.expand(template)

    def start(self, group: Any = 0) -> int:
        value = self._match.start(group)
        if value == -1:
            return -1
        return value + self._offset

    def end(self, group: Any = 0) -> int:
        value = self._match.end(group)
        if value == -1:
            return -1
        return value + self._offset

    def span(self, group: Any = 0) -> tuple[int, int]:
        start = self._match.start(group)
        if start == -1:
            return (-1, -1)
        return (start + self._offset, self._match.end(group) + self._offset)

    @property
    def re(self) -> Any:
        return self._match.re

    @property
    def string(self) -> Any:
        return self._match.string

    @property
    def pos(self) -> int:
        return self._match.pos

    @property
    def endpos(self) -> int:
        return self._match.endpos

    @property
    def lastindex(self) -> int | None:
        return self._match.lastindex

    @property
    def lastgroup(self) -> str | None:
        return self._match.lastgroup

    @property
    def regs(self) -> tuple[tuple[int, int], ...]:
        return tuple(
            (-1, -1) if span[0] == -1 else (span[0] + self._offset, span[1] + self._offset)
            for span in self._match.regs
        )


class Pattern:
    """High-level wrapper around the C-backed :class:`pcre_ext_c.Pattern`."""

    __slots__ = (
        "_groups_hint",
        "_is_c_pattern",
        "_supports_global_substitute",
        "_literal_findall",
        "_literal_findall_multi",
        "_literal_replace",
        "_literal_split",
        "_pattern",
        "_thread_mode",
        "_thread_mode_lock",
    )

    def __init__(self, pattern: _CPattern) -> None:
        self._pattern = pattern
        self._is_c_pattern = isinstance(pattern, _CPattern)
        self._supports_global_substitute = getattr(pattern, "_supports_global_substitute", True)
        self._thread_mode = _THREAD_MODE_DISABLED
        self._thread_mode_lock = RLock()
        try:
            self._groups_hint = pattern.capture_count
        except AttributeError:  # pragma: no cover - older extension fallback
            self._groups_hint = maybe_infer_group_count(pattern.pattern)

        literal_split: str | bytes | None = None
        literal_findall: str | bytes | None = None
        literal_findall_multi: tuple[str | bytes, tuple[str | bytes, ...]] | None = None
        if self._is_c_pattern:
            source = pattern.pattern
            if type(source) in (str, bytes) and source:
                metacharacters = (
                    ".^$*+?{}[]\\|()" if type(source) is str else b".^$*+?{}[]\\|()"
                )
                expected_flags = (
                    _pcre2.PCRE2_UTF
                    | _pcre2.PCRE2_UCP
                    | getattr(_pcre2, "PCRE2_NEVER_BACKSLASH_C", 0x00100000)
                    if type(source) is str
                    else 0
                )
                if pattern.flags == expected_flags:
                    if not any(char in metacharacters for char in source):
                        literal_split = source
                    if 3 <= len(source) <= 80:
                        opening = "(" if type(source) is str else b"("
                        closing = ")" if type(source) is str else b")"
                        literal_groups: list[str | bytes] = []
                        cursor = 0
                        literal_units = 0
                        while cursor < len(source) and len(literal_groups) < 8:
                            if source[cursor : cursor + 1] != opening:
                                break
                            closing_index = source.find(closing, cursor + 1)
                            inner = source[cursor + 1 : closing_index]
                            if not inner or any(
                                char in metacharacters for char in inner
                            ):
                                break
                            literal_units += len(inner)
                            if literal_units > 64:
                                break
                            literal_groups.append(inner)
                            cursor = closing_index + 1
                        if cursor == len(source) and len(literal_groups) == 1:
                            literal_findall = literal_groups[0]
                        elif cursor == len(source) and len(literal_groups) >= 2:
                            empty = "" if type(source) is str else b""
                            groups = tuple(literal_groups)
                            literal_findall_multi = (empty.join(groups), groups)
        self._literal_split = literal_split
        self._literal_findall = literal_findall
        self._literal_findall_multi = literal_findall_multi
        self._literal_replace = (
            literal_split if literal_split is not None else literal_findall
        )

    def __repr__(self) -> str:  # pragma: no cover - delegated to C repr
        return repr(self._pattern)

    def __copy__(self) -> Pattern:
        return self._copy_pattern()

    def __deepcopy__(self, memo: dict[int, Any]) -> Pattern:
        return self._copy_pattern(memo)

    def _copy_pattern(self, memo: dict[int, Any] | None = None) -> Pattern:
        # Include subclass state while sharing the immutable native program.
        duplicate = object.__new__(type(self))
        duplicate._thread_mode_lock = RLock()
        if memo is not None:
            memo[id(self)] = duplicate
            memo[id(self._thread_mode_lock)] = duplicate._thread_mode_lock
            if self._is_c_pattern:
                memo[id(self._pattern)] = self._pattern

        attributes = getattr(self, "__dict__", None)
        if attributes is not None:
            duplicate.__dict__.update(
                deepcopy(attributes, memo) if memo is not None else attributes
            )
        for base in type(self).__mro__:
            for slot in vars(base).values():
                if not isinstance(slot, MemberDescriptorType) or slot is Pattern._thread_mode_lock:
                    continue
                try:
                    value = slot.__get__(self)
                except AttributeError:
                    continue
                slot.__set__(duplicate, deepcopy(value, memo) if memo is not None else value)
        return duplicate

    @property
    def pattern(self) -> Any:
        return self._pattern.pattern

    @property
    def groupindex(self) -> Mapping[str, int]:
        return self._pattern.groupindex

    @property
    def _has_duplicate_names(self) -> bool:
        return getattr(self._pattern, "_has_duplicate_names", False)

    @property
    def flags(self) -> int:
        return self._pattern.flags

    @property
    def jit(self) -> bool:
        return bool(self._pattern.jit)

    @property
    def groups(self) -> int:
        return self._pattern.capture_count

    @property
    def thread_mode(self) -> str:
        # ``_thread_mode`` is always one of the immutable module constants.
        # Free-threaded CPython publishes this single object reference without
        # torn reads; writers still serialize transitions for last-writer
        # semantics without putting a lock on every match/search call.
        return self._thread_mode

    @property
    def use_threads(self) -> bool:
        return self._thread_mode == _THREAD_MODE_ENABLED

    def enable_threads(self) -> None:
        """Enable threaded mapping for this pattern."""

        with self._thread_mode_lock:
            self._thread_mode = _THREAD_MODE_ENABLED

    def disable_threads(self) -> None:
        """Disable parallel_map for this pattern. Ordinary lookups remain available."""

        with self._thread_mode_lock:
            self._thread_mode = _THREAD_MODE_DISABLED

    def enable_auto_threads(self) -> None:
        """Select the automatic size threshold for this pattern's maps."""

        with self._thread_mode_lock:
            self._thread_mode = _THREAD_MODE_AUTO

    def _update_group_hint(self, match: Match) -> None:
        if self._groups_hint is not None:
            return
        groups_count = len(match.groups())
        if groups_count > 0:
            self._groups_hint = groups_count

    def _wrap_match(
        self,
        raw: Any,
        subject: Any,
        pos: int,
        end_boundary: int,
    ) -> Match | None:
        if raw is None:
            return None
        if _can_attach_match(raw):
            return _ATTACH_MATCH(raw, self)
        wrapped = _CompatMatch(self, raw, subject, pos, end_boundary)
        self._update_group_hint(wrapped)
        return wrapped

    def match(
        self,
        subject: Any,
        pos: int = 0,
        endpos: int | None = None,
        *,
        options: int = 0,
    ) -> Match | None:
        if type(subject) is memoryview and (
            not self._is_c_pattern or not subject.c_contiguous
        ):
            subject = subject.tobytes()
        if self._is_c_pattern:
            if (
                _RAW_MATCH_FAST is not None
                and type(self) is Pattern
                and type(self._pattern) is _C_PATTERN_TYPE
                and type(pos) is int
                and pos == 0
                and endpos is None
                and type(options) is int
                and options == 0
            ):
                return _RAW_MATCH_FAST(self._pattern, subject, self)
            compiled_end = resolve_endpos(subject, endpos) if endpos is not None else -1
            return self._pattern.match(subject, pos, compiled_end, options, self)
        if endpos is None:
            resolved_end = len(subject)
            raw = self._pattern.match(subject, pos=pos, options=options)
        else:
            resolved_end = resolve_endpos(subject, endpos)
            raw = self._pattern.match(
                subject, pos=pos, endpos=resolved_end, options=options
            )
        if raw is None:
            return None
        return self._wrap_match(raw, subject, pos, resolved_end)

    prefixmatch = match

    def search(
        self,
        subject: Any,
        pos: int = 0,
        endpos: int | None = None,
        *,
        options: int = 0,
    ) -> Match | None:
        if type(subject) is memoryview and (
            not self._is_c_pattern or not subject.c_contiguous
        ):
            subject = subject.tobytes()
        if self._is_c_pattern:
            if (
                _RAW_SEARCH_FAST is not None
                and type(self) is Pattern
                and type(self._pattern) is _C_PATTERN_TYPE
                and type(pos) is int
                and pos == 0
                and endpos is None
                and type(options) is int
                and options == 0
            ):
                return _RAW_SEARCH_FAST(self._pattern, subject, self)
            compiled_end = resolve_endpos(subject, endpos) if endpos is not None else -1
            return self._pattern.search(subject, pos, compiled_end, options, self)
        if endpos is None:
            resolved_end = len(subject)
            try:
                raw = self._pattern.search(subject, pos=pos, options=options)
            except TypeError:
                return self._search_via_slice(subject, pos, resolved_end)
        else:
            resolved_end = resolve_endpos(subject, endpos)
            try:
                raw = self._pattern.search(
                    subject, pos=pos, endpos=resolved_end, options=options
                )
            except TypeError:
                return self._search_via_slice(subject, pos, resolved_end)
        if raw is None:
            return None
        return self._wrap_match(raw, subject, pos, resolved_end)

    def _search_via_slice(self, subject: Any, pos: int, end_boundary: int) -> Match | None:
        """Search a minimal backend that lacks re-style ``pos`` support.

        The subject is sliced to ``subject[pos:end]`` and every offset of the
        resulting match is shifted back by ``pos`` so spans stay absolute in
        the original subject.
        """

        raw = self._pattern.search(subject[pos:end_boundary])
        if raw is None:
            return None
        wrapped = self._wrap_match(raw, subject, pos, end_boundary)
        return _OffsetMatch(wrapped, pos)

    def fullmatch(
        self,
        subject: Any,
        pos: int = 0,
        endpos: int | None = None,
        *,
        options: int = 0,
    ) -> Match | None:
        if type(subject) is memoryview and (
            not self._is_c_pattern or not subject.c_contiguous
        ):
            subject = subject.tobytes()
        if self._is_c_pattern:
            if (
                _RAW_FULLMATCH_FAST is not None
                and type(self) is Pattern
                and type(self._pattern) is _C_PATTERN_TYPE
                and type(pos) is int
                and pos == 0
                and endpos is None
                and type(options) is int
                and options == 0
            ):
                return _RAW_FULLMATCH_FAST(self._pattern, subject, self)
            compiled_end = resolve_endpos(subject, endpos) if endpos is not None else -1
            return self._pattern.fullmatch(subject, pos, compiled_end, options, self)
        if endpos is None:
            resolved_end = len(subject)
            raw = self._pattern.fullmatch(subject, pos=pos, options=options)
        else:
            resolved_end = resolve_endpos(subject, endpos)
            raw = self._pattern.fullmatch(
                subject, pos=pos, endpos=resolved_end, options=options
            )
        if raw is None:
            return None
        return self._wrap_match(raw, subject, pos, resolved_end)

    def finditer(
        self,
        subject: Any,
        pos: int = 0,
        endpos: int | None = None,
        *,
        options: int = 0,
    ) -> Iterator[Match]:
        if type(subject) is memoryview and (
            not self._is_c_pattern or not subject.c_contiguous
        ):
            subject = subject.tobytes()
        if (
            _RAW_FINDITER_FAST is not None
            and self._is_c_pattern
            and type(self) is Pattern
            and type(self._pattern) is _C_PATTERN_TYPE
            and type(pos) is int
            and pos == 0
            and endpos is None
            and type(options) is int
            and options == 0
        ):
            return _RAW_FINDITER_FAST(self._pattern, subject, 0, -1, 0, self)
        return self._finditer_general(subject, pos, endpos, options)

    def _finditer_general(
        self,
        subject: Any,
        pos: int,
        endpos: int | None,
        options: int,
    ) -> Iterator[Match]:
        backend_iter = getattr(self._pattern, "finditer", None)
        if self._is_c_pattern and backend_iter is not None:
            # The C iterator resolves subject length in bytes for buffer
            # exporters and stamps each Match with this public Pattern.
            compiled_end = resolve_endpos(subject, endpos) if endpos is not None else -1
            fast_finditer = getattr(self._pattern, "_finditer_fast", None)
            if fast_finditer is not None:
                return fast_finditer(subject, pos, compiled_end, options, self)
            return backend_iter(subject, pos, compiled_end, options, self)

        resolved_end = resolve_endpos(subject, endpos)
        if backend_iter is not None:
            compiled_end = resolved_end if endpos is not None else -1
            raw_iter = None
            try:
                raw_iter = backend_iter(
                    subject, pos=pos, endpos=compiled_end, options=options, owner=self
                )
            except TypeError:
                # Older extensions and test doubles may not accept `owner`.
                try:
                    raw_iter = backend_iter(
                        subject, pos=pos, endpos=compiled_end, options=options
                    )
                except TypeError:
                    raw_iter = None
            if raw_iter is not None:
                # Peek to detect whether the backend already stamped the public
                # owner on its Match objects.  If it did, we can yield from the
                # raw iterator; otherwise wrap the raw results as before.
                try:
                    peek = next(raw_iter)
                except StopIteration:
                    return iter([])
                if _can_attach_match(peek) and peek.re is self:

                    def _owned_iter():
                        yield peek
                        yield from raw_iter

                    return _owned_iter()

                def _wrapped_iter():
                    yield self._wrap_match(peek, subject, pos, resolved_end)
                    for raw in raw_iter:
                        yield self._wrap_match(raw, subject, pos, resolved_end)

                return _wrapped_iter()

        search_end = resolved_end if endpos is not None else -1
        current = pos
        origin_pos = pos
        subject_length = len(subject)

        def _generator():
            nonlocal current
            while True:
                raw = self._pattern.search(
                    subject, pos=current, endpos=search_end, options=options
                )
                if raw is None:
                    break

                match_obj = self._wrap_match(raw, subject, origin_pos, resolved_end)
                yield match_obj

                start, end = match_obj.span()
                next_pos = compute_next_pos(current, (start, end), endpos)
                if next_pos <= current:
                    next_pos = current + 1
                current = next_pos
                if current > subject_length:
                    break
                if endpos is not None and current >= resolved_end:
                    break

        return _generator()

    def findall(
        self,
        subject: Any,
        pos: int = 0,
        endpos: int | None = None,
        *,
        options: int = 0,
    ) -> List[Any]:
        is_c_pattern = getattr(self, "_is_c_pattern", False)
        if type(subject) is memoryview and (
            not is_c_pattern or not subject.c_contiguous
        ):
            subject = subject.tobytes()
        if (
            is_c_pattern
            and type(self) is Pattern
            and type(pos) is int
            and pos == 0
            and endpos is None
            and type(options) is int
            and options == 0
        ):
            literal = self._literal_findall
            multi = self._literal_findall_multi
            if multi is not None:
                needle, values = multi
            else:
                needle = literal if literal is not None else self._literal_split
                values = needle
            if type(needle) is bytes and type(subject) in (bytearray, memoryview):
                subject = prepare_subject(subject)
            if needle is not None and type(subject) is type(needle):
                if type(subject) is str:
                    _validate_literal_subject(subject)
                if literal is None and multi is None and subject.find(needle[:1]) < 0:
                    return []
                return [values] * subject.count(needle)
        backend_findall = getattr(self._pattern, "findall", None)
        if backend_findall is not None:
            compiled_end = -1 if endpos is None else resolve_endpos(subject, endpos)
            if (
                is_c_pattern
                and type(pos) is int
                and pos == 0
                and endpos is None
                and type(options) is int
                and options == 0
            ):
                if (
                    type(self._pattern) is _C_PATTERN_TYPE
                    and _RAW_FINDALL_FAST is not None
                ):
                    return _RAW_FINDALL_FAST(self._pattern, subject)
                fast = getattr(self._pattern, "_findall_fast", None)
                if fast is not None:
                    return fast(subject)
            try:
                return backend_findall(
                    subject, pos=pos, endpos=compiled_end, options=options
                )
            except TypeError:
                pass

        backend_iter = getattr(self._pattern, "finditer", None)
        if backend_iter is not None:
            compiled_end = -1 if endpos is None else resolve_endpos(subject, endpos)
            try:
                raw_iter = backend_iter(
                    subject, pos=pos, endpos=compiled_end, options=options
                )
            except TypeError:
                raw_iter = None
            if raw_iter is not None:
                results: List[Any] = []
                for raw in raw_iter:
                    groups = raw.groups()
                    if groups:
                        results.append(groups[0] if len(groups) == 1 else groups)
                    else:
                        results.append(raw.group(0))
                return results

        results: List[Any] = []
        for match_obj in self.finditer(
            subject, pos=pos, endpos=endpos, options=options
        ):
            groups = match_obj.groups()
            if groups:
                results.append(groups[0] if len(groups) == 1 else groups)
            else:
                results.append(match_obj.group(0))
        return results

    def split(self, subject: Any, maxsplit: Any = 0) -> List[Any]:
        if (
            self._is_c_pattern
            and type(self) is Pattern
            and type(maxsplit) is int
        ):
            literal = self._literal_split
            if type(subject) in (bytearray, memoryview) and (
                type(literal) is bytes
                or type(self._literal_findall) is bytes
                or (
                    self._literal_findall_multi is not None
                    and type(self._literal_findall_multi[0]) is bytes
                )
            ):
                subject = prepare_subject(subject)

            if literal is not None and type(subject) is type(literal):
                if type(subject) is str:
                    _validate_literal_subject(subject)
                if maxsplit < 0:
                    validate_count_size(maxsplit)
                    return [subject]
                # Zero means unlimited splits in Pattern.split.
                return subject.split(literal, -1 if maxsplit == 0 else maxsplit)

            literal_capture = self._literal_findall
            if (
                literal_capture is not None
                and type(subject) is type(literal_capture)
                and type(self._pattern) is _C_PATTERN_TYPE
                and _RAW_SPLIT_LITERAL_CAPTURE_FAST is not None
            ):
                return _RAW_SPLIT_LITERAL_CAPTURE_FAST(
                    self._pattern, subject, literal_capture, maxsplit
                )

            literal_multi = self._literal_findall_multi
            if (
                literal_multi is not None
                and type(subject) is type(literal_multi[0])
                and type(self._pattern) is _C_PATTERN_TYPE
                and _RAW_SPLIT_LITERAL_CAPTURES_FAST is not None
            ):
                needle, groups = literal_multi
                return _RAW_SPLIT_LITERAL_CAPTURES_FAST(
                    self._pattern, subject, needle, groups, maxsplit
                )

            if type(subject) in (str, bytes) and maxsplit == 0:
                if (
                    type(self._pattern) is _C_PATTERN_TYPE
                    and _RAW_SPLIT_FAST is not None
                ):
                    return _RAW_SPLIT_FAST(self._pattern, subject, 0)
                fast_split = getattr(self._pattern, "_split_fast", None)
                if fast_split is not None:
                    return fast_split(subject, 0)

        subject = prepare_subject(subject)
        limit = normalise_count(maxsplit)
        if limit == 0:
            if type(self._pattern) is _C_PATTERN_TYPE:
                return self._pattern.split(subject, -1)
            if not isinstance(subject, (str, bytes)):
                raise TypeError("subject must be str or a bytes-like object")
            subject_is_bytes = isinstance(subject, bytes)
            if subject_is_bytes != isinstance(self.pattern, bytes):
                raise TypeError("pattern and subject must both be text or both be bytes-like")
            return [
                coerce_subject_slice(
                    subject, 0, None, is_bytes=subject_is_bytes
                )
            ]

        # Minimal backends have no native progression rules to apply.
        # Native splitting honors the configured newline convention.
        if (
            not self._is_c_pattern
            and limit is None
            and type(subject) in (str, bytes)
            and self.pattern in ("", b"")
        ):
            if type(subject) is bytes:
                return (
                    [b""]
                    + [bytes(subject[i : i + 1]) for i in range(len(subject))]
                    + [b""]
                )
            return [""] + list(subject) + [""]

        backend_split = getattr(self._pattern, "split", None)
        if backend_split is not None:
            try:
                fast_split = getattr(self._pattern, "_split_fast", None)
                if fast_split is not None:
                    return fast_split(subject, 0 if limit is None else limit)
                return backend_split(subject, 0 if limit is None else limit)
            except TypeError:
                pass

        subject_is_bytes = is_bytes_like(subject)
        parts: List[Any] = []
        last_end = 0

        for match_obj in islice(self.finditer(subject), limit):
            start, end = match_obj.span()
            parts.append(
                coerce_subject_slice(
                    subject, last_end, start, is_bytes=subject_is_bytes
                )
            )

            for value in match_obj.groups():
                parts.append(
                    coerce_group_value(value, is_bytes=subject_is_bytes, empty=None)
                )

            last_end = end

        parts.append(
            coerce_subject_slice(
                subject, last_end, None, is_bytes=subject_is_bytes
            )
        )
        return parts

    def sub(self, repl: Any, subject: Any, count: Any = 0) -> Any:
        literal_replace = self._literal_replace
        if (
            type(self) is Pattern
            and literal_replace is not None
            and type(repl) is type(literal_replace)
            and (
                type(subject) is type(repl)
                or (type(repl) is bytes and type(subject) in (bytearray, memoryview))
            )
            and type(count) is int
            and ("\\" not in repl if type(repl) is str else b"\\" not in repl)
            and ("$" not in repl if type(repl) is str else b"$" not in repl)
        ):
            if type(subject) is str:
                _validate_literal_subject(subject)
            elif type(subject) is not bytes:
                validate_count_size(count)
                subject = prepare_subject(subject)
            if count < 0:
                validate_count_size(count)
                return subject
            return subject.replace(
                literal_replace,
                repl,
                -1 if count == 0 else count,
            )
        if (
            _RAW_SUBSTITUTE_FAST is not None
            and self._is_c_pattern
            and type(self) is Pattern
            and type(self._pattern) is _C_PATTERN_TYPE
            and self._literal_split is None
            and type(subject) in (str, bytes)
            and type(repl) is type(subject)
            and type(count) is int
            and 0 <= count <= 8
            and (self._supports_global_substitute or count == 1)
        ):
            replacement_is_text = type(repl) is str
            has_escape = (
                "\\" in repl if replacement_is_text else b"\\" in repl
            )
            has_dollar = "$" in repl if replacement_is_text else b"$" in repl
            if not has_escape and not has_dollar:
                direct = (
                    _RAW_SUBSTITUTE_FAST(self._pattern, subject, repl)
                    if count == 0
                    else _RAW_SUBSTITUTE_FAST(self._pattern, subject, repl, count)
                )
                if direct is not NotImplemented:
                    return direct[0]
            if (
                has_escape
                and not has_dollar
                and _RAW_SUBSTITUTE_PYTHON_FAST is not None
            ):
                direct = (
                    _RAW_SUBSTITUTE_PYTHON_FAST(self._pattern, subject, repl)
                    if count == 0
                    else _RAW_SUBSTITUTE_PYTHON_FAST(
                        self._pattern, subject, repl, count
                    )
                )
                if direct is not NotImplemented:
                    return direct[0]
        result, _ = self.subn(repl, subject, count)
        return result

    def subn(self, repl: Any, subject: Any, count: Any = 0) -> tuple[Any, int]:
        # Plain literal patterns with literal replacements can use the built-in
        # immutable replace/count primitives after snapshotting built-in buffers.
        # Preserve Python's count mapping (zero means unlimited replacement
        # while negative counts perform none).
        if (
            self._is_c_pattern
            and type(self) is Pattern
            and self._literal_replace is not None
            and type(repl) is type(self._literal_replace)
            and (
                type(subject) is type(repl)
                or (type(repl) is bytes and type(subject) in (bytearray, memoryview))
            )
            and type(count) is int
            and ("\\" not in repl if type(repl) is str else b"\\" not in repl)
            and ("$" not in repl if type(repl) is str else b"$" not in repl)
        ):
            if type(subject) is str:
                _validate_literal_subject(subject)
            literal_replace = self._literal_replace
            validate_count_size(count)
            if type(subject) not in (str, bytes):
                subject = prepare_subject(subject)
            if count < 0:
                return subject, 0
            width = len(literal_replace)
            if count == 0 or count >= len(subject) // width:
                matched = subject.count(literal_replace)
            else:
                matched = 0
                offset = 0
                while matched < count:
                    found = subject.find(literal_replace, offset)
                    if found < 0:
                        break
                    matched += 1
                    offset = found + width
            if matched == 0:
                return subject, 0
            return (
                subject.replace(literal_replace, repl, -1 if count <= 0 else count),
                matched,
            )

        # Exact immutable literal replacements can bypass normalization and
        # template setup.  Keep escaped templates, callables, subclasses,
        # buffers, and bounded counts on the compatibility path.
        if (
            self._is_c_pattern
            and type(self) is Pattern
            and type(subject) in (str, bytes)
            and type(repl) is type(subject)
            and type(count) is int
            and 0 <= count <= 8
            and (self._supports_global_substitute or count == 1)
            and ("\\" not in repl if type(repl) is str else b"\\" not in repl)
            and ("$" not in repl if type(repl) is str else b"$" not in repl)
        ):
            fast_substitute = getattr(self._pattern, "_substitute_fast", None)
            if fast_substitute is not None:
                direct_result = (
                    fast_substitute(subject, repl)
                    if count == 0
                    else fast_substitute(subject, repl, count)
                )
                if direct_result is not NotImplemented:
                    return direct_result

        # One exact, valid Python capture reference can be translated to
        # PCRE2's equivalent replacement syntax with call-local state only.
        # Keep every ambiguous or extended form on the compatibility parser.
        if (
            self._is_c_pattern
            and type(self) is Pattern
            and type(subject) in (str, bytes)
            and type(repl) is type(subject)
            and type(count) is int
            and 0 <= count <= 8
            and (self._supports_global_substitute or count == 1)
        ):
            fast_substitute = getattr(self._pattern, "_substitute_python_fast", None)
            if fast_substitute is not None:
                direct_result = (
                    fast_substitute(subject, repl)
                    if count == 0
                    else fast_substitute(subject, repl, count)
                )
                if direct_result is not NotImplemented:
                    return direct_result

        limit = normalise_count(count)
        original_subject = subject
        subject = prepare_subject(subject)
        subject_is_bytes = is_bytes_like(subject)
        empty = b"" if subject_is_bytes else ""

        callable_repl = callable(repl)
        template = None
        parsed_template: List[Any] | None = None
        has_extended_syntax = False

        if not callable_repl:
            if subject_is_bytes:
                try:
                    template = prepare_binary_template(repl)
                except TypeError as exc:
                    raise TypeError(
                        "replacement must be bytes-like when substituting on bytes"
                    ) from exc
            else:
                if not isinstance(repl, str):
                    raise TypeError("replacement must be str when substituting on text")
                template = repl

            has_extended_syntax = (
                b"\\" in template or b"$" in template
                if subject_is_bytes
                else str.__contains__(template, "\\") or str.__contains__(template, "$")
            )

            if limit is None and self._supports_global_substitute:
                backend_substitute = getattr(self._pattern, "substitute", None)
                if backend_substitute is not None:
                    # PCRE2's extended replacement syntax only treats ``\\``
                    # and ``$`` specially.  A replacement without either is
                    # already a literal Python template, so skip the costly
                    # ``sre_parse.parse_template`` round-trip.  This path is
                    # immutable and per-call, so it remains safe when the same
                    # Pattern is used concurrently by GIL-free threads.
                    if not has_extended_syntax:
                        try:
                            fast_substitute = getattr(
                                self._pattern, "_substitute_fast", None
                            )
                            backend_result = (
                                fast_substitute(subject, template)
                                if fast_substitute is not None
                                else backend_substitute(
                                    subject, replacement=template, count=0
                                )
                            )
                        except TypeError:
                            backend_result = NotImplemented
                        if backend_result is not NotImplemented:
                            return backend_result
                    try:
                        if type(self) is Pattern and type(template) in (str, bytes):
                            parsed_template, pcre2_repl = _cached_replacement_parts(
                                self, template, subject_is_bytes
                            )
                        else:
                            parsed_template = _parser.parse_template(
                                template,
                                TemplatePatternStub(
                                    self.groups,
                                    self.groupindex,
                                    preserve_names=self._has_duplicate_names,
                                ),
                            )
                            pcre2_repl = _pcre2_replacement_from_parsed(
                                parsed_template, subject_is_bytes
                            )
                    except (ValueError, _std_re.error, IndexError) as exc:
                        raise PcreError(str(exc)) from exc
                    try:
                        fast_substitute = getattr(
                            self._pattern, "_substitute_fast", None
                        )
                        backend_result = (
                            fast_substitute(subject, pcre2_repl)
                            if fast_substitute is not None
                            else backend_substitute(
                                subject, replacement=pcre2_repl, count=0
                            )
                        )
                    except Exception:
                        backend_result = NotImplemented
                    if (
                        backend_result is not NotImplemented
                        and backend_result is not None
                    ):
                        return backend_result
                    parsed_template = None

            if not has_extended_syntax:
                # A flat one-item parsed template is equivalent to a literal
                # replacement and avoids reparsing for bounded substitutions.
                parsed_template = [template]
            elif self._groups_hint is not None:
                try:
                    if type(self) is Pattern and type(template) in (str, bytes):
                        parsed_template, _ = _cached_replacement_parts(
                            self, template, subject_is_bytes
                        )
                    else:
                        parsed_template = _parser.parse_template(
                            template,
                            TemplatePatternStub(
                                self._groups_hint,
                                self.groupindex,
                                preserve_names=self._has_duplicate_names,
                            ),
                        )
                except (ValueError, _std_re.error, IndexError) as exc:
                    raise PcreError(str(exc)) from exc

        parts: List[Any] = []
        substitutions = 0
        last_end = 0

        finditer = self.finditer
        use_snapshot = (
            callable_repl
            and original_subject is not subject
            and _RAW_FINDITER_SNAPSHOT is not None
            and type(self._pattern) is _C_PATTERN_TYPE
            and type(finditer) is MethodType
            and finditer.__self__ is self
            and finditer.__func__ is _CANONICAL_FINDITER
        )
        # The loop owns the iterator so a saved callback traceback cannot
        # keep its native scratch allocation checked out after failure.
        for match_obj in islice(
            _RAW_FINDITER_SNAPSHOT(self._pattern, subject, original_subject, self)
            if use_snapshot
            else finditer(subject),
            limit,
        ):
            start, end = match_obj.span()
            parts.append(
                coerce_subject_slice(
                    subject, last_end, start, is_bytes=subject_is_bytes
                )
            )

            if not callable_repl:
                if parsed_template is None:
                    try:
                        parsed_template = _parser.parse_template(
                            template,
                            TemplatePatternStub(
                                len(match_obj.groups()),
                                self.groupindex,
                                preserve_names=self._has_duplicate_names,
                            ),
                        )
                    except (ValueError, _std_re.error, IndexError) as exc:
                        raise PcreError(str(exc)) from exc
                    self._update_group_hint(match_obj)

                replacement = render_template(
                    parsed_template,
                    match_obj,
                    is_bytes=subject_is_bytes,
                    empty=empty,
                )
            else:
                replacement = normalise_replacement(
                    repl(match_obj), is_bytes=subject_is_bytes
                )

            parts.append(replacement)

            substitutions += 1
            last_end = end

        parts.append(
            coerce_subject_slice(
                subject, last_end, None, is_bytes=subject_is_bytes
            )
        )
        result = join_parts(parts, is_bytes=subject_is_bytes)
        return result, substitutions

    def parallel_map(
        self,
        subjects: Iterable[Any],
        *,
        method: str = "search",
        pos: int = 0,
        endpos: int | None = None,
        options: int = 0,
        max_workers: int | None = None,
    ) -> List[Any]:
        """Apply a lookup to subjects in order using this pattern's threading mode."""

        if self.thread_mode == _THREAD_MODE_DISABLED:
            raise RuntimeError(_THREAD_DISABLED_MESSAGE)
        return parallel_map(
            self,
            subjects,
            method=method,
            pos=pos,
            endpos=endpos,
            options=options,
            max_workers=max_workers,
        )


# Keep stable references so optional C dispatch does not bypass runtime
# instrumentation or tests that replace a public wrapper method.
_CANONICAL_FINDITER = Pattern.finditer


_PATTERN_METHODS_FOR_FAST = {
    name: getattr(Pattern, name) for name in ("match", "search", "fullmatch", "findall")
}


def _replacement_parts_uncached(
    pattern: Pattern, template: str | bytes, is_bytes: bool
) -> tuple[Any, Any]:
    parsed = _parser.parse_template(
        template,
        TemplatePatternStub(
            pattern.groups,
            pattern.groupindex,
            preserve_names=pattern._has_duplicate_names,
        ),
    )
    return parsed, _pcre2_replacement_from_parsed(parsed, is_bytes)


def _cached_replacement_parts(
    pattern: Pattern, template: str | bytes, is_bytes: bool
) -> tuple[Any, Any]:
    """Cache immutable replacement parsing/conversion in the active thread."""

    _synchronize_local_caches()
    key = (pattern, template, is_bytes)
    if getattr(_DEFAULT_COMPILE_LOCAL, "replacement_hot_key", None) == key:
        return _DEFAULT_COMPILE_LOCAL.replacement_hot_value
    limit = _DEFAULT_COMPILE_LOCAL.effective_limit
    if (
        limit == 0
        or not cache_input_allowed(template)
        or not cache_input_allowed(pattern.pattern)
    ):
        return _replacement_parts_uncached(pattern, template, is_bytes)
    cached = getattr(_DEFAULT_COMPILE_LOCAL, "replacement_lru", None)
    if cached is None:
        cached = lru_cache(maxsize=limit)(_replacement_parts_uncached)
        _DEFAULT_COMPILE_LOCAL.replacement_lru = cached
    result = cached(pattern, template, is_bytes)
    _DEFAULT_COMPILE_LOCAL.replacement_hot_key = key
    _DEFAULT_COMPILE_LOCAL.replacement_hot_value = result
    return result


def _clear_replacement_cache() -> None:
    cached = getattr(_DEFAULT_COMPILE_LOCAL, "replacement_lru", None)
    if cached is not None:
        cached.cache_clear()
    _DEFAULT_COMPILE_LOCAL.replacement_lru = None
    _DEFAULT_COMPILE_LOCAL.replacement_hot_key = None
    _DEFAULT_COMPILE_LOCAL.replacement_hot_value = None


def _replacement_cache_size() -> int:
    cached = getattr(_DEFAULT_COMPILE_LOCAL, "replacement_lru", None)
    return 0 if cached is None else cached.cache_info().currsize


_cached_replacement_parts.cache_clear = _clear_replacement_cache  # type: ignore[attr-defined]


def _policy_wrapper(compiled: Pattern, thread_mode: str) -> Pattern:
    """Create a policy-local wrapper around immutable cached PCRE2 code."""

    result = Pattern(compiled._pattern)
    if thread_mode == _THREAD_MODE_ENABLED:
        result.enable_threads()
    elif thread_mode == _THREAD_MODE_AUTO:
        result.enable_auto_threads()
    else:
        result.disable_threads()
    return result


def _compile_default_snapshot(
    pattern: str | bytes,
    jit: bool,
    compat: bool,
    thread_mode: str,
) -> Pattern:
    """Compile using one coherent configuration snapshot."""

    if getattr(_DEFAULT_COMPILE_LOCAL, "epoch", -1) != get_cache_epoch():
        _synchronize_local_caches()
    cache = getattr(_DEFAULT_COMPILE_LOCAL, "cache", None)
    if cache is None:
        cache = _DEFAULT_COMPILE_LOCAL.cache = {}

    key = (pattern, jit, compat, thread_mode)
    limit = _DEFAULT_COMPILE_LOCAL.effective_limit
    compiled = cache.get(key) if limit else None
    if compiled is not None and compiled._thread_mode is thread_mode:
        return compiled

    adjusted_pattern = _apply_regex_compat(pattern, compat)
    native_flags = (
        _pcre2.PCRE2_UTF | _pcre2.PCRE2_UCP if isinstance(adjusted_pattern, str) else 0
    )
    cached = cached_compile(
        adjusted_pattern, native_flags, Pattern, jit=jit, jit_required=False
    )
    compiled = _policy_wrapper(cached, thread_mode)
    if limit and cache_input_allowed(pattern):
        cache[key] = compiled
        while len(cache) > limit:
            cache.pop(next(iter(cache)))
    return compiled


def _compile_flagged_builtin(
    pattern: str | bytes,
    native_source_flags: int,
    jit: bool,
    compat: bool,
    thread_mode: str,
) -> Pattern:
    if getattr(_DEFAULT_COMPILE_LOCAL, "epoch", -1) != get_cache_epoch():
        _synchronize_local_caches()
    cache = getattr(_DEFAULT_COMPILE_LOCAL, "flagged_cache", None)
    if cache is None:
        cache = _DEFAULT_COMPILE_LOCAL.flagged_cache = {}

    key = (pattern, native_source_flags, bool(jit), bool(compat), thread_mode)
    limit = _DEFAULT_COMPILE_LOCAL.effective_limit
    compiled = cache.get(key) if limit else None
    if compiled is None or compiled._thread_mode is not thread_mode:
        adjusted_pattern = _apply_regex_compat(pattern, compat, native_source_flags)
        effective_flags = _apply_default_unicode_flags(
            adjusted_pattern, native_source_flags
        )
        cached = cached_compile(
            adjusted_pattern,
            strip_py_only_flags(effective_flags),
            Pattern,
            jit=jit,
            jit_required=bool(native_source_flags & JIT),
        )
        compiled = _policy_wrapper(cached, thread_mode)
        if limit and cache_input_allowed(pattern):
            cache[key] = compiled
            while len(cache) > limit:
                cache.pop(next(iter(cache)))
    return compiled


def compile(pattern: Any, flags: FlagInput = 0) -> Pattern:
    """Compile a text or bytes pattern with PCRE2.

    Pass compile-time flags as integers, compatible stdlib flags, or an
    iterable of those values. Use a bound lookup's ``options`` for match-time
    options. Passing a compiled PyPcre pattern returns that wrapper.
    ``Flag.THREADS`` and ``Flag.NO_THREADS`` update its threading policy.
    """

    no_flags = flags is _DEFAULT_FLAGS or (isinstance(flags, int) and int(flags) == 0)
    if (
        no_flags
        and type(pattern) in (str, bytes)
        and cached_compile is _ORIGINAL_CACHED_COMPILE
    ):
        return _module_compile(pattern, 0)

    default_jit, default_compat = _default_config_snapshot()

    # Fast path for the dominant shape: compile(pattern) with default flags.
    if no_flags:
        if isinstance(pattern, Pattern):
            return pattern

        if isinstance(pattern, _CPattern):
            wrapper = Pattern(pattern)
            if get_thread_default():
                wrapper.enable_auto_threads()
            else:
                wrapper.disable_threads()
            return wrapper

        adjusted_pattern = _apply_regex_compat(pattern, default_compat)
        if isinstance(adjusted_pattern, str):
            native_flags = _pcre2.PCRE2_UTF | _pcre2.PCRE2_UCP
        else:
            native_flags = 0
        compiled = cached_compile(
            adjusted_pattern, native_flags, Pattern, jit=default_jit, jit_required=False
        )
        thread_mode = (
            _THREAD_MODE_AUTO if get_thread_default() else _THREAD_MODE_DISABLED
        )
        return _policy_wrapper(compiled, thread_mode)

    # Exact built-in patterns with stdlib RegexFlag values have no PyPcre-only
    # thread/JIT markers.  Translate their small finite bitset once and go
    # directly to the existing bounded, thread-local flagged cache.  Other
    # inputs keep the fully dynamic normalization path below.
    if (
        isinstance(flags, _std_re.RegexFlag)
        and type(pattern) in (str, bytes)
        and cached_compile is _ORIGINAL_CACHED_COMPILE
    ):
        resolved_stdlib_flags = _coerce_stdlib_regexflag(flags)
        thread_mode = (
            _THREAD_MODE_AUTO if get_thread_default() else _THREAD_MODE_DISABLED
        )
        return _compile_flagged_builtin(
            pattern,
            resolved_stdlib_flags,
            default_jit,
            default_compat,
            thread_mode,
        )

    resolved_flags = _normalise_flags(flags)
    threads_requested = bool(resolved_flags & THREADS)
    no_threads_requested = bool(resolved_flags & NO_THREADS)
    compat_requested = bool(resolved_flags & COMPAT_UNICODE_ESCAPE)
    if threads_requested and no_threads_requested:
        raise ValueError("Flag.THREADS and Flag.NO_THREADS cannot be combined")

    resolved_flags_no_thread_markers = resolved_flags & ~(
        THREADS | NO_THREADS | COMPAT_UNICODE_ESCAPE
    )
    jit_override = _extract_jit_override(resolved_flags_no_thread_markers)
    resolved_jit = _resolve_jit_setting(jit_override)
    compat_enabled = bool(default_compat or compat_requested)

    if threads_requested:
        thread_mode = _THREAD_MODE_ENABLED
    elif no_threads_requested:
        thread_mode = _THREAD_MODE_DISABLED
    else:
        thread_mode = (
            _THREAD_MODE_AUTO if get_thread_default() else _THREAD_MODE_DISABLED
        )

    if isinstance(pattern, Pattern):
        if resolved_flags_no_thread_markers:
            raise ValueError("Cannot supply flags when using a Pattern instance.")
        if compat_requested:
            raise ValueError(
                "Cannot supply Flag.COMPAT_UNICODE_ESCAPE when using a Pattern instance."
            )
        if threads_requested:
            pattern.enable_threads()
        elif no_threads_requested:
            pattern.disable_threads()
        if jit_override is not None and resolved_jit != pattern.jit:
            raise ValueError("Cannot override jit when using a Pattern instance.")
        return pattern

    if isinstance(pattern, _CPattern):
        if resolved_flags_no_thread_markers:
            raise ValueError(
                "Cannot supply flags when using a compiled pattern instance."
            )
        if jit_override is not None:
            raise ValueError(
                "Cannot supply jit when using a compiled pattern instance."
            )
        if compat_requested:
            raise ValueError(
                "Cannot supply Flag.COMPAT_UNICODE_ESCAPE when using a compiled pattern instance."
            )
        wrapper = Pattern(pattern)
        if threads_requested:
            wrapper.enable_threads()
        elif no_threads_requested:
            wrapper.disable_threads()
        else:
            if thread_mode == _THREAD_MODE_AUTO:
                wrapper.enable_auto_threads()
            else:
                wrapper.disable_threads()
        return wrapper

    # Keep the direct flagged cache restricted to plain integer callers.  The
    # project IntFlag path retains the general cache, whose free-threaded
    # lifetime/eviction semantics are already hardened for randomized inputs.
    if type(pattern) in (str, bytes) and type(flags) in (int, Flag):
        if cached_compile is _ORIGINAL_CACHED_COMPILE:
            return _compile_flagged_builtin(
                pattern,
                resolved_flags_no_thread_markers,
                resolved_jit,
                compat_enabled,
                thread_mode,
            )

    adjusted_pattern = _apply_regex_compat(pattern, compat_enabled, resolved_flags_no_thread_markers)
    effective_flags = _apply_default_unicode_flags(
        adjusted_pattern, resolved_flags_no_thread_markers
    )
    native_flags = strip_py_only_flags(effective_flags)

    compiled = cached_compile(
        adjusted_pattern, native_flags, Pattern, jit=resolved_jit,
        jit_required=jit_override is True,
    )
    return _policy_wrapper(compiled, thread_mode)


def _module_pattern_uncached(
    pattern: str | bytes,
    jit: bool,
    compat_regex: bool,
    thread_mode: str,
) -> Pattern:
    return _compile_default_snapshot(pattern, jit, compat_regex, thread_mode)


def _cached_module_pattern(
    pattern: str | bytes,
    jit: bool,
    compat_regex: bool,
    thread_mode: str,
) -> Pattern:
    """Reuse canonical wrappers for exact default-flag module calls.

    The public ``compile`` cache remains authoritative, so match ``.re``
    identity is unchanged.  This small bounded layer removes repeated Python
    cache-key construction and wrapper setup from module-level helpers while
    keeping configuration changes in the cache key.
    """
    _synchronize_local_caches()
    limit = _DEFAULT_COMPILE_LOCAL.effective_limit
    if limit == 0 or not cache_input_allowed(pattern):
        return _module_pattern_uncached(pattern, jit, compat_regex, thread_mode)
    cached = getattr(_DEFAULT_COMPILE_LOCAL, "module_lru", None)
    if cached is None:
        cached = lru_cache(maxsize=limit)(_module_pattern_uncached)
        _DEFAULT_COMPILE_LOCAL.module_lru = cached
    compiled = cached(pattern, jit, compat_regex, thread_mode)
    if compiled._thread_mode is not thread_mode:
        # A caller changed the policy of a published wrapper. Refresh this
        # helper cache and let the source cache supply a policy-local wrapper.
        cached.cache_clear()
        compiled = cached(pattern, jit, compat_regex, thread_mode)
    return compiled


def _clear_module_cache() -> None:
    cached = getattr(_DEFAULT_COMPILE_LOCAL, "module_lru", None)
    if cached is not None:
        cached.cache_clear()
    _DEFAULT_COMPILE_LOCAL.module_lru = None
    _DEFAULT_COMPILE_LOCAL.module_hot = None


def _module_cache_size() -> int:
    cached = getattr(_DEFAULT_COMPILE_LOCAL, "module_lru", None)
    return 0 if cached is None else cached.cache_info().currsize


_cached_module_pattern.cache_clear = _clear_module_cache  # type: ignore[attr-defined]


def _module_compile(pattern: Any, flags: FlagInput) -> Pattern:
    state = _DEFAULT_COMPILE_LOCAL
    hot = getattr(state, "module_hot", None)
    no_flags = flags is _DEFAULT_FLAGS or (type(flags) in (int, Flag) and flags == 0)
    if (
        hot is not None
        and pattern is hot[0]
        and no_flags
        and hot[3] == _cache._CACHE_EPOCH
        and hot[1] is _DEFAULT_CONFIG
        and hot[2] is get_thread_default
        and hot[4]._thread_mode is hot[5]
        and hot[6] is _threads._THREAD_CONFIG[0]
    ):
        return hot[4]
    if no_flags and (type(pattern) is str or type(pattern) is bytes):
        epoch = _cache._CACHE_EPOCH
        config = _DEFAULT_CONFIG
        thread_default = get_thread_default()
        default_jit, default_compat = config
        thread_mode = (
            _THREAD_MODE_AUTO if thread_default else _THREAD_MODE_DISABLED
        )
        compiled = _cached_module_pattern(
            pattern,
            default_jit,
            default_compat,
            thread_mode,
        )
        if state.effective_limit > 0 and cache_input_allowed(pattern):
            # The policy is published before cache notifications run.
            state.module_hot = (
                pattern,
                config,
                get_thread_default,
                epoch,
                compiled,
                thread_mode,
                thread_default,
            )
        return compiled
    return compile(pattern, flags=flags)


_ORIGINAL_MODULE_COMPILE = _module_compile


def _module_lookup(pattern: Any, string: Any, flags: FlagInput, method: int) -> Any:
    state = _DEFAULT_COMPILE_LOCAL
    hot = getattr(state, "module_hot", None)
    fast_shape = False
    no_flags = flags is _DEFAULT_FLAGS or (type(flags) in (int, Flag) and flags == 0)
    if (
        _module_compile is _ORIGINAL_MODULE_COMPILE
        and hot is not None
        and pattern is hot[0]
        and no_flags
        and hot[3] == _cache._CACHE_EPOCH
        and hot[1] is _DEFAULT_CONFIG
        and hot[2] is get_thread_default
        and hot[4]._thread_mode is hot[5]
        and hot[6] is _threads._THREAD_CONFIG[0]
    ):
        compiled = hot[4]
        fast_shape = (
            type(compiled) is Pattern
            and type(compiled._pattern) is _C_PATTERN_TYPE
            and type(string) in (str, bytes)
        )
    else:
        compiled = _module_compile(pattern, flags)
        fast_shape = (
            type(compiled) is Pattern
            and type(compiled._pattern) is _C_PATTERN_TYPE
            and type(pattern) in (str, bytes)
            and no_flags
            and type(string) in (str, bytes)
        )
    if fast_shape:
        raw_pattern = compiled._pattern
        if method == _MODULE_FINDALL:
            literal_capture = compiled._literal_findall
            if (
                literal_capture is not None
                and type(string) is type(literal_capture)
            ):
                if type(string) is str:
                    _validate_literal_subject(string)
                return [literal_capture] * string.count(literal_capture)
            literal_multi = compiled._literal_findall_multi
            if (
                literal_multi is not None
                and type(string) is type(literal_multi[0])
            ):
                needle, groups = literal_multi
                if type(string) is str:
                    _validate_literal_subject(string)
                return [groups] * string.count(needle)
            literal_split = compiled._literal_split
            if (
                literal_split is not None
                and type(string) is type(literal_split)
            ):
                if type(string) is str:
                    _validate_literal_subject(string)
                return [literal_split] * string.count(literal_split)
        if method == _MODULE_FINDALL and _RAW_FINDALL_FAST is not None:
            return _RAW_FINDALL_FAST(raw_pattern, string)
        if method == _MODULE_FINDITER and _RAW_FINDITER_FAST is not None:
            return _RAW_FINDITER_FAST(raw_pattern, string, 0, -1, 0, compiled)
        if method == _MODULE_MATCH and _RAW_MATCH_FAST is not None:
            return _RAW_MATCH_FAST(raw_pattern, string, compiled)
        if method == _MODULE_SEARCH and _RAW_SEARCH_FAST is not None:
            return _RAW_SEARCH_FAST(raw_pattern, string, compiled)
        if method == _MODULE_FULLMATCH and _RAW_FULLMATCH_FAST is not None:
            return _RAW_FULLMATCH_FAST(raw_pattern, string, compiled)
        fast = getattr(
            raw_pattern,
            f"_{_MODULE_METHOD_NAMES[method]}_fast",
            None,
        )
        if fast is not None:
            if method == _MODULE_FINDALL:
                return fast(string)
            if method == _MODULE_FINDITER:
                return fast(string, 0, -1, 0, compiled)
            return fast(string, compiled)
    return getattr(compiled, _MODULE_METHOD_NAMES[method])(string)


def prefixmatch(pattern: Any, string: Any, flags: FlagInput = 0) -> Match | None:
    """Match at the start of the subject. Return a Match or None."""

    return _module_lookup(pattern, string, flags, _MODULE_MATCH)


match = prefixmatch


def search(pattern: Any, string: Any, flags: FlagInput = 0) -> Match | None:
    """Find the first match in the subject. For bounds, use Pattern.search."""

    return _module_lookup(pattern, string, flags, _MODULE_SEARCH)


def fullmatch(pattern: Any, string: Any, flags: FlagInput = 0) -> Match | None:
    """Match the entire subject. Return a Match or None."""

    return _module_lookup(pattern, string, flags, _MODULE_FULLMATCH)


def finditer(pattern: Any, string: Any, flags: FlagInput = 0) -> Iterable[Match]:
    """Yield nonoverlapping matches as Match objects."""

    return _module_lookup(pattern, string, flags, _MODULE_FINDITER)


def findall(pattern: Any, string: Any, flags: FlagInput = 0) -> List[Any]:
    """Return nonoverlapping matches, shaped by the pattern's capture count."""

    return _module_lookup(pattern, string, flags, _MODULE_FINDALL)


def split(
    pattern: Any, string: Any, maxsplit: Any = 0, flags: FlagInput = 0
) -> List[Any]:
    """Split at matches and include captured delimiters. Zero maxsplit is unlimited."""

    compiled = _module_compile(pattern, flags)
    if (
        type(pattern) in (str, bytes)
        and type(flags) in (int, Flag)
        and flags == 0
        and type(string) in (str, bytes)
        and type(maxsplit) is int
        and compiled._is_c_pattern
    ):
        literal_split = getattr(compiled, "_literal_split", None)
        if literal_split is not None and type(string) is type(literal_split):
            return compiled.split(string, maxsplit)
        literal_capture = getattr(compiled, "_literal_findall", None)
        if (
            type(compiled) is Pattern
            and literal_capture is not None
            and type(string) is type(literal_capture)
        ):
            raw_pattern = compiled._pattern
            if (
                type(raw_pattern) is _C_PATTERN_TYPE
                and _RAW_SPLIT_LITERAL_CAPTURE_FAST is not None
            ):
                return _RAW_SPLIT_LITERAL_CAPTURE_FAST(
                    raw_pattern, string, literal_capture, maxsplit
                )
            return compiled.split(string, maxsplit)
        literal_multi = getattr(compiled, "_literal_findall_multi", None)
        if (
            type(compiled) is Pattern
            and literal_multi is not None
            and type(string) is type(literal_multi[0])
        ):
            needle, groups = literal_multi
            raw_pattern = compiled._pattern
            if (
                type(raw_pattern) is _C_PATTERN_TYPE
                and _RAW_SPLIT_LITERAL_CAPTURES_FAST is not None
            ):
                return _RAW_SPLIT_LITERAL_CAPTURES_FAST(
                    raw_pattern, string, needle, groups, maxsplit
                )
            return compiled.split(string, maxsplit)
        raw_pattern = compiled._pattern
        if type(raw_pattern) is _C_PATTERN_TYPE and _RAW_SPLIT_FAST is not None:
            return _RAW_SPLIT_FAST(raw_pattern, string, maxsplit)
        fast = getattr(raw_pattern, "_split_fast", None)
        if fast is not None:
            return fast(string, maxsplit)
    return compiled.split(string, maxsplit=maxsplit)


def sub(
    pattern: Any, repl: Any, string: Any, count: Any = 0, flags: FlagInput = 0
) -> Any:
    """Replace matches using a template or callback. Zero count is unlimited."""

    compiled = _module_compile(pattern, flags)
    if (
        type(compiled) is Pattern
        and type(compiled._pattern) is _C_PATTERN_TYPE
    ):
        return compiled.sub(repl, string, count)
    result = compiled.subn(repl, string, count=count)
    return result[0]


def subn(
    pattern: Any,
    repl: Any,
    string: Any,
    count: Any = 0,
    flags: FlagInput = 0,
) -> tuple[Any, int]:
    """Return the replaced subject and the number of substitutions."""

    compiled = _module_compile(pattern, flags)
    literal_replace = getattr(compiled, "_literal_replace", None)
    if (
        type(pattern) in (str, bytes)
        and type(flags) in (int, Flag)
        and flags == 0
        and type(string) in (str, bytes)
        and type(repl) is type(string)
        and type(count) is int
        and compiled._is_c_pattern
        and literal_replace is not None
        and type(string) is type(literal_replace)
        and (
            (type(repl) is str and "\\" not in repl and "$" not in repl)
            or (type(repl) is bytes and b"\\" not in repl and b"$" not in repl)
        )
    ):
        return compiled.subn(repl, string, count=count)
    if (
        type(pattern) in (str, bytes)
        and type(flags) in (int, Flag)
        and flags == 0
        and type(string) in (str, bytes)
        and type(repl) is type(string)
        and type(count) is int
        and 0 <= count <= 8
        and (getattr(compiled, "_supports_global_substitute", False) or count == 1)
        and compiled._is_c_pattern
        and (
            (type(repl) is str and "\\" not in repl and "$" not in repl)
            or (type(repl) is bytes and b"\\" not in repl and b"$" not in repl)
        )
    ):
        fast = getattr(compiled._pattern, "_substitute_fast", None)
        if fast is not None:
            result = fast(string, repl) if count == 0 else fast(string, repl, count)
            if result is not NotImplemented:
                return result
    return compiled.subn(repl, string, count=count)


# add this function to bypass signatures unit test
# re.template() is deprecated and removed since python 3.12
def template(pattern, flags=0):
    """Compile using the deprecated re.template compatibility entry point."""

    _warnings.warn(
        "The re.template() function is deprecated "
        "as it is an undocumented function "
        "without an obvious purpose. "
        "Use re.compile() instead.",
        DeprecationWarning,
    )
    if type(flags) is int and flags == 0:
        return compile(pattern, RE_TEMPLATE)
    if type(flags) in (int, Flag):
        # re.TEMPLATE is a compatibility no-op, and its bit can overlap a
        # different PCRE2 option when combined with native flags.
        return compile(pattern, flags)
    if isinstance(flags, Iterable) and not isinstance(flags, (int, str, bytes, bytearray)):
        return compile(pattern, flags)
    return compile(pattern, flags | RE_TEMPLATE)


_PARALLEL_EXEC_METHODS = frozenset({"match", "search", "fullmatch", "findall"})


def _subject_length(value: Any) -> int:
    if isinstance(value, str):
        return str.__len__(value)
    if type(value) in (bytes, bytearray):
        return len(value)
    if isinstance(value, memoryview):
        return value.nbytes
    try:
        if _RAW_BUFFER_SIZE is not None:
            return _RAW_BUFFER_SIZE(value)
        with memoryview(value) as view:
            return view.nbytes
    except TypeError as exc:
        raise TypeError(
            "parallel_map subjects must be str or bytes-like objects when auto "
            "threading is enabled"
        ) from exc


def _should_use_auto_threads(subjects: list[Any]) -> bool:
    threshold = get_auto_threshold()
    if threshold <= 0:
        return True
    max_length = 0
    for subject in subjects:
        length = _subject_length(subject)
        if length > max_length:
            max_length = length
            if max_length >= threshold:
                return True
    return False


def _small_map_is_inline(subjects: list[Any], *, exact_text: bool) -> bool:
    # Keep the inexpensive size estimate separate from native-call eligibility.
    if not exact_text and any(
        type(subject) not in (str, bytes, bytearray, memoryview) for subject in subjects
    ):
        return False
    length = len if exact_text else _subject_length
    try:
        return sum(map(length, subjects)) <= 4096 or (
            len(subjects) <= 8 and max(map(length, subjects)) <= 4096
        )
    except ValueError:
        # A released view has no length. Keep ordinary matching and error order.
        return False


def _known_map_subject_length(subject: Any) -> int:
    subject_type = type(subject)
    if subject_type is memoryview:
        return subject.nbytes
    if issubclass(subject_type, str):
        return str.__len__(subject)
    if issubclass(subject_type, bytes):
        return bytes.__len__(subject)
    if issubclass(subject_type, bytearray):
        return bytearray.__len__(subject)
    # Do not invoke arbitrary exporters or overridden lengths for scheduling.
    raise TypeError("subject size cannot be estimated without exporting its buffer")


def _parallel_chunk_ranges(
    materials: list[Any],
    task_count: int,
    *,
    balance_by_length: bool,
    exact_text: bool,
    pos: int,
    endpos: int | None,
) -> list[tuple[int, int]]:
    count = len(materials)
    chunk_size = (count + task_count - 1) // task_count
    minimum_weighted_length = 16_384
    start_pos = max(0, pos) if balance_by_length else 0
    if (
        balance_by_length
        and chunk_size > 1
        and (endpos is None or endpos - start_pos >= minimum_weighted_length)
    ):
        length = len if exact_text else _known_map_subject_length

        def bounded_length(subject: Any) -> int:
            stop = length(subject)
            if endpos is not None:
                stop = min(stop, endpos)
            return max(0, stop - start_pos)

        try:
            longest = max(map(length, materials))
            if endpos is not None:
                longest = min(longest, endpos)
            longest -= start_pos
            if longest >= minimum_weighted_length:
                measure = bounded_length if start_pos or endpos is not None else length
                total = sum(map(measure, materials))
                if longest * count > 2 * total:
                    # Round each cumulative work target to the nearest row
                    # boundary so partition rounding does not build up at the end.
                    target = max(longest, (total + task_count - 1) // task_count)
                    ranges = []
                    start = used = 0
                    next_cut = target
                    for index, size in enumerate(map(measure, materials)):
                        previous = used
                        used += size
                        if used >= next_cut and len(ranges) < task_count - 1:
                            stop = index + 1
                            if index > start and used - next_cut > next_cut - previous:
                                stop = index
                            if stop < count:
                                ranges.append((start, stop))
                                start = stop
                                next_cut += target
                    ranges.append((start, count))
                    return ranges
        except (TypeError, ValueError):
            # Unknown exporters and released memoryviews take the usual path.
            pass
    return [
        (start, min(start + chunk_size, count))
        for start in range(0, count, chunk_size)
    ]


def parallel_map(
    pattern: Any,
    subjects: Iterable[Any],
    *,
    method: str = "search",
    flags: FlagInput = 0,
    pos: int = 0,
    endpos: int | None = None,
    options: int = 0,
    max_workers: int | None = None,
) -> List[Any]:
    """Apply *method* across *subjects*, preserving input order.

    Supported methods are ``match``, ``search``, ``fullmatch``, and ``findall``.
    Use ``flags=Flag.THREADS`` to opt in for this pattern, or call
    ``configure_threads(enabled=True)`` before compiling it. In automatic mode,
    subjects below the threshold are handled inline. The threshold is measured
    in characters for text and bytes for buffer subjects.
    """

    method_name = str(method)
    if method_name not in _PARALLEL_EXEC_METHODS:
        allowed = ", ".join(sorted(_PARALLEL_EXEC_METHODS))
        raise ValueError(
            f"parallel_map only supports {allowed} methods, got {method_name!r}"
        )

    pattern_obj = compile(pattern, flags=flags)
    try:
        bound_method = getattr(pattern_obj, method_name)
    except AttributeError as exc:  # pragma: no cover - defensive guard
        raise ValueError(f"Pattern does not expose method {method_name!r}") from exc

    max_workers = validate_worker_count(max_workers)
    mode = pattern_obj.thread_mode
    if mode == _THREAD_MODE_DISABLED:
        raise RuntimeError(_THREAD_DISABLED_MESSAGE)

    materials = list(subjects)
    if not materials:
        return []

    # Queueing from a PyPcre worker could leave every worker waiting for
    # nested work from the same pool. Execute the nested batch on this thread.
    if _in_thread_pool_worker():
        return [
            bound_method(subject, pos=pos, endpos=endpos, options=options)
            for subject in materials
        ]

    # A one-item map cannot benefit from worker fan-out.  Keep the documented
    # list-shaped result but avoid executor creation, queueing, and a Future;
    # this is also the safest path for explicit ``Flag.THREADS`` on tiny jobs.
    if len(materials) == 1:
        if mode == _THREAD_MODE_AUTO:
            _should_use_auto_threads(materials)
        return [bound_method(materials[0], pos=pos, endpos=endpos, options=options)]

    native_lookup = (
        pattern_obj._is_c_pattern
        # An inherited class method may be overridden on the instance.
        and type(bound_method) is MethodType
        and bound_method.__self__ is pattern_obj
        and bound_method.__func__ is _PATTERN_METHODS_FOR_FAST.get(method_name)
    )
    native_text_lookup = native_lookup and all(
        type(subject) in (str, bytes) for subject in materials
    )
    canonical_lookup = native_lookup and type(pattern_obj) is Pattern
    if (
        mode == _THREAD_MODE_ENABLED
        and canonical_lookup
        and len(materials) <= 64
        and _small_map_is_inline(materials, exact_text=native_text_lookup)
    ):
        return [
            bound_method(subject, pos=pos, endpos=endpos, options=options)
            for subject in materials
        ]

    if mode == _THREAD_MODE_AUTO and not _should_use_auto_threads(materials):
        return [
            bound_method(subject, pos=pos, endpos=endpos, options=options)
            for subject in materials
        ]

    if not threading_supported():
        return [
            bound_method(subject, pos=pos, endpos=endpos, options=options)
            for subject in materials
        ]

    worker_count = (
        get_thread_pool_size() if max_workers is None else _determine_worker_count(max_workers)
    )
    if worker_count == 1 and canonical_lookup:
        return [
            bound_method(subject, pos=pos, endpos=endpos, options=options)
            for subject in materials
        ]

    # Preserve eager pool creation and the established instrumentation seam;
    # the submission helper below still revalidates the live pool while holding
    # the lifecycle lock, so this return value is never used after the lease.
    ensure_thread_pool(max_workers)

    # The wrapper's literal findall path avoids allocating each equal match.
    # Other default lookups can go straight to the native entry point.
    fast_method = None
    fast_method_takes_owner = False
    if (
        native_text_lookup
        and type(pos) is int
        and pos == 0
        and endpos is None
        and type(options) is int
        and options == 0
        and (
            method_name != "findall"
            or (
                pattern_obj._literal_findall is None
                and pattern_obj._literal_findall_multi is None
                and pattern_obj._literal_split is None
            )
        )
    ):
        fast_method = getattr(pattern_obj._pattern, f"_{method_name}_fast", None)
        fast_method_takes_owner = method_name != "findall"

    # Submit bounded batches instead of one Future per subject.  The latter
    # makes small/medium maps dominated by Future allocation and queue-lock
    # traffic (especially on the free-threaded build), while the actual PCRE2
    # calls are already independent and release the interpreter lock for long
    # subjects.  Batches preserve input order and retain the same exception
    # propagation behavior as the one-Future implementation.
    # Pool acquisition and all submissions are one lock-scoped operation.  A
    # concurrent configure_thread_pool() may replace the pool only after this
    # batch has been accepted by the executor.
    task_count = min(len(materials), worker_count * 2)
    ranges = _parallel_chunk_ranges(
        materials,
        task_count,
        balance_by_length=(
            native_lookup and type(pos) is int and (endpos is None or type(endpos) is int)
        ),
        exact_text=native_text_lookup,
        pos=pos,
        endpos=endpos,
    )

    def _run_chunk(start: int, stop: int) -> list[Any]:
        if fast_method is not None:
            if fast_method_takes_owner:
                return [
                    fast_method(materials[index], pattern_obj)
                    for index in range(start, stop)
                ]
            return [fast_method(materials[index]) for index in range(start, stop)]
        return [
            bound_method(materials[index], pos=pos, endpos=endpos, options=options)
            for index in range(start, stop)
        ]

    def _make_task(start: int, stop: int) -> Any:
        return lambda: _run_chunk(start, stop)

    tasks = [_make_task(start, stop) for start, stop in ranges]
    futures, _ = submit_thread_pool_tasks(tasks, max_workers=max_workers)
    results: List[Any] = []
    try:
        for future in futures:
            results.extend(future.result())
    except BaseException:
        for future in futures:
            future.cancel()
        raise
    return results


def configure(*, jit: bool | None = None, compat_regex: bool | None = None) -> bool:
    """Adjust global defaults for the high-level wrapper.

    Returns the effective default JIT setting after applying any updates. Supply
    ``compat_regex`` to change the default behaviour for :data:`Flag.COMPAT_UNICODE_ESCAPE`.
    """

    global _DEFAULT_CONFIG, _DEFAULT_JIT, _DEFAULT_COMPAT_REGEX

    if compat_regex is not None:
        compat_regex = bool(compat_regex)
    if jit is not None:
        jit = bool(jit)

    with _DEFAULT_CONFIG_LOCK:
        try:
            if jit is None:
                new_jit = bool(_pcre2.configure())
            else:
                new_jit = bool(_pcre2.configure(jit=jit))
        except AttributeError:  # pragma: no cover - legacy backend without helper
            new_jit = _DEFAULT_JIT if jit is None else jit

        if compat_regex is not None:
            _DEFAULT_COMPAT_REGEX = compat_regex
        _DEFAULT_JIT = new_jit
        config = (bool(_DEFAULT_JIT), bool(_DEFAULT_COMPAT_REGEX))
        if config != _DEFAULT_CONFIG:
            _DEFAULT_CONFIG = config
        return config[0]


def configure_match_limits(
    *,
    match_limit: int | None = None,
    depth_limit: int | None = None,
    heap_limit: int | None = None,
) -> dict[str, int]:
    """Bound the work a single match may do, process-wide.

    These map to PCRE2's ``pcre2_set_match_limit``, ``pcre2_set_depth_limit``
    and ``pcre2_set_heap_limit`` (heap limit is in KiB). The match limit
    applies to interpreted and JIT matches. The depth and heap limits apply
    to interpreted matches, including retries after a JIT fallback. JIT has
    a separate stack limit. A match that exceeds an applicable limit raises
    the corresponding PCRE2 error (``MATCHLIMIT``, ``DEPTHLIMIT`` or
    ``HEAPLIMIT``).

    ``None`` leaves a limit unchanged and ``0`` restores the PCRE2 build
    default. Returns the effective limits after applying any updates.

    Note that PCRE2 counts the match limit per start position, so a search
    over ``n`` characters may perform up to ``n * match_limit`` steps.
    """

    return dict(
        _pcre2.configure_match_limits(
            match_limit=match_limit,
            depth_limit=depth_limit,
            heap_limit=heap_limit,
        )
    )


def clear_cache() -> None:
    """Clear the compiled pattern cache and release cached match-data/JIT buffers."""

    _clear_cache()
    _cache_configuration_changed()
    _cached_module_pattern.cache_clear()
    _cached_replacement_parts.cache_clear()
    _cached_expand_template.cache_clear()
