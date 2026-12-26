"""The 5.6 models and the undated Haiku 4.5 id have a price (card sa-prices-56)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from spec_agents.agents.parallel import map_agent
from spec_agents.usage import (
    LONG_PROMPT_PRICING_USD_PER_MTOK,
    LONG_PROMPT_THRESHOLD_TOKENS,
    PRICING_USD_PER_MTOK,
    model_cost_usd,
)

# Every model id the stack runs. USD per million tokens:
# input, output, cache_creation, cache_read.
STACK_PRICES: dict[str, tuple[float, float, float, float]] = {
    "claude-fable-5-2": (8.0, 40.0, 10.0, 0.20),
    "claude-fable-5-1": (10.0, 50.0, 12.50, 0.25),
    "claude-opus-5-6": (4.0, 20.0, 5.0, 0.20),
    "claude-opus-5-5": (4.0, 20.0, 5.0, 0.20),
    "claude-opus-5": (5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-8": (5.0, 25.0, 6.25, 0.50),
    "claude-opus-4-7": (5.0, 25.0, 6.25, 0.50),
    "claude-sonnet-5-6": (2.0, 10.0, 2.50, 0.10),
    "claude-sonnet-5-5": (2.0, 10.0, 2.50, 0.10),
    "claude-sonnet-5": (2.0, 10.0, 2.50, 0.20),
    "claude-sonnet-4-6": (3.0, 15.0, 3.75, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
    "claude-haiku-4-5": (1.0, 5.0, 1.25, 0.10),
    "claude-haiku-4-5-20251001": (1.0, 5.0, 1.25, 0.10),
}


@pytest.mark.parametrize("model", STACK_PRICES)
def test_every_stack_model_has_its_price(model: str) -> None:
    i, o, cc, cr = STACK_PRICES[model]
    assert model_cost_usd(model, 1, 1) == pytest.approx((i + o) / 1_000_000)
    assert PRICING_USD_PER_MTOK[model] == {
        "input": i,
        "output": o,
        "cache_creation": cc,
        "cache_read": cr,
    }


def test_undated_haiku_4_5_equals_the_dated_row() -> None:
    assert (
        PRICING_USD_PER_MTOK["claude-haiku-4-5"]
        == PRICING_USD_PER_MTOK["claude-haiku-4-5-20251001"]
    )


@pytest.mark.parametrize("model", ["gpt-4o", "claude-opus-5-7", "claude-opus-5-6-20261210"])
def test_unknown_id_still_raises_keyerror(model: str) -> None:
    with pytest.raises(KeyError):
        model_cost_usd(model, 1, 1)


@pytest.mark.parametrize("model", ["claude-opus-5-6", "claude-sonnet-5-6"])
def test_5_6_has_no_long_prompt_tier(model: str) -> None:
    assert model not in LONG_PROMPT_THRESHOLD_TOKENS
    assert model not in LONG_PROMPT_PRICING_USD_PER_MTOK
    assert model_cost_usd(model, 900_000, 0) == pytest.approx(100 * model_cost_usd(model, 9_000, 0))


@pytest.mark.parametrize("model", ["claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-4-5"])
def test_map_agent_keeps_the_results(model: str) -> None:
    def create(**kwargs: Any) -> Any:
        return SimpleNamespace(
            text=f"echo:{kwargs['messages'][0]['content']}",
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )

    result = map_agent(
        client=SimpleNamespace(messages=SimpleNamespace(create=create)),
        items=["a", "b", "c"],
        shared_system_text="CTX",
        build_user_content=lambda item: item,
        parse=lambda response: response.text,
        model=model,
    )
    assert result.results == ["echo:a", "echo:b", "echo:c"]
    assert result.usage.cost_usd > 0
