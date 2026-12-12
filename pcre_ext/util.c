// SPDX-FileCopyrightText: 2025 ModelCloud.ai
// SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
// SPDX-License-Identifier: Apache-2.0
// Contact: qubitium@modelcloud.ai, x.com/qubitium

#include "pcre2_module.h"
#include <string.h>
#include <stdint.h>
#include <stdlib.h>

int
env_flag_is_true(const char *value)
{
    if (value == NULL || value[0] == '\0') {
        return 0;
    }
    switch (value[0]) {
        case '0':
        case 'f':
        case 'F':
        case 'n':
        case 'N':
            return 0;
        default:
            return 1;
    }
}

#if defined(_MSC_VER)
static inline unsigned int
popcountll(uint64_t value)
{
    value -= (value >> 1) & 0x5555555555555555ULL;
    value = (value & 0x3333333333333333ULL) + ((value >> 2) & 0x3333333333333333ULL);
    value = (value + (value >> 4)) & 0x0F0F0F0F0F0F0F0FULL;
    return (unsigned int)((value * 0x0101010101010101ULL) >> 56);
}
#else
static inline unsigned int
popcountll(uint64_t value)
{
    return (unsigned int)__builtin_popcountll(value);
}
#endif

static int
acquire_buffer(PyObject *obj, Py_buffer *buffer)
{
    // Prefer a simple byte export. Some exporters require structured buffer
    // flags even when the storage is contiguous.
    if (PyObject_GetBuffer(obj, buffer, PyBUF_SIMPLE) < 0) {
        if (!PyErr_ExceptionMatches(PyExc_BufferError)) {
            return -1;
        }
        PyErr_Clear();
        if (PyObject_GetBuffer(obj, buffer, PyBUF_FULL_RO) < 0) {
            return -1;
        }
    }
    return 0;
}

int
acquire_contiguous_buffer(PyObject *obj, Py_buffer *buffer)
{
    if (acquire_buffer(obj, buffer) < 0) {
        return -1;
    }
    if (!PyBuffer_IsContiguous(buffer, 'C')) {
        PyBuffer_Release(buffer);
        PyErr_SetString(PyExc_BufferError, "buffer must be C-contiguous");
        return -1;
    }
    return 0;
}

static PyObject *
prepare_buffer(PyObject *obj, const char **data_out, Py_ssize_t *length_out,
               int borrow_immutable_view, int allow_strided)
{
    // Balance a direct export without deriving a shared memoryview.
    Py_buffer buffer;
    int status = allow_strided ? acquire_buffer(obj, &buffer)
                               : acquire_contiguous_buffer(obj, &buffer);
    if (status < 0) {
        return NULL;
    }

    int is_view = PyMemoryView_Check(obj);
    PyObject *base = is_view ? PyMemoryView_GET_BASE(obj) : buffer.obj;
    if (base == NULL) {
        base = obj;
    }

    // An exact bytes owner keeps a sliced pointer valid after the export ends.
    if (borrow_immutable_view && is_view && buffer.readonly && PyBytes_CheckExact(base)) {
        Py_INCREF(base);
        *data_out = (const char *)buffer.buf;
        *length_out = buffer.len;
        PyBuffer_Release(&buffer);
        return base;
    }

    // Match against immutable bytes even if another thread later writes to
    // the original storage. Lock the exporter during the snapshot.
    PyObject *snapshot = NULL;
    Py_BEGIN_CRITICAL_SECTION(base);
    if (allow_strided && !PyBuffer_IsContiguous(&buffer, 'C')) {
        snapshot = PyBytes_FromStringAndSize(NULL, buffer.len);
        if (snapshot != NULL &&
            PyBuffer_ToContiguous(PyBytes_AS_STRING(snapshot), &buffer, buffer.len, 'C') < 0) {
            Py_CLEAR(snapshot);
        }
    } else {
        snapshot = PyBytes_FromStringAndSize((const char *)buffer.buf, buffer.len);
    }
    Py_END_CRITICAL_SECTION();
    PyBuffer_Release(&buffer);
    if (snapshot == NULL) {
        return NULL;
    }

    *data_out = PyBytes_AS_STRING(snapshot);
    *length_out = PyBytes_GET_SIZE(snapshot);
    return snapshot;
}

PyObject *
buffer_bytes_from_object(PyObject *obj, const char **data_out, Py_ssize_t *length_out)
{
    return prepare_buffer(obj, data_out, length_out, 0, 0);
}

PyObject *
subject_buffer_from_object(PyObject *obj, const char **data_out, Py_ssize_t *length_out)
{
    return prepare_buffer(obj, data_out, length_out, 1, 0);
}

PyObject *
template_bytes_from_object(PyObject *obj)
{
    const char *data;
    Py_ssize_t length;
    return prepare_buffer(obj, &data, &length, 0, 1);
}

PyObject *
bytes_from_text(PyObject *obj)
{
    if (PyBytes_Check(obj)) {
        Py_INCREF(obj);
        return obj;
    }
    if (PyUnicode_Check(obj)) {
        return PyUnicode_AsUTF8String(obj);
    }
    PyErr_SetString(PyExc_TypeError, "expected str or bytes");
    return NULL;
}

Py_ssize_t
utf8_offset_to_index(const char *data, Py_ssize_t length)
{
    /*
     * Convert a UTF-8 byte offset to a code-point index without allocating a
     * temporary Python unicode object.  This is used heavily by Match.span()/start()
     * /end() and is therefore kept allocation-free.
     *
     * The number of code points in the first N bytes equals the number of
     * non-continuation bytes (i.e. UTF-8 lead bytes and ASCII bytes) in those N
     * bytes.  We count those in 8-byte chunks with a bit-trick and popcount,
     * then handle the tail one byte at a time.
     */
    if (length <= 0) {
        return 0;
    }

    const unsigned char *u = (const unsigned char *)data;
    Py_ssize_t index = 0;
    Py_ssize_t offset = 0;
    const Py_ssize_t chunk = (Py_ssize_t)sizeof(uint64_t);
    const uint64_t high_mask = 0x8080808080808080ULL;
    const uint64_t bit6_mask = 0x4040404040404040ULL;

    while (offset + chunk <= length) {
        uint64_t w;
        memcpy(&w, u + offset, sizeof(uint64_t));
        /* A byte is a continuation byte iff its top bit is 1 and its second-top
         * bit is 0 (0b10xxxxxx).  In the common all-ASCII case we can skip the
         * popcount entirely; otherwise count continuation bytes and subtract. */
        if ((w & high_mask) == 0) {
            index += chunk;
        } else {
            uint64_t bit6_shifted = (w & bit6_mask) << 1;
            uint64_t cont = (w & high_mask) & ~bit6_shifted;
            index += chunk - (Py_ssize_t)popcountll(cont);
        }
        offset += chunk;
    }

    while (offset < length) {
        if ((u[offset] & 0xC0) != 0x80) {
            index += 1;
        }
        offset += 1;
    }

    return index;
}

Py_ssize_t
utf8_skip_forward(const char *data, Py_ssize_t length, Py_ssize_t offset, Py_ssize_t count)
{
    /*
     * Return the byte offset reached by advancing `count` code points from the
     * code-point boundary `offset` in a valid UTF-8 buffer, clamped to
     * `length`.  Counting starter bytes 8 at a time keeps this cheap; callers
     * pick the nearest known (index, byte) pair so the cost is proportional
     * to the distance travelled, not to the absolute position.
     */
    if (count <= 0) {
        return offset;
    }

    const unsigned char *u = (const unsigned char *)data;
    Py_ssize_t remaining = count;
    const Py_ssize_t chunk = (Py_ssize_t)sizeof(uint64_t);
    const uint64_t high_mask = 0x8080808080808080ULL;
    const uint64_t bit6_mask = 0x4040404040404040ULL;

    while (offset + chunk <= length) {
        uint64_t w;
        memcpy(&w, u + offset, sizeof(uint64_t));
        if ((w & high_mask) == 0) {
            if (remaining >= chunk) {
                remaining -= chunk;
                offset += chunk;
                continue;
            }
            offset += remaining;
            remaining = 0;
            break;
        }

        uint64_t bit6_shifted = (w & bit6_mask) << 1;
        uint64_t cont = (w & high_mask) & ~bit6_shifted;
        Py_ssize_t starters = chunk - (Py_ssize_t)popcountll(cont);
        if (remaining >= starters) {
            remaining -= starters;
            offset += chunk;
            continue;
        }

        for (Py_ssize_t i = 0; i < chunk; ++i) {
            if ((u[offset + i] & 0xC0) != 0x80) {
                if (remaining == 0) {
                    offset += i;
                    remaining = 0;
                    break;
                }
                remaining -= 1;
            }
        }
        break;
    }

    /* Run the tail scan even when remaining == 0: the chunked loop can stop
     * with `offset` pointing at the continuation bytes of a character whose
     * starter was counted in the previous chunk (chunk boundary inside a
     * multi-byte character at the string tail).  Returning that offset would
     * hand PCRE2 a mid-codepoint position under PCRE2_NO_UTF_CHECK, which is
     * documented undefined behavior; the loop below skips to the next
     * starter before returning. */
    while (offset < length) {
        if ((u[offset] & 0xC0) != 0x80) {
            if (remaining == 0) {
                break;
            }
            remaining -= 1;
        }
        offset += 1;
    }

    return offset;
}

Py_ssize_t
utf8_skip_backward(const char *data, Py_ssize_t offset, Py_ssize_t count)
{
    /*
     * Inverse of utf8_skip_forward: step back `count` code points from the
     * code-point boundary `offset`, clamped to 0.  Whole words are skipped
     * only while they hold fewer starters than are still needed, so the
     * per-byte tail always stops exactly on the wanted starter byte.
     */
    const unsigned char *u = (const unsigned char *)data;
    const Py_ssize_t chunk = (Py_ssize_t)sizeof(uint64_t);
    const uint64_t high_mask = 0x8080808080808080ULL;
    const uint64_t bit6_mask = 0x4040404040404040ULL;
    Py_ssize_t remaining = count;

    while (remaining > chunk && offset >= chunk) {
        uint64_t w;
        memcpy(&w, u + offset - chunk, sizeof(uint64_t));
        Py_ssize_t starters = chunk;
        if ((w & high_mask) != 0) {
            uint64_t bit6_shifted = (w & bit6_mask) << 1;
            uint64_t cont = (w & high_mask) & ~bit6_shifted;
            starters -= (Py_ssize_t)popcountll(cont);
        }
        remaining -= starters;
        offset -= chunk;
    }

    while (remaining > 0 && offset > 0) {
        offset -= 1;
        if ((u[offset] & 0xC0) != 0x80) {
            remaining -= 1;
        }
    }
    return offset;
}

int
utf8_index_to_offset(PyObject *unicode_obj, Py_ssize_t index, Py_ssize_t *offset_out)
{
    if (!PyUnicode_Check(unicode_obj)) {
        *offset_out = index;
        return 0;
    }

    if (PyUnicode_READY(unicode_obj) < 0) {
        return -1;
    }

    Py_ssize_t length = PyUnicode_GET_LENGTH(unicode_obj);
    if (index < 0) {
        index += length;
        if (index < 0) {
            index = 0;
        }
    }
    if (index > length) {
        index = length;
    }

    int kind = PyUnicode_KIND(unicode_obj);
    void *data = PyUnicode_DATA(unicode_obj);

    if (kind == PyUnicode_1BYTE_KIND) {
        if (PyUnicode_IS_ASCII(unicode_obj)) {
            *offset_out = index;
            return 0;
        }

        const Py_UCS1 *start = (const Py_UCS1 *)data;
        const Py_ssize_t chunk = (Py_ssize_t)sizeof(uint64_t);
        const uint64_t high_bit_mask = 0x8080808080808080ULL;

        Py_ssize_t non_ascii = 0;
        Py_ssize_t fast_chunks = index / chunk;
        const Py_UCS1 *ptr = start;

        for (Py_ssize_t i = 0; i < fast_chunks; ++i) {
            uint64_t block;
            memcpy(&block, ptr, sizeof(uint64_t));
            non_ascii += popcountll(block & high_bit_mask);
            ptr += chunk;
        }

        Py_ssize_t remainder = index - fast_chunks * chunk;
        for (Py_ssize_t i = 0; i < remainder; ++i) {
            non_ascii += (ptr[i] & 0x80) >> 7;
        }

        *offset_out = index + non_ascii;
        return 0;
    }

    /*
     * For 2-byte and 4-byte Unicode kinds, read the UTF-8 cache and scan it
     * in 8-byte chunks counting starter bytes.  This is the inverse of
     * utf8_offset_to_index and is much faster than per-code-point iteration for
     * large indexes.
     */
    Py_ssize_t utf8_length = 0;
    const char *utf8_data = PyUnicode_AsUTF8AndSize(unicode_obj, &utf8_length);
    if (utf8_data == NULL) {
        return -1;
    }

    if (index <= 0) {
        *offset_out = 0;
        return 0;
    }
    if (index >= length) {
        *offset_out = utf8_length;
        return 0;
    }

    *offset_out = utf8_skip_forward(utf8_data, utf8_length, 0, index);
    return 0;
}

typedef struct {
    const unsigned char *entry;
    uint16_t number;
} named_entry;

static int
compare_named_entries(const void *left, const void *right)
{
    const named_entry *a = (const named_entry *)left;
    const named_entry *b = (const named_entry *)right;
    return (a->number > b->number) - (a->number < b->number);
}

PyObject *
create_groupindex_dict(pcre2_code *code)
{
    uint32_t namecount = 0;
    if (pcre2_pattern_info(code, PCRE2_INFO_NAMECOUNT, &namecount) != 0 || namecount == 0) {
        return PyDict_New();
    }

    uint32_t entry_size = 0;
    if (pcre2_pattern_info(code, PCRE2_INFO_NAMEENTRYSIZE, &entry_size) != 0) {
        return PyDict_New();
    }

    PCRE2_SPTR table = NULL;
    if (pcre2_pattern_info(code, PCRE2_INFO_NAMETABLE, &table) != 0 || table == NULL) {
        return PyDict_New();
    }

    PyObject *mapping = PyDict_New();
    if (mapping == NULL) {
        return NULL;
    }

    if ((size_t)namecount > SIZE_MAX / sizeof(named_entry)) {
        Py_DECREF(mapping);
        PyErr_NoMemory();
        return NULL;
    }
    named_entry *entries = PyMem_Malloc((size_t)namecount * sizeof(*entries));
    if (entries == NULL) {
        Py_DECREF(mapping);
        PyErr_NoMemory();
        return NULL;
    }
    for (uint32_t i = 0; i < namecount; ++i) {
        const unsigned char *entry = (const unsigned char *)(
            table + (size_t)i * entry_size
        );
        entries[i].entry = entry;
        entries[i].number = entry_size >= 2
            ? (uint16_t)((entry[0] << 8) | entry[1])
            : 0;
    }
    qsort(entries, (size_t)namecount, sizeof(*entries), compare_named_entries);

    size_t name_max = (entry_size > 2) ? (size_t)(entry_size - 2) : 0;
    for (uint32_t i = 0; i < namecount; ++i) {
        const unsigned char *entry = entries[i].entry;
        if (entry_size < 2) {
            continue;
        }
        uint16_t number = entries[i].number;
        const char *name = (const char *)(entry + 2);

        size_t name_len = strnlen(name, name_max);
        PyObject *key = PyUnicode_FromStringAndSize(name, (Py_ssize_t)name_len);
        PyObject *value = PyLong_FromUnsignedLong((unsigned long)number);
        if (key == NULL || value == NULL) {
            Py_XDECREF(key);
            Py_XDECREF(value);
            PyMem_Free(entries);
            Py_DECREF(mapping);
            return NULL;
        }
        int contains = PyDict_Contains(mapping, key);
        if (contains < 0 ||
            (!contains && PyDict_SetItem(mapping, key, value) < 0)) {
            Py_DECREF(key);
            Py_DECREF(value);
            PyMem_Free(entries);
            Py_DECREF(mapping);
            return NULL;
        }
        Py_DECREF(key);
        Py_DECREF(value);
    }

    PyMem_Free(entries);
    return mapping;
}

int
coerce_jit_argument(PyObject *value, int default_value, int *out, int *is_explicit)
{
    if (is_explicit != NULL) {
        *is_explicit = (value != NULL && value != Py_None);
    }
    if (value == NULL || value == Py_None) {
        *out = default_value;
        return 0;
    }

    int truth = PyObject_IsTrue(value);
    if (truth < 0) {
        return -1;
    }

    *out = truth ? 1 : 0;
    return 0;
}
