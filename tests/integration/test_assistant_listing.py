"""Assistant: plain "list the cars" questions and vehicle questions that name no car (fake LLM).

Written before the fix, from real chat output: "all honda cars" printed one variant per model and
reported "the remaining 22 variants" as missing data; "compare 2 suv" said the asked car was not
in the catalogue although no car was asked about.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.orm import Session

from autohub.assistant.llm import FakeLLMProvider
from autohub.assistant.schemas import AssistantContext
from autohub.assistant.service import AssistantReply, ask
from tests.factories import make_brand, make_model, make_variant
from tests.integration.test_assistant import answer, plan


def _run(db: Session, question: str, *responses: Any) -> tuple[AssistantReply, FakeLLMProvider]:
    provider = FakeLLMProvider(list(responses))
    return ask(db, question, context=AssistantContext(), provider=provider, embedder=None), provider


def _text(reply: AssistantReply) -> str:
    return " ".join(s.text for s in reply.answer.segments)


@pytest.fixture()
def lineup(db: Session) -> list[str]:
    """Twelve models (more than one result page) with two variants each, plus another brand."""
    kappa = make_brand(db, "Kappa")
    names = [f"Rho{letter}" for letter in "ABCDEFGHIJKL"]
    for name in names:
        model = make_model(db, kappa, name)
        make_variant(db, model, "Base MT", fuel_type="petrol")
        make_variant(db, model, "Top AT", fuel_type="petrol")
    make_variant(db, make_model(db, make_brand(db, "Omega"), "Zed"), "Z1", fuel_type="petrol")
    return names


@pytest.mark.parametrize("group_by_model", [True, False])
def test_listing_a_brand_names_every_model_and_reports_nothing_missing(
    db: Session, lineup: list[str], group_by_model: bool
) -> None:
    reply, provider = _run(
        db, "all kappa cars", plan("filter", brands=["Kappa"], group_by_model=group_by_model)
    )
    text = _text(reply)
    assert all(name in text for name in lineup), text
    assert "Zed" not in text and "Base MT" not in text
    assert "12 models" in text and "24 variants" in text
    assert reply.answer.missing == []
    (segment,) = reply.answer.segments
    assert segment.kind == "sourced_info" and segment.evidence_ids == [reply.evidence[0].id]
    assert len(provider.calls) == 1  # planned once; the list itself is composed by code


def test_listing_with_no_match_says_so(db: Session, lineup: list[str]) -> None:
    filters = {**plan()["filters"], "fuel_type": ["diesel"]}
    reply, _ = _run(db, "kappa diesel cars", plan("filter", brands=["Kappa"], filters=filters))
    assert "No car in AutoHub's catalogue matches" in _text(reply)


def test_a_comparison_that_names_no_car_asks_which_cars(db: Session, lineup: list[str]) -> None:
    reply, provider = _run(db, "compare 2 suv", plan("comparison"))
    text = _text(reply)
    assert "The car you asked about" not in text
    assert "Which car" in text, text
    assert len(provider.calls) == 1


def test_a_sorted_list_still_goes_through_the_answer_model(db: Session, lineup: list[str]) -> None:
    _, provider = _run(
        db,
        "cheapest kappa cars",
        plan("filter", brands=["Kappa"], sort_key="price", sort_direction="asc"),
        answer(missing=["price"]),
    )
    assert len(provider.calls) == 2


def test_listing_a_brand_that_is_not_covered_lists_no_other_cars(db: Session, lineup: list[str]) -> None:
    reply, provider = _run(db, "all skoda cars", plan("filter", brands=["Skoda"]))
    text = _text(reply)
    assert '"Skoda" is not in AutoHub\'s catalogue' in text, text
    assert "RhoA" not in text and len(provider.calls) == 1


@pytest.mark.parametrize("bound", ["price_min", "price_max"])
def test_a_price_limited_list_is_not_presented_as_complete(
    db: Session, lineup: list[str], bound: str
) -> None:
    """Variants with no recorded price drop out of a price filter, so code must not claim a full list."""
    sigma = make_brand(db, "Sigma")
    make_variant(db, make_model(db, sigma, "Inside"), "I1", price=Decimal(2_500_000))
    outside = Decimal(1_000_000 if bound == "price_min" else 4_000_000)
    make_variant(db, make_model(db, sigma, "Outside"), "O1", price=outside)
    filters = {**plan()["filters"], bound: 2_000_000 if bound == "price_min" else 3_000_000}
    reply, provider = _run(
        db,
        "sigma cars by price",
        plan("filter", brands=["Sigma"], filters=filters),
        answer(missing=["price"]),
    )
    assert len(provider.calls) == 2
    evidence = " ".join(e.text for e in reply.evidence)
    assert "Inside" in evidence and "Outside" not in evidence, evidence
