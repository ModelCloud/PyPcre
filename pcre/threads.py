# SPDX-FileCopyrightText: 2025 ModelCloud.ai
# SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
# SPDX-License-Identifier: Apache-2.0
# Contact: qubitium@modelcloud.ai, x.com/qubitium

"""Shared thread-pool management for the high-level PCRE helpers."""

from __future__ import annotations

import atexit
import operator
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from typing import Final
from weakref import WeakSet

_POOL_NAME: Final[str] = "pcre-worker"
_MIN_CORES_FOR_THREADS: Final[int] = 8
_THREAD_POOL_LOCK = threading.RLock()
_POOL_WORKER = threading.local()
_THREAD_CONTROL_LOCK = threading.RLock()
_THREAD_POOL: ThreadPoolExecutor | None = None
_THREAD_POOL_WORKERS: int | None = None
_THREAD_OVERRIDE_POOL: tuple[int, ThreadPoolExecutor] | None = None
_PERFORMANCE_CPU_TOTAL: int | None = None
_THREAD_CONTROL_CALLBACKS: WeakSet[Callable[[], None]] = WeakSet()


def _cpu_total() -> int:
    return os.cpu_count() or 1


def threading_supported() -> bool:
    """Report whether the threaded backend is allowed on this machine."""

    return _cpu_total() >= _MIN_CORES_FOR_THREADS


def _performance_cpu_total() -> int:
    """Return macOS performance-tier logical CPUs when the kernel exposes it."""

    global _PERFORMANCE_CPU_TOTAL
    snapshot = _PERFORMANCE_CPU_TOTAL
    if snapshot is not None:
        return snapshot
    # Probe outside _THREAD_POOL_LOCK: spawning a subprocess under the
    # process-wide pool lock stalls every other thread touching the pool.
    # The first completed probe is published for all callers.
    if sys.platform != "darwin":
        result = 0
    else:
        try:
            value = subprocess.check_output(
                ["sysctl", "-n", "hw.perflevel0.logicalcpu"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=1.0,
            )
            result = max(0, int(value.strip()))
        except (OSError, ValueError, subprocess.SubprocessError):
            result = 0

    with _THREAD_POOL_LOCK:
        if _PERFORMANCE_CPU_TOTAL is None:
            _PERFORMANCE_CPU_TOTAL = result
        return _PERFORMANCE_CPU_TOTAL


_THREADS_DEFAULT: bool = threading_supported() and not (
    hasattr(sys, "_is_gil_enabled") and sys._is_gil_enabled()
)
_THREAD_AUTO_THRESHOLD: int = 60_000
# Configuration readers use one immutable publication instead of taking the
# lifecycle lock on every compile. Writers update the legacy globals and this
# tuple while holding _THREAD_POOL_LOCK.
_THREAD_CONFIG: tuple[bool, int] = (_THREADS_DEFAULT, _THREAD_AUTO_THRESHOLD)
_THREAD_POOL_CONFIG: int | None = None


def _max_threads() -> int:
    if not threading_supported():
        return 0
    cpu_total = _cpu_total()
    performance_total = _performance_cpu_total()
    if performance_total > 0:
        return performance_total
    return max(1, cpu_total // 4)


def validate_worker_count(value: int | None) -> int | None:
    if value is None:
        return None
    try:
        resolved = operator.index(value)
    except TypeError as exc:
        raise TypeError("max_workers must be an int or None") from exc
    if resolved <= 0:
        raise ValueError("max_workers must be >= 1")
    return resolved


def _determine_worker_count(value: int | None) -> int:
    maximum = _max_threads()
    if maximum == 0:
        raise RuntimeError(
            "Threaded backend requires at least 8 CPU cores; refusing to create pool"
        )
    requested = validate_worker_count(value)
    return maximum if requested is None else min(requested, maximum)


def _mark_pool_worker() -> None:
    _POOL_WORKER.active = True


def _in_thread_pool_worker() -> bool:
    return getattr(_POOL_WORKER, "active", False)


def _shutdown_pool(pool: ThreadPoolExecutor, *, wait: bool = True) -> None:
    # Pool work can reconfigure or shut down the pool that is running it.
    # Let queued work finish without joining from any PyPcre worker thread.
    pool.shutdown(wait=wait and not _in_thread_pool_worker())


def _pool_for_target_locked(
    target: int, default_workers: int,
) -> tuple[ThreadPoolExecutor, ThreadPoolExecutor | None]:
    """Return a pool for *target* while holding ``_THREAD_POOL_LOCK``."""

    global _THREAD_POOL
    global _THREAD_POOL_WORKERS
    global _THREAD_OVERRIDE_POOL

    if target != default_workers:
        current = _THREAD_OVERRIDE_POOL
        if current is not None and current[0] == target:
            return current[1], None
        override = ThreadPoolExecutor(
            max_workers=target, thread_name_prefix=_POOL_NAME,
            initializer=_mark_pool_worker,
        )
        _THREAD_OVERRIDE_POOL = (target, override)
        return override, current[1] if current is not None else None

    if _THREAD_POOL is not None and _THREAD_POOL_WORKERS == target:
        return _THREAD_POOL, None

    old_pool = _THREAD_POOL
    _THREAD_POOL = ThreadPoolExecutor(
        max_workers=target,
        thread_name_prefix=_POOL_NAME,
        initializer=_mark_pool_worker,
    )
    _THREAD_POOL_WORKERS = target
    return _THREAD_POOL, old_pool


def ensure_thread_pool(max_workers: int | None = None) -> ThreadPoolExecutor:
    """Return the shared executor, creating or resizing it if required."""

    # Resolve the (possibly subprocess-backed) CPU probe before taking the
    # process-wide pool lock; probing under the lock would stall every other
    # thread touching the pool behind a fork/exec.
    _performance_cpu_total()
    with _THREAD_POOL_LOCK:
        default_workers = _determine_worker_count(_THREAD_POOL_CONFIG)
        target = default_workers if max_workers is None else _determine_worker_count(max_workers)
        pool, old_pool = _pool_for_target_locked(target, default_workers)

    # Do not wait for old workers while holding the state lock.  In particular,
    # this avoids making executor shutdown depend on callbacks that inspect the
    # pool configuration.
    if old_pool is not None:
        _shutdown_pool(old_pool)
    return pool


@contextmanager
def _thread_pool_submission(
    max_workers: int | None = None,
) -> Iterator[tuple[ThreadPoolExecutor, int]]:
    """Lease the pool state while a caller submits a batch of work.

    The lease is deliberately limited to executor acquisition and submission.
    Waiting for futures while holding the lock could deadlock if user work
    re-enters pool configuration.  Reconfiguration cannot shut down the leased
    executor until the context exits, so every submission is accepted by a live
    executor.
    """

    old_pool: ThreadPoolExecutor | None = None
    _performance_cpu_total()  # probe outside the lock (see ensure_thread_pool)
    try:
        with _THREAD_POOL_LOCK:
            default_workers = _determine_worker_count(_THREAD_POOL_CONFIG)
            target = default_workers if max_workers is None else _determine_worker_count(max_workers)
            pool, old_pool = _pool_for_target_locked(target, default_workers)
            yield pool, target
    finally:
        if old_pool is not None:
            _shutdown_pool(old_pool)


def submit_thread_pool_tasks(
    tasks: list[Callable[[], object]], *, max_workers: int | None = None
) -> tuple[list[Future[object]], int]:
    """Submit *tasks* atomically with respect to pool replacement."""

    futures: list[Future[object]] = []
    try:
        with _thread_pool_submission(max_workers) as (pool, workers):
            for task in tasks:
                futures.append(pool.submit(task))
    except BaseException:
        for future in futures:
            future.cancel()
        raise
    return futures, workers


def _detach_pools_locked() -> tuple[ThreadPoolExecutor, ...]:
    global _THREAD_POOL, _THREAD_POOL_WORKERS, _THREAD_OVERRIDE_POOL

    override = _THREAD_OVERRIDE_POOL[1] if _THREAD_OVERRIDE_POOL is not None else None
    pools = tuple(pool for pool in (_THREAD_POOL, override) if pool is not None)
    _THREAD_POOL = None
    _THREAD_POOL_WORKERS = None
    _THREAD_OVERRIDE_POOL = None
    return pools


def configure_thread_pool(
    *, max_workers: int | None = None, preload: bool = False
) -> int:
    """Set the shared executor size used by :func:`parallel_map`.

    Returns the effective worker count after applying the update.
    With ``preload=True``, create the default executor immediately. Workers
    still start when tasks are submitted.
    """

    global _THREAD_POOL_CONFIG

    workers = _determine_worker_count(max_workers)
    preload = bool(preload)
    pools = ()
    try:
        with _THREAD_POOL_LOCK:
            current_workers = _determine_worker_count(_THREAD_POOL_CONFIG)
            pools = _detach_pools_locked() if workers != current_workers else ()
            _THREAD_POOL_CONFIG = workers
            if preload:
                _, replaced = _pool_for_target_locked(workers, workers)
                if replaced is not None:
                    pools += (replaced,)
    finally:
        for pool in pools:
            _shutdown_pool(pool)

    return workers


def shutdown_thread_pool(*, wait: bool = True) -> None:
    """Dispose of the shared thread pool, draining asynchronously from a worker."""

    with _THREAD_POOL_LOCK:
        pools = _detach_pools_locked()

    for pool in pools:
        _shutdown_pool(pool, wait=wait)


def get_thread_pool_size() -> int:
    """Return the configured worker count, independent of a per-call override."""

    global _THREAD_POOL_CONFIG
    snapshot = _THREAD_POOL_CONFIG
    if snapshot is not None:
        return snapshot

    _performance_cpu_total()  # probe outside the lock (see ensure_thread_pool)
    with _THREAD_POOL_LOCK:
        if _THREAD_POOL_CONFIG is None:
            _THREAD_POOL_CONFIG = _determine_worker_count(None)
        return _THREAD_POOL_CONFIG


def _reset_pool_after_fork() -> None:
    global _THREAD_POOL_LOCK, _THREAD_CONTROL_LOCK, _POOL_WORKER
    _THREAD_POOL_LOCK = threading.RLock()
    _THREAD_CONTROL_LOCK = threading.RLock()
    _POOL_WORKER = threading.local()
    _detach_pools_locked()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_pool_after_fork)


def configure_threads(
    *, enabled: bool | None = None, threshold: int | None = None
) -> bool:
    """Adjust the global threading defaults and/or auto threshold."""

    global _THREAD_CONFIG, _THREADS_DEFAULT, _THREAD_AUTO_THRESHOLD

    if threshold is not None:
        try:
            threshold = operator.index(threshold)
        except TypeError as exc:
            raise TypeError("threshold must be an int") from exc
        if threshold < 0:
            raise ValueError("threshold must be >= 0")

    with _THREAD_POOL_LOCK:
        new_enabled = _THREADS_DEFAULT if enabled is None else bool(enabled)
        new_threshold = _THREAD_AUTO_THRESHOLD if threshold is None else threshold
        config = (new_enabled, new_threshold)
        if config == _THREAD_CONFIG:
            return new_enabled

        _THREADS_DEFAULT = new_enabled
        _THREAD_AUTO_THRESHOLD = new_threshold
        _THREAD_CONFIG = config

    _notify_thread_control()
    return new_enabled


def register_thread_control(callback: Callable[[], None]) -> None:
    """Register a callback for process-wide threading default changes."""

    with _THREAD_CONTROL_LOCK:
        _THREAD_CONTROL_CALLBACKS.add(callback)


def _notify_thread_control() -> None:
    with _THREAD_CONTROL_LOCK:
        callbacks = tuple(_THREAD_CONTROL_CALLBACKS)
    for callback in callbacks:
        callback()


def get_thread_default() -> bool:
    return _THREAD_CONFIG[0]


def get_auto_threshold() -> int:
    return _THREAD_CONFIG[1]


atexit.register(shutdown_thread_pool)


__all__ = [
    "configure_thread_pool",
    "configure_threads",
    "ensure_thread_pool",
    "get_auto_threshold",
    "get_thread_default",
    "get_thread_pool_size",
    "register_thread_control",
    "shutdown_thread_pool",
    "submit_thread_pool_tasks",
    "threading_supported",
]
