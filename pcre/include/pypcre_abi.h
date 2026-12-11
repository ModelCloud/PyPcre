// SPDX-FileCopyrightText: 2025 ModelCloud.ai
// SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
// SPDX-License-Identifier: Apache-2.0
// Contact: qubitium@modelcloud.ai, x.com/qubitium

/*
 * Stable C ABI for consumers that need PCRE2-speed matching without the
 * Python object layer (for example Tokenicer's GIL-free BPE engine).
 *
 * With an attached Python thread state, import "pcre_ext_c" and get its
 * "_abi" attribute. Pass this capsule and PYPCRE_ABI_CAPSULE to
 * PyCapsule_GetPointer. Release both Python references when finished with
 * them. The table has static storage. Check api->version before reading
 * entries for the required ABI version.
 *
 * PYPCRE_ABI_CAPSULE is the internal capsule name. PyCapsule_Import would
 * interpret it as a module path and try to import "pypcre".
 *
 * Every function is safe to call without the GIL.  Patterns are immutable and
 * may be shared by any number of threads; match state is per thread.
 */

#ifndef PYPCRE_ABI_H
#define PYPCRE_ABI_H

#include <stddef.h>
#include <stdint.h>

#define PYPCRE_ABI_VERSION 3
#define PYPCRE_ABI_CAPSULE "pypcre._abi"

/* Compile options understood by pypcre_compile. */
#define PYPCRE_UTF 0x00080000u
#define PYPCRE_UCP 0x00020000u

#ifdef __cplusplus
extern "C" {
#endif

typedef struct pypcre_pattern pypcre_pattern;
typedef struct pypcre_match_iterator pypcre_match_iterator;

/*
 * Called once per non-empty match.  Return non-zero to stop iteration.
 * The callback runs without the GIL.
 */
typedef int (*pypcre_match_callback)(void *context, size_t start, size_t end);

typedef struct {
    int version;

    /*
     * Compile a UTF-8 pattern.  Returns NULL on failure and, when `errbuf` is
     * supplied, writes a NUL-terminated diagnostic. A non-NULL pattern
     * with length zero is valid.
     */
    pypcre_pattern *(*compile)(const char *pattern, size_t length,
                               uint32_t options, char *errbuf, size_t errcap);

    void (*free)(pypcre_pattern *pattern);

    /*
     * Find the next non-empty match at or after `*offset`.
     *
     * Returns 1 and fills start/end on a match, 0 at end of subject, -1 on a
     * PCRE2 error.  On success `*offset` is advanced past the match.
     * Interpreted matching validates the subject for each call. Use
     * for_each_match to iterate an unchanged subject in one pass, or the ABI
     * v3 iterator to pull successive matches from an owned subject snapshot.
     */
    int (*next_match)(pypcre_pattern *pattern, const uint8_t *subject,
                      size_t length, size_t *offset, size_t *start,
                      size_t *end);

    uint32_t (*capture_count)(const pypcre_pattern *pattern);

    /*
     * Iterate every non-empty match in one call.  This avoids a function
     * call through the ABI for every match; the callback is a direct C call.
     * The subject must remain unchanged until iteration returns.
     *
     * Returns 0 on success, -1 on a PCRE2 error.
     */
    int (*for_each_match)(pypcre_pattern *pattern, const uint8_t *subject,
                          size_t length, pypcre_match_callback callback,
                          void *context);

    /*
     * ABI v3: copy a subject and retain its compiled pattern. The caller
     * may release the original subject and its pattern reference after this
     * succeeds. Each iterator owns its match state. Concurrent access to
     * the same iterator requires caller synchronization.
     */
    pypcre_match_iterator *(*iterator_create)(pypcre_pattern *pattern,
                                               const uint8_t *subject,
                                               size_t length);

    /*
     * Return 1 with the next non-empty span, 0 on exhaustion, or -1 on error.
     * Valid UTF-8 snapshots are validated once. A tolerant scan of invalid UTF
     * may need to revalidate portions of its input. Match errors and exhaustion
     * are terminal and release the match state and retained pattern reference.
     */
    int (*iterator_next)(pypcre_match_iterator *iterator,
                          size_t *start, size_t *end);

    /* Free the handle and snapshot, and release any remaining match state. */
    void (*iterator_free)(pypcre_match_iterator *iterator);
} PyPcreApi;

#ifdef __cplusplus
}
#endif

#endif /* PYPCRE_ABI_H */
