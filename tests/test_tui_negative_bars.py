"""render_html and render_rich draw the same bars when values are zero or negative."""

from __future__ import annotations

import io
import re

import pytest

from spec_agents.tui import BarRow, BarTable, View, render_html, render_rich


def _view(values: list[float]) -> View:
    rows = [BarRow(f"row{i}", v) for i, v in enumerate(values)]
    return View("V", "", [BarTable("savings", rows, unit="$", sort="none")])


def _html_widths(values: list[float]) -> list[float]:
    widths = re.findall(r'class="fill" style="width:([^%]*)%', render_html(_view(values)))
    assert len(widths) == len(values)
    return [float(w) for w in widths]


def _rich_cells(values: list[float]) -> list[int]:
    pytest.importorskip("rich")
    from rich.console import Console

    buf = io.StringIO()
    render_rich(_view(values), Console(file=buf, width=120))
    lines = [line for line in buf.getvalue().splitlines() if line.strip().startswith("row")]
    assert len(lines) == len(values)
    return [line.count("█") for line in lines]


@pytest.mark.parametrize(
    "values", [[-1.0, -10.0], [-10.0, -1.0], [-0.5], [0.0, 0.0], [0.0, -3.0], [-0.0, -3.0]]
)
def test_no_positive_value_draws_no_bar_in_either_renderer(values):
    assert _html_widths(values) == [0.0] * len(values)
    assert _rich_cells(values) == [0] * len(values)


def test_negative_value_text_is_still_printed():
    html = render_html(_view([-1.0, -10.0]))
    assert '<div class="val">$-1.00</div>' in html
    assert '<div class="val">$-10.00</div>' in html


@pytest.mark.parametrize(
    ("values", "widths", "cells"),
    [
        ([100.0, 50.0, 25.0], [100.0, 50.0, 25.0], [28, 14, 7]),
        ([0.5, 0.25], [100.0, 50.0], [28, 14]),
        ([10.0, 0.0, -40.0, 5.0], [100.0, 0.0, 0.0, 50.0], [28, 0, 0, 14]),
    ],
)
def test_positive_values_scale_to_the_largest(values, widths, cells):
    assert _html_widths(values) == widths
    assert _rich_cells(values) == cells
