"""Assistant: the fuel, gearbox and seat count a question names, cars outside the catalogue,
and unit conversions (fake LLM).

Written before the fixes from the 2026-12-02 independent evaluation, which found that a
lookup ignored the asked fuel (Nexon diesel answered from CNG variants), never said a
configuration does not exist (Bolero petrol), said nothing useful for cars outside the
catalogue (Skoda Kushaq), and could not convert units (wheelbase in inches).
"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.orm import Session

from autohub.assistant.intent import resolve
from autohub.assistant.llm import FakeLLMProvider
from autohub.assistant.retrieval import retrieve
from autohub.assistant.schemas import AnswerOut, AnswerSegment, AssistantContext, QueryPlan
from autohub.assistant.service import ask, verify
from tests.factories import make_brand, make_model, make_variant
from tests.integration.test_assistant import answer, plan


@pytest.fixture()
def cars(db: Session) -> dict[str, Any]:
    kappa = make_brand(db, "Kappa")
    rho = make_model(db, kappa, "Rho")
    # Nine petrol variants are created first, so "the first eight variants" never reaches the diesel.
    petrols = [
        make_variant(db, rho, f"P{i} Petrol MT", fuel_type="petrol",
                     specs={"max_power": 81, "wheelbase": 2500, "seating_capacity": 5})
        for i in range(9)
    ]  # fmt: skip
    diesel = make_variant(db, rho, "D1 Diesel AT", fuel_type="diesel", transmission_type="automatic",
                          specs={"max_power": 96, "wheelbase": 2500, "seating_capacity": 5})  # fmt: skip
    sigma = make_model(db, kappa, "Sigma")
    sigma_mt = make_variant(db, sigma, "S1 Diesel MT", fuel_type="diesel",
                            specs={"fuel_tank_capacity": 55, "seating_capacity": 7, "length": 3990})  # fmt: skip
    return {"rho": rho, "petrols": petrols, "diesel": diesel, "sigma": sigma, "sigma_mt": sigma_mt}


def evidence_for(db: Session, question: str, **kw: Any) -> list[str]:
    resolved = resolve(db, QueryPlan.model_validate(plan(**kw)), AssistantContext())
    return [e.text for e in retrieve(db, resolved, question, None)]


# ---------------------------------------------------------------- asked configuration
def test_lookup_uses_only_variants_with_the_asked_fuel(db: Session, cars: dict[str, Any]) -> None:
    texts = evidence_for(db, "How much power does the Rho diesel make?", models=["Rho"],
                         spec_keys=["max_power"], filters={**plan()["filters"], "fuel_type": ["diesel"]})  # fmt: skip
    assert any("D1 Diesel AT" in t and "96" in t for t in texts)
    assert not any("Petrol" in t for t in texts)


def test_a_fuel_the_model_is_not_sold_with_is_stated_as_a_fact(db: Session, cars: dict[str, Any]) -> None:
    resolved = resolve(db, QueryPlan.model_validate(plan(models=["Sigma"], spec_keys=["fuel_tank_capacity"],
                       filters={**plan()["filters"], "fuel_type": ["petrol"]})), AssistantContext())  # fmt: skip
    evidence = retrieve(db, resolved, "Sigma petrol tank size?", None)
    statement = next(e for e in evidence if "not offered with petrol" in e.text)
    assert statement.kind == "catalogue" and "diesel" in statement.text and "Kappa Sigma" in statement.text
    # The facts of what does exist are still there for the answer.
    assert any("Fuel tank capacity: 55" in e.text for e in evidence)


def test_automatic_matches_amt_cvt_dct_and_manual_only_is_stated(db: Session, cars: dict[str, Any]) -> None:
    texts = evidence_for(db, "Sigma automatic?", models=["Sigma"], spec_keys=["length"],
                         filters={**plan()["filters"], "transmission_type": ["automatic", "amt", "cvt", "dct"]})  # fmt: skip
    assert any("not offered with" in t and "automatic" in t and "manual" in t for t in texts)
    texts = evidence_for(db, "Rho automatic?", models=["Rho"], spec_keys=["max_power"],
                         filters={**plan()["filters"], "transmission_type": ["automatic"]})  # fmt: skip
    assert not any("not offered" in t for t in texts) and any("D1 Diesel AT" in t for t in texts)


def test_a_seat_count_no_variant_has_is_stated(db: Session, cars: dict[str, Any]) -> None:
    texts = evidence_for(db, "Rho 7 seater wheelbase?", models=["Rho"], spec_keys=["wheelbase"],
                         spec_filters=[{"key": "seating_capacity", "op": "eq", "value": 7, "value_max": None,
                                        "text": None}])  # fmt: skip
    statement = next(t for t in texts if "No Kappa Rho variant" in t)
    assert "Seating capacity" in statement and "7" in statement and "5" in statement


def test_full_flow_states_the_missing_configuration(db: Session, cars: dict[str, Any]) -> None:
    provider = FakeLLMProvider([
        plan(models=["Sigma"], spec_keys=["fuel_tank_capacity"], filters={**plan()["filters"], "fuel_type": ["petrol"]}),
        answer(("sourced_info", "The Kappa Sigma is not offered with petrol; it is sold as a diesel.", ["E1"]),
               ("verified_fact", "Its fuel tank holds 55 l.", ["E3"])),
    ])  # fmt: skip
    reply = ask(db, "Sigma petrol tank?", context=AssistantContext(), provider=provider, embedder=None)
    assert reply.answer.segments[0].text.startswith("The Kappa Sigma is not offered with petrol")
    assert (
        "[E1] (catalogue)" in provider.calls[1].prompt
        and "not offered with petrol" in provider.calls[1].prompt
    )


# ---------------------------------------------------------------- cars outside the catalogue
def test_a_car_outside_the_catalogue_is_named_as_not_covered(db: Session, cars: dict[str, Any]) -> None:
    # The planner sometimes drops a name it does not recognise; the reply must still say so.
    for planned in (
        plan(spec_keys=["boot_capacity"]),
        plan(models=["Skoda Kushaq"], spec_keys=["boot_capacity"]),
    ):
        provider = FakeLLMProvider([planned])
        reply = ask(db, "Boot space of the Skoda Kushaq?", context=AssistantContext(), provider=provider,
                    embedder=None)  # fmt: skip
        text = " ".join(s.text for s in reply.answer.segments)
        assert "not in AutoHub's catalogue" in text and "Kappa" in text, text
        assert len(provider.calls) == 1  # no answer generation, so nothing can be invented


def test_a_known_car_without_the_spec_still_gets_the_no_data_answer(
    db: Session, cars: dict[str, Any]
) -> None:
    provider = FakeLLMProvider(
        [plan(models=["Sigma"], spec_keys=["boot_capacity"]), answer(missing=["boot space"])]
    )
    reply = ask(db, "Sigma boot space?", context=AssistantContext(), provider=provider, embedder=None)
    text = " ".join(s.text for s in reply.answer.segments)
    assert "not in AutoHub's catalogue" not in text


# ---------------------------------------------------------------- unit conversion
@pytest.mark.parametrize(
    ("question", "key", "expected"),
    [
        ("Rho wheelbase in inches?", "wheelbase", "2500 mm = 98.4 in"),
        ("How long is the Sigma in feet?", "length", "3990 mm = 13.09 ft"),
        ("Rho diesel power in PS?", "max_power", "96 kW = 130.5 PS"),
        ("Rho diesel bhp?", "max_power", "96 kW = 128.7 bhp"),
    ],
)
def test_requested_units_are_converted_by_code(
    db: Session, cars: dict[str, Any], question: str, key: str, expected: str
) -> None:
    model = "Sigma" if "Sigma" in question else "Rho"
    filters = {**plan()["filters"], "fuel_type": ["diesel"]}
    texts = evidence_for(db, question, models=[model], spec_keys=[key], filters=filters)
    assert any(expected in t for t in texts), texts


def test_no_conversion_unless_asked(db: Session, cars: dict[str, Any]) -> None:
    texts = evidence_for(db, "Rho wheelbase?", models=["Rho"], spec_keys=["wheelbase"])
    assert not any(" = " in t for t in texts)


def test_a_converted_figure_survives_verification(db: Session, cars: dict[str, Any]) -> None:
    resolved = resolve(
        db, QueryPlan.model_validate(plan(models=["Sigma"], spec_keys=["length"])), AssistantContext()
    )
    evidence = retrieve(db, resolved, "Sigma length in feet?", None)
    conversion = next(e for e in evidence if "= 13.09 ft" in e.text)
    draft = AnswerOut(
        segments=[AnswerSegment(kind="sourced_info", text="It is 3990 mm, about 13.09 ft, long.",
                                evidence_ids=[conversion.id])],
        missing=[],
    )  # fmt: skip
    kept, flags = verify(draft, evidence)
    assert [s.text for s in kept.segments] == ["It is 3990 mm, about 13.09 ft, long."], flags
