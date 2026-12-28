"""Shared skill texts and a frozen copy of the original load_skill output."""

from __future__ import annotations

import hashlib


def filler(label: str, size: int) -> str:
    """Return about ``size`` characters of plain lines (no headings, no fences)."""
    line = f"{label} instructions line for the fixture skill.\n"
    return line * max(1, size // len(line))


def today_output(name: str, description, directive) -> str:
    """Frozen copy of load_skill's success output before section loading."""
    header = f"# Skill: {name}"
    if description:
        header += f"\n{description}"
    return f"{header}\n\n{directive}"


def stamp(directive: str) -> str:
    return f" [sha256: {hashlib.sha256(directive.encode('utf-8')).hexdigest()[:12]}]"


def stamped_output(name, description, directive):
    return today_output(name + stamp(directive), description, directive)


def assert_partial(out: str, name: str, description, directive) -> None:
    """``out`` is a partial load, and strictly shorter than the stamped whole load."""
    whole = today_output(name, description, directive)
    header = whole[: len(whole) - len(directive)]
    assert out.startswith(f"{header}[Partial load: ")
    assert out[len(header):].splitlines()[0].endswith(stamp(directive))
    assert len(out) < len(stamped_output(name, description, directive))


# Over 20000 characters, several headings, a fence with heading-like lines,
# an always-served section and a long tail.
LONG = (
    "Intro paragraph for the fixture skill.\n\n"
    "# Main Title\n" + filler("main", 3000) + "\n"
    "## Setup\n" + filler("setup", 6000) + "\n"
    "## Usage\n"
    "```bash\n# not a heading\n## also not a heading\n```\n"
    + filler("usage", 8000) + "\n"
    "## Rules [always]\n" + filler("rules", 500) + "\n"
    "## Reference\n" + filler("reference", 9000)
)

SHORT = "# Short\n\nDo the thing.\n"
NO_HEADING = filler("plain", 25000)
ONE_HEADING = "# Only\n" + filler("only", 25000)
FENCES = (
    "# Fenced\n" + filler("a", 4000)
    + "```\n## inside backticks\n# also inside\n```\n"
    + "~~~\n# inside tildes\n```\n## still inside\n~~~\n"
    + filler("b", 4000)
    + "## After Fences\n" + filler("c", 9000)
    + "## Tail\n" + filler("d", 9000)
)
ALWAYS_LAST = (
    "# Start\n" + filler("start", 3000)
    + "## Middle\n" + filler("middle", 12000)
    + "## Later\n" + filler("later", 8000)
    + "## Never Do [always]\n" + filler("never", 400)
)

# The first mark forces a partial load even when the whole text fits. If the
# splitter misses Safety, its instructions disappear along with the example.
EXAMPLE = "# Start [always]\n## Example\n" + filler("example", 3000)
SAFETY = "## Safety [always]\nCheck before proceeding.\n"
INLINE_CODE = EXAMPLE + "```example```\n" + SAFETY
FENCED_SAFETY = {
    "unclosed": EXAMPLE + "```python\n" + SAFETY,
    "closed": EXAMPLE + "```python\n" + SAFETY + "```\n",
    # The splitter treats the indented line as a closer, then opens another
    # fence where Markdown closes the first one.
    "indented-close": EXAMPLE + "```\n    ```\n```\n" + SAFETY + "```\n",
    "tab-open": EXAMPLE + "\t~~~\n" + SAFETY + "~~~\n",
}

# name -> (description, directive)
FIXTURES = {
    "short": ("A short skill", SHORT),
    "long": ("A long skill", LONG),
    "no-heading": ("", NO_HEADING),
    "one-heading": ("Only one heading", ONE_HEADING),
    "fences": ("Fenced code", FENCES),
    "always-last": ("", ALWAYS_LAST),
}


def assert_fences_load(out: str, name: str, cap: int) -> None:
    """Check the actual bodies served for the unmarked fences fixture."""
    description, text = FIXTURES["fences"]
    if cap == 200_000:
        assert out == stamped_output(name, description, text)
        return
    assert_partial(out, name, description, text)
    if cap == 2000:
        assert out.endswith(text.split("## After Fences\n")[0] + "[Not shown: sections 2-3]\n")
    else:
        assert cap == 20_000
        assert out.endswith(text.split("## Tail\n")[0] + "[Not shown: sections 3]\n")
