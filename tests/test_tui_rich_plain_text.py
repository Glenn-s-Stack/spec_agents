"""render_rich prints the strings of a View as plain text, never as Rich markup.

A label such as ``opus [cached]`` or ``path a[/]b`` is ordinary text: every word
must reach the terminal, as it does in render_html, and none may restyle the
output or raise ``MarkupError``.
"""

from __future__ import annotations

import io

import pytest

pytest.importorskip("rich")

from rich.console import Console  # noqa: E402

from spec_agents.tui import (  # noqa: E402
    BarRow,
    BarTable,
    Note,
    Table,
    View,
    render_html,
    render_rich,
)

# The last one is an emoji code, which Rich's markup step would also replace.
TEXTS = ["opus [cached]", "haiku [bold]", "sonnet [draft]", "path a[/]b", "disk :smile:"]

PLACES = {
    "bar label": lambda s: BarTable("t", [BarRow(s, 1.0)]),
    "bar title": lambda s: BarTable(s, [BarRow("a", 1.0)]),
    "bar unit": lambda s: BarTable("t", [BarRow("a", 1.0)], unit=s),
    "table cell": lambda s: Table("t", ["k", "v"], [["a", s]]),
    "table label cell": lambda s: Table("t", ["k", "v"], [[s, "1"]]),
    "table title": lambda s: Table(s, ["a wide first column", "v"], [["a", "1"]]),
    "first column name": lambda s: Table("t", [s, "v"], [["a", "1"]]),
    "other column name": lambda s: Table("t", ["k", s], [["a", "1"]]),
    "note title": lambda s: Note("a body wider than the title", title=s),
}


def _render(view: View, **console_args) -> str:
    buf = io.StringIO()
    args = {"color_system": None, "width": 120, **console_args}
    render_rich(view, Console(file=buf, **args))
    return buf.getvalue()


@pytest.mark.parametrize("text", TEXTS)
@pytest.mark.parametrize("place", PLACES)
def test_text_is_printed_word_for_word(place, text):
    view = View("V", "", [PLACES[place](text)])
    assert text in _render(view)
    assert text in render_html(view)


@pytest.mark.parametrize("place", PLACES)
def test_a_style_tag_in_the_text_changes_no_style(place):
    """The output equals that of an unbracketed word of the same width, styles included."""

    def styled(text: str) -> str:
        view = View("V", "", [PLACES[place](text)])
        return _render(view, force_terminal=True, color_system="truecolor")

    assert styled("x[bold]y").replace("x[bold]y", "x_bold_y") == styled("x_bold_y")


def test_the_renderers_own_styles_are_kept():
    view = View(
        "V",
        "",
        [
            BarTable("Bars", [BarRow("full", 2.0), BarRow("half", 1.0, tone="bad")]),
            Table("Rows", ["key", "usd"], [["alpha", "1"]]),
            Note("body text", tone="good", title="Status"),
        ],
    )
    out = _render(view, force_terminal=True, color_system="truecolor")
    assert "\x1b[1;36mBars" in out and "\x1b[1;36mRows" in out  # titles: bold cyan
    assert "\x1b[2mfull" in out and "\x1b[2malpha" in out  # label column: dim
    assert "\x1b[36m" + "█" * 28 in out and "\x1b[31m" + "█" * 14 in out  # bars
    assert "\x1b[32m Status " in out and "\x1b[32mbody text" in out  # note tone


@pytest.mark.parametrize("place", PLACES)
def test_render_textual_shows_the_same_text(place):
    from rich.console import Group

    from spec_agents.tui.render_textual import _block_renderables

    view = View("V", "", [PLACES[place](text) for text in TEXTS])
    buf = io.StringIO()
    renderables: list = _block_renderables(view)
    Console(file=buf, color_system=None, width=120).print(Group(*renderables))
    for text in TEXTS:
        assert text in buf.getvalue()
