<!--
# SPDX-FileCopyrightText: 2025 ModelCloud.ai
# SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
# SPDX-License-Identifier: Apache-2.0
# Contact: qubitium@modelcloud.ai, x.com/qubitium
-->
<div align="center">
  <img src="https://raw.githubusercontent.com/ModelCloud/PyPcre/main/docs/assets/pypcre-banner.webp" alt="PyPcre — Fast Python regex">
</div>
<h1 align="center">PyPcre (Python PCRE2 Binding) 🧬</h1>

<p align=center>
Fast, free-threaded Python bindings for `PCRE2` with a stable `stdlib.re`-compatible API. ⚡
</p>

<p align="center">
    <a href="https://github.com/ModelCloud/PyPcre/releases" style="text-decoration:none;"><img alt="GitHub release" src="https://img.shields.io/github/release/ModelCloud/PyPcre.svg"></a>
    <a href="https://pypi.org/project/PyPcre/" style="text-decoration:none;"><img alt="PyPI - Version" src="https://img.shields.io/pypi/v/PyPcre"></a>
    <a href="https://pepy.tech/projects/PyPcre" style="text-decoration:none;"><img src="https://static.pepy.tech/badge/PyPcre" alt="PyPI Downloads"></a>
    <a href="https://github.com/ModelCloud/PyPcre/blob/main/LICENSE"><img src="https://img.shields.io/pypi/l/PyPcre"></a>
    <a href="https://huggingface.co/modelcloud/"><img src="https://img.shields.io/badge/🤗%20Hugging%20Face-ModelCloud-%23ff8811.svg"></a>
</p>



## Latest News
* [0.9.0 notes](https://github.com/ModelCloud/PyPcre/blob/main/CHANGELOG.md#090) cover C ABI v3 pull iterators and changes to matching, resource use, and packaging.
* 12/11/2026 **[0.8.0](https://github.com/ModelCloud/PyPcre/releases/tag/v0.8.0)**: The C ABI now falls back to interpreted matching when JIT is unavailable, caches host JIT capability and logs one fallback warning, and adds a streaming match callback for native consumers. 🧬⚡
* 12/10/2026 **[0.7.0](https://github.com/ModelCloud/PyPcre/releases/tag/v0.7.0)**: Added a stable C ABI for native consumers and fixed `finditer` byte/index caching on equal offsets. 🧬🔧
* Older releases are in [CHANGELOG.md](https://github.com/ModelCloud/PyPcre/blob/main/CHANGELOG.md).

## Why PyPcre ⚡

PyPcre pairs Python's familiar `re`-compatible API with the real `PCRE2` engine. You keep the ergonomics of the standard library while gaining a more capable regex engine, optional JIT, explicit threading support, and a binding designed and tested for free-threaded Python. 🧠⚡

### Big Wins 🏆

- 🧬 **Full power of PCRE2**: PyPcre uses the real `PCRE2` engine, so you get native compile options, semantics, JIT, and upstream tuning.
- 🔥 **More expressive regex syntax**: `PCRE2` supports constructs beyond stdlib `re`, including branch-reset groups `(?|...)`, richer lookarounds, and backtracking control verbs like `(*SKIP)(*FAIL)`. Python's `re` also supports atomic groups and possessive quantifiers starting in Python 3.11.
- 🧵 **Thread-safe into `nogil`**: PyPcre is built for `PYTHON_GIL=0`, with CI coverage and `parallel_map()` for multi-subject fan-out.
- ⚡ **Fast on real workloads**: `PCRE2` JIT plus cached compiled patterns lets PyPcre match or beat `re` and `regex` on many common scans, especially multiline searches, lookaround-heavy patterns, and free-threaded execution.
- 🛡️ **Safer operational story**: Source builds that link to shared system `libpcre2-8` inherit updates from the OS. Bundled wheels receive PCRE2 fixes through PyPcre wheel updates.
- ✅ **Validated thoroughly**: the project runs API, fuzz, concurrency, and memory-safety tests.

### Quick Comparison 🥊

| Area | PyPcre | `stdlib.re` | `regex` |
| --- | --- | --- | --- |
| Engine | Full `PCRE2` ✅ | CPython stdlib engine | Separate engine, not `PCRE2` |
| `PCRE2` syntax and flags | Full access ✅ | No | No |
| Syntax power | Very rich ✅ | More limited | Rich, but different from `PCRE2` |
| JIT execution | `PCRE2` JIT ✅ | No | No |
| `re`-compatible API surface | Stable and familiar ✅ | Native | Similar, but not the main goal |
| Free-threaded support | Built and tested for `PYTHON_GIL=0` ✅ | Supported on free-threaded CPython | No built-in subject fan-out layer |
| Built-in threaded subject fan-out | `parallel_map()` ✅ | No | No |
| System library updates | System-linked builds inherit OS updates | N/A | N/A |

### Benchmark Highlights 🏁

The tables below summarize representative public workloads. Lower is better.

#### Fan-out and API speedups

Both interpreter runs used the same scheduler policy. The host reports 12
performance logical CPUs and 4 efficiency logical CPUs; macOS does not provide
an unprivileged hard per-process CPU mask, so these measurements record the
topology rather than claiming hard CPU affinity.

| Workload | Python 3.10 | Python 3.14t/GIL=0 |
| --- | ---: | ---: |
| `parallel_map(search)`, 16 × 1 MiB subjects, 12 workers | **8.57x** | **7.85x** |
| `parallel_map(findall)`, 48 × 1 MiB subjects, 12 workers | **11.51x** | **11.25x** |
| No-op `escape("literal")` | **5.0x** | **3.6x** |
| No-op `escape(b"literal")` | **6.9x** | **6.5x** |
| Bound literal `sub(..., count=1)` | **4.7x** | **4.3x** |
| Bound numeric-reference `sub(..., count=1)` | **4.3x** | **4.1x** |
| Bound explicit-reference `sub(..., count=1)` | **4.6x** | **4.3x** |
| Bound named-reference `sub(..., count=1)` | **4.2x** | **4.3x** |
| Bound numeric-reference `sub(..., count=2)` | **4.6x** | **4.2x** |
| Bound numeric-reference `sub(..., count=4)` | **6.0x** | **5.1x** |
| Bound numeric-reference `sub(..., count=8)` | **8.6x** | **6.1x** |
| Cached compile with `re.I` | **6.7x** | **6.9x** |
| Cached compile with `re.I|re.M|re.S|re.X` | **6.2x** | **6.4x** |
| First-read `lastindex` cost, sole capture | **11.8x** | **8.2x** |
| Deprecated `template()` compatibility call | **6.2x** | **1.1x** |
| Literal-capture `findall`, 100 matches | **5.0x** | **6.2x** |
| Literal-capture `findall`, 500 matches | **7.0x** | **8.4x** |
| Two literal captures `findall`, 100 matches | **7.5x** | **10.8x** |
| Two literal captures `findall`, 500 matches | **13.5x** | **18.3x** |
| Eight literal captures `findall`, 500 matches | **24.5x** | **29.4x** |
| Three literal captures `split`, 500 captures | **4.5x** | **6.5x** |
| Eight literal captures `split`, 500 captures | **6.6x** | **9.0x** |
| Literal-capture `split`, 100 captures | **2.6x** | **3.5x** |
| Literal-capture `split`, 2,000 captures | **3.1x** | **3.8x** |
| Bound one-character literal `Pattern.split` | **2.1x** | **1.7x** |
| Bound backreference `sub` hot path | **1.38 μs** | **1.14 μs** |
| One-match numeric-reference `Pattern.sub` | **0.45 μs** | **0.34 μs** |
| One-match explicit-reference `Pattern.sub` | **0.45 μs** | **0.31 μs** |
| One-match named-reference `Pattern.sub` | **0.46 μs** | **0.33 μs** |
| Repeated call-local `Match.groups()` | **~0.05 μs** | **~0.05 μs** |
| Call-local `Match.expand(r"[\\1]")` | **0.07 μs** | **0.07 μs** |
| Call-local `Match.expand(r"[\\g<1>]")` | **0.11 μs** | **0.08 μs** |
| Call-local `Match.expand(r"[\\g<word>]")` | **0.13 μs** | **0.11 μs** |
| Call-local two-name `Match.expand` | **0.18 μs** | **0.15 μs** |
| Call-local three-name `Match.expand` | **0.23 μs** | **0.20 μs** |
| Call-local eight-name `Match.expand` | **0.44 μs** | **0.39 μs** |
| Literal-backslash + named `Match.expand` | **0.12 μs** | **0.10 μs** |
| Named + backslash-suffix `Match.expand` | **0.16 μs** | **0.13 μs** |
| Repeated default `compile("(x)")` | **0.49 μs** | **0.38 μs** |
| Repeated integer-flagged `compile("x", CASELESS)` | **1.16 μs** | **0.81 μs** |

The parallel figures are serial-to-parallel speedups. The harness checks
match values and input order before timing. It reports whether the API ran
inline or submitted work, the pool capacity and task count, and the active
PCRE2 and GIL modes. Use `--jit on` or `--jit off` for explicit engine
comparisons. Both interpreters used the same
scheduler policy on the Apple host. With PyPcre installed, run the
[parallel harness](https://github.com/ModelCloud/PyPcre/blob/main/benchmarks/parallel_map_hotpath.py) from the checkout:

```bash
PYPCRE_PARALLEL_SUBJECTS=16 python benchmarks/parallel_map_hotpath.py --method search
PYPCRE_PARALLEL_SUBJECTS=48 python benchmarks/parallel_map_hotpath.py --method findall
```

#### `findall` — large multiline and lookaround workloads

Measured on macOS arm64 with CPython 3.14.10, PCRE2 10.46 JIT, and
`regex` 2026.12.10. Each value is the minimum of seven runs with compiled
patterns. [The harness](https://github.com/ModelCloud/PyPcre/blob/main/benchmarks/competitor_bench.py) checks result counts
before timing. The multiline fixtures contain 100,000 records each, with
50,000 matching log lines and 100,000 matching names.

| Workload | PyPcre (ms) | `re` (ms) | `regex` (ms) | PyPcre edge |
| --- | ---: | ---: | ---: | --- |
| Extract `WARN` / `ERROR` lines (multiline) | `5.337` | `19.092` | `21.052` | **3.6x** vs `re`, **3.9x** vs `regex` |
| Per-line full-name extraction (multiline) | `3.607` | `12.451` | `9.827` | **3.5x** vs `re`, **2.7x** vs `regex` |
| Lookbehind + negative-lookahead tokens | `1.884` | `5.726` | `6.966` | **3.0x** vs `re`, **3.7x** vs `regex` |

Patterns used:

```python
# Compile the first two patterns with the multiline flag.
logs = r"^(?:WARN|ERROR).*?$"
names = r"^[A-Z][a-z]+ [A-Z][a-z]+"
tokens = r"(?:(?<=foo)bar|baz)(?!qux)"
```

#### `finditer` — same workloads

Measured with the same interpreter and library versions. The
[finditer harness](https://github.com/ModelCloud/PyPcre/blob/main/benchmarks/finditer_bench.py) materializes the full iterator
during each measurement. The Unicode property workload is available for
PyPcre and `regex`.

| Workload | PyPcre (ms) | `re` (ms) | `regex` (ms) | PyPcre edge |
| --- | ---: | ---: | ---: | --- |
| Extract `WARN` / `ERROR` lines | `6.930` | `20.134` | `20.642` | **2.9x** vs `re`, **3.0x** vs `regex` |
| Per-line full-name extraction | `8.640` | `15.921` | `10.909` | **1.8x** vs `re`, **1.3x** vs `regex` |
| Lookbehind + negative lookahead | `5.575` | `8.377` | `8.147` | **1.5x** vs `re`, **1.5x** vs `regex` |
| Unicode word/space scan | `3.618` | — | `6.197` | **1.7x** vs `regex` |

#### `sub` — high-volume replacement workloads

Measured on Python 3.10.11 arm64 with compiled-pattern reuse and JIT enabled.
Each value is the median of three batches, using the fastest of seven runs in
each batch. The benchmark replaces 100,000 space-separated tokens.

A reproducible version lives in [`benchmarks/sub_bench.py`](https://github.com/ModelCloud/PyPcre/blob/main/benchmarks/sub_bench.py).

| Workload | PyPcre (ms) | `re` (ms) | `regex` (ms) | PyPcre edge |
| --- | ---: | ---: | ---: | --- |
| Literal replacement (`\w+` → `[X]`) | `3.127` | `6.489` | `9.992` | **2.1x** vs `re`, **3.2x** vs `regex` |
| Single numeric backref (`(w)\d+` → `[\1]`) | `4.003` | `30.098` | `12.481` | **7.5x** vs `re`, **3.1x** vs `regex` |
| Two numeric backrefs (`(w)(\d+)` → `\2-\1`) | `9.940` | `35.052` | `16.201` | **3.5x** vs `re`, **1.6x** vs `regex` |
| Named backref (`(?P<g>\w+)` → `<\g<g>>`) | `9.765` | `32.434` | `15.216` | **3.3x** vs `re`, **1.6x** vs `regex` |

#### `split` — high-volume delimiter workloads

Measured on Python 3.10.11 arm64 with compiled-pattern reuse and JIT enabled.
Each value is the median of three batches, using the fastest of seven runs in
each batch. The benchmark splits 100,000 space-separated tokens.

A reproducible version lives in [`benchmarks/split_bench.py`](https://github.com/ModelCloud/PyPcre/blob/main/benchmarks/split_bench.py).

| Workload | PyPcre (ms) | `re` (ms) | `regex` (ms) | PyPcre edge |
| --- | ---: | ---: | ---: | --- |
| Delimiter no group (`\s+`) | `3.349` | `8.013` | `9.913` | **2.4x** vs `re`, **3.0x** vs `regex` |
| Delimiter with group (`(\s+)`) | `5.080` | `9.142` | `12.374` | **1.8x** vs `re`, **2.4x** vs `regex` |
| Single char (` `) | `1.484` | `1.666` | `6.963` | **1.1x** vs `re`, **4.7x** vs `regex` |
| Single char with group (`( )`) | `1.772` | `4.203` | `8.875` | **2.4x** vs `re`, **5.0x** vs `regex` |
| Empty pattern (`''`) | `35.736` | `18.386` | `35.801` | **0.5x** vs `re`, parity vs `regex` |

### Free-Threaded Benchmark Highlights 🧵

Measured on macOS arm64 with free-threaded CPython 3.14.10, PCRE2 10.46 JIT,
and `regex` 2026.12.10. The [free-threaded harness](https://github.com/ModelCloud/PyPcre/blob/main/benchmarks/free_threaded_bench.py)
splits each workload at line boundaries and runs it in an eight-worker
executor. Values are the minimum of seven runs, including executor startup.
The harness checks that the GIL is disabled after importing the benchmarked
engines.

| Workload | PyPcre (ms) | `re` (ms) | `regex` (ms) | PyPcre edge |
| --- | ---: | ---: | ---: | --- |
| Extract `WARN` / `ERROR` lines (`findall`) | `1.802` | `3.711` | `3.954` | **2.1x** vs `re`, **2.2x** vs `regex` |
| Per-line full-name extraction (`findall`) | `2.029` | `3.151` | `4.695` | **1.6x** vs `re`, **2.3x** vs `regex` |

## Installation 📦

```bash
pip install PyPcre
```

PyPcre requires CPython 3.10 or later and loads in the main interpreter.
PyPcre 0.8.0 provides C ABI v2. PyPcre 0.9.0 provides C ABI v3.
PyPI publishes source distributions. Source builds use the system `libpcre2-8`
by default when available. The [Release workflow](https://github.com/ModelCloud/PyPcre/actions/workflows/release.yml)
provides built wheels as workflow artifacts. Its Linux x86_64 and macOS wheels
include a pinned PCRE2 library. See [Building](https://github.com/ModelCloud/PyPcre#building)
for manual build details.

Run the Release workflow manually with `upload_pypi=false` to build and test
the source distribution and download it as a workflow artifact.

## Platform Support (Validated) ✅

`Linux`, `macOS`, `Windows`, `WSL`, `FreeBSD`


## Usage 🛠️

If you already use the standard library `re`, migration is often just an import swap:

```python
import pcre as re
```

The high-level API stays close to the standard library, so most existing `re` code can move over with little or no rewriting.

### Quick start 🚀

```python
from pcre import compile, findall, match, search, Flag

if match(r"(?P<word>\w+)", "hello world"):
    print("found word")

pattern = compile(rb"\d+", flags=Flag.MULTILINE)
numbers = pattern.findall(b"line 1\nline 22")
```

### API Overview 🧭

- Module helpers: `prefixmatch`, `match`, `search`, `fullmatch`, `finditer`,
  `findall`, `split`, `sub`, `subn`, `compile`, `escape`, `purge`,
  `template`, `parallel_map`, `configure`, `configure_match_limits`,
  `configure_threads`,
  `configure_thread_pool`, `shutdown_thread_pool`, `set_cache_limit`,
  `get_cache_limit`, and `clear_cache`.
- `compile()` returns a `Pattern` object with the familiar matching helpers
  plus `split()`, `sub()`, and `subn()`.
- `Pattern` exposes `.pattern`, `.flags`, `.jit`, `.groupindex`, and `.groups`
  for introspection.
- `Match` objects expose the usual `group()`, `groups()`, `groupdict()`,
  `start()`, `end()`, `span()`, and `expand()` methods, along with `.re`,
  `.string`, `.pos`, `.endpos`, `.lastindex`, `.lastgroup`, and `.regs`.
  A `finditer()` iterator acquires native match state on its first match attempt
  and releases that state and its subject when exhausted.
  A terminal matching error ends the iterator and earlier matches remain usable.
- Flags are available through `pcre.Flag` and familiar aliases such as
  `IGNORECASE`, `MULTILINE`, `DOTALL`, `VERBOSE`, `ASCII`, `UNICODE`, and
  `NOFLAG`. PCRE2's multiline caret skips the empty line after a final
  newline. Add `Flag.ALT_CIRCUMFLEX` to match that line as Python's
  `re.MULTILINE` does. For example,
  `pcre.sub("^", ">", "x\n", flags=pcre.M | pcre.Flag.ALT_CIRCUMFLEX)`
  returns `">x\n>"`. The option also works with inline `(?m)`.
- Errors are raised as `pcre.PcreError`; `error` and `PatternError` are kept as
  compatibility aliases.
  Engine errors include a numeric `code`, a symbolic `macro` for known
  errors, and `error_code` for the corresponding enum member when available.
  Python-side failures without an engine code report `error_code is None`.
  A compile error's `offset` is a byte offset in the pattern passed to PCRE2.
  Text uses UTF-8 bytes, and enabled Unicode escape translation can change
  the pattern before compilation.
- Contiguous buffer-protocol subjects (`mmap.mmap`, `bytearray`, `array.array`,
  `memoryview`) are matched over their raw bytes, including multi-byte array
  elements. For matching directly against these buffers, `Match.string`
  returns the original subject and capture bytes remain stable.
  Substitution callbacks also see the original subject in `Match.string`.
  They can return `None` to delete a match or a contiguous buffer to replace
  a bytes match. Match and find operations can retain the immutable storage
  behind contiguous views backed by exact `bytes`. Other
  buffers are snapshotted before matching, including read-only views of
  mutable storage. Searching a 200 MB `mmap` therefore allocates a 200 MB copy
  per call. For very large mapped inputs, match over slices or chunks.

### Native C ABI 🧬

Native consumers that need PCRE2-speed matching without the Python object
layer can load the `_abi` attribute of the `pcre_ext_c` extension module.
The capsule's internal name is `pypcre._abi`. It exposes compile, free,
next-match, and capture-count operations that are safe to call with the GIL
released. Patterns are immutable. Borrowed scans use thread-local scratch
space and pull iterators own their match state. The ABI uses
the PCRE2 interpreter when JIT support or a JIT stack is unavailable. PyPcre
checks host JIT capability once per process, shares the result between the
Python API and the C ABI, and logs one warning to stderr if the host check
fails.

```c
#include <Python.h>
#include "pcre/include/pypcre_abi.h"

static const PyPcreApi *
load_pypcre_api(void)
{
    PyObject *module = PyImport_ImportModule("pcre_ext_c");
    if (module == NULL)
        return NULL;
    PyObject *capsule = PyObject_GetAttrString(module, "_abi");
    Py_DECREF(module);
    if (capsule == NULL)
        return NULL;
    const PyPcreApi *api = PyCapsule_GetPointer(capsule, PYPCRE_ABI_CAPSULE);
    Py_DECREF(capsule);
    if (api != NULL && api->version != PYPCRE_ABI_VERSION) {
        PyErr_Format(PyExc_ImportError, "expected PyPcre ABI %d, got %d",
                     PYPCRE_ABI_VERSION, api->version);
        return NULL;
    }
    return api;
}
```

Call `load_pypcre_api()` with a thread state attached to the main interpreter
and propagate its Python exception if it returns `NULL`. The wheel installs
the header under the directory containing the `pcre_ext_c` extension. Find it with
`python -c 'import pathlib, pcre_ext_c; print(pathlib.Path(pcre_ext_c.__file__).resolve().parent)'`
and add it to the compiler's include path.
The [standalone C example](https://github.com/ModelCloud/PyPcre/wiki/Native-C-Example)
uses the selected interpreter's linker configuration and adapts to ABI versions
1, 2, and 3.

Patterns compile with `PCRE2_UTF`, and the JIT match entry point performs no
UTF validity check of its own. The ABI validates the subject, so bytes that are
not valid UTF-8 (truncated, overlong, surrogate, or above U+10FFFF) or a start
offset inside a multi-byte character make `next_match` and `for_each_match`
return `-1` instead of reading past the subject. `for_each_match` validates
once per call and is the right choice for scanning a large subject; compile
with `PCRE2_MATCH_INVALID_UTF` for tolerant matching of arbitrary bytes.

### Common examples 🧪

🧪 Compiled patterns:

```python
from pcre import compile, Flag

pattern = compile(r"User: (?P<name>[A-Za-z]+)", flags=Flag.CASELESS)
match = pattern.search("User: alice")
print(match.group("name"))  # alice
```

🔁 Substitution:

```python
from pcre import sub

result = sub(r"\d+", "#", "room 101")
print(result)  # room #
```

🗂️ Bytes:

```python
from pcre import compile

pattern = compile(br"\w+")
print(pattern.findall(b"ab cd"))  # [b'ab', b'cd']
```

### Stdlib `re` compatibility 🔁

- Module-level helpers and the `Pattern` class follow the same call shapes as
  the standard library `re` module, including `pos`, `endpos`, and `flags`
  behavior. Bounds must fit a platform-sized signed integer. After clamping
  bounds to the subject, PyPcre returns None for a reversed range even for a
  zero-width prefix match.
- Python 3.15's `prefixmatch()` alias is available at both the module level
  and on compiled `Pattern` objects, and `re.NOFLAG` is re-exported as the
  zero-value compatibility alias.
- `Pattern` mirrors `re.Pattern` attributes like `.pattern`, `.groupindex`,
  and `.groups`, while `Match` objects surface the familiar `.re`, `.string`,
  `.pos`, `.endpos`, `.lastindex`, `.lastgroup`, `.regs`, and `.expand()` API.
  Capture accessors accept group names and numbers, including objects with
  `__index__`. For patterns using PCRE2's early-success verb `(*ACCEPT)`,
  `.lastindex` and `.lastgroup` are best-effort. Captured values and spans
  still reflect the match.
  Shallow and deep copies of a compiled pattern share its native program
  and preserve an independent threading policy.
- Substitution helpers enforce the same type rules as the standard library
  `re` module: string patterns require string replacements, byte patterns
  require bytes-like replacements, and callable replacements receive the
  wrapped `Match`. Counts in `split()`, `sub()`, and `subn()` must fit a
  platform-sized signed integer.
- `compile()` accepts native `Flag` values as well as compatible
  `re.RegexFlag` members from the standard library. Supported stdlib flags
  map 1:1 to PCRE2 options (`IGNORECASE→CASELESS`, `MULTILINE→MULTILINE`,
  `DOTALL→DOTALL`, `VERBOSE→EXTENDED`); passing unsupported stdlib flags
  raises a compatibility `ValueError` to prevent silent divergences.
  Pass an iterable such as `flags=[pcre.I, re.MULTILINE]` when combining
  PyPcre and stdlib flags. Their numeric values overlap.
  PyPcre accepts `re.UNICODE` as a no-op on text, bytes, and already
  compiled patterns. Use `Flag.UTF` to enable UTF-8 mode on byte patterns.
- `pcre.escape()` follows stdlib `re.escape` behavior for byte and text patterns.
- String patterns enable Unicode behavior by default. Byte patterns do not.

### `regex` package compatibility 🔄

The [`regex`](https://pypi.org/project/regex/) package interprets
`\uXXXX` and `\UXXXXXXXX` escapes as UTF-8 code points, while PCRE2 expects
hexadecimal escapes to use the `\x{...}` form. Enable `Flag.COMPAT_UNICODE_ESCAPE` to
translate those escapes automatically when compiling patterns. Escapes inside
`\Q...\E` literal text and extended-mode comments retain their original spelling.
With `Flag.ALT_BSUX`, the translator emits octal escapes because that option
changes the meaning of braced hexadecimal escapes.

```python
from pcre import compile, Flag

pattern = compile(r"\U0001F600", flags=Flag.COMPAT_UNICODE_ESCAPE)
assert pattern.pattern == r"\x{0001F600}"
assert pattern.fullmatch("😀")
```

Set the default behavior globally with `pcre.configure(compat_regex=True)`
so that subsequent calls to `compile()` and the module-level helpers apply
the conversion without repeating the flag.

### Common issues ⚠️

- Unsupported stdlib flags such as `re.DEBUG`, `re.LOCALE`, and `re.ASCII`
  raise `ValueError`. For ASCII character shorthands such as `\w`, use
  `pcre.ASCII` or `Flag.NO_UCP`. Text still matches Unicode code points and
  uses Unicode case folding with `pcre.IGNORECASE`. With
  `pcre.ASCII | pcre.IGNORECASE`, `[a-z]` can match the Kelvin sign (K).
  Use bytes patterns and subjects for byte-oriented matching. Text patterns
  accept only ASCII subjects when effective UTF mode is disabled.
  `Flag.NO_UTF` suppresses the default, and an explicit `Flag.UTF` or
  `(*UTF)` directive can still enable UTF mode.
  [PCRE2 Unicode case equivalence](https://www.pcre.org/current/doc/html/pcre2unicode.html)
- Replacement types must match the subject type: text patterns use `str`
  replacements, while byte patterns use bytes-like replacements.
- If you are porting patterns from the third-party `regex` package, check
  `\u` and `\U` escapes first. That is the most common compatibility gap.
- Most users do not need to tune caching, JIT, or threading. The defaults are
  intended to work well out of the box.

### Optional runtime controls 🎛️

- ⚙️ `pcre.configure(jit=False)` disables JIT globally. `Flag.JIT` and
  `Flag.NO_JIT` let you override that per pattern. When JIT is unavailable,
  default compilation falls back to interpreted matching and emits one warning
  per process on the first fallback. An explicit `Flag.JIT` request raises
  `PcreError` if the host cannot provide JIT. On a JIT-capable host,
  the PCRE2 inline directive `(*NO_JIT)` takes precedence over
  `Flag.JIT` and the resulting pattern reports `.jit == False`.
- 🧹 `pcre.set_cache_limit()`, `pcre.get_cache_limit()`, and `pcre.clear_cache()`
  control every high-level compile/template helper cache in the active context.
  The limit accepts nonnegative integers and objects implementing `__index__`.
  Zero disables these caches, and `None` uses the 256-entry hard ceiling.
  Reapplying the same effective limit preserves warmed caches.
  High-level cache entries never cross
  thread scope in the default thread-local strategy; a clear invalidates live
  workers' high-level helper caches on their next cache-backed call. Backend
  scratch buffers remain thread-scoped and are released when that thread exits.
  The matching cache discards native match data larger than 1 MiB, including
  interpreter frames. Paused `finditer()` iterators release oversized
  interpreter frames after yielding a match, and exhausted iterators release
  their remaining match state.
  Oversized patterns and templates are not retained.
- `pcre.cache_strategy()` reports the cache strategy chosen at import.
  PyPcre defaults to `"thread-local"`. Set `PYPCRE_CACHE_PATTERN_GLOBAL=1`
  before importing PyPcre to share the compiled pattern cache across threads.
- 🛑 `pcre.configure_match_limits(match_limit=..., depth_limit=..., heap_limit=...)`
  sets the process-wide defaults for Python matching. `match_limit` applies
  to interpreted and JIT matches. `depth_limit` and `heap_limit` (in KiB)
  apply to interpreted matches, including interpreter retries after a JIT
  fallback. JIT uses its own stack limit. A match exceeding an applicable
  limit raises `PcreError`. A value of `0` restores the PCRE2 build default. PCRE2
  counts the match limit per start position, so a search over `n` characters
  can still take up to `n × match_limit` steps. Each `finditer()` iterator
  keeps the limits in effect at creation. Configuration updates apply to
  subsequent matching calls and newly created iterators.
- 🧵 `pcre.configure_threads()`, `pcre.configure_thread_pool()`,
  `shutdown_thread_pool()`, `Flag.THREADS`, and `Flag.NO_THREADS` are available
  to configure threaded execution.
  `pcre.parallel_map(r"\w+", ["one", "two"], method="findall", flags=pcre.Flag.THREADS)`
  returns `[["one"], ["two"]]`. Use `configure_threads(enabled=True)` before
  compiling a pattern to enable automatic threading for it. A pattern
  compiled with `Flag.NO_THREADS` raises
  `RuntimeError` from `parallel_map()`. To scan inline, use a loop over
  ordinary bound lookups such as `[pattern.search(item) for item in subjects]`.
  Passing `Flag.THREADS` or `Flag.NO_THREADS` to `compile()` with an existing
  pattern changes that wrapper's policy. The automatic threshold
  counts characters for text and bytes for buffer subjects. It accepts
  nonnegative integers and objects implementing `__index__`. A
  `parallel_map(max_workers=...)` override applies to that call. Its worker
  count accepts integers and objects implementing `__index__`. PyPcre retains
  the default executor and at most one executor for a different override size.
  Reapplying the same effective configuration keeps both executors warm. Calls
  from a PyPcre worker retire executors without waiting for queued work to finish.
  A nested map called from a PyPcre worker runs inline on that worker.
  On a batch failure, pending chunks are canceled and running chunks finish.
  Tiny batches of built-in text or bytes and canonical lookups with one
  effective worker run inline, including lookups of supported buffer subjects.
  Tiny explicitly threaded batches of built-in strings, bytes, bytearrays, and
  memoryviews also run inline. The size estimate uses bytes for binary buffers.
  Workers use the same literal `findall` specializations as single calls and
  distribute heavily mixed document sizes across the batch's tasks, including
  supported buffers and calls with explicit integer bounds.
  Forked children create their own executor on first use.

## Native ABI iteration

The C header in `pcre/include/pypcre_abi.h` exposes match iteration without
holding the GIL. ABI v2 `for_each_match` works on a caller-owned subject that
stays unchanged until the callback loop returns. The callback runs on the
calling thread in its current GIL state. ABI v3 in PyPcre 0.9.0 adds
`iterator_create`,
`iterator_next`, and `iterator_free` for pull-based iteration. The iterator
copies the subject, retains the pattern, and can reuse validation of a valid
UTF-8 snapshot. A tolerant scan of invalid UTF can require further validation.
A caller can release its subject and pattern after creating the iterator.
The iterator allocates matching state on the first pull and releases oversized
match data between pulls. Exhaustion or a match error releases the snapshot
and remaining matching state before the caller frees the handle. Separate
iterators can run concurrently.

Lengths and match spans count bytes. Normal `next_match` callers supply valid
UTF-8 data and start at a character boundary because the JIT fast path relies
on those conditions. See the [native C ABI reference](https://github.com/ModelCloud/PyPcre/wiki/Native-C-ABI).

## Documentation 📚

- Installation, usage, and integration guides are available in the [PyPcre wiki](https://github.com/ModelCloud/PyPcre/wiki).
- Find module functions, compiled patterns, and match attributes in the [Python API reference](https://github.com/ModelCloud/PyPcre/wiki/Python-API).
- [`lastindex` replay and JIT stack fallback](https://github.com/ModelCloud/PyPcre/blob/main/docs/lastindex-and-jit-stack.md) —
  how `Match.lastindex`/`lastgroup` are reconstructed, why the replay must use
  the original start offset and options, and how an exhausted JIT stack falls
  back to the interpreter instead of raising.

## Building

Set `SOURCE_DATE_EPOCH` to a fixed Unix timestamp when building a reproducible
source archive with `python -m build --sdist`.

Source builds add host-native compiler flags (`-march=native` and
`-mtune=native`) by default to tune for the build machine. The resulting
wheel is host-specific. To build a portable wheel that can be reused across
machines with different CPU features, including shared pip caches in CI, set
`PYPCRE_DISABLE_NATIVE_FLAGS=1` and bypass cached wheels:

```bash
PYPCRE_DISABLE_NATIVE_FLAGS=1 python -m pip install --no-cache-dir --no-binary=PyPcre PyPcre
```

Release builds always disable host-native flags. Linux x86_64 release wheels
target manylinux glibc 2.28 and include the pinned PCRE2 library. macOS wheels
also include the pinned library and advertise the architecture slices present
in the compiled extension.
Source and binary distributions include the pinned PCRE2 and SLJIT notices
alongside PyPcre's license.

On Linux and macOS, source builds can link against an existing `libpcre2-8` installation. Install the development headers for your platform before building,
for example `apt install libpcre2-dev` on Debian/Ubuntu, `dnf install pcre2-devel`
on Fedora/RHEL derivatives, or `brew install pcre2` on macOS.

Native Windows source installs use the pinned PCRE2 build by default. Install
the Visual Studio C++ Build Tools and make Git available on `PATH`. A standalone
source archive needs access to GitHub during the build to fetch PCRE2 and SLJIT.

If the headers or library live in a non-standard location, you can export one
or more of the following environment variables prior to invoking the build
(`pip install .`, `python -m build`, etc.):

- `PYPCRE_ROOT`
- `PYPCRE_INCLUDE_DIR`
- `PYPCRE_LIBRARY_DIR`
- `PYPCRE_LIBRARY_PATH` *(pathsep-separated directories or explicit library files to
  prioritize when resolving `libpcre2-8`)*
- `PYPCRE_LIBRARIES`
- `PYPCRE_CFLAGS`
- `PYPCRE_LDFLAGS`

Set `PYPCRE_BUILD_FROM_SOURCE=1` to build the pinned PCRE2 library when the
installer builds PyPcre from source. Request a fresh source build to bypass
published and cached wheels.

```bash
PYPCRE_BUILD_FROM_SOURCE=1 python -m pip install --no-cache-dir --no-binary=PyPcre PyPcre
```

Add `--force-reinstall` to replace an existing installation. With `uv pip install`,
use `--no-cache --no-binary-package PyPcre` and add
`--reinstall-package PyPcre` if needed. The same cache flags apply when
installing from a local source archive.

A pinned PCRE2 build needs Git. A checkout with an uninitialized PCRE2
submodule fetches the pinned dependency during extension compilation. On
Windows, CMake defaults to the architecture of the Python extension target
and honors an explicit `CMAKE_GENERATOR` or `CMAKE_GENERATOR_PLATFORM`.

When `pkg-config` is available, the build automatically picks up the
required include and link flags via `pkg-config --cflags/--libs libpcre2-8`.
Set `PKG_CONFIG` to use a target-specific executable.
Without `pkg-config`, the build script scans common installation prefixes for
Linux distributions (Debian, Ubuntu, Fedora/RHEL/CentOS, openSUSE, Alpine),
FreeBSD, and macOS (including Homebrew) to locate the headers and
libraries.

The linked PCRE2 version determines available syntax and options. Inspect it
with `python -c 'from pcre import pcre_ext_c; print(pcre_ext_c.get_library_version())'`.
[Perl-style extended classes](https://www.pcre2.org/doc/pcre2pattern/#_perl_extended_character_classes)
such as `(?[[a-z] & [^aeiou]])` and `Flag.ALT_EXTENDED_CLASS` require PCRE2
10.45 or later. Use the pinned 10.46 source build when the system library
lacks a feature your patterns need.

Matching semantics can also change with the linked version. With Unicode
properties enabled, as they are by default for text patterns, PCRE2 10.43
added nonspacing marks and all connector punctuation to `\w`. This also
changes word boundaries (`\b`). For example,
`pcre.findall(r"\b\w+\b", "e\u0301")` returns `["e"]` with PCRE2 10.42
and `["e\u0301"]` with 10.46. Use the same PCRE2 version across environments
when you need reproducible matching.

If your system ships `libpcre2-8` under `/usr` but you also maintain a
manually built copy under `/usr/local`, export `PYPCRE_LIBRARY_PATH` (and, if
needed, a matching `PYPCRE_INCLUDE_DIR`) so the build links against the desired
location.
