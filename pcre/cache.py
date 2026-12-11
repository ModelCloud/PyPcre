# SPDX-FileCopyrightText: 2025 ModelCloud.ai
# SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
# SPDX-License-Identifier: Apache-2.0
# Contact: qubitium@modelcloud.ai, x.com/qubitium

"""Pattern caching helpers for the high level PCRE wrapper."""

from __future__ import annotations

import operator
import os
from enum import Enum
from threading import RLock, local
from typing import Any, Callable, TypeVar, cast
from weakref import WeakSet

import pcre_ext_c as _pcre2

T = TypeVar("T")

_DEFAULT_THREAD_CACHE_LIMIT = 32
_DEFAULT_GLOBAL_CACHE_LIMIT = 128
_HARD_CACHE_ENTRY_LIMIT = 256
_MAX_CACHE_INPUT_UNITS = 64 * 1024

_CACHE_EPOCH = globals().get("_CACHE_EPOCH", 0)
_CACHE_EPOCH_LOCK = globals().get("_CACHE_EPOCH_LOCK", RLock())
_CACHE_CONTROL_LOCK = globals().get("_CACHE_CONTROL_LOCK", RLock())
_CACHE_CONTROL_CALLBACKS: WeakSet[Callable[[], None]] = globals().get(
    "_CACHE_CONTROL_CALLBACKS", WeakSet()
)


def get_cache_epoch() -> int:
    """Return the process-wide invalidation generation for auxiliary caches."""

    return _CACHE_EPOCH


def _bump_cache_epoch() -> int:
    global _CACHE_EPOCH

    with _CACHE_EPOCH_LOCK:
        _CACHE_EPOCH += 1
        return _CACHE_EPOCH


def register_cache_control(callback: Callable[[], None]) -> None:
    """Register a current-context cache clearer/trim callback."""

    with _CACHE_CONTROL_LOCK:
        _CACHE_CONTROL_CALLBACKS.add(callback)


def _notify_cache_control() -> None:
    with _CACHE_CONTROL_LOCK:
        callbacks = tuple(_CACHE_CONTROL_CALLBACKS)
    for callback in callbacks:
        callback()


def cache_input_allowed(value: Any) -> bool:
    """Reject oversized immutable inputs from persistent caches."""

    return not isinstance(value, (str, bytes)) or len(value) <= _MAX_CACHE_INPUT_UNITS


def _bounded_cache_limit(limit: int | None) -> int:
    if limit is None:
        return _HARD_CACHE_ENTRY_LIMIT
    return min(limit, _HARD_CACHE_ENTRY_LIMIT)


class _CacheStrategy(str, Enum):
    THREAD_LOCAL = "thread-local"
    GLOBAL = "global"


class _ThreadCacheState(local):
    """Thread-local cache state holding the cache store and limit."""

    def __init__(self) -> None:
        self.cache_limit: int | None = _DEFAULT_THREAD_CACHE_LIMIT
        self.pattern_cache: dict[tuple[Any, int, bool, bool], Any] = {}
        self.epoch = get_cache_epoch()


class _GlobalCacheState:
    """Process-wide cache state mirroring the historic global cache."""

    __slots__ = ("cache_limit", "lock", "pattern_cache")

    def __init__(self) -> None:
        self.cache_limit: int | None = _DEFAULT_GLOBAL_CACHE_LIMIT
        self.pattern_cache: dict[tuple[Any, int, bool, bool], Any] = {}
        self.lock = RLock()


_THREAD_LOCAL = _ThreadCacheState()
_GLOBAL_STATE = _GlobalCacheState()
_CACHE_STRATEGY = _CacheStrategy.THREAD_LOCAL


def _reset_cache_locks_after_fork() -> None:
    # A lock may have been held by a thread that only exists in the parent.
    global _CACHE_EPOCH_LOCK, _CACHE_CONTROL_LOCK
    _CACHE_EPOCH_LOCK = RLock()
    _CACHE_CONTROL_LOCK = RLock()
    _GLOBAL_STATE.lock = RLock()


if hasattr(os, "register_at_fork") and not globals().get("_CACHE_FORK_REGISTERED", False):
    os.register_at_fork(after_in_child=_reset_cache_locks_after_fork)
    _CACHE_FORK_REGISTERED = True


def _normalize_strategy(value: str) -> _CacheStrategy:
    try:
        return _CacheStrategy(value)
    except ValueError as exc:  # pragma: no cover - defensive
        raise ValueError("cache strategy must be 'thread-local' or 'global'") from exc


def _env_flag_is_true(value: str | None) -> bool:
    if value is None or value == "":
        return False
    return value[0] not in {"0", "f", "F", "n", "N"}


# The C extension latches the strategy when it is imported (honouring -E/-I
# and the PCRE2_CACHE_PATTERN_GLOBAL alias via Py_GETENV); mirror it rather
# than re-reading the environment so the two layers can never disagree.
_CACHE_STRATEGY = _CacheStrategy(_pcre2.get_cache_strategy())


def cache_strategy(strategy: str | None = None) -> str:
    """Return the caching strategy selected when PyPcre was imported.

    The default is ``"thread-local"``. Set ``PYPCRE_CACHE_PATTERN_GLOBAL=1``
    before importing PyPcre to select ``"global"``. An optional strategy
    argument checks the active setting and raises :class:`RuntimeError`
    if it requests a different strategy.
    """

    if strategy is None:
        return _CACHE_STRATEGY.value

    desired = _normalize_strategy(strategy)
    if desired is _CACHE_STRATEGY:
        return _CACHE_STRATEGY.value

    raise RuntimeError(
        "cache strategy is fixed at import time; set PYPCRE_CACHE_PATTERN_GLOBAL=1 "
        "before importing pcre to enable the global cache"
    )


def _compile_native(pattern: Any, flags: int, jit: bool, jit_required: bool) -> _pcre2.Pattern:
    # Pass the captured default by value without marking a preference as required.
    if jit and not jit_required:
        return _pcre2.compile(pattern, flags=flags, jit=True, _jit_required=False)
    return _pcre2.compile(pattern, flags=flags, jit=jit)


def _cached_compile_thread_local(
    pattern: Any,
    flags: int,
    wrapper: Callable[[_pcre2.Pattern], T],
    *,
    jit: bool,
    jit_required: bool = True,
) -> T:
    current_epoch = get_cache_epoch()
    if _THREAD_LOCAL.epoch != current_epoch:
        _THREAD_LOCAL.pattern_cache.clear()
        _THREAD_LOCAL.epoch = current_epoch
        _pcre2.clear_pattern_cache()
        _pcre2.clear_match_data_cache()
        _pcre2.clear_jit_stack_cache()

    cache_limit = _bounded_cache_limit(_THREAD_LOCAL.cache_limit)
    if type(pattern) not in (str, bytes) or not cache_input_allowed(pattern):
        return wrapper(_compile_native(pattern, flags, jit, jit_required))
    if cache_limit == 0:
        return wrapper(_compile_native(pattern, flags, jit, jit_required))

    key = (pattern, flags, bool(jit), bool(jit and jit_required))
    cache = _THREAD_LOCAL.pattern_cache
    try:
        cached = cache[key]
    except KeyError:
        compiled = wrapper(_compile_native(pattern, flags, jit, jit_required))
        active_limit = _bounded_cache_limit(_THREAD_LOCAL.cache_limit)
        # Re-read the *global* epoch: another thread may have run clear_cache()
        # while we compiled, and caching the result stamped with the old epoch
        # would let a stale pattern survive a process-wide cache clear.
        # (_THREAD_LOCAL.epoch is only ever written by this thread, so
        # comparing against it could never detect the race.)
        if get_cache_epoch() != current_epoch or active_limit == 0:
            return compiled
        if len(cache) >= active_limit:
            cache.pop(next(iter(cache)))
        cache[key] = compiled
        return compiled
    except TypeError:
        return wrapper(_compile_native(pattern, flags, jit, jit_required))
    else:
        return cast(T, cached)


def _cached_compile_global(
    pattern: Any,
    flags: int,
    wrapper: Callable[[_pcre2.Pattern], T],
    *,
    jit: bool,
    jit_required: bool = True,
) -> T:
    cache_limit = _bounded_cache_limit(_GLOBAL_STATE.cache_limit)
    if type(pattern) not in (str, bytes) or not cache_input_allowed(pattern):
        return wrapper(_compile_native(pattern, flags, jit, jit_required))
    if cache_limit == 0:
        return wrapper(_compile_native(pattern, flags, jit, jit_required))

    key = (pattern, flags, bool(jit), bool(jit and jit_required))
    lock = _GLOBAL_STATE.lock
    with lock:
        try:
            cached = _GLOBAL_STATE.pattern_cache[key]
        except KeyError:
            pass
        except TypeError:
            return wrapper(_compile_native(pattern, flags, jit, jit_required))
        else:
            return cast(T, cached)
        compile_epoch = get_cache_epoch()

    compiled = wrapper(_compile_native(pattern, flags, jit, jit_required))

    with lock:
        if _GLOBAL_STATE.cache_limit == 0 or compile_epoch != get_cache_epoch():
            return compiled
        try:
            existing = _GLOBAL_STATE.pattern_cache[key]
        except KeyError:
            active_limit = _bounded_cache_limit(_GLOBAL_STATE.cache_limit)
            if len(_GLOBAL_STATE.pattern_cache) >= active_limit:
                _GLOBAL_STATE.pattern_cache.pop(next(iter(_GLOBAL_STATE.pattern_cache)))
            _GLOBAL_STATE.pattern_cache[key] = compiled
        except TypeError:
            return compiled
        else:
            return cast(T, existing)
        return compiled


def cached_compile(
    pattern: Any,
    flags: int,
    wrapper: Callable[[_pcre2.Pattern], T],
    *,
    jit: bool,
    jit_required: bool = True,
) -> T:
    """Compile *pattern* with *flags*, caching wrappers for exact text and bytes patterns."""

    if _CACHE_STRATEGY is _CacheStrategy.THREAD_LOCAL:
        return _cached_compile_thread_local(pattern, flags, wrapper, jit=jit, jit_required=jit_required)
    return _cached_compile_global(pattern, flags, wrapper, jit=jit, jit_required=jit_required)


def clear_cache() -> None:
    """Clear the cached compiled patterns and backend caches for the active strategy."""

    if _CACHE_STRATEGY is _CacheStrategy.THREAD_LOCAL:
        current_epoch = _bump_cache_epoch()
        _THREAD_LOCAL.pattern_cache.clear()
        _THREAD_LOCAL.epoch = current_epoch
        _pcre2.clear_pattern_cache()
    else:
        with _GLOBAL_STATE.lock:
            _pcre2.clear_pattern_cache()
            _GLOBAL_STATE.pattern_cache.clear()
            _bump_cache_epoch()

    _pcre2.clear_match_data_cache()
    _pcre2.clear_jit_stack_cache()
    _notify_cache_control()


def set_cache_limit(limit: int | None) -> None:
    """Adjust the maximum number of cached patterns for the active strategy."""

    if limit is None:
        new_limit: int | None = None
    else:
        try:
            new_limit = operator.index(limit)
        except TypeError as exc:
            raise TypeError("cache limit must be an int or None") from exc
        if new_limit < 0:
            raise ValueError("cache limit must be >= 0 or None")

    effective_limit = _bounded_cache_limit(new_limit)
    if _CACHE_STRATEGY is _CacheStrategy.THREAD_LOCAL:
        previous_limit = _bounded_cache_limit(_THREAD_LOCAL.cache_limit)
        _THREAD_LOCAL.cache_limit = new_limit
        if effective_limit == previous_limit:
            return
        cache = _THREAD_LOCAL.pattern_cache
        if effective_limit == 0:
            cache.clear()
            _pcre2.clear_pattern_cache()
        else:
            while len(cache) > effective_limit:
                cache.pop(next(iter(cache)))
    else:
        with _GLOBAL_STATE.lock:
            previous_limit = _bounded_cache_limit(_GLOBAL_STATE.cache_limit)
            _GLOBAL_STATE.cache_limit = new_limit
            if effective_limit == previous_limit:
                return
            cache = _GLOBAL_STATE.pattern_cache
            if effective_limit == 0:
                cache.clear()
            else:
                while len(cache) > effective_limit:
                    cache.pop(next(iter(cache)))
            # Readers that see the new epoch must also see the new limit.
            _bump_cache_epoch()

    _notify_cache_control()


def get_cache_limit() -> int | None:
    """Return the requested limit (``None`` uses the hard safety ceiling)."""

    if _CACHE_STRATEGY is _CacheStrategy.THREAD_LOCAL:
        return _THREAD_LOCAL.cache_limit
    with _GLOBAL_STATE.lock:
        return _GLOBAL_STATE.cache_limit


def get_effective_cache_limit() -> int:
    """Return the bounded entry limit applied to every high-level cache."""

    if _CACHE_STRATEGY is _CacheStrategy.THREAD_LOCAL:
        return _bounded_cache_limit(_THREAD_LOCAL.cache_limit)
    # Cache readers compare their generation with the published epoch. The
    # writer stores the limit before publishing that epoch.
    return _bounded_cache_limit(_GLOBAL_STATE.cache_limit)


# The backend has already been configured during module import; rely on its
# reported strategy to keep this helper in sync.
