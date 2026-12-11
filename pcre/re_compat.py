# SPDX-FileCopyrightText: 2025 ModelCloud.ai
# SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
# SPDX-License-Identifier: Apache-2.0
# Contact: qubitium@modelcloud.ai, x.com/qubitium

"""Compat helpers aligning the public API with :mod:`re`."""

from __future__ import annotations

import operator
import re as _std_re
import sys
from collections.abc import Mapping
from functools import lru_cache
from threading import local
from typing import Any, List

import pcre_ext_c as _pcre2

from ._stdlib_re import _parser
from .cache import (
    cache_input_allowed,
    get_cache_epoch,
    get_effective_cache_limit,
    register_cache_control,
)

_CRawMatch = _pcre2.Match
_HAS_BUFFER_PROTOCOL = getattr(_pcre2, "_has_buffer_protocol", None)
_EXPAND_TEMPLATE_LOCAL = local()
_MAX_GROUPINDEX_CACHE_UNITS = 64 * 1024


def prepare_subject(subject: Any) -> Any:
    if isinstance(subject, (str, bytes)):
        return subject
    if isinstance(subject, memoryview) and not subject.c_contiguous:
        return subject.tobytes()
    if isinstance(subject, (bytearray, memoryview)):
        return _pcre2._snapshot_buffer(subject)
    if _HAS_BUFFER_PROTOCOL is not None:
        return _pcre2._snapshot_buffer(subject) if _HAS_BUFFER_PROTOCOL(subject) else subject
    try:
        view = memoryview(subject)
    except TypeError:
        return subject
    with view:
        return _pcre2._snapshot_buffer(view)


def is_bytes_like(value: Any) -> bool:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return True
    if isinstance(value, str):
        return False
    if _HAS_BUFFER_PROTOCOL is not None:
        return _HAS_BUFFER_PROTOCOL(value)
    # Covers other buffer-protocol objects (e.g. mmap.mmap) without copying
    # their contents; memoryview() just borrows the exporter's buffer.
    try:
        memoryview(value)
    except TypeError:
        return False
    return True


def validate_count_size(count: int) -> None:
    if count < -sys.maxsize - 1 or count > sys.maxsize:
        raise OverflowError("count does not fit a platform-sized integer")


def normalise_count(value: Any) -> int | None:
    if value is None:
        return None
    count = operator.index(value)
    validate_count_size(count)
    if count == 0:
        return None
    if count < 0:
        return 0
    return count


def resolve_endpos(subject: Any, endpos: int | None) -> int:
    if endpos is None:
        return len(subject)
    end = operator.index(endpos)
    if end < -sys.maxsize - 1 or end > sys.maxsize:
        raise OverflowError("endpos does not fit a platform-sized integer")
    return max(0, end)


def compute_next_pos(current: int, span: tuple[int, int], endpos: int | None) -> int:
    start, end = span
    if endpos is not None and end >= endpos:
        return end
    if end == start:
        return end + 1
    return end


class _NamedGroupReference(int):
    """Preserve a name through the stdlib parser's group index validation."""

    def __new__(cls, index: int, name: str):
        reference = super().__new__(cls, index)
        reference.name = name
        return reference

    def __str__(self) -> str:
        return self.name


class TemplatePatternStub:
    __slots__ = ("groups", "groupindex")

    def __init__(
        self, groups: int, groupindex: Mapping[str, int], *, preserve_names: bool = False
    ):
        self.groups = groups
        self.groupindex = (
            {
                name: _NamedGroupReference(index, name)
                for name, index in groupindex.items()
            }
            if preserve_names
            else groupindex
        )


def _expand_template_uncached(
    template: str | bytes,
    groups: int,
    groupindex_items: tuple[tuple[str, int], ...],
    preserve_names: bool = False,
) -> Any:
    return _parser.parse_template(
        template,
        TemplatePatternStub(groups, dict(groupindex_items), preserve_names=preserve_names),
    )


def _cached_expand_template(
    template: str | bytes,
    groups: int,
    groupindex_items: tuple[tuple[str, int], ...],
    preserve_names: bool = False,
) -> Any:
    """Cache immutable ``Match.expand`` parsing in the active thread.

    The rendered result is still produced per call because it depends on the
    individual match.  The key snapshots the current name table, so a caller
    mutating the exposed ``groupindex`` mapping cannot reuse a stale parse.
    """
    epoch = get_cache_epoch()
    if getattr(_EXPAND_TEMPLATE_LOCAL, "epoch", -1) != epoch:
        cached = getattr(_EXPAND_TEMPLATE_LOCAL, "lru", None)
        if cached is not None:
            cached.cache_clear()
        _EXPAND_TEMPLATE_LOCAL.lru = None
        _EXPAND_TEMPLATE_LOCAL.limit = get_effective_cache_limit()
        _EXPAND_TEMPLATE_LOCAL.hot_key = None
        _EXPAND_TEMPLATE_LOCAL.hot_value = None
        _EXPAND_TEMPLATE_LOCAL.epoch = epoch
    key = (template, groups, groupindex_items, preserve_names)
    if getattr(_EXPAND_TEMPLATE_LOCAL, "hot_key", None) == key:
        return _EXPAND_TEMPLATE_LOCAL.hot_value
    names_size = sum(len(name) for name, _ in groupindex_items)
    limit = getattr(_EXPAND_TEMPLATE_LOCAL, "limit", None)
    if limit is None:
        limit = get_effective_cache_limit()
        _EXPAND_TEMPLATE_LOCAL.limit = limit
    if (
        limit == 0
        or not cache_input_allowed(template)
        or names_size > _MAX_GROUPINDEX_CACHE_UNITS
    ):
        return _expand_template_uncached(*key)
    cached = getattr(_EXPAND_TEMPLATE_LOCAL, "lru", None)
    if cached is None:
        cached = lru_cache(maxsize=limit)(_expand_template_uncached)
        _EXPAND_TEMPLATE_LOCAL.lru = cached
    result = cached(*key)
    _EXPAND_TEMPLATE_LOCAL.hot_key = key
    _EXPAND_TEMPLATE_LOCAL.hot_value = result
    return result


def _clear_expand_template_cache() -> None:
    cached = getattr(_EXPAND_TEMPLATE_LOCAL, "lru", None)
    if cached is not None:
        cached.cache_clear()
    _EXPAND_TEMPLATE_LOCAL.lru = None
    _EXPAND_TEMPLATE_LOCAL.limit = get_effective_cache_limit()
    _EXPAND_TEMPLATE_LOCAL.hot_key = None
    _EXPAND_TEMPLATE_LOCAL.hot_value = None
    _EXPAND_TEMPLATE_LOCAL.epoch = get_cache_epoch()


def _trim_expand_template_cache() -> None:
    _clear_expand_template_cache()


def _expand_template_cache_size() -> int:
    cached = getattr(_EXPAND_TEMPLATE_LOCAL, "lru", None)
    return 0 if cached is None else cached.cache_info().currsize


_cached_expand_template.cache_clear = _clear_expand_template_cache  # type: ignore[attr-defined]
register_cache_control(_trim_expand_template_cache)


def coerce_group_value(value: Any, *, is_bytes: bool, empty: Any) -> Any:
    if value is None:
        return empty
    if is_bytes:
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
        if isinstance(value, memoryview):
            return value.tobytes()
        raise TypeError("group reference must produce bytes-like result")
    if not isinstance(value, str):
        raise TypeError("group reference must produce str result")
    return value


def coerce_subject_slice(
    subject: Any, start: int, end: int | None, *, is_bytes: bool
) -> Any:
    if not is_bytes:
        return str.__getitem__(subject, slice(start, end))
    if isinstance(subject, bytes):
        return bytes.__getitem__(subject, slice(start, end))
    slice_value = subject[start:end]
    if isinstance(slice_value, memoryview):
        return slice_value.tobytes()
    return bytes(slice_value)


def normalise_replacement(value: Any, *, is_bytes: bool) -> Any:
    if value is None:
        return b"" if is_bytes else ""
    if is_bytes:
        if isinstance(value, bytes):
            return value
        try:
            return prepare_binary_template(value)
        except TypeError as exc:
            raise TypeError(
                "replacement must be bytes-like when substituting on bytes"
            ) from exc
    if not isinstance(value, str):
        raise TypeError("replacement must be str when substituting on text")
    return value


def prepare_binary_template(template: Any) -> bytes:
    """Read the stored buffer without calling the exporter's __bytes__ hook."""
    if type(template) is bytes:
        return template
    if isinstance(template, memoryview) and not template.c_contiguous:
        return template.tobytes()
    try:
        return _pcre2._snapshot_buffer(template)
    except BufferError:
        # Structured exports can describe strided replacements, which the
        # simple contiguous request cannot read directly.
        with memoryview(template) as view:
            if not view.c_contiguous:
                return view.tobytes()
            return _pcre2._snapshot_buffer(view)


def join_parts(parts: List[Any], *, is_bytes: bool) -> Any:
    if is_bytes:
        normalised: List[bytes] = []
        for part in parts:
            if isinstance(part, bytes):
                normalised.append(part)
            elif isinstance(part, bytearray):
                normalised.append(bytes(part))
            elif isinstance(part, memoryview):
                normalised.append(part.tobytes())
            else:
                raise TypeError("bytes operations require bytes-like parts")
        return b"".join(normalised)
    return "".join(parts)


def _template_group(match: "Match", reference: int) -> Any:
    if isinstance(reference, _NamedGroupReference):
        return match.group(reference.name)
    return match.group(reference)


def render_template(parsed: Any, match: "Match", *, is_bytes: bool, empty: Any) -> Any:
    """Render a parsed replacement template across Python versions."""

    # Python 3.11's ``parse_template`` returns a ``(groups, literals)`` tuple,
    # whereas newer versions return a flat list. We support both shapes here.
    if (
        isinstance(parsed, tuple)
        and len(parsed) == 2
        and isinstance(parsed[0], list)
        and isinstance(parsed[1], list)
    ):
        group_slots, literals = parsed
        if (
            len(group_slots) == 1
            and len(literals) == 1
            and group_slots[0][0] == 0
            and group_slots[0][1] >= 0
            and literals[0] is None
        ):
            return coerce_group_value(
                _template_group(match, group_slots[0][1]),
                is_bytes=is_bytes,
                empty=empty,
            )
        if (
            len(group_slots) == 1
            and len(literals) == 3
            and group_slots[0][0] == 1
            and group_slots[0][1] >= 0
            and literals[1] is None
        ):
            group_value = coerce_group_value(
                _template_group(match, group_slots[0][1]),
                is_bytes=is_bytes,
                empty=empty,
            )
            return literals[0] + group_value + literals[2]
        # Copy literals so repeated substitutions reuse the cached template.
        pieces: List[Any] = [empty if part is None else part for part in literals]
        for slot_index, group_index in group_slots:
            group_value = _template_group(match, group_index)
            pieces[slot_index] = coerce_group_value(
                group_value,
                is_bytes=is_bytes,
                empty=empty,
            )
        return join_parts(pieces, is_bytes=is_bytes)

    if len(parsed) == 1 and isinstance(parsed[0], int):
        return coerce_group_value(
            _template_group(match, parsed[0]),
            is_bytes=is_bytes,
            empty=empty,
        )
    if (
        len(parsed) == 3
        and isinstance(parsed[1], int)
        and not isinstance(parsed[0], int)
        and not isinstance(parsed[2], int)
    ):
        group_value = coerce_group_value(
            _template_group(match, parsed[1]),
            is_bytes=is_bytes,
            empty=empty,
        )
        return parsed[0] + group_value + parsed[2]

    pieces: List[Any] = []
    for item in parsed:
        if isinstance(item, int):
            group_value = _template_group(match, item)
            pieces.append(
                coerce_group_value(group_value, is_bytes=is_bytes, empty=empty)
            )
        else:
            pieces.append(item)
    return join_parts(pieces, is_bytes=is_bytes)


def expand_match_template(match: Any, template: Any) -> Any:
    is_bytes = is_bytes_like(match.string)
    empty = b"" if is_bytes else ""
    if is_bytes:
        try:
            template = prepare_binary_template(template)
        except TypeError as exc:
            raise TypeError("template must be bytes-like for bytes matches") from exc
    else:
        if not isinstance(template, str):
            raise TypeError("template must be str for text matches")

    pattern = match.re
    groups = getattr(pattern, "groups", None)
    if groups is None:
        groups = pattern.capture_count
    groups = int(groups)
    groupindex = pattern.groupindex
    preserve_names = getattr(pattern, "_has_duplicate_names", False)
    try:
        parsed = _cached_expand_template(
            template, groups, tuple(groupindex.items()), preserve_names
        )
    except (AttributeError, TypeError):
        # Preserve compatibility with legacy mapping-like pattern doubles and
        # unhashable custom templates.
        parsed = _parser.parse_template(
            template,
            TemplatePatternStub(groups, groupindex, preserve_names=preserve_names),
        )
    return render_template(parsed, match, is_bytes=is_bytes, empty=empty)


def maybe_infer_group_count(pattern_source: Any) -> int | None:
    normalised = pattern_source
    if isinstance(normalised, memoryview):
        normalised = normalised.tobytes()
    if isinstance(normalised, bytearray):
        normalised = bytes(normalised)

    try:
        compiled = _std_re.compile(normalised)
    except Exception:
        try:
            return count_capturing_groups(normalised)
        except Exception:  # pragma: no cover - defensive fallback
            return None
    return compiled.groups


def count_capturing_groups(pattern_source: Any) -> int:
    if isinstance(pattern_source, memoryview):
        pattern_source = pattern_source.tobytes()
    if isinstance(pattern_source, (bytes, bytearray)):
        text = pattern_source.decode("latin-1")
    else:
        text = str(pattern_source)

    length = len(text)
    count = 0
    i = 0
    in_class = False

    while i < length:
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char == "[":
            in_class = True
            i += 1
            continue
        if char == "]" and in_class:
            in_class = False
            i += 1
            continue
        if in_class:
            i += 1
            continue
        if char == "(":
            if is_capturing_group_start(text, i):
                count += 1
            i += 1
            continue
        i += 1

    return count


def is_capturing_group_start(source: str, index: int) -> bool:
    if source.startswith("(?P<", index) or source.startswith("(?P'", index):
        return True
    if source.startswith("(?<", index):
        return not (
            source.startswith("(?<=", index) or source.startswith("(?<!", index)
        )
    if source.startswith("(?'", index):
        return True
    if source.startswith("(?|", index):
        return True
    if source.startswith("(?P=", index) or source.startswith("(?P>", index):
        return False
    if source.startswith("(?:", index):
        return False
    if source.startswith("(?>", index):
        return False
    if source.startswith("(?=", index) or source.startswith("(?!", index):
        return False
    if source.startswith("(?<=", index) or source.startswith("(?<!", index):
        return False
    if source.startswith("(?#", index):
        return False
    if source.startswith("(*", index):
        return False
    if source.startswith("(?", index):
        return False
    return True


class Match:
    __slots__ = ("_match", "_pattern", "_string", "_pos", "_endpos")

    def __init__(
        self, pattern: Any, match: _CRawMatch, subject: Any, pos: int, endpos: int
    ) -> None:
        self._match = match
        self._pattern = pattern
        self._string = subject
        self._pos = pos
        self._endpos = endpos

    def __repr__(self) -> str:  # pragma: no cover - delegated to C repr
        return repr(self._match)

    def __getitem__(self, item: Any) -> Any:
        return self.group(item)

    def group(self, *indices: Any) -> Any:
        return self._match.group(*indices)

    def groups(self, default: Any = None) -> tuple[Any, ...]:
        return self._match.groups(default)

    def groupdict(self, default: Any = None) -> dict[str, Any]:
        return self._match.groupdict(default)

    def start(self, group: Any = 0) -> int:
        return self._match.start(group)

    def end(self, group: Any = 0) -> int:
        return self._match.end(group)

    def span(self, group: Any = 0) -> tuple[int, int]:
        return self._match.span(group)

    def expand(self, template: Any) -> Any:
        return expand_match_template(self, template)

    @property
    def re(self) -> Any:
        return self._pattern

    @property
    def string(self) -> Any:
        return self._string

    @property
    def pos(self) -> int:
        return self._pos

    @property
    def endpos(self) -> int:
        return self._endpos

    @property
    def lastindex(self) -> int | None:
        last: int | None = None
        for index, value in enumerate(self._match.groups(), start=1):
            if value is not None:
                last = index
        return last

    @property
    def lastgroup(self) -> str | None:
        index = self.lastindex
        if index is None:
            return None
        for name, group_index in self._pattern.groupindex.items():
            if group_index == index:
                return name
        return None

    @property
    def regs(self) -> tuple[tuple[int, int], ...]:
        group_count = len(self._match.groups())
        return tuple(self._match.span(i) for i in range(0, group_count + 1))


__all__ = [
    "Match",
    "TemplatePatternStub",
    "prepare_subject",
    "is_bytes_like",
    "normalise_count",
    "resolve_endpos",
    "compute_next_pos",
    "coerce_group_value",
    "coerce_subject_slice",
    "normalise_replacement",
    "join_parts",
    "render_template",
    "maybe_infer_group_count",
    "count_capturing_groups",
]
