// SPDX-FileCopyrightText: 2025 ModelCloud.ai
// SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
// SPDX-License-Identifier: Apache-2.0
// Contact: qubitium@modelcloud.ai, x.com/qubitium

/*
 * Stable C ABI for consumers that need PCRE2-speed matching without the
 * Python object layer (for example Tokenicer's GIL-free BPE engine).
 *
 * With a Python thread state attached to the main interpreter, import
 * "pcre_ext_c" and get its "_abi" attribute. Pass this capsule and PYPCRE_ABI_CAPSULE to
 * PyCapsule_GetPointer. Release both Python references when finished with
 * them. The table has static storage. Check api->version before reading
 * entries for the required ABI version.
 *
 * PYPCRE_ABI_CAPSULE is the internal capsule name. PyCapsule_Import would
 * interpret it as a module path and try to import "pypcre".
 *
 * Every function is safe to call without the GIL. Patterns are immutable and
 * may be shared across threads while the caller keeps a reference alive.
 * Borrowed scans use thread-local scratch state. Pull iterators own their
 * match state. Lengths and offsets are bytes and spans are half-open.
 */

#ifndef PYPCRE_ABI_H
#define PYPCRE_ABI_H

#include <stddef.h>
#include <stdint.h>

#define PYPCRE_ABI_VERSION 3
#define PYPCRE_ABI_CAPSULE "pypcre._abi"

/* PCRE2 defaults for compile. Literal mode does not imply UCP. */
#define PYPCRE_UTF 0x00080000u
#define PYPCRE_UCP 0x00020000u

#ifdef __cplusplus
extern "C" {
#endif

typedef struct pypcre_pattern pypcre_pattern;
typedef struct pypcre_match_iterator pypcre_match_iterator;

/*
 * Called synchronously on the calling thread, with that thread's current
 * GIL and Python thread state. Return non-zero to stop iteration.
 */
typedef int (*pypcre_match_callback)(void *context, size_t start, size_t end);

typedef struct {
    int version;

    /*
     * Compile length bytes from a non-NULL UTF-8 pattern. UTF is enabled and
     * UCP is implied unless PCRE2_LITERAL is supplied. A length of zero is
     * valid. Returns one owned reference, or NULL on failure. When a diagnostic
     * is available and errbuf is non-NULL with positive errcap, writes a
     * NUL-terminated message. Initialize the optional buffer before calling if
     * it will be read on every failure.
     */
    pypcre_pattern *(*compile)(const char *pattern, size_t length,
                               uint32_t options, char *errbuf, size_t errcap);

    /* Release one owned reference. */
    void (*free)(pypcre_pattern *pattern);

    /*
     * Find the next non-empty match at or after `*offset`.
     *
     * Supply a starting offset on a character boundary. The subject must
     * remain unchanged for the duration of the call.
     * Returns 1 and fills start/end on a match, 0 on exhaustion, or -1 on
     * failure, including a subject that is not valid UTF-8. On success
     * `*offset` is set to the end of the match.
     * A strict pattern validates the whole subject on every call because the
     * JIT match entry point does not check UTF validity. That scan is linear
     * in the subject length, so iterate a large subject with
     * `for_each_match` (which validates once) or compile with
     * PCRE2_MATCH_INVALID_UTF to opt into tolerant matching instead.
     * Use for_each_match to scan an unchanged subject in one pass, or the ABI
     * v3 iterator to pull successive matches from an owned snapshot.
     */
    int (*next_match)(pypcre_pattern *pattern, const uint8_t *subject,
                      size_t length, size_t *offset, size_t *start,
                      size_t *end);

    /* Return the number of capture groups, excluding the whole match. */
    uint32_t (*capture_count)(const pypcre_pattern *pattern);

    /*
     * Iterate every non-empty match in one call through a direct C callback.
     * Keep the pattern alive and the subject unchanged until the call returns.
     *
     * Returns 0 on exhaustion or callback stop, or -1 on failure.
     */
    int (*for_each_match)(pypcre_pattern *pattern, const uint8_t *subject,
                          size_t length, pypcre_match_callback callback,
                          void *context);

    /*
     * ABI v3: copy a subject and retain its compiled pattern. The caller
     * may release the original subject and its pattern reference after this
     * succeeds. Each iterator allocates private match state on the first
     * pull. Concurrent access to the same iterator requires caller
     * synchronization.
     */
    pypcre_match_iterator *(*iterator_create)(pypcre_pattern *pattern,
                                               const uint8_t *subject,
                                               size_t length);

    /*
     * Return 1 with the next non-empty span, 0 on exhaustion, or -1 on error.
     * Valid UTF-8 snapshots are validated once. A tolerant scan of invalid UTF
     * may need to revalidate portions of its input. Match errors and exhaustion
     * are terminal and release the snapshot, match state, and retained
     * pattern reference. Oversized match data is released between pulls.
     */
    int (*iterator_next)(pypcre_match_iterator *iterator,
                          size_t *start, size_t *end);

    /* Free the handle and release any remaining owned resources. */
    void (*iterator_free)(pypcre_match_iterator *iterator);
} PyPcreApi;

#ifdef __cplusplus
}
#endif

#endif /* PYPCRE_ABI_H */
