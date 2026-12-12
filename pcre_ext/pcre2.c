// SPDX-FileCopyrightText: 2025 ModelCloud.ai
// SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
// SPDX-License-Identifier: Apache-2.0
// Contact: qubitium@modelcloud.ai, x.com/qubitium

#include "pcre2_module.h"
#include <stdio.h>

/* Defined in abi.c; exported to native consumers through a PyCapsule. */
extern PyObject *pypcre_abi_capsule(void);
#include <string.h>

#define STRINGIFY_DETAIL(value) #value
#define STRINGIFY(value) STRINGIFY_DETAIL(value)

static const char *
resolve_pcre2_prerelease(void)
{
    const char *raw = STRINGIFY(Z PCRE2_PRERELEASE);

    if (raw[1] == '\0') {
        return "";
    }

    raw += 1;
    while (*raw == ' ') {
        raw++;
    }

    return raw;
}

/* Process-wide library metadata cached once during module initialization. */
static char pcre2_library_version[64] = "unknown";
static ATOMIC_VAR(int) pcre2_version_initialized = 0;
static atomic_flag pcre2_version_lock = ATOMIC_FLAG_INIT;
/* Module execution is limited to one interpreter because these are process globals. */
static ATOMIC_VAR(PyInterpreterState *) primary_interpreter = ATOMIC_VAR_INIT(NULL);
#if defined(PCRE2_USE_OFFSET_LIMIT)
/* -1 unknown, 0 unsupported, 1 supported by the loaded PCRE2 runtime. */
static ATOMIC_VAR(int) offset_limit_support = ATOMIC_VAR_INIT(-1);
#endif
/* -1 unknown, 0 compliant, 1 JIT ignores ANCHORED/ENDANCHORED match-time options. */
static ATOMIC_VAR(int) jit_anchor_fixup_needed_state = ATOMIC_VAR_INIT(-1);
/* -1 unknown, 0 compliant, 1 the JIT's start-of-match optimization loses
 * matches (observed on PCRE2 10.46 and 10.47; fixed upstream after 10.47). */
static ATOMIC_VAR(int) jit_start_optimize_broken_state = ATOMIC_VAR_INIT(-1);

static void detect_offset_limit_support(void);
static int jit_anchor_fixup_needed(void);

#define PARTIAL_MATCH_OPTIONS (PCRE2_PARTIAL_SOFT | PCRE2_PARTIAL_HARD)

/* Validate these before any shortcut that skips the PCRE2 match call. */
static inline int
validate_execution_options(PatternObject *pattern, uint32_t options, uint32_t implicit_options)
{
    uint32_t allowed = PCRE2_ANCHORED | PCRE2_ENDANCHORED | PCRE2_NOTBOL |
        PCRE2_NOTEOL | PCRE2_NOTEMPTY | PCRE2_NOTEMPTY_ATSTART |
        PCRE2_NO_UTF_CHECK | PARTIAL_MATCH_OPTIONS | PCRE2_NO_JIT |
        PCRE2_COPY_MATCHED_SUBJECT;
#ifdef PCRE2_DISABLE_RECURSELOOP_CHECK
    allowed |= PCRE2_DISABLE_RECURSELOOP_CHECK;
#endif
    if ((options & ~allowed) ||
        ((options & PARTIAL_MATCH_OPTIONS) &&
         ((options | pattern->compile_options | implicit_options) & PCRE2_ENDANCHORED))) {
        raise_pcre_error("match", PCRE2_ERROR_BADOPTION, 0);
        return -1;
    }
    return 0;
}

static inline uint32_t
native_execution_options(uint32_t options)
{
    /* PyPcre owns or snapshots every matching subject. Keep native match data
     * borrowed-only. Skip UTF validation only after checking the subject range. */
    return options & ~(uint32_t)(PCRE2_COPY_MATCHED_SUBJECT | PCRE2_NO_UTF_CHECK);
}

/* Explicit execution anchors require the standard entry point to backtrack
 * and validate against the requested boundaries. Direct JIT ignores them. */
static inline int
use_direct_jit(PatternObject *pattern, uint32_t options)
{
    return !(options & (PCRE2_ANCHORED | PCRE2_ENDANCHORED | PCRE2_NO_JIT |
                        PARTIAL_MATCH_OPTIONS)) &&
           pattern_jit_get(pattern);
}

static int
coerce_uint32_argument(PyObject *value, const char *name, uint32_t *out)
{
    if (value == NULL) {
        *out = 0;
        return 0;
    }
    PyObject *index = PyNumber_Index(value);
    if (index == NULL) {
        return -1;
    }
    unsigned long long parsed = PyLong_AsUnsignedLongLong(index);
    Py_DECREF(index);
    if (parsed == (unsigned long long)-1 && PyErr_Occurred()) {
        return -1;
    }
    if (parsed > UINT32_MAX) {
        PyErr_Format(PyExc_OverflowError, "%s must fit in uint32_t", name);
        return -1;
    }
    *out = (uint32_t)parsed;
    return 0;
}

/*
 * On GIL builds, releasing the GIL is only worthwhile when the PCRE2 call is
 * expected to do enough work to amortize the PyEval_{Save,Restore}Thread
 * overhead (and the GIL hand-off it can trigger).  For very short matches the
 * extra work is measurable, so only release for large inputs.
 *
 * On free-threaded builds there is no GIL to hand off: detaching is a couple
 * of atomic state transitions, and *not* detaching means a long-running match
 * (catastrophic backtracking on a short subject) blocks every stop-the-world
 * pause -- including gc.collect() in unrelated threads -- for its duration.
 * PCRE2's match limit is counted per start position, so subject length is
 * not a bound on match time.  Always detach there.
 */
#define PCRE2_GIL_RELEASE_THRESHOLD 262144ULL
#define PCRE_PATTERN_CACHE_INPUT_LIMIT (64 * 1024)

#if defined(Py_GIL_DISABLED)
#  define PCRE2_SHOULD_DETACH(length) ((void)(length), 1)
#else
#  define PCRE2_SHOULD_DETACH(length) \
    ((unsigned long long)(length) > PCRE2_GIL_RELEASE_THRESHOLD)
#endif

/*
 * Detach the thread state on both GIL and free-threaded builds.  On GIL
 * builds this releases the GIL; on free-threaded builds it marks the thread
 * as safe for a stop-the-world pause.  The wrapped calls are pure PCRE2 with
 * exclusively-owned arguments (callouts used by this module are C-only), so
 * running them detached is safe.
 */
#define PCRE2_CALL_RELEASE_GIL(call)          \
    do {                                      \
        PyThreadState *_save = PyEval_SaveThread(); \
        rc = (call);                          \
        PyEval_RestoreThread(_save);          \
    } while (0)

#define PCRE2_CALL_MAYBE_RELEASE_GIL(call, length)     \
    do {                                               \
        if (PCRE2_SHOULD_DETACH(length)) {             \
            PCRE2_CALL_RELEASE_GIL(call);              \
        } else {                                       \
            rc = (call);                               \
        }                                              \
    } while (0)

#define PCRE2_JIT_CALL_MAYBE_RELEASE_GIL(call, length)       \
    do {                                                     \
        if (PCRE2_SHOULD_DETACH(length)) {                   \
            PyThreadState *_save = PyEval_SaveThread();     \
            jit_guard_acquire();                            \
            rc = (call);                                    \
            jit_guard_release();                            \
            PyEval_RestoreThread(_save);                    \
        } else {                                             \
            jit_guard_acquire();                            \
            rc = (call);                                    \
            jit_guard_release();                            \
        }                                                    \
    } while (0)

/*
 * Process-wide match resource limits (pcre2_set_match_limit and friends).
 * A value of 0 means "use the PCRE2 build default".  They are applied to
 * every match context handed out by pattern_match_context_acquire(), and
 * call sites that normally run without a match context acquire one while a
 * custom limit is configured (match_limits_custom()).
 *
 * Without C11 atomics the module only builds for GIL-enabled interpreters;
 * writers (configure_match_limits) and readers (context acquisition) both run
 * with the GIL held, so plain variables are sufficient there.
 */
#if defined(PCRE_EXT_HAVE_ATOMICS)
static ATOMIC_VAR(uint32_t) match_limit_setting = ATOMIC_VAR_INIT(0);
static ATOMIC_VAR(uint32_t) depth_limit_setting = ATOMIC_VAR_INIT(0);
static ATOMIC_VAR(uint32_t) heap_limit_setting = ATOMIC_VAR_INIT(0);
#  define MATCH_LIMIT_LOAD(var) atomic_load_explicit(&(var), memory_order_acquire)
#  define MATCH_LIMIT_STORE(var, value) atomic_store_explicit(&(var), (value), memory_order_release)
#else
static uint32_t match_limit_setting = 0;
static uint32_t depth_limit_setting = 0;
static uint32_t heap_limit_setting = 0;
#  define MATCH_LIMIT_LOAD(var) (var)
#  define MATCH_LIMIT_STORE(var, value) ((var) = (value))
#endif

static uint32_t match_limit_build_default = 10000000u;
static uint32_t depth_limit_build_default = 10000000u;
static uint32_t heap_limit_build_default = 20000000u;

static void
match_limits_initialize_defaults(void)
{
    uint32_t value = 0;
    if (pcre2_config(PCRE2_CONFIG_MATCHLIMIT, &value) >= 0 && value != 0) {
        match_limit_build_default = value;
    }
    value = 0;
    if (pcre2_config(PCRE2_CONFIG_DEPTHLIMIT, &value) >= 0 && value != 0) {
        depth_limit_build_default = value;
    }
    value = 0;
    if (pcre2_config(PCRE2_CONFIG_HEAPLIMIT, &value) >= 0 && value != 0) {
        heap_limit_build_default = value;
    }
}

static inline MatchLimits
match_limits_read(void)
{
    return (MatchLimits){
        MATCH_LIMIT_LOAD(match_limit_setting),
        MATCH_LIMIT_LOAD(depth_limit_setting),
        MATCH_LIMIT_LOAD(heap_limit_setting)
    };
}

static inline int
match_limits_custom(MatchLimits limits)
{
    return (limits.match_limit | limits.depth_limit | limits.heap_limit) != 0;
}

static inline void
match_limits_apply(pcre2_match_context *context, MatchLimits limits)
{
    if (context == NULL) {
        return;
    }
    (void)pcre2_set_match_limit(context, limits.match_limit ? limits.match_limit : match_limit_build_default);
    (void)pcre2_set_depth_limit(context, limits.depth_limit ? limits.depth_limit : depth_limit_build_default);
    (void)pcre2_set_heap_limit(context, limits.heap_limit ? limits.heap_limit : heap_limit_build_default);
}

static inline MatchLimits
match_limits_for_replay(MatchLimits limits, int used_jit)
{
    /* Depth and heap limits did not apply to a successful JIT match. Use
     * the bounded PCRE2 defaults for those controls during replay. */
    if (used_jit) {
        limits.depth_limit = 0;
        limits.heap_limit = 0;
    }
    return limits;
}

static inline pcre2_match_data *
pattern_match_data_acquire(PatternObject *pattern, int *from_pattern_cache)
{
    *from_pattern_cache = 0;
#if defined(PCRE_EXT_HAVE_ATOMICS)
    pcre2_match_data *cached = atomic_exchange_explicit(
        &pattern->cached_match_data,
        NULL,
        memory_order_acq_rel
    );
    if (cached != NULL) {
        *from_pattern_cache = 1;
        return cached;
    }
#else
    (void)pattern;
#endif
    return match_data_cache_acquire(pattern);
}

static inline void
pattern_match_data_release(PatternObject *pattern,
                           pcre2_match_data *match_data,
                           int from_pattern_cache)
{
    if (match_data == NULL) {
        return;
    }
#if defined(PCRE_EXT_HAVE_ATOMICS)
    if (from_pattern_cache) {
        pcre2_match_data *expected = NULL;
        if (!atomic_compare_exchange_strong_explicit(
                &pattern->cached_match_data,
                &expected,
                match_data,
                memory_order_release,
                memory_order_relaxed)) {
            match_data_cache_release(match_data);
        }
        return;
    }
#else
    (void)pattern;
    (void)from_pattern_cache;
#endif
    match_data_cache_release(match_data);
}

static inline pcre2_match_context *
pattern_match_context_acquire(PatternObject *pattern,
                              int use_offset_limit,
                              int *from_pattern_cache,
                              MatchLimits limits)
{
    *from_pattern_cache = 0;
#if defined(PCRE_EXT_HAVE_ATOMICS)
    pcre2_match_context *cached = atomic_exchange_explicit(
        &pattern->cached_match_context,
        NULL,
        memory_order_acq_rel
    );
    if (cached != NULL) {
        *from_pattern_cache = 1;
        match_limits_apply(cached, limits);
        return cached;
    }
#else
    (void)pattern;
#endif
    pcre2_match_context *context = match_context_cache_acquire(use_offset_limit);
    match_limits_apply(context, limits);
    return context;
}

static inline void
pattern_match_context_release(PatternObject *pattern,
                              pcre2_match_context *context,
                              int had_offset_limit,
                              int from_pattern_cache)
{
    if (context == NULL) {
        return;
    }
#if defined(PCRE_EXT_HAVE_ATOMICS)
    if (from_pattern_cache) {
        pcre2_jit_stack_assign(context, NULL, NULL);
#if defined(PCRE2_USE_OFFSET_LIMIT)
        if (had_offset_limit) {
            (void)pcre2_set_offset_limit(context, PCRE2_UNSET);
        }
#else
        (void)had_offset_limit;
#endif
        pcre2_match_context *expected = NULL;
        if (!atomic_compare_exchange_strong_explicit(
                &pattern->cached_match_context,
                &expected,
                context,
                memory_order_release,
                memory_order_relaxed)) {
            match_context_cache_release(context, 0);
        }
        return;
    }
#else
    (void)pattern;
#endif
    match_context_cache_release(context, had_offset_limit);
}

static inline int
offset_limit_option_enabled(void)
{
#if defined(PCRE2_USE_OFFSET_LIMIT)
    return offset_limit_support == 1;
#else
    return 0;
#endif
}


/* Match type */
static int match_resolve_span(MatchObject *self,
                              Py_ssize_t index,
                              Py_ssize_t *start_out,
                              Py_ssize_t *end_out,
                              int allow_missing);

static void
Match_dealloc(MatchObject *self)
{
    PyObject_GC_UnTrack(self);
    Py_XDECREF(self->pattern);
    Py_XDECREF(self->public_pattern);
    Py_XDECREF(self->subject);
    Py_XDECREF(self->utf8_owner);
    Py_XDECREF(self->regs_cache);
    pcre_free(self->ovector);
    Py_TYPE(self)->tp_free((PyObject *)self);
}

/*
 * Match/FindIter can hold arbitrary user objects (the `owner` argument stored
 * as public_pattern) and str/bytes subclasses, so the GC must be able to see
 * through them or reference cycles leak permanently.  tp_clear only drops
 * public_pattern: breaking any one edge collects the cycle, and keeping
 * subject/utf8_owner alive until dealloc means utf8_data can never dangle.
 */
static int
Match_traverse(MatchObject *self, visitproc visit, void *arg)
{
    Py_VISIT(self->pattern);
    Py_VISIT(self->public_pattern);
    Py_VISIT(self->subject);
    Py_VISIT(self->utf8_owner);
    Py_VISIT(self->regs_cache);
    return 0;
}

static int
Match_clear(MatchObject *self)
{
    PyObject *old = NULL;
    Py_BEGIN_CRITICAL_SECTION(self);
    old = self->public_pattern;
    self->public_pattern = NULL;
    Py_END_CRITICAL_SECTION();
    Py_XDECREF(old);
    return 0;
}

/* Bound the source before asking Python to escape it for display. */
static PyObject *
pattern_source_repr(PyObject *source)
{
    const Py_ssize_t limit = 200;
    PyObject *prefix = NULL;
    if (PyUnicode_Check(source) && PyUnicode_GET_LENGTH(source) > limit) {
        prefix = PyUnicode_Substring(source, 0, limit);
    } else if (PyBytes_Check(source) && PyBytes_GET_SIZE(source) > limit) {
        prefix = PyBytes_FromStringAndSize(PyBytes_AS_STRING(source), limit);
    } else {
        prefix = Py_NewRef(source);
    }
    if (prefix == NULL) {
        return NULL;
    }
    PyObject *rendered = PyObject_Repr(prefix);
    Py_DECREF(prefix);
    if (rendered == NULL || PyUnicode_GET_LENGTH(rendered) <= limit) {
        return rendered;
    }
    prefix = PyUnicode_Substring(rendered, 0, limit);
    Py_DECREF(rendered);
    if (prefix == NULL) {
        return NULL;
    }
    PyObject *result = PyUnicode_FromFormat("%U...", prefix);
    Py_DECREF(prefix);
    return result;
}

static PyObject *
Match_repr(MatchObject *self)
{
    Py_ssize_t start = 0;
    Py_ssize_t end = 0;
    if (match_resolve_span(self, 0, &start, &end, 1) < 0) {
        return NULL;
    }
    PyObject *source = pattern_source_repr(self->pattern->pattern);
    if (source == NULL) {
        return NULL;
    }
    PyObject *result = PyUnicode_FromFormat(
        "<Match span=(%zd, %zd) pattern=%U>", start, end, source);
    Py_DECREF(source);
    return result;
}

static Py_ssize_t
match_byte_to_index(const MatchObject *match, Py_ssize_t offset)
{
    const char *data = match->utf8_data;
    if (match->group_zero_start < 0) {
        /* Count from the anchor recorded at creation (the searched-from pos
         * for match()/search()/fullmatch(), otherwise the subject start).
         * Captures inside a lookbehind may lie before the anchor. */
        Py_ssize_t anchor = match->span_anchor_byte;
        if (offset < anchor) {
            return match->span_anchor_index -
                   utf8_offset_to_index(data + offset, anchor - offset);
        }
        return match->span_anchor_index +
               utf8_offset_to_index(data + anchor, offset - anchor);
    }

    /* The iterator already knows the character position of group zero.
     * Count from that position, including captures in a lookbehind. */
    Py_ssize_t start = match->ovector[0];
    if (offset < start) {
        return match->group_zero_start -
               utf8_offset_to_index(data + offset, start - offset);
    }
    return match->group_zero_start +
           utf8_offset_to_index(data + start, offset - start);
}

static int
match_resolve_span(MatchObject *self,
                   Py_ssize_t index,
                   Py_ssize_t *start_out,
                   Py_ssize_t *end_out,
                   int allow_missing)
{
    /*
     * Convert the raw byte-oriented ovector entry into the user-visible span.
     * For bytes subjects the PCRE2 offsets are already correct. For text
     * subjects we translate byte offsets back to Python code-point indexes.
     */
    if (index < 0 || (size_t)index >= self->ovec_count) {
        PyErr_SetString(PyExc_IndexError, "group index out of range");
        return -1;
    }

    Py_ssize_t start = self->ovector[(size_t)index * 2];
    Py_ssize_t end = self->ovector[(size_t)index * 2 + 1];
    if (start < 0 || end < 0) {
        if (allow_missing) {
            *start_out = -1;
            *end_out = -1;
            return 0;
        }
        return 1;
    }

    if (self->subject_is_bytes) {
        *start_out = start;
        *end_out = end;
        return 0;
    }

    /* UTF-8 offsets are identical to Python indexes for ASCII subjects.  This
       is the hot path for log/token matching: avoid rescanning the prefix for
       every span/start/end accessor (which otherwise makes a late match in a
       large ASCII subject O(subject length) per accessor).  The subject is an
       owned immutable reference for the lifetime of this match, so its ASCII
       kind cannot change while this snapshot is queried, including GIL=0. */
    if (PyUnicode_IS_ASCII(self->subject)) {
        *start_out = start;
        *end_out = end;
        return 0;
    }

    if (index == 0 && self->group_zero_start >= 0) {
        *start_out = self->group_zero_start;
        *end_out = self->group_zero_end;
        return 0;
    }

    *start_out = match_byte_to_index(self, start);
    *end_out = match_byte_to_index(self, end);
    return 0;
}

static const char *
pattern_group_name(PatternObject *pattern, Py_ssize_t number)
{
    uint32_t name_count = 0;
    uint32_t entry_size = 0;
    PCRE2_SPTR table = NULL;
    if (pcre2_pattern_info(pattern->code, PCRE2_INFO_NAMECOUNT, &name_count) != 0 ||
        pcre2_pattern_info(pattern->code, PCRE2_INFO_NAMEENTRYSIZE, &entry_size) != 0 ||
        pcre2_pattern_info(pattern->code, PCRE2_INFO_NAMETABLE, &table) != 0 ||
        table == NULL || entry_size < 3) {
        return NULL;
    }
    for (uint32_t i = 0; i < name_count; ++i) {
        PCRE2_SPTR entry = table + (size_t)i * entry_size;
        Py_ssize_t candidate = (Py_ssize_t)((entry[0] << 8) | entry[1]);
        if (candidate == number) {
            const char *name = (const char *)(entry + 2);
            return memchr(name, 0, (size_t)entry_size - 2) != NULL ? name : NULL;
        }
    }
    return NULL;
}

static int
match_named_capture_index(MatchObject *self, const char *name, Py_ssize_t *index)
{
    PCRE2_SPTR first_entry = NULL;
    PCRE2_SPTR last_entry = NULL;
    int entry_size = pcre2_substring_nametable_scan(
        self->pattern->code, (PCRE2_SPTR)name, &first_entry, &last_entry
    );
    if (entry_size < 3) {
        return 0;
    }

    /* PCRE2 orders duplicate names by occurrence, which can differ from
       capture number when branch reset groups are used. */
    *index = (Py_ssize_t)((first_entry[0] << 8) | first_entry[1]);
    for (PCRE2_SPTR entry = first_entry; ; entry += entry_size) {
        Py_ssize_t candidate = (Py_ssize_t)((entry[0] << 8) | entry[1]);
        if ((size_t)candidate < self->ovec_count &&
            self->ovector[(size_t)candidate * 2] >= 0 &&
            self->ovector[(size_t)candidate * 2 + 1] >= 0) {
            *index = candidate;
            break;
        }
        if (entry == last_entry) {
            break;
        }
    }
    return 1;
}

static int
resolve_group_key(MatchObject *self, PyObject *key, Py_ssize_t *index)
{
    if (key == NULL) {
        *index = 0;
        return 0;
    }
    if (PyIndex_Check(key)) {
        Py_ssize_t value = PyNumber_AsSsize_t(key, PyExc_IndexError);
        if (value == -1 && PyErr_Occurred()) {
            return -1;
        }
        *index = value;
        return 0;
    }

    PyObject *mapping = self->pattern->groupindex;
    PyObject *mapped = NULL;
    int literal_name = 0;
    if (PyDict_GET_SIZE(mapping) > 0) {
        if (PyUnicode_CheckExact(key)) {
            mapped = PyDict_GetItemWithError(mapping, key);
            literal_name = mapped != NULL;
        } else if (PyUnicode_Check(key)) {
            /* Keep literal lookup available to unhashable str subclasses. */
            PyObject *literal = PyUnicode_FromObject(key);
            if (literal == NULL) {
                return -1;
            }
            mapped = PyDict_GetItemWithError(mapping, literal);
            Py_DECREF(literal);
            literal_name = mapped != NULL;
        }
        if (mapped == NULL && !PyErr_Occurred() && !PyUnicode_CheckExact(key)) {
            mapped = PyDict_GetItemWithError(mapping, key);
        }
    }
    if (mapped == NULL) {
        if (!PyErr_Occurred()) {
            if (PyUnicode_Check(key)) {
                PyErr_Format(PyExc_IndexError, "no such group '%U'", key);
            } else {
                PyErr_SetString(PyExc_IndexError, "no such group");
            }
        }
        return -1;
    }
    *index = PyLong_AsSsize_t(mapped);
    if (*index == -1 && PyErr_Occurred()) {
        return -1;
    }
    if (!self->pattern->has_duplicate_names) {
        return 0;
    }

    const char *name = literal_name
        ? PyUnicode_AsUTF8(key)
        : pattern_group_name(self->pattern, *index);
    if (name == NULL) {
        return PyErr_Occurred() ? -1 : 0;
    }
    match_named_capture_index(self, name, index);
    return 0;
}

static inline PyObject *
extract_value_from_offsets(PyObject *subject_obj,
                           const char *utf8_data,
                           int subject_is_bytes,
                           int subject_is_ascii,
                           Py_ssize_t start,
                           Py_ssize_t end)
{
    if (start < 0 || end < 0 || end < start) {
        Py_RETURN_NONE;
    }

    Py_ssize_t length = end - start;
    if (subject_is_bytes) {
        return PyBytes_FromStringAndSize(utf8_data + start, length);
    }

    if (subject_is_ascii) {
        PyObject *slice = PyUnicode_New(length, 127);
        if (slice == NULL) {
            return NULL;
        }
        memcpy(PyUnicode_1BYTE_DATA(slice), utf8_data + start, (size_t)length);
        return slice;
    }

    return PyUnicode_DecodeUTF8(utf8_data + start, length, "strict");
}

static inline PyObject *
extract_findall_group_from_offsets(const char *utf8_data,
                                   int subject_is_bytes,
                                   int subject_is_ascii,
                                   Py_ssize_t start,
                                   Py_ssize_t end)
{
    /* ``re.findall`` represents unmatched captures as empty strings. */
    if (start < 0 || end < 0 || end < start) {
        if (subject_is_bytes) {
            return PyBytes_FromStringAndSize("", 0);
        }
        return PyUnicode_New(0, 127);
    }
    return extract_value_from_offsets(NULL, utf8_data, subject_is_bytes,
                                      subject_is_ascii, start, end);
}

typedef enum {
    GLOBAL_NO_RETRY,
    GLOBAL_RETRY_EMPTY,
    GLOBAL_RETRY_NONEMPTY,
} GlobalMatchRetry;

/* A pattern that uses \G can give a new match after the search start changes,
 * even when the previous match at that position was empty. */
static inline GlobalMatchRetry
global_retry_after_match(Py_ssize_t offset, Py_ssize_t start, Py_ssize_t end)
{
    if (start != end) {
        return GLOBAL_NO_RETRY;
    }
    return offset == start ? GLOBAL_RETRY_NONEMPTY : GLOBAL_RETRY_EMPTY;
}

/* PCRE2 global matching advances over CRLF as a single newline after
 * an anchored nonempty retry fails. A bounded subject may end at the CR. */
static inline int
global_crlf_at(PatternObject *pattern, const char *subject,
               Py_ssize_t end, Py_ssize_t offset)
{
    return (pattern->newline == PCRE2_NEWLINE_CRLF ||
            pattern->newline == PCRE2_NEWLINE_ANYCRLF ||
            pattern->newline == PCRE2_NEWLINE_ANY) &&
           end - offset >= 2 && subject[offset] == '\r' && subject[offset + 1] == '\n';
}

static inline Py_ssize_t
advance_one_character(const char *utf8_data,
                      Py_ssize_t subject_length_bytes,
                      Py_ssize_t byte_offset,
                      int single_byte_subject)
{
    if (byte_offset >= subject_length_bytes) {
        return subject_length_bytes;
    }
    if (single_byte_subject) {
        return byte_offset + 1;
    }

    unsigned char lead = (unsigned char)utf8_data[byte_offset];
    Py_ssize_t char_bytes = 1;
    if ((lead & 0xE0) == 0xC0) {
        char_bytes = 2;
    } else if ((lead & 0xF0) == 0xE0) {
        char_bytes = 3;
    } else if ((lead & 0xF8) == 0xF0) {
        char_bytes = 4;
    }
    if (char_bytes > subject_length_bytes - byte_offset) {
        char_bytes = subject_length_bytes - byte_offset;
    }
    return byte_offset + char_bytes;
}

static int
ensure_subject_type_compatible(PatternObject *pattern, PyObject *subject, int subject_is_bytes)
{
    if (pattern->pattern_is_bytes == subject_is_bytes) {
        /* Without UTF, the engine can split a multibyte character into byte
         * matches. Text matches require Python character boundaries. */
        if (!subject_is_bytes && !PyUnicode_IS_ASCII(subject) &&
            (pattern->compile_options & PCRE2_UTF) == 0) {
            raise_pcre_error("match", PCRE2_ERROR_UTF_IS_DISABLED, 0);
            return -1;
        }
        return 0;
    }
    if (pattern->pattern_is_bytes) {
        PyErr_SetString(
            PyExc_TypeError,
            "cannot use a bytes pattern on a string-like object"
        );
    } else {
        PyErr_SetString(
            PyExc_TypeError,
            "cannot use a string pattern on a bytes-like object"
        );
    }
    return -1;
}

static PyObject *
match_get_group_value(MatchObject *self, Py_ssize_t index)
{
    if (index < 0 || (size_t)index >= self->ovec_count) {
        PyErr_SetString(PyExc_IndexError, "group index out of range");
        return NULL;
    }
    Py_ssize_t start = self->ovector[(size_t)index * 2];
    Py_ssize_t end = self->ovector[(size_t)index * 2 + 1];
    int subject_is_ascii = !self->subject_is_bytes && PyUnicode_IS_ASCII(self->subject);

    return extract_value_from_offsets(
        self->subject,
        self->utf8_data,
        self->subject_is_bytes,
        subject_is_ascii,
        start,
        end
    );
}

static PyObject *
Match_group_fast(MatchObject *self, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs == 0) {
        return match_get_group_value(self, 0);
    }
    if (nargs == 1) {
        PyObject *key = args[0];
        Py_ssize_t index = 0;
        if (resolve_group_key(self, key, &index) < 0) {
            return NULL;
        }
        return match_get_group_value(self, index);
    }
    PyObject *result = PyTuple_New(nargs);
    if (result == NULL) {
        return NULL;
    }
    for (Py_ssize_t i = 0; i < nargs; ++i) {
        PyObject *key = args[i];
        Py_ssize_t index = 0;
        if (resolve_group_key(self, key, &index) < 0) {
            Py_DECREF(result);
            return NULL;
        }
        PyObject *value = match_get_group_value(self, index);
        if (value == NULL) {
            Py_DECREF(result);
            return NULL;
        }
        PyTuple_SET_ITEM(result, i, value);
    }
    return result;
}

static PyObject *
Match_span_fast(MatchObject *self, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs > 1) {
        PyErr_Format(PyExc_TypeError, "span expected at most 1 argument, got %zd", nargs);
        return NULL;
    }
    PyObject *key = nargs == 0 ? NULL : args[0];
    Py_ssize_t index = 0;
    if (resolve_group_key(self, key, &index) < 0) {
        return NULL;
    }
    Py_ssize_t start = 0;
    Py_ssize_t end = 0;
    int rc = match_resolve_span(self, index, &start, &end, 1);
    if (rc < 0) {
        return NULL;
    }
    if (rc > 0) {
        Py_RETURN_NONE;
    }
    return Py_BuildValue("(nn)", start, end);
}

static PyObject *
Match_start_fast(MatchObject *self, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs > 1) {
        PyErr_Format(PyExc_TypeError, "start expected at most 1 argument, got %zd", nargs);
        return NULL;
    }
    PyObject *key = nargs == 0 ? NULL : args[0];
    Py_ssize_t index = 0;
    if (resolve_group_key(self, key, &index) < 0) {
        return NULL;
    }
    Py_ssize_t start = 0;
    Py_ssize_t end = 0;
    int rc = match_resolve_span(self, index, &start, &end, 1);
    if (rc < 0) {
        return NULL;
    }
    if (rc > 0) {
        Py_RETURN_NONE;
    }
    return PyLong_FromSsize_t(start);
}

static PyObject *
Match_end_fast(MatchObject *self, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs > 1) {
        PyErr_Format(PyExc_TypeError, "end expected at most 1 argument, got %zd", nargs);
        return NULL;
    }
    PyObject *key = nargs == 0 ? NULL : args[0];
    Py_ssize_t index = 0;
    if (resolve_group_key(self, key, &index) < 0) {
        return NULL;
    }
    Py_ssize_t start = 0;
    Py_ssize_t end = 0;
    int rc = match_resolve_span(self, index, &start, &end, 1);
    if (rc < 0) {
        return NULL;
    }
    if (rc > 0) {
        Py_RETURN_NONE;
    }
    return PyLong_FromSsize_t(end);
}

static PyObject *
Match_groups(MatchObject *self, PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"default", NULL};
    PyObject *default_value = Py_None;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "|O", kwlist, &default_value)) {
        return NULL;
    }

    PyObject *result = PyTuple_New(self->ovec_count - 1);
    if (result == NULL) {
        return NULL;
    }

    for (uint32_t i = 1; i < self->ovec_count; ++i) {
        PyObject *value = match_get_group_value(self, (Py_ssize_t)i);
        if (value == NULL) {
            Py_DECREF(result);
            return NULL;
        }
        if (value == Py_None && default_value != Py_None) {
            Py_DECREF(value);
            Py_INCREF(default_value);
            value = default_value;
        }
        PyTuple_SET_ITEM(result, i - 1, value);
    }

    return result;
}

static PyObject *
Match_groupdict(MatchObject *self, PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"default", NULL};
    PyObject *default_value = Py_None;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "|O", kwlist, &default_value)) {
        return NULL;
    }

    PyObject *result = PyDict_New();
    if (result == NULL) {
        return NULL;
    }

    /* ``groupindex`` is exposed as a read-only mapping, but taking a list
       snapshot avoids relying on PyDict_Next borrowed-entry traversal when
       this extension runs on a free-threaded interpreter. */
    PyObject *items = PyDict_Items(self->pattern->groupindex);
    if (items == NULL) {
        Py_DECREF(result);
        return NULL;
    }
    Py_ssize_t item_count = PyList_GET_SIZE(items);
    for (Py_ssize_t item_pos = 0; item_pos < item_count; ++item_pos) {
        PyObject *item = PyList_GET_ITEM(items, item_pos);
        PyObject *key = PyTuple_GET_ITEM(item, 0);
        Py_ssize_t index = 0;
        if (resolve_group_key(self, key, &index) < 0) {
            Py_DECREF(items);
            Py_DECREF(result);
            return NULL;
        }
        PyObject *group_value = match_get_group_value(self, index);
        if (group_value == NULL) {
            Py_DECREF(items);
            Py_DECREF(result);
            return NULL;
        }
        if (group_value == Py_None && default_value != Py_None) {
            Py_DECREF(group_value);
            Py_INCREF(default_value);
            group_value = default_value;
        }
        if (PyDict_SetItem(result, key, group_value) < 0) {
            Py_DECREF(group_value);
            Py_DECREF(items);
            Py_DECREF(result);
            return NULL;
        }
        Py_DECREF(group_value);
    }
    Py_DECREF(items);

    return result;
}

static PyObject *
Match_get_string(MatchObject *self, void *closure)
{
    Py_INCREF(self->subject);
    return self->subject;
}

static PyObject *
Match_get_re(MatchObject *self, void *closure)
{
    PyObject *pattern = NULL;
    Py_BEGIN_CRITICAL_SECTION(self);
    pattern = self->public_pattern != NULL
        ? self->public_pattern
        : (PyObject *)self->pattern;
    Py_INCREF(pattern);
    Py_END_CRITICAL_SECTION();
    return pattern;
}

static PyObject *
Match_get_pos(MatchObject *self, void *closure)
{
    return PyLong_FromSsize_t(self->public_pos);
}

static PyObject *
Match_get_endpos(MatchObject *self, void *closure)
{
    return PyLong_FromSsize_t(self->public_endpos);
}

typedef struct {
    uint32_t capture_last;
    int seen;
} LastIndexReplayState;

static pcre2_code *
pattern_get_alternate_code(PatternObject *pattern, int replay_lastindex)
{
#if defined(PCRE_EXT_HAVE_ATOMICS)
    ATOMIC_VAR(pcre2_code *) *slot = replay_lastindex
        ? &pattern->lastindex_replay_code : &pattern->partial_match_code;
    pcre2_code *cached = atomic_load_explicit(slot, memory_order_acquire);
    if (cached != NULL) {
        return cached;
    }
#else
    pcre2_code **slot = replay_lastindex
        ? &pattern->lastindex_replay_code : &pattern->partial_match_code;
    PyThread_acquire_lock(pattern->jit_lock, WAIT_LOCK);
    if (*slot != NULL) {
        pcre2_code *cached = *slot;
        PyThread_release_lock(pattern->jit_lock);
        return cached;
    }
#endif

    Py_ssize_t pattern_length = PyBytes_GET_SIZE(pattern->pattern_bytes);
    const char *pattern_data = PyBytes_AS_STRING(pattern->pattern_bytes);
    uint32_t compile_options = pattern->original_compile_options;
    if (replay_lastindex) {
        compile_options |= PCRE2_AUTO_CALLOUT;
    }
    int error_code = 0;
    PCRE2_SIZE error_offset = 0;
    pcre2_code *compiled = pcre2_compile(
        (PCRE2_SPTR)pattern_data,
        (PCRE2_SIZE)pattern_length,
        compile_options,
        &error_code,
        &error_offset,
        NULL
    );
    if (compiled == NULL) {
#if !defined(PCRE_EXT_HAVE_ATOMICS)
        PyThread_release_lock(pattern->jit_lock);
#endif
        raise_pcre_error(
            replay_lastindex ? "lastindex compile" : "partial match compile",
            error_code, error_offset
        );
        return NULL;
    }

#if defined(PCRE_EXT_HAVE_ATOMICS)
    pcre2_code *expected = NULL;
    if (!atomic_compare_exchange_strong_explicit(
            slot,
            &expected,
            compiled,
            memory_order_release,
            memory_order_acquire)) {
        pcre2_code_free(compiled);
        return expected;
    }
#else
    *slot = compiled;
    PyThread_release_lock(pattern->jit_lock);
#endif
    return compiled;
}

static inline pcre2_code *
pattern_interpreter_code(PatternObject *pattern, uint32_t options)
{
    /* Partial matching is interpreted. The JIT-only start-optimization
     * workaround can change when PCRE2 reports a partial result. */
    if ((options & PARTIAL_MATCH_OPTIONS) && pattern->jit_start_optimize_disabled) {
        return pattern_get_alternate_code(pattern, 0);
    }
    return pattern->code;
}

static int
lastindex_replay_callout(pcre2_callout_block *block, void *data)
{
    LastIndexReplayState *state = (LastIndexReplayState *)data;
    /*
     * PCRE2_AUTO_CALLOUT exposes capture_last at every pattern item and at the
     * successful end of ordinary patterns. Keeping the most recent value also
     * covers an early (*ACCEPT), which succeeds before the terminal callout.
     */
    state->capture_last = block->capture_last;
    state->seen = 1;
    return 0;
}

static int
match_replay_lastindex(MatchObject *self, int *lastindex_out)
{
    pcre2_code *replay_code = pattern_get_alternate_code(self->pattern, 1);
    if (replay_code == NULL) {
        return -1;
    }

    pcre2_match_data *match_data = pcre2_match_data_create_from_pattern(
        replay_code,
        NULL
    );
    if (match_data == NULL) {
        PyErr_NoMemory();
        return -1;
    }

    pcre2_match_context *match_context = pcre2_match_context_create(NULL);
    if (match_context == NULL) {
        pcre2_match_data_free(match_data);
        PyErr_NoMemory();
        return -1;
    }
    match_limits_apply(match_context, self->replay_limits);

    LastIndexReplayState state = {0, 0};
    int ctx_rc = pcre2_set_callout(
        match_context,
        lastindex_replay_callout,
        &state
    );
    if (ctx_rc < 0) {
        pcre2_match_context_free(match_context);
        pcre2_match_data_free(match_data);
        raise_pcre_error("lastindex set_callout", ctx_rc, 0);
        return -1;
    }

    uint32_t replay_options = self->replay_options;
#if defined(PCRE2_USE_OFFSET_LIMIT)
    if (self->exec_use_offset_limit) {
        int limit_rc = pcre2_set_offset_limit(
            match_context,
            (PCRE2_SIZE)self->exec_offset_limit
        );
        if (limit_rc < 0) {
            pcre2_match_context_free(match_context);
            pcre2_match_data_free(match_data);
            raise_pcre_error("lastindex set_offset_limit", limit_rc, 0);
            return -1;
        }
    }
#endif

    int rc = pcre2_match(
        replay_code,
        (PCRE2_SPTR)self->utf8_data,
        (PCRE2_SIZE)self->exec_length,
        (PCRE2_SIZE)self->exec_start,
        replay_options,
        match_data,
        match_context
    );

    PCRE2_SIZE *replay_ovector = rc >= 0
        ? pcre2_get_ovector_pointer(match_data)
        : NULL;
    uint32_t replay_ovec_count = rc >= 0
        ? pcre2_get_ovector_count(match_data)
        : 0;
    int replay_matches = replay_ovector != NULL &&
                         replay_ovec_count >= self->ovec_count;
    if (replay_matches) {
        size_t offset_count = (size_t)self->ovec_count * 2;
        for (size_t i = 0; i < offset_count; ++i) {
            if ((Py_ssize_t)replay_ovector[i] != self->ovector[i]) {
                replay_matches = 0;
                break;
            }
        }
    }

    pcre2_match_context_free(match_context);
    pcre2_match_data_free(match_data);

    if (rc < 0) {
        raise_pcre_error("lastindex replay", rc, 0);
        return -1;
    }
    if (!replay_matches || !state.seen) {
        PyErr_SetString(
            PyExc_RuntimeError,
            "lastindex replay did not reproduce the original match"
        );
        return -1;
    }
    if (state.capture_last > self->pattern->capture_count) {
        PyErr_SetString(PyExc_RuntimeError, "PCRE2 returned an invalid capture_last");
        return -1;
    }

    *lastindex_out = (int)state.capture_last;
    return 0;
}

/*
 * Best-effort lastindex when the AUTO_CALLOUT replay cannot run (pattern too
 * large for a second compile, JIT stack exhaustion, ...).  The highest
 * participating capture is exact whenever groups close in index order, which
 * covers the overwhelming majority of real patterns.
 */
static int
match_highest_participating_group(MatchObject *self)
{
    for (uint32_t index = self->ovec_count; index-- > 1;) {
        Py_ssize_t start = self->ovector[(size_t)index * 2];
        Py_ssize_t end = self->ovector[(size_t)index * 2 + 1];
        if (start >= 0 && end >= 0) {
            return (int)index;
        }
    }
    return -1;
}

static PyObject *
Match_get_lastindex(MatchObject *self, void *closure)
{
    if (self->ovec_count <= 1) {
        Py_RETURN_NONE;
    }

    int cached_lastindex = -2;
    Py_BEGIN_CRITICAL_SECTION(self);
    cached_lastindex = self->lastindex_cache;
    Py_END_CRITICAL_SECTION();
    if (cached_lastindex != -2) {
        if (cached_lastindex < 0) {
            Py_RETURN_NONE;
        }
        return PyLong_FromLong(cached_lastindex);
    }

    /* The expensive AUTO_CALLOUT replay is only needed to order two or more
     * participating captures.  With zero or one set ovector pair, the exact
     * Python lastindex is already known from the immutable match snapshot. */
    int sole_participant = -1;
    for (uint32_t index = 1; index < self->ovec_count; ++index) {
        Py_ssize_t start = self->ovector[(size_t)index * 2];
        Py_ssize_t end = self->ovector[(size_t)index * 2 + 1];
        if (start < 0 || end < 0) {
            continue;
        }
        if (sole_participant >= 0) {
            sole_participant = -2;
            break;
        }
        sole_participant = (int)index;
    }
    if (sole_participant >= -1) {
        int lastindex = sole_participant;
        Py_BEGIN_CRITICAL_SECTION(self);
        if (self->lastindex_cache == -2) {
            self->lastindex_cache = lastindex;
        }
        lastindex = self->lastindex_cache;
        Py_END_CRITICAL_SECTION();
        if (lastindex < 0) {
            Py_RETURN_NONE;
        }
        return PyLong_FromLong(lastindex);
    }

    /*
     * Replay compiles/runs PCRE2 and may allocate Python objects, so it must
     * not run while holding the Match critical section.  Concurrent callers
     * may replay the same immutable snapshot; the first successful result is
     * published under the lock and all callers use that cached value.
     */
    int lastindex = -1;
    int replayed = 0;
    if (match_replay_lastindex(self, &replayed) < 0) {
        int cached_lastindex = -2;
        Py_BEGIN_CRITICAL_SECTION(self);
        cached_lastindex = self->lastindex_cache;
        Py_END_CRITICAL_SECTION();
        if (cached_lastindex != -2) {
            /* Another thread completed the replay while this one failed. */
            PyErr_Clear();
            lastindex = cached_lastindex;
        } else {
            /*
             * The replay is best-effort.  An unrepresentable pattern (for
             * example the AUTO_CALLOUT recompile exceeds PCRE2's pattern size
             * limit) must not make an attribute getter raise.  Fall back to
             * the highest participating group, which is exact for in-order
             * captures and is the documented degradation for the rest.
             */
            PyErr_Clear();
            int fallback = match_highest_participating_group(self);
            Py_BEGIN_CRITICAL_SECTION(self);
            if (self->lastindex_cache == -2) {
                self->lastindex_cache = fallback;
            }
            lastindex = self->lastindex_cache;
            Py_END_CRITICAL_SECTION();
        }
    } else {
        Py_BEGIN_CRITICAL_SECTION(self);
        if (self->lastindex_cache == -2) {
            self->lastindex_cache = replayed == 0 ? -1 : replayed;
        }
        lastindex = self->lastindex_cache;
        Py_END_CRITICAL_SECTION();
    }

    if (lastindex < 0) {
        Py_RETURN_NONE;
    }
    return PyLong_FromLong(lastindex);
}

static PyObject *
Match_get_lastgroup(MatchObject *self, void *closure)
{
    PyObject *lastindex_obj = Match_get_lastindex(self, closure);
    if (lastindex_obj == NULL || lastindex_obj == Py_None) {
        return lastindex_obj;
    }

    unsigned long lastindex = PyLong_AsUnsignedLong(lastindex_obj);
    Py_DECREF(lastindex_obj);
    if (lastindex == (unsigned long)-1 && PyErr_Occurred()) {
        return NULL;
    }

    uint32_t name_count = 0;
    uint32_t entry_size = 0;
    PCRE2_SPTR name_table = NULL;
    if (pcre2_pattern_info(self->pattern->code,
                           PCRE2_INFO_NAMECOUNT,
                           &name_count) != 0 ||
        name_count == 0 ||
        pcre2_pattern_info(self->pattern->code,
                           PCRE2_INFO_NAMEENTRYSIZE,
                           &entry_size) != 0 ||
        entry_size < 3 ||
        pcre2_pattern_info(self->pattern->code,
                           PCRE2_INFO_NAMETABLE,
                           &name_table) != 0 ||
        name_table == NULL) {
        Py_RETURN_NONE;
    }

    size_t name_max = (size_t)entry_size - 2;
    for (uint32_t i = 0; i < name_count; ++i) {
        const unsigned char *entry = (const unsigned char *)(
            name_table + (size_t)i * entry_size
        );
        uint32_t group_number = ((uint32_t)entry[0] << 8) | entry[1];
        if (group_number == lastindex) {
            const char *name = (const char *)(entry + 2);
            size_t name_length = strnlen(name, name_max);
            return PyUnicode_DecodeUTF8(name, (Py_ssize_t)name_length, "strict");
        }
    }

    Py_RETURN_NONE;
}

static PyObject *
Match_get_regs(MatchObject *self, void *closure)
{
    PyObject *cached = NULL;
    Py_BEGIN_CRITICAL_SECTION(self);
    if (self->regs_cache != NULL) {
        cached = self->regs_cache;
        Py_INCREF(cached);
    }
    Py_END_CRITICAL_SECTION();
    if (cached != NULL) {
        return cached;
    }

    PyObject *result = PyTuple_New(self->ovec_count);
    if (result == NULL) {
        return NULL;
    }

    for (uint32_t index = 0; index < self->ovec_count; ++index) {
        Py_ssize_t start = 0;
        Py_ssize_t end = 0;
        if (match_resolve_span(self, (Py_ssize_t)index, &start, &end, 1) < 0) {
            Py_DECREF(result);
            return NULL;
        }
        PyObject *span = Py_BuildValue("(nn)", start, end);
        if (span == NULL) {
            Py_DECREF(result);
            return NULL;
        }
        PyTuple_SET_ITEM(result, index, span);
    }

    /* Match snapshots are immutable. Keep one tuple so repeated ``regs``
       reads avoid rebuilding every span; the critical section makes the
       first publication safe on free-threaded CPython. */
    Py_BEGIN_CRITICAL_SECTION(self);
    if (self->regs_cache == NULL) {
        self->regs_cache = result;
        Py_INCREF(result);
    }
    cached = self->regs_cache;
    Py_INCREF(cached);
    Py_END_CRITICAL_SECTION();
    Py_DECREF(result);
    return cached;
}

static PyObject *
match_expand_render_reference(MatchObject *self,
                              PyObject *template_obj,
                              Py_ssize_t prefix_length,
                              Py_ssize_t suffix_start,
                              Py_ssize_t group_index,
                              int *handled)
{
    *handled = 0;
    Py_ssize_t template_length = self->subject_is_bytes
        ? PyBytes_GET_SIZE(template_obj)
        : PyUnicode_GET_LENGTH(template_obj);
    if (prefix_length < 0 || suffix_start < prefix_length ||
        suffix_start > template_length || group_index < 0 ||
        (size_t)group_index >= self->ovec_count) {
        return NULL;
    }

    PyObject *group = match_get_group_value(self, group_index);
    if (group == NULL) {
        return NULL;
    }
    *handled = 1;

    if (group == Py_None) {
        Py_DECREF(group);
        group = NULL;
    }

    Py_ssize_t suffix_length = template_length - suffix_start;
    if (prefix_length == 0 && suffix_length == 0) {
        if (group != NULL) {
            return group;
        }
        return self->subject_is_bytes
            ? PyBytes_FromStringAndSize("", 0)
            : PyUnicode_New(0, 127);
    }

    Py_ssize_t group_length = group == NULL ? 0 : PyObject_Length(group);
    if (group_length < 0) {
        Py_XDECREF(group);
        return NULL;
    }
    if (group_length > PY_SSIZE_T_MAX - prefix_length - suffix_length) {
        Py_XDECREF(group);
        PyErr_NoMemory();
        return NULL;
    }
    Py_ssize_t result_length = prefix_length + group_length + suffix_length;

    if (self->subject_is_bytes) {
        PyObject *result = PyBytes_FromStringAndSize(NULL, result_length);
        if (result == NULL) {
            Py_XDECREF(group);
            return NULL;
        }
        char *output = PyBytes_AS_STRING(result);
        const char *template_data = PyBytes_AS_STRING(template_obj);
        memcpy(output, template_data, (size_t)prefix_length);
        if (group != NULL && group_length > 0) {
            memcpy(output + prefix_length,
                   PyBytes_AS_STRING(group),
                   (size_t)group_length);
        }
        memcpy(output + prefix_length + group_length,
               template_data + suffix_start,
               (size_t)suffix_length);
        Py_XDECREF(group);
        return result;
    }

    Py_UCS4 max_character = PyUnicode_MAX_CHAR_VALUE(template_obj);
    if (group != NULL) {
        Py_UCS4 group_max = PyUnicode_MAX_CHAR_VALUE(group);
        if (group_max > max_character) {
            max_character = group_max;
        }
    }
    PyObject *result = PyUnicode_New(result_length, max_character);
    if (result == NULL) {
        Py_XDECREF(group);
        return NULL;
    }
    if (prefix_length > 0 &&
        PyUnicode_CopyCharacters(result, 0, template_obj, 0, prefix_length) < 0) {
        Py_DECREF(result);
        Py_XDECREF(group);
        return NULL;
    }
    if (group != NULL && group_length > 0 &&
        PyUnicode_CopyCharacters(result, prefix_length, group, 0, group_length) < 0) {
        Py_DECREF(result);
        Py_DECREF(group);
        return NULL;
    }
    if (suffix_length > 0 &&
        PyUnicode_CopyCharacters(result,
                                 prefix_length + group_length,
                                 template_obj,
                                 suffix_start,
                                 suffix_length) < 0) {
        Py_DECREF(result);
        Py_XDECREF(group);
        return NULL;
    }
    Py_XDECREF(group);
    return result;
}

static PyObject *
match_expand_simple_numeric(MatchObject *self,
                            PyObject *template_obj,
                            Py_ssize_t slash_index,
                            Py_ssize_t template_length,
                            int *handled)
{
    *handled = 0;
    if (slash_index < 0 || slash_index + 1 >= template_length) {
        return NULL;
    }

    int digit = -1;
    if (!self->subject_is_bytes && PyUnicode_CheckExact(template_obj)) {
        Py_UCS4 character = PyUnicode_ReadChar(template_obj, slash_index + 1);
        if (character == (Py_UCS4)-1 && PyErr_Occurred()) {
            return NULL;
        }
        if (character < '1' || character > '9') {
            return NULL;
        }
        if (slash_index + 2 < template_length) {
            Py_UCS4 following = PyUnicode_ReadChar(template_obj, slash_index + 2);
            if (following == (Py_UCS4)-1 && PyErr_Occurred()) {
                return NULL;
            }
            if (following >= '0' && following <= '9') {
                return NULL;
            }
            Py_ssize_t next_slash = PyUnicode_FindChar(
                template_obj,
                '\\',
                slash_index + 2,
                template_length,
                1
            );
            if (next_slash >= 0) {
                return NULL;
            }
            if (PyErr_Occurred()) {
                return NULL;
            }
        }
        digit = (int)(character - '0');
    } else if (self->subject_is_bytes && PyBytes_CheckExact(template_obj)) {
        const unsigned char *template_data = (const unsigned char *)PyBytes_AS_STRING(template_obj);
        unsigned char character = template_data[slash_index + 1];
        if (character < '1' || character > '9') {
            return NULL;
        }
        if (slash_index + 2 < template_length) {
            unsigned char following = template_data[slash_index + 2];
            if (following >= '0' && following <= '9') {
                return NULL;
            }
            if (memchr(template_data + slash_index + 2,
                       '\\',
                       (size_t)(template_length - slash_index - 2)) != NULL) {
                return NULL;
            }
        }
        digit = (int)(character - '0');
    } else {
        return NULL;
    }

    if (digit <= 0 || (size_t)digit >= self->ovec_count) {
        return NULL;
    }
    return match_expand_render_reference(
        self, template_obj, slash_index, slash_index + 2, digit, handled
    );
}

static PyObject *
match_expand_explicit_numeric(MatchObject *self,
                              PyObject *template_obj,
                              Py_ssize_t slash_index,
                              Py_ssize_t template_length,
                              int *handled)
{
    *handled = 0;
    if (slash_index < 0 || template_length - slash_index < 5) {
        return NULL;
    }

    Py_ssize_t cursor = slash_index + 1;
    Py_ssize_t group_index = 0;
    if (!self->subject_is_bytes && PyUnicode_CheckExact(template_obj)) {
        if (PyUnicode_ReadChar(template_obj, cursor) != 'g' ||
            PyUnicode_ReadChar(template_obj, cursor + 1) != '<') {
            return NULL;
        }
        cursor += 2;
        Py_ssize_t digit_start = cursor;
        while (cursor < template_length) {
            Py_UCS4 character = PyUnicode_ReadChar(template_obj, cursor);
            if (character == '>') {
                break;
            }
            if (character < '0' || character > '9' ||
                group_index > (PY_SSIZE_T_MAX - (character - '0')) / 10) {
                return NULL;
            }
            group_index = group_index * 10 + (Py_ssize_t)(character - '0');
            cursor += 1;
        }
        if (cursor == digit_start || cursor >= template_length) {
            return NULL;
        }
        if (cursor + 1 < template_length) {
            Py_ssize_t next_slash = PyUnicode_FindChar(
                template_obj, '\\', cursor + 1, template_length, 1
            );
            if (next_slash >= 0) {
                return NULL;
            }
            if (PyErr_Occurred()) {
                return NULL;
            }
        }
    } else if (self->subject_is_bytes && PyBytes_CheckExact(template_obj)) {
        const unsigned char *template_data = (const unsigned char *)PyBytes_AS_STRING(template_obj);
        if (template_data[cursor] != 'g' || template_data[cursor + 1] != '<') {
            return NULL;
        }
        cursor += 2;
        Py_ssize_t digit_start = cursor;
        while (cursor < template_length) {
            unsigned char character = template_data[cursor];
            if (character == '>') {
                break;
            }
            if (character < '0' || character > '9' ||
                group_index > (PY_SSIZE_T_MAX - (character - '0')) / 10) {
                return NULL;
            }
            group_index = group_index * 10 + (Py_ssize_t)(character - '0');
            cursor += 1;
        }
        if (cursor == digit_start || cursor >= template_length) {
            return NULL;
        }
        if (cursor + 1 < template_length &&
            memchr(template_data + cursor + 1,
                   '\\',
                   (size_t)(template_length - cursor - 1)) != NULL) {
            return NULL;
        }
    } else {
        return NULL;
    }

    if ((size_t)group_index >= self->ovec_count) {
        return NULL;
    }
    return match_expand_render_reference(
        self, template_obj, slash_index, cursor + 1, group_index, handled
    );
}

static PyObject *
match_expand_explicit_named(MatchObject *self,
                            PyObject *template_obj,
                            Py_ssize_t slash_index,
                            Py_ssize_t template_length,
                            int *handled)
{
    *handled = 0;
    if (slash_index < 0 || template_length - slash_index < 5) {
        return NULL;
    }

    char name[129];
    Py_ssize_t cursor = slash_index + 1;
    Py_ssize_t name_length = 0;
    if (!self->subject_is_bytes && PyUnicode_CheckExact(template_obj)) {
        if (PyUnicode_ReadChar(template_obj, cursor) != 'g' ||
            PyUnicode_ReadChar(template_obj, cursor + 1) != '<') {
            return NULL;
        }
        cursor += 2;
        while (cursor < template_length) {
            Py_UCS4 character = PyUnicode_ReadChar(template_obj, cursor);
            if (character == '>') {
                break;
            }
            if (character == 0 || character > 0x7f || name_length >= 128) {
                return NULL;
            }
            name[name_length++] = (char)character;
            cursor += 1;
        }
        if (name_length == 0 || cursor >= template_length) {
            return NULL;
        }
        if (cursor + 1 < template_length) {
            Py_ssize_t next_slash = PyUnicode_FindChar(
                template_obj, '\\', cursor + 1, template_length, 1
            );
            if (next_slash >= 0) {
                return NULL;
            }
            if (PyErr_Occurred()) {
                return NULL;
            }
        }
    } else if (self->subject_is_bytes && PyBytes_CheckExact(template_obj)) {
        const unsigned char *template_data = (const unsigned char *)PyBytes_AS_STRING(template_obj);
        if (template_data[cursor] != 'g' || template_data[cursor + 1] != '<') {
            return NULL;
        }
        cursor += 2;
        while (cursor < template_length) {
            unsigned char character = template_data[cursor];
            if (character == '>') {
                break;
            }
            if (character == 0 || character > 0x7f || name_length >= 128) {
                return NULL;
            }
            name[name_length++] = (char)character;
            cursor += 1;
        }
        if (name_length == 0 || cursor >= template_length) {
            return NULL;
        }
        if (cursor + 1 < template_length &&
            memchr(template_data + cursor + 1,
                   '\\',
                   (size_t)(template_length - cursor - 1)) != NULL) {
            return NULL;
        }
    } else {
        return NULL;
    }

    name[name_length] = '\0';
    Py_ssize_t group_index = -1;
    if (!match_named_capture_index(self, name, &group_index) ||
        (size_t)group_index >= self->ovec_count) {
        return NULL;
    }
    return match_expand_render_reference(
        self, template_obj, slash_index, cursor + 1, group_index, handled
    );
}

typedef struct {
    Py_ssize_t slash_index;
    Py_ssize_t reference_end;
    Py_ssize_t group_index;
    int literal_backslash;
} MatchExpandToken;

static int
match_expand_parse_reference(MatchObject *self,
                             PyObject *template_obj,
                             Py_ssize_t slash_index,
                             Py_ssize_t template_length,
                             MatchExpandToken *reference)
{
    if (slash_index < 0 || slash_index + 1 >= template_length) {
        return 0;
    }

    Py_UCS4 following = self->subject_is_bytes
        ? (unsigned char)PyBytes_AS_STRING(template_obj)[slash_index + 1]
        : PyUnicode_ReadChar(template_obj, slash_index + 1);
    if (following == '\\') {
        reference->slash_index = slash_index;
        reference->reference_end = slash_index + 2;
        reference->group_index = -1;
        reference->literal_backslash = 1;
        return 1;
    }
    if (following >= '1' && following <= '9') {
        if (slash_index + 2 < template_length) {
            Py_UCS4 next = self->subject_is_bytes
                ? (unsigned char)PyBytes_AS_STRING(template_obj)[slash_index + 2]
                : PyUnicode_ReadChar(template_obj, slash_index + 2);
            if (next >= '0' && next <= '9') {
                return 0;
            }
        }
        Py_ssize_t group_index = (Py_ssize_t)(following - '0');
        if ((size_t)group_index >= self->ovec_count) {
            return 0;
        }
        reference->slash_index = slash_index;
        reference->reference_end = slash_index + 2;
        reference->group_index = group_index;
        reference->literal_backslash = 0;
        return 1;
    }

    if (following != 'g' || slash_index + 4 >= template_length) {
        return 0;
    }
    Py_UCS4 opener = self->subject_is_bytes
        ? (unsigned char)PyBytes_AS_STRING(template_obj)[slash_index + 2]
        : PyUnicode_ReadChar(template_obj, slash_index + 2);
    if (opener != '<') {
        return 0;
    }

    char name[129];
    Py_ssize_t name_length = 0;
    Py_ssize_t numeric_index = 0;
    int is_numeric = 1;
    Py_ssize_t cursor = slash_index + 3;
    while (cursor < template_length) {
        Py_UCS4 character = self->subject_is_bytes
            ? (unsigned char)PyBytes_AS_STRING(template_obj)[cursor]
            : PyUnicode_ReadChar(template_obj, cursor);
        if (character == '>') {
            break;
        }
        if (character == 0 || character > 0x7f || name_length >= 128) {
            return 0;
        }
        name[name_length++] = (char)character;
        if (character < '0' || character > '9') {
            is_numeric = 0;
        } else if (is_numeric) {
            if (numeric_index >
                (PY_SSIZE_T_MAX - (Py_ssize_t)(character - '0')) / 10) {
                return 0;
            }
            numeric_index = numeric_index * 10 +
                (Py_ssize_t)(character - '0');
        }
        cursor += 1;
    }
    if (name_length == 0 || cursor >= template_length) {
        return 0;
    }

    Py_ssize_t group_index = -1;
    if (is_numeric) {
        if ((size_t)numeric_index >= self->ovec_count) {
            return 0;
        }
        group_index = numeric_index;
    } else {
        name[name_length] = '\0';
        if (!match_named_capture_index(self, name, &group_index) ||
            (size_t)group_index >= self->ovec_count) {
            return 0;
        }
    }
    reference->slash_index = slash_index;
    reference->reference_end = cursor + 1;
    reference->group_index = group_index;
    reference->literal_backslash = 0;
    return 1;
}

static int
match_expand_checked_add(Py_ssize_t *total, Py_ssize_t value)
{
    if (value < 0 || *total > PY_SSIZE_T_MAX - value) {
        PyErr_NoMemory();
        return -1;
    }
    *total += value;
    return 0;
}

#define MATCH_EXPAND_MAX_TOKENS 8

static PyObject *
match_expand_multiple_tokens(MatchObject *self,
                             PyObject *template_obj,
                             Py_ssize_t first_slash,
                             Py_ssize_t template_length,
                             int *handled)
{
    *handled = 0;
    MatchExpandToken references[MATCH_EXPAND_MAX_TOKENS] = {{0}};
    PyObject *groups[MATCH_EXPAND_MAX_TOKENS] = {NULL};
    Py_ssize_t group_offsets[MATCH_EXPAND_MAX_TOKENS] = {0};
    Py_ssize_t group_lengths[MATCH_EXPAND_MAX_TOKENS] = {0};
    Py_ssize_t reference_count = 0;
    Py_ssize_t slash_index = first_slash;

    while (slash_index >= 0) {
        if (reference_count >= MATCH_EXPAND_MAX_TOKENS ||
            !match_expand_parse_reference(
                self,
                template_obj,
                slash_index,
                template_length,
                &references[reference_count])) {
            return NULL;
        }
        Py_ssize_t search_start =
            references[reference_count].reference_end;
        reference_count += 1;
        if (self->subject_is_bytes) {
            const char *input = PyBytes_AS_STRING(template_obj);
            const char *found = memchr(
                input + search_start,
                '\\',
                (size_t)(template_length - search_start)
            );
            slash_index = found == NULL
                ? -1 : (Py_ssize_t)(found - input);
        } else {
            slash_index = PyUnicode_FindChar(
                template_obj, '\\', search_start, template_length, 1
            );
            if (slash_index < 0 && PyErr_Occurred()) {
                return NULL;
            }
        }
    }
    if (reference_count < 2 && !references[0].literal_backslash) {
        return NULL;
    }

    Py_ssize_t result_length = 0;
    Py_ssize_t literal_start = 0;
    int direct_groups = self->subject_is_bytes || PyUnicode_IS_ASCII(self->subject);
    Py_UCS4 max_character = self->subject_is_bytes
        ? 0 : PyUnicode_MAX_CHAR_VALUE(template_obj);
    for (Py_ssize_t i = 0; i < reference_count; ++i) {
        if (references[i].literal_backslash) {
            group_offsets[i] = 0;
            group_lengths[i] = 1;
        } else {
            size_t offset_index = (size_t)references[i].group_index * 2;
            Py_ssize_t group_start = self->ovector[offset_index];
            Py_ssize_t group_end = self->ovector[offset_index + 1];
            if (group_start < 0 || group_end < 0) {
                group_offsets[i] = 0;
                group_lengths[i] = 0;
            } else if (group_end < group_start ||
                       group_end > self->utf8_length) {
                PyErr_SetString(PyExc_RuntimeError, "invalid capture offsets");
                goto error;
            } else if (direct_groups) {
                group_offsets[i] = group_start;
                group_lengths[i] = group_end - group_start;
            } else {
                groups[i] = match_get_group_value(
                    self, references[i].group_index
                );
                if (groups[i] == NULL) {
                    goto error;
                }
                group_lengths[i] = PyObject_Length(groups[i]);
                if (group_lengths[i] < 0) {
                    goto error;
                }
                if (!self->subject_is_bytes &&
                    PyUnicode_MAX_CHAR_VALUE(groups[i]) > max_character) {
                    max_character = PyUnicode_MAX_CHAR_VALUE(groups[i]);
                }
            }
        }
        Py_ssize_t literal_length = references[i].slash_index - literal_start;
        if (match_expand_checked_add(&result_length, literal_length) < 0 ||
            match_expand_checked_add(&result_length, group_lengths[i]) < 0) {
            goto error;
        }
        literal_start = references[i].reference_end;
    }
    if (match_expand_checked_add(
            &result_length, template_length - literal_start) < 0) {
        goto error;
    }
    *handled = 1;

    if (self->subject_is_bytes) {
        PyObject *result = PyBytes_FromStringAndSize(NULL, result_length);
        if (result == NULL) {
            goto error;
        }
        char *output = PyBytes_AS_STRING(result);
        const char *input = PyBytes_AS_STRING(template_obj);
        Py_ssize_t output_offset = 0;
        literal_start = 0;
        for (Py_ssize_t i = 0; i < reference_count; ++i) {
            Py_ssize_t literal_length =
                references[i].slash_index - literal_start;
            if (literal_length > 0) {
                memcpy(output + output_offset,
                       input + literal_start,
                       (size_t)literal_length);
                output_offset += literal_length;
            }
            if (group_lengths[i] > 0) {
                if (references[i].literal_backslash) {
                    output[output_offset] = '\\';
                } else {
                    const char *group_data = direct_groups
                        ? self->utf8_data + group_offsets[i]
                        : PyBytes_AS_STRING(groups[i]);
                    memcpy(output + output_offset,
                           group_data,
                           (size_t)group_lengths[i]);
                }
                output_offset += group_lengths[i];
            }
            literal_start = references[i].reference_end;
        }
        Py_ssize_t suffix_length = template_length - literal_start;
        if (suffix_length > 0) {
            memcpy(output + output_offset,
                   input + literal_start,
                   (size_t)suffix_length);
        }
        for (Py_ssize_t i = 0; i < reference_count; ++i) {
            Py_XDECREF(groups[i]);
        }
        return result;
    }

    PyObject *result = PyUnicode_New(result_length, max_character);
    if (result == NULL) {
        goto error;
    }
    Py_ssize_t output_offset = 0;
    literal_start = 0;
    for (Py_ssize_t i = 0; i < reference_count; ++i) {
        Py_ssize_t literal_length = references[i].slash_index - literal_start;
        if (literal_length > 0) {
            if (PyUnicode_CopyCharacters(result,
                                         output_offset,
                                         template_obj,
                                         literal_start,
                                         literal_length) < 0) {
                Py_DECREF(result);
                goto error;
            }
            output_offset += literal_length;
        }
        if (group_lengths[i] > 0) {
            if (references[i].literal_backslash) {
                if (PyUnicode_WriteChar(result, output_offset, '\\') < 0) {
                    Py_DECREF(result);
                    goto error;
                }
            } else {
                PyObject *group_source = direct_groups
                    ? self->subject : groups[i];
                if (PyUnicode_CopyCharacters(result,
                                             output_offset,
                                             group_source,
                                             group_offsets[i],
                                             group_lengths[i]) < 0) {
                    Py_DECREF(result);
                    goto error;
                }
            }
            output_offset += group_lengths[i];
        }
        literal_start = references[i].reference_end;
    }
    Py_ssize_t suffix_length = template_length - literal_start;
    if (suffix_length > 0 &&
        PyUnicode_CopyCharacters(result,
                                 output_offset,
                                 template_obj,
                                 literal_start,
                                 suffix_length) < 0) {
        Py_DECREF(result);
        goto error;
    }
    for (Py_ssize_t i = 0; i < reference_count; ++i) {
        Py_XDECREF(groups[i]);
    }
    return result;

error:
    for (Py_ssize_t i = 0; i < reference_count; ++i) {
        Py_XDECREF(groups[i]);
    }
    return NULL;
}

static PyObject *
Match_expand(MatchObject *self, PyObject *template_obj)
{
    /* A template without a backslash has no group references or escapes.
       Return its validated text directly instead of importing the Python
       parser and allocating its intermediate representation.  This mirrors
       ``re.Match.expand`` for literal text while keeping subclass conversion
       in PyUnicode_FromObject. */
    if (!self->subject_is_bytes && PyUnicode_Check(template_obj)) {
        Py_ssize_t template_length = PyUnicode_GET_LENGTH(template_obj);
        Py_ssize_t slash_index = PyUnicode_FindChar(
            template_obj, '\\', 0, template_length, 1
        );
        if (slash_index < 0 && !PyErr_Occurred()) {
            return PyUnicode_FromObject(template_obj);
        }
        if (slash_index >= 0 && PyUnicode_CheckExact(template_obj)) {
            int handled = 0;
            PyObject *result = match_expand_simple_numeric(
                self, template_obj, slash_index, template_length, &handled
            );
            if (handled || result != NULL || PyErr_Occurred()) {
                return result;
            }
            result = match_expand_explicit_numeric(
                self, template_obj, slash_index, template_length, &handled
            );
            if (handled || result != NULL || PyErr_Occurred()) {
                return result;
            }
            result = match_expand_explicit_named(
                self, template_obj, slash_index, template_length, &handled
            );
            if (handled || result != NULL || PyErr_Occurred()) {
                return result;
            }
            result = match_expand_multiple_tokens(
                self, template_obj, slash_index, template_length, &handled
            );
            if (handled || result != NULL || PyErr_Occurred()) {
                return result;
            }
        }
        PyErr_Clear();
    }
    if (self->subject_is_bytes &&
        (PyBytes_Check(template_obj) || PyByteArray_Check(template_obj))) {
        PyObject *template_snapshot = NULL;
        if (PyByteArray_Check(template_obj)) {
            /* A bytearray can be resized or freed by another thread while we
             * scan its raw buffer, so snapshot it to immutable bytes under
             * the object's critical section before touching the data. */
            Py_BEGIN_CRITICAL_SECTION(template_obj);
            template_snapshot = PyBytes_FromStringAndSize(
                PyByteArray_AS_STRING(template_obj),
                PyByteArray_GET_SIZE(template_obj));
            Py_END_CRITICAL_SECTION();
            if (template_snapshot == NULL) {
                return NULL;
            }
        }
        const char *template_data = template_snapshot != NULL
            ? PyBytes_AS_STRING(template_snapshot)
            : PyBytes_AS_STRING(template_obj);
        Py_ssize_t template_length = template_snapshot != NULL
            ? PyBytes_GET_SIZE(template_snapshot)
            : PyBytes_GET_SIZE(template_obj);
        const char *slash = memchr(template_data, '\\', (size_t)template_length);
        if (slash == NULL) {
            if (template_snapshot != NULL) {
                return template_snapshot;
            }
            return PyBytes_FromObject(template_obj);
        }
        Py_XDECREF(template_snapshot);
        if (PyBytes_CheckExact(template_obj)) {
            int handled = 0;
            PyObject *result = match_expand_simple_numeric(
                self,
                template_obj,
                (Py_ssize_t)(slash - template_data),
                template_length,
                &handled
            );
            if (handled || result != NULL || PyErr_Occurred()) {
                return result;
            }
            result = match_expand_explicit_numeric(
                self,
                template_obj,
                (Py_ssize_t)(slash - template_data),
                template_length,
                &handled
            );
            if (handled || result != NULL || PyErr_Occurred()) {
                return result;
            }
            result = match_expand_explicit_named(
                self,
                template_obj,
                (Py_ssize_t)(slash - template_data),
                template_length,
                &handled
            );
            if (handled || result != NULL || PyErr_Occurred()) {
                return result;
            }
            result = match_expand_multiple_tokens(
                self,
                template_obj,
                (Py_ssize_t)(slash - template_data),
                template_length,
                &handled
            );
            if (handled || result != NULL || PyErr_Occurred()) {
                return result;
            }
        }
    }

    /* Delegate template parsing to the Python compatibility helper. */
    PyObject *module = PyImport_ImportModule("pcre.re_compat");
    if (module == NULL) {
        return NULL;
    }

    /* GetAttr returns a strong reference.  A borrowed dict lookup here could
       be freed by a concurrent rebind of the module attribute (monkeypatch,
       reload) before the INCREF on free-threaded builds. */
    PyObject *helper = PyObject_GetAttrString(module, "expand_match_template");
    Py_DECREF(module);
    if (helper == NULL) {
        return NULL;
    }

    PyObject *result = PyObject_CallFunctionObjArgs(
        helper,
        (PyObject *)self,
        template_obj,
        NULL
    );
    Py_DECREF(helper);
    return result;
}

static PyObject *
Match_subscript(MatchObject *self, PyObject *key)
{
    Py_ssize_t index = 0;
    if (resolve_group_key(self, key, &index) < 0) {
        return NULL;
    }
    return match_get_group_value(self, index);
}

static PyObject *
Match_copy(MatchObject *self, PyObject *Py_UNUSED(args))
{
    return Py_NewRef(self);
}

static PyObject *
Match_deepcopy(MatchObject *self, PyObject *Py_UNUSED(memo))
{
    return Py_NewRef(self);
}

static int
match_set_public_pattern(MatchObject *self, PyObject *public_pattern)
{
    /* The high-level wrapper reuses this C object and swaps in its owner here. */
    PyObject *old_pattern = NULL;
    Py_BEGIN_CRITICAL_SECTION(self);
    old_pattern = self->public_pattern;
    if (public_pattern != NULL) {
        Py_INCREF(public_pattern);
    }
    self->public_pattern = public_pattern;
    Py_END_CRITICAL_SECTION();
    Py_XDECREF(old_pattern);
    return 0;
}

static PyMethodDef Match_methods[] = {
    {"group", (PyCFunction)(void(*)(void))Match_group_fast, METH_FASTCALL, PyDoc_STR("Return one or more capture groups.")},
    {"groups", (PyCFunction)Match_groups, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Return all capture groups as a tuple." )},
    {"groupdict", (PyCFunction)Match_groupdict, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Return a dict for named capture groups." )},
    {"span", (PyCFunction)(void(*)(void))Match_span_fast, METH_FASTCALL, PyDoc_STR("Return the (start, end) span for a group." )},
    {"start", (PyCFunction)(void(*)(void))Match_start_fast, METH_FASTCALL, PyDoc_STR("Return the start index for a group." )},
    {"end", (PyCFunction)(void(*)(void))Match_end_fast, METH_FASTCALL, PyDoc_STR("Return the end index for a group." )},
    {"expand", (PyCFunction)Match_expand, METH_O, PyDoc_STR("Apply a replacement template to the match." )},
    {"__copy__", (PyCFunction)Match_copy, METH_NOARGS, NULL},
    {"__deepcopy__", (PyCFunction)Match_deepcopy, METH_O, NULL},
    {NULL, NULL, 0, NULL},
};

static PyMappingMethods Match_as_mapping = {
    .mp_subscript = (binaryfunc)Match_subscript,
};

static PyGetSetDef Match_getset[] = {
    {"re", (getter)Match_get_re, NULL, PyDoc_STR("Pattern object used for the match."), NULL},
    {"string", (getter)Match_get_string, NULL, PyDoc_STR("Original subject."), NULL},
    {"pos", (getter)Match_get_pos, NULL, PyDoc_STR("Original search start position."), NULL},
    {"endpos", (getter)Match_get_endpos, NULL, PyDoc_STR("Original search end position."), NULL},
    {"lastindex", (getter)Match_get_lastindex, NULL, PyDoc_STR("Index of the last matched capturing group."), NULL},
    {"lastgroup", (getter)Match_get_lastgroup, NULL, PyDoc_STR("Name of the last matched capturing group."), NULL},
    {"regs", (getter)Match_get_regs, NULL, PyDoc_STR("Tuple of span pairs for the whole match and each group."), NULL},
    {NULL, NULL, NULL, NULL, NULL},
};

PyTypeObject MatchType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "pcre.Match",
    .tp_basicsize = sizeof(MatchObject),
    .tp_dealloc = (destructor)Match_dealloc,
    .tp_repr = (reprfunc)Match_repr,
    .tp_flags = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_GC,
    .tp_traverse = (traverseproc)Match_traverse,
    .tp_clear = (inquiry)Match_clear,
    .tp_free = PyObject_GC_Del,
    .tp_methods = Match_methods,
    .tp_getset = Match_getset,
    .tp_as_mapping = &Match_as_mapping,
    .tp_doc = "Match object returned by PCRE2 operations.",
};

typedef struct {
    PyObject_HEAD
    PatternObject *pattern;
    PyObject *subject;
    PyObject *utf8_owner;
    int subject_is_bytes;
    Py_ssize_t subject_length_bytes;
    Py_ssize_t logical_length;
    Py_ssize_t origin_pos;
    Py_ssize_t current_pos;
    Py_ssize_t current_byte;
    Py_ssize_t resolved_end;
    Py_ssize_t resolved_end_byte;
    int has_endpos;
    uint32_t base_options;
    MatchLimits match_limits;
    int exhausted;
    pcre2_match_data *match_data;
    pcre2_match_context *match_context;
    pcre2_jit_stack *jit_stack;
    JitStackLimits jit_stack_limits;
    const char *utf8_data;
    Py_ssize_t byte_to_index_cached_byte;
    Py_ssize_t byte_to_index_cached_index;
    Py_ssize_t index_to_byte_cached_index;
    Py_ssize_t index_to_byte_cached_byte;
    int utf8_is_ascii;
    PyObject *public_pattern;
    GlobalMatchRetry retry;
    /* Serializes iternext on every build: even with the GIL, the match call
     * can release it (PCRE2_CALL_MAYBE_RELEASE_GIL), letting a second thread
     * run pcre2_match concurrently on the same match_data. */
#if PY_VERSION_HEX >= 0x030D0000
    PyMutex lock;
#else
    PyThread_type_lock lock;
#endif
} FindIterObject;

/*
 * Iteration over Unicode subjects frequently needs byte<->code-point
 * conversions. These caches keep the common forward-only scan cheap rather than
 * rescanning the full subject for every match.
 */
static MatchObject *create_match_object(PatternObject *pattern,
                                        PyObject *subject_obj,
                                        PyObject *utf8_owner,
                                        const char *utf8_data,
                                        Py_ssize_t utf8_length,
                                        Py_ssize_t pos,
                                        Py_ssize_t endpos,
                                        uint32_t ovec_count,
                                        PCRE2_SIZE *ovector,
                                        uint32_t replay_options,
                                        MatchLimits replay_limits,
                                        Py_ssize_t exec_start,
                                        Py_ssize_t exec_length,
                                        Py_ssize_t exec_offset_limit,
                                        int exec_use_offset_limit,
                                        Py_ssize_t group_zero_start,
                                        Py_ssize_t group_zero_end);


static inline Py_ssize_t
utf8_index_to_offset_fast(const char *data, Py_ssize_t data_len, Py_ssize_t index)
{
    /* Walk UTF-8 once, collapsing ASCII runs so index->byte conversion stays cheap. */
    if (index <= 0) {
        return 0;
    }

    Py_ssize_t offset = 0;
    while (index > 0 && offset < data_len) {
        Py_ssize_t remaining_bytes = data_len - offset;
        Py_ssize_t ascii_run = ascii_prefix_length(data + offset, remaining_bytes);
        if (ascii_run > 0) {
            if (ascii_run > index) {
                ascii_run = index;
            }
            offset += ascii_run;
            index -= ascii_run;
            continue;
        }

        unsigned char lead = (unsigned char)data[offset];
        Py_ssize_t char_bytes = 1;
        if ((lead & 0xE0) == 0xC0) {
            char_bytes = 2;
        } else if ((lead & 0xF0) == 0xE0) {
            char_bytes = 3;
        } else if ((lead & 0xF8) == 0xF0) {
            char_bytes = 4;
        }

        if (char_bytes > remaining_bytes) {
            char_bytes = remaining_bytes;
        }

        offset += char_bytes;
        index -= 1;
    }

    if (offset > data_len) {
        offset = data_len;
    }
    return offset;
}

static Py_ssize_t
finditer_byte_to_index(FindIterObject *self, Py_ssize_t target_byte)
{
    /* Convert a byte offset back to a code-point index using the forward cache. */
    if (target_byte < 0) {
        self->byte_to_index_cached_index = 0;
        self->byte_to_index_cached_byte = 0;
        return 0;
    }

    if (target_byte > self->subject_length_bytes) {
        target_byte = self->subject_length_bytes;
    }

    if (self->subject_is_bytes || self->utf8_is_ascii) {
        self->byte_to_index_cached_index = target_byte;
        self->byte_to_index_cached_byte = target_byte;
        return target_byte;
    }

    /* Equal targets are already answered by the cache.  Resetting on equality
     * makes every finditer() match rescan from byte 0, turning a linear scan
     * over non-ASCII text into O(n^2). */
    if (target_byte < self->byte_to_index_cached_byte) {
        self->byte_to_index_cached_index = 0;
        self->byte_to_index_cached_byte = 0;
    }

    Py_ssize_t index = self->byte_to_index_cached_index;
    Py_ssize_t byte_offset = self->byte_to_index_cached_byte;
    const char *ptr = self->utf8_data + byte_offset;

    while (byte_offset < target_byte) {
        Py_ssize_t remaining = target_byte - byte_offset;
        unsigned char lead = (unsigned char)*ptr;

        if (lead < 0x80) {
            Py_ssize_t ascii_run = ascii_prefix_length(ptr, remaining);
            if (ascii_run > 0) {
                byte_offset += ascii_run;
                index += ascii_run;
                ptr += ascii_run;
                continue;
            }
        }

        Py_ssize_t char_bytes = 1;
        if ((lead & 0xE0) == 0xC0) {
            char_bytes = 2;
        } else if ((lead & 0xF0) == 0xE0) {
            char_bytes = 3;
        } else if ((lead & 0xF8) == 0xF0) {
            char_bytes = 4;
        }

        if (byte_offset + char_bytes > target_byte) {
            byte_offset = target_byte;
            break;
        }

        ptr += char_bytes;
        byte_offset += char_bytes;
        index += 1;
    }

    self->byte_to_index_cached_byte = byte_offset;
    if (byte_offset == self->subject_length_bytes) {
        self->byte_to_index_cached_index = self->logical_length;
        return self->logical_length;
    }

    self->byte_to_index_cached_index = index;
    return index;
}

static Py_ssize_t
finditer_index_to_byte(FindIterObject *self, Py_ssize_t target_index)
{
    /* Convert a code-point index to a byte offset using the forward cache. */
    if (target_index < 0) {
        self->index_to_byte_cached_index = 0;
        self->index_to_byte_cached_byte = 0;
        return 0;
    }

    if (target_index > self->logical_length) {
        target_index = self->logical_length;
    }

    if (self->subject_is_bytes || self->utf8_is_ascii) {
        self->index_to_byte_cached_index = target_index;
        self->index_to_byte_cached_byte = target_index;
        return target_index;
    }

    /* See finditer_byte_to_index: equality is a cache hit, not a reset. */
    if (target_index < self->index_to_byte_cached_index) {
        self->index_to_byte_cached_index = 0;
        self->index_to_byte_cached_byte = 0;
    }

    Py_ssize_t index = self->index_to_byte_cached_index;
    Py_ssize_t byte_offset = self->index_to_byte_cached_byte;
    const char *ptr = self->utf8_data + byte_offset;

    while (index < target_index) {
        Py_ssize_t remaining_chars = target_index - index;
        Py_ssize_t remaining_bytes = self->subject_length_bytes - byte_offset;
        if (remaining_bytes <= 0) {
            break;
        }

        unsigned char lead = (unsigned char)*ptr;

        if (lead < 0x80) {
            Py_ssize_t ascii_run = ascii_prefix_length(ptr, remaining_bytes);
            if (ascii_run > 0) {
                if (ascii_run >= remaining_chars) {
                    byte_offset += remaining_chars;
                    index += remaining_chars;
                    ptr += remaining_chars;
                    break;
                }
                byte_offset += ascii_run;
                index += ascii_run;
                ptr += ascii_run;
                continue;
            }
        }

        Py_ssize_t char_bytes = 1;
        if ((lead & 0xE0) == 0xC0) {
            char_bytes = 2;
        } else if ((lead & 0xF0) == 0xE0) {
            char_bytes = 3;
        } else if ((lead & 0xF8) == 0xF0) {
            char_bytes = 4;
        }

        if (remaining_bytes < char_bytes) {
            byte_offset += remaining_bytes;
            break;
        }

        ptr += char_bytes;
        byte_offset += char_bytes;
        index += 1;
    }

    self->index_to_byte_cached_index = index;
    self->index_to_byte_cached_byte = byte_offset;
    return byte_offset;
}

static void
finditer_release_match_state(FindIterObject *self)
{
    if (self->match_data != NULL) {
        match_data_cache_release(self->match_data);
        self->match_data = NULL;
    }
    if (self->match_context != NULL) {
        pcre2_match_context_free(self->match_context);
        self->match_context = NULL;
    }
    if (self->jit_stack != NULL) {
        jit_stack_cache_release(self->jit_stack, &self->jit_stack_limits);
        self->jit_stack = NULL;
    }
}

typedef struct {
    PyObject *public_pattern;
    PyObject *pattern;
    PyObject *subject;
    PyObject *utf8_owner;
} FindIterOwners;

static FindIterOwners
finditer_take_owners(FindIterObject *self)
{
    FindIterOwners owners = {
        self->public_pattern,
        (PyObject *)self->pattern,
        self->subject,
        self->utf8_owner,
    };
    self->public_pattern = NULL;
    self->pattern = NULL;
    self->subject = NULL;
    self->utf8_owner = NULL;
    self->utf8_data = NULL;
    return owners;
}

static void
finditer_release_owners(FindIterOwners owners)
{
    Py_XDECREF(owners.public_pattern);
    Py_XDECREF(owners.pattern);
    Py_XDECREF(owners.subject);
    Py_XDECREF(owners.utf8_owner);
}

static void
FindIter_dealloc(FindIterObject *self)
{
    PyObject_GC_UnTrack(self);
    finditer_release_match_state(self);
#if PY_VERSION_HEX < 0x030D0000
    if (self->lock != NULL) {
        PyThread_free_lock(self->lock);
        self->lock = NULL;
    }
#endif
    finditer_release_owners(finditer_take_owners(self));
    Py_TYPE(self)->tp_free((PyObject *)self);
}

static PyObject *
FindIter_iter(PyObject *self)
{
    Py_INCREF(self);
    return self;
}

/* Allocate match data on demand and preserve the live context if the
 * iterator previously released an oversized allocation. */
static int
finditer_prepare_match_state(FindIterObject *self)
{
    self->match_data = match_data_cache_acquire(self->pattern);
    if (self->match_data == NULL) {
        if (!PyErr_Occurred()) {
            PyErr_NoMemory();
        }
        return -1;
    }

    int use_jit = use_direct_jit(self->pattern, self->base_options);
    int use_offset_limit = self->has_endpos &&
        self->resolved_end_byte != self->subject_length_bytes &&
        offset_limit_option_enabled();
    if (self->match_context == NULL &&
        (use_jit || use_offset_limit || match_limits_custom(self->match_limits))) {
        self->match_context = pcre2_match_context_create(NULL);
        if (self->match_context == NULL) {
            PyErr_NoMemory();
            return -1;
        }
        match_limits_apply(self->match_context, self->match_limits);
#if defined(PCRE2_USE_OFFSET_LIMIT)
        if (use_offset_limit) {
            int rc = pcre2_set_offset_limit(self->match_context, (PCRE2_SIZE)self->resolved_end_byte);
            if (rc < 0) {
                raise_pcre_error("set_offset_limit", rc, 0);
                return -1;
            }
            self->base_options |= PCRE2_USE_OFFSET_LIMIT;
        }
#endif
    }

    if (use_jit && self->jit_stack == NULL) {
        self->jit_stack = jit_stack_cache_acquire(&self->jit_stack_limits);
        if (self->jit_stack == NULL) {
            if (!PyErr_Occurred()) {
                PyErr_NoMemory();
            }
            return -1;
        }
        pcre2_jit_stack_assign(self->match_context, NULL, self->jit_stack);
    }
    return 0;
}

static PyObject *
FindIter_iternext_unlocked(FindIterObject *self)
{
retry:
    if (self->exhausted) {
        return NULL;
    }

    if (self->current_pos > self->logical_length) {
        goto exhausted;
    }

    if (self->has_endpos && self->current_pos > self->resolved_end) {
        goto exhausted;
    }

    if (self->current_byte > self->subject_length_bytes) {
        goto exhausted;
    }

    if (self->match_data == NULL && finditer_prepare_match_state(self) < 0) {
        goto exhausted;
    }

    const char *buffer = self->utf8_data;
    uint32_t options = self->base_options;
    if (self->retry == GLOBAL_RETRY_NONEMPTY) {
        options |= PCRE2_NOTEMPTY_ATSTART | PCRE2_ANCHORED;
    }
    int rc = 0;
    PCRE2_SIZE exec_length = (PCRE2_SIZE)self->subject_length_bytes;
    uint32_t available_pairs = 0;
    PCRE2_SIZE *ovector = NULL;
    uint64_t expected_pairs = 0;

    if (self->has_endpos && self->resolved_end_byte < self->subject_length_bytes && !offset_limit_option_enabled()) {
        exec_length = (PCRE2_SIZE)self->resolved_end_byte;
        if (exec_length < (PCRE2_SIZE)self->current_byte) {
            exec_length = (PCRE2_SIZE)self->current_byte;
        }
    }

    int use_jit = use_direct_jit(self->pattern, options) && self->retry != GLOBAL_RETRY_NONEMPTY;
    /* Set when the JIT stack was exhausted: the interpreter retry must pass
     * PCRE2_NO_JIT so pcre2_match() cannot re-enter the same JIT code. */
    int interpreter_no_jit = 0;
    if (use_jit && self->subject_is_bytes &&
        (self->pattern->compile_options & PCRE2_UTF) != 0 &&
        !(self->base_options & PCRE2_NO_UTF_CHECK)) {
        /* Partial range of a UTF bytes subject: only the interpreter path
         * validates pos/endpos character boundaries (see Pattern_execute). */
        use_jit = 0;
    }
    if (use_jit) {
        if (self->match_context == NULL) {
            self->match_context = pcre2_match_context_create(NULL);
            if (self->match_context == NULL) {
                PyErr_NoMemory();
                return NULL;
            }
            match_limits_apply(self->match_context, self->match_limits);
            if (self->jit_stack == NULL) {
                self->jit_stack = jit_stack_cache_acquire(&self->jit_stack_limits);
                if (self->jit_stack == NULL) {
                    PyErr_NoMemory();
                    return NULL;
                }
            }
            pcre2_jit_stack_assign(self->match_context, NULL, self->jit_stack);
        }
        PCRE2_JIT_CALL_MAYBE_RELEASE_GIL(pcre2_jit_match(self->pattern->code,
                                                     (PCRE2_SPTR)buffer,
                                                     exec_length,
                                                     (PCRE2_SIZE)self->current_byte,
                                                     options | self->pattern->inline_match_options,
                                                     self->match_data,
                                                     self->match_context),
                                                   exec_length);

        if (rc == PCRE2_ERROR_JIT_BADOPTION || rc == PCRE2_ERROR_BADOPTION) {
            pattern_jit_set(self->pattern, 0);
            use_jit = 0;
            if (self->jit_stack != NULL) {
                if (self->match_context != NULL) {
                    pcre2_jit_stack_assign(self->match_context, NULL, NULL);
                }
                jit_stack_cache_release(self->jit_stack, &self->jit_stack_limits);
                self->jit_stack = NULL;
            }
        } else if (rc == PCRE2_ERROR_JIT_STACKLIMIT) {
            /* The subject needs more JIT stack than the cache grants.  The
             * interpreter has no such limit, so retry this call there
             * instead of surfacing an error from iteration. */
            use_jit = 0;
            interpreter_no_jit = 1;
        } else if (rc == PCRE2_ERROR_NOMATCH) {
            goto no_match;
        } else if (rc < 0) {
            PCRE2_SIZE error_offset = pcre2_get_startchar(self->match_data);
            raise_pcre_error("jit_match", rc, error_offset);
            goto exhausted;
        } else if (rc >= 0) {
            goto matched;
        }
    }

    if (!use_jit) {
        pcre2_code *code = pattern_interpreter_code(self->pattern, options);
        if (code == NULL) {
            return NULL;
        }
        uint32_t interpreter_options = options;
        if (interpreter_no_jit) {
            interpreter_options |= PCRE2_NO_JIT;
        }
        PCRE2_CALL_MAYBE_RELEASE_GIL(pcre2_match(code,
                                                 (PCRE2_SPTR)buffer,
                                                 exec_length,
                                                 (PCRE2_SIZE)self->current_byte,
                                                 interpreter_options,
                                                 self->match_data,
                                                 self->match_context),
                                               exec_length);

        if (rc == PCRE2_ERROR_NOMATCH) {
            goto no_match;
        }

        if (rc < 0) {
            PCRE2_SIZE error_offset = pcre2_get_startchar(self->match_data);
            raise_pcre_error("match", rc, error_offset);
            goto exhausted;
        }
    }

matched:
    available_pairs = pcre2_get_ovector_count(self->match_data);
    ovector = pcre2_get_ovector_pointer(self->match_data);
    if (ovector == NULL || available_pairs == 0) {
        PyErr_SetString(PyExc_RuntimeError, "PCRE2 returned empty match data");
        goto exhausted;
    }

    expected_pairs = (uint64_t)self->pattern->capture_count + 1;
    if (expected_pairs == 0 || expected_pairs > available_pairs) {
        expected_pairs = available_pairs;
    }

    Py_ssize_t start_byte = (Py_ssize_t)ovector[0];
    Py_ssize_t end_byte = (Py_ssize_t)ovector[1];

    if (self->retry == GLOBAL_RETRY_EMPTY &&
        start_byte == self->current_byte && end_byte == self->current_byte) {
        self->retry = GLOBAL_RETRY_NONEMPTY;
        goto retry;
    }

    Py_ssize_t start_index = finditer_byte_to_index(self, start_byte);
    Py_ssize_t end_index = finditer_byte_to_index(self, end_byte);

    /* UTF-mode text matches end at character boundaries, so the iterator's
     * forward conversions are also the public span. In byte-mode text a match
     * can split a code point, and the Match accessors keep their own semantics. */
    int utf_text = !self->subject_is_bytes &&
                   (self->pattern->compile_options & PCRE2_UTF) != 0;

    MatchObject *match = create_match_object(
        self->pattern,
        self->subject,
        self->utf8_owner,
        self->utf8_data,
        self->subject_length_bytes,
        self->origin_pos,
        self->resolved_end,
        (uint32_t)expected_pairs,
        ovector,
        options,
        match_limits_for_replay(self->match_limits, use_jit),
        (Py_ssize_t)self->current_byte,
        (Py_ssize_t)exec_length,
        /* FindIter does not use PCRE2_USE_OFFSET_LIMIT. */
        0,
        0,
        utf_text ? start_index : -1,
        utf_text ? end_index : -1);
    if (match == NULL) {
        return NULL;
    }

    if (self->public_pattern != NULL) {
        if (match_set_public_pattern(match, self->public_pattern) < 0) {
            Py_DECREF(match);
            return NULL;
        }
    }

    self->retry = global_retry_after_match(self->current_byte, start_byte, end_byte);
    self->current_pos = end_index;
    self->current_byte = end_byte;

    self->byte_to_index_cached_index = self->current_pos;
    self->byte_to_index_cached_byte = self->current_byte;
    self->index_to_byte_cached_index = self->current_pos;
    self->index_to_byte_cached_byte = self->current_byte;

    /* The Match owns its copied offsets. A paused iterator can release large
     * interpreter frames and acquire fresh scratch for its next match. */
    if (!use_jit && match_data_exceeds_cache_limit(self->match_data)) {
        pcre2_match_data_free(self->match_data);
        self->match_data = NULL;
    }

    return (PyObject *)match;

no_match:
    if (self->retry == GLOBAL_RETRY_NONEMPTY) {
        self->retry = GLOBAL_NO_RETRY;
        if (self->current_pos >= self->logical_length ||
            (self->has_endpos && self->current_pos >= self->resolved_end)) {
            goto exhausted;
        }

        Py_ssize_t limit = self->has_endpos
            ? self->resolved_end_byte : self->subject_length_bytes;
        if (global_crlf_at(self->pattern, self->utf8_data, limit, self->current_byte)) {
            self->current_byte += 2;
            self->current_pos += 2;
        } else if (self->subject_is_bytes) {
            int single_byte = (self->pattern->compile_options & PCRE2_UTF) == 0;
            self->current_byte = advance_one_character(
                self->utf8_data,
                limit,
                self->current_byte,
                single_byte
            );
            self->current_pos = self->current_byte;
        } else if (self->utf8_is_ascii) {
            self->current_pos += 1;
            self->current_byte += 1;
        } else {
            self->current_pos += 1;
            self->current_byte = finditer_index_to_byte(self, self->current_pos);
        }
        self->byte_to_index_cached_index = self->current_pos;
        self->byte_to_index_cached_byte = self->current_byte;
        self->index_to_byte_cached_index = self->current_pos;
        self->index_to_byte_cached_byte = self->current_byte;
        goto retry;
    }

exhausted:
    self->exhausted = 1;
    finditer_release_match_state(self);
    return NULL;
}

static PyObject *
FindIter_iternext(FindIterObject *self)
{
#if PY_VERSION_HEX >= 0x030D0000
    /* PyMutex parks GC-safely: a blocked waiter neither holds the GIL nor
     * stalls a free-threaded stop-the-world pause. */
    PyMutex_Lock(&self->lock);
#else
    if (!PyThread_acquire_lock(self->lock, NOWAIT_LOCK)) {
        /* Blocking while holding the GIL would deadlock against the holder,
         * which needs the GIL to finish iternext and release the lock. */
        Py_BEGIN_ALLOW_THREADS
        PyThread_acquire_lock(self->lock, WAIT_LOCK);
        Py_END_ALLOW_THREADS
    }
#endif
    PyObject *result = FindIter_iternext_unlocked(self);
    FindIterOwners owners = {0};
    if (self->exhausted && self->pattern != NULL) {
        owners = finditer_take_owners(self);
    }
#if PY_VERSION_HEX >= 0x030D0000
    PyMutex_Unlock(&self->lock);
#else
    PyThread_release_lock(self->lock);
#endif
    // Weakref callbacks and finalizers can reenter this iterator.
    finditer_release_owners(owners);
    return result;
}

static int
FindIter_traverse(FindIterObject *self, visitproc visit, void *arg)
{
    Py_VISIT(self->pattern);
    Py_VISIT(self->subject);
    Py_VISIT(self->utf8_owner);
    Py_VISIT(self->public_pattern);
    return 0;
}

static int
FindIter_clear(FindIterObject *self)
{
    Py_CLEAR(self->public_pattern);
    return 0;
}

static PyTypeObject FindIterType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "pcre._FindIter",
    .tp_basicsize = sizeof(FindIterObject),
    .tp_dealloc = (destructor)FindIter_dealloc,
    .tp_flags = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_GC,
    .tp_traverse = (traverseproc)FindIter_traverse,
    .tp_clear = (inquiry)FindIter_clear,
    .tp_free = PyObject_GC_Del,
    .tp_iter = FindIter_iter,
    .tp_iternext = (iternextfunc)FindIter_iternext,
    .tp_doc = "Iterator yielding successive PCRE2 matches.",
};

/* Pattern helpers */
static MatchObject *
create_match_object(PatternObject *pattern,
                    PyObject *subject_obj,
                    PyObject *utf8_owner,
                    const char *utf8_data,
                    Py_ssize_t utf8_length,
                    Py_ssize_t pos,
                    Py_ssize_t endpos,
                    uint32_t ovec_count,
                    PCRE2_SIZE *ovector,
                    uint32_t replay_options,
                    MatchLimits replay_limits,
                    Py_ssize_t exec_start,
                    Py_ssize_t exec_length,
                    Py_ssize_t exec_offset_limit,
                    int exec_use_offset_limit,
                    Py_ssize_t group_zero_start,
                    Py_ssize_t group_zero_end)
{
    /*
     * Materialize a standalone match snapshot. The ovector is copied because
     * PCRE2 reuses match-data buffers from caches across calls and threads.
     */
    MatchObject *match = PyObject_GC_New(MatchObject, &MatchType);
    if (match == NULL) {
        return NULL;
    }

    if (ovec_count == 0) {
        ovec_count = 1;
    }
#if SIZE_MAX < UINT64_MAX
    if ((uint64_t)ovec_count > (uint64_t)(SIZE_MAX / sizeof(Py_ssize_t) / 2)) {
        PyErr_NoMemory();
        PyObject_GC_Del(match);
        return NULL;
    }
#endif
    size_t alloc_pairs = (size_t)ovec_count * 2;
    match->ovector = pcre_malloc(alloc_pairs * sizeof(Py_ssize_t));
    if (match->ovector == NULL) {
        PyErr_NoMemory();
        PyObject_GC_Del(match);
        return NULL;
    }
    if (ovector == NULL) {
        PyErr_NoMemory();
        pcre_free(match->ovector);
        PyObject_GC_Del(match);
        return NULL;
    }

    for (size_t i = 0; i < alloc_pairs; ++i) {
        match->ovector[i] = (Py_ssize_t)ovector[i];
    }
    match->ovec_count = ovec_count;

    Py_INCREF(pattern);
    match->pattern = pattern;
    match->public_pattern = NULL;

    Py_INCREF(subject_obj);
    match->subject = subject_obj;

    Py_INCREF(utf8_owner);
    match->utf8_owner = utf8_owner;
    match->utf8_data = utf8_data;
    match->utf8_length = utf8_length;
    match->public_pos = pos;
    match->public_endpos = endpos;
    match->group_zero_start = group_zero_start;
    match->group_zero_end = group_zero_end;
    match->span_anchor_index = 0;
    match->span_anchor_byte = 0;
    match->replay_options = replay_options;
    match->replay_limits = replay_limits;
    match->exec_start = exec_start;
    match->exec_length = exec_length;
    match->exec_offset_limit = exec_offset_limit;
    match->exec_use_offset_limit = exec_use_offset_limit;
    match->lastindex_cache = -2;
    match->regs_cache = NULL;
    /* Anything that isn't str (bytes, or a buffer-protocol object such as
       mmap.mmap) is treated as raw byte data: offsets are byte offsets and
       group values are returned as bytes. */
    match->subject_is_bytes = !PyUnicode_Check(subject_obj);

    PyObject_GC_Track(match);
    return match;
}

static PyObject *
Pattern_create_finditer(PatternObject *pattern,
                        PyObject *subject_obj,
                        Py_ssize_t pos,
                        Py_ssize_t endpos,
                        uint32_t options,
                        PyObject *public_pattern,
                        PyObject *original_subject)
{
    options |= pattern->fallback_match_options;
    FindIterObject *iter = PyObject_GC_New(FindIterObject, &FindIterType);
    if (iter == NULL) {
        return NULL;
    }

    iter->pattern = NULL;
    iter->subject = NULL;
    iter->subject_is_bytes = 0;
    iter->subject_length_bytes = 0;
    iter->logical_length = 0;
    iter->origin_pos = 0;
    iter->current_pos = 0;
    iter->current_byte = 0;
    iter->resolved_end = 0;
    iter->resolved_end_byte = 0;
    iter->has_endpos = 0;
    iter->base_options = native_execution_options(options);
    iter->exhausted = 0;
    iter->match_data = NULL;
    iter->match_context = NULL;
    iter->jit_stack = NULL;
    iter->utf8_owner = NULL;
    iter->utf8_data = NULL;
    iter->byte_to_index_cached_byte = 0;
    iter->byte_to_index_cached_index = 0;
    iter->index_to_byte_cached_index = 0;
    iter->index_to_byte_cached_byte = 0;
    iter->utf8_is_ascii = 0;
    iter->public_pattern = NULL;
    iter->retry = GLOBAL_NO_RETRY;
#if PY_VERSION_HEX >= 0x030D0000
    memset(&iter->lock, 0, sizeof(iter->lock));
#else
    iter->lock = PyThread_allocate_lock();
    if (iter->lock == NULL) {
        PyErr_NoMemory();
        goto error;
    }
#endif

    if (public_pattern != NULL && public_pattern != Py_None) {
        Py_INCREF(public_pattern);
        iter->public_pattern = public_pattern;
    }

    Py_INCREF(pattern);
    iter->pattern = pattern;

    iter->subject = Py_NewRef(original_subject != NULL ? original_subject : subject_obj);

    if (PyBytes_Check(subject_obj)) {
        iter->subject_is_bytes = 1;
        iter->subject_length_bytes = PyBytes_GET_SIZE(subject_obj);
        iter->logical_length = iter->subject_length_bytes;
        iter->utf8_data = PyBytes_AS_STRING(subject_obj);
        Py_INCREF(subject_obj);
        iter->utf8_owner = subject_obj;
        if (ensure_valid_utf8_for_bytes_subject(pattern,
                                                iter->subject_is_bytes,
                                                iter->utf8_data,
                                                iter->subject_length_bytes) < 0) {
            goto error;
        }
    } else if (PyUnicode_Check(subject_obj)) {
        if (PyUnicode_READY(subject_obj) < 0) {
            goto error;
        }
        Py_INCREF(subject_obj);
        iter->subject_is_bytes = 0;
        iter->logical_length = PyUnicode_GET_LENGTH(subject_obj);
        iter->utf8_owner = subject_obj;
        if (PyUnicode_IS_ASCII(subject_obj)) {
            iter->subject_length_bytes = iter->logical_length;
            iter->utf8_data = (const char *)PyUnicode_1BYTE_DATA(subject_obj);
            iter->utf8_is_ascii = 1;
        } else {
            Py_ssize_t utf8_length = 0;
            const char *utf8_data = PyUnicode_AsUTF8AndSize(subject_obj, &utf8_length);
            if (utf8_data == NULL) {
                goto error;
            }
            iter->subject_length_bytes = utf8_length;
            iter->utf8_data = utf8_data;
        }
    } else if (PyObject_CheckBuffer(subject_obj)) {
        /* Keep an independent view of immutable bytes; snapshot other
           buffers so concurrent mutation cannot invalidate the match. */
        const char *buf_data = NULL;
        Py_ssize_t buf_length = 0;
        PyObject *buf_view = subject_buffer_from_object(subject_obj, &buf_data, &buf_length);
        if (buf_view == NULL) {
            goto error;
        }
        iter->subject_is_bytes = 1;
        iter->subject_length_bytes = buf_length;
        iter->logical_length = buf_length;
        iter->utf8_data = buf_data;
        iter->utf8_owner = buf_view;
        if (ensure_valid_utf8_for_bytes_subject(pattern,
                                                iter->subject_is_bytes,
                                                iter->utf8_data,
                                                iter->subject_length_bytes) < 0) {
            goto error;
        }
    } else {
        PyErr_SetString(PyExc_TypeError,
                        "subject must be str, bytes, or a bytes-like buffer object (e.g. mmap.mmap)");
        goto error;
    }

    if (ensure_subject_type_compatible(pattern, subject_obj, iter->subject_is_bytes) < 0 ||
        validate_execution_options(pattern, options, 0) < 0) {
        goto error;
    }

    Py_ssize_t logical_length = iter->logical_length;

    if (pos < 0) {
        pos = 0;
    }
    if (pos > logical_length) {
        pos = logical_length;
    }

    Py_ssize_t resolved_end = logical_length;
    Py_ssize_t resolved_end_byte = iter->subject_length_bytes;
    int has_endpos = 0;

    if (endpos >= 0) {
        has_endpos = 1;
        if (endpos > logical_length) {
            endpos = logical_length;
        }
        if (endpos < pos) {
            // No character offsets or match state are needed for an empty iterator.
            iter->exhausted = 1;
            finditer_release_owners(finditer_take_owners(iter));
            PyObject_GC_Track(iter);
            return (PyObject *)iter;
        }
        resolved_end = endpos;
    }

    Py_ssize_t current_byte = pos;
    if (iter->subject_is_bytes) {
        resolved_end_byte = resolved_end;
    } else {
        current_byte = pos == 0 ? 0 : utf8_index_to_offset_fast(iter->utf8_data, iter->subject_length_bytes, pos);
        resolved_end_byte = resolved_end == iter->logical_length
            ? iter->subject_length_bytes
            : utf8_index_to_offset_fast(iter->utf8_data, iter->subject_length_bytes, resolved_end);
    }

    iter->current_pos = pos;
    iter->origin_pos = pos;
    iter->current_byte = current_byte;
    iter->resolved_end = resolved_end;
    iter->resolved_end_byte = resolved_end_byte;
    iter->has_endpos = has_endpos;
    iter->retry = GLOBAL_NO_RETRY;

    iter->byte_to_index_cached_index = pos;
    iter->byte_to_index_cached_byte = current_byte;
    iter->index_to_byte_cached_index = pos;
    iter->index_to_byte_cached_byte = current_byte;

    iter->match_limits = match_limits_read();
    /*
     * The UTF-8 validity of the subject has already been established either by
     * Python (str) or by ensure_valid_utf8_for_bytes_subject (bytes/buffer+UTF).
     * Only skip PCRE2's UTF-8 check for the full validated range so partial
     * byte ranges cannot end inside a multi-byte sequence.
     */
    if (!iter->subject_is_bytes ||
        (pos == 0 && resolved_end == iter->logical_length)) {
        iter->base_options |= PCRE2_NO_UTF_CHECK;
    }

    PyObject_GC_Track(iter);
    return (PyObject *)iter;

error:
    Py_XDECREF(iter->public_pattern);
    Py_XDECREF(iter->utf8_owner);
    Py_XDECREF(iter->subject);
    Py_XDECREF(iter->pattern);
#if PY_VERSION_HEX < 0x030D0000
    if (iter->lock != NULL) {
        PyThread_free_lock(iter->lock);
        iter->lock = NULL;
    }
#endif
    PyObject_GC_Del(iter);
    return NULL;
}


typedef enum {
    EXEC_MODE_MATCH,
    EXEC_MODE_SEARCH,
    EXEC_MODE_FULLMATCH
} execute_mode;

static void
Pattern_dealloc(PatternObject *self)
{
    PyObject_GC_UnTrack(self);
#if !defined(PCRE_EXT_HAVE_ATOMICS)
    if (self->jit_lock != NULL) {
        PyThread_free_lock(self->jit_lock);
        self->jit_lock = NULL;
    }
#endif
#if defined(PCRE_EXT_HAVE_ATOMICS)
    pcre2_match_data *cached_match = atomic_exchange_explicit(
        &self->cached_match_data,
        NULL,
        memory_order_acq_rel
    );
    if (cached_match != NULL) {
        pcre2_match_data_free(cached_match);
    }
    pcre2_match_context *cached_context = atomic_exchange_explicit(
        &self->cached_match_context,
        NULL,
        memory_order_acq_rel
    );
    if (cached_context != NULL) {
        pcre2_match_context_free(cached_context);
    }
    pcre2_code *lastindex_code = atomic_exchange_explicit(
        &self->lastindex_replay_code,
        NULL,
        memory_order_acq_rel
    );
    if (lastindex_code != NULL) {
        pcre2_code_free(lastindex_code);
    }
    pcre2_code_free(atomic_exchange_explicit(
        &self->partial_match_code, NULL, memory_order_acq_rel));

#else
    if (self->cached_match_data != NULL) {
        pcre2_match_data_free(self->cached_match_data);
        self->cached_match_data = NULL;
    }
    if (self->cached_match_context != NULL) {
        pcre2_match_context_free(self->cached_match_context);
        self->cached_match_context = NULL;
    }
    pcre2_code_free(self->partial_match_code);
    if (self->lastindex_replay_code != NULL) {
        pcre2_code_free(self->lastindex_replay_code);
        self->lastindex_replay_code = NULL;
    }
#endif
    if (self->code != NULL) {
        pcre2_code_free(self->code);
        self->code = NULL;
    }
    Py_XDECREF(self->pattern);
    Py_XDECREF(self->pattern_bytes);
    Py_XDECREF(self->groupindex);
    Py_TYPE(self)->tp_free((PyObject *)self);
}

static PyObject *
Pattern_repr(PatternObject *self)
{
    PyObject *source = pattern_source_repr(self->pattern);
    if (source == NULL) {
        return NULL;
    }
    PyObject *result = PyUnicode_FromFormat(
        "<Pattern pattern=%U flags=%u>", source, self->compile_options);
    Py_DECREF(source);
    return result;
}

static PyObject *
Pattern_get_pattern(PatternObject *self, void *closure)
{
    Py_INCREF(self->pattern);
    return self->pattern;
}

static PyObject *
Pattern_get_pattern_bytes(PatternObject *self, void *closure)
{
    Py_INCREF(self->pattern_bytes);
    return self->pattern_bytes;
}

static PyObject *
Pattern_get_flags(PatternObject *self, void *closure)
{
    return PyLong_FromUnsignedLong(self->compile_options);
}

static PyObject *
Pattern_get_jit(PatternObject *self, void *closure)
{
    if (pattern_jit_get(self)) {
        Py_RETURN_TRUE;
    }
    Py_RETURN_FALSE;
}

static PyObject *
Pattern_get_groupindex(PatternObject *self, void *closure)
{
    return PyDictProxy_New(self->groupindex);
}

static PyObject *
Pattern_get_has_duplicate_names(PatternObject *self, void *closure)
{
    return PyBool_FromLong(self->has_duplicate_names);
}

static PyObject *
Pattern_get_supports_global_substitute(PatternObject *self, void *closure)
{
    return PyBool_FromLong(self->supports_global_substitute);
}

static PyObject *
Pattern_get_capture_count(PatternObject *self, void *closure)
{
    return PyLong_FromUnsignedLong((unsigned long)self->capture_count);
}

static PyObject *
Pattern_finditer_method(PatternObject *self, PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"subject", "pos", "endpos", "options", "owner", NULL};
    PyObject *subject = NULL;
    Py_ssize_t pos = 0;
    Py_ssize_t endpos = -1;
    PyObject *options_obj = NULL;
    PyObject *owner = NULL;

    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "O|nnOO", kwlist,
                                     &subject, &pos, &endpos, &options_obj, &owner)) {
        return NULL;
    }

    uint32_t options = 0;
    if (coerce_uint32_argument(options_obj, "options", &options) < 0) {
        return NULL;
    }

    return Pattern_create_finditer(self, subject, pos, endpos, options, owner, NULL);
}

/* Reuse the substitution's binary snapshot for captures, but expose the
 * caller's original subject via Match.string. */
static PyObject *
Pattern_finditer_snapshot(PatternObject *self, PyObject *args)
{
    PyObject *snapshot = NULL;
    PyObject *subject = NULL;
    PyObject *owner = NULL;
    if (!PyArg_UnpackTuple(args, "_finditer_snapshot", 3, 3, &snapshot, &subject, &owner)) {
        return NULL;
    }
    if (!PyBytes_CheckExact(snapshot) || PyUnicode_Check(subject) ||
        !PyObject_CheckBuffer(subject)) {
        PyErr_SetString(PyExc_TypeError, "expected a bytes snapshot and a buffer subject");
        return NULL;
    }
    return Pattern_create_finditer(self, snapshot, 0, -1, 0, owner, subject);
}

/*
 * Per-thread (index -> UTF-8 byte) checkpoint for text pos/endpos.
 *
 * A scanner such as `while pos < len(s): pos = p.match(s, pos).end()` calls
 * match() once per token with a growing `pos`.  Converting `pos` by scanning
 * from byte 0 makes the loop O(n^2) on non-ASCII text, so each thread
 * remembers the last converted pairs for one subject and converts from the
 * nearest known pair instead.
 *
 * Correctness: the checkpoint owns a strong reference to its exact-str
 * subject, so the pointer comparison below can never match a different
 * object that reused a freed address, and a str's UTF-8 form is immutable.
 * The state lives in the thread-state dict, which only its own thread
 * touches, so GIL=0 needs no locking; the capsule destructor releases the
 * subject when the thread exits.  At most one subject per thread is
 * retained, only subjects of at least TEXT_POS_CHECKPOINT_MIN_BYTES are
 * cached, and the reference is replaced by the next such call on another
 * subject.
 */
#define TEXT_POS_CHECKPOINT_MIN_BYTES 1024
#define TEXT_POS_CHECKPOINT_CAPSULE_NAME "pcre.text_pos_checkpoint"

typedef struct {
    PyObject *subject;
    /* Slot 0 holds the last pos, slot 1 the last endpos; -1 marks unused. */
    Py_ssize_t index[2];
    Py_ssize_t byte[2];
} TextPosCheckpoint;

static PyObject *text_pos_checkpoint_key = NULL;

static void
text_pos_checkpoint_capsule_destructor(PyObject *capsule)
{
    TextPosCheckpoint *cp = (TextPosCheckpoint *)PyCapsule_GetPointer(
        capsule, TEXT_POS_CHECKPOINT_CAPSULE_NAME);
    if (cp == NULL) {
        PyErr_Clear();
        return;
    }
    Py_CLEAR(cp->subject);
    PyMem_Free(cp);
}

/* Return this thread's checkpoint, creating it on first use.  NULL without
 * an exception means no thread-state dict is available (interpreter
 * shutdown): the caller then converts from the subject edges. */
static TextPosCheckpoint *
text_pos_checkpoint_get(void)
{
    if (text_pos_checkpoint_key == NULL) {
        return NULL;
    }
    PyObject *dict = PyThreadState_GetDict();
    if (dict == NULL) {
        return NULL;
    }
    /* Borrowed lookup is safe: only the owning thread mutates its dict. */
    PyObject *capsule = PyDict_GetItemWithError(dict, text_pos_checkpoint_key);
    if (capsule != NULL) {
        return (TextPosCheckpoint *)PyCapsule_GetPointer(
            capsule, TEXT_POS_CHECKPOINT_CAPSULE_NAME);
    }
    if (PyErr_Occurred()) {
        return NULL;
    }
    TextPosCheckpoint *cp = (TextPosCheckpoint *)PyMem_Malloc(sizeof(*cp));
    if (cp == NULL) {
        PyErr_NoMemory();
        return NULL;
    }
    cp->subject = NULL;
    cp->index[0] = cp->index[1] = -1;
    cp->byte[0] = cp->byte[1] = -1;
    capsule = PyCapsule_New(cp, TEXT_POS_CHECKPOINT_CAPSULE_NAME,
                            text_pos_checkpoint_capsule_destructor);
    if (capsule == NULL) {
        PyMem_Free(cp);
        return NULL;
    }
    int rc = PyDict_SetItem(dict, text_pos_checkpoint_key, capsule);
    Py_DECREF(capsule);
    return rc < 0 ? NULL : cp;
}

/* Convert code-point `index` (0 <= index <= logical_length) to its UTF-8
 * byte offset by walking from the nearest known pair: either subject edge or
 * a checkpoint slot (index < 0 marks an empty slot). */
static Py_ssize_t
text_index_to_byte_from_pairs(const char *utf8,
                              Py_ssize_t utf8_length,
                              Py_ssize_t logical_length,
                              Py_ssize_t index,
                              const Py_ssize_t *known_index,
                              const Py_ssize_t *known_byte,
                              int known_count)
{
    Py_ssize_t best_index = 0;
    Py_ssize_t best_byte = 0;
    Py_ssize_t best_distance = index;
    if (logical_length - index < best_distance) {
        best_index = logical_length;
        best_byte = utf8_length;
        best_distance = logical_length - index;
    }
    for (int i = 0; i < known_count; ++i) {
        if (known_index[i] < 0) {
            continue;
        }
        Py_ssize_t distance = index >= known_index[i] ? index - known_index[i]
                                                      : known_index[i] - index;
        if (distance < best_distance) {
            best_index = known_index[i];
            best_byte = known_byte[i];
            best_distance = distance;
        }
    }
    if (index >= best_index) {
        return utf8_skip_forward(utf8, utf8_length, best_byte, index - best_index);
    }
    return utf8_skip_backward(utf8, best_byte, best_index - index);
}

/* Resolve clamped text pos (0..logical_length) and optional endpos
 * (-1, or pos..logical_length) to UTF-8 byte offsets for a non-ASCII str. */
static int
text_pos_to_bytes(PyObject *subject,
                  const char *utf8,
                  Py_ssize_t utf8_length,
                  Py_ssize_t logical_length,
                  Py_ssize_t pos,
                  Py_ssize_t endpos,
                  Py_ssize_t *byte_start_out,
                  Py_ssize_t *byte_end_out)
{
    TextPosCheckpoint *cp = NULL;
    if (utf8_length >= TEXT_POS_CHECKPOINT_MIN_BYTES && PyUnicode_CheckExact(subject) &&
        ((pos > 0 && pos < logical_length) ||
         (endpos > 0 && endpos < logical_length))) {
        cp = text_pos_checkpoint_get();
        if (cp == NULL && PyErr_Occurred()) {
            return -1;
        }
    }

    Py_ssize_t none_index[2] = {-1, -1};
    Py_ssize_t none_byte[2] = {-1, -1};
    const Py_ssize_t *known_index = none_index;
    const Py_ssize_t *known_byte = none_byte;
    if (cp != NULL && cp->subject == subject) {
        known_index = cp->index;
        known_byte = cp->byte;
    }

    Py_ssize_t byte_start = text_index_to_byte_from_pairs(
        utf8, utf8_length, logical_length, pos, known_index, known_byte, 2);
    Py_ssize_t byte_end = utf8_length;
    if (endpos >= 0) {
        /* Also consider pos itself: endpos is often just past it. */
        Py_ssize_t pairs_index[3] = {known_index[0], known_index[1], pos};
        Py_ssize_t pairs_byte[3] = {known_byte[0], known_byte[1], byte_start};
        byte_end = text_index_to_byte_from_pairs(
            utf8, utf8_length, logical_length, endpos, pairs_index, pairs_byte, 3);
    }

    if (cp != NULL) {
        if (cp->subject != subject) {
            /* Publish the new subject before dropping the old one. */
            PyObject *old = cp->subject;
            Py_INCREF(subject);
            cp->subject = subject;
            cp->index[1] = -1;
            cp->byte[1] = -1;
            Py_XDECREF(old);
        }
        cp->index[0] = pos;
        cp->byte[0] = byte_start;
        if (endpos >= 0) {
            cp->index[1] = endpos;
            cp->byte[1] = byte_end;
        }
    }

    *byte_start_out = byte_start;
    *byte_end_out = byte_end;
    return 0;
}

static PyObject *
Pattern_execute(PatternObject *self, PyObject *subject_obj, Py_ssize_t pos,
                Py_ssize_t endpos, uint32_t options, execute_mode mode,
                PyObject *public_pattern)
{
    options |= self->fallback_match_options;
    PyObject *utf8_owner = NULL;
    const char *buffer = NULL;
    Py_ssize_t subject_length_bytes = 0;
    Py_ssize_t logical_length = 0;
    int subject_is_bytes = PyBytes_Check(subject_obj);
    int ascii_text = 0;

    if (subject_is_bytes) {
        Py_INCREF(subject_obj);
        utf8_owner = subject_obj;
        buffer = PyBytes_AS_STRING(subject_obj);
        subject_length_bytes = PyBytes_GET_SIZE(subject_obj);
        logical_length = subject_length_bytes;
        if (ensure_valid_utf8_for_bytes_subject(self,
                                                subject_is_bytes,
                                                buffer,
                                                subject_length_bytes) < 0) {
            Py_DECREF(utf8_owner);
            return NULL;
        }
    } else if (PyUnicode_Check(subject_obj)) {
        if (PyUnicode_READY(subject_obj) < 0) {
            return NULL;
        }
        Py_INCREF(subject_obj);
        utf8_owner = subject_obj;
        logical_length = PyUnicode_GET_LENGTH(subject_obj);
        if (PyUnicode_IS_ASCII(subject_obj)) {
            buffer = (const char *)PyUnicode_1BYTE_DATA(subject_obj);
            subject_length_bytes = logical_length;
            ascii_text = 1;
        } else {
            Py_ssize_t utf8_length = 0;
            const char *utf8_data = PyUnicode_AsUTF8AndSize(subject_obj, &utf8_length);
            if (utf8_data == NULL) {
                Py_DECREF(utf8_owner);
                return NULL;
            }
            buffer = utf8_data;
            subject_length_bytes = utf8_length;
        }
    } else if (PyObject_CheckBuffer(subject_obj)) {
        /* Keep an independent view of immutable bytes; snapshot other
           buffers so concurrent mutation cannot invalidate the match. */
        const char *buf_data = NULL;
        Py_ssize_t buf_length = 0;
        PyObject *buf_view = subject_buffer_from_object(subject_obj, &buf_data, &buf_length);
        if (buf_view == NULL) {
            return NULL;
        }
        utf8_owner = buf_view;
        buffer = buf_data;
        subject_length_bytes = buf_length;
        logical_length = buf_length;
        subject_is_bytes = 1;
        if (ensure_valid_utf8_for_bytes_subject(self,
                                                subject_is_bytes,
                                                buffer,
                                                subject_length_bytes) < 0) {
            Py_DECREF(utf8_owner);
            return NULL;
        }
    } else {
        PyErr_SetString(PyExc_TypeError,
                        "expected str, bytes, or a bytes-like buffer object (e.g. mmap.mmap)");
        return NULL;
    }

    if (ensure_subject_type_compatible(self, subject_obj, subject_is_bytes) < 0) {
        Py_DECREF(utf8_owner);
        return NULL;
    }

    uint32_t implicit_options = mode == EXEC_MODE_FULLMATCH ? PCRE2_ENDANCHORED : 0;
    if (validate_execution_options(self, options, implicit_options) < 0) {
        Py_DECREF(utf8_owner);
        return NULL;
    }
    int partial = (options & PARTIAL_MATCH_OPTIONS) != 0;

    if (pos < 0) {
        pos = 0;
    }
    if (pos > logical_length) {
        pos = logical_length;
    }

    Py_ssize_t adjusted_endpos = endpos;
    if (adjusted_endpos >= 0) {
        if (adjusted_endpos > logical_length) {
            adjusted_endpos = logical_length;
        }
        if (adjusted_endpos < pos) {
            Py_DECREF(utf8_owner);
            Py_RETURN_NONE;
        }
    }

    int treat_as_bytes = subject_is_bytes || ascii_text;

    Py_ssize_t byte_start = pos;
    Py_ssize_t byte_end = subject_length_bytes;

    if (treat_as_bytes) {
        byte_start = pos;
        if (adjusted_endpos >= 0) {
            byte_end = adjusted_endpos;
        }
    } else if (text_pos_to_bytes(subject_obj, buffer, subject_length_bytes, logical_length,
                                 pos, adjusted_endpos, &byte_start, &byte_end) < 0) {
        Py_DECREF(utf8_owner);
        return NULL;
    }

    if (byte_start > byte_end) {
        Py_DECREF(utf8_owner);
        PyErr_SetString(PyExc_ValueError, "byte offset mismatch for subject");
        return NULL;
    }

    pcre2_code *interpreter_code = pattern_interpreter_code(self, options);
    if (interpreter_code == NULL) {
        Py_DECREF(utf8_owner);
        return NULL;
    }

    /*
     * The first-literal prescan must stay conservative for ASCII letters:
     * PCRE2 reports a first code unit for patterns whose first character is
     * caseless via a scoped inline group — (?i:a)b, ((?i)a)b — and exposes no
     * pattern_info for its internal FIRSTCASELESS bit, so `first_literal_
     * caseless` cannot see those.  Accepting either case of a letter keeps
     * the filter sound (a false pass just falls through to pcre2_match).
     * Non-ASCII lead bytes are safe as-is: PCRE2 only reports a single first
     * code unit when every case variant shares it.
     */
    if (!partial && mode == EXEC_MODE_SEARCH && self->has_first_literal) {
        if (byte_start >= byte_end) {
            Py_DECREF(utf8_owner);
            Py_RETURN_NONE;
        }
        const unsigned char *scan_start = (const unsigned char *)(buffer + byte_start);
        size_t span = (size_t)(byte_end - byte_start);
        unsigned char lit = (unsigned char)self->first_literal;
        unsigned char folded = (unsigned char)(lit | 0x20u);
        if (folded >= 'a' && folded <= 'z') {
            if (memchr(scan_start, folded, span) == NULL &&
                memchr(scan_start, (unsigned char)(folded ^ 0x20u), span) == NULL) {
                Py_DECREF(utf8_owner);
                Py_RETURN_NONE;
            }
        } else if (memchr(scan_start, lit, span) == NULL) {
            Py_DECREF(utf8_owner);
            Py_RETURN_NONE;
        }
    }

    if (!partial && (mode == EXEC_MODE_MATCH || mode == EXEC_MODE_FULLMATCH) &&
        self->has_first_literal) {
        if (byte_start >= byte_end) {
            Py_DECREF(utf8_owner);
            Py_RETURN_NONE;
        }
        unsigned char leading = (unsigned char)buffer[byte_start];
        unsigned char lit = (unsigned char)self->first_literal;
        unsigned char folded = (unsigned char)(lit | 0x20u);
        int mismatch;
        if (folded >= 'a' && folded <= 'z') {
            mismatch = ((unsigned char)(leading | 0x20u) != folded);
        } else {
            mismatch = (leading != lit);
        }
        if (mismatch) {
            Py_DECREF(utf8_owner);
            Py_RETURN_NONE;
        }
    }

    PCRE2_SIZE offset_limit = (PCRE2_SIZE)byte_end;

    uint32_t match_options = native_execution_options(options);
    if (mode == EXEC_MODE_MATCH) {
        match_options |= PCRE2_ANCHORED;
    } else if (mode == EXEC_MODE_FULLMATCH) {
        match_options |= (PCRE2_ANCHORED | PCRE2_ENDANCHORED);
    }
    /*
     * For text subjects we already own a UTF-8 pointer that Python validated.
     * For bytes/buffer-protocol subjects with PCRE2_UTF we explicitly validated
     * UTF-8 above. Only skip the PCRE2 UTF-8 check when the entire validated
     * buffer is used; partial byte ranges may end inside a multi-byte sequence.
     */
    if (!subject_is_bytes ||
        (byte_start == 0 && byte_end == subject_length_bytes)) {
        match_options |= PCRE2_NO_UTF_CHECK;
    }

    int match_data_from_pattern = 0;
    pcre2_match_data *match_data = pattern_match_data_acquire(self, &match_data_from_pattern);
    if (match_data == NULL) {
        Py_DECREF(utf8_owner);
        PyErr_NoMemory();
        return NULL;
    }

    int rc = 0;
    int attempt_jit = use_direct_jit(self, options);
    /* pcre2_jit_match skips every UTF validity check that pcre2_match
     * performs.  For a partial range of a UTF bytes subject we deliberately
     * leave PCRE2_NO_UTF_CHECK unset so PCRE2 rejects mid-character
     * pos/endpos; that contract only holds on the interpreter path, so take
     * it for those calls (a mid-character offset into JIT-compiled code is
     * undefined behavior and returns silently wrong results). */
    if (attempt_jit && subject_is_bytes &&
        (self->compile_options & PCRE2_UTF) != 0 &&
        !(match_options & PCRE2_NO_UTF_CHECK)) {
        attempt_jit = 0;
    }
    int jit_endanchor_uncertain = 0;
    /* Whether the JIT call above delivered a definitive result for THIS call.
     * The interpreter fallback must not consult the pattern-global jit flag:
     * when this call skips JIT (or JIT reports BADOPTION) while the global
     * flag is still set, neither engine would run and the uninitialized
     * match_data (rc == 0) would be turned into a garbage Match. */
    int jit_produced_result = 0;
    /* Set when JIT ran out of stack: the interpreter re-run must pass
     * PCRE2_NO_JIT, otherwise pcre2_match() would transparently re-enter the
     * same JIT translation and hit the identical limit. */
    int interpreter_no_jit = 0;
    pcre2_match_context *match_context = NULL;
    int match_context_from_pattern = 0;
    int match_context_used_offset_limit = 0;
    pcre2_jit_stack *jit_stack = NULL;
    JitStackLimits jit_stack_limits;
    PCRE2_SIZE exec_length = (PCRE2_SIZE)subject_length_bytes;
    int need_offset_limit = (offset_limit != (PCRE2_SIZE)subject_length_bytes);
#if defined(PCRE2_USE_OFFSET_LIMIT)
    int use_offset_limit_option = need_offset_limit && offset_limit_option_enabled();
#else
    int use_offset_limit_option = 0;
#endif

    MatchLimits limits = match_limits_read();
    if (use_offset_limit_option || attempt_jit || match_limits_custom(limits)) {
        match_context = pattern_match_context_acquire(
            self,
            use_offset_limit_option,
            &match_context_from_pattern,
            limits
        );
        if (match_context == NULL) {
            pattern_match_data_release(self, match_data, match_data_from_pattern);
            Py_DECREF(utf8_owner);
            PyErr_NoMemory();
            return NULL;
        }
    }

#if defined(PCRE2_USE_OFFSET_LIMIT)
    if (use_offset_limit_option) {
        int ctx_rc = pcre2_set_offset_limit(match_context, offset_limit);
        if (ctx_rc < 0) {
            pattern_match_context_release(
                self,
                match_context,
                /*had_offset_limit=*/0,
                match_context_from_pattern
            );
            pattern_match_data_release(self, match_data, match_data_from_pattern);
            Py_DECREF(utf8_owner);
            raise_pcre_error("set_offset_limit", ctx_rc, 0);
            return NULL;
        }
        match_options |= PCRE2_USE_OFFSET_LIMIT;
        match_context_used_offset_limit = 1;
    } else
#endif
    if (need_offset_limit) {
        exec_length = offset_limit;
        if (exec_length < (PCRE2_SIZE)byte_start) {
            exec_length = (PCRE2_SIZE)byte_start;
        }
    }

    /* Capture the resolved length for lastindex replay. */
    PCRE2_SIZE matched_exec_length = exec_length;
    if (attempt_jit) {
        jit_stack = jit_stack_cache_acquire(&jit_stack_limits);
        if (jit_stack == NULL) {
            if (match_context != NULL) {
                pattern_match_context_release(
                    self,
                    match_context,
                    match_context_used_offset_limit,
                    match_context_from_pattern
                );
            }
            pattern_match_data_release(self, match_data, match_data_from_pattern);
            Py_DECREF(utf8_owner);
            PyErr_NoMemory();
            return NULL;
        }

        pcre2_jit_stack_assign(match_context, NULL, jit_stack);

        PCRE2_JIT_CALL_MAYBE_RELEASE_GIL(pcre2_jit_match(self->code,
                                                     (PCRE2_SPTR)buffer,
                                                     exec_length,
                                                     (PCRE2_SIZE)byte_start,
                                                     match_options | self->inline_match_options,
                                                     match_data,
                                                     match_context),
                                                   exec_length);

        pcre2_jit_stack_assign(match_context, NULL, NULL);
        jit_stack_cache_release(jit_stack, &jit_stack_limits);
        jit_stack = NULL;

        if (rc == PCRE2_ERROR_JIT_BADOPTION || rc == PCRE2_ERROR_BADOPTION) {
            pattern_jit_set(self, 0);
        } else if (rc == PCRE2_ERROR_JIT_STACKLIMIT) {
            /* Leave jit_produced_result clear so the interpreter block below
             * re-runs this match without the JIT stack limit. */
            interpreter_no_jit = 1;
        } else if (rc != PCRE2_ERROR_NOMATCH && rc < 0) {
            PCRE2_SIZE error_offset = pcre2_get_startchar(match_data);
            pattern_match_context_release(
                self,
                match_context,
                match_context_used_offset_limit,
                match_context_from_pattern
            );
            pattern_match_data_release(self, match_data, match_data_from_pattern);
            Py_DECREF(utf8_owner);
            raise_pcre_error("jit_match", rc, error_offset);
            return NULL;
        } else {
            jit_produced_result = 1;
        }
        if (jit_produced_result && jit_anchor_fixup_needed() && rc >= 0 &&
                   (mode == EXEC_MODE_MATCH || mode == EXEC_MODE_FULLMATCH)) {
            /*
             * Some PCRE2 builds' pcre2_jit_match() silently ignore
             * PCRE2_ANCHORED and PCRE2_ENDANCHORED as match-time options.
             * Detected at module load; only apply the workaround when
             * the linked library is non-compliant.
             */
            PCRE2_SIZE *jit_ovector = pcre2_get_ovector_pointer(match_data);
            if (jit_ovector == NULL || pcre2_get_startchar(match_data) != (PCRE2_SIZE)byte_start) {
                rc = PCRE2_ERROR_NOMATCH;
            } else if (mode == EXEC_MODE_FULLMATCH && jit_ovector[1] != offset_limit) {
                jit_endanchor_uncertain = 1;
            }
        }
    }

    if (!jit_produced_result || jit_endanchor_uncertain) {
        /*
         * For the fullmatch JIT fallback, truncate the interpreter re-run
         * to the requested endpos (offset_limit). This guarantees that
         * PCRE2_ENDANCHORED anchors to the intended boundary even on PCRE2
         * builds where PCRE2_USE_OFFSET_LIMIT does not influence end
         * anchoring for the interpreter re-run.
         */
        PCRE2_SIZE interpreter_length = exec_length;
        if (jit_endanchor_uncertain) {
            interpreter_length = offset_limit;
            if (interpreter_length < (PCRE2_SIZE)byte_start) {
                interpreter_length = (PCRE2_SIZE)byte_start;
            }
        }
        matched_exec_length = interpreter_length;
        uint32_t interpreter_options = match_options;
        if (interpreter_no_jit) {
            interpreter_options |= PCRE2_NO_JIT;
        }
        PCRE2_CALL_MAYBE_RELEASE_GIL(pcre2_match(interpreter_code,
                                                 (PCRE2_SPTR)buffer,
                                                 interpreter_length,
                                                 (PCRE2_SIZE)byte_start,
                                                 interpreter_options,
                                                 match_data,
                                                 match_context),
                                               interpreter_length);
    }

    if (rc == PCRE2_ERROR_NOMATCH) {
        pattern_match_context_release(
            self,
            match_context,
            match_context_used_offset_limit,
            match_context_from_pattern
        );
        pattern_match_data_release(self, match_data, match_data_from_pattern);
        Py_DECREF(utf8_owner);
        Py_RETURN_NONE;
    }

    if (rc < 0) {
        PCRE2_SIZE error_offset = pcre2_get_startchar(match_data);
        pattern_match_context_release(
            self,
            match_context,
            match_context_used_offset_limit,
            match_context_from_pattern
        );
        pattern_match_data_release(self, match_data, match_data_from_pattern);
        Py_DECREF(utf8_owner);
        raise_pcre_error("match", rc, error_offset);
        return NULL;
    }

    uint32_t available_ovector_pairs = pcre2_get_ovector_count(match_data);
    PCRE2_SIZE *ovector = pcre2_get_ovector_pointer(match_data);
    if (ovector == NULL || available_ovector_pairs == 0) {
        pattern_match_context_release(
            self,
            match_context,
            match_context_used_offset_limit,
            match_context_from_pattern
        );
        pattern_match_data_release(self, match_data, match_data_from_pattern);
        Py_DECREF(utf8_owner);
        PyErr_SetString(PyExc_RuntimeError, "PCRE2 returned empty match data");
        return NULL;
    }

    uint64_t expected_pairs = (uint64_t)self->capture_count + 1;
    if (expected_pairs == 0 || expected_pairs > available_ovector_pairs) {
        expected_pairs = available_ovector_pairs;
    }

    MatchObject *match = create_match_object(
        self,
        subject_obj,
        utf8_owner,
        buffer,
        subject_length_bytes,
        pos,
        adjusted_endpos >= 0 ? adjusted_endpos : logical_length,
        (uint32_t)expected_pairs,
        ovector,
        match_options,
        match_limits_for_replay(limits, jit_produced_result && !jit_endanchor_uncertain),
        byte_start,
        (Py_ssize_t)matched_exec_length,
        (Py_ssize_t)offset_limit,
        use_offset_limit_option,
        -1,
        -1);

    pattern_match_context_release(
        self,
        match_context,
        match_context_used_offset_limit,
        match_context_from_pattern
    );
    pattern_match_data_release(self, match_data, match_data_from_pattern);

    if (match == NULL) {
        Py_DECREF(utf8_owner);
        return NULL;
    }
    if (!treat_as_bytes) {
        /* byte_start is the exact UTF-8 offset of code point `pos`. */
        match->span_anchor_index = pos;
        match->span_anchor_byte = byte_start;
    }

    if (public_pattern != NULL && public_pattern != Py_None) {
        if (match_set_public_pattern(match, public_pattern) < 0) {
            Py_DECREF(match);
            Py_DECREF(utf8_owner);
            return NULL;
        }
    }

    Py_DECREF(utf8_owner);
    return (PyObject *)match;
}

static PyObject *
Pattern_match_method(PatternObject *self, PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"subject", "pos", "endpos", "options", "owner", NULL};
    PyObject *subject = NULL;
    Py_ssize_t pos = 0;
    Py_ssize_t endpos = -1;
    PyObject *options_obj = NULL;
    PyObject *owner = NULL;

    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "O|nnOO", kwlist,
                                     &subject, &pos, &endpos, &options_obj, &owner)) {
        return NULL;
    }

    uint32_t options = 0;
    if (coerce_uint32_argument(options_obj, "options", &options) < 0) {
        return NULL;
    }

    return Pattern_execute(self, subject, pos, endpos, options, EXEC_MODE_MATCH, owner);
}

static PyObject *
Pattern_search_method(PatternObject *self, PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"subject", "pos", "endpos", "options", "owner", NULL};
    PyObject *subject = NULL;
    Py_ssize_t pos = 0;
    Py_ssize_t endpos = -1;
    PyObject *options_obj = NULL;
    PyObject *owner = NULL;

    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "O|nnOO", kwlist,
                                     &subject, &pos, &endpos, &options_obj, &owner)) {
        return NULL;
    }

    uint32_t options = 0;
    if (coerce_uint32_argument(options_obj, "options", &options) < 0) {
        return NULL;
    }

    return Pattern_execute(self, subject, pos, endpos, options, EXEC_MODE_SEARCH, owner);
}

static PyObject *
Pattern_fullmatch_method(PatternObject *self, PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"subject", "pos", "endpos", "options", "owner", NULL};
    PyObject *subject = NULL;
    Py_ssize_t pos = 0;
    Py_ssize_t endpos = -1;
    PyObject *options_obj = NULL;
    PyObject *owner = NULL;

    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "O|nnOO", kwlist,
                                     &subject, &pos, &endpos, &options_obj, &owner)) {
        return NULL;
    }

    uint32_t options = 0;
    if (coerce_uint32_argument(options_obj, "options", &options) < 0) {
        return NULL;
    }

    return Pattern_execute(self, subject, pos, endpos, options, EXEC_MODE_FULLMATCH, owner);
}

static inline PyObject *
findall_build_value_from_ovector(PyObject *subject_obj,
                                 const char *utf8_data,
                                 int subject_is_bytes,
                                 int subject_is_ascii,
                                 PCRE2_SIZE *ovector,
                                 uint32_t ovec_count)
{
    /*
     * Reproduce Python findall() semantics from raw PCRE2 ovector:
     *   no groups        -> full match
     *   one group        -> value of group(1)
     *   multiple groups  -> tuple of groups
     */
    if (ovec_count <= 1) {
        Py_ssize_t start = (Py_ssize_t)ovector[0];
        Py_ssize_t end = (Py_ssize_t)ovector[1];
        return extract_value_from_offsets(subject_obj, utf8_data, subject_is_bytes,
                                            subject_is_ascii, start, end);
    }
    if (ovec_count == 2) {
        Py_ssize_t start = (Py_ssize_t)ovector[2];
        Py_ssize_t end = (Py_ssize_t)ovector[3];
        return extract_findall_group_from_offsets(utf8_data, subject_is_bytes,
                                                   subject_is_ascii, start, end);
    }

    PyObject *tuple = PyTuple_New((Py_ssize_t)ovec_count - 1);
    if (tuple == NULL) {
        return NULL;
    }
    for (uint32_t i = 1; i < ovec_count; ++i) {
        Py_ssize_t start = (Py_ssize_t)ovector[(size_t)i * 2];
        Py_ssize_t end = (Py_ssize_t)ovector[(size_t)i * 2 + 1];
        PyObject *value = extract_findall_group_from_offsets(utf8_data, subject_is_bytes,
                                                              subject_is_ascii, start, end);
        if (value == NULL) {
            Py_DECREF(tuple);
            return NULL;
        }
        PyTuple_SET_ITEM(tuple, (Py_ssize_t)i - 1, value);
    }
    return tuple;
}

static PyObject *
Pattern_findall(PatternObject *self,
                PyObject *subject_obj,
                Py_ssize_t pos,
                Py_ssize_t endpos,
                uint32_t options)
{
    options |= self->fallback_match_options;
    PyObject *result = NULL;
    pcre2_match_data *match_data = NULL;
    pcre2_match_context *match_context = NULL;
    pcre2_jit_stack *jit_stack = NULL;
    JitStackLimits jit_stack_limits;
    int match_data_from_pattern = 0;
    int match_context_from_pattern = 0;
    int match_context_used_offset_limit = 0;

    PyObject *utf8_owner = NULL;
    const char *utf8_data = NULL;
    Py_ssize_t subject_length_bytes = 0;
    Py_ssize_t logical_length = 0;
    int subject_is_bytes = PyBytes_Check(subject_obj);
    int subject_is_ascii = 0;

    if (subject_is_bytes) {
        Py_INCREF(subject_obj);
        utf8_owner = subject_obj;
        utf8_data = PyBytes_AS_STRING(subject_obj);
        subject_length_bytes = PyBytes_GET_SIZE(subject_obj);
        logical_length = subject_length_bytes;
        if (ensure_valid_utf8_for_bytes_subject(self,
                                                subject_is_bytes,
                                                utf8_data,
                                                subject_length_bytes) < 0) {
            goto error;
        }
    } else if (PyUnicode_Check(subject_obj)) {
        if (PyUnicode_READY(subject_obj) < 0) {
            goto error;
        }
        Py_INCREF(subject_obj);
        utf8_owner = subject_obj;
        logical_length = PyUnicode_GET_LENGTH(subject_obj);
        if (PyUnicode_IS_ASCII(subject_obj)) {
            subject_is_ascii = 1;
            utf8_data = (const char *)PyUnicode_1BYTE_DATA(subject_obj);
            subject_length_bytes = logical_length;
        } else {
            const char *data = PyUnicode_AsUTF8AndSize(subject_obj, &subject_length_bytes);
            if (data == NULL) {
                goto error;
            }
            utf8_data = data;
        }
    } else if (PyObject_CheckBuffer(subject_obj)) {
        const char *buf_data = NULL;
        Py_ssize_t buf_length = 0;
        PyObject *buf_view = subject_buffer_from_object(subject_obj, &buf_data, &buf_length);
        if (buf_view == NULL) {
            goto error;
        }
        utf8_owner = buf_view;
        utf8_data = buf_data;
        subject_length_bytes = buf_length;
        logical_length = buf_length;
        subject_is_bytes = 1;
        if (ensure_valid_utf8_for_bytes_subject(self,
                                                subject_is_bytes,
                                                utf8_data,
                                                subject_length_bytes) < 0) {
            goto error;
        }
    } else {
        PyErr_SetString(PyExc_TypeError,
                        "subject must be str, bytes, or a bytes-like buffer object (e.g. mmap.mmap)");
        goto error;
    }

    if (ensure_subject_type_compatible(self, subject_obj, subject_is_bytes) < 0 ||
        validate_execution_options(self, options, 0) < 0) {
        goto error;
    }

    if (pos < 0) {
        pos = 0;
    }
    if (pos > logical_length) {
        pos = logical_length;
    }

    int has_endpos = 0;
    Py_ssize_t adjusted_endpos = -1;
    if (endpos >= 0) {
        has_endpos = 1;
        adjusted_endpos = endpos;
        if (adjusted_endpos > logical_length) {
            adjusted_endpos = logical_length;
        }
        if (adjusted_endpos < pos) {
            result = PyList_New(0);
            goto cleanup;
        }
    }

    int treat_as_bytes = subject_is_bytes || subject_is_ascii;
    Py_ssize_t byte_start = 0;
    Py_ssize_t byte_end = subject_length_bytes;

    if (treat_as_bytes) {
        byte_start = pos;
        if (has_endpos) {
            byte_end = adjusted_endpos;
        }
    } else {
        if (pos == 0) {
            byte_start = 0;
        } else if (pos == logical_length) {
            byte_start = subject_length_bytes;
        } else if (utf8_index_to_offset(subject_obj, pos, &byte_start) < 0) {
            goto error;
        }

        if (has_endpos) {
            if (adjusted_endpos == logical_length) {
                byte_end = subject_length_bytes;
            } else if (utf8_index_to_offset(subject_obj, adjusted_endpos, &byte_end) < 0) {
                goto error;
            }
        }
    }

    if (byte_start > byte_end || byte_start < 0 || byte_end < 0 || byte_end > subject_length_bytes) {
        PyErr_SetString(PyExc_ValueError, "byte offset mismatch for subject");
        goto error;
    }

    pcre2_code *interpreter_code = pattern_interpreter_code(self, options);
    if (interpreter_code == NULL) {
        goto error;
    }

    match_data = pattern_match_data_acquire(self, &match_data_from_pattern);
    if (match_data == NULL) {
        PyErr_NoMemory();
        goto error;
    }

    int attempt_jit = use_direct_jit(self, options);
    int need_offset_limit = (has_endpos && byte_end != subject_length_bytes);
#if defined(PCRE2_USE_OFFSET_LIMIT)
    int use_offset_limit = need_offset_limit && offset_limit_option_enabled();
#else
    int use_offset_limit = 0;
#endif
    PCRE2_SIZE offset_limit = (PCRE2_SIZE)byte_end;

    MatchLimits limits = match_limits_read();
    if (attempt_jit || use_offset_limit || match_limits_custom(limits)) {
        match_context = pattern_match_context_acquire(self, use_offset_limit, &match_context_from_pattern, limits);
        if (match_context == NULL) {
            PyErr_NoMemory();
            goto error;
        }
    }

#if defined(PCRE2_USE_OFFSET_LIMIT)
    if (use_offset_limit) {
        int ctx_rc = pcre2_set_offset_limit(match_context, offset_limit);
        if (ctx_rc < 0) {
            raise_pcre_error("set_offset_limit", ctx_rc, 0);
            goto error;
        }
        options |= PCRE2_USE_OFFSET_LIMIT;
        match_context_used_offset_limit = 1;
    } else
#endif
    if (need_offset_limit) {
        if (offset_limit < (PCRE2_SIZE)byte_start) {
            offset_limit = (PCRE2_SIZE)byte_start;
        }
    }

    if (attempt_jit) {
        jit_stack = jit_stack_cache_acquire(&jit_stack_limits);
        if (jit_stack == NULL) {
            PyErr_NoMemory();
            goto error;
        }
        pcre2_jit_stack_assign(match_context, NULL, jit_stack);
    }

    /* Strip caller-supplied PCRE2_NO_UTF_CHECK (re-added below only for
     * module-validated ranges); the internal PCRE2_USE_OFFSET_LIMIT bit
     * OR'd in above survives the mask. */
    uint32_t match_options = native_execution_options(options);
    if (!subject_is_bytes || (byte_start == 0 && byte_end == subject_length_bytes)) {
        match_options |= PCRE2_NO_UTF_CHECK;
    } else if (attempt_jit && (self->compile_options & PCRE2_UTF) != 0) {
        /* Partial range of a UTF bytes subject: only the interpreter
         * validates pos/endpos boundaries, so do not run JIT-compiled code
         * on a potentially mid-character offset (documented UB). */
        attempt_jit = 0;
    }

    result = PyList_New(0);
    if (result == NULL) {
        goto error;
    }

    PCRE2_SIZE *ovector = pcre2_get_ovector_pointer(match_data);
    if (ovector == NULL) {
        PyErr_SetString(PyExc_RuntimeError, "PCRE2 returned empty match data");
        goto error;
    }
    uint32_t available_pairs = pcre2_get_ovector_count(match_data);
    uint64_t expected_pairs = (uint64_t)self->capture_count + 1;
    if (expected_pairs == 0 || expected_pairs > available_pairs) {
        expected_pairs = available_pairs;
    }
    if (expected_pairs == 0) {
        PyErr_SetString(PyExc_RuntimeError, "PCRE2 returned empty match data");
        goto error;
    }

    PCRE2_SIZE exec_length = (PCRE2_SIZE)subject_length_bytes;
    if (need_offset_limit && !use_offset_limit) {
        exec_length = offset_limit;
        if (exec_length < (PCRE2_SIZE)byte_start) {
            exec_length = (PCRE2_SIZE)byte_start;
        }
    }

    Py_ssize_t current_byte = byte_start;
    Py_ssize_t current_pos = pos;
    GlobalMatchRetry retry = GLOBAL_NO_RETRY;
    /*
     * A findall scan usually performs one expensive PCRE2 call followed by
     * Python object construction.  Release the GIL for that first large
     * scan, but stop doing so after a match: patterns such as ``.`` can
     * produce millions of tiny matches and repeatedly saving/restoring the
     * GIL would cost more than the matcher.  Each worker owns its match data
     * and keeps ``utf8_owner`` alive, so the PCRE2 call remains thread-safe.
     */
    int release_gil_for_match = PCRE2_SHOULD_DETACH(subject_length_bytes);

    while (1) {
        if (current_byte > subject_length_bytes) {
            break;
        }
        if (has_endpos && current_pos > adjusted_endpos) {
            break;
        }
        if (!has_endpos && current_pos > logical_length) {
            break;
        }
        if (has_endpos && current_byte > byte_end) {
            break;
        }

        int rc = 0;
        uint32_t current_options = match_options;
        if (retry == GLOBAL_RETRY_NONEMPTY) {
            current_options |= PCRE2_NOTEMPTY_ATSTART | PCRE2_ANCHORED;
        }
        int use_jit = attempt_jit && retry != GLOBAL_RETRY_NONEMPTY;

        if (use_jit) {
            if (release_gil_for_match) {
                PCRE2_JIT_CALL_MAYBE_RELEASE_GIL(pcre2_jit_match(self->code,
                                                                 (PCRE2_SPTR)utf8_data,
                                                                 exec_length,
                                                                 (PCRE2_SIZE)current_byte,
                                                                 current_options | self->inline_match_options,
                                                                 match_data,
                                                                 match_context),
                                                 exec_length);
            } else {
                jit_guard_acquire();
                rc = pcre2_jit_match(self->code,
                                     (PCRE2_SPTR)utf8_data,
                                     exec_length,
                                     (PCRE2_SIZE)current_byte,
                                     current_options | self->inline_match_options,
                                     match_data,
                                     match_context);
                jit_guard_release();
            }

            if (rc == PCRE2_ERROR_JIT_BADOPTION || rc == PCRE2_ERROR_BADOPTION) {
                pattern_jit_set(self, 0);
                attempt_jit = 0;
                if (match_context != NULL) {
                    pcre2_jit_stack_assign(match_context, NULL, NULL);
                }
                if (jit_stack != NULL) {
                    jit_stack_cache_release(jit_stack, &jit_stack_limits);
                    jit_stack = NULL;
                }
                use_jit = 0;
            } else if (rc == PCRE2_ERROR_JIT_STACKLIMIT) {
                /* Retry this position on the interpreter (no JIT stack). */
                current_options |= PCRE2_NO_JIT;
                use_jit = 0;
            } else if (rc == PCRE2_ERROR_NOMATCH) {
                goto findall_no_match;
            } else if (rc < 0) {
                PCRE2_SIZE error_offset = pcre2_get_startchar(match_data);
                raise_pcre_error("jit_match", rc, error_offset);
                goto error;
            }
        }

        if (!use_jit) {
            if (release_gil_for_match) {
                PCRE2_CALL_MAYBE_RELEASE_GIL(pcre2_match(interpreter_code,
                                                         (PCRE2_SPTR)utf8_data,
                                                         exec_length,
                                                         (PCRE2_SIZE)current_byte,
                                                         current_options,
                                                         match_data,
                                                         match_context),
                                             exec_length);
            } else {
                rc = pcre2_match(interpreter_code,
                                 (PCRE2_SPTR)utf8_data,
                                 exec_length,
                                 (PCRE2_SIZE)current_byte,
                                 current_options,
                                 match_data,
                                 match_context);
            }

            if (rc == PCRE2_ERROR_NOMATCH) {
                goto findall_no_match;
            }
            if (rc < 0) {
                PCRE2_SIZE error_offset = pcre2_get_startchar(match_data);
                raise_pcre_error("match", rc, error_offset);
                goto error;
            }
        }

        Py_ssize_t start_byte = (Py_ssize_t)ovector[0];
        Py_ssize_t end_byte = (Py_ssize_t)ovector[1];

        if (retry == GLOBAL_RETRY_EMPTY && start_byte == current_byte && end_byte == current_byte) {
            retry = GLOBAL_RETRY_NONEMPTY;
            continue;
        }

        PyObject *value = findall_build_value_from_ovector(
            subject_obj,
            utf8_data,
            subject_is_bytes,
            subject_is_ascii,
            ovector,
            (uint32_t)expected_pairs);
        if (value == NULL) {
            goto error;
        }
#if !defined(Py_GIL_DISABLED)
        release_gil_for_match = 0;
#endif
        if (PyList_Append(result, value) < 0) {
            Py_DECREF(value);
            goto error;
        }
        Py_DECREF(value);

        Py_ssize_t end_index;
        if (treat_as_bytes) {
            end_index = end_byte;
        } else {
            Py_ssize_t matched_len = end_byte - current_byte;
            if (matched_len < 0) {
                matched_len = 0;
            }
            end_index = current_pos + utf8_offset_to_index(utf8_data + current_byte, matched_len);
        }

        current_pos = end_index;
        retry = global_retry_after_match(current_byte, start_byte, end_byte);
        current_byte = end_byte;
        continue;

findall_no_match:
        if (retry != GLOBAL_RETRY_NONEMPTY) {
            break;
        }
        retry = GLOBAL_NO_RETRY;
        if (current_pos >= logical_length ||
            (has_endpos && current_pos >= adjusted_endpos)) {
            break;
        }
        int single_byte = subject_is_bytes
            ? (self->compile_options & PCRE2_UTF) == 0
            : subject_is_ascii;
        int crlf = global_crlf_at(self, utf8_data, byte_end, current_byte);
        current_byte = crlf ? current_byte + 2 :
            advance_one_character(utf8_data, byte_end, current_byte, single_byte);
        if (subject_is_bytes) {
            current_pos = current_byte;
        } else {
            current_pos += 1 + crlf;
        }
    }

    goto cleanup;

error:
    Py_XDECREF(result);
    result = NULL;

cleanup:
    if (jit_stack != NULL) {
        if (match_context != NULL) {
            pcre2_jit_stack_assign(match_context, NULL, NULL);
        }
        jit_stack_cache_release(jit_stack, &jit_stack_limits);
    }
    if (match_context != NULL) {
        pattern_match_context_release(self, match_context, match_context_used_offset_limit, match_context_from_pattern);
    }
    if (match_data != NULL) {
        pattern_match_data_release(self, match_data, match_data_from_pattern);
    }
    Py_XDECREF(utf8_owner);
    return result;
}

static PyObject *
Pattern_findall_method(PatternObject *self, PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"subject", "pos", "endpos", "options", NULL};
    PyObject *subject = NULL;
    Py_ssize_t pos = 0;
    Py_ssize_t endpos = -1;
    PyObject *options_obj = NULL;

    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "O|nnO", kwlist,
                                     &subject, &pos, &endpos, &options_obj)) {
        return NULL;
    }

    uint32_t options = 0;
    if (coerce_uint32_argument(options_obj, "options", &options) < 0) {
        return NULL;
    }

    return Pattern_findall(self, subject, pos, endpos, options);
}

typedef struct {
    uint32_t limit;
    int stopped;
} SubstituteLimitState;

enum {
    SUBSTITUTE_REPLACEMENT_GENERAL = 0,
    SUBSTITUTE_REPLACEMENT_LITERAL = 1,
    SUBSTITUTE_REPLACEMENT_SINGLE_REFERENCE = 2,
};

static int PCRE2_CALL_CONVENTION
bounded_substitute_callout(pcre2_substitute_callout_block *block, void *data)
{
    SubstituteLimitState *state = (SubstituteLimitState *)data;
    if (block->subscount > state->limit) {
        state->stopped = 1;
        return -1;
    }
    return 0;
}

static PyObject *
Pattern_substitute(PatternObject *self,
                   PyObject *subject_obj,
                   PyObject *repl_obj,
                   Py_ssize_t count,
                   int replacement_shape,
                   int allow_replacement_fallback)
{
    PyObject *result = NULL;
    PyObject *result_tuple = NULL;
    PyObject *utf8_owner = NULL;
    const char *subject_data = NULL;
    Py_ssize_t subject_length = 0;
    int subject_is_bytes = 0;

    const char *repl_data = NULL;
    Py_ssize_t repl_length = 0;
    int repl_is_bytes = 0;

    pcre2_match_data *match_data = NULL;
    pcre2_match_context *match_context = NULL;
    pcre2_jit_stack *jit_stack = NULL;
    JitStackLimits jit_stack_limits;
    int match_data_from_pattern = 0;
    int match_context_from_pattern = 0;
    int substitute_callout_installed = 0;

    if (count < 0 || count > 8 ||
        (count > 1 && replacement_shape == SUBSTITUTE_REPLACEMENT_GENERAL)) {
        Py_RETURN_NOTIMPLEMENTED;
    }

    if (PyBytes_Check(repl_obj)) {
        repl_is_bytes = 1;
        repl_data = PyBytes_AS_STRING(repl_obj);
        repl_length = PyBytes_GET_SIZE(repl_obj);
    } else if (PyUnicode_Check(repl_obj)) {
        if (PyUnicode_READY(repl_obj) < 0) {
            goto error;
        }
        if (PyUnicode_IS_ASCII(repl_obj)) {
            repl_data = (const char *)PyUnicode_1BYTE_DATA(repl_obj);
            repl_length = PyUnicode_GET_LENGTH(repl_obj);
        } else {
            repl_data = PyUnicode_AsUTF8AndSize(repl_obj, &repl_length);
            if (repl_data == NULL) {
                if (allow_replacement_fallback &&
                    PyErr_ExceptionMatches(PyExc_UnicodeEncodeError)) {
                    /* Python can assemble replacement text containing lone
                     * surrogates without passing it through PCRE2's UTF-8. */
                    PyErr_Clear();
                    Py_RETURN_NOTIMPLEMENTED;
                }
                goto error;
            }
        }
    } else {
        PyErr_SetString(PyExc_TypeError, "replacement must be str or bytes");
        return NULL;
    }

    if (PyBytes_Check(subject_obj)) {
        subject_is_bytes = 1;
        Py_INCREF(subject_obj);
        utf8_owner = subject_obj;
        subject_data = PyBytes_AS_STRING(subject_obj);
        subject_length = PyBytes_GET_SIZE(subject_obj);
        if (ensure_valid_utf8_for_bytes_subject(self,
                                              subject_is_bytes,
                                              subject_data,
                                              subject_length) < 0) {
            goto error;
        }
    } else if (PyObject_CheckBuffer(subject_obj)) {
        const char *buf_data = NULL;
        Py_ssize_t buf_length = 0;
        PyObject *buf_view = buffer_bytes_from_object(subject_obj, &buf_data, &buf_length);
        if (buf_view == NULL) {
            return NULL;
        }
        subject_is_bytes = 1;
        utf8_owner = buf_view;
        subject_data = buf_data;
        subject_length = buf_length;
        if (ensure_valid_utf8_for_bytes_subject(self,
                                              subject_is_bytes,
                                              subject_data,
                                              subject_length) < 0) {
            goto error;
        }
    } else if (PyUnicode_Check(subject_obj)) {
        if (PyUnicode_READY(subject_obj) < 0) {
            goto error;
        }
        Py_INCREF(subject_obj);
        utf8_owner = subject_obj;
        if (PyUnicode_IS_ASCII(subject_obj)) {
            subject_data = (const char *)PyUnicode_1BYTE_DATA(subject_obj);
            subject_length = PyUnicode_GET_LENGTH(subject_obj);
        } else {
            subject_data = PyUnicode_AsUTF8AndSize(subject_obj, &subject_length);
            if (subject_data == NULL) {
                goto error;
            }
        }
    } else {
        PyErr_SetString(PyExc_TypeError,
                        "subject must be str, bytes, or a bytes-like buffer object (e.g. mmap.mmap)");
        return NULL;
    }

    if (ensure_subject_type_compatible(self, subject_obj, subject_is_bytes) < 0) {
        goto error;
    }

    if (subject_is_bytes != repl_is_bytes) {
        PyErr_SetString(PyExc_TypeError,
                        "replacement must be the same type as the subject");
        goto error;
    }

    match_data = pattern_match_data_acquire(self, &match_data_from_pattern);
    if (match_data == NULL) {
        PyErr_NoMemory();
        goto error;
    }

    int attempt_jit = use_direct_jit(self, self->fallback_match_options);
    MatchLimits limits = match_limits_read();
    if (attempt_jit || count > 1 || match_limits_custom(limits)) {
        match_context = pattern_match_context_acquire(self, 0, &match_context_from_pattern, limits);
        if (match_context == NULL) {
            PyErr_NoMemory();
            goto error;
        }
    }

    SubstituteLimitState limit_state = {(uint32_t)count, 0};

    if (count > 1) {
        int callout_rc = pcre2_set_substitute_callout(
            match_context,
            bounded_substitute_callout,
            &limit_state
        );
        if (callout_rc < 0) {
            raise_pcre_error("set_substitute_callout", callout_rc, 0);
            goto error;
        }
        substitute_callout_installed = 1;
    }

    if (attempt_jit) {
        jit_stack = jit_stack_cache_acquire(&jit_stack_limits);
        if (jit_stack == NULL) {
            PyErr_NoMemory();
            goto error;
        }
        pcre2_jit_stack_assign(match_context, NULL, jit_stack);
    }

    uint32_t sub_options = PCRE2_SUBSTITUTE_EXTENDED
                         | PCRE2_SUBSTITUTE_UNSET_EMPTY
                         | self->fallback_match_options;
    if (count <= 1) {
        sub_options |= PCRE2_SUBSTITUTE_OVERFLOW_LENGTH;
    }
    if (count != 1) {
        sub_options |= PCRE2_SUBSTITUTE_GLOBAL;
    }
    if (!subject_is_bytes) {
        sub_options |= PCRE2_NO_UTF_CHECK;
    }

    if (repl_length > PY_SSIZE_T_MAX - 16 ||
        subject_length > PY_SSIZE_T_MAX - repl_length - 16) {
        PyErr_NoMemory();
        goto error;
    }
    PCRE2_SIZE initial_outlen = (PCRE2_SIZE)(subject_length + repl_length + 16);
    PCRE2_SIZE bounded_max_outlen = 0;
    if (count > 1) {
        if (repl_length > (PY_SSIZE_T_MAX - subject_length - 16) / count) {
            PyErr_NoMemory();
            goto error;
        }
        initial_outlen = (PCRE2_SIZE)(
            subject_length + count * repl_length + 16
        );

        /* The callout runs after rendering the stopping match. Include that
         * temporary replacement even though it will be discarded. Without
         * OVERFLOW_LENGTH a small buffer returns immediately instead of
         * simulating replacements with the callout disabled. */
        Py_ssize_t per_replacement = repl_length;
        if (replacement_shape != SUBSTITUTE_REPLACEMENT_LITERAL) {
            /* A single capture can contribute at most one whole subject. */
            if (subject_length > PY_SSIZE_T_MAX - repl_length) {
                PyErr_NoMemory();
                goto error;
            }
            per_replacement += subject_length;
        }
        Py_ssize_t rendered_matches = count + 1;
        if (per_replacement >
            (PY_SSIZE_T_MAX - subject_length - 16) / rendered_matches) {
            PyErr_NoMemory();
            goto error;
        }
        bounded_max_outlen = (PCRE2_SIZE)(
            subject_length + rendered_matches * per_replacement + 16
        );
    }
    PCRE2_SIZE outlen = initial_outlen;
    PCRE2_SIZE out_capacity = initial_outlen;
    PCRE2_UCHAR *out = (PCRE2_UCHAR *)PyMem_Malloc(outlen);
    if (out == NULL) {
        PyErr_NoMemory();
        goto error;
    }

    /* pcre2_substitute executes JIT-compiled code whenever the pattern's
     * code block carries a JIT translation — even after this module's
     * jit_enabled flag was cleared by a JIT_BADOPTION fallback — so key the
     * serialization guard (PYPCRE_FORCE_JIT_LOCK platforms) on the compiled
     * code itself, not just on whether we assigned a jit stack. */
    size_t code_jit_size = 0;
    (void)pcre2_pattern_info(self->code, PCRE2_INFO_JITSIZE, &code_jit_size);
    int guard_jit = !(sub_options & PCRE2_NO_JIT) &&
                    (jit_stack != NULL || code_jit_size != 0);

    /* Bounded output grows by at most ten times the initial capacity:
     * four doublings plus one optional no-JIT retry. */
    int max_attempts = count > 1 ? 6 : 5;
    for (int attempts = 0; attempts < max_attempts; ++attempts) {
        limit_state.stopped = 0;
        int rc;
        /* The substitute callout (count limit) is C-only, and the subject,
         * replacement and output buffers are exclusively owned here, so the
         * call can run detached like the match entry points. */
        PyThreadState *substitute_save = NULL;
        if (PCRE2_SHOULD_DETACH(subject_length)) {
            substitute_save = PyEval_SaveThread();
        }
        if (guard_jit) {
            jit_guard_acquire();
        }
        rc = pcre2_substitute(self->code,
                              (PCRE2_SPTR)subject_data,
                              (PCRE2_SIZE)subject_length,
                              0,
                              sub_options,
                              match_data,
                              match_context,
                              (PCRE2_SPTR)repl_data,
                              (PCRE2_SIZE)repl_length,
                              out,
                              &outlen);
        if (guard_jit) {
            jit_guard_release();
        }
        if (substitute_save != NULL) {
            PyEval_RestoreThread(substitute_save);
        }
        if (rc == PCRE2_ERROR_NOMEMORY) {
            PCRE2_SIZE required = outlen;
            if (count > 1) {
                if (out_capacity >= bounded_max_outlen) {
                    PyMem_Free(out);
                    PyErr_NoMemory();
                    goto error;
                }
                required = out_capacity <= bounded_max_outlen / 2
                    ? out_capacity * 2
                    : bounded_max_outlen;
            } else if (required == (PCRE2_SIZE)-1) {
                if ((PCRE2_SIZE)subject_length > (PCRE2_SIZE)PY_SSIZE_T_MAX - initial_outlen) {
                    PyMem_Free(out);
                    PyErr_NoMemory();
                    goto error;
                }
                required = initial_outlen + (PCRE2_SIZE)subject_length;
            }
            if (required < initial_outlen) {
                required = initial_outlen;
            }
            if (required > (PCRE2_SIZE)PY_SSIZE_T_MAX) {
                PyMem_Free(out);
                PyErr_NoMemory();
                goto error;
            }
            void *new_out = PyMem_Realloc(out, required);
            if (new_out == NULL) {
                PyMem_Free(out);
                PyErr_NoMemory();
                goto error;
            }
            out = (PCRE2_UCHAR *)new_out;
            out_capacity = required;
            outlen = required;
            continue;
        }
        if (rc == PCRE2_ERROR_JIT_STACKLIMIT && !(sub_options & PCRE2_NO_JIT)) {
            /* pcre2_substitute() runs the JIT translation whenever the code
             * block has one.  On stack exhaustion, redo the substitution on
             * the interpreter; every other option is unchanged. */
            sub_options |= PCRE2_NO_JIT;
            outlen = out_capacity;
            continue;
        }
        if (rc < 0) {
            PCRE2_SIZE error_offset = pcre2_get_startchar(match_data);
            PyMem_Free(out);
            raise_pcre_error("substitute", rc, error_offset);
            goto error;
        }
        if (count > 1 && limit_state.stopped && rc > 0) {
            /* PCRE2 includes the rejected stopping match in its return value;
             * public subn() counts accepted replacements only. */
            rc -= 1;
        }

        PyObject *out_obj = NULL;
        if (subject_is_bytes) {
            out_obj = PyBytes_FromStringAndSize((const char *)out, (Py_ssize_t)outlen);
        } else if (ascii_prefix_length((const char *)out, (Py_ssize_t)outlen) ==
                   (Py_ssize_t)outlen) {
            out_obj = PyUnicode_New((Py_ssize_t)outlen, 127);
            if (out_obj != NULL) {
                memcpy(PyUnicode_1BYTE_DATA(out_obj), out, (size_t)outlen);
            }
        } else {
            out_obj = PyUnicode_DecodeUTF8((const char *)out, (Py_ssize_t)outlen, "strict");
        }
        PyMem_Free(out);
        if (out_obj == NULL) {
            goto error;
        }

        result_tuple = PyTuple_New(2);
        if (result_tuple == NULL) {
            Py_DECREF(out_obj);
            goto error;
        }
        PyObject *count_obj = PyLong_FromLong((long)rc);
        if (count_obj == NULL) {
            Py_DECREF(out_obj);
            Py_DECREF(result_tuple);
            goto error;
        }
        PyTuple_SET_ITEM(result_tuple, 0, out_obj);
        PyTuple_SET_ITEM(result_tuple, 1, count_obj);
        result = result_tuple;
        goto cleanup;
    }

    PyMem_Free(out);
    PyErr_NoMemory();

error:
    Py_XDECREF(result);
    result = NULL;

cleanup:
    if (substitute_callout_installed && match_context != NULL) {
        int clear_rc = pcre2_set_substitute_callout(match_context, NULL, NULL);
        if (clear_rc < 0) {
            /* Never publish a context that could retain a pointer to the
             * stack-local limit state, even if a future PCRE2 build reports a
             * failure while clearing the callout. */
            pcre2_match_context_free(match_context);
            match_context = NULL;
        }
    }
    if (jit_stack != NULL) {
        if (match_context != NULL) {
            pcre2_jit_stack_assign(match_context, NULL, NULL);
        }
        jit_stack_cache_release(jit_stack, &jit_stack_limits);
    }
    if (match_context != NULL) {
        pattern_match_context_release(self, match_context, 0, match_context_from_pattern);
    }
    if (match_data != NULL) {
        pattern_match_data_release(self, match_data, match_data_from_pattern);
    }
    Py_XDECREF(utf8_owner);
    return result;
}

static PyObject *
Pattern_substitute_method(PatternObject *self, PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"subject", "replacement", "count", NULL};
    PyObject *subject = NULL;
    PyObject *replacement = NULL;
    Py_ssize_t count = 0;

    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "OOn", kwlist,
                                     &subject, &replacement, &count)) {
        return NULL;
    }

    return Pattern_substitute(
        self,
        subject,
        replacement,
        count,
        SUBSTITUTE_REPLACEMENT_GENERAL,
        0
    );
}

static PyObject *
Pattern_split(PatternObject *self,
              PyObject *subject_obj,
              Py_ssize_t maxsplit)
{
    PyObject *result = NULL;
    pcre2_match_data *match_data = NULL;
    pcre2_match_context *match_context = NULL;
    pcre2_jit_stack *jit_stack = NULL;
    JitStackLimits jit_stack_limits;
    int match_data_from_pattern = 0;
    int match_context_from_pattern = 0;
    int match_context_used_offset_limit = 0;

    PyObject *utf8_owner = NULL;
    const char *utf8_data = NULL;
    Py_ssize_t subject_length_bytes = 0;
    Py_ssize_t logical_length = 0;
    int subject_is_bytes = PyBytes_Check(subject_obj);
    int subject_is_ascii = 0;

    if (subject_is_bytes) {
        Py_INCREF(subject_obj);
        utf8_owner = subject_obj;
        utf8_data = PyBytes_AS_STRING(subject_obj);
        subject_length_bytes = PyBytes_GET_SIZE(subject_obj);
        logical_length = subject_length_bytes;
        if (ensure_valid_utf8_for_bytes_subject(self,
                                                subject_is_bytes,
                                                utf8_data,
                                                subject_length_bytes) < 0) {
            goto error;
        }
    } else if (PyUnicode_Check(subject_obj)) {
        if (PyUnicode_READY(subject_obj) < 0) {
            goto error;
        }
        Py_INCREF(subject_obj);
        utf8_owner = subject_obj;
        logical_length = PyUnicode_GET_LENGTH(subject_obj);
        if (PyUnicode_IS_ASCII(subject_obj)) {
            subject_is_ascii = 1;
            utf8_data = (const char *)PyUnicode_1BYTE_DATA(subject_obj);
            subject_length_bytes = logical_length;
        } else {
            const char *data = PyUnicode_AsUTF8AndSize(subject_obj, &subject_length_bytes);
            if (data == NULL) {
                goto error;
            }
            utf8_data = data;
        }
    } else if (PyObject_CheckBuffer(subject_obj)) {
        const char *buf_data = NULL;
        Py_ssize_t buf_length = 0;
        PyObject *buf_view = buffer_bytes_from_object(subject_obj, &buf_data, &buf_length);
        if (buf_view == NULL) {
            goto error;
        }
        utf8_owner = buf_view;
        utf8_data = buf_data;
        subject_length_bytes = buf_length;
        logical_length = buf_length;
        subject_is_bytes = 1;
        if (ensure_valid_utf8_for_bytes_subject(self,
                                                subject_is_bytes,
                                                utf8_data,
                                                subject_length_bytes) < 0) {
            goto error;
        }
    } else {
        PyErr_SetString(PyExc_TypeError,
                        "subject must be str, bytes, or a bytes-like buffer object (e.g. mmap.mmap)");
        goto error;
    }

    if (ensure_subject_type_compatible(self, subject_obj, subject_is_bytes) < 0) {
        goto error;
    }

    result = PyList_New(0);
    if (result == NULL) {
        goto error;
    }
    Py_ssize_t last_end = 0;
    PyObject *tail = NULL;
    if (maxsplit < 0) {
        goto split_append_tail;
    }

    uint32_t capture_count = self->capture_count;

    match_data = pattern_match_data_acquire(self, &match_data_from_pattern);
    if (match_data == NULL) {
        PyErr_NoMemory();
        goto error;
    }

    uint32_t options = self->fallback_match_options;
    int attempt_jit = use_direct_jit(self, options);
    MatchLimits limits = match_limits_read();
    if (attempt_jit || match_limits_custom(limits)) {
        match_context = pattern_match_context_acquire(self, 0, &match_context_from_pattern, limits);
        if (match_context == NULL) {
            PyErr_NoMemory();
            goto error;
        }
    }
    if (attempt_jit) {
        jit_stack = jit_stack_cache_acquire(&jit_stack_limits);
        if (jit_stack == NULL) {
            PyErr_NoMemory();
            goto error;
        }
        pcre2_jit_stack_assign(match_context, NULL, jit_stack);
    }

    if (!subject_is_bytes) {
        options |= PCRE2_NO_UTF_CHECK;
    }

    PCRE2_SIZE *ovector = pcre2_get_ovector_pointer(match_data);
    if (ovector == NULL) {
        PyErr_SetString(PyExc_RuntimeError, "PCRE2 returned empty match data");
        goto error;
    }
    uint32_t available_pairs = pcre2_get_ovector_count(match_data);

    Py_ssize_t current_byte = 0;
    Py_ssize_t splits_done = 0;
    GlobalMatchRetry retry = GLOBAL_NO_RETRY;
    /* Same policy as findall: detach for the (potentially long) first scan;
     * on GIL builds stop after the first match so that patterns producing
     * many tiny matches don't pay a GIL hand-off per match. */
    int release_gil_for_match = PCRE2_SHOULD_DETACH(subject_length_bytes);

    while (1) {
        if (maxsplit > 0 && splits_done >= maxsplit) {
            break;
        }
        if (current_byte > subject_length_bytes) {
            break;
        }

        int rc = 0;
        uint32_t current_options = options;
        if (retry == GLOBAL_RETRY_NONEMPTY) {
            current_options |= PCRE2_NOTEMPTY_ATSTART | PCRE2_ANCHORED;
        }
        int use_jit = attempt_jit && retry != GLOBAL_RETRY_NONEMPTY;
        if (use_jit) {
            if (release_gil_for_match) {
                PCRE2_JIT_CALL_MAYBE_RELEASE_GIL(pcre2_jit_match(self->code,
                                                                 (PCRE2_SPTR)utf8_data,
                                                                 (PCRE2_SIZE)subject_length_bytes,
                                                                 (PCRE2_SIZE)current_byte,
                                                                 current_options | self->inline_match_options,
                                                                 match_data,
                                                                 match_context),
                                                 subject_length_bytes);
            } else {
                jit_guard_acquire();
                rc = pcre2_jit_match(self->code,
                                     (PCRE2_SPTR)utf8_data,
                                     (PCRE2_SIZE)subject_length_bytes,
                                     (PCRE2_SIZE)current_byte,
                                     current_options | self->inline_match_options,
                                     match_data,
                                     match_context);
                jit_guard_release();
            }
            if (rc == PCRE2_ERROR_JIT_BADOPTION || rc == PCRE2_ERROR_BADOPTION) {
                pattern_jit_set(self, 0);
                attempt_jit = 0;
                if (match_context != NULL) {
                    pcre2_jit_stack_assign(match_context, NULL, NULL);
                }
                if (jit_stack != NULL) {
                    jit_stack_cache_release(jit_stack, &jit_stack_limits);
                    jit_stack = NULL;
                }
                use_jit = 0;
            } else if (rc == PCRE2_ERROR_JIT_STACKLIMIT) {
                /* Retry this position on the interpreter (no JIT stack). */
                current_options |= PCRE2_NO_JIT;
                use_jit = 0;
            } else if (rc == PCRE2_ERROR_NOMATCH) {
                goto split_no_match;
            } else if (rc < 0) {
                PCRE2_SIZE error_offset = pcre2_get_startchar(match_data);
                raise_pcre_error("jit_match", rc, error_offset);
                goto error;
            }
        }

        if (!use_jit) {
            if (release_gil_for_match) {
                PCRE2_CALL_MAYBE_RELEASE_GIL(pcre2_match(self->code,
                                                         (PCRE2_SPTR)utf8_data,
                                                         (PCRE2_SIZE)subject_length_bytes,
                                                         (PCRE2_SIZE)current_byte,
                                                         current_options,
                                                         match_data,
                                                         match_context),
                                             subject_length_bytes);
            } else {
                rc = pcre2_match(self->code,
                                 (PCRE2_SPTR)utf8_data,
                                 (PCRE2_SIZE)subject_length_bytes,
                                 (PCRE2_SIZE)current_byte,
                                 current_options,
                                 match_data,
                                 match_context);
            }
            if (rc == PCRE2_ERROR_NOMATCH) {
                goto split_no_match;
            }
            if (rc < 0) {
                PCRE2_SIZE error_offset = pcre2_get_startchar(match_data);
                raise_pcre_error("match", rc, error_offset);
                goto error;
            }
        }

#if !defined(Py_GIL_DISABLED)
        release_gil_for_match = 0;
#endif
        Py_ssize_t start_byte = (Py_ssize_t)ovector[0];
        Py_ssize_t end_byte = (Py_ssize_t)ovector[1];

        if (retry == GLOBAL_RETRY_EMPTY && start_byte == current_byte && end_byte == current_byte) {
            retry = GLOBAL_RETRY_NONEMPTY;
            continue;
        }

        PyObject *piece = extract_value_from_offsets(subject_obj, utf8_data, subject_is_bytes,
                                                     subject_is_ascii, last_end, start_byte);
        if (piece == NULL) {
            goto error;
        }
        if (PyList_Append(result, piece) < 0) {
            Py_DECREF(piece);
            goto error;
        }
        Py_DECREF(piece);

        if (capture_count > 0) {
            uint32_t group_limit = capture_count;
            if (group_limit > available_pairs - 1) {
                group_limit = available_pairs - 1;
            }
            for (uint32_t i = 1; i <= group_limit; ++i) {
                Py_ssize_t g_start = (Py_ssize_t)ovector[(size_t)i * 2];
                Py_ssize_t g_end = (Py_ssize_t)ovector[(size_t)i * 2 + 1];
                PyObject *group_value = extract_value_from_offsets(subject_obj, utf8_data,
                                                                    subject_is_bytes,
                                                                    subject_is_ascii,
                                                                    g_start, g_end);
                if (group_value == NULL) {
                    goto error;
                }
                if (PyList_Append(result, group_value) < 0) {
                    Py_DECREF(group_value);
                    goto error;
                }
                Py_DECREF(group_value);
            }
        }

        last_end = end_byte;
        splits_done += 1;
        retry = global_retry_after_match(current_byte, start_byte, end_byte);
        current_byte = end_byte;
        continue;

split_no_match:
        if (retry != GLOBAL_RETRY_NONEMPTY) {
            break;
        }
        retry = GLOBAL_NO_RETRY;
        if (current_byte >= subject_length_bytes) {
            break;
        }
        int single_byte = subject_is_bytes
            ? (self->compile_options & PCRE2_UTF) == 0
            : subject_is_ascii;
        current_byte = global_crlf_at(self, utf8_data, subject_length_bytes, current_byte)
            ? current_byte + 2
            : advance_one_character(utf8_data, subject_length_bytes, current_byte, single_byte);
    }

split_append_tail:
    tail = extract_value_from_offsets(subject_obj, utf8_data, subject_is_bytes,
                                      subject_is_ascii, last_end, subject_length_bytes);
    if (tail == NULL) {
        goto error;
    }
    if (PyList_Append(result, tail) < 0) {
        Py_DECREF(tail);
        goto error;
    }
    Py_DECREF(tail);

    goto cleanup;

error:
    Py_XDECREF(result);
    result = NULL;

cleanup:
    if (jit_stack != NULL) {
        if (match_context != NULL) {
            pcre2_jit_stack_assign(match_context, NULL, NULL);
        }
        jit_stack_cache_release(jit_stack, &jit_stack_limits);
    }
    if (match_context != NULL) {
        pattern_match_context_release(self, match_context, match_context_used_offset_limit, match_context_from_pattern);
    }
    if (match_data != NULL) {
        pattern_match_data_release(self, match_data, match_data_from_pattern);
    }
    Py_XDECREF(utf8_owner);
    return result;
}

static PyObject *
Pattern_split_method(PatternObject *self, PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"subject", "maxsplit", NULL};
    PyObject *subject = NULL;
    Py_ssize_t maxsplit = 0;

    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "O|n", kwlist,
                                     &subject, &maxsplit)) {
        return NULL;
    }

    return Pattern_split(self, subject, maxsplit);
}

/*
 * Private vectorcall entry points used by the Python wrapper's default-shape
 * dispatch.  The public methods retain their keyword-compatible ABI; these
 * helpers only remove temporary tuple/keyword objects from the allocation-heavy
 * findall/substitute paths.  Replacement and match ownership remain unchanged.
 */
static PyObject *
Pattern_findall_fast(PatternObject *self, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs != 1) {
        PyErr_Format(PyExc_TypeError,
                     "_findall_fast() takes exactly 1 positional argument (%zd given)",
                     nargs);
        return NULL;
    }
    return Pattern_findall(self, args[0], 0, -1, 0);
}

/* The literal shortcuts operate directly on Python's code points. Reject
 * isolated surrogates as the standard UTF-8 path would, without encoding
 * and allocating a second copy of valid text. */
static inline int
validate_literal_subject(PyObject *subject)
{
    if (!PyUnicode_Check(subject)) {
        return 0;
    }
    if (PyUnicode_READY(subject) < 0) {
        return -1;
    }
    const int kind = PyUnicode_KIND(subject);
    if (kind == PyUnicode_1BYTE_KIND) {
        return 0;
    }

    Py_ssize_t length = PyUnicode_GET_LENGTH(subject);
    unsigned int has_surrogates = 0;
    if (kind == PyUnicode_2BYTE_KIND) {
        const Py_UCS2 *data = PyUnicode_2BYTE_DATA(subject);
        for (Py_ssize_t i = 0; i < length; ++i) {
            has_surrogates |= (data[i] & 0xf800u) == 0xd800u;
        }
    } else {
        const Py_UCS4 *data = PyUnicode_4BYTE_DATA(subject);
        for (Py_ssize_t i = 0; i < length; ++i) {
            has_surrogates |= (data[i] & 0xfffff800u) == 0xd800u;
        }
    }
    if (has_surrogates && PyUnicode_AsUTF8AndSize(subject, NULL) == NULL) {
        return -1;
    }
    return 0;
}

static PyObject *
Pattern_split_literal_capture_fast(PatternObject *self,
                                   PyObject *const *args,
                                   Py_ssize_t nargs)
{
    (void)self;
    if (nargs != 3) {
        PyErr_Format(
            PyExc_TypeError,
            "_split_literal_capture_fast() takes exactly 3 positional arguments (%zd given)",
            nargs
        );
        return NULL;
    }

    int subject_is_bytes = PyBytes_CheckExact(args[0]);
    if ((!subject_is_bytes && !PyUnicode_CheckExact(args[0])) ||
        (subject_is_bytes
            ? !PyBytes_CheckExact(args[1])
            : !PyUnicode_CheckExact(args[1]))) {
        Py_RETURN_NOTIMPLEMENTED;
    }

    Py_ssize_t maxsplit = PyLong_AsSsize_t(args[2]);
    if (maxsplit == -1 && PyErr_Occurred()) {
        return NULL;
    }
    if (!subject_is_bytes && validate_literal_subject(args[0]) < 0) {
        return NULL;
    }
    Py_ssize_t split_limit = maxsplit == 0
        ? -1
        : (maxsplit < 0 ? 0 : maxsplit);

    PyObject *pieces = subject_is_bytes
        ? PyObject_CallMethod(args[0], "split", "On", args[1], split_limit)
        : PyUnicode_Split(args[0], args[1], split_limit);
    if (pieces == NULL) {
        return NULL;
    }
    if (!PyList_CheckExact(pieces)) {
        Py_DECREF(pieces);
        PyErr_SetString(PyExc_RuntimeError, "built-in split returned a non-list");
        return NULL;
    }

    Py_ssize_t piece_count = PyList_GET_SIZE(pieces);
    if (piece_count <= 1) {
        return pieces;
    }
    if (piece_count > PY_SSIZE_T_MAX / 2) {
        Py_DECREF(pieces);
        PyErr_NoMemory();
        return NULL;
    }

    PyObject *result = PyList_New(piece_count * 2 - 1);
    if (result == NULL) {
        Py_DECREF(pieces);
        return NULL;
    }
    for (Py_ssize_t index = 0; index < piece_count; ++index) {
        PyObject *piece = PyList_GET_ITEM(pieces, index);
        /* Transfer the temporary list's owned piece reference directly into
         * the final list.  Leave a valid singleton behind so list teardown
         * never observes a NULL slot. */
        Py_INCREF(Py_None);
        PyList_SET_ITEM(pieces, index, Py_None);
        PyList_SET_ITEM(result, index * 2, piece);
        if (index + 1 < piece_count) {
            Py_INCREF(args[1]);
            PyList_SET_ITEM(result, index * 2 + 1, args[1]);
        }
    }
    Py_DECREF(pieces);
    return result;
}

static PyObject *
Pattern_split_literal_captures_fast(PatternObject *self,
                                    PyObject *const *args,
                                    Py_ssize_t nargs)
{
    (void)self;
    if (nargs != 4) {
        PyErr_Format(
            PyExc_TypeError,
            "_split_literal_captures_fast() takes exactly 4 positional arguments (%zd given)",
            nargs
        );
        return NULL;
    }

    int subject_is_bytes = PyBytes_CheckExact(args[0]);
    if ((!subject_is_bytes && !PyUnicode_CheckExact(args[0])) ||
        (subject_is_bytes
            ? !PyBytes_CheckExact(args[1])
            : !PyUnicode_CheckExact(args[1])) ||
        !PyTuple_CheckExact(args[2])) {
        Py_RETURN_NOTIMPLEMENTED;
    }

    Py_ssize_t group_count = PyTuple_GET_SIZE(args[2]);
    if (group_count < 2 || group_count > 8) {
        Py_RETURN_NOTIMPLEMENTED;
    }
    for (Py_ssize_t index = 0; index < group_count; ++index) {
        PyObject *group = PyTuple_GET_ITEM(args[2], index);
        if (subject_is_bytes
                ? !PyBytes_CheckExact(group)
                : !PyUnicode_CheckExact(group)) {
            Py_RETURN_NOTIMPLEMENTED;
        }
    }

    Py_ssize_t maxsplit = PyLong_AsSsize_t(args[3]);
    if (maxsplit == -1 && PyErr_Occurred()) {
        return NULL;
    }
    if (!subject_is_bytes && validate_literal_subject(args[0]) < 0) {
        return NULL;
    }
    Py_ssize_t split_limit = maxsplit == 0
        ? -1
        : (maxsplit < 0 ? 0 : maxsplit);

    PyObject *pieces = subject_is_bytes
        ? PyObject_CallMethod(args[0], "split", "On", args[1], split_limit)
        : PyUnicode_Split(args[0], args[1], split_limit);
    if (pieces == NULL) {
        return NULL;
    }
    if (!PyList_CheckExact(pieces)) {
        Py_DECREF(pieces);
        PyErr_SetString(PyExc_RuntimeError, "built-in split returned a non-list");
        return NULL;
    }

    Py_ssize_t piece_count = PyList_GET_SIZE(pieces);
    if (piece_count <= 1) {
        return pieces;
    }
    Py_ssize_t match_count = piece_count - 1;
    if (match_count > (PY_SSIZE_T_MAX - piece_count) / group_count) {
        Py_DECREF(pieces);
        PyErr_NoMemory();
        return NULL;
    }

    Py_ssize_t result_count = piece_count + match_count * group_count;
    PyObject *result = PyList_New(result_count);
    if (result == NULL) {
        Py_DECREF(pieces);
        return NULL;
    }
    Py_ssize_t output_index = 0;
    for (Py_ssize_t piece_index = 0;
         piece_index < piece_count;
         ++piece_index) {
        PyObject *piece = PyList_GET_ITEM(pieces, piece_index);
        Py_INCREF(Py_None);
        PyList_SET_ITEM(pieces, piece_index, Py_None);
        PyList_SET_ITEM(result, output_index++, piece);
        if (piece_index + 1 < piece_count) {
            for (Py_ssize_t group_index = 0;
                 group_index < group_count;
                 ++group_index) {
                PyObject *group = PyTuple_GET_ITEM(args[2], group_index);
                Py_INCREF(group);
                PyList_SET_ITEM(result, output_index++, group);
            }
        }
    }
    Py_DECREF(pieces);
    return result;
}

static PyObject *
Pattern_substitute_fast(PatternObject *self, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs != 2 && nargs != 3) {
        PyErr_Format(PyExc_TypeError,
                     "_substitute_fast() takes 2 or 3 positional arguments (%zd given)",
                     nargs);
        return NULL;
    }
    Py_ssize_t count = 0;
    if (nargs == 3) {
        count = PyLong_AsSsize_t(args[2]);
        if (count == -1 && PyErr_Occurred()) {
            return NULL;
        }
    }
    int replacement_shape = SUBSTITUTE_REPLACEMENT_GENERAL;
    if (count > 1) {
        if (PyBytes_CheckExact(args[1])) {
            const char *data = PyBytes_AS_STRING(args[1]);
            Py_ssize_t length = PyBytes_GET_SIZE(args[1]);
            if (memchr(data, '\\', (size_t)length) == NULL &&
                memchr(data, '$', (size_t)length) == NULL) {
                replacement_shape = SUBSTITUTE_REPLACEMENT_LITERAL;
            }
        } else if (PyUnicode_CheckExact(args[1]) &&
                   PyUnicode_FindChar(
                       args[1], '\\', 0, PyUnicode_GET_LENGTH(args[1]), 1
                   ) < 0 &&
                   PyUnicode_FindChar(
                       args[1], '$', 0, PyUnicode_GET_LENGTH(args[1]), 1
                   ) < 0) {
            replacement_shape = SUBSTITUTE_REPLACEMENT_LITERAL;
        }
    }
    return Pattern_substitute(
        self, args[0], args[1], count, replacement_shape, 1
    );
}

static Py_UCS4
replacement_character_at(PyObject *replacement,
                         int replacement_is_bytes,
                         Py_ssize_t index)
{
    return replacement_is_bytes
        ? (unsigned char)PyBytes_AS_STRING(replacement)[index]
        : PyUnicode_ReadChar(replacement, index);
}

static Py_ssize_t
replacement_find_character(PyObject *replacement,
                           int replacement_is_bytes,
                           Py_UCS4 character,
                           Py_ssize_t start,
                           Py_ssize_t length)
{
    if (!replacement_is_bytes) {
        return PyUnicode_FindChar(replacement, character, start, length, 1);
    }
    const char *data = PyBytes_AS_STRING(replacement);
    const char *found = memchr(
        data + start, (unsigned char)character, (size_t)(length - start)
    );
    return found == NULL ? -1 : (Py_ssize_t)(found - data);
}

static PyObject *
pattern_translate_single_replacement(PatternObject *self,
                                     PyObject *replacement,
                                     int *handled)
{
    *handled = 0;
    int replacement_is_bytes = PyBytes_CheckExact(replacement);
    if (!replacement_is_bytes && !PyUnicode_CheckExact(replacement)) {
        return NULL;
    }
    if (!replacement_is_bytes && PyUnicode_READY(replacement) < 0) {
        return NULL;
    }
    Py_ssize_t length = replacement_is_bytes
        ? PyBytes_GET_SIZE(replacement) : PyUnicode_GET_LENGTH(replacement);
    Py_ssize_t slash_index = replacement_find_character(
        replacement, replacement_is_bytes, '\\', 0, length
    );
    if (slash_index < 0 ||
        replacement_find_character(
            replacement, replacement_is_bytes, '$', 0, length
        ) >= 0 ||
        slash_index + 1 >= length) {
        return NULL;
    }

    Py_UCS4 following = replacement_character_at(
        replacement, replacement_is_bytes, slash_index + 1
    );
    if (following >= '1' && following <= '9') {
        if ((uint32_t)(following - '0') > self->capture_count ||
            (slash_index + 2 < length &&
             replacement_character_at(
                 replacement, replacement_is_bytes, slash_index + 2
             ) >= '0' &&
             replacement_character_at(
                 replacement, replacement_is_bytes, slash_index + 2
             ) <= '9') ||
            replacement_find_character(
                replacement,
                replacement_is_bytes,
                '\\',
                slash_index + 2,
                length
            ) >= 0) {
            return NULL;
        }
        /* Emit PCRE2's ${n} form: \g<n> in replacement strings is only
         * understood by PCRE2 >= 10.44 and raises BADREPESCAPE on older
         * runtimes (Ubuntu 24.04 ships 10.42).  ${n} has been valid since
         * 10.00 and the surrounding literal text is guaranteed to contain
         * no '$' by the checks above. */
        if (length > PY_SSIZE_T_MAX - 2) {
            PyErr_NoMemory();
            return NULL;
        }
        *handled = 1;
        Py_ssize_t result_length = length + 2;
        if (replacement_is_bytes) {
            PyObject *result = PyBytes_FromStringAndSize(NULL, result_length);
            if (result == NULL) {
                return NULL;
            }
            char *output = PyBytes_AS_STRING(result);
            const char *input = PyBytes_AS_STRING(replacement);
            memcpy(output, input, (size_t)slash_index);
            output[slash_index] = '$';
            output[slash_index + 1] = '{';
            output[slash_index + 2] = (char)following;
            output[slash_index + 3] = '}';
            memcpy(output + slash_index + 4,
                   input + slash_index + 2,
                   (size_t)(length - slash_index - 2));
            return result;
        }

        PyObject *result = PyUnicode_New(
            result_length, PyUnicode_MAX_CHAR_VALUE(replacement)
        );
        if (result == NULL) {
            return NULL;
        }
        if ((slash_index > 0 &&
             PyUnicode_CopyCharacters(
                 result, 0, replacement, 0, slash_index
             ) < 0) ||
            PyUnicode_WriteChar(result, slash_index, '$') < 0 ||
            PyUnicode_WriteChar(result, slash_index + 1, '{') < 0 ||
            PyUnicode_WriteChar(result, slash_index + 2, following) < 0 ||
            PyUnicode_WriteChar(result, slash_index + 3, '}') < 0 ||
            (slash_index + 2 < length &&
             PyUnicode_CopyCharacters(result,
                                      slash_index + 4,
                                      replacement,
                                      slash_index + 2,
                                      length - slash_index - 2) < 0)) {
            Py_DECREF(result);
            return NULL;
        }
        return result;
    }

    if (following != 'g' || slash_index + 4 >= length ||
        replacement_character_at(
            replacement, replacement_is_bytes, slash_index + 2
        ) != '<') {
        return NULL;
    }
    char name[129];
    Py_ssize_t name_length = 0;
    uint32_t group_index = 0;
    int numeric = 1;
    Py_ssize_t cursor = slash_index + 3;
    while (cursor < length) {
        Py_UCS4 character = replacement_character_at(
            replacement, replacement_is_bytes, cursor
        );
        if (character == '>') {
            break;
        }
        if (character == 0 || character > 0x7f || name_length >= 128) {
            return NULL;
        }
        name[name_length++] = (char)character;
        if (character < '0' || character > '9') {
            numeric = 0;
        } else if (numeric) {
            uint32_t digit = (uint32_t)(character - '0');
            if (group_index > (UINT32_MAX - digit) / 10) {
                return NULL;
            }
            group_index = group_index * 10 + digit;
        }
        cursor += 1;
    }
    if (name_length == 0 || cursor >= length ||
        replacement_find_character(
            replacement,
            replacement_is_bytes,
            '\\',
            cursor + 1,
            length
        ) >= 0) {
        return NULL;
    }
    if (numeric) {
        if (group_index > self->capture_count) {
            return NULL;
        }
    } else {
        name[name_length] = '\0';
        int resolved = pcre2_substring_number_from_name(self->code, (PCRE2_SPTR)name);
        if (resolved < 0 && resolved != PCRE2_ERROR_NOUNIQUESUBSTRING) {
            return NULL;
        }
    }
    *handled = 1;
    /* Rewrite \g<name> as ${name} (same runtime-compatibility reason as
     * above): "\\g<" + name + ">" (4 + n chars) becomes "${" + name + "}"
     * (3 + n chars), so the result is exactly one character shorter. */
    {
        Py_ssize_t result_length = length - 1;
        Py_ssize_t tail_start = cursor + 1;
        Py_ssize_t tail_length = length - tail_start;
        if (replacement_is_bytes) {
            PyObject *result = PyBytes_FromStringAndSize(NULL, result_length);
            if (result == NULL) {
                return NULL;
            }
            char *output = PyBytes_AS_STRING(result);
            const char *input = PyBytes_AS_STRING(replacement);
            memcpy(output, input, (size_t)slash_index);
            output[slash_index] = '$';
            output[slash_index + 1] = '{';
            memcpy(output + slash_index + 2, name, (size_t)name_length);
            output[slash_index + 2 + name_length] = '}';
            memcpy(output + slash_index + 3 + name_length,
                   input + tail_start,
                   (size_t)tail_length);
            return result;
        }
        PyObject *result = PyUnicode_New(
            result_length, PyUnicode_MAX_CHAR_VALUE(replacement)
        );
        if (result == NULL) {
            return NULL;
        }
        if ((slash_index > 0 &&
             PyUnicode_CopyCharacters(result, 0, replacement, 0, slash_index) < 0) ||
            PyUnicode_WriteChar(result, slash_index, '$') < 0 ||
            PyUnicode_WriteChar(result, slash_index + 1, '{') < 0) {
            Py_DECREF(result);
            return NULL;
        }
        for (Py_ssize_t i = 0; i < name_length; ++i) {
            if (PyUnicode_WriteChar(result, slash_index + 2 + i,
                                    (Py_UCS4)(unsigned char)name[i]) < 0) {
                Py_DECREF(result);
                return NULL;
            }
        }
        if (PyUnicode_WriteChar(result, slash_index + 2 + name_length, '}') < 0 ||
            (tail_length > 0 &&
             PyUnicode_CopyCharacters(result,
                                      slash_index + 3 + name_length,
                                      replacement,
                                      tail_start,
                                      tail_length) < 0)) {
            Py_DECREF(result);
            return NULL;
        }
        return result;
    }
}

static PyObject *
Pattern_substitute_python_fast(PatternObject *self,
                               PyObject *const *args,
                               Py_ssize_t nargs)
{
    if (nargs != 2 && nargs != 3) {
        PyErr_Format(PyExc_TypeError,
                     "_substitute_python_fast() takes 2 or 3 positional arguments (%zd given)",
                     nargs);
        return NULL;
    }
    Py_ssize_t count = 0;
    if (nargs == 3) {
        count = PyLong_AsSsize_t(args[2]);
        if (count == -1 && PyErr_Occurred()) {
            return NULL;
        }
    }
    int handled = 0;
    PyObject *replacement = pattern_translate_single_replacement(
        self, args[1], &handled
    );
    if (replacement == NULL) {
        if (PyErr_Occurred()) {
            return NULL;
        }
        Py_RETURN_NOTIMPLEMENTED;
    }
    PyObject *result = Pattern_substitute(
        self,
        args[0],
        replacement,
        count,
        SUBSTITUTE_REPLACEMENT_SINGLE_REFERENCE,
        1
    );
    Py_DECREF(replacement);
    return result;
}

/*
 * These lookup helpers are intentionally private.  They are used only by the
 * high-level parallel fan-out when every optional argument has its default
 * value, avoiding a Python wrapper call and its keyword dictionary per item.
 * The owner is still supplied so Match.re retains the public Pattern wrapper.
 */
static PyObject *
Pattern_lookup_fast(PatternObject *self,
                   PyObject *const *args,
                   Py_ssize_t nargs,
                   int mode,
                   const char *name)
{
    if (nargs != 2) {
        PyErr_Format(PyExc_TypeError,
                     "%s() takes exactly 2 positional arguments (%zd given)",
                     name, nargs);
        return NULL;
    }
    return Pattern_execute(self, args[0], 0, -1, 0, mode, args[1]);
}

static PyObject *
Pattern_match_fast(PatternObject *self, PyObject *const *args, Py_ssize_t nargs)
{
    return Pattern_lookup_fast(self, args, nargs, EXEC_MODE_MATCH, "_match_fast");
}

static PyObject *
Pattern_search_fast(PatternObject *self, PyObject *const *args, Py_ssize_t nargs)
{
    return Pattern_lookup_fast(self, args, nargs, EXEC_MODE_SEARCH, "_search_fast");
}

static PyObject *
Pattern_fullmatch_fast(PatternObject *self, PyObject *const *args, Py_ssize_t nargs)
{
    return Pattern_lookup_fast(self, args, nargs, EXEC_MODE_FULLMATCH, "_fullmatch_fast");
}

static PyObject *
Pattern_finditer_fast(PatternObject *self, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs != 5) {
        PyErr_Format(PyExc_TypeError,
                     "_finditer_fast() takes exactly 5 positional arguments (%zd given)",
                     nargs);
        return NULL;
    }

    Py_ssize_t pos = PyNumber_AsSsize_t(args[1], PyExc_OverflowError);
    if (pos == (Py_ssize_t)-1 && PyErr_Occurred()) {
        return NULL;
    }
    Py_ssize_t endpos = PyNumber_AsSsize_t(args[2], PyExc_OverflowError);
    if (endpos == (Py_ssize_t)-1 && PyErr_Occurred()) {
        return NULL;
    }
    uint32_t options = 0;
    if (coerce_uint32_argument(args[3], "options", &options) < 0) {
        return NULL;
    }
    return Pattern_create_finditer(self, args[0], pos, endpos, options, args[4], NULL);
}

static PyObject *
Pattern_split_fast(PatternObject *self, PyObject *const *args, Py_ssize_t nargs)
{
    if (nargs != 2) {
        PyErr_Format(PyExc_TypeError,
                     "_split_fast() takes exactly 2 positional arguments (%zd given)",
                     nargs);
        return NULL;
    }
    Py_ssize_t maxsplit = PyLong_AsSsize_t(args[1]);
    if (maxsplit == (Py_ssize_t)-1 && PyErr_Occurred()) {
        return NULL;
    }
    return Pattern_split(self, args[0], maxsplit);
}

static PyMethodDef Pattern_methods[] = {
    {"findall", (PyCFunction)Pattern_findall_method, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Return a list of all non-overlapping matches.")},
    {"substitute", (PyCFunction)Pattern_substitute_method, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Fast substitution using pcre2_substitute.")},
    {"finditer", (PyCFunction)Pattern_finditer_method, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Return an iterator over successive matches.")},
    {"split", (PyCFunction)Pattern_split_method, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Split the subject by occurrences of the pattern.")},
    {"match", (PyCFunction)Pattern_match_method, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Match the pattern at the start of the subject.")},
    {"search", (PyCFunction)Pattern_search_method, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Search the subject for the pattern." )},
    {"fullmatch", (PyCFunction)Pattern_fullmatch_method, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Require the pattern to match the entire subject." )},
    {"_findall_fast", (PyCFunction)(void(*)(void))Pattern_findall_fast, METH_FASTCALL, NULL},
    {"_split_literal_capture_fast", (PyCFunction)(void(*)(void))Pattern_split_literal_capture_fast, METH_FASTCALL, NULL},
    {"_split_literal_captures_fast", (PyCFunction)(void(*)(void))Pattern_split_literal_captures_fast, METH_FASTCALL, NULL},
    {"_substitute_fast", (PyCFunction)(void(*)(void))Pattern_substitute_fast, METH_FASTCALL, NULL},
    {"_substitute_python_fast", (PyCFunction)(void(*)(void))Pattern_substitute_python_fast, METH_FASTCALL, NULL},
    {"_match_fast", (PyCFunction)(void(*)(void))Pattern_match_fast, METH_FASTCALL, NULL},
    {"_search_fast", (PyCFunction)(void(*)(void))Pattern_search_fast, METH_FASTCALL, NULL},
    {"_fullmatch_fast", (PyCFunction)(void(*)(void))Pattern_fullmatch_fast, METH_FASTCALL, NULL},
    {"_finditer_fast", (PyCFunction)(void(*)(void))Pattern_finditer_fast, METH_FASTCALL, NULL},
    {"_finditer_snapshot", (PyCFunction)Pattern_finditer_snapshot, METH_VARARGS, NULL},
    {"_split_fast", (PyCFunction)(void(*)(void))Pattern_split_fast, METH_FASTCALL, NULL},
    {NULL, NULL, 0, NULL},
};

static PyGetSetDef Pattern_getset[] = {
    {"pattern", (getter)Pattern_get_pattern, NULL, PyDoc_STR("The original pattern."), NULL},
    {"pattern_bytes", (getter)Pattern_get_pattern_bytes, NULL, PyDoc_STR("UTF-8 encoded pattern."), NULL},
    {"flags", (getter)Pattern_get_flags, NULL, PyDoc_STR("Compile-time options."), NULL},
    {"jit", (getter)Pattern_get_jit, NULL, PyDoc_STR("Whether the pattern was JIT compiled."), NULL},
    {"groupindex", (getter)Pattern_get_groupindex, NULL, PyDoc_STR("Mapping of named capture groups."), NULL},
    {"_has_duplicate_names", (getter)Pattern_get_has_duplicate_names, NULL, NULL, NULL},
    {"_supports_global_substitute", (getter)Pattern_get_supports_global_substitute, NULL, NULL, NULL},
    {"capture_count", (getter)Pattern_get_capture_count, NULL, PyDoc_STR("Number of capturing groups."), NULL},
    {NULL, NULL, NULL, NULL, NULL},
};

/* Pattern.pattern may be a str/bytes subclass instance whose attributes can
 * refer back to the Pattern, so the GC needs visibility.  No tp_clear: the
 * cycle is broken through the subclass instance's clearable __dict__, and the
 * Pattern's own references stay valid until dealloc. */
static int
Pattern_traverse(PatternObject *self, visitproc visit, void *arg)
{
    Py_VISIT(self->pattern);
    Py_VISIT(self->pattern_bytes);
    Py_VISIT(self->groupindex);
    return 0;
}

PyTypeObject PatternType = {
    PyVarObject_HEAD_INIT(NULL, 0)
    .tp_name = "pcre.Pattern",
    .tp_basicsize = sizeof(PatternObject),
    .tp_dealloc = (destructor)Pattern_dealloc,
    .tp_repr = (reprfunc)Pattern_repr,
    .tp_flags = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_GC,
    .tp_traverse = (traverseproc)Pattern_traverse,
    .tp_free = PyObject_GC_Del,
    .tp_methods = Pattern_methods,
    .tp_getset = Pattern_getset,
    .tp_doc = "Compiled PCRE2 pattern.",
};

/* Start-of-pattern directives may precede the leading inline option groups. */
static Py_ssize_t
skip_pattern_directives(const char *pattern, Py_ssize_t length, uint32_t *options)
{
    static const char *const directives[] = {
        "UTF", "UTF8", "UCP", "NOTEMPTY", "NOTEMPTY_ATSTART",
        "NO_AUTO_POSSESS", "NO_DOTSTAR_ANCHOR", "NO_JIT",
        "CASELESS_RESTRICT", "TURKISH_CASING", "CR", "LF", "CRLF", "ANY",
        "NUL", "ANYCRLF", "BSR_ANYCRLF", "BSR_UNICODE",
    };
    Py_ssize_t offset = 0;
    while (length - offset >= 3 && pattern[offset] == '(' && pattern[offset + 1] == '*') {
        const char *name = pattern + offset + 2;
        const char *close = memchr(name, ')', (size_t)(length - offset - 2));
        if (close == NULL) {
            break;
        }

        size_t name_length = (size_t)(close - name);
        int known = name_length >= sizeof("LIMIT_") - 1 &&
                    memcmp(name, "LIMIT_", sizeof("LIMIT_") - 1) == 0;
        if (name_length == sizeof("NO_START_OPT") - 1 &&
            memcmp(name, "NO_START_OPT", name_length) == 0) {
            /* The JIT workaround can mask its own bit before this scan. */
            *options |= PCRE2_NO_START_OPTIMIZE;
            known = 1;
        }
        for (size_t i = 0; !known && i < sizeof(directives) / sizeof(directives[0]); ++i) {
            known = strlen(directives[i]) == name_length &&
                    memcmp(directives[i], name, name_length) == 0;
        }
        if (!known) {
            break;
        }
        offset = (Py_ssize_t)(close + 1 - pattern);
    }
    return offset;
}

/* PCRE2 extended mode ignores Unicode Pattern_White_Space. */
static Py_ssize_t
extended_space_width(const char *p, const char *end, int utf)
{
    const unsigned char *bytes = (const unsigned char *)p;
    unsigned char c = bytes[0];
    if (c == ' ' || (c >= '\t' && c <= '\r')) {
        return 1;
    }
    if (!utf) {
        uint32_t unicode = 0;
        if (c == 0x85) {
            (void)pcre2_config(PCRE2_CONFIG_UNICODE, &unicode);
        }
        return unicode != 0;
    }
    if (end - p >= 2 && c == 0xc2 && bytes[1] == 0x85) {
        return 2;
    }
    if (end - p >= 3 && c == 0xe2 && bytes[1] == 0x80 &&
        ((bytes[2] | 1) == 0x8f || (bytes[2] | 1) == 0xa9)) {
        return 3;
    }
    return 0;
}

static const char *
skip_ignored_prefix(const char *p, const char *end, uint32_t options, uint32_t newline)
{
    int utf = (options & PCRE2_UTF) != 0;
    while (p < end) {
        if (end - p >= 3 && memcmp(p, "(?#", 3) == 0) {
            const char *close = memchr(p + 3, ')', (size_t)(end - p - 3));
            p = close == NULL ? end : close + 1;
        } else if (end - p >= 4 && memcmp(p, "\\Q\\E", 4) == 0) {
            p += 4;
        } else if (end - p >= 2 && p[0] == '\\' && p[1] == 'E') {
            p += 2;
        } else if ((options & (PCRE2_EXTENDED | PCRE2_EXTENDED_MORE)) != 0) {
            if (*p == '#') {
                p = skip_extended_comment(p + 1, end, newline, utf);
            } else {
                Py_ssize_t width = extended_space_width(p, end, utf);
                if (width == 0) {
                    break;
                }
                p += width;
            }
        } else {
            break;
        }
    }
    return p;
}

static uint32_t
apply_leading_inline_options(const char *pattern, Py_ssize_t length, uint32_t options,
                             uint32_t newline)
{
    if ((options & PCRE2_LITERAL) != 0) {
        return options;
    }

    const uint32_t extended_mask = PCRE2_EXTENDED | PCRE2_EXTENDED_MORE;
    const char *end = pattern + length;
    if ((options & PCRE2_EXTENDED_MORE) != 0) {
        options |= PCRE2_EXTENDED;
    }
    Py_ssize_t offset = skip_pattern_directives(pattern, length, &options);
    while (offset < length) {
        offset = (Py_ssize_t)(skip_ignored_prefix(pattern + offset, end, options, newline) - pattern);
        if (length - offset < 3 || pattern[offset] != '(' || pattern[offset + 1] != '?') {
            break;
        }
        Py_ssize_t cursor = offset + 2;
        uint32_t reset_mask = 0;
        if (pattern[cursor] == '^') {
            reset_mask = PCRE2_CASELESS | PCRE2_MULTILINE | PCRE2_NO_AUTO_CAPTURE |
                         PCRE2_DOTALL | extended_mask;
            ++cursor;
        }

        int clearing = 0;
        uint32_t set_mask = 0;
        uint32_t clear_mask = 0;
        int valid = 1;
        while (cursor < length && pattern[cursor] != ')') {
            char flag = pattern[cursor++];
            if (flag == '-') {
                clearing = 1;
                continue;
            }
            uint32_t bit = 0;
            switch (flag) {
                case 'i': bit = PCRE2_CASELESS; break;
                case 'm': bit = PCRE2_MULTILINE; break;
                case 's': bit = PCRE2_DOTALL; break;
                case 'J': bit = PCRE2_DUPNAMES; break;
                case 'U': bit = PCRE2_UNGREEDY; break;
                case 'n': bit = PCRE2_NO_AUTO_CAPTURE; break;
                case 'x':
                    bit = PCRE2_EXTENDED;
                    if (cursor < length && pattern[cursor] == 'x') {
                        bit |= PCRE2_EXTENDED_MORE;
                        ++cursor;
                    }
                    break;
                /* The extra options have a separate PCRE2 mask. */
                case 'a':
                    if (cursor < length && pattern[cursor] != '\0' &&
                        strchr("DPSTW", pattern[cursor]) != NULL) {
                        ++cursor;
                    }
                    break;
                case 'r':
                    break;
                default:
                    valid = 0;
                    break;
            }
            if (!valid) {
                break;
            }
            if (clearing) {
                clear_mask |= bit;
            } else {
                set_mask |= bit;
            }
        }
        if (!valid || cursor >= length || pattern[cursor] != ')') {
            break;
        }
        if ((set_mask & extended_mask) == PCRE2_EXTENDED ||
            (clear_mask & PCRE2_EXTENDED) != 0) {
            clear_mask |= PCRE2_EXTENDED_MORE;
        }
        options = ((options & ~reset_mask) | set_mask) & ~clear_mask;
        offset = cursor + 1;
    }
    return options;
}

/* pcre2_match() merges these private pattern settings into its match flags.
 * The direct JIT entry point expects its caller to supply them. */
static uint32_t
leading_match_options(const char *p, Py_ssize_t length)
{
    const char *end = p + length;
    uint32_t options = 0;
    while (end - p >= 3 && p[0] == '(' && p[1] == '*') {
        const char *close = memchr(p + 2, ')', (size_t)(end - p - 2));
        if (close == NULL) {
            break;
        }
        size_t size = (size_t)(close - p);
        if (size == sizeof("(*NOTEMPTY") - 1 && memcmp(p, "(*NOTEMPTY", size) == 0) {
            options |= PCRE2_NOTEMPTY;
        } else if (size == sizeof("(*NOTEMPTY_ATSTART") - 1 &&
                   memcmp(p, "(*NOTEMPTY_ATSTART", size) == 0) {
            options |= PCRE2_NOTEMPTY_ATSTART;
        }
        p = close + 1;
    }
    return options;
}

/* Some PCRE2 JIT builds place the FIRSTLINE scan limit one code unit
 * before the subject end in CRLF mode even when no newline is present. */
static int
jit_firstline_crlf_broken(void)
{
    static ATOMIC_VAR(int) result = ATOMIC_VAR_INIT(-1);
    int cached = atomic_load_explicit(&result, memory_order_acquire);
    if (cached != -1) {
        return cached;
    }

    static const char probe[] = "(*CRLF)$";
    int error_code;
    PCRE2_SIZE error_offset;
    pcre2_code *code = pcre2_compile((PCRE2_SPTR)probe, sizeof(probe) - 1,
                                    PCRE2_FIRSTLINE, &error_code, &error_offset, NULL);
    if (code == NULL) {
        return 1;
    }
    pcre2_match_data *match_data = pcre2_match_data_create_from_pattern(code, NULL);
    if (match_data == NULL) {
        pcre2_code_free(code);
        return 1;
    }

    jit_guard_acquire();
    int rc = pcre2_jit_compile(code, PCRE2_JIT_COMPLETE);
    if (rc == 0) {
        rc = pcre2_jit_match(code, (PCRE2_SPTR)"a", 1, 0, 0, match_data, NULL);
    }
    jit_guard_release();
    PCRE2_SIZE *span = pcre2_get_ovector_pointer(match_data);
    int broken = rc < 1 || span[0] != 1 || span[1] != 1;
    pcre2_match_data_free(match_data);
    pcre2_code_free(code);
    atomic_store_explicit(&result, broken, memory_order_release);
    return broken;
}

/* Older pcre2_substitute() treats CRLF as a pair in NUL newline mode.
 * Detect it on the host library before routing Python replacements. */
static int
nul_global_substitute_broken(void)
{
    static ATOMIC_VAR(int) result = ATOMIC_VAR_INIT(-1);
    int cached = atomic_load_explicit(&result, memory_order_acquire);
    if (cached != -1) {
        return cached;
    }

    static const char probe[] = "(*NUL)";
    int error_code;
    PCRE2_SIZE error_offset;
    pcre2_code *code = pcre2_compile((PCRE2_SPTR)probe, sizeof(probe) - 1, 0,
                                    &error_code, &error_offset, NULL);
    if (code == NULL) {
        return 1;
    }
    PCRE2_UCHAR output[16];
    PCRE2_SIZE length = sizeof(output);
    int matches = pcre2_substitute(code, (PCRE2_SPTR)"\r\n", 2, 0,
                                   PCRE2_SUBSTITUTE_GLOBAL, NULL, NULL,
                                   (PCRE2_SPTR)"_", 1, output, &length);
    pcre2_code_free(code);
    int broken = matches != 3;
    atomic_store_explicit(&result, broken, memory_order_release);
    return broken;
}

static PatternObject *
Pattern_create(PyObject *pattern_obj, uint32_t options, int jit, int jit_explicit)
{
    PyObject *pattern_bytes = bytes_from_text(pattern_obj);
    if (pattern_bytes == NULL) {
        return NULL;
    }

    Py_ssize_t pattern_length = PyBytes_GET_SIZE(pattern_bytes);
    int is_bytes = PyBytes_Check(pattern_obj);

    uint32_t compile_options = options;
#if defined(PCRE2_NEVER_BACKSLASH_C)
    if (!is_bytes && (options & PCRE2_LITERAL) == 0) {
        compile_options |= PCRE2_NEVER_BACKSLASH_C;
    }
#endif

    /* Python text is guaranteed to encode as valid UTF-8, but arbitrary
     * bytes are not.  PCRE2_NO_UTF_CHECK makes validity a hard caller
     * precondition; forwarding malformed bytes invokes undefined behavior in
     * the compiler.  An inline directive such as (*UTF) can enable UTF after the
     * outer options have been parsed, so checking only compile_options & UTF
     * is not sufficient.  Validate every bytes pattern that asks us to skip
     * checks, while retaining the requested option in Pattern.flags after a
     * successful compile. */
    uint32_t engine_compile_options = compile_options;
    int validate_bytes_utf = is_bytes &&
        (compile_options & PCRE2_NO_UTF_CHECK) != 0;
    if (validate_bytes_utf) {
        engine_compile_options &= ~PCRE2_NO_UTF_CHECK;
    }

    int jit_unavailable = jit && !jit_host_available();
    jit = jit && !jit_unavailable;

    /* On runtimes whose JIT start-of-match optimization loses matches
     * (PCRE2 10.46/10.47, see jit_start_optimize_broken), compile
     * JIT-bound patterns without start optimizations.  The injected bit is
     * masked back out of the pattern's public flags below — it is a
     * workaround detail, not a caller-requested option. */
    int start_optimize_workaround = 0;
    if (jit && (compile_options & PCRE2_NO_START_OPTIMIZE) == 0 &&
        jit_start_optimize_broken()) {
        engine_compile_options |= PCRE2_NO_START_OPTIMIZE;
        start_optimize_workaround = 1;
    }

    int error_code;
    PCRE2_SIZE error_offset;
    pcre2_code *code = pcre2_compile((PCRE2_SPTR)PyBytes_AS_STRING(pattern_bytes),
                                     (PCRE2_SIZE)pattern_length,
                                     engine_compile_options,
                                     &error_code,
                                     &error_offset,
                                     NULL);
    if (code == NULL) {
        raise_pcre_error("compile", error_code, error_offset);
        Py_DECREF(pattern_bytes);
        return NULL;
    }

    if (jit_unavailable) {
        if (jit_explicit) {
            pcre2_code_free(code);
            Py_DECREF(pattern_bytes);
            raise_pcre_error("jit_compile", PCRE2_ERROR_JIT_BADOPTION, 0);
            return NULL;
        }
        jit_warn_unavailable();
    }

    /*
     * PCRE2 accepts up to 65535 capture groups, but a match data block holds
     * at most 65535 ovector pairs (groups 0..65534), so the last group of a
     * 65535-group pattern could never be reported -- and code that sized
     * lookups from the name table instead of the ovector would read past it.
     * Only reachable with LINK_SIZE 3/4 builds; reject it up front.
     */
    uint32_t compiled_capture_count = 0;
    if (pcre2_pattern_info(code, PCRE2_INFO_CAPTURECOUNT, &compiled_capture_count) == 0 &&
        compiled_capture_count >= UINT16_MAX) {
        pcre2_code_free(code);
        Py_DECREF(pattern_bytes);
#if defined(PCRE2_ERROR_TOO_MANY_CAPTURES)
        int too_many_code = PCRE2_ERROR_TOO_MANY_CAPTURES;
#else
        int too_many_code = 197;
#endif
        raise_pcre_error_message(
            "compile",
            too_many_code,
            0,
            "too many capturing groups (maximum 65534 supported)"
        );
        return NULL;
    }

    PatternObject *pattern = PyObject_GC_New(PatternObject, &PatternType);
    if (pattern == NULL) {
        pcre2_code_free(code);
        Py_DECREF(pattern_bytes);
        return NULL;
    }

    pattern->code = NULL;
    pattern->pattern = NULL;
    pattern->pattern_bytes = NULL;
    pattern->groupindex = NULL;
#if defined(PCRE_EXT_HAVE_ATOMICS)
    atomic_store_explicit(&pattern->jit_enabled, 0, memory_order_relaxed);
    atomic_store_explicit(&pattern->cached_match_data, NULL, memory_order_relaxed);
    atomic_store_explicit(&pattern->cached_match_context, NULL, memory_order_relaxed);
    atomic_store_explicit(&pattern->lastindex_replay_code, NULL, memory_order_relaxed);
    atomic_store_explicit(&pattern->partial_match_code, NULL, memory_order_relaxed);
#else
    pattern->jit_lock = PyThread_allocate_lock();
    if (pattern->jit_lock == NULL) {
        PyErr_NoMemory();
        PyObject_GC_Del(pattern);
        pcre2_code_free(code);
        Py_DECREF(pattern_bytes);
        return NULL;
    }
    pattern->jit_enabled = 0;
    pattern->cached_match_data = NULL;
    pattern->cached_match_context = NULL;
    pattern->lastindex_replay_code = NULL;
    pattern->partial_match_code = NULL;
#endif

    pattern->code = code;
    Py_INCREF(pattern_obj);
    pattern->pattern = pattern_obj;
    pattern->pattern_bytes = pattern_bytes;
    pattern->pattern_is_bytes = is_bytes;
    pattern->original_compile_options = compile_options;
    pattern->jit_start_optimize_disabled = start_optimize_workaround;
    pattern->inline_match_options = (compile_options & PCRE2_LITERAL) ? 0 :
        leading_match_options(PyBytes_AS_STRING(pattern_bytes), pattern_length);
    pattern->newline = PCRE2_NEWLINE_LF;
    (void)pcre2_pattern_info(code, PCRE2_INFO_NEWLINE, &pattern->newline);
    pattern->supports_global_substitute =
        pattern->newline != PCRE2_NEWLINE_NUL || !nul_global_substitute_broken();
    pattern->fallback_match_options =
        jit && (compile_options & PCRE2_FIRSTLINE) &&
        pattern->newline == PCRE2_NEWLINE_CRLF && jit_firstline_crlf_broken()
        ? PCRE2_NO_JIT : 0;
    pattern->compile_options = compile_options;
    pattern_jit_set(pattern, 0);
    pattern->has_first_literal = 0;
    pattern->first_literal = 0;
    pattern->first_literal_caseless = 0;

    uint32_t effective_options = compile_options;
    if (pcre2_pattern_info(code, PCRE2_INFO_ALLOPTIONS, &effective_options) == 0) {
        pattern->compile_options = effective_options;
    }
    if (start_optimize_workaround) {
        pattern->compile_options &= ~(uint32_t)PCRE2_NO_START_OPTIMIZE;
    }
    if (validate_bytes_utf) {
        pattern->compile_options |= PCRE2_NO_UTF_CHECK;
    }
    pattern->compile_options = apply_leading_inline_options(
        PyBytes_AS_STRING(pattern_bytes),
        pattern_length,
        pattern->compile_options,
        pattern->newline
    );
    pattern->first_literal_caseless =
        (pattern->compile_options & PCRE2_CASELESS) != 0;

    uint32_t capture_count = 0;
    if (pcre2_pattern_info(code, PCRE2_INFO_CAPTURECOUNT, &capture_count) != 0) {
        capture_count = 0;
    }
    pattern->capture_count = capture_count;

    uint32_t first_code_type = 0;
    if (!pattern->first_literal_caseless &&
        pcre2_pattern_info(code, PCRE2_INFO_FIRSTCODETYPE, &first_code_type) == 0 &&
        first_code_type == 1u) {
        uint32_t first_code_unit = 0;
        if (pcre2_pattern_info(code, PCRE2_INFO_FIRSTCODEUNIT, &first_code_unit) == 0) {
            pattern->has_first_literal = 1;
            pattern->first_literal = first_code_unit & 0xFFu;
        }
    }

    pattern->groupindex = create_groupindex_dict(code);
    if (pattern->groupindex == NULL) {
        Py_DECREF(pattern);
        return NULL;
    }

    uint32_t named_capture_count = 0;
    (void)pcre2_pattern_info(code, PCRE2_INFO_NAMECOUNT, &named_capture_count);
    pattern->has_duplicate_names =
        (size_t)named_capture_count > (size_t)PyDict_Size(pattern->groupindex);

    if (jit) {
        jit_guard_acquire();
        int jit_rc = pcre2_jit_compile(code, PCRE2_JIT_COMPLETE);
        jit_guard_release();
        if (jit_rc == 0) {
            PCRE2_SIZE jit_size = 0;
            (void)pcre2_pattern_info(code, PCRE2_INFO_JITSIZE, &jit_size);
            pattern_jit_set(pattern, jit_size > 0);
        } else if (!jit_explicit && jit_rc == PCRE2_ERROR_JIT_BADOPTION) {
            pattern_jit_set(pattern, 0);
#ifdef PCRE2_ERROR_JIT_UNSUPPORTED
        } else if (!jit_explicit && jit_rc == PCRE2_ERROR_JIT_UNSUPPORTED) {
            pattern_jit_set(pattern, 0);
#endif
        } else if (!jit_explicit && jit_rc == PCRE2_ERROR_NOMEMORY) {
            /* PCRE2 < 10.43 has no JIT_UNSUPPORTED code and reports every
             * construct the JIT cannot compile (e.g. \C in UTF mode) as
             * NOMEMORY.  For implicit JIT requests fall back to the
             * interpreter exactly as newer runtimes do; an explicit jit=True
             * still surfaces the error. */
            pattern_jit_set(pattern, 0);
        } else {
            Py_DECREF(pattern);
            raise_pcre_error("jit_compile", jit_rc, 0);
            return NULL;
        }
    }

    PyObject_GC_Track(pattern);
    return pattern;
}

static PatternObject *
Pattern_compile_cached(PyObject *pattern_obj, uint32_t flags, int jit, int jit_explicit)
{
    PyObject *flags_obj = NULL;
    PyObject *jit_bool = NULL;
    PyObject *jit_explicit_bool = NULL;
    PyObject *cache_key = NULL;
    int use_cache = PyUnicode_CheckExact(pattern_obj) || PyBytes_CheckExact(pattern_obj);
    if (use_cache) {
        Py_ssize_t cache_units = PyUnicode_CheckExact(pattern_obj)
            ? PyUnicode_GET_LENGTH(pattern_obj)
            : PyBytes_GET_SIZE(pattern_obj);
        if (cache_units > PCRE_PATTERN_CACHE_INPUT_LIMIT) {
            use_cache = 0;
        }
    }
    PatternObject *result = NULL;

    flags_obj = PyLong_FromUnsignedLong(flags);
    if (flags_obj == NULL) {
        return NULL;
    }
    jit_bool = PyBool_FromLong(jit != 0);
    if (jit_bool == NULL) {
        Py_DECREF(flags_obj);
        return NULL;
    }
    jit_explicit_bool = PyBool_FromLong(jit_explicit != 0);
    if (jit_explicit_bool == NULL) {
        Py_DECREF(flags_obj);
        Py_DECREF(jit_bool);
        return NULL;
    }

    cache_key = PyTuple_Pack(4, pattern_obj, flags_obj, jit_bool, jit_explicit_bool);
    Py_DECREF(flags_obj);
    Py_DECREF(jit_bool);
    Py_DECREF(jit_explicit_bool);
    if (cache_key == NULL) {
        return NULL;
    }

    if (use_cache) {
        PatternObject *cached = NULL;
        if (pattern_cache_lookup(cache_key, &cached) == 0) {
            if (cached != NULL) {
                Py_DECREF(cache_key);
                return cached;
            }
        } else {
            PyErr_Clear();
            use_cache = 0;
        }
    }

    result = Pattern_create(pattern_obj, flags, jit, jit_explicit);
    if (result == NULL) {
        Py_DECREF(cache_key);
        return NULL;
    }

    if (use_cache) {
        if (pattern_cache_store(cache_key, result) < 0) {
            PyErr_Clear();
        }
    }

    Py_DECREF(cache_key);
    return result;
}

static PyObject *
module_compile(PyObject *Py_UNUSED(module), PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"pattern", "flags", "jit", "_jit_required", NULL};
    PyObject *pattern = NULL;
    PyObject *flags_obj = NULL;
    PyObject *jit_obj = Py_None;
    int jit_required = 1;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "O|O$Op", kwlist,
                                     &pattern, &flags_obj, &jit_obj, &jit_required)) {
        return NULL;
    }

    uint32_t flags = 0;
    if (coerce_uint32_argument(flags_obj, "flags", &flags) < 0) {
        return NULL;
    }

    int jit = 0;
    int jit_explicit = 0;
    int current_default = default_jit_get();
    if (coerce_jit_argument(jit_obj, current_default, &jit, &jit_explicit) < 0) {
        return NULL;
    }

    PatternObject *compiled = Pattern_compile_cached(pattern, flags, jit, jit_explicit && jit_required);
    return (PyObject *)compiled;
}

static PyObject *
module_match(PyObject *Py_UNUSED(module), PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"pattern", "string", "flags", "jit", NULL};
    PyObject *pattern_obj = NULL;
    PyObject *subject = NULL;
    PyObject *flags_obj = NULL;
    PyObject *jit_obj = Py_None;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "OO|O$O", kwlist, &pattern_obj, &subject, &flags_obj, &jit_obj)) {
        return NULL;
    }
    uint32_t flags = 0;
    if (coerce_uint32_argument(flags_obj, "flags", &flags) < 0) {
        return NULL;
    }

    int jit = 0;
    int jit_explicit = 0;
    int current_default = default_jit_get();
    if (coerce_jit_argument(jit_obj, current_default, &jit, &jit_explicit) < 0) {
        return NULL;
    }

    PatternObject *pattern = Pattern_compile_cached(pattern_obj, flags, jit, jit_explicit);
    if (pattern == NULL) {
        return NULL;
    }

    PyObject *result = Pattern_execute(pattern, subject, 0, -1, 0, EXEC_MODE_MATCH, NULL);
    Py_DECREF(pattern);
    return result;
}

static PyObject *
module_search(PyObject *Py_UNUSED(module), PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"pattern", "string", "flags", "jit", NULL};
    PyObject *pattern_obj = NULL;
    PyObject *subject = NULL;
    PyObject *flags_obj = NULL;
    PyObject *jit_obj = Py_None;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "OO|O$O", kwlist, &pattern_obj, &subject, &flags_obj, &jit_obj)) {
        return NULL;
    }
    uint32_t flags = 0;
    if (coerce_uint32_argument(flags_obj, "flags", &flags) < 0) {
        return NULL;
    }

    int jit = 0;
    int jit_explicit = 0;
    int current_default = default_jit_get();
    if (coerce_jit_argument(jit_obj, current_default, &jit, &jit_explicit) < 0) {
        return NULL;
    }

    PatternObject *pattern = Pattern_compile_cached(pattern_obj, flags, jit, jit_explicit);
    if (pattern == NULL) {
        return NULL;
    }

    PyObject *result = Pattern_execute(pattern, subject, 0, -1, 0, EXEC_MODE_SEARCH, NULL);
    Py_DECREF(pattern);
    return result;
}

static PyObject *
module_fullmatch(PyObject *Py_UNUSED(module), PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"pattern", "string", "flags", "jit", NULL};
    PyObject *pattern_obj = NULL;
    PyObject *subject = NULL;
    PyObject *flags_obj = NULL;
    PyObject *jit_obj = Py_None;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "OO|O$O", kwlist, &pattern_obj, &subject, &flags_obj, &jit_obj)) {
        return NULL;
    }
    uint32_t flags = 0;
    if (coerce_uint32_argument(flags_obj, "flags", &flags) < 0) {
        return NULL;
    }

    int jit = 0;
    int jit_explicit = 0;
    int current_default = default_jit_get();
    if (coerce_jit_argument(jit_obj, current_default, &jit, &jit_explicit) < 0) {
        return NULL;
    }

    PatternObject *pattern = Pattern_compile_cached(pattern_obj, flags, jit, jit_explicit);
    if (pattern == NULL) {
        return NULL;
    }

    PyObject *result = Pattern_execute(pattern, subject, 0, -1, 0, EXEC_MODE_FULLMATCH, NULL);
    Py_DECREF(pattern);
    return result;
}

static PyObject *
module_findall(PyObject *Py_UNUSED(module), PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"pattern", "string", "flags", "jit", NULL};
    PyObject *pattern_obj = NULL;
    PyObject *subject = NULL;
    PyObject *flags_obj = NULL;
    PyObject *jit_obj = Py_None;

    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "OO|O$O", kwlist,
                                     &pattern_obj, &subject, &flags_obj, &jit_obj)) {
        return NULL;
    }
    uint32_t flags = 0;
    if (coerce_uint32_argument(flags_obj, "flags", &flags) < 0) {
        return NULL;
    }

    int jit = 0;
    int jit_explicit = 0;
    int current_default = default_jit_get();
    if (coerce_jit_argument(jit_obj, current_default, &jit, &jit_explicit) < 0) {
        return NULL;
    }

    PatternObject *pattern = Pattern_compile_cached(pattern_obj, flags, jit, jit_explicit);
    if (pattern == NULL) {
        return NULL;
    }

    PyObject *result = Pattern_findall(pattern, subject, 0, -1, 0);
    Py_DECREF(pattern);
    return result;
}

static PyObject *
module_configure(PyObject *Py_UNUSED(module), PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"jit", NULL};
    PyObject *jit_obj = Py_None;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "|O", kwlist, &jit_obj)) {
        return NULL;
    }

    if (jit_obj != Py_None) {
        int jit = 0;
        int current_default = default_jit_get();
        if (coerce_jit_argument(jit_obj, current_default, &jit, NULL) < 0) {
            return NULL;
        }
        default_jit_set(jit);
    }

    if (default_jit_get()) {
        Py_RETURN_TRUE;
    }
    Py_RETURN_FALSE;
}

static int
parse_match_limit_argument(PyObject *value, const char *name, uint32_t *out)
{
    if (value == Py_None) {
        return 0;
    }
    if (PyBool_Check(value) || !PyLong_Check(value)) {
        PyErr_Format(PyExc_TypeError, "%s must be an int or None", name);
        return -1;
    }
    int overflow = 0;
    long long parsed = PyLong_AsLongLongAndOverflow(value, &overflow);
    if (parsed == -1 && PyErr_Occurred()) {
        return -1;
    }
    if (overflow != 0 || parsed < 0 || (unsigned long long)parsed > UINT32_MAX) {
        PyErr_Format(PyExc_ValueError, "%s must be between 0 and %u", name, (unsigned)UINT32_MAX);
        return -1;
    }
    *out = (uint32_t)parsed;
    return 1;
}

static PyObject *
match_limits_snapshot(void)
{
    uint32_t match_limit = MATCH_LIMIT_LOAD(match_limit_setting);
    uint32_t depth_limit = MATCH_LIMIT_LOAD(depth_limit_setting);
    uint32_t heap_limit = MATCH_LIMIT_LOAD(heap_limit_setting);
    return Py_BuildValue(
        "{s:k,s:k,s:k}",
        "match_limit", (unsigned long)(match_limit ? match_limit : match_limit_build_default),
        "depth_limit", (unsigned long)(depth_limit ? depth_limit : depth_limit_build_default),
        "heap_limit", (unsigned long)(heap_limit ? heap_limit : heap_limit_build_default)
    );
}

static PyObject *
module_configure_match_limits(PyObject *Py_UNUSED(module), PyObject *args, PyObject *kwargs)
{
    static char *kwlist[] = {"match_limit", "depth_limit", "heap_limit", NULL};
    PyObject *match_obj = Py_None;
    PyObject *depth_obj = Py_None;
    PyObject *heap_obj = Py_None;
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "|$OOO", kwlist,
                                     &match_obj, &depth_obj, &heap_obj)) {
        return NULL;
    }

    uint32_t match_limit = 0, depth_limit = 0, heap_limit = 0;
    int set_match = parse_match_limit_argument(match_obj, "match_limit", &match_limit);
    if (set_match < 0) {
        return NULL;
    }
    int set_depth = parse_match_limit_argument(depth_obj, "depth_limit", &depth_limit);
    if (set_depth < 0) {
        return NULL;
    }
    int set_heap = parse_match_limit_argument(heap_obj, "heap_limit", &heap_limit);
    if (set_heap < 0) {
        return NULL;
    }

    if (set_match) {
        MATCH_LIMIT_STORE(match_limit_setting, match_limit);
    }
    if (set_depth) {
        MATCH_LIMIT_STORE(depth_limit_setting, depth_limit);
    }
    if (set_heap) {
        MATCH_LIMIT_STORE(heap_limit_setting, heap_limit);
    }
    return match_limits_snapshot();
}

static PyObject *
module_attach_match(PyObject *Py_UNUSED(module), PyObject *args)
{
    /*
     * The public Python wrapper keeps using the same C MatchObject and only
     * stamps in the high-level owner here. That avoids a second Python object
     * allocation on every successful search/match call.
     */
    PyObject *match_obj = NULL;
    PyObject *pattern_obj = NULL;
    if (!PyArg_ParseTuple(args, "OO", &match_obj, &pattern_obj)) {
        return NULL;
    }

    if (!PyObject_TypeCheck(match_obj, &MatchType)) {
        PyErr_SetString(PyExc_TypeError, "expected pcre.Match instance");
        return NULL;
    }

    if (match_set_public_pattern((MatchObject *)match_obj, pattern_obj) < 0) {
        return NULL;
    }

    Py_INCREF(match_obj);
    return match_obj;
}

static PyObject *module_memory_allocator(PyObject *Py_UNUSED(module), PyObject *Py_UNUSED(args));
static PyObject *module_get_pcre2_version(PyObject *Py_UNUSED(module), PyObject *Py_UNUSED(args));
static PyObject *module_jit_anchor_fixup_needed(PyObject *Py_UNUSED(module), PyObject *Py_UNUSED(args));
static PyObject *module_jit_start_optimize_broken(PyObject *Py_UNUSED(module), PyObject *Py_UNUSED(args));
static void initialize_pcre2_version(void);


static PyObject *
module_has_buffer_protocol(PyObject *Py_UNUSED(module), PyObject *subject)
{
    return PyBool_FromLong(PyObject_CheckBuffer(subject));
}

static PyObject *
module_buffer_size(PyObject *Py_UNUSED(module), PyObject *subject)
{
    Py_buffer buffer;
    if (acquire_contiguous_buffer(subject, &buffer) < 0) {
        return NULL;
    }
    Py_ssize_t length = buffer.len;
    PyBuffer_Release(&buffer);
    return PyLong_FromSsize_t(length);
}

static PyObject *
module_snapshot_buffer(PyObject *Py_UNUSED(module), PyObject *subject)
{
    const char *data;
    Py_ssize_t length;
    return buffer_bytes_from_object(subject, &data, &length);
}

static PyObject *
module_snapshot_template(PyObject *Py_UNUSED(module), PyObject *template)
{
    return template_bytes_from_object(template);
}

static PyObject *
module_validate_literal_subject(PyObject *Py_UNUSED(module), PyObject *subject)
{
    if (validate_literal_subject(subject) < 0) {
        return NULL;
    }
    Py_RETURN_NONE;
}

static PyMethodDef module_methods[] = {
    {"_has_buffer_protocol", module_has_buffer_protocol, METH_O, NULL},
    {"_buffer_size", module_buffer_size, METH_O, NULL},
    {"_snapshot_buffer", module_snapshot_buffer, METH_O, NULL},
    {"_snapshot_template", module_snapshot_template, METH_O, NULL},
    {"_validate_literal_subject", module_validate_literal_subject, METH_O, NULL},
    {"compile", (PyCFunction)module_compile, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Compile a pattern into a PCRE2 Pattern object." )},
    {"match", (PyCFunction)module_match, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Match a pattern against the beginning of a string." )},
    {"search", (PyCFunction)module_search, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Search a string for a pattern." )},
    {"fullmatch", (PyCFunction)module_fullmatch, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Match a pattern against the entire string." )},
    {"findall", (PyCFunction)module_findall, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Return a list of all non-overlapping matches." )},
    {"configure", (PyCFunction)module_configure, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Get or set module-wide defaults (currently only 'jit')." )},
    {"configure_match_limits", (PyCFunction)module_configure_match_limits, METH_VARARGS | METH_KEYWORDS, PyDoc_STR("Get or set process-wide PCRE2 match/depth/heap limits (0 restores the build default)." )},
    {"_attach_match", (PyCFunction)module_attach_match, METH_VARARGS, PyDoc_STR("Attach a public pattern owner to a low-level match object." )},
    {"get_match_data_cache_size", (PyCFunction)module_get_match_data_cache_size, METH_NOARGS, PyDoc_STR("Return the capacity of the reusable match-data cache." )},
    {"set_match_data_cache_size", (PyCFunction)module_set_match_data_cache_size, METH_VARARGS, PyDoc_STR("Set the capacity of the reusable match-data cache." )},
    {"clear_match_data_cache", (PyCFunction)module_clear_match_data_cache, METH_NOARGS, PyDoc_STR("Release all cached PCRE2 match-data buffers." )},
    {"get_match_data_cache_count", (PyCFunction)module_get_match_data_cache_count, METH_NOARGS, PyDoc_STR("Return the number of cached match-data buffers currently stored." )},
    {"get_cache_strategy", (PyCFunction)module_get_cache_strategy, METH_NOARGS, PyDoc_STR("Return the active caching strategy ('thread-local' or 'global')." )},
    {"set_cache_strategy", (PyCFunction)module_set_cache_strategy, METH_VARARGS, PyDoc_STR("Check that the requested cache strategy matches the import-time setting." )},
    {"clear_pattern_cache", (PyCFunction)module_clear_pattern_cache, METH_NOARGS, PyDoc_STR("Release cached compiled pattern objects." )},
    {"get_jit_stack_cache_size", (PyCFunction)module_get_jit_stack_cache_size, METH_NOARGS, PyDoc_STR("Return the capacity of the reusable JIT stack cache." )},
    {"set_jit_stack_cache_size", (PyCFunction)module_set_jit_stack_cache_size, METH_VARARGS, PyDoc_STR("Set the capacity of the reusable JIT stack cache." )},
    {"clear_jit_stack_cache", (PyCFunction)module_clear_jit_stack_cache, METH_NOARGS, PyDoc_STR("Release all cached PCRE2 JIT stacks." )},
    {"get_jit_stack_cache_count", (PyCFunction)module_get_jit_stack_cache_count, METH_NOARGS, PyDoc_STR("Return the number of cached JIT stacks currently stored." )},
    {"get_jit_stack_limits", (PyCFunction)module_get_jit_stack_limits, METH_NOARGS, PyDoc_STR("Return the configured (start, max) JIT stack sizes." )},
    {"set_jit_stack_limits", (PyCFunction)module_set_jit_stack_limits, METH_VARARGS, PyDoc_STR("Set the (start, max) sizes for newly created JIT stacks." )},
    {"get_library_version", (PyCFunction)module_get_pcre2_version, METH_NOARGS, PyDoc_STR("Return the PCRE2 library version string." )},
    {"_jit_anchor_fixup_needed", (PyCFunction)module_jit_anchor_fixup_needed, METH_NOARGS, PyDoc_STR("Return 1 if the JIT anchoring workaround is active for this PCRE2 build." )},
    {"_jit_start_optimize_broken", (PyCFunction)module_jit_start_optimize_broken, METH_NOARGS, PyDoc_STR("Return 1 if JIT patterns are compiled with start optimizations disabled to work around a broken PCRE2 JIT." )},
    {"get_allocator", (PyCFunction)module_memory_allocator, METH_NOARGS, PyDoc_STR("Return the name of the active heap allocator (tcmalloc/jemalloc/malloc)." )},
    {"_cpu_ascii_vector_mode", (PyCFunction)module_cpu_ascii_vector_mode, METH_NOARGS, PyDoc_STR("Return the active ASCII vector width (0=scalar,1=SSE2,2=AVX2,3=AVX512)." )},
    {"_debug_thread_cache_count", (PyCFunction)module_debug_thread_cache_count, METH_NOARGS, PyDoc_STR("Return the number of live thread cache states (requires PYPCRE_DEBUG=1)." )},
    {"translate_unicode_escapes", (PyCFunction)module_translate_unicode_escapes, METH_VARARGS, PyDoc_STR("Translate literal \\uXXXX/\\UXXXXXXXX escapes to escapes recognized by the selected PCRE2 options." )},
    {"escape", (PyCFunction)(void(*)(void))module_escape, METH_FASTCALL | METH_KEYWORDS, PyDoc_STR("escape($module, pattern)\n--\n\nEscape special characters using re.escape semantics.")},
    {NULL, NULL, 0, NULL},
};

static int module_exec(PyObject *module);

static PyModuleDef_Slot module_slots[] = {
    {Py_mod_exec, module_exec},
#if PY_VERSION_HEX >= 0x030C0000
    {Py_mod_multiple_interpreters, Py_MOD_MULTIPLE_INTERPRETERS_NOT_SUPPORTED},
#endif
#if PY_VERSION_HEX >= 0x030D0000
    {Py_mod_gil, Py_MOD_GIL_NOT_USED},
#endif
    {0, NULL},
};

static struct PyModuleDef moduledef = {
    PyModuleDef_HEAD_INIT,
    .m_name = "pcre_ext_c",
    .m_doc = "Low-level bindings to the PCRE2 regular expression engine.",
    .m_size = 0,
    .m_methods = module_methods,
    .m_slots = module_slots,
#if defined(Py_MOD_GIL_SAFE_FLAG)
    .m_flags = Py_MOD_GIL_SAFE_FLAG,
#endif
};

static void
detect_offset_limit_support(void)
{
#if defined(PCRE2_USE_OFFSET_LIMIT)
    int current = atomic_load_explicit(&offset_limit_support, memory_order_acquire);
    if (current != -1) {
        return;
    }

    int support = 0;
    int error_code = 0;
    PCRE2_SIZE error_offset = 0;
    pcre2_code *code = pcre2_compile((PCRE2_SPTR)".", 1, 0, &error_code, &error_offset, NULL);
    if (code == NULL) {
        atomic_store_explicit(&offset_limit_support, 0, memory_order_release);
        return;
    }

    pcre2_match_data *match_data = pcre2_match_data_create(2, NULL);
    if (match_data == NULL) {
        pcre2_code_free(code);
        atomic_store_explicit(&offset_limit_support, 0, memory_order_release);
        return;
    }

    pcre2_match_context *match_context = pcre2_match_context_create(NULL);
    if (match_context == NULL) {
        pcre2_match_data_free(match_data);
        pcre2_code_free(code);
        atomic_store_explicit(&offset_limit_support, 0, memory_order_release);
        return;
    }

    int rc = pcre2_set_offset_limit(match_context, 0);
    if (rc >= 0) {
        rc = pcre2_match(code,
                         (PCRE2_SPTR)"a",
                         1,
                         0,
                         PCRE2_USE_OFFSET_LIMIT,
                         match_data,
                         match_context);
        if (rc != PCRE2_ERROR_BADOPTION) {
            support = 1;
        }
    }

    pcre2_match_context_free(match_context);
    pcre2_match_data_free(match_data);
    pcre2_code_free(code);

    atomic_store_explicit(&offset_limit_support, support, memory_order_release);
#endif
}

static int
jit_anchor_fixup_needed(void)
{
    if (!jit_host_available()) {
        return 0;
    }
    int current = atomic_load_explicit(&jit_anchor_fixup_needed_state, memory_order_acquire);
    if (current != -1) {
        return current;
    }

    int needed = 0;
    int error_code = 0;
    PCRE2_SIZE error_offset = 0;

    /*
     * Probe 1: PCRE2_ANCHORED at match time must force a start-at-offset match.
     * A compliant JIT run on "X2025-10-08" with pattern \\d+ should return
     * PCRE2_ERROR_NOMATCH because the subject does not start with a digit.
     */
    pcre2_code *code = pcre2_compile((PCRE2_SPTR)"\\d+", 3, 0, &error_code, &error_offset, NULL);
    if (code != NULL) {
        jit_guard_acquire();
        int jit_rc = pcre2_jit_compile(code, PCRE2_JIT_COMPLETE);
        jit_guard_release();
        if (jit_rc >= 0) {
            pcre2_match_data *match_data = pcre2_match_data_create(2, NULL);
            if (match_data != NULL) {
                jit_guard_acquire();
                int rc = pcre2_jit_match(code,
                                         (PCRE2_SPTR)"X2025-10-08",
                                         11,
                                         0,
                                         PCRE2_ANCHORED,
                                         match_data,
                                         NULL);
                jit_guard_release();
                if (rc >= 0) {
                    PCRE2_SIZE *ovector = pcre2_get_ovector_pointer(match_data);
                    if (ovector != NULL && ovector[0] != 0) {
                        needed = 1;
                    }
                }
                pcre2_match_data_free(match_data);
            }
        }
        pcre2_code_free(code);
    }

    if (!needed) {
        /*
         * Probe 2: PCRE2_ENDANCHORED at match time must force the match to end
         * at the end of the subject. Pattern "a|ab" on "ab" must match "ab",
         * not just "a". A non-compliant JIT may return the shorter match.
         */
        code = pcre2_compile((PCRE2_SPTR)"a|ab", 4, 0, &error_code, &error_offset, NULL);
        if (code != NULL) {
            jit_guard_acquire();
            int jit_rc = pcre2_jit_compile(code, PCRE2_JIT_COMPLETE);
            jit_guard_release();
            if (jit_rc >= 0) {
                pcre2_match_data *match_data = pcre2_match_data_create(2, NULL);
                if (match_data != NULL) {
                    jit_guard_acquire();
                    int rc = pcre2_jit_match(code,
                                             (PCRE2_SPTR)"ab",
                                             2,
                                             0,
                                             PCRE2_ANCHORED | PCRE2_ENDANCHORED,
                                             match_data,
                                             NULL);
                    jit_guard_release();
                    if (rc >= 0) {
                        PCRE2_SIZE *ovector = pcre2_get_ovector_pointer(match_data);
                        if (ovector == NULL || ovector[0] != 0 || ovector[1] != 2) {
                            needed = 1;
                        }
                    }
                    pcre2_match_data_free(match_data);
                }
            }
            pcre2_code_free(code);
        }
    }

    atomic_store_explicit(&jit_anchor_fixup_needed_state, needed, memory_order_release);
    return needed;
}

int
jit_start_optimize_broken(void)
{
    if (!jit_host_available()) {
        return 0;
    }
    int current = atomic_load_explicit(&jit_start_optimize_broken_state, memory_order_acquire);
    if (current != -1) {
        return current;
    }

    /*
     * PCRE2 10.46/10.47 JIT fast-forward (start-of-match optimization) can
     * skip valid start positions when the pattern begins with an optional
     * atom followed by a literal and a bounded class: for 0?a[b ]{0,2} on
     * " ab ", pcre2_jit_match returns NOMATCH while pcre2_match returns
     * (1, 4).  Compiling with PCRE2_NO_START_OPTIMIZE restores correctness.
     * Probe the loaded runtime once so both compilers can apply the fix.
     */
    int broken = 0;
    int error_code = 0;
    PCRE2_SIZE error_offset = 0;
    static const char probe_pattern[] = "0?a[b ]{0,2}";
    static const char probe_subject[] = " ab ";

    pcre2_code *code = pcre2_compile((PCRE2_SPTR)probe_pattern,
                                     sizeof(probe_pattern) - 1,
                                     0,
                                     &error_code,
                                     &error_offset,
                                     NULL);
    if (code != NULL) {
        jit_guard_acquire();
        int jit_rc = pcre2_jit_compile(code, PCRE2_JIT_COMPLETE);
        jit_guard_release();
        if (jit_rc >= 0) {
            pcre2_match_data *match_data = pcre2_match_data_create(2, NULL);
            if (match_data != NULL) {
                jit_guard_acquire();
                int rc_jit = pcre2_jit_match(code,
                                             (PCRE2_SPTR)probe_subject,
                                             sizeof(probe_subject) - 1,
                                             0,
                                             0,
                                             match_data,
                                             NULL);
                jit_guard_release();
                PCRE2_SIZE jit_start = 0;
                PCRE2_SIZE jit_end = 0;
                if (rc_jit >= 0) {
                    PCRE2_SIZE *ovector = pcre2_get_ovector_pointer(match_data);
                    if (ovector != NULL) {
                        jit_start = ovector[0];
                        jit_end = ovector[1];
                    }
                }
                /* PCRE2_NO_JIT forces the interpreter even on JIT-compiled
                 * code, giving the reference result from the same pattern. */
                int rc_int = pcre2_match(code,
                                         (PCRE2_SPTR)probe_subject,
                                         sizeof(probe_subject) - 1,
                                         0,
                                         PCRE2_NO_JIT,
                                         match_data,
                                         NULL);
                if (rc_int >= 0) {
                    PCRE2_SIZE *ovector = pcre2_get_ovector_pointer(match_data);
                    if (rc_jit < 0 ||
                        (ovector != NULL &&
                         (jit_start != ovector[0] || jit_end != ovector[1]))) {
                        broken = 1;
                    }
                }
                pcre2_match_data_free(match_data);
            }
        }
        pcre2_code_free(code);
    }

    atomic_store_explicit(&jit_start_optimize_broken_state, broken, memory_order_release);
    return broken;
}

/* Set after the first fully successful module_exec.  The teardown helpers
 * destroy process-global state (locks, TSS keys, exception types, caches)
 * that live threads from a previous successful import may be using, so a
 * failed re-exec (importlib.reload) must never run them. */
static ATOMIC_VAR(int) module_fully_initialized = ATOMIC_VAR_INIT(0);

static int
module_exec(PyObject *module)
{
    PyInterpreterState *current_interpreter = PyInterpreterState_Get();
    /* CPython before 3.12 has no module slot for rejecting subinterpreters.
     * Check the main interpreter before claiming process-wide state. */
    if (current_interpreter != PyInterpreterState_Main()) {
        PyErr_SetString(PyExc_ImportError, "pcre_ext_c requires the main interpreter");
        return -1;
    }
    PyInterpreterState *expected_interpreter = NULL;
    if (!atomic_compare_exchange_strong_explicit(
            &primary_interpreter,
            &expected_interpreter,
            current_interpreter,
            memory_order_acq_rel,
            memory_order_acquire) &&
        expected_interpreter != current_interpreter) {
        PyErr_SetString(
            PyExc_ImportError,
            "pcre_ext_c does not support loading in multiple interpreters"
        );
        return -1;
    }

    const char *force_lock_env = NULL;
    const char *context_cache_env = NULL;
    const char *pattern_cache_env = NULL;
    int pattern_cache_global = 0;
    int force_jit_lock = 0;
    int first_init = !atomic_load_explicit(&module_fully_initialized, memory_order_acquire);

    if (first_init) {
        /* The jit serial lock must not materialize (or change) after threads
         * have observed its absence: jit_guard_release would release a lock
         * that jit_guard_acquire never took. Latch the decision at first
         * init; a re-exec keeps the existing configuration. */
        force_lock_env = Py_GETENV("PYPCRE_FORCE_JIT_LOCK");
        if (force_lock_env == NULL) {
            force_lock_env = Py_GETENV("PCRE2_FORCE_JIT_LOCK");
        }
        force_jit_lock = env_flag_is_true(force_lock_env);
        if (jit_support_initialize(force_jit_lock) < 0) {
            goto error_jit_support;
        }
    }

    if (first_init) {
        /* Flipping the context-cache toggle on a re-exec would change the
         * ownership rules for contexts that other threads hold in flight. */
        context_cache_env = Py_GETENV("PYPCRE_DISABLE_CONTEXT_CACHE");
        if (context_cache_env == NULL) {
            context_cache_env = Py_GETENV("PCRE2_DISABLE_CONTEXT_CACHE");
        }
        cache_set_context_cache_enabled(env_flag_is_true(context_cache_env) ? 0 : 1);
    }

    pattern_cache_env = Py_GETENV("PYPCRE_CACHE_PATTERN_GLOBAL");
    if (pattern_cache_env == NULL) {
        pattern_cache_env = Py_GETENV("PCRE2_CACHE_PATTERN_GLOBAL");
    }
    pattern_cache_global = env_flag_is_true(pattern_cache_env);
    if (first_init) {
        /* A re-exec with a changed env var must not flip the pattern-cache
         * mode: threads may hold references into the published global map,
         * and cache.c's strategy (latched above) would disagree with it. */
        if (pattern_cache_initialize(pattern_cache_global) < 0) {
            goto error_pattern_cache;
        }
    }

    if (text_pos_checkpoint_key == NULL) {
        /* Process-lifetime key; the extension is main-interpreter only. */
        text_pos_checkpoint_key = PyUnicode_InternFromString("_pcre2_text_pos_checkpoint");
        if (text_pos_checkpoint_key == NULL) {
            goto error_pattern_cache;
        }
    }

    if (PyType_Ready(&PatternType) < 0) {
        goto error_pattern_cache;
    }
    if (PyType_Ready(&MatchType) < 0) {
        goto error_pattern_cache;
    }
    if (PyType_Ready(&FindIterType) < 0) {
        goto error_pattern_cache;
    }

    if (pcre_memory_initialize() < 0) {
        goto error_memory;
    }

    if (pcre_error_init(module) < 0) {
        goto error_errors;
    }

    if (cache_initialize(pattern_cache_global) < 0) {
        goto error_cache;
    }

    detect_offset_limit_support();
    (void)jit_anchor_fixup_needed();
    (void)jit_start_optimize_broken();

    Py_INCREF(&PatternType);
    if (PyModule_AddObject(module, "Pattern", (PyObject *)&PatternType) < 0) {
        Py_DECREF(&PatternType);
        goto error_cache;
    }

    Py_INCREF(&MatchType);
    if (PyModule_AddObject(module, "Match", (PyObject *)&MatchType) < 0) {
        Py_DECREF(&MatchType);
        goto error_cache;
    }

    if (pcre_flag_add_constants(module) < 0) {
        goto error_cache;
    }

    initialize_pcre2_version();
    match_limits_initialize_defaults();

    if (PyModule_AddStringConstant(module, "PCRE2_VERSION", pcre2_library_version) < 0) {
        goto error_cache;
    }

    if (PyModule_AddStringConstant(module, "__version__", PYPCRE_VERSION) < 0) {
        goto error_cache;
    }

    if (PyModule_AddIntConstant(module, "PCRE2_CODE_UNIT_WIDTH", PCRE2_CODE_UNIT_WIDTH) < 0) {
        goto error_cache;
    }

    {
        PyObject *capsule = pypcre_abi_capsule();
        if (capsule == NULL) {
            goto error_cache;
        }
        if (PyModule_AddObject(module, "_abi", capsule) < 0) {
            Py_DECREF(capsule);
            goto error_cache;
        }
    }

    atomic_store_explicit(&module_fully_initialized, 1, memory_order_release);
    return 0;

    /* Teardowns free process-global locks, TSS keys, and exception types.
     * They are only safe while nothing else can be using that state, i.e.
     * when the very first initialization fails.  A failed re-exec leaks the
     * partially-updated state instead of corrupting live users. */
error_cache:
    if (first_init) {
        cache_teardown();
    }
error_errors:
    if (first_init) {
        pcre_error_teardown();
    }
error_memory:
    if (first_init) {
        pcre_memory_teardown();
    }
error_pattern_cache:
    if (first_init) {
        pattern_cache_teardown();
    }
error_jit_support:
    if (first_init) {
        jit_support_teardown();
    }
    return -1;
}

PyMODINIT_FUNC
PyInit_pcre_ext_c(void)
{
    return PyModuleDef_Init(&moduledef);
}


static PyObject *
module_memory_allocator(PyObject *Py_UNUSED(module), PyObject *Py_UNUSED(args))
{
    const char *name = pcre_memory_allocator_name();
    return PyUnicode_FromString(name);
}

static PyObject *
module_get_pcre2_version(PyObject *Py_UNUSED(module), PyObject *Py_UNUSED(args))
{
    initialize_pcre2_version();
    return PyUnicode_FromString(pcre2_library_version);
}

static PyObject *
module_jit_anchor_fixup_needed(PyObject *Py_UNUSED(module), PyObject *Py_UNUSED(args))
{
    return PyLong_FromLong(jit_anchor_fixup_needed());
}

static PyObject *
module_jit_start_optimize_broken(PyObject *Py_UNUSED(module), PyObject *Py_UNUSED(args))
{
    return PyLong_FromLong(jit_start_optimize_broken());
}

static void
initialize_pcre2_version(void)
{
    if (atomic_load_explicit(&pcre2_version_initialized, memory_order_acquire)) {
        return;
    }

    while (atomic_flag_test_and_set_explicit(
               &pcre2_version_lock,
               memory_order_acquire)) {
        /* Initialization only performs a few PCRE2 queries and string copies. */
    }
    if (atomic_load_explicit(&pcre2_version_initialized, memory_order_acquire)) {
        atomic_flag_clear_explicit(&pcre2_version_lock, memory_order_release);
        return;
    }

    char buffer[sizeof(pcre2_library_version)] = {0};
    if (pcre2_config(PCRE2_CONFIG_VERSION, buffer) > 0 && buffer[0] != '\0') {
        strncpy(pcre2_library_version, buffer, sizeof(pcre2_library_version) - 1);
        pcre2_library_version[sizeof(pcre2_library_version) - 1] = '\0';
    } else {
        const char *pre_release = resolve_pcre2_prerelease();
        if (pre_release[0] != '\0') {
            (void)snprintf(
                pcre2_library_version,
                sizeof(pcre2_library_version),
                "%d.%d-%s",
                PCRE2_MAJOR,
                PCRE2_MINOR,
                pre_release
            );
        } else {
            (void)snprintf(
                pcre2_library_version,
                sizeof(pcre2_library_version),
                "%d.%d",
                PCRE2_MAJOR,
                PCRE2_MINOR
            );
        }
    }
    atomic_store_explicit(&pcre2_version_initialized, 1, memory_order_release);
    atomic_flag_clear_explicit(&pcre2_version_lock, memory_order_release);
}
