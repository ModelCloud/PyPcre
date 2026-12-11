# SPDX-FileCopyrightText: 2025 ModelCloud.ai
# SPDX-FileCopyrightText: 2025 qubitium@modelcloud.ai
# SPDX-License-Identifier: Apache-2.0
# Contact: qubitium@modelcloud.ai, x.com/qubitium

import inspect
import re
import sys
from array import array
from enum import IntFlag

import pcre
import pcre_ext_c
import pytest
from pcre import Flag


BACKEND = pcre_ext_c


def test_purge_aliases_clear_cache():
    assert pcre.purge is pcre.clear_cache


def test_prefixmatch_aliases_match():
    assert pcre.match is pcre.prefixmatch
    assert "prefixmatch" in pcre.__all__

    module_match = pcre.prefixmatch(r"ab", "abcd")
    assert module_match is not None
    assert module_match.span() == re.match(r"ab", "abcd").span()

    compiled = pcre.compile(r"ab")
    pattern_match = compiled.prefixmatch("zab", pos=1)
    assert pattern_match is not None
    assert pattern_match.span() == re.compile(r"ab").match("zab", 1).span()


def test_error_aliases_and_escape():
    assert pcre.error is pcre.PcreError
    assert pcre.PatternError is pcre.PcreError
    assert issubclass(pcre.Flag, IntFlag)
    assert not hasattr(pcre, "RegexFlag")
    assert hasattr(pcre.Flag, "CASELESS")
    assert not hasattr(pcre, "PCRE2_CASELESS")
    assert not hasattr(pcre, "PCRE2_UTF")
    assert int(pcre.Flag.CASELESS) == getattr(BACKEND, "PCRE2_CASELESS")
    assert int(pcre.Flag.UTF) == getattr(BACKEND, "PCRE2_UTF")
    assert (pcre.Flag.CASELESS | pcre.Flag.UTF) == (
            getattr(BACKEND, "PCRE2_CASELESS") | getattr(BACKEND, "PCRE2_UTF")
    )
    assert pcre.escape("a+b") == re.escape("a+b")
    assert pcre.escape(b"a+b") == re.escape(b"a+b")


def test_stdlib_style_flag_aliases():
    assert pcre.NOFLAG == 0
    assert pcre.IGNORECASE == pcre.Flag.CASELESS
    assert pcre.I == pcre.Flag.CASELESS
    assert pcre.MULTILINE == pcre.Flag.MULTILINE
    assert pcre.M == pcre.Flag.MULTILINE
    assert pcre.DOTALL == pcre.Flag.DOTALL
    assert pcre.S == pcre.Flag.DOTALL
    assert pcre.VERBOSE == pcre.Flag.EXTENDED
    assert pcre.X == pcre.Flag.EXTENDED
    ascii_alias = pcre.Flag.NO_UCP
    assert pcre.ASCII == ascii_alias
    assert pcre.A == ascii_alias
    assert pcre.UNICODE == 0
    assert pcre.U == 0
    assert pcre.TEMPLATE == 0
    assert pcre.T == 0


def test_specific_compile_error_exposes_dedicated_exception():
    with pytest.raises(pcre.PcreErrorMissingClosingParenthesis) as info:
        pcre.compile("(")

    exc = info.value
    assert isinstance(exc, pcre.PcreError)
    assert exc.macro == "PCRE2_ERROR_MISSING_CLOSING_PARENTHESIS"
    expected = getattr(BACKEND, "PCRE2_ERROR_MISSING_CLOSING_PARENTHESIS")
    assert exc.code == expected
    assert exc.error_code is pcre.PcreErrorCode.MISSING_CLOSING_PARENTHESIS


def test_error_classes_and_enum_are_reexported():
    assert hasattr(pcre, "PcreErrorJitStacklimit")
    assert issubclass(pcre.PcreErrorJitStacklimit, pcre.PcreError)
    assert pcre.PcreErrorCode.JIT_STACKLIMIT.value == getattr(BACKEND, "PCRE2_ERROR_JIT_STACKLIMIT")


def test_compile_accepts_stdlib_regex_flags():
    compiled = pcre.compile(r"pattern", flags=re.RegexFlag.IGNORECASE | re.RegexFlag.DOTALL)
    assert isinstance(compiled, pcre.Pattern)
    assert compiled.flags & Flag.CASELESS
    assert compiled.flags & Flag.DOTALL

    combo = pcre.compile(r"pattern", flags=[Flag.CASELESS, re.RegexFlag.MULTILINE])
    assert isinstance(combo, pcre.Pattern)
    assert combo.flags & Flag.CASELESS
    assert combo.flags & Flag.MULTILINE


def test_compile_accepts_noop_stdlib_regex_flags():
    compiled = pcre.compile(r"pattern", flags=re.RegexFlag.UNICODE)
    assert isinstance(compiled, pcre.Pattern)
    assert compiled.flags & Flag.UTF
    assert compiled.flags & Flag.UCP


def test_compile_rejects_incompatible_stdlib_regex_flags():
    with pytest.raises(ValueError):
        pcre.compile(r"pattern", flags=re.RegexFlag.DEBUG)

    with pytest.raises(ValueError):
        pcre.compile(r"pattern", flags=[re.RegexFlag.IGNORECASE, re.RegexFlag.ASCII])


def test_split_matches_stdlib_for_common_pattern():
    pattern = r"[,;]"
    text = "spam,ham;eggs"
    assert pcre.split(pattern, text) == re.split(pattern, text)


def test_split_bytes_matches_stdlib():
    pattern = br"[:,]"
    data = b"foo:bar,baz"
    assert pcre.split(pattern, data) == re.split(pattern, data)


def test_module_sub_behaves_like_re_for_named_groups():
    pattern = r"(?P<word>\w+)"
    replacement = r"<\g<word>>"
    text = "alpha beta"
    assert pcre.sub(pattern, replacement, text) == re.sub(pattern, replacement, text)


def test_module_subn_bytes_equivalence():
    pattern = br"(?P<byte>\w)"
    replacement = br"<\g<byte>>"
    data = b"ab"
    assert pcre.sub(pattern, replacement, data) == re.sub(pattern, replacement, data)
    assert pcre.subn(pattern, replacement, data, count=1) == re.subn(pattern, replacement, data, count=1)


def test_subn_returns_result_and_count():
    result, count = pcre.subn(r"a", "-", "banana", count=2)
    expected, expected_count = re.subn(r"a", "-", "banana", count=2)
    assert result == expected
    assert count == expected_count


def test_sub_callable_receives_match_and_returns_value():
    pattern = pcre.compile(r"(\w+)")

    def repl(match: pcre.Match) -> str:
        return match.group(0).upper()

    assert pattern.sub(repl, "hello world") == "HELLO WORLD"


def test_sub_bytes_literal_and_callable():
    pattern = pcre.compile(br"(\w)")
    assert pattern.sub(br"[\1]", b"ab") == b"[a][b]"

    def repl(match: pcre.Match) -> bytes:
        return match.group(0).upper()

    assert pattern.sub(repl, b"ab") == b"AB"


def test_pattern_subn_matches_stdlib():
    pattern = pcre.compile(r"(\w+)")
    control = re.compile(r"(\w+)")
    assert pattern.subn("-", "hello", count=True) == control.subn("-", "hello", 1)


def test_pattern_groups_matches_re():
    pattern = pcre.compile(r"(a)(?P<word>b)")
    control = re.compile(r"(a)(?P<word>b)")
    assert pattern.groups == control.groups


def test_pattern_groups_updates_after_dynamic_match():
    pattern = pcre.compile(r"(a)(b)?")
    assert pattern.groups == 2
    pattern.search("ab")
    assert pattern.groups == 2


def test_pattern_groups_handles_patterns_without_captures():
    assert pcre.compile(r"literal").groups == 0
    assert pcre.compile(br"literal").groups == 0


def test_split_includes_captures():
    compiled = pcre.compile(r"(-)")
    control = re.compile(r"(-)")
    assert compiled.split("a-b-c") == control.split("a-b-c")


def test_split_respects_maxsplit():
    assert pcre.split(r"-", "a-b-c", maxsplit=1) == re.split(r"-", "a-b-c", maxsplit=1)


def test_negative_split_and_sub_counts_match_stdlib():
    pattern = pcre.compile(r"-")
    control = re.compile(r"-")
    assert pattern.split("a-b-c", -1) == control.split("a-b-c", -1)

    pattern = pcre.compile(r"a")
    control = re.compile(r"a")
    assert pattern.subn("x", "aaa", -1) == control.subn("x", "aaa", -1)


def test_zero_length_pattern_substitution():
    assert pcre.sub(r"", "-", "ab") == re.sub(r"", "-", "ab")


@pytest.fixture(params=[Flag.NO_JIT, Flag.JIT], ids=["no_jit", "jit"])
def empty_match_flags(request):
    if request.param == Flag.JIT:
        try:
            pcre.compile("jit-capability-probe", Flag.JIT)
        except pcre.PcreError:
            pytest.skip("PCRE2 JIT support unavailable on this platform")
    return request.param


@pytest.mark.parametrize("encode", [str, str.encode])
def test_alt_circumflex_matches_empty_final_line(encode, empty_match_flags):
    subject, replacement = encode("x\n"), encode(">")
    for source, flags in [(encode("^"), Flag.MULTILINE), (encode("(?m)^"), Flag(0))]:
        reference = re.compile(source, re.MULTILINE)
        default = pcre.compile(source, flags | empty_match_flags)
        opted_in = pcre.compile(source, flags | empty_match_flags | Flag.ALT_CIRCUMFLEX)

        assert default.sub(replacement, subject) == encode(">x\n")
        assert opted_in.sub(replacement, subject) == reference.sub(replacement, subject)
        assert opted_in.split(subject) == reference.split(subject)
        assert [m.span() for m in opted_in.finditer(subject)] == [(0, 0), (2, 2)]


@pytest.mark.parametrize(
    ("pattern_text", "subject"),
    [
        (r".*?", "ab"),
        (r"a*?", "aéa"),
        (r"(?:(?=a)|a)", "ba"),
        (br".*?", b"ab"),
    ],
)
def test_empty_match_iteration_matches_stdlib(pattern_text, subject, empty_match_flags):
    control = re.compile(pattern_text)
    pattern = pcre.compile(pattern_text, flags=empty_match_flags)

    expected_matches = [(match.group(0), match.span()) for match in control.finditer(subject)]
    actual_matches = [(match.group(0), match.span()) for match in pattern.finditer(subject)]
    assert actual_matches == expected_matches
    assert pattern.findall(subject) == control.findall(subject)
    assert pattern.split(subject) == control.split(subject)


def test_empty_match_at_endpos_matches_stdlib(empty_match_flags):
    control = re.compile(r"")
    pattern = pcre.compile(r"", flags=empty_match_flags)

    for pos, endpos in [(0, 0), (0, 1), (1, 1), (1, 2)]:
        expected = [(match.group(0), match.span()) for match in control.finditer("ab", pos, endpos)]
        actual = [
            (match.group(0), match.span())
            for match in pattern.finditer("ab", pos=pos, endpos=endpos)
        ]
        assert actual == expected
        assert pattern.findall("ab", pos=pos, endpos=endpos) == control.findall(
            "ab", pos, endpos
        )


@pytest.mark.parametrize("method", ["match", "search", "fullmatch"])
def test_negative_pos_and_endpos_match_stdlib(method):
    control = re.compile(r"a")
    pattern = pcre.compile(r"a")

    expected = getattr(control, method)("ba", -1)
    actual = getattr(pattern, method)("ba", pos=-1)
    assert (actual.span() if actual else None) == (expected.span() if expected else None)

    expected = getattr(control, method)("ba", 0, -1)
    actual = getattr(pattern, method)("ba", pos=0, endpos=-1)
    assert (actual.span() if actual else None) == (expected.span() if expected else None)


def test_reversed_find_range_matches_stdlib():
    control = re.compile(r"")
    pattern = pcre.compile(r"")

    assert list(pattern.finditer("ab", pos=2, endpos=1)) == list(
        control.finditer("ab", 2, 1)
    )
    assert pattern.findall("ab", pos=2, endpos=1) == control.findall("ab", 2, 1)


@pytest.mark.parametrize(
    ("pattern_text", "subject"),
    [
        (r"(a)?", "ba"),
        (r"(a)|(b)", "ab"),
        (br"(a)?", b"ba"),
        (br"(a)|(b)", b"ab"),
    ],
)
def test_findall_unmatched_groups_match_stdlib(pattern_text, subject):
    assert pcre.compile(pattern_text).findall(subject) == re.compile(pattern_text).findall(subject)


@pytest.mark.parametrize("replacement", ["é", "😀", "λ-$-\\\\"])
def test_sub_non_ascii_replacement_on_ascii_subject(replacement):
    pattern = pcre.compile(r"a")
    assert pattern.sub(replacement, "a a") == re.compile(r"a").sub(replacement, "a a")


def test_invalid_group_reference_raises():
    with pytest.raises(pcre.PcreError):
        pcre.sub(r"(a)", r"\2", "aaa")


def test_replacement_type_mismatch_raises():
    with pytest.raises(TypeError):
        pcre.sub(r"a", 123, "aaa")

    with pytest.raises(TypeError):
        pcre.sub(br"a", "x", b"aaa")


def test_callable_must_return_matching_type():
    def bad_repl(match: pcre.Match):
        return 42

    pattern = pcre.compile(r"a")
    with pytest.raises(TypeError):
        pattern.sub(bad_repl, "aaa")


def test_sub_bytes_requires_bytes_replacement():
    with pytest.raises(TypeError):
        pcre.sub(br"a", b"x", "text")


def test_callable_return_type_checked_for_bytes():
    pattern = pcre.compile(br"a")

    def bad(match: pcre.Match) -> str:
        return "str"

    with pytest.raises(TypeError):
        pattern.sub(bad, b"aaa")


def test_split_count_parameter_accepts_bool():
    assert pcre.split(r"-", "a-b-c", maxsplit=True) == re.split(r"-", "a-b-c", maxsplit=True)


def test_split_count_invalid_type_raises():
    with pytest.raises(TypeError):
        pcre.split(r"-", "a-b", maxsplit=1.5)


def test_match_attributes_align_with_re():
    pattern = pcre.compile(r"(a)(?P<word>b)")
    match = pattern.search("xaby", pos=1, endpos=4)
    assert isinstance(match, pcre.Match)
    assert match.re is pattern
    assert match.string == "xaby"
    assert match.pos == 1
    assert match.endpos == 4
    assert match.lastindex == 2
    assert match.lastgroup == "word"
    assert match.regs == ((1, 3), (1, 2), (2, 3))
    assert match.expand(r"<\1-\g<word>>") == "<a-b>"


@pytest.mark.parametrize("flags", [0, Flag.NO_JIT])
def test_match_accepts_index_protocol_for_capture_selection(flags):
    class Capture:
        def __index__(self):
            return 1

    capture = Capture()
    source = r"(a)(?P<optional>b)?"
    expected = re.match(source, "a")
    match = pcre.match(source, "a", flags)
    assert match[capture] == expected[capture]
    assert match.group(capture, "optional") == expected.group(capture, "optional")
    assert match.start(capture) == expected.start(capture)
    assert match.end(capture) == expected.end(capture)
    assert match.span(capture) == expected.span(capture)


def test_match_out_of_range_capture_selectors_raise_index_error():
    class Capture:
        def __index__(self):
            return 10 ** 30

    match = pcre.match(r"(a)", "a")
    for capture in [Capture(), 10 ** 30, -(10 ** 30)]:
        with pytest.raises(IndexError):
            match.group(capture)


@pytest.mark.parametrize("encode", [str, str.encode])
def test_match_group_keys_use_pattern_mapping_equality(encode, empty_match_flags):
    class Name(str):
        def __hash__(self):
            return hash(self.casefold())

        def __eq__(self, other):
            if not isinstance(other, str):
                return NotImplemented
            return self.casefold() == other.casefold()

    key = Name("OPTIONAL")
    source = encode(r"a(?P<optional>b)?")
    pattern = pcre.compile(source, empty_match_flags)
    assert pattern.groupindex[key] == 1

    for subject in (encode("a"), encode("ab")):
        expected = re.fullmatch(source, subject)
        match = pattern.fullmatch(subject)
        assert match[key] == expected[key]
        assert match.group(key) == expected.group(key)
        assert match.start(key) == expected.start(key)
        assert match.end(key) == expected.end(key)
        assert match.span(key) == expected.span(key)

    duplicate = pcre.compile(
        encode(r"(?J)(?<optional>a)|(?<optional>b)|c"),
        empty_match_flags,
    )
    assert duplicate.fullmatch(encode("b"))[key] == encode("b")
    assert duplicate.fullmatch(encode("c"))[key] is None


@pytest.mark.parametrize("encode", [str, str.encode])
def test_branch_reset_duplicate_names_follow_occurrence_order(encode, empty_match_flags):
    pattern = pcre.compile(
        encode(r"(?J)(?|(x)(?<name>a)|(?<name>b))"), empty_match_flags
    )
    subject = encode("xa")
    match = pattern.fullmatch(subject)
    assert match.groups() == (encode("x"), encode("a"))
    assert match["name"] == encode("a")
    assert match.span("name") == (1, 2)
    assert match.groupdict() == {"name": encode("a")}
    template = encode(r"\g<name>")
    assert match.expand(template) == pattern.sub(template, subject) == encode("a")


@pytest.mark.parametrize("encode", [str, str.encode])
@pytest.mark.parametrize(
    "source",
    [r"(?<outer>(a)(b)(*ACCEPT))", r"(?=(?<outer>(a)(b)(*ACCEPT)))ab"],
    ids=["match", "assertion"],
)
def test_accept_reports_implicitly_closed_captures(encode, source, empty_match_flags):
    pattern = pcre.compile(encode(source), empty_match_flags)
    match = pattern.fullmatch(encode("ab"))

    assert match is not None
    assert match.groups() == (encode("ab"), encode("a"), encode("b"))
    assert match.group("outer") == encode("ab")
    assert match.span("outer") == (0, 2)
    assert match.regs == ((0, 2), (0, 2), (0, 1), (1, 2))


def test_match_attributes_bytes():
    pattern = pcre.compile(br"(a)(b)")
    match = pattern.search(b"zzabzz", pos=2)
    assert isinstance(match, pcre.Match)
    assert match.re is pattern
    assert match.string == b"zzabzz"
    assert match.pos == 2
    assert match.endpos == len(b"zzabzz")
    assert match.lastgroup is None
    assert match.regs == ((2, 4), (2, 3), (3, 4))
    assert match.expand(br"[\1\2]") == b"[ab]"


@pytest.mark.parametrize("method", ["match", "search", "fullmatch", "finditer"])
def test_contiguous_memoryview_match_retains_subject(method):
    subject = memoryview(bytearray(b"abc")).cast("B", shape=[1, 3])
    source = br"a(?P<middle>b)c"
    compiled = pcre.compile(source)
    expected = getattr(re.compile(source), method)(subject, 0, 3)
    matches = (
        getattr(compiled, method)(subject, 0, 3),
        getattr(pcre, method)(source, subject),
    )
    if method == "finditer":
        expected = next(expected)
        matches = tuple(next(iterator) for iterator in matches)
    assert expected.string is subject
    subject[0, 1] = ord("x")
    for match in matches:
        assert match.string is subject
        assert match.group("middle") == b"b"
        assert match.regs == expected.regs
        assert match.endpos == 3


def test_memoryview_findall_and_noncontiguous_views():
    source = br"a(b)c"
    subject = memoryview(b"a-b-c-")
    assert pcre.findall(source, subject) == []
    assert pcre.findall(source, subject[::2]) == [b"b"]
    assert pcre.search(source, subject[::2]).group() == b"abc"


@pytest.mark.parametrize("method", ["match", "search", "fullmatch", "findall", "finditer"])
def test_out_of_range_negative_endpos_raises_before_clamping(method):
    class IndexBound:
        def __index__(self):
            return -sys.maxsize - 2

    compiled = pcre.compile("")
    expected = re.compile("")
    for endpos in (-sys.maxsize - 2, IndexBound()):
        with pytest.raises(OverflowError):
            getattr(expected, method)("abc", endpos=endpos)
        with pytest.raises(OverflowError):
            getattr(compiled, method)("abc", endpos=endpos)
    result = getattr(compiled, method)("abc", endpos=-sys.maxsize - 1)
    if method == "finditer":
        result = list(result)
    assert result


def test_pattern_methods_accept_positional_pos_like_re():
    text = "abcabc"
    expected_pattern = re.compile("b")

    search = pcre.compile("b").search(text, 2)
    expected_search = expected_pattern.search(text, 2)
    assert (search.span(), search.pos) == (expected_search.span(), expected_search.pos)

    match = pcre.compile("c").match(text, 2)
    expected_match = re.compile("c").match(text, 2)
    assert (match.span(), match.pos) == (expected_match.span(), expected_match.pos)

    fullmatch = pcre.compile("a+").fullmatch("xaax", 1, 3)
    expected_fullmatch = re.compile("a+").fullmatch("xaax", 1, 3)
    assert fullmatch.span() == expected_fullmatch.span()

    finditer = [m.span() for m in pcre.compile("b").finditer(text, 1)]
    assert finditer == [m.span() for m in re.compile("b").finditer(text, 1)]

    findall = pcre.compile("(b)").findall(text, 4)
    assert findall == re.compile("(b)").findall(text, 4)

    endpos_search = pcre.compile("b").search(text, 0, 3)
    assert endpos_search.span() == re.compile("b").search(text, 0, 3).span()


def test_search_falls_back_to_slice_with_offset_tracking():
    class _MinimalRawMatch:
        def __init__(self, span):
            self._span = span

        def group(self, *indices):
            if not indices or indices == (0,):
                return "b"
            raise IndexError(indices)

        def groups(self, default=None):
            return ()

        def groupdict(self, default=None):
            return {}

        def start(self, group=0):
            return self._span[0] if group == 0 else -1

        def end(self, group=0):
            return self._span[1] if group == 0 else -1

        def span(self, group=0):
            return (self.start(group), self.end(group))

        def expand(self, template):
            return "b"

    class _MinimalBackend:
        # Deliberately lacks re-style pos/endpos/options support.
        pattern = "b"
        groupindex = {}
        flags = 0
        capture_count = 0
        jit = False

        @staticmethod
        def search(subject):
            index = subject.find("b")
            if index < 0:
                return None
            return _MinimalRawMatch((index, index + 1))

    pattern = pcre.Pattern(_MinimalBackend())
    no_hit = pattern.search("acac", 1)
    assert no_hit is None

    hit = pattern.search("acacbx", 2)
    assert hit is not None
    assert hit.span() == (4, 5)
    assert hit.start() == 4
    assert hit.end() == 5
    assert hit.group() == "b"
    assert hit.regs == ((4, 5),)
    assert hit.pos == 2
    assert hit.string == "acacbx"
    assert hit.re is pattern


def _signature_fingerprint(func):
    signature = inspect.signature(func)
    return tuple((param.name, param.kind, param.default) for param in signature.parameters.values())


def test_stdlib_function_signatures_align_with_pcre():
    stdlib_functions = {
        name: getattr(re, name)
        for name in dir(re)
        if not name.startswith("_") and inspect.isroutine(getattr(re, name))
    }

    for name, std_callable in stdlib_functions.items():
        pcre_callable = getattr(pcre, name, None)
        assert pcre_callable is not None, f"pcre is missing stdlib helper {name!r}"
        assert inspect.isroutine(pcre_callable), f"pcre.{name} should be a function"

        std_sig = _signature_fingerprint(std_callable)
        pcre_sig = _signature_fingerprint(pcre_callable)
        assert (
            pcre_sig == std_sig
        ), f"Signature mismatch for {name!r}: pcre{pcre_sig!r} != re{std_sig!r}"


@pytest.mark.parametrize("method", ["search", "match", "fullmatch", "findall", "finditer"])
def test_match_bounds_accept_index_protocol(method):
    class Bound:
        def __init__(self, index):
            self.index = index

        def __index__(self):
            return self.index

    patterns = pcre.compile("."), re.compile(".")
    results = []
    for pattern in patterns:
        result = getattr(pattern, method)("éxy", Bound(1), Bound(2))
        if method == "finditer":
            result = [match.span() for match in result]
        elif method != "findall":
            result = result.span()
        results.append(result)
    assert results[0] == results[1]


def test_multibyte_contiguous_buffer_subject_uses_byte_offsets():
    from array import array

    subject = array("H", [65, 66])
    raw = subject.tobytes()
    pattern = pcre.compile(rb"[AB]")
    expected = re.compile(rb"[AB]")
    assert pattern.search(subject).span() == expected.search(raw).span()
    assert pattern.findall(subject) == expected.findall(raw)
    assert [m.span() for m in pattern.finditer(subject)] == [
        m.span() for m in expected.finditer(raw)
    ]
    assert pattern.split(subject) == expected.split(raw)
    assert pattern.subn(b"!", subject) == expected.subn(b"!", raw)


@pytest.mark.parametrize("subject", ["aba", b"aba"])
def test_callback_none_is_an_empty_replacement(subject):
    assert pcre.subn(subject[:1], lambda _: None, subject) == (subject[1:2], 2)


@pytest.mark.parametrize("base", [bytes, bytearray])
@pytest.mark.parametrize("wire", [b"literal", rb"[\1]", rb"\g<1>:\1:\0"])
def test_binary_templates_use_the_stored_bytes(base, wire):
    class Template(base):
        def __bytes__(self):
            return b"other"

    template = Template(wire)
    reference = re.compile(rb"(a)")
    pattern = pcre.compile(rb"(a)")
    subject = b"a a"
    assert pattern.search(subject).expand(template) == reference.search(subject).expand(wire)
    assert pattern.sub(template, subject) == reference.sub(wire, subject)
    assert pattern.subn(template, subject, count=1) == reference.subn(wire, subject, count=1)


@pytest.mark.parametrize(
    "template", [memoryview(rb"[\1]"), memoryview(rb"[!\!1!]")[::2]]
)
def test_binary_templates_still_accept_buffer_views(template):
    pattern = pcre.compile(rb"(a)")
    assert pattern.search(b"a").expand(template) == b"[a]"
    assert pattern.sub(template, b"a a") == b"[a] [a]"


def test_bytes_callback_accepts_buffer_replacement_and_snapshots_subject():
    from array import array

    subject = bytearray(b"a b a")

    def replacement(match):
        assert match.group() == b"a"
        subject[2:3] = b"X"
        return array("B", b"_")

    assert pcre.subn(b"a", replacement, subject) == (b"_ b _", 2)
    assert subject == b"a X a"


@pytest.mark.parametrize("kind", ["bytearray", "view", "readonly", "array"])
@pytest.mark.parametrize("entry", ["module", "pattern"])
@pytest.mark.parametrize("method", ["sub", "subn"])
def test_binary_substitution_callbacks_preserve_subject_identity(kind, entry, method):
    source = bytearray(b"a b a") if kind != "array" else array("B", b"a b a")
    subject = source
    if kind == "view":
        subject = memoryview(source)
    elif kind == "readonly":
        subject = memoryview(source).toreadonly()
    seen = []

    def replacement(match):
        assert isinstance(match, pcre.Match)
        assert match.string is subject
        assert match.expand(rb"\g<word>") == b"a"
        seen.append(match)
        source[2] = ord("x")
        source[4] = ord("z")
        return b"_"

    expression = rb"(?P<word>a)"
    if entry == "module":
        result = getattr(pcre, method)(expression, replacement, subject)
    else:
        result = getattr(pcre.compile(expression), method)(replacement, subject)
    assert result == ((b"_ b _", 2) if method == "subn" else b"_ b _")
    assert [match.group() for match in seen] == [b"a", b"a"]
    assert bytes(source) == b"a x z"


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 688 buffer hook")
@pytest.mark.parametrize(
    "entry, method", [
        ("module", "search"), ("pattern", "finditer"),
        ("raw_module", "search"), ("raw_pattern", "finditer"),
        ("parallel", "search"), ("module", "split"), ("pattern", "subn"),
    ],
)
def test_simple_buffer_subject_export(entry, method, monkeypatch):
    class Subject:
        def __init__(self):
            self.requests = []
            self.released = 0

        def __buffer__(self, flags):
            self.requests.append(flags)
            if flags != 0:
                raise BufferError("this exporter supports simple bytes only")
            return memoryview(b"aba")

        def __release_buffer__(self, view):
            self.released += 1

    subject = Subject()
    if entry == "parallel":
        from pcre import pcre as core

        monkeypatch.setattr(core, "get_auto_threshold", lambda: 1)
        pattern = pcre.compile(b"b")
        pattern.enable_auto_threads()
        match, = pattern.parallel_map([subject])
        assert match.string is subject and match.span() == (1, 2)
        assert subject.requests == [0, 0]
        assert subject.released == 2
        return
    if method == "split":
        assert pcre.split(b"b", subject) == [b"a", b"a"]
    elif method == "subn":
        def replace(match):
            assert match.string is subject
            return b"_"
        assert pcre.compile(b"b").subn(replace, subject) == (b"a_a", 1)
    else:
        entries = {
            "module": lambda: pcre.search(b"b", subject),
            "pattern": lambda: next(pcre.compile(b"b").finditer(subject)),
            "raw_module": lambda: BACKEND.search(b"b", subject, jit=False),
            "raw_pattern": lambda: next(BACKEND.compile(b"b", jit=False).finditer(subject)),
        }
        match = entries[entry]()
        assert match.string is subject and match.span() == (1, 2)
        assert match.group() == b"b"
    assert subject.requests == [0]
    assert subject.released == 1


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 688 buffer hook")
def test_structured_buffer_subject_remains_supported():
    class Subject:
        def __init__(self):
            self.released = 0

        def __buffer__(self, flags):
            if flags == 0:
                raise BufferError("this exporter requires structured flags")
            return memoryview(b"abc")

        def __release_buffer__(self, view):
            self.released += 1

    subject = Subject()
    assert pcre.search(b"b", subject).group() == b"b"
    assert subject.released == 1


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 688 buffer hook")
@pytest.mark.parametrize("operation", ["substitution", "callback", "expand"])
def test_simple_buffer_replacement_export(operation):
    class Replacement:
        def __init__(self):
            self.requests = []
            self.released = 0

        def __buffer__(self, flags):
            self.requests.append(flags)
            if flags != 0:
                raise BufferError("this exporter supports simple bytes only")
            return memoryview(b"_")

        def __release_buffer__(self, view):
            self.released += 1

    replacement = Replacement()
    pattern = pcre.compile(b"a")
    if operation == "substitution":
        assert pattern.sub(replacement, b"a") == b"_"
    elif operation == "callback":
        assert pcre.sub(b"a", lambda _: replacement, b"a") == b"_"
    else:
        assert pattern.search(b"a").expand(replacement) == b"_"
    assert replacement.requests == [0]
    assert replacement.released == 1


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 688 buffer hook")
def test_strided_replacement_uses_first_successful_export():
    class Replacement:
        def __init__(self):
            self.exports = 0
            self.released = 0

        def __buffer__(self, flags):
            if flags == 0:
                raise BufferError("this exporter requires structured flags")
            self.exports += 1
            return memoryview(b"_!" if self.exports == 1 else b"?!")[::2]

        def __release_buffer__(self, view):
            self.released += 1

    replacement = Replacement()
    assert pcre.sub(b"a", replacement, b"a") == b"_"
    assert replacement.exports == replacement.released == 1


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 688 buffer hook")
@pytest.mark.parametrize("method", ["split", "sub", "subn"])
def test_binary_subject_reads_one_export(method):
    class Subject:
        def __init__(self):
            self.requests = 0

        def __buffer__(self, flags):
            self.requests += 1
            return memoryview(b"a-b" if self.requests == 1 else b"other")

    subject = Subject()
    if method == "split":
        assert pcre.split(b"-", subject) == [b"a", b"b"]
    elif method == "sub":
        assert pcre.sub(b"-", b"_", subject) == b"a_b"
    else:
        def replace(match):
            assert match.string is subject
            return b"_"
        assert pcre.subn(b"-", replace, subject) == (b"a_b", 1)
    assert subject.requests == 1


@pytest.mark.skipif(sys.version_info < (3, 12), reason="PEP 688 buffer hook")
@pytest.mark.parametrize("method", ["callback", "sub", "subn", "expand"])
def test_binary_replacement_reads_one_export(method):
    class Replacement:
        def __init__(self):
            self.requests = 0

        def __buffer__(self, flags):
            self.requests += 1
            return memoryview(rb"\g<0>X" if self.requests == 1 else b"?")

    replacement = Replacement()
    pattern = pcre.compile(rb"a(?P<optional>b)?")
    if method == "callback":
        def callback(match):
            assert match["optional"] is None
            return replacement

        assert pattern.subn(callback, b"a") == (rb"\g<0>X", 1)
    elif method == "expand":
        assert pattern.fullmatch(b"a").expand(replacement) == b"aX"
    elif method == "sub":
        assert pattern.sub(replacement, b"a") == b"aX"
    else:
        assert pattern.subn(replacement, b"a") == (b"aX", 1)
    assert replacement.requests == 1


@pytest.mark.parametrize("subject_type", [str, bytes])
def test_replacement_uses_the_base_subject_contents(subject_type):
    encode = str if subject_type is str else str.encode

    class Subject(subject_type):
        def __getitem__(self, key):
            return encode("override")

        def __len__(self):
            return 0

    subject = Subject(encode("ba!"))
    source = encode("(a)")

    def replacement(match):
        assert match.string is subject
        return encode("X")

    assert pcre.subn(source, replacement, subject) == re.subn(source, replacement, subject)
    assert pcre.compile(source).sub(encode("X"), subject, count=9) == encode("bX!")
    assert pcre.compile(source).split(subject, maxsplit=-1) == [encode("ba!")]


def test_empty_pattern_split_uses_builtin_subject_content():
    class Text(str):
        def __iter__(self):
            return iter(["unexpected"])

    class Binary(bytes):
        def __getitem__(self, key):
            return b"unexpected"

    for pattern, subject in [("", Text("aé")), (b"", Binary(b"ab"))]:
        expected = re.split(pattern, subject)
        assert pcre.split(pattern, subject) == expected
        assert pcre.compile(pattern).split(subject) == expected


@pytest.mark.parametrize("subject", ["aaaaa", b"aaaaa"])
@pytest.mark.parametrize("count", [-1, 0, 1, 2, 3])
def test_literal_subn_counts_nonoverlapping_matches(subject, count):
    source = subject[:2]
    replacement = subject[:1]
    assert pcre.subn(source, replacement, subject, count) == re.subn(
        source, replacement, subject, count=count
    )


@pytest.mark.parametrize("source,subject", [
    (r"(?P<outer>(?P<inner>a)*)", "aaa"),
    (rb"(?P<outer>(?P<inner>a)*)", b"aaa"),
])
@pytest.mark.parametrize("method", ["search", "match", "fullmatch"])
def test_bounded_jit_lastindex_matches_interpreter(source, subject, method):
    try:
        pattern = pcre.compile(source, Flag.JIT)
    except pcre.PcreErrorJitBadoption:
        pytest.skip("PCRE2 JIT unavailable")

    match = getattr(pattern, method)(subject, 0, 1)
    expected = getattr(re.compile(source), method)(subject, 0, 1)
    assert (match.regs, match.lastindex, match.lastgroup) == (
        expected.regs, expected.lastindex, expected.lastgroup
    )


def test_unicode_capture_spans_inside_and_outside_iterator_match():
    source = r"(?<=(é))(?P<word>\w)(?=(🙂))|(ö)"
    subject = "éa🙂 ö\néb🙂 ö"
    actual = list(pcre.finditer(source, subject))
    expected = list(re.finditer(source, subject))
    assert [m.regs for m in actual] == [m.regs for m in expected]
    assert [m.span("word") for m in actual] == [m.span("word") for m in expected]


@pytest.mark.parametrize("never, enabling, inline, error", [
    (Flag.NEVER_UTF, Flag.UTF, "(*UTF)", pcre.PcreErrorUtfIsDisabled),
    (Flag.NEVER_UCP, Flag.UCP, "(*UCP)", pcre.PcreErrorUcpIsDisabled),
])
def test_never_unicode_flag_disables_only_the_implicit_default(never, enabling, inline, error):
    assert pcre.compile("x", never).fullmatch("x") is not None
    with pytest.raises(error):
        pcre.compile("x", never | enabling)
    with pytest.raises(error):
        pcre.compile(inline + "x", never)


def test_never_utf_text_requires_ascii_subjects():
    pattern = pcre.compile(".", Flag.NEVER_UTF)
    assert pattern.findall("xy") == ["x", "y"]
    with pytest.raises(pcre.PcreErrorUtfIsDisabled):
        pattern.findall("é")
    assert pcre.compile(b".", Flag.NEVER_UTF).findall(b"\xc3\xa9") == [
        b"\xc3", b"\xa9"
    ]


@pytest.mark.parametrize("method", ["sub", "subn"])
@pytest.mark.parametrize("source", ["a", "."])
@pytest.mark.parametrize("count", [-(10**25), 10**25])
def test_substitution_counts_must_fit_platform_index(method, source, count):
    compiled = pcre.compile(source)
    for subject in ("", "a"):
        with pytest.raises(OverflowError):
            getattr(compiled, method)("X", subject, count=count)
        with pytest.raises(OverflowError):
            getattr(pcre, method)(source, lambda match: "X", subject, count=count)


@pytest.mark.parametrize("source, subject", [("a", b"abc"), (b"a", "abc")])
def test_negative_split_limit_still_validates_the_subject(source, subject):
    with pytest.raises(TypeError):
        pcre.compile(source).split(subject, -1)
    with pytest.raises(TypeError):
        pcre.split(source, subject, maxsplit=-1)


def test_literal_split_rejects_out_of_range_negative_limit():
    with pytest.raises(OverflowError):
        pcre.split("a", "abc", maxsplit=-(10**25))


@pytest.mark.parametrize("source", ["x", "(x)", "(x)(y)", "[x]", "(?P<x>x)"])
def test_negative_split_validates_unicode_subject_on_all_paths(source):
    plain = "é!"
    invalid = b"ab\x80".decode("ascii", errors="surrogateescape")
    compiled = pcre.compile(source)
    for split in (
        lambda value: pcre.split(source, value, maxsplit=-1),
        lambda value: compiled.split(value, maxsplit=-1),
        lambda value: compiled._pattern.split(value, maxsplit=-1),
    ):
        assert split(plain) == [plain]
        with pytest.raises(UnicodeEncodeError):
            split(invalid)


def test_negative_split_respects_utf_mode_for_binary_subjects():
    source, flags = b"[x]", Flag.UTF
    compiled = pcre.compile(source, flags)
    for split in (
        lambda value: pcre.split(source, value, maxsplit=-1, flags=flags),
        lambda value: compiled.split(value, maxsplit=-1),
        lambda value: compiled._pattern.split(value, maxsplit=-1),
    ):
        assert split("é".encode()) == ["é".encode()]
        with pytest.raises(pcre.PcreError, match="valid UTF-8"):
            split(b"\xff")


@pytest.mark.parametrize("binary", [False, True])
def test_general_templates_resolve_duplicate_group_names(binary):
    source = r"(?J:(?P<word>a)|(?P<word>b))"
    template = r"\g<word>\n[\g<1>][\g<word>]"
    subject = "b"
    expected = "b\n[][b]"
    if binary:
        source, template, subject, expected = (
            value.encode() for value in (source, template, subject, expected)
        )
    compiled = pcre.compile(source)
    match = compiled.fullmatch(subject)
    assert match.expand(template) == expected
    assert compiled.sub(template, subject) == expected
    for count in (0, 1, 9):
        assert compiled.subn(template, subject, count) == (expected, 1)


def test_groupdict_keeps_unmatched_unique_names_and_reports_unknown_names():
    compiled = pcre.compile("".join(f"(?P<field{i}>a)?" for i in range(128)))
    match = compiled.fullmatch("")
    assert match.groupdict(default="missing") == dict.fromkeys(compiled.groupindex, "missing")
    assert match.group("field127") is None
    assert match.span("field127") == (-1, -1)
    with pytest.raises(IndexError):
        match.group("unknown")


def test_native_expand_uses_native_capture_count_for_general_templates():
    match = pcre_ext_c.compile("(a)").fullmatch("a")
    assert match.expand(r"\n\1") == "\na"
