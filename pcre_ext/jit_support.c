// SPDX-FileCopyrightText: 2025 ModelCloud.ai
// SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
// SPDX-License-Identifier: Apache-2.0
// Contact: qubitium@modelcloud.ai, x.com/qubitium

#include "pcre2_module.h"

#include <stdio.h>

#if defined(_WIN32)
#include <windows.h>
#else
#include <pthread.h>
#endif

static int host_jit_available;

static void
probe_host_jit(void)
{
    uint32_t supported = 0;
    int error_code;
    PCRE2_SIZE error_offset;
    PCRE2_SIZE jit_size = 0;

    if (pcre2_config(PCRE2_CONFIG_JIT, &supported) == 0 && supported) {
        pcre2_code *code = pcre2_compile((PCRE2_SPTR)"a", 1, 0,
                                        &error_code, &error_offset, NULL);
        if (code != NULL) {
            if (pcre2_jit_compile(code, PCRE2_JIT_COMPLETE) == 0 &&
                pcre2_pattern_info(code, PCRE2_INFO_JITSIZE, &jit_size) == 0 &&
                jit_size > 0) {
                pcre2_jit_stack *stack = pcre2_jit_stack_create(
                    32 * 1024, 32 * 1024, NULL);
                host_jit_available = stack != NULL;
                pcre2_jit_stack_free(stack);
            }
            pcre2_code_free(code);
        }
    }
}

static void
emit_jit_unavailable_warning(void)
{
    /* The C ABI may run without a Python thread state. */
    fputs("PyPcre warning: PCRE2 JIT is unavailable on this host. "
          "Using interpreted matching. Check that PCRE2 was built with JIT "
          "support and the host permits executable memory.\n", stderr);
}

#if defined(_WIN32)
static INIT_ONCE host_jit_once = INIT_ONCE_STATIC_INIT;
static INIT_ONCE jit_warning_once = INIT_ONCE_STATIC_INIT;

static BOOL CALLBACK
emit_jit_warning_windows(PINIT_ONCE once, PVOID parameter, PVOID *context)
{
    (void)once;
    (void)parameter;
    (void)context;
    emit_jit_unavailable_warning();
    return TRUE;
}

static BOOL CALLBACK
probe_host_jit_windows(PINIT_ONCE once, PVOID parameter, PVOID *context)
{
    (void)once;
    (void)parameter;
    (void)context;
    probe_host_jit();
    return TRUE;
}
#else
static pthread_once_t host_jit_once = PTHREAD_ONCE_INIT;
static pthread_once_t jit_warning_once = PTHREAD_ONCE_INIT;
#endif

int
jit_host_available(void)
{
#if defined(_WIN32)
    if (!InitOnceExecuteOnce(&host_jit_once, probe_host_jit_windows, NULL, NULL)) {
        return 0;
    }
#else
    if (pthread_once(&host_jit_once, probe_host_jit) != 0) {
        return 0;
    }
#endif
    return host_jit_available;
}

void
jit_warn_unavailable(void)
{
#if defined(_WIN32)
    (void)InitOnceExecuteOnce(&jit_warning_once, emit_jit_warning_windows, NULL, NULL);
#else
    (void)pthread_once(&jit_warning_once, emit_jit_unavailable_warning);
#endif
}

static PyThread_type_lock jit_serial_lock = NULL;

#if defined(PCRE_EXT_HAVE_ATOMICS)
static ATOMIC_VAR(int) default_jit_enabled = ATOMIC_VAR_INIT(1);
#else
static int default_jit_enabled = 1;
static PyThread_type_lock default_jit_lock = NULL;
#endif

int
jit_support_initialize(int force_serial_lock)
{
#if !defined(PCRE_EXT_HAVE_ATOMICS)
    if (default_jit_lock == NULL) {
        default_jit_lock = PyThread_allocate_lock();
        if (default_jit_lock == NULL) {
            PyErr_NoMemory();
            return -1;
        }
    }
#endif
    if (force_serial_lock) {
        if (jit_serial_lock == NULL) {
            jit_serial_lock = PyThread_allocate_lock();
            if (jit_serial_lock == NULL) {
                PyErr_NoMemory();
                return -1;
            }
        }
    }
    return 0;
}

void
jit_support_teardown(void)
{
#if !defined(PCRE_EXT_HAVE_ATOMICS)
    if (default_jit_lock != NULL) {
        PyThread_free_lock(default_jit_lock);
        default_jit_lock = NULL;
    }
#endif
    if (jit_serial_lock != NULL) {
        PyThread_free_lock(jit_serial_lock);
        jit_serial_lock = NULL;
    }
}

void
jit_guard_acquire(void)
{
    if (jit_serial_lock != NULL) {
        PyThread_acquire_lock(jit_serial_lock, 1);
    }
}

void
jit_guard_release(void)
{
    if (jit_serial_lock != NULL) {
        PyThread_release_lock(jit_serial_lock);
    }
}

int
default_jit_get(void)
{
#if defined(PCRE_EXT_HAVE_ATOMICS)
    if (jit_serial_lock != NULL) {
        jit_guard_acquire();
        int value = atomic_load_explicit(&default_jit_enabled, memory_order_acquire);
        jit_guard_release();
        return value;
    }
    return atomic_load_explicit(&default_jit_enabled, memory_order_acquire);
#else
    PyThread_acquire_lock(default_jit_lock, 1);
    int value = default_jit_enabled;
    PyThread_release_lock(default_jit_lock);
    return value;
#endif
}

void
default_jit_set(int value)
{
#if defined(PCRE_EXT_HAVE_ATOMICS)
    if (jit_serial_lock != NULL) {
        jit_guard_acquire();
        atomic_store_explicit(&default_jit_enabled, value, memory_order_release);
        jit_guard_release();
        return;
    }
    atomic_store_explicit(&default_jit_enabled, value, memory_order_release);
#else
    PyThread_acquire_lock(default_jit_lock, 1);
    default_jit_enabled = value;
    PyThread_release_lock(default_jit_lock);
#endif
}

int
pattern_jit_get(PatternObject *pattern)
{
#if defined(PCRE_EXT_HAVE_ATOMICS)
    if (jit_serial_lock != NULL) {
        jit_guard_acquire();
        int value = atomic_load_explicit(&pattern->jit_enabled, memory_order_acquire);
        jit_guard_release();
        return value;
    }
    return atomic_load_explicit(&pattern->jit_enabled, memory_order_acquire);
#else
    if (pattern->jit_lock != NULL) {
        PyThread_acquire_lock(pattern->jit_lock, 1);
        int value = pattern->jit_enabled;
        PyThread_release_lock(pattern->jit_lock);
        return value;
    }
    return pattern->jit_enabled;
#endif
}

void
pattern_jit_set(PatternObject *pattern, int value)
{
#if defined(PCRE_EXT_HAVE_ATOMICS)
    if (jit_serial_lock != NULL) {
        jit_guard_acquire();
        atomic_store_explicit(&pattern->jit_enabled, value, memory_order_release);
        jit_guard_release();
        return;
    }
    atomic_store_explicit(&pattern->jit_enabled, value, memory_order_release);
#else
    if (pattern->jit_lock != NULL) {
        PyThread_acquire_lock(pattern->jit_lock, 1);
        pattern->jit_enabled = value;
        PyThread_release_lock(pattern->jit_lock);
        return;
    }
    pattern->jit_enabled = value;
#endif
}
