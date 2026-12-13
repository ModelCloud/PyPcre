// SPDX-FileCopyrightText: 2025 ModelCloud.ai
// SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
// SPDX-License-Identifier: Apache-2.0
// Contact: qubitium@modelcloud.ai, x.com/qubitium

/*
 * Low-level PCRE2 ABI used by Tokenicer and other native consumers.
 *
 * This file is deliberately independent of the Python wrapper objects: the
 * exported functions touch only PCRE2 state and are safe to call with the GIL
 * released.  Match state (match data, match context, JIT stack) is per thread.
 */

#include "pcre2_module.h"

#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../pcre/include/pypcre_abi.h"

#if defined(_WIN32)
#include <windows.h>
#else
#include <pthread.h>
#endif

struct pypcre_pattern {
    pcre2_code *code;
    pcre2_code *strict_utf_code;
    int jit;
    int strict_utf_jit;
    int match_invalid_utf;
    uint64_t id;
    _Atomic size_t references;
};

typedef struct pypcre_match_state {
    uint64_t owner;
    pcre2_match_data *match_data;
    pcre2_match_context *match_context;
    pcre2_jit_stack *jit_stack;
    struct pypcre_match_state **cache_slot;
    size_t match_bytes;
    int busy;
} pypcre_match_state;

#define PYPCRE_STATE_CACHE 4
#define PYPCRE_MAX_RETAINED_MATCH_BYTES (1u << 20)

/*
 * A thread that serves several tokenizers alternates between patterns.  A
 * single per-thread match state would free and rebuild its match data and JIT
 * stack on every switch.  Keep a small round-robin cache keyed by pattern id
 * instead.
 */
typedef struct {
    pypcre_match_state *states[PYPCRE_STATE_CACHE];
    unsigned next;
} pypcre_state_cache;

static _Atomic uint64_t pattern_counter = 1;

#if defined(_WIN32)
static DWORD match_state_index = FLS_OUT_OF_INDEXES;
static INIT_ONCE match_state_once = INIT_ONCE_STATIC_INIT;
#else
static pthread_key_t match_state_key;
static int match_state_key_ready;
static pthread_once_t match_state_once = PTHREAD_ONCE_INIT;
#endif

static void abi_error_message(int code, char *buffer, size_t capacity)
{
    PCRE2_UCHAR text[256];
    int written;

    if (buffer == NULL || capacity == 0) {
        return;
    }
    written = pcre2_get_error_message(code, text, sizeof(text));
    if (written < 0) {
        snprintf(buffer, capacity, "PCRE2 error %d", code);
        return;
    }
    if ((size_t)written >= capacity) {
        written = (int)capacity - 1;
    }
    memcpy(buffer, text, (size_t)written);
    buffer[written] = '\0';
}

/*
 * Strict UTF-8 validation (RFC 3629): no overlong forms, no surrogates, and
 * nothing above U+10FFFF.  ``pcre2_jit_match`` assumes a valid subject and
 * performs no UTF check of its own, so a consumer that hands this ABI
 * arbitrary bytes must be rejected here before PCRE2 can read past a
 * truncated sequence.
 */
static int abi_utf8_valid(const uint8_t *data, size_t length)
{
    size_t index = 0;

    while (index < length) {
        uint8_t first = data[index];
        uint8_t second;

        if (first < 0x80) {
            index++;
            continue;
        }
        if (first < 0xC2 || first > 0xF4 || index + 1 >= length) {
            return 0;
        }
        second = data[index + 1];
        if (second < 0x80 || second > 0xBF) {
            return 0;
        }
        if (first < 0xE0) {
            index += 2;
            continue;
        }
        if (index + 2 >= length ||
            data[index + 2] < 0x80 || data[index + 2] > 0xBF) {
            return 0;
        }
        if (first < 0xF0) {
            if ((first == 0xE0 && second < 0xA0) ||
                (first == 0xED && second >= 0xA0)) {
                return 0;
            }
            index += 3;
            continue;
        }
        if (index + 3 >= length ||
            data[index + 3] < 0x80 || data[index + 3] > 0xBF ||
            (first == 0xF0 && second < 0x90) ||
            (first == 0xF4 && second >= 0x90)) {
            return 0;
        }
        index += 4;
    }
    return 1;
}

/*
 * PCRE2 can retain heap frames inside match data. Count those allocations
 * without requiring a heap-frame query from newer PCRE2 versions.
 */
typedef union {
#if defined(_MSC_VER)
    /* MSVC does not expose max_align_t in C. Preserve malloc alignment
     * by using a header whose size is a multiple of that alignment. */
    unsigned char alignment[MEMORY_ALLOCATION_ALIGNMENT];
#else
    max_align_t alignment;
#endif
    size_t bytes;
} pypcre_match_allocation;

static void *match_data_alloc(PCRE2_SIZE size, void *context)
{
    pypcre_match_state *state = (pypcre_match_state *)context;
    pypcre_match_allocation *block;
    if (size > SIZE_MAX - sizeof(*block) || size > SIZE_MAX - state->match_bytes) {
        return NULL;
    }
    block = malloc(sizeof(*block) + size);
    if (block == NULL) {
        return NULL;
    }
    block->bytes = size;
    state->match_bytes += size;
    return block + 1;
}

static void match_data_free(void *ptr, void *context)
{
    if (ptr != NULL) {
        pypcre_match_state *state = (pypcre_match_state *)context;
        pypcre_match_allocation *block = ((pypcre_match_allocation *)ptr) - 1;
        state->match_bytes -= block->bytes;
        free(block);
    }
}

static void match_state_free(pypcre_match_state *state)
{
    if (state == NULL) {
        return;
    }
    pcre2_jit_stack_free(state->jit_stack);
    pcre2_match_context_free(state->match_context);
    pcre2_match_data_free(state->match_data);
    free(state);
}

static void match_state_thread_exit(void *value)
{
    pypcre_state_cache *cache = (pypcre_state_cache *)value;
    unsigned index;

    if (cache == NULL) {
        return;
    }
    for (index = 0; index < PYPCRE_STATE_CACHE; index++) {
        match_state_free(cache->states[index]);
    }
    free(cache);
}

#if defined(_WIN32)
static void WINAPI match_state_win_exit(void *value)
{
    match_state_thread_exit(value);
}

static BOOL CALLBACK match_state_key_init(PINIT_ONCE once, PVOID parameter,
                                           PVOID *context)
{
    (void)once;
    (void)parameter;
    (void)context;
    match_state_index = FlsAlloc(match_state_win_exit);
    return match_state_index != FLS_OUT_OF_INDEXES;
}
#else
static void match_state_key_init(void)
{
    match_state_key_ready =
        pthread_key_create(&match_state_key, match_state_thread_exit) == 0;
}
#endif

static pypcre_state_cache *match_state_thread_get(void)
{
#if defined(_WIN32)
    if (!InitOnceExecuteOnce(&match_state_once, match_state_key_init, NULL, NULL)) {
        return NULL;
    }
    return (pypcre_state_cache *)FlsGetValue(match_state_index);
#else
    (void)pthread_once(&match_state_once, match_state_key_init);
    return match_state_key_ready ?
        (pypcre_state_cache *)pthread_getspecific(match_state_key) : NULL;
#endif
}

static int match_state_thread_set(pypcre_state_cache *cache)
{
#if defined(_WIN32)
    return match_state_index != FLS_OUT_OF_INDEXES &&
        FlsSetValue(match_state_index, cache);
#else
    return match_state_key_ready &&
        pthread_setspecific(match_state_key, cache) == 0;
#endif
}

static pcre2_match_data *match_state_create_data(pypcre_pattern *pattern,
                                                  pypcre_match_state *state)
{
    pcre2_general_context *allocator =
        pcre2_general_context_create(match_data_alloc, match_data_free, state);
    if (allocator == NULL) {
        return NULL;
    }
    pcre2_match_data *data = pcre2_match_data_create_from_pattern(pattern->code, allocator);
    pcre2_general_context_free(allocator);
    return data;
}

static pypcre_match_state *match_state_create(pypcre_pattern *pattern)
{
    pypcre_match_state *state = calloc(1, sizeof(*state));

    if (state == NULL) {
        return NULL;
    }
    state->match_data = match_state_create_data(pattern, state);
    state->match_context = pcre2_match_context_create(NULL);
    if (state->match_data == NULL || state->match_context == NULL) {
        match_state_free(state);
        return NULL;
    }
    /* PCRE2 builds without JIT cannot allocate a JIT stack. */
    if (pattern->jit || pattern->strict_utf_jit) {
        state->jit_stack = pcre2_jit_stack_create(32 * 1024, 1024 * 1024, NULL);
        if (state->jit_stack != NULL) {
            pcre2_jit_stack_assign(state->match_context, NULL, state->jit_stack);
        }
    }
    state->owner = pattern->id;
    state->busy = 1;
    return state;
}

static pypcre_match_state *match_state_acquire(pypcre_pattern *pattern)
{
    pypcre_state_cache *cache = match_state_thread_get();
    pypcre_match_state *state;
    pypcre_match_state **slot = NULL;
    unsigned i;

    if (cache == NULL) {
        cache = calloc(1, sizeof(*cache));
        if (cache != NULL && !match_state_thread_set(cache)) {
            free(cache);
            cache = NULL;
        }
    }
    if (cache != NULL) {
        for (i = 0; i < PYPCRE_STATE_CACHE; i++) {
            state = cache->states[i];
            if (state != NULL && !state->busy && state->owner == pattern->id) {
                state->busy = 1;
                return state;
            }
        }
        for (i = 0; i < PYPCRE_STATE_CACHE; i++) {
            unsigned index = (cache->next + i) % PYPCRE_STATE_CACHE;
            if (cache->states[index] == NULL || !cache->states[index]->busy) {
                slot = &cache->states[index];
                cache->next = (index + 1) % PYPCRE_STATE_CACHE;
                break;
            }
        }
    }

    state = match_state_create(pattern);
    if (state != NULL && slot != NULL) {
        match_state_free(*slot);
        *slot = state;
        state->cache_slot = slot;
    }
    return state;
}

static void match_state_release(pypcre_match_state *state)
{
    if (state->cache_slot == NULL ||
        state->match_bytes > PYPCRE_MAX_RETAINED_MATCH_BYTES) {
        if (state->cache_slot != NULL) {
            *state->cache_slot = NULL;
        }
        match_state_free(state);
    } else {
        state->busy = 0;
    }
}

static int abi_compile_jit(pcre2_code *code)
{
    PCRE2_SIZE size = 0;
    return pcre2_jit_compile(code, PCRE2_JIT_COMPLETE) == 0 &&
           pcre2_pattern_info(code, PCRE2_INFO_JITSIZE, &size) == 0 && size > 0;
}

/* This is used only after a successful compile, so a NO_JIT token in the
 * leading directive sequence was accepted by PCRE2 as a directive. */
static int abi_disables_jit(const char *pattern, size_t length, uint32_t options)
{
    static const char directive[] = "(*NO_JIT)";
    if (options & PCRE2_LITERAL) {
        return 0;
    }
    if (length == PCRE2_ZERO_TERMINATED) {
        length = strlen(pattern);
    }
    while (length >= sizeof(directive) - 1 && pattern[0] == '(' && pattern[1] == '*') {
        if (memcmp(pattern, directive, sizeof(directive) - 1) == 0) {
            return 1;
        }
        const char *end = memchr(pattern + 2, ')', length - 2);
        if (end == NULL) {
            break;
        }
        size_t width = (size_t)(end + 1 - pattern);
        pattern += width;
        length -= width;
    }
    return 0;
}

static pypcre_pattern *abi_compile(const char *pattern, size_t length,
                                   uint32_t options, char *errbuf,
                                   size_t errcap)
{
    pypcre_pattern *handle;
    pcre2_code *code;
    int error_code = 0;
    PCRE2_SIZE error_offset = 0;
    int jit = 0;

    if (pattern == NULL) {
        if (errbuf && errcap) {
            snprintf(errbuf, errcap, "null pattern");
        }
        return NULL;
    }
    int jit_available = jit_host_available();
    uint32_t compile_options = options | PCRE2_UTF;
    if ((compile_options & PCRE2_LITERAL) == 0) {
        compile_options |= PCRE2_UCP;
    }
    if (jit_available && jit_start_optimize_broken()) {
        compile_options |= PCRE2_NO_START_OPTIMIZE;
    }
    code = pcre2_compile((PCRE2_SPTR)pattern, length, compile_options,
                         &error_code, &error_offset, NULL);
    if (code == NULL) {
        if (errbuf && errcap) {
            char detail[256];
            abi_error_message(error_code, detail, sizeof(detail));
            snprintf(errbuf, errcap, "%s at offset %zu", detail,
                     (size_t)error_offset);
        }
        return NULL;
    }
    if (jit_available) {
        jit = abi_compile_jit(code);
    } else if (!abi_disables_jit(pattern, length, options)) {
        jit_warn_unavailable();
    }
    handle = (pypcre_pattern *)calloc(1, sizeof(*handle));
    if (handle == NULL) {
        pcre2_code_free(code);
        return NULL;
    }
    handle->code = code;
    atomic_init(&handle->references, 1);
    handle->jit = jit;
    handle->match_invalid_utf = (options & PCRE2_MATCH_INVALID_UTF) != 0;
    uint32_t has_byte_match = 0;
    if (handle->match_invalid_utf &&
        pcre2_pattern_info(code, PCRE2_INFO_HASBACKSLASHC, &has_byte_match) == 0 &&
        !has_byte_match) {
        /* Tolerant interpreted matching rescans for invalid UTF on every
         * call. Streaming can use strict UTF after a successful validation
         * when the pattern cannot end inside a UTF character. */
        handle->strict_utf_code = pcre2_compile(
            (PCRE2_SPTR)pattern, length, compile_options & ~PCRE2_MATCH_INVALID_UTF,
            &error_code, &error_offset, NULL);
        handle->strict_utf_jit = jit_available && handle->strict_utf_code != NULL &&
                                 abi_compile_jit(handle->strict_utf_code);
    }
    handle->id = atomic_fetch_add_explicit(&pattern_counter, 1,
                                           memory_order_relaxed);
    return handle;
}

static void abi_free(pypcre_pattern *pattern)
{
    if (pattern != NULL &&
        atomic_fetch_sub_explicit(&pattern->references, 1, memory_order_acq_rel) == 1) {
        pcre2_code_free(pattern->strict_utf_code);
        pcre2_code_free(pattern->code);
        free(pattern);
    }
}

static int abi_next_match(pypcre_pattern *pattern, const uint8_t *subject,
                          size_t length, size_t *offset, size_t *start,
                          size_t *end)
{
    pypcre_match_state *state;
    PCRE2_SIZE *ovector;
    int result;

    if (pattern == NULL || subject == NULL || offset == NULL || start == NULL ||
        end == NULL) {
        return -1;
    }
    if (*offset > length) {
        return 0;
    }
    /*
     * pcre2_jit_match() assumes a valid subject and performs no UTF check of
     * its own, so a truncated or overlong sequence can be read past the end.
     * A strict pattern therefore validates the subject here; a tolerant
     * pattern (PCRE2_MATCH_INVALID_UTF) is compiled to handle invalid UTF.
     */
    if (pattern->jit && !pattern->match_invalid_utf &&
        !abi_utf8_valid(subject, length)) {
        return -1;
    }
    /* A continuation byte at the start offset is mid-character. */
    if (!pattern->match_invalid_utf && *offset < length &&
        (subject[*offset] & 0xC0u) == 0x80u) {
        return -1;
    }
    state = match_state_acquire(pattern);
    if (state == NULL) {
        return -1;
    }
    if (pattern->jit && state->jit_stack != NULL) {
        result = pcre2_jit_match(pattern->code, subject, length, *offset,
                                 PCRE2_NOTEMPTY, state->match_data,
                                 state->match_context);
        if (result == PCRE2_ERROR_JIT_BADOPTION ||
            result == PCRE2_ERROR_JIT_STACKLIMIT) {
            result = pcre2_match(pattern->code, subject, length, *offset,
                                 PCRE2_NOTEMPTY | PCRE2_NO_JIT,
                                 state->match_data, state->match_context);
        }
    } else {
        result = pcre2_match(pattern->code, subject, length, *offset,
                             PCRE2_NOTEMPTY | PCRE2_NO_JIT,
                             state->match_data, state->match_context);
    }
    if (result < 0) {
        match_state_release(state);
        return result == PCRE2_ERROR_NOMATCH ? 0 : -1;
    }
    ovector = pcre2_get_ovector_pointer(state->match_data);
    *start = (size_t)ovector[0];
    *end = (size_t)ovector[1];
    *offset = *end;
    match_state_release(state);
    return 1;
}

static uint32_t abi_capture_count(const pypcre_pattern *pattern)
{
    uint32_t count = 0;

    if (pattern == NULL) {
        return 0;
    }
    if (pcre2_pattern_info(pattern->code, PCRE2_INFO_CAPTURECOUNT, &count) != 0) {
        return 0;
    }
    return count;
}

typedef struct {
    pcre2_code *code;
    size_t offset;
    uint32_t options;
} pypcre_scan;

static uint32_t abi_scan_options(const pypcre_pattern *pattern,
                                 const pypcre_match_state *state,
                                 const pcre2_code *code)
{
    int jit = code == pattern->code ? pattern->jit : pattern->strict_utf_jit;
    return PCRE2_NOTEMPTY | (!jit || state->jit_stack == NULL ? PCRE2_NO_JIT : 0);
}

static pypcre_scan abi_scan_start(const pypcre_pattern *pattern,
                                  const pypcre_match_state *state)
{
    pcre2_code *code = pattern->strict_utf_code != NULL
        ? pattern->strict_utf_code : pattern->code;
    return (pypcre_scan){code, 0, abi_scan_options(pattern, state, code)};
}

static int abi_scan_next(pypcre_pattern *pattern, pypcre_match_state *state,
                         const uint8_t *subject, size_t length, pypcre_scan *scan,
                         size_t *start, size_t *end)
{
    while (scan->offset <= length) {
        PCRE2_SIZE *ovector;
        int result;
        int strict = scan->code != pattern->code;

        /* A byte-oriented match can leave us inside a multibyte character. */
        if (scan->offset < length &&
            (!pattern->match_invalid_utf ||
             (strict && (scan->options & PCRE2_NO_UTF_CHECK))) &&
            (subject[scan->offset] & 0xc0u) == 0x80u) {
            return -1;
        }
        if ((scan->options & (PCRE2_NO_UTF_CHECK | PCRE2_NO_JIT)) == PCRE2_NO_UTF_CHECK) {
            result = pcre2_jit_match(scan->code, subject, length, scan->offset,
                                     PCRE2_NOTEMPTY, state->match_data,
                                     state->match_context);
        } else {
            result = pcre2_match(scan->code, subject, length, scan->offset,
                                 scan->options, state->match_data, state->match_context);
        }
        if (result == PCRE2_ERROR_JIT_BADOPTION ||
            result == PCRE2_ERROR_JIT_STACKLIMIT) {
            scan->options |= PCRE2_NO_JIT;
            result = pcre2_match(scan->code, subject, length, scan->offset,
                                 scan->options, state->match_data, state->match_context);
        }
        if (strict && result <= PCRE2_ERROR_UTF8_ERR1 &&
            result >= PCRE2_ERROR_UTF8_ERR21) {
            /* The caller requested tolerant semantics. Keep the original
             * code for this entire scan when the first UTF check fails. */
            scan->code = pattern->code;
            scan->options = abi_scan_options(pattern, state, scan->code);
            continue;
        }
        if (result < 0) {
            return result == PCRE2_ERROR_NOMATCH ? 0 : -1;
        }

        /* A successful strict match validates the entire immutable subject.
         * PCRE2 may ignore NO_UTF_CHECK when falling back to tolerant mode. */
        scan->options |= PCRE2_NO_UTF_CHECK;
        ovector = pcre2_get_ovector_pointer(state->match_data);
        *start = (size_t)ovector[0];
        *end = (size_t)ovector[1];
        if (*end <= *start) {
            if (*start >= length) {
                return 0;
            }
            scan->offset = *start + 1;
            continue;
        }
        scan->offset = *end;
        return 1;
    }
    return 0;
}

static int abi_for_each_match(pypcre_pattern *pattern, const uint8_t *subject,
                              size_t length, pypcre_match_callback callback,
                              void *context)
{
    pypcre_match_state *state;
    size_t start, end;
    pypcre_scan scan;
    int result;

    if (pattern == NULL || subject == NULL || callback == NULL) {
        return -1;
    }
    state = match_state_acquire(pattern);
    if (state == NULL) {
        return -1;
    }
    scan = abi_scan_start(pattern, state);
    while ((result = abi_scan_next(pattern, state, subject, length, &scan,
                                   &start, &end)) == 1) {
        if (callback(context, start, end) != 0) {
            break;
        }
    }
    match_state_release(state);
    return result < 0 ? -1 : 0;
}

struct pypcre_match_iterator {
    pypcre_pattern *pattern;
    pypcre_match_state *state;
    uint8_t *subject;
    size_t length;
    pypcre_scan scan;
    int status;
};

static void abi_iterator_release_resources(pypcre_match_iterator *iterator)
{
    match_state_free(iterator->state);
    iterator->state = NULL;
    abi_free(iterator->pattern);
    iterator->pattern = NULL;
    iterator->scan.code = NULL;
    free(iterator->subject);
    iterator->subject = NULL;
}

static pypcre_match_iterator *abi_iterator_create(pypcre_pattern *pattern,
                                                  const uint8_t *subject,
                                                  size_t length)
{
    if (pattern == NULL || subject == NULL) {
        return NULL;
    }
    pypcre_match_iterator *iterator = malloc(sizeof(*iterator));
    if (iterator == NULL) {
        return NULL;
    }
    iterator->subject = malloc(length == 0 ? 1 : length);
    if (iterator->subject == NULL) {
        free(iterator);
        return NULL;
    }
    memcpy(iterator->subject, subject, length);
    atomic_fetch_add_explicit(&pattern->references, 1, memory_order_relaxed);
    iterator->pattern = pattern;
    iterator->length = length;
    iterator->state = NULL;
    iterator->status = 1;
    return iterator;
}

static int abi_iterator_next(pypcre_match_iterator *iterator, size_t *start,
                             size_t *end)
{
    if (iterator == NULL || start == NULL || end == NULL) {
        return -1;
    }
    if (iterator->status != 1) {
        return iterator->status;
    }
    if (iterator->state == NULL) {
        iterator->state = match_state_create(iterator->pattern);
        if (iterator->state == NULL) {
            goto allocation_failed;
        }
        iterator->scan = abi_scan_start(iterator->pattern, iterator->state);
    } else if (iterator->state->match_data == NULL) {
        iterator->state->match_data =
            match_state_create_data(iterator->pattern, iterator->state);
        if (iterator->state->match_data == NULL) {
            goto allocation_failed;
        }
    }

    iterator->status = abi_scan_next(
        iterator->pattern, iterator->state, iterator->subject, iterator->length,
        &iterator->scan, start, end);
    if (iterator->status <= 0) {
        abi_iterator_release_resources(iterator);
    } else if (iterator->state->match_bytes > PYPCRE_MAX_RETAINED_MATCH_BYTES) {
        /* The caller already owns the returned offsets. Keep the context and
         * scan progression, but discard oversized interpreter scratch. */
        pcre2_match_data_free(iterator->state->match_data);
        iterator->state->match_data = NULL;
    }
    return iterator->status;

allocation_failed:
    iterator->status = -1;
    abi_iterator_release_resources(iterator);
    return -1;
}

static void abi_iterator_free(pypcre_match_iterator *iterator)
{
    if (iterator != NULL) {
        abi_iterator_release_resources(iterator);
        free(iterator);
    }
}

static const PyPcreApi pypcre_api = {
    PYPCRE_ABI_VERSION,
    abi_compile,
    abi_free,
    abi_next_match,
    abi_capture_count,
    abi_for_each_match,
    abi_iterator_create,
    abi_iterator_next,
    abi_iterator_free,
};

PyObject *pypcre_abi_capsule(void)
{
    return PyCapsule_New((void *)&pypcre_api, PYPCRE_ABI_CAPSULE, NULL);
}
