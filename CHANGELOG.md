<!--
# SPDX-FileCopyrightText: 2026 ModelCloud.ai
# SPDX-License-Identifier: Apache-2.0
-->

# Changelog

Release history for PyPcre. The newest releases are summarized in the
[README](README.md#latest-news); the full GitHub release history is at
<https://github.com/ModelCloud/PyPcre/releases>.

## 0.9.3

### Builds and documentation

- Document how to build a portable wheel with `PYPCRE_DISABLE_NATIVE_FLAGS=1`
  and `--no-cache-dir` when a shared wheel cache or CI runner may differ from
  the build host's CPU. Host-native compiler flags remain the default for
  source builds; release builds continue to disable them.

## 0.9.0

### API and matching

- Add C ABI v3 pull iterators for streaming non-empty match spans. Iterators
  own the subject snapshot and retain the pattern until exhaustion or a
  match error. The capsule exposes the v1 and v2 functions alongside the new
  iterator functions.
- Align JIT and interpreted matching for execution-time anchors, bounded
  matches, partial results, and CRLF progression. Preserve the original
  matching configuration for `finditer` and capture replay.
- Fix Unicode capture offsets, named replacement references, and binary
  replacement templates on CPython 3.10. Improve compatibility for
  `Match.expand()`, buffer subjects, and integer-like capture selectors.
  `Pattern.flags` reports effective native compile options, including
  supported leading inline settings.
- Keep the extension in CPython's main interpreter. On older supported
  interpreters, a subinterpreter can no longer claim process-global state
  and prevent subsequent imports in the main interpreter.

### Performance and resources

- Release oversized native match allocations and terminal iterator state.
  Defer Python iterator scratch allocation until the first advance. Reuse
  eligible buffer exports and avoid repeated copies and decoding in common
  binary match and substitution paths.
- Reuse configured worker pools in `parallel_map()`, run small batches
  inline, and balance batches that mix large and small inputs. Keep cached
  source compilation independent of per-wrapper threading policy changes,
  and publish shared cache limits to live threads.

### Builds and documentation

- Make source archives reproducible with `SOURCE_DATE_EPOCH` and include the
  PCRE2 and SLJIT license notices in the artifacts. Fix editable wheel tagging,
  honor explicit PCRE2 paths and target `pkg-config`, and keep the ABI header
  in installed distributions.
- Publish Python and native API references, installation guidance, and
  runnable examples in the [PyPcre wiki](https://github.com/ModelCloud/PyPcre/wiki).

## Release history

* 12/11/2026 **[0.8.0](https://github.com/ModelCloud/PyPcre/releases/tag/v0.8.0)** added the C ABI v2 streaming callback and native interpreter fallback when JIT is unavailable.
* 12/10/2026 **[0.7.0](https://github.com/ModelCloud/PyPcre/releases/tag/v0.7.0)** introduced the C ABI v1 and fixed equal-offset caching in `finditer`.
* 11/14/2026 **[0.6.6](https://github.com/ModelCloud/PyPcre/releases/tag/v0.6.6)**: Replayed `Match.lastindex` from the original match call with JIT-stack-exhaustion fallback, bounded long matches and free-threaded detach, bounded named references in `Match.expand`, documented buffer snapshot cost, and hardened the pinned-PCRE2 build. 🛡️🧵
* 10/21/2026 **[0.6.5](https://github.com/ModelCloud/PyPcre/releases/tag/v0.6.5)**: Inlined the generation-validated module hot lookup for faster module-level `match`, `search`, `fullmatch`, `findall`, and `finditer`, while preserving legacy-backend, cache, thread-default, and free-threaded fallbacks. 🚀⚡🧵
* 10/20/2026 **[0.6.4](https://github.com/ModelCloud/PyPcre/releases/tag/v0.6.4)**: Fixed free-threaded races in `Match.lastindex` replay and PCRE2 version initialization, reduced Python dispatch overhead across module-level and compiled-pattern `match`, `search`, `fullmatch`, `findall`, `finditer`, `split`, `sub`, and `subn` hot paths, added generation-validated module caches and exact literal-capture substitution paths, and prevented native Windows MSVC builds from inheriting MinGW `pkg-config` flags. CI now uses interpreter-scoped pip/pytest bootstraps and the matching FreeBSD Python pip package. 🛡️🧵🚀⚡🪟🐧
* 10/20/2026 **[0.6.3](https://github.com/ModelCloud/PyPcre/releases/tag/v0.6.3)**: Hardened GIL=0 initialization and match access, and accelerated API hot paths. 🧵⚡
* 08/25/2026 **[0.6.2](https://github.com/ModelCloud/PyPcre/releases/tag/v0.6.2)**: Hardened packaging metadata and fixed FreeBSD/WSL CI failures on PCRE2 10.42 runtimes, including legacy replacement-template and JIT-fallback compatibility. 🛠️🐧🪟
* 08/25/2026 **[0.6.1](https://github.com/ModelCloud/PyPcre/releases/tag/v0.6.1)**: Workaround for PCRE2 10.46/10.47 JIT start-optimization regressions, new verifying clobber suite, second memory/thread-safety sweep, Python 3.15 `sre_parse` removal compatibility, aligned `Pattern` `pos`/`endpos` signatures, and `setuptools` metadata fixes. 🛡️🧵🐍
* 08/09/2026 **[0.6.0](https://github.com/ModelCloud/PyPcre/releases/tag/v0.6.0)**: `findall`, `finditer`, `sub`/`subn`, `split`, and `match`/`search`/`fullmatch` hot-path speedups up to **46x** vs `stdlib.re` and **48x** vs `regex`, with free-threaded `findall` reaching **13.8x** on 8 threads. 🚀⚡
* 07/27/2026 [0.5.0](https://github.com/ModelCloud/PyPcre/releases/tag/v0.5.0): Zero-copy buffer-protocol subject support (`mmap.mmap`, `bytearray`, `array.array`) with UTF-8 validation and GIL=0-safe memory pinning. 🗂️⚡
* 07/24/2026 [0.4.0](https://github.com/ModelCloud/PyPcre/releases/tag/v0.4.0): C extension hardening (memory/pointer safety, bounds checks, atomic allocator init), GIL=0 safety verified, vectorized UTF-8 index/offset conversion, GIL-release threshold for small calls, C `findall` implementation, and README competitor benchmarks. 🛡️⚡
* 04/13/2026 [0.3.0](https://github.com/ModelCloud/PyPcre/releases/tag/v0.3.0): Lower-overhead public `Match` objects, faster hot-path `match()` / `search()` / `fullmatch()` / `findall()`, and tighter free-threaded execution. ⚡
* 03/22/2026 [0.2.15](https://github.com/ModelCloud/PyPcre/releases/tag/v0.2.15): Python 3.15 `re` compatibility (`prefixmatch`, `NOFLAG`) ✅
* 03/21/2026 [0.2.14](https://github.com/ModelCloud/PyPcre/releases/tag/v0.2.14): Python 3.14 compatibility 🐍
* 03/02/2026 [0.2.11](https://github.com/ModelCloud/PyPcre/releases/tag/v0.2.11): Auto-detect `Visual Studio` in Windows environments during install and compile. 🪟
* 02/24/2026 [0.2.10](https://github.com/ModelCloud/PyPcre/releases/tag/v0.2.10): Allow a `Visual Studio` (VS) compiler version check override via an environment variable. 🧰
* 12/15/2025 [0.2.8](https://github.com/ModelCloud/PyPcre/releases/tag/v0.2.8): Fixed multi-arch Linux OS compatibility when both x86_64 and i386 `pcre2` libraries are installed. 🐧
* 10/20/2025 [0.2.4](https://github.com/ModelCloud/PyPcre/releases/tag/v0.2.4): Removed the dependency on a system `python3-dev` package. `Python.h` will be downloaded optimistically from python.org when needed. 📦
* 10/12/2025 [0.2.3](https://github.com/ModelCloud/PyPcre/releases/tag/v0.2.3): 🤗 Full `GIL=0` compliance for Python >= 3.13T. Reduced cache thread contention. Improved performance across all APIs. Expanded CI test coverage. FreeBSD, Solaris, and Windows compatibility validated.
* 10/09/2025 [0.1.0](https://github.com/ModelCloud/PyPcre/releases/tag/v0.1.0): 🎉 First release. Thread-safe, with auto JIT, auto pattern caching, and optimistic linking to the system library for fast installs.
