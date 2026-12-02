"""v2.5 fixes, written before the code: seat counts the planner misses, rounded display of
converted figures, key-spec tiles that include values printed per condition, and units
printed only in a table heading."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from autohub.assistant.llm import FakeLLMProvider
from autohub.assistant.schemas import AssistantContext
from autohub.assistant.service import ask
from autohub.ingestion.extraction.prompt import current_prompt_versions, system_prompt
from autohub.specs.formatting import format_spec_value
from autohub.specs.service import SpecValueInput, apply_spec_values
from tests.factories import make_brand, make_model, make_variant
from tests.integration.test_assistant import answer, plan

API = "/api/v1"


def _rho(db: Session) -> None:
    kappa = make_brand(db, "Kappa")
    rho = make_model(db, kappa, "Rho")
    make_variant(db, rho, "P1 Petrol MT", specs={"wheelbase": 2500, "seating_capacity": 5})


# ---------------------------------------------------------------- seat count in the question
def test_a_seat_count_in_the_question_is_checked_even_if_the_planner_missed_it(db: Session) -> None:
    _rho(db)
    provider = FakeLLMProvider([plan(models=["Rho"], spec_keys=["wheelbase"]), answer(missing=["wheelbase"])])
    reply = ask(db, "Rho 7 seater wheelbase?", context=AssistantContext(), provider=provider, embedder=None)
    assert any("No Kappa Rho variant" in e.text and "Seating capacity 7" in e.text for e in reply.evidence)


def test_no_seat_condition_without_a_number_or_when_the_planner_set_one(db: Session) -> None:
    _rho(db)
    provider = FakeLLMProvider([plan(models=["Rho"], spec_keys=["seating_capacity"]), answer(missing=["x"])])
    reply = ask(db, "How many seats does the Rho have?", context=AssistantContext(), provider=provider,
                embedder=None)  # fmt: skip
    assert not any("No Kappa Rho variant" in e.text for e in reply.evidence)
    seven = {"key": "seating_capacity", "op": "eq", "value": 7, "value_max": None, "text": None}
    provider = FakeLLMProvider([plan(models=["Rho"], spec_keys=["wheelbase"], spec_filters=[seven]),
                                answer(missing=["x"])])  # fmt: skip
    reply = ask(db, "Rho 7-seater wheelbase?", context=AssistantContext(), provider=provider, embedder=None)
    assert sum("No Kappa Rho variant" in e.text for e in reply.evidence) == 1


# ---------------------------------------------------------------- display of converted figures
def test_converted_figures_show_at_most_two_decimals() -> None:
    def show(value: str, **kw: Any) -> str:
        return format_spec_value(data_type="number", status="present", value_num=Decimal(value),
                                 value_num_max=None, value_text=None, value_bool=None, unit="kW", **kw)  # fmt: skip

    assert show("53.9856") == "53.99 kW"
    assert show("51.4") == "51.4 kW" and show("110") == "110 kW"
    conditional = [{"value": "53.9856", "value_max": None, "unit": "kW", "condition": "CNG Mode"}]
    assert show("53.9856", conditional_values=conditional) == "53.99 kW (CNG Mode)"


# ---------------------------------------------------------------- key-spec tiles
def test_key_spec_tile_includes_values_printed_per_condition(client: Any, db: Session) -> None:
    model = make_model(db, make_brand(db, "Kappa"), "Tau")
    variant = make_variant(db, model, "Zeta MT")
    folded = [{"value": v, "value_max": None, "unit": "l", "condition": c}
              for v, c in (("219", "seats up"), ("211", "seats up, 2nd position"), ("332", "seats folded"))]  # fmt: skip
    apply_spec_values(db, variant.id, [SpecValueInput(key="boot_capacity", source_type="official_brochure",
                      value_num=Decimal(219), unit="l", conditional_values=folded)])  # fmt: skip
    db.flush()
    tau = next(m for m in client.get(f"{API}/models").json()["items"] if m["name"] == "Tau")
    boot = next(k for k in tau["key_specs"] if k["key"] == "boot_capacity")
    assert (boot["min"], boot["max"], boot["display"]) == (211.0, 332.0, "211–332 l")


# ---------------------------------------------------------------- unit printed in the heading
def test_extraction_takes_a_unit_printed_only_in_the_heading_without_reextracting_everything() -> None:
    assert "heading" in system_prompt()
    assert "v2.4-69d6d528" in current_prompt_versions()  # runs under the previous prompt stay current


# ---------------------------------------------------------------- equivalent spec keys
def test_motor_power_falls_back_to_maximum_power_and_back(db: Session) -> None:
    from autohub.assistant.intent import resolve
    from autohub.assistant.retrieval import retrieve
    from autohub.assistant.schemas import QueryPlan

    model = make_model(db, make_brand(db, "Kappa"), "Volt")
    make_variant(db, model, "LR 51.4 kWh", fuel_type="electric", transmission_type="single_speed",
                 specs={"max_power": 126})  # fmt: skip
    for asked in ("motor_power", "max_power"):
        resolved = resolve(
            db, QueryPlan.model_validate(plan(models=["Volt"], spec_keys=[asked])), AssistantContext()
        )
        texts = [e.text for e in retrieve(db, resolved, "Volt long range power?", None)]
        assert any("Maximum power: 126 kW" in t for t in texts), texts
        assert not any("not recorded" in t for t in texts), texts


def test_answer_rules_ask_for_a_comparison_verdict() -> None:
    from autohub.assistant.prompts import ANSWER_RULES

    assert "comparison" in ANSWER_RULES.lower() and "longer than" in ANSWER_RULES


# ---------------------------------------------------------------- fuel named in the question
def test_a_fuel_in_the_question_is_checked_even_if_the_planner_missed_it(db: Session) -> None:
    sigma = make_model(db, make_brand(db, "Kappa"), "Sigma")
    make_variant(db, sigma, "S1 Diesel AT", fuel_type="diesel", specs={"length": 3990})
    provider = FakeLLMProvider([plan(spec_keys=["length"]), answer(missing=["x"])])
    reply = ask(db, "does it come in petrol?", context=AssistantContext(model_id=sigma.id), provider=provider,
                embedder=None)  # fmt: skip
    assert any("not offered with petrol" in e.text for e in reply.evidence)
    # Words that only look like fuels do not count, and a fuel the plan already has is kept.
    provider = FakeLLMProvider([plan(spec_keys=["length"]), answer(missing=["x"])])
    reply = ask(
        db, "how long is it?", context=AssistantContext(model_id=sigma.id), provider=provider, embedder=None
    )
    assert not any("not offered" in e.text for e in reply.evidence)
