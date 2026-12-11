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
    int jit;
    int match_invalid_utf;
    uint64_t id;
};

typedef struct {
    uint64_t owner;
    pcre2_match_data *match_data;
    pcre2_match_context *match_context;
    pcre2_jit_stack *jit_stack;
} pypcre_match_state;

#define PYPCRE_STATE_CACHE 4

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
#else
static pthread_key_t match_state_key;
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
#else
static void match_state_key_init(void)
{
    (void)pthread_key_create(&match_state_key, match_state_thread_exit);
}
#endif

static pypcre_state_cache *match_state_thread_get(void)
{
#if defined(_WIN32)
    if (match_state_index == FLS_OUT_OF_INDEXES) {
        match_state_index = FlsAlloc(match_state_win_exit);
        if (match_state_index == FLS_OUT_OF_INDEXES) {
            return NULL;
        }
    }
    return (pypcre_state_cache *)FlsGetValue(match_state_index);
#else
    (void)pthread_once(&match_state_once, match_state_key_init);
    return (pypcre_state_cache *)pthread_getspecific(match_state_key);
#endif
}

static void match_state_thread_set(pypcre_state_cache *cache)
{
#if defined(_WIN32)
    (void)FlsSetValue(match_state_index, cache);
#else
    (void)pthread_setspecific(match_state_key, cache);
#endif
}

static pypcre_match_state *match_state_acquire(pypcre_pattern *pattern)
{
    pypcre_state_cache *cache = match_state_thread_get();
    pypcre_match_state *state = NULL;
    unsigned index;

    if (cache == NULL) {
        cache = (pypcre_state_cache *)calloc(1, sizeof(*cache));
        if (cache == NULL) {
            return NULL;
        }
        match_state_thread_set(cache);
    }
    for (index = 0; index < PYPCRE_STATE_CACHE; index++) {
        if (cache->states[index] != NULL &&
            cache->states[index]->owner == pattern->id) {
            return cache->states[index];
        }
    }
    index = cache->next;
    cache->next = (cache->next + 1) % PYPCRE_STATE_CACHE;
    match_state_free(cache->states[index]);
    cache->states[index] = NULL;

    state = (pypcre_match_state *)calloc(1, sizeof(*state));
    if (state == NULL) {
        return NULL;
    }
    state->match_data = pcre2_match_data_create_from_pattern(pattern->code, NULL);
    state->match_context = pcre2_match_context_create(NULL);
    if (state->match_data == NULL || state->match_context == NULL) {
        match_state_free(state);
        return NULL;
    }
    /* PCRE2 builds without JIT cannot allocate a JIT stack. */
    if (pattern->jit) {
        state->jit_stack = pcre2_jit_stack_create(32 * 1024, 1024 * 1024, NULL);
        if (state->jit_stack != NULL) {
            pcre2_jit_stack_assign(state->match_context, NULL, state->jit_stack);
        }
    }
    state->owner = pattern->id;
    cache->states[index] = state;
    return state;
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

    if (pattern == NULL || length == 0) {
        if (errbuf && errcap) {
            snprintf(errbuf, errcap, "empty pattern");
        }
        return NULL;
    }
    code = pcre2_compile((PCRE2_SPTR)pattern, length,
                         options | PCRE2_UTF | PCRE2_UCP, &error_code,
                         &error_offset, NULL);
    if (code == NULL) {
        if (errbuf && errcap) {
            char detail[256];
            abi_error_message(error_code, detail, sizeof(detail));
            snprintf(errbuf, errcap, "%s at offset %zu", detail,
                     (size_t)error_offset);
        }
        return NULL;
    }
    if (jit_host_available()) {
        jit = pcre2_jit_compile(code, PCRE2_JIT_COMPLETE) == 0;
    } else {
        jit_warn_unavailable();
    }
    handle = (pypcre_pattern *)calloc(1, sizeof(*handle));
    if (handle == NULL) {
        pcre2_code_free(code);
        return NULL;
    }
    handle->code = code;
    handle->jit = jit;
    handle->match_invalid_utf = (options & PCRE2_MATCH_INVALID_UTF) != 0;
    handle->id = atomic_fetch_add_explicit(&pattern_counter, 1,
                                           memory_order_relaxed);
    return handle;
}

static void abi_free(pypcre_pattern *pattern)
{
    if (pattern == NULL) {
        return;
    }
    pcre2_code_free(pattern->code);
    free(pattern);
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
    state = match_state_acquire(pattern);
    if (state == NULL) {
        return -1;
    }
    if (state->jit_stack != NULL) {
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
    if (result == PCRE2_ERROR_NOMATCH) {
        return 0;
    }
    if (result < 0) {
        return -1;
    }
    ovector = pcre2_get_ovector_pointer(state->match_data);
    *start = (size_t)ovector[0];
    *end = (size_t)ovector[1];
    *offset = *end;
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

static int abi_for_each_match(pypcre_pattern *pattern, const uint8_t *subject,
                              size_t length, pypcre_match_callback callback,
                              void *context)
{
    pypcre_match_state *state;
    size_t offset = 0;
    uint32_t options = PCRE2_NOTEMPTY;

    if (pattern == NULL || subject == NULL || callback == NULL) {
        return -1;
    }
    state = match_state_acquire(pattern);
    if (state == NULL) {
        return -1;
    }
    if (state->jit_stack == NULL) {
        options |= PCRE2_NO_JIT;
    }
    while (offset <= length) {
        PCRE2_SIZE *ovector;
        size_t start;
        size_t end;
        int result;

        /* A byte-oriented match (for example \C) can leave us inside a
         * multibyte character. Check that offset even after validation. */
        if (offset < length && !pattern->match_invalid_utf &&
            (subject[offset] & 0xc0u) == 0x80u) {
            return -1;
        }
        if ((options & (PCRE2_NO_UTF_CHECK | PCRE2_NO_JIT)) == PCRE2_NO_UTF_CHECK) {
            result = pcre2_jit_match(pattern->code, subject, length, offset,
                                     PCRE2_NOTEMPTY, state->match_data,
                                     state->match_context);
        } else {
            result = pcre2_match(pattern->code, subject, length, offset, options,
                                 state->match_data, state->match_context);
        }
        if (result == PCRE2_ERROR_JIT_BADOPTION ||
            result == PCRE2_ERROR_JIT_STACKLIMIT) {
            options |= PCRE2_NO_JIT;
            result = pcre2_match(pattern->code, subject, length, offset, options,
                                 state->match_data, state->match_context);
        }
        if (result == PCRE2_ERROR_NOMATCH) {
            break;
        }
        if (result < 0) {
            return -1;
        }
        /* The first match starts at byte zero, so PCRE2 has already
         * validated the entire immutable subject in ordinary UTF mode.
         * PCRE2 ignores NO_UTF_CHECK in MATCH_INVALID_UTF mode. */
        options |= PCRE2_NO_UTF_CHECK;
        ovector = pcre2_get_ovector_pointer(state->match_data);
        start = (size_t)ovector[0];
        end = (size_t)ovector[1];
        if (end <= start) {
            offset = start + 1;
            continue;
        }
        if (callback(context, start, end) != 0) {
            break;
        }
        offset = end;
    }
    return 0;
}

static const PyPcreApi pypcre_api = {
    PYPCRE_ABI_VERSION,
    abi_compile,
    abi_free,
    abi_next_match,
    abi_capture_count,
    abi_for_each_match,
};

PyObject *pypcre_abi_capsule(void)
{
    return PyCapsule_New((void *)&pypcre_api, PYPCRE_ABI_CAPSULE, NULL);
}
