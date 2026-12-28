"""Splitting a skill into sections and rendering a capped or single-section load."""

from __future__ import annotations

import itertools

import pytest

from pinky_daemon.skill_sections import (
    effective_skill_load_cap,
    full_text,
    render_default,
    render_section,
    split_sections,
    validate_skill_load_cap,
)
from tests.skill_sections_support import (
    EXAMPLE,
    FENCED_SAFETY,
    FIXTURES,
    INLINE_CODE,
    LONG,
    SAFETY,
    assert_partial,
    stamp,
    stamped_output,
    today_output,
)

INTRO = "Intro.\n"


def sec(heading: str, size: int, level: str = "##") -> str:
    """One section of exactly ``size`` characters, starting with its heading line."""
    head = f"{level} {heading}\n"
    assert size > len(head) + 1
    return head + "x" * (size - len(head) - 1) + "\n"


def headings(text: str) -> list[str]:
    return [s.heading for s in split_sections(text)[1:]]


def notice(name, served, text, cap, not_shown, extra=""):
    reason = f"cap {cap}" if cap else "marked sections"
    return (
        f"[Partial load: {served} of {len(text)} characters ({reason}). "
        f"Not shown: sections {not_shown}. Read one with load_skill(\"{name}\", "
        f"section=\"<number or heading>\"), or section=\"all\" for the full text.{extra}]{stamp(text)}"
    )


# ── Splitting ──────────────────────────────────────────────────────────────

ROUND_TRIP = {
    "backtick fence": ("# A\n```\n# x\n## y\n```\n## B\n", ["A", "B"]),
    "tilde fence": ("# A\n~~~\n# x\n## y\n~~~\n## B\n", ["A", "B"]),
    "longer fence not closed by shorter": ("# A\n````\n```\n# x\n````\n## B\n", ["A", "B"]),
    "other fence char does not close": ("# A\n~~~\n```\n# x\n~~~\n## B\n", ["A", "B"]),
    "closing line with text does not close": (
        "# A\n```\n``` more\n# x\n```\n## B\n", ["A", "B"],
    ),
    "indented fence opens": ("# A\n      ```\n# x\n      ```\n## B\n", ["A", "B"]),
    "two backticks are not a fence": ("# A\n``\n# B\n", ["A", "B"]),
    "one backtick in info string": ("# A\n```lang `x\n# B\n", ["A", "B"]),
    "tilde info permits backticks": ("# A\n~~~`x`\n# x\n~~~\n# B\n", ["A", "B"]),
    "unclosed fence runs to the end": ("# A\n```\n## x\n# y\n", ["A"]),
    "crlf": ("Intro\r\n# A\r\nbody\r\n## B\r\nmore\r\n", ["A", "B"]),
    "lone cr": ("# A\rbody\r## B\r", ["A", "B"]),
    "mixed endings": ("# A\r\nx\n## B\ry\r\n", ["A", "B"]),
    "0-3 spaces and 4 spaces": (
        "   # Three\n    # Four\n  ## Two\n# One\n", ["Three", "Two", "One"],
    ),
    "hash tag is not a heading": ("#tag\n# Real\n#another\n##also\n", ["Real"]),
    "tab after hash is not a heading": ("#\tTab\n# Real\n", ["Real"]),
    "empty heading line is not a heading": ("# \n#\n# Real\n", ["Real"]),
    "closing hashes": ("# Title ##\n## C#\n## Both # ##\n", ["Title", "C#", "Both #"]),
    "deeper headings stay inside": ("# A\n### Deep\n#### Deeper\n## B\n###### six\n", ["A", "B"]),
    "no trailing newline": ("# A\nbody", ["A"]),
    "empty": ("", []),
    "no heading": ("just text\nmore text\n", []),
}


@pytest.mark.parametrize("case", sorted(ROUND_TRIP))
def test_split_round_trips_and_finds_headings(case):
    text, expected = ROUND_TRIP[case]
    sections = split_sections(text)
    assert "".join(s.text for s in sections) == text
    assert headings(text) == expected
    assert [s.number for s in sections] == list(range(len(sections)))


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_split_round_trips_fixture_skills(name):
    directive = FIXTURES[name][1]
    assert "".join(s.text for s in split_sections(directive)) == directive


def test_crlf_sections_keep_their_line_endings():
    sections = split_sections("Intro\r\n# A\r\nbody\r\n## B\r\nmore\r\n")
    assert [s.text for s in sections] == ["Intro\r\n", "# A\r\nbody\r\n", "## B\r\nmore\r\n"]


def test_deeper_heading_lines_are_part_of_their_section():
    sections = split_sections("# A\n### Deep\ntext\n## B\n")
    assert sections[1].text == "# A\n### Deep\ntext\n"
    assert sections[2].text == "## B\n"


def test_fenced_heading_lines_are_part_of_their_section():
    text = "# A\n```\n# x\n```\n## B\n"
    assert split_sections(text)[1].text == "# A\n```\n# x\n```\n"


@pytest.mark.parametrize(
    "line,heading,always",
    [
        ("## Rules [always]", "Rules [always]", True),
        ("## Rules [always] ##", "Rules [always]", True),
        ("# Never do this [always]", "Never do this [always]", True),
        ("## Rules [Always]", "Rules [Always]", False),
        ("## Rules[always]", "Rules[always]", False),
        ("## [always]", "[always]", False),
        ("## Rules [always] extra", "Rules [always] extra", False),
    ],
)
def test_always_marker(line, heading, always):
    section = split_sections(f"{line}\nbody\n")[1]
    assert (section.heading, section.always) == (heading, always)


def test_section_zero_listed_only_with_text():
    assert split_sections("Intro\n# A\n")[0].listed
    assert not split_sections("\n \n# A\n")[0].listed
    assert not split_sections("# A\n")[0].listed
    assert split_sections("# A\n")[0].text == ""


# ── Default (capped) output ────────────────────────────────────────────────
# Partial-load fixtures use sections of about 1000 characters, so the hidden
# part is larger than the notice and contents list a partial load adds.


def test_partial_exact_format():
    s1, s2, s3 = sec("One", 1000), sec("Two", 1000), sec("Three", 1000)
    s4 = sec("Four [always]", 1000)
    text = INTRO + s1 + s2 + s3 + s4
    assert len(text) == 4007
    expected = (
        "# Skill: demo\nDemo description\n\n"
        + notice("demo", 2007, text, None, "2-3")
        + "\n\nContents:\n"
        "0. (intro) - 7 characters - shown\n"
        "1. One - 1000 characters - shown\n"
        "2. Two - 1000 characters\n"
        "3. Three - 1000 characters\n"
        "4. Four [always] - 1000 characters - shown\n\n"
        + INTRO + s1 + "[Not shown: sections 2-3]\n" + s4
    )
    out = render_default("demo", "Demo description", text, 2010)
    assert out == expected
    assert_partial(out, "demo", "Demo description", text)


def test_partial_without_description_follows_todays_header_rule():
    text = INTRO + sec("One", 1000) + sec("Two", 1000) + sec("Three", 1000)
    out = render_default("demo", "", text, 2000)
    assert out.startswith("# Skill: demo\n\n[Partial load: ")
    assert out.isascii()
    assert_partial(out, "demo", "", text)


def test_contiguous_fill_up_to_the_cap():
    s = [sec(f"S{k}", 1000) for k in range(1, 5)]
    text = INTRO + "".join(s)
    out = render_default("demo", "", text, 3010)
    assert notice("demo", 3007, text, 3010, "4") in out
    assert out.endswith(INTRO + s[0] + s[1] + s[2] + "[Not shown: sections 4]\n")
    assert_partial(out, "demo", "", text)


def test_fill_stops_at_first_section_that_does_not_fit():
    s1, s2, s3 = sec("One", 1000), sec("Big", 3000), sec("Small", 500)
    text = INTRO + s1 + s2 + s3
    out = render_default("demo", "", text, 2000)
    # Section 3 alone would fit, but the first part stays contiguous.
    assert s3 not in out
    assert notice("demo", 1007, text, 2000, "2-3") in out
    assert out.endswith(INTRO + s1 + "[Not shown: sections 2-3]\n")
    assert_partial(out, "demo", "", text)


def test_section_one_over_the_cap_is_shown_whole():
    s1, s2 = sec("Big", 5000), sec("Small", 1000)
    text = INTRO + s1 + s2
    out = render_default("demo", "", text, 2000)
    assert s1 in out
    assert notice(
        "demo", 5007, text, 2000, "2",
        " Section 1 is longer than the cap and is shown whole.",
    ) in out
    assert out.endswith(INTRO + s1 + "[Not shown: sections 2]\n")
    assert_partial(out, "demo", "", text)


def test_always_section_at_the_end_is_served_with_gap_lines():
    s = [sec("One", 1000), sec("Two", 1000), sec("Three", 1000), sec("Four", 1000)]
    rules = sec("Rules [always]", 1000)
    text = INTRO + "".join(s) + rules
    out = render_default("demo", "", text, 2010)
    assert rules in out
    assert out.endswith(
        INTRO + s[0] + "[Not shown: sections 2-4]\n" + rules
    )
    assert "5. Rules [always] - 1000 characters - shown" in out
    assert_partial(out, "demo", "", text)


def test_marked_sections_never_fill_even_below_the_cap():
    first = sec("One", 500)
    before, middle, last = [sec(f"Keep {i} [always]", 500) for i in range(3)]
    text = INTRO + first + before + sec("Two", 800) + middle + sec("Three", 800) + last
    out = render_default("demo", "", text, 200_000)
    assert out.endswith(
        INTRO + first + before + "[Not shown: sections 3]\n"
        + middle + "[Not shown: sections 5]\n" + last
    )
    assert_partial(out, "demo", "", text)
    for cap in (2000, len(text) - 1, len(text), len(text) + 1):
        assert render_default("demo", "", text, cap) == out


def test_only_section_one_is_marked():
    rules, s2, s3 = sec("Rules [always]", 5000), sec("Two", 1900), sec("Three", 1000)
    text = INTRO + rules + s2 + s3
    out = render_default("demo", "", text, 2000)
    assert out.endswith(INTRO + rules + "[Not shown: sections 2-3]\n")
    assert out == render_default("demo", "", text, 200_000)
    assert_partial(out, "demo", "", text)


def test_several_gaps_and_ranges():
    s = [sec(f"S{k}", 1000) for k in range(1, 8)]
    s[3] = sec("S4 [always]", 1000)
    text = INTRO + "".join(s)
    out = render_default("demo", "", text, 2000)
    assert notice("demo", 2007, text, None, "2-3, 5-7") in out
    assert out.endswith(
        INTRO + s[0] + "[Not shown: sections 2-3]\n" + s[3] + "[Not shown: sections 5-7]\n"
    )
    assert_partial(out, "demo", "", text)


def test_unlisted_intro_is_not_in_contents():
    s = [sec("A", 1000), sec("B", 1000), sec("C", 1000)]
    text = "\n" + "".join(s)
    out = render_default("demo", "", text, 2000)
    contents = out.split("Contents:\n", 1)[1].split("\n\n", 1)[0]
    assert contents.splitlines() == [
        "1. A - 1000 characters - shown",
        "2. B - 1000 characters",
        "3. C - 1000 characters",
    ]
    assert out.endswith("\n\n" + "\n" + s[0] + "[Not shown: sections 2-3]\n")
    assert_partial(out, "demo", "", text)


@pytest.mark.parametrize("cap", [0, -5])
def test_cap_zero_or_below_is_todays_output(cap):
    assert render_default("demo", "desc", LONG, cap) == today_output("demo", "desc", LONG)


def test_total_within_cap_is_stamped_whole():
    text = INTRO + sec("One", 1000) + sec("Two", 1000)
    for cap in (len(text), len(text) + 1):
        assert render_default("demo", "d", text, cap) == stamped_output("demo", "d", text)
    cap = len(text) - 1
    out = render_default("demo", "d", text, cap)
    assert notice("demo", 1007, text, cap, "2") in out
    assert out.endswith(INTRO + sec("One", 1000) + "[Not shown: sections 2]\n")
    assert_partial(out, "demo", "d", text)


@pytest.mark.parametrize(
    "text",
    ["# Only [always]\n" + "x" * 5000, "x" * 5000, "# Only\n" + "x" * 5000,
     "Intro\n" + "x" * 5000 + "\n## Only\nmore\n",
     "# A\n```\n## inside\n```\n" + "x" * 5000],
)
def test_fewer_than_two_headings_is_stamped_whole(text):
    assert render_default("demo", "d", text, 100) == stamped_output("demo", "d", text)


def test_served_set_of_every_section_is_stamped_whole():
    for first in ("One", "One [always]"):
        text = INTRO + sec(first, 100) + sec("Rules [always]", 300)
        assert render_default("demo", "d", text, 200) == stamped_output("demo", "d", text)


def test_just_over_the_cap_with_a_small_hidden_part_is_stamped_whole():
    # 7 + 10000 + 9900 = 19907 fits the cap; only the 200-character tail would
    # be hidden, which is less than the notice and contents list would add.
    text = INTRO + sec("Main", 10_000) + sec("More", 9_900) + sec("Tail", 200)
    assert len(text) == 20_107
    assert render_default("demo", "d", text, 20_000) == stamped_output("demo", "d", text)
    # With a larger hidden tail the partial load is shorter, so it is used.
    text = INTRO + sec("Main", 10_000) + sec("More", 9_900) + sec("Tail", 2_000)
    assert_partial(render_default("demo", "d", text, 20_000), "demo", "d", text)


def test_partial_as_long_as_the_whole_skill_is_stamped_whole():
    s1 = sec("One", 2000)

    def skill(hidden):
        """The skill with a hidden section 2 of ``hidden`` characters, and its partial load."""
        text = INTRO + s1 + sec("Two", hidden)
        partial = (
            "# Skill: demo\n\n"
            + notice("demo", 2007, text, 2050, "2")
            + "\n\nContents:\n"
            "0. (intro) - 7 characters - shown\n"
            "1. One - 2000 characters - shown\n"
            f"2. Two - {hidden} characters\n\n"
            + INTRO + s1 + "[Not shown: sections 2]\n"
        )
        return text, partial

    # From 100 to 999 hidden characters the partial load keeps one length, so
    # exactly one size makes it as long as the whole skill.
    equal = [
        hidden for hidden in range(100, 1000)
        if len(skill(hidden)[1]) == len(stamped_output("demo", "", skill(hidden)[0]))
    ]
    assert len(equal) == 1 and 100 < equal[0] < 999
    for hidden in (equal[0] - 1, equal[0]):  # Longer than, then as long as the whole skill.
        text, _ = skill(hidden)
        assert render_default("demo", "", text, 2050) == stamped_output("demo", "", text)
    text, partial = skill(equal[0] + 1)  # One character shorter: the partial load.
    assert render_default("demo", "", text, 2050) == partial
    assert_partial(partial, "demo", "", text)


def _generated_skills():
    """(name, description, directive) over small and large sections and [always] marks."""
    sizes = (40, 150, 600, 2500)
    for intro in ("", INTRO):
        for count in (2, 3, 4):
            for combo in itertools.product(sizes, repeat=count):
                for always in sorted({0, 2, count}):  # 0 = no section marked.
                    parts = [
                        sec(f"S{k}" + (" [always]" if k == always else ""), size)
                        for k, size in enumerate(combo, 1)
                    ]
                    yield "demo", "d", intro + "".join(parts)
    for name, (description, directive) in FIXTURES.items():
        yield name, description, directive


def test_default_load_is_stamped_whole_or_shorter():
    partial = 0
    longer = []
    for name, description, directive in _generated_skills():
        assert render_default(name, description, directive, 0) == today_output(name, description, directive)
        whole = stamped_output(name, description, directive)
        for cap in (1, 100, 300, 1000, 2000, 5000, 20_000, len(directive) - 1):
            out = render_default(name, description, directive, cap)
            if out == whole:
                continue
            if len(out) < len(whole):
                partial += 1
            else:
                longer.append((name, len(directive), cap, len(out) - len(whole)))
    assert not longer, f"{len(longer)} loads longer than the whole skill, e.g. {longer[:3]}"
    assert partial  # The grid also has real partial loads.


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_closed_fence_with_a_marked_heading_loads_whole(fence):
    first = f"# Start\n{fence}\n## Example [always]\n{fence}\n"
    second = sec("Middle", 800)
    text = first + second + sec("Tail", 3000)
    assert not any(s.always for s in split_sections(text))
    assert render_default("demo", "", text, 2000) == stamped_output("demo", "", text)
    assert render_default("demo", "", text, len(text)) == stamped_output("demo", "", text)


@pytest.mark.parametrize("cap", [2000, 200_000])
def test_inline_code_keeps_the_following_marked_section(cap):
    out = render_default("demo", "", INLINE_CODE, cap)
    assert_partial(out, "demo", "", INLINE_CODE)
    assert f"3. Safety [always] - {len(SAFETY)} characters - shown" in out
    assert out.endswith("# Start [always]\n[Not shown: sections 2]\n" + SAFETY)
    assert render_section("demo", "", INLINE_CODE, "Safety [always]") == (
        f"# Skill: demo - section 3 of 3: Safety [always]{stamp(INLINE_CODE)}\n\n" + SAFETY
    )


def test_inline_code_keeps_unmarked_sections_separate_above_cap():
    first = "# Start\n```example```\n"
    text = first + sec("Tail", 3000)
    assert render_default("demo", "", text, 2000).endswith(first + "[Not shown: sections 2]\n")


@pytest.mark.parametrize("cap", [2000, 200_000])
def test_marked_heading_immediately_after_indented_fence_closer_is_visible(cap):
    text = EXAMPLE + "```\n    ```\n" + SAFETY
    assert render_default("demo", "", text, cap).endswith(SAFETY)


@pytest.mark.parametrize("cap", [2000, 200_000])
@pytest.mark.parametrize("case", FENCED_SAFETY)
def test_missed_marked_heading_loads_whole(cap, case):
    text = FENCED_SAFETY[case]
    assert render_default("demo", "", text, cap) == stamped_output("demo", "", text)


def test_only_raw_marked_headings_trigger_the_fallback():
    text = EXAMPLE + "```\r\nplain [always]\r### Deep [always]\n## Other [Always]\n"
    out = render_default("demo", "", text, 200_000)
    assert out.endswith("# Start [always]\n[Not shown: sections 2]\n")
    text += "   # Start [always] ###  \r"
    assert render_default("demo", "", text, 200_000) == stamped_output("demo", "", text)


def test_digest_covers_the_original_directive_including_hidden_text():
    text = "Intro ✅\r\n# Start [always]\r\n" + sec("Hidden", 3000)
    edited = text.replace("x", "y", 1)
    out = render_default("demo", "description", text, 2000)
    assert_partial(out, "demo", "description", text)
    for section in ("0", "1", "Hidden", "all"):
        first = render_section("other", "", text, section).splitlines()[0]
        assert first.endswith(stamp(text))
    assert stamp(edited) != stamp(text)
    assert render_default("demo", "description", edited, 2000) == out.replace(stamp(text), stamp(edited))


def test_full_text_is_todays_output():
    for name, (description, directive) in FIXTURES.items():
        assert full_text(name, description, directive) == today_output(name, description, directive)
    assert full_text("demo", None, "body") == today_output("demo", None, "body")


# ── The section argument ───────────────────────────────────────────────────

S1, S2, S3 = sec("Setup", 100), sec("Usage", 100), sec("Rules [always]", 100)
DOC = INTRO + S1 + S2 + S3
CONTENTS = (
    "Contents:\n"
    "0. (intro) - 7 characters\n"
    "1. Setup - 100 characters\n"
    "2. Usage - 100 characters\n"
    "3. Rules [always] - 100 characters"
)


def test_section_by_number():
    assert render_section("demo", "d", DOC, "2") == (
        f"# Skill: demo - section 2 of 3: Usage{stamp(DOC)}\n\n" + S2
    )
    assert render_section("demo", "d", DOC, "0") == (
        f"# Skill: demo - section 0 of 3: (intro){stamp(DOC)}\n\n" + INTRO
    )


def test_section_by_heading():
    assert render_section("demo", "d", DOC, "Usage") == render_section("demo", "d", DOC, "2")
    assert render_section("demo", "d", DOC, "  Usage \n") == render_section("demo", "d", DOC, "2")


def test_section_by_heading_with_always_marker():
    assert render_section("demo", "d", DOC, "Rules [always]") == (
        f"# Skill: demo - section 3 of 3: Rules [always]{stamp(DOC)}\n\n" + S3
    )
    assert render_section("demo", "d", DOC, "Rules").startswith("Section 'Rules' not found")


def test_heading_match_is_case_sensitive():
    assert render_section("demo", "d", DOC, "usage") == (
        f"Section 'usage' not found in 'demo'.{stamp(DOC)}\n\n" + CONTENTS
    )


def test_not_found_lists_contents():
    assert render_section("demo", "d", DOC, "Nope") == (
        f"Section 'Nope' not found in 'demo'.{stamp(DOC)}\n\n" + CONTENTS
    )


@pytest.mark.parametrize("arg", ["4", "99", "00004", "9" * 5000])
def test_number_out_of_range_is_not_found(arg):
    assert render_section("demo", "d", DOC, arg) == (
        f"Section '{arg}' not found in 'demo'.{stamp(DOC)}\n\n" + CONTENTS
    )


def test_section_zero_only_when_listed():
    text = S1 + S2
    assert render_section("demo", "d", text, "0").startswith("Section '0' not found in 'demo'.")


def test_duplicate_heading_is_refused():
    text = INTRO + sec("Notes", 100) + sec("Other", 100) + sec("Notes", 100)
    assert render_section("demo", "d", text, "Notes") == (
        f"Heading 'Notes' appears 2 times in 'demo'; use its number: 1, 3.{stamp(text)}"
    )
    assert render_section("demo", "d", text, "3").startswith(
        f"# Skill: demo - section 3 of 3: Notes{stamp(text)}\n\n"
    )


@pytest.mark.parametrize("arg", ["all", " all "])
def test_section_all_is_stamped_whole(arg):
    assert render_section("demo", "d", LONG, arg) == stamped_output("demo", "d", LONG)


def test_section_text_is_whole_whatever_its_size():
    big = sec("Huge", 50_000)
    text = INTRO + sec("One", 100) + big
    assert render_section("demo", "", text, "2") == f"# Skill: demo - section 2 of 2: Huge{stamp(text)}\n\n" + big


# ── Cap values ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [0, 2000, 20000, 200000])
def test_valid_caps(value):
    assert validate_skill_load_cap(value) == value
    assert effective_skill_load_cap(value) == value


@pytest.mark.parametrize(
    "value", [1, 1999, 200001, -1, True, False, "x", "2000", 2000.0, None, [2000]]
)
def test_invalid_caps(value):
    with pytest.raises(ValueError, match="skill_load_cap"):
        validate_skill_load_cap(value)
    assert effective_skill_load_cap(value) == 0
