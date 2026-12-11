// SPDX-FileCopyrightText: 2025 ModelCloud.ai
// SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
// SPDX-License-Identifier: Apache-2.0
// Contact: qubitium@modelcloud.ai, x.com/qubitium

#include "pcre2_module.h"
#include <string.h>

#if defined(__x86_64__) || defined(_M_X64) || defined(_M_AMD64)
#   include <immintrin.h>
#endif
#if defined(_M_X64) || defined(_M_AMD64)
#   include <intrin.h>
#endif

static inline int
escape_required(Py_UCS4 character)
{
    switch (character) {
        case '(':
        case ')':
        case '[':
        case ']':
        case '{':
        case '}':
        case '?':
        case '*':
        case '+':
        case '-':
        case '|':
        case '^':
        case '$':
        case '\\':
        case '.':
        case '&':
        case '~':
        case '#':
        case ' ':
        case '\t':
        case '\n':
        case '\v':
        case '\f':
        case '\r':
            return 1;
        default:
            return 0;
    }
}

static PyObject *
escape_exact_bytes(PyObject *pattern)
{
    const unsigned char *input = (const unsigned char *)PyBytes_AS_STRING(pattern);
    Py_ssize_t length = PyBytes_GET_SIZE(pattern);
    Py_ssize_t escape_count = 0;
    for (Py_ssize_t index = 0; index < length; ++index) {
        escape_count += escape_required((Py_UCS4)input[index]);
    }

    if (escape_count == 0) {
        return Py_NewRef(pattern);
    }
    if (length > PY_SSIZE_T_MAX - escape_count) {
        return PyErr_NoMemory();
    }

    PyObject *result = PyBytes_FromStringAndSize(NULL, length + escape_count);
    if (result == NULL) {
        return NULL;
    }
    char *output = PyBytes_AS_STRING(result);
    for (Py_ssize_t index = 0; index < length; ++index) {
        unsigned char character = input[index];
        if (escape_required((Py_UCS4)character)) {
            *output++ = '\\';
        }
        *output++ = (char)character;
    }
    return result;
}

static PyObject *
escape_exact_unicode(PyObject *pattern)
{
    Py_ssize_t length = PyUnicode_GET_LENGTH(pattern);
    int input_kind = PyUnicode_KIND(pattern);
    void *input_data = PyUnicode_DATA(pattern);
    Py_ssize_t escape_count = 0;
    for (Py_ssize_t index = 0; index < length; ++index) {
        escape_count += escape_required(PyUnicode_READ(input_kind, input_data, index));
    }

    if (escape_count == 0) {
        return Py_NewRef(pattern);
    }
    if (length > PY_SSIZE_T_MAX - escape_count) {
        return PyErr_NoMemory();
    }

    PyObject *result = PyUnicode_New(
        length + escape_count,
        PyUnicode_MAX_CHAR_VALUE(pattern)
    );
    if (result == NULL) {
        return NULL;
    }
    int output_kind = PyUnicode_KIND(result);
    void *output_data = PyUnicode_DATA(result);
    Py_ssize_t output_index = 0;
    for (Py_ssize_t index = 0; index < length; ++index) {
        Py_UCS4 character = PyUnicode_READ(input_kind, input_data, index);
        if (escape_required(character)) {
            PyUnicode_WRITE(output_kind, output_data, output_index++, '\\');
        }
        PyUnicode_WRITE(output_kind, output_data, output_index++, character);
    }
    return result;
}

static PyObject *
escape_stdlib_fallback(PyObject *pattern)
{
    /* Preserve dynamic ``str.translate`` overrides and the full stdlib buffer
     * coercion/error behaviour for non-exact inputs. This is intentionally
     * uncached: keeping a ``re`` module or callable in process-global extension
     * state would create interpreter-lifetime and teardown hazards. */
    PyObject *re_module = PyImport_ImportModule("re");
    if (re_module == NULL) {
        return NULL;
    }
    PyObject *escape_callable = PyObject_GetAttrString(re_module, "escape");
    Py_DECREF(re_module);
    if (escape_callable == NULL) {
        return NULL;
    }
    PyObject *result = PyObject_CallOneArg(escape_callable, pattern);
    Py_DECREF(escape_callable);
    return result;
}

PyObject *
module_escape(PyObject *Py_UNUSED(module),
              PyObject *const *args,
              Py_ssize_t nargs,
              PyObject *kwnames)
{
    Py_ssize_t keyword_count = kwnames == NULL ? 0 : PyTuple_GET_SIZE(kwnames);
    PyObject *pattern = NULL;

    if (nargs > 1) {
        PyErr_Format(PyExc_TypeError,
                     "escape() takes 1 positional argument but %zd were given",
                     nargs);
        return NULL;
    }

    for (Py_ssize_t index = 0; index < keyword_count; ++index) {
        PyObject *keyword = PyTuple_GET_ITEM(kwnames, index);
        if (!PyUnicode_Check(keyword) ||
            PyUnicode_CompareWithASCIIString(keyword, "pattern") != 0) {
            PyErr_Format(PyExc_TypeError,
                         "escape() got an unexpected keyword argument '%U'",
                         keyword);
            return NULL;
        }
        if (nargs != 0) {
            PyErr_SetString(PyExc_TypeError,
                            "escape() got multiple values for argument 'pattern'");
            return NULL;
        }
        if (pattern != NULL) {
            PyErr_SetString(PyExc_TypeError,
                            "escape() got multiple values for argument 'pattern'");
            return NULL;
        }
        pattern = args[nargs + index];
    }

    if (pattern == NULL) {
        if (nargs == 0) {
            PyErr_SetString(PyExc_TypeError,
                            "escape() missing 1 required positional argument: 'pattern'");
        } else {
            pattern = args[0];
        }
    }
    if (pattern == NULL) {
        return NULL;
    }

    if (PyUnicode_CheckExact(pattern)) {
        return escape_exact_unicode(pattern);
    }
    if (PyBytes_CheckExact(pattern)) {
        return escape_exact_bytes(pattern);
    }
    return escape_stdlib_fallback(pattern);
}

static inline Py_ssize_t
ascii_prefix_length_scalar(const char *data, Py_ssize_t max_len)
{
    Py_ssize_t offset = 0;
    while (max_len - offset >= (Py_ssize_t)sizeof(uint64_t)) {
        uint64_t word;
        memcpy(&word, data + offset, sizeof(word));
        if (word & UINT64_C(0x8080808080808080)) {
            break;
        }
        offset += (Py_ssize_t)sizeof(word);
    }
    while (offset < max_len) {
        if ((data[offset] & 0x80) != 0) {
            break;
        }
        offset += 1;
    }
    return offset;
}

#if defined(__x86_64__) && defined(__GNUC__)

static int
ascii_vector_mode_gnu(void)
{
    static ATOMIC_VAR(int) cached = ATOMIC_VAR_INIT(-1);
    int value = atomic_load_explicit(&cached, memory_order_acquire);
    if (value != -1) {
        return value;
    }

    int detected = 0;
#if defined(__has_builtin)
#  if __has_builtin(__builtin_cpu_supports)
#    define PCRE_HAVE_CPU_SUPPORTS 1
#  endif
#elif defined(__GNUC__)
#  if (__GNUC__ > 4)
#    define PCRE_HAVE_CPU_SUPPORTS 1
#  endif
#endif
#if defined(PCRE_HAVE_CPU_SUPPORTS)
    __builtin_cpu_init();
    if (__builtin_cpu_supports("avx512bw")) {
        detected = 3;
    } else if (__builtin_cpu_supports("avx2")) {
        detected = 2;
    } else if (__builtin_cpu_supports("sse2")) {
        detected = 1;
    }
#endif

    int expected = -1;
    if (!atomic_compare_exchange_strong_explicit(
            &cached,
            &expected,
            detected,
            memory_order_acq_rel,
            memory_order_acquire)) {
        detected = atomic_load_explicit(&cached, memory_order_acquire);
    }

    return detected;
}

#if defined(__GNUC__)
__attribute__((target("avx512bw")))
static Py_ssize_t
ascii_prefix_length_avx512(const char *data, Py_ssize_t max_len)
{
    Py_ssize_t offset = 0;
    const Py_ssize_t step = 64;
    while (offset + step <= max_len) {
        __m512i chunk = _mm512_loadu_si512((const void *)(data + offset));
        __mmask64 mask = _mm512_movepi8_mask(chunk);
        if (mask != 0) {
            unsigned long idx = __builtin_ctzll(mask);
            return offset + (Py_ssize_t)idx;
        }
        offset += step;
    }
    return offset + ascii_prefix_length_scalar(data + offset, max_len - offset);
}

__attribute__((target("avx2")))
static Py_ssize_t
ascii_prefix_length_avx2(const char *data, Py_ssize_t max_len)
{
    Py_ssize_t offset = 0;
    const Py_ssize_t step = 32;
    while (offset + step <= max_len) {
        __m256i chunk = _mm256_loadu_si256((const __m256i *)(data + offset));
        unsigned int mask = (unsigned int)_mm256_movemask_epi8(chunk);
        if (mask != 0) {
            unsigned int idx = __builtin_ctz(mask);
            return offset + (Py_ssize_t)idx;
        }
        offset += step;
    }
    return offset + ascii_prefix_length_scalar(data + offset, max_len - offset);
}

__attribute__((target("sse2")))
static Py_ssize_t
ascii_prefix_length_sse2(const char *data, Py_ssize_t max_len)
{
    Py_ssize_t offset = 0;
    const Py_ssize_t step = 16;
    while (offset + step <= max_len) {
        __m128i chunk = _mm_loadu_si128((const __m128i *)(data + offset));
        unsigned int mask = (unsigned int)_mm_movemask_epi8(chunk);
        if (mask != 0) {
            unsigned int idx = __builtin_ctz(mask);
            return offset + (Py_ssize_t)idx;
        }
        offset += step;
    }
    return offset + ascii_prefix_length_scalar(data + offset, max_len - offset);
}
#endif

#elif defined(_M_X64) || defined(_M_AMD64)

static int
ascii_vector_mode_msvc(void)
{
    static ATOMIC_VAR(int) cached = ATOMIC_VAR_INIT(-1);
    int value = atomic_load_explicit(&cached, memory_order_acquire);
    if (value != -1) {
        return value;
    }

    int detected = 0;
    int cpu_info[4] = {0};

    __cpuid(cpu_info, 0);
    int max_leaf = cpu_info[0];

    if (max_leaf >= 1) {
        __cpuid(cpu_info, 1);

        const int has_sse2 = (cpu_info[3] & (1 << 26)) != 0;
        if (has_sse2) {
            detected = 1;
        }

        const int has_osxsave = (cpu_info[2] & (1 << 27)) != 0;
        const int has_avx = (cpu_info[2] & (1 << 28)) != 0;

        unsigned long long xcr0 = 0;
        if (has_osxsave) {
            xcr0 = _xgetbv(0);
        }

        const unsigned long long xcr0_avx_mask = (1ull << 1) | (1ull << 2);

        if (has_osxsave && has_avx && (xcr0 & xcr0_avx_mask) == xcr0_avx_mask && max_leaf >= 7) {
            __cpuidex(cpu_info, 7, 0);

            const int has_avx2 = (cpu_info[1] & (1 << 5)) != 0;
            if (has_avx2) {
                detected = 2;
            }

            const int has_avx512f = (cpu_info[1] & (1 << 16)) != 0;
            const int has_avx512bw = (cpu_info[1] & (1 << 30)) != 0;
            const unsigned long long xcr0_avx512_mask = (1ull << 1) | (1ull << 2) | (1ull << 5) | (1ull << 6) | (1ull << 7);
            if (has_avx512f && has_avx512bw && (xcr0 & xcr0_avx512_mask) == xcr0_avx512_mask) {
                detected = 3;
            }
        }
    }

    int expected = -1;
    if (!atomic_compare_exchange_strong_explicit(
            &cached,
            &expected,
            detected,
            memory_order_acq_rel,
            memory_order_acquire)) {
        detected = atomic_load_explicit(&cached, memory_order_acquire);
    }

    return detected;
}

#endif

int
ascii_vector_mode(void)
{
#if defined(__x86_64__) && defined(__GNUC__)
    return ascii_vector_mode_gnu();
#elif defined(_M_X64) || defined(_M_AMD64)
    return ascii_vector_mode_msvc();
#else
    return 0;
#endif
}

Py_ssize_t
ascii_prefix_length(const char *data, Py_ssize_t max_len)
{
#if defined(__x86_64__) && defined(__GNUC__)
    switch (ascii_vector_mode_gnu()) {
        case 3:
            return ascii_prefix_length_avx512(data, max_len);
        case 2:
            return ascii_prefix_length_avx2(data, max_len);
        case 1:
            return ascii_prefix_length_sse2(data, max_len);
        default:
            break;
    }
#endif
    return ascii_prefix_length_scalar(data, max_len);
}

int
ensure_valid_utf8_for_bytes_subject(PatternObject *pattern,
                                    int subject_is_bytes,
                                    const char *data,
                                    Py_ssize_t length)
{
    if (!subject_is_bytes) {
        return 0;
    }

    if ((pattern->compile_options & PCRE2_UTF) == 0) {
        return 0;
    }

    if (ascii_prefix_length(data, length) == length) {
        return 0;
    }

    PyObject *utf8_check = PyUnicode_DecodeUTF8(data, length, NULL);
    if (utf8_check == NULL) {
        PyErr_Clear();
        PyErr_SetString(PcreError,
                        "bytes subject must be valid UTF-8 when pattern uses the UTF flag");
        return -1;
    }
    Py_DECREF(utf8_check);
    return 0;
}

static inline int
is_hex_digit(unsigned char value)
{
    return (value >= '0' && value <= '9') ||
           (value >= 'a' && value <= 'f') ||
           (value >= 'A' && value <= 'F');
}

static inline unsigned int
hex_value(unsigned char value)
{
    if (value >= '0' && value <= '9') {
        return (unsigned int)(value - '0');
    }
    if (value >= 'a' && value <= 'f') {
        return (unsigned int)(value - 'a' + 10);
    }
    return (unsigned int)(value - 'A' + 10);
}

static const char *
quoted_literal_end(const char *start, const char *end)
{
    while (end - start >= 2) {
        if (start[0] == '\\' && start[1] == 'E') {
            return start + 2;
        }
        ++start;
    }
    return end;
}

static uint32_t
pattern_newline(const char *start, const char *end, int *utf)
{
    uint32_t newline = PCRE2_NEWLINE_LF;
    (void)pcre2_config(PCRE2_CONFIG_NEWLINE, &newline);
    const char *directives[] = {"CR", "LF", "CRLF", "ANY", "ANYCRLF", "NUL"};
    const uint32_t values[] = {PCRE2_NEWLINE_CR, PCRE2_NEWLINE_LF,
                               PCRE2_NEWLINE_CRLF, PCRE2_NEWLINE_ANY,
                               PCRE2_NEWLINE_ANYCRLF, PCRE2_NEWLINE_NUL};
    while (end - start >= 3 && start[0] == '(' && start[1] == '*') {
        const char *close = memchr(start + 2, ')', (size_t)(end - start - 2));
        if (close == NULL) {
            break;
        }
        size_t length = (size_t)(close - start - 2);
        if ((length == 3 && memcmp(start + 2, "UTF", 3) == 0) ||
            (length == 4 && memcmp(start + 2, "UTF8", 4) == 0)) {
            *utf = 1;
        }
        for (size_t i = 0; i < sizeof(values) / sizeof(values[0]); ++i) {
            if (length == strlen(directives[i]) &&
                memcmp(start + 2, directives[i], length) == 0) {
                newline = values[i];
                break;
            }
        }
        start = close + 1;
    }
    return newline;
}

const char *
skip_extended_comment(const char *start, const char *end, uint32_t newline, int utf)
{
    for (const char *p = start; p < end; ++p) {
        unsigned char ch = (unsigned char)*p;
        if (newline == PCRE2_NEWLINE_CRLF) {
            if (ch == '\r' && end - p >= 2 && p[1] == '\n') {
                return p + 2;
            }
        } else if ((newline == PCRE2_NEWLINE_CR && ch == '\r') ||
                   (newline == PCRE2_NEWLINE_LF && ch == '\n') ||
                   (newline == PCRE2_NEWLINE_NUL && ch == '\0')) {
            return p + 1;
        } else if (newline == PCRE2_NEWLINE_ANY || newline == PCRE2_NEWLINE_ANYCRLF) {
            if (ch == '\r' || ch == '\n') {
                return p + 1;
            }
            if (newline == PCRE2_NEWLINE_ANY) {
                if (ch == '\v' || ch == '\f') {
                    return p + 1;
                }
                if (!utf && ch == 0x85) {
                    return p + 1;
                }
                if (utf && ch == 0xc2 && end - p >= 2 && (unsigned char)p[1] == 0x85) {
                    return p + 2;
                }
                if (utf && ch == 0xe2 && end - p >= 3 && (unsigned char)p[1] == 0x80 &&
                    ((unsigned char)p[2] == 0xa8 || (unsigned char)p[2] == 0xa9)) {
                    return p + 3;
                }
            }
        }
    }
    return end;
}

/* A string callout keeps its data opaque to the pattern scanner. */
static const char *
string_callout_end(const char *start, const char *end)
{
    if (end - start >= 4 && start[1] == '?' && start[2] == 'C' &&
        start[3] != '\0' && strchr("`'\"^%#${", start[3]) != NULL) {
        char delimiter = start[3] == '{' ? '}' : start[3];
        const char *p = start + 4;
        while ((p = memchr(p, delimiter, (size_t)(end - p))) != NULL) {
            ++p;
            if (p < end && *p == ')') {
                return p + 1;
            }
            if (p == end || *p != delimiter) {
                break;
            }
            ++p;
        }
    }

    return NULL;
}

static const char *
verb_label_start(const char *start, const char *end)
{
    if (end - start < 3 || start[1] != '*') {
        return NULL;
    }

    const char *label_verbs[] = {"", "MARK", "ACCEPT", "F", "FAIL",
                                 "COMMIT", "PRUNE", "SKIP", "THEN"};
    for (size_t i = 0; i < sizeof(label_verbs) / sizeof(label_verbs[0]); ++i) {
        size_t length = strlen(label_verbs[i]);
        if ((size_t)(end - start) > length + 2 && start[length + 2] == ':' &&
            memcmp(start + 2, label_verbs[i], length) == 0) {
            return start + length + 3;
        }
    }
    return NULL;
}

static const char *
posix_class_end(const char *start, const char *end)
{
    if (end - start < 2 || (start[1] != ':' && start[1] != '.' && start[1] != '=')) {
        return NULL;
    }
    char delimiter = start[1];
    for (const char *p = start + 2; end - p >= 2; ++p) {
        if (p[0] == '\\' && (p[1] == ']' || p[1] == '\\')) {
            ++p;
        } else if (p[0] == ']' || (p[0] == '[' && p[1] == delimiter)) {
            break;
        } else if (p[0] == delimiter && p[1] == ']') {
            return p + 2;
        }
    }
    return NULL;
}

/* Return the closing ) or : of a recognized option setting. */
static const char *
extended_option_setting(const char *start, const char *end, int *extended)
{
    const char *p = start;
    int next = *extended;
    int unset = 0;
    int set_extended = 0;
    int unset_extended = 0;

    if (p < end && *p == '^') {
        next = 0;
        ++p;
    }
    while (p < end && *p != '\0' && strchr("aimnrsxJU-", *p) != NULL) {
        if (*p == '-') {
            unset = 1;
        } else if (*p == 'a' && p + 1 < end &&
                   p[1] != '\0' && strchr("DPSTW", p[1]) != NULL) {
            ++p;
        } else if (*p == 'x') {
            int mode = 1;
            if (p + 1 < end && p[1] == 'x') {
                mode = 2;
                ++p;
            }
            if (unset) {
                unset_extended = 1;
            } else if (mode > set_extended) {
                set_extended = mode;
            }
        }
        ++p;
    }

    if (p == start || p == end || (*p != ')' && *p != ':')) {
        return NULL;
    }
    if (unset_extended) {
        next = 0;
    } else if (set_extended) {
        next = set_extended;
    }
    *extended = next;
    return p;
}

PyObject *
module_translate_unicode_escapes(PyObject *Py_UNUSED(module), PyObject *args)
{
    PyObject *arg;
    uint32_t options = PCRE2_UTF;
    if (!PyArg_ParseTuple(args, "O|I:translate_unicode_escapes", &arg, &options)) {
        return NULL;
    }
    if (!PyUnicode_Check(arg)) {
        PyErr_SetString(PyExc_TypeError, "pattern must be str");
        return NULL;
    }

    Py_ssize_t byte_length = 0;
    const char *src = PyUnicode_AsUTF8AndSize(arg, &byte_length);
    if (src == NULL) {
        return NULL;
    }

    if (byte_length < 2 || (options & PCRE2_LITERAL) != 0 ||
        memchr(src, '\\', (size_t)byte_length) == NULL) {
        return Py_NewRef(arg);
    }

    /* A group can open at most one scope per input byte. Store its previous
     * extended mode after the output buffer, in the same allocation. */
    if (byte_length > (PY_SSIZE_T_MAX - 1) / 3) {
        PyErr_SetString(PyExc_OverflowError, "pattern too large to translate");
        return NULL;
    }
    Py_ssize_t capacity = (byte_length * 2) + 1;
    char *buffer = PyMem_Malloc((size_t)(capacity + byte_length));
    if (buffer == NULL) {
        PyErr_NoMemory();
        return NULL;
    }

    const char *p = src;
    const char *end = src + byte_length;
    char *out = buffer;
    int modified = 0;
    char *scopes = buffer + capacity;
    Py_ssize_t depth = 0;
    int utf = (options & (PCRE2_UTF | PCRE2_MATCH_INVALID_UTF)) != 0;
    uint32_t newline = pattern_newline(src, end, &utf);
    int extended = (options & PCRE2_EXTENDED_MORE) ? 2 :
                   (options & PCRE2_EXTENDED) ? 1 : 0;
    /* 0 means outside a class, 1 just opened, 2 after ^, and 3 in the body. */
    int class_state = 0;
    Py_ssize_t class_depth = 0;
    int perl_class = 0;
    int verb_name = 0;
    int nested_classes = 0;
#ifdef PCRE2_ALT_EXTENDED_CLASS
    nested_classes = (options & PCRE2_ALT_EXTENDED_CLASS) != 0;
#endif

    while (p < end) {
        const char *copy_through = NULL;
        if (verb_name && *p == ')') {
            verb_name = 0;
        } else if (class_state == 0 && extended && *p == '#') {
            copy_through = skip_extended_comment(p + 1, end, newline, utf);
        } else if (!verb_name && class_state == 0 && *p == '(') {
            const char *label = verb_label_start(p, end);
            if (label != NULL) {
                if ((options & PCRE2_ALT_VERBNAMES) != 0) {
                    verb_name = 1;
                    copy_through = label;
                } else {
                    const char *close = memchr(label, ')', (size_t)(end - label));
                    copy_through = close == NULL ? end : close + 1;
                }
            } else if (end - p >= 3 && p[1] == '?' && p[2] == '#') {
                const char *close = memchr(p + 3, ')', (size_t)(end - p - 3));
                copy_through = close == NULL ? end : close + 1;
            } else if ((copy_through = string_callout_end(p, end)) == NULL) {
                if (end - p >= 3 && p[1] == '?' && p[2] == '[') {
                    perl_class = 1;
                }
                int new_extended = extended;
                const char *option_end = (end - p >= 3 && p[1] == '?') ?
                                         extended_option_setting(p + 2, end, &new_extended) :
                                         NULL;
                if (option_end == NULL || *option_end == ':') {
                    scopes[depth++] = (char)extended;
                }
                extended = new_extended;
                if (option_end != NULL) {
                    copy_through = option_end + 1;
                }
            }
        } else if (!verb_name && class_state == 0 && *p == ')' && depth > 0) {
            extended = scopes[--depth];
        } else if (!verb_name && class_state == 0 && *p == '[') {
            class_state = perl_class ? 3 : 1;
            class_depth = 1;
        } else if (class_state != 0 && *p != '\\') {
            if (*p == '[' && (copy_through = posix_class_end(p, end)) != NULL) {
                class_state = 3;
            } else if (*p == '[' &&
                       (perl_class ? class_depth == 1 : nested_classes)) {
                /* Perl set expressions can nest ordinary classes only. */
                ++class_depth;
                class_state = 1;
            } else if (*p == ']' && (class_state == 3 ||
                       (options & PCRE2_ALLOW_EMPTY_CLASS) != 0)) {
                if (--class_depth == 0) {
                    class_state = 0;
                    perl_class = 0;
                } else {
                    class_state = 3;
                }
            } else if (class_state == 1 && *p == '^') {
                class_state = 2;
            } else if (!((extended == 2 || perl_class) && (*p == ' ' || *p == '\t'))) {
                class_state = 3;
            }
        }

        if (copy_through != NULL) {
            size_t length = (size_t)(copy_through - p);
            memcpy(out, p, length);
            out += length;
            p = copy_through;
            continue;
        }

        if (*p == '\\') {
            const char *run_end = p;
            while (run_end < end && *run_end == '\\') {
                ++run_end;
            }
            size_t slash_count = (size_t)(run_end - p);
            if ((slash_count & 1u) != 0 && run_end < end && *run_end == 'Q') {
                const char *quote_end = quoted_literal_end(run_end + 1, end);
                int empty_quote = quote_end - run_end == 3 && run_end[1] == '\\' &&
                                  run_end[2] == 'E';
                if (class_state != 0 && (!empty_quote || slash_count > 1)) {
                    class_state = 3;
                }
                size_t length = (size_t)(quote_end - p);
                memcpy(out, p, length);
                out += length;
                p = quote_end;
                continue;
            }
            if (class_state != 0 && (slash_count > 1 || run_end == end || *run_end != 'E')) {
                class_state = 3;
            }
            if ((slash_count & 1u) != 0 && run_end < end &&
                (*run_end == 'u' || *run_end == 'U')) {
                int is_upper = (*run_end == 'U');
                int hex_len = is_upper ? 8 : 4;
                size_t remaining = (size_t)(end - run_end);
                if (remaining >= 1u + (size_t)hex_len) {
                    unsigned int codepoint = 0;
                    int valid = 1;
                    for (int offset = 0; offset < hex_len; ++offset) {
                        unsigned char digit = (unsigned char)run_end[1 + offset];
                        if (!is_hex_digit(digit)) {
                            valid = 0;
                            break;
                        }
                        codepoint = (codepoint << 4) | hex_value(digit);
                    }
                    if (valid) {
                        if (codepoint > 0x10FFFFu) {
                            /* PyErr_Format does not support the dynamic
                             * `%.*s` precision specifier (it raises
                             * SystemError), so copy the digits out first. */
                            char hex_digits[9];
                            memcpy(hex_digits, run_end + 1, (size_t)hex_len);
                            hex_digits[hex_len] = '\0';
                            PyMem_Free(buffer);
                            PyErr_Format(
                                PcreError,
                                "Unicode escape \\%c%s exceeds 0x10FFFF",
                                *run_end,
                                hex_digits
                            );
                            return NULL;
                        }

                        if (slash_count > 1) {
                            memcpy(out, p, slash_count - 1);
                            out += slash_count - 1;
                        }
                        if ((options & PCRE2_ALT_BSUX) != 0) {
                            /* ALT_BSUX treats braced hex escapes literally.
                             * Octal spelling preserves one atom in any context. */
                            char octal_escape[sizeof("\\o{4177777}")];
                            PyOS_snprintf(octal_escape, sizeof(octal_escape), "\\o{%o}", codepoint);
                            size_t length = strlen(octal_escape);
                            memcpy(out, octal_escape, length);
                            out += length;
                        } else {
                            *out++ = '\\';
                            *out++ = 'x';
                            *out++ = '{';
                            memcpy(out, run_end + 1, (size_t)hex_len);
                            out += hex_len;
                            *out++ = '}';
                        }
                        p = run_end + 1 + hex_len;
                        modified = 1;
                        continue;
                    }
                }
            }
            /* An escaped character is never a class or option delimiter. */
            const char *escape_end = run_end;
            if ((slash_count & 1u) != 0 && escape_end < end) {
                ++escape_end;
                if (*run_end == 'c' && escape_end < end) {
                    ++escape_end;
                }
            }
            size_t length = (size_t)(escape_end - p);
            memcpy(out, p, length);
            out += length;
            p = escape_end;
            continue;
        }

        *out++ = *p++;
    }

    if (!modified) {
        PyMem_Free(buffer);
        return Py_NewRef(arg);
    }

    Py_ssize_t result_length = out - buffer;
    PyObject *result = PyUnicode_DecodeUTF8(buffer, result_length, "strict");
    PyMem_Free(buffer);
    return result;
}

PyObject *
module_cpu_ascii_vector_mode(PyObject *Py_UNUSED(module), PyObject *Py_UNUSED(args))
{
#if (defined(__x86_64__) && defined(__GNUC__)) || defined(_M_X64) || defined(_M_AMD64)
    return PyLong_FromLong(ascii_vector_mode());
#else
    return PyLong_FromLong(0);
#endif
}
