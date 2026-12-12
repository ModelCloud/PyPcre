// SPDX-FileCopyrightText: 2025 ModelCloud.ai
// SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
// SPDX-License-Identifier: Apache-2.0
// Contact: qubitium@modelcloud.ai, x.com/qubitium

#ifndef PCRE_EXT_PCRE2_MODULE_H
#define PCRE_EXT_PCRE2_MODULE_H

#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <structmember.h>
#include "pythread.h"
#include <stddef.h>
#include <stdint.h>

#if !defined(PCRE2_CODE_UNIT_WIDTH)
#define PCRE2_CODE_UNIT_WIDTH 8
#endif
#if defined(__has_include)
// Prefer the system-provided header when available for maximum accuracy.
#   if __has_include(<pcre2.h>)
#       include <pcre2.h>
#   elif __has_include("pcre2.h")
#       include "pcre2.h"
#   else
#       error "Missing required pcre2.h header"
#   endif
#else
#   include "pcre2.h"
#endif

#include "atomic_compat.h"

/* Object critical sections were added with free-threaded CPython.  On older
 * supported releases the process-wide GIL already provides the same exclusion. */
#if !defined(Py_BEGIN_CRITICAL_SECTION)
#  define Py_BEGIN_CRITICAL_SECTION(object) { (void)(object)
#  define Py_END_CRITICAL_SECTION() }
#endif

#if ATOMIC_COMPAT_HAVE_ATOMICS
#   define PCRE_EXT_HAVE_ATOMICS 1
#endif

typedef struct {
    PyObject_HEAD
    pcre2_code *code;
    PyObject *pattern;
    PyObject *pattern_bytes;
    PyObject *groupindex;
    uint32_t compile_options;
    uint32_t original_compile_options;
    uint32_t inline_match_options;
    uint32_t fallback_match_options;
    uint32_t newline;
    int supports_global_substitute;
    int jit_start_optimize_disabled;
    uint32_t capture_count;
    int pattern_is_bytes;
    int has_duplicate_names;
#if defined(PCRE_EXT_HAVE_ATOMICS)
    ATOMIC_VAR(int) jit_enabled;
    ATOMIC_VAR(pcre2_match_data *) cached_match_data;
    ATOMIC_VAR(pcre2_match_context *) cached_match_context;
    ATOMIC_VAR(pcre2_code *) lastindex_replay_code;
    ATOMIC_VAR(pcre2_code *) partial_match_code;
#else
    PyThread_type_lock jit_lock;
    int jit_enabled;
    pcre2_match_data *cached_match_data;
    pcre2_match_context *cached_match_context;
    pcre2_code *lastindex_replay_code;
    pcre2_code *partial_match_code;
#endif
    int has_first_literal;
    uint32_t first_literal;
    int first_literal_caseless;
} PatternObject;

typedef struct {
    uint32_t match_limit;
    uint32_t depth_limit;
    uint32_t heap_limit;
} MatchLimits;

/*
 * MatchObject is the single match carrier used by both the low-level C API and
 * the higher-level Python wrapper. `pattern` always points at the compiled C
 * pattern that produced the match, while `public_pattern` optionally points at
 * the high-level `pcre.Pattern` wrapper so public `match.re` parity can be
 * preserved without allocating a second Python-side wrapper object.
 */
typedef struct {
    PyObject_HEAD
    PatternObject *pattern;
    PyObject *public_pattern;
    PyObject *subject;
    PyObject *utf8_owner;
    const char *utf8_data;
    Py_ssize_t utf8_length;
    Py_ssize_t *ovector;
    uint32_t ovec_count;
    Py_ssize_t public_pos;
    Py_ssize_t public_endpos;
    /* Character indexes already resolved by a UTF-mode text iterator. */
    Py_ssize_t group_zero_start;
    Py_ssize_t group_zero_end;
    /* A known (code-point index, UTF-8 byte) pair on a character boundary of
     * a text subject.  Spans are counted from here instead of from byte 0, so
     * span()/end() after match(s, pos) cost O(distance from pos), not O(pos). */
    Py_ssize_t span_anchor_index;
    Py_ssize_t span_anchor_byte;
    int subject_is_bytes;
    uint32_t replay_options;
    MatchLimits replay_limits;
    /* Exact pcre2_match() call that produced this snapshot: start offset,
     * subject length and (when PCRE2_USE_OFFSET_LIMIT is set) offset limit.
     * lastindex/lastgroup replay must reproduce these, not re-derive them. */
    Py_ssize_t exec_start;
    Py_ssize_t exec_length;
    Py_ssize_t exec_offset_limit;
    int exec_use_offset_limit;
    int lastindex_cache;
    /* Lazily materialized immutable regs tuple; protected for GIL=0 callers. */
    PyObject *regs_cache;
} MatchObject;

extern PyTypeObject PatternType;
extern PyTypeObject MatchType;

/* Error handling */
extern PyObject *PcreError;
int pcre_error_init(PyObject *module);
void pcre_error_teardown(void);
void raise_pcre_error(const char *context, int error_code, PCRE2_SIZE error_offset);
void raise_pcre_error_message(const char *context,
                              int error_code,
                              PCRE2_SIZE error_offset,
                              const char *message);

/* Flags */
int pcre_flag_add_constants(PyObject *module);

/* Cache helpers */
int cache_initialize(int global_mode);
void cache_teardown(void);
pcre2_match_data *match_data_cache_acquire(PatternObject *self);
void match_data_cache_release(pcre2_match_data *match_data);
int match_data_exceeds_cache_limit(const pcre2_match_data *match_data);
pcre2_match_context *match_context_cache_acquire(int use_offset_limit);
void match_context_cache_release(pcre2_match_context *context, int had_offset_limit);
void cache_set_context_cache_enabled(int enabled);
/* A checked-out stack can outlive its acquisition settings or thread. */
typedef struct {
    size_t start_size;
    size_t max_size;
} JitStackLimits;
pcre2_jit_stack *jit_stack_cache_acquire(JitStackLimits *limits);
void jit_stack_cache_release(pcre2_jit_stack *jit_stack, const JitStackLimits *limits);
PyObject *module_get_match_data_cache_size(PyObject *module, PyObject *args);
PyObject *module_set_match_data_cache_size(PyObject *module, PyObject *args);
PyObject *module_clear_match_data_cache(PyObject *module, PyObject *args);
PyObject *module_get_match_data_cache_count(PyObject *module, PyObject *args);
PyObject *module_get_jit_stack_cache_size(PyObject *module, PyObject *args);
PyObject *module_set_jit_stack_cache_size(PyObject *module, PyObject *args);
PyObject *module_clear_jit_stack_cache(PyObject *module, PyObject *args);
PyObject *module_get_jit_stack_cache_count(PyObject *module, PyObject *args);
PyObject *module_get_jit_stack_limits(PyObject *module, PyObject *args);
PyObject *module_set_jit_stack_limits(PyObject *module, PyObject *args);
PyObject *module_get_cache_strategy(PyObject *module, PyObject *args);
PyObject *module_set_cache_strategy(PyObject *module, PyObject *args);
PyObject *module_debug_thread_cache_count(PyObject *module, PyObject *args);

/* Pattern cache (compiled patterns) */
int pattern_cache_initialize(int global_mode);
void pattern_cache_teardown(void);
int pattern_cache_lookup(PyObject *cache_key, PatternObject **out_pattern);
int pattern_cache_store(PyObject *cache_key, PatternObject *pattern);
void pattern_cache_clear_current(void);
PyObject *module_clear_pattern_cache(PyObject *module, PyObject *args);

/* Utilities */
int env_flag_is_true(const char *value);
PyObject *bytes_from_text(PyObject *obj);
int acquire_contiguous_buffer(PyObject *obj, Py_buffer *buffer);
PyObject *buffer_bytes_from_object(PyObject *obj, const char **data_out, Py_ssize_t *length_out);
PyObject *subject_buffer_from_object(PyObject *obj, const char **data_out, Py_ssize_t *length_out);
PyObject *template_bytes_from_object(PyObject *obj);
Py_ssize_t utf8_offset_to_index(const char *data, Py_ssize_t length);
int utf8_index_to_offset(PyObject *unicode_obj, Py_ssize_t index, Py_ssize_t *offset_out);
Py_ssize_t utf8_skip_forward(const char *data, Py_ssize_t length, Py_ssize_t offset, Py_ssize_t count);
Py_ssize_t utf8_skip_backward(const char *data, Py_ssize_t offset, Py_ssize_t count);
PyObject *create_groupindex_dict(pcre2_code *code);
int coerce_jit_argument(PyObject *value, int default_value, int *out, int *is_explicit);
Py_ssize_t ascii_prefix_length(const char *data, Py_ssize_t max_len);
int ensure_valid_utf8_for_bytes_subject(PatternObject *pattern, int subject_is_bytes, const char *data, Py_ssize_t length);
int ascii_vector_mode(void);
const char *skip_extended_comment(const char *start, const char *end, uint32_t newline, int utf);
PyObject *module_translate_unicode_escapes(PyObject *module, PyObject *arg);
PyObject *module_cpu_ascii_vector_mode(PyObject *module, PyObject *args);
PyObject *module_escape(PyObject *module,
                        PyObject *const *args,
                        Py_ssize_t nargs,
                        PyObject *kwnames);

/* Memory management */
int pcre_memory_initialize(void);
void pcre_memory_teardown(void);
void *pcre_malloc(size_t size);
void pcre_free(void *ptr);
const char *pcre_memory_allocator_name(void);

/* JIT helpers */
int jit_host_available(void);
int jit_start_optimize_broken(void);
void jit_warn_unavailable(void);
int jit_support_initialize(int force_serial_lock);
void jit_support_teardown(void);
void jit_guard_acquire(void);
void jit_guard_release(void);
int default_jit_get(void);
void default_jit_set(int value);
int pattern_jit_get(PatternObject *pattern);
void pattern_jit_set(PatternObject *pattern, int value);

#endif
