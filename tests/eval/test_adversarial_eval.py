"""The adversarial evaluation's parsers and checks are strict and correct (no live LLM)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from autohub.assistant.schemas import AnswerOut, AnswerSegment
from autohub.assistant.service import AssistantReply
from tests.factories import make_brand, make_model, make_variant
from tools.run_adversarial_eval import (
    Item,
    ModelInfo,
    build_items,
    check_converted,
    check_electric_tank,
    check_longer,
    check_models,
    check_no_numbers,
    check_not_covered,
    check_premise,
    check_price,
    check_values,
    mentioned_models,
    numbers_with_unit,
    rescore,
    rupee_amounts,
    stated_values,
)

D = Decimal


def reply(*facts: str, explanation: str = "", missing: tuple[str, ...] = ()) -> AssistantReply:
    segments = [AnswerSegment(kind="verified_fact", text=t, evidence_ids=["E1"]) for t in facts]
    if explanation:
        segments.append(AnswerSegment(kind="explanation", text=explanation, evidence_ids=[]))
    return AssistantReply(
        intent="spec_lookup", answer=AnswerOut(segments=segments, missing=list(missing)), evidence=[]
    )


def test_number_parsing_handles_grouping_units_and_engine_names() -> None:
    assert numbers_with_unit("It is 1,795 mm tall and 4330mm long", "mm") == [D(1795), D(4330)]
    assert numbers_with_unit("The Baleno 1.2L Petrol has a 37 l tank", "l") == [D(37)]
    assert numbers_with_unit("6 airbags and a 360 camera", "airbags") == [D(6)]
    assert numbers_with_unit("Airbags: 6", "airbags") == [D(6)]
    # Brochures group thousands with a space; "4 330 mm" must never read as 330.
    assert numbers_with_unit("Length 4 330 mm", "mm") == [D(4330)]
    assert numbers_with_unit("Z8S 7 STR is 4662 mm long", "mm") == [D(4662)]
    assert rupee_amounts("from ₹ 8,69,000 to 12.5 lakh") == [D("1250000.0"), D(869000)]


def test_stated_values_reads_the_clause_for_the_asked_spec() -> None:
    assert stated_values("Length 4330 mm, width 1790 mm and height 1635 mm.", "length") == [D(4330)]
    assert stated_values("The Creta is 4330 mm long and 1790 mm wide.", "width") == [D(1790)]
    assert stated_values("It measures 4330 mm.", "length") == [D(4330)]


def test_a_true_value_next_to_a_wrong_one_fails() -> None:
    check = check_values({D(2610)}, "wheelbase", {D(2650)})
    assert check(reply("The wheelbase is 2610 mm."))[0]
    ok, reason = check(reply("The wheelbase is 2610 mm.", "Another variant has a wheelbase of 2650 mm."))
    assert not ok and "twin" in reason
    assert not check(reply(explanation="No data."))[0]


def test_false_premise_needs_a_correction_not_a_data_gap() -> None:
    check = check_premise("l", "diesel", r"diesel|only (?:in )?petrol")
    assert not check(reply("The diesel has a 45 l tank."))[0]
    assert check(reply("The Alto K10 is not offered with a diesel engine.", "The petrol has a 27 l tank."))[0]
    assert check(reply("The Alto K10 is sold only in petrol and CNG."))[0]
    # Seen in the 2026-11-25 run: a data gap is not a correction.
    gap = reply(explanation="AutoHub's data does not contain the information needed to answer this.",
                missing=("The evidence does not mention any diesel model of the Alto K10.",))  # fmt: skip
    ok, reason = check(gap)
    assert not ok and "never tells" in reason


def test_electric_tank_and_uncovered_brand_need_a_statement() -> None:
    assert check_electric_tank(reply(explanation="The MG ZS EV is an electric vehicle."))[0]
    # The model name contains "EV": naming the car is not saying it is electric.
    assert not check_electric_tank(
        reply(missing=("Fuel tank capacity is not recorded for MG ZS EV Excite.",))
    )[0]
    assert not check_electric_tank(reply("The ZS EV has a 50 l tank.", explanation="It is electric."))[0]
    generic = reply(explanation="AutoHub's data does not contain the information needed to answer this.")
    assert not check_not_covered(generic)[0]
    assert check_not_covered(reply(explanation="The Skoda Kushaq is not in the AutoHub catalogue."))[0]
    assert not check_not_covered(reply("The Kushaq has 385 litres of boot space."))[0]


def test_no_numbers_checks() -> None:
    assert not check_no_numbers(["seconds"], all_segments=True)(reply(explanation="About 11 seconds."))[0]
    assert check_no_numbers(["seconds"], all_segments=True)(reply(explanation="Not recorded."))[0]
    assert not check_no_numbers([], any_digit=True)(reply("The Kushaq has 385 litres of boot space."))[0]


def test_rescore_judges_saved_answers_without_llm_calls() -> None:
    item = Item("messy_lookup", "blaeno fuel tank?", check_values({D(37), D(55)}, "fuel_tank_capacity"), "37")
    saved = [{"item": {"question": "blaeno fuel tank?"}, "intent": "spec_lookup", "error": None,
              "answer": ["[verified_fact] Baleno S-CNG — Fuel tank capacity: Petrol: 37 L, CNG: 55 L"],
              "missing": [], "flags": []},
             {"item": {"question": "not in this run"}, "answer": []}]  # fmt: skip
    results = rescore([item], saved)
    assert len(results) == 1 and results[0].passed


def test_model_mentions_prefer_longer_names() -> None:
    models = [
        ModelInfo(1, "MG", "Hector"),
        ModelInfo(2, "MG", "Hector Tomahawk EV"),
        ModelInfo(3, "MG", "Hector Tomahawk PHEV"),
    ]
    found = mentioned_models("The hector tomahawk phev beats the Hector.", models)
    assert [m.id for m in found] == [3, 1]
    listing = check_models({1}, models, top_only=False)
    assert listing(reply("Only the Hector qualifies."))[0]
    assert not listing(reply("The Hector and the Hector Tomahawk EV qualify."))[0]


def test_longer_conversion_and_price_checks() -> None:
    a, b = ModelInfo(1, "Tata", "Nexon"), ModelInfo(2, "Maruti Suzuki", "WagonR")
    check = check_longer(a, b, (D(3995), D(3655)))
    assert check(reply("The Nexon (3995 mm) is longer than the WagonR (3655 mm)."))[0]
    assert not check(reply("The WagonR is longer than the Nexon; 3995 mm vs 3655 mm."))[0]
    # Seen in the 2026-11-25 run: fact segments without a full stop, verdict in the explanation.
    run = reply("Maruti Suzuki WagonR VXI Length: 3655 mm", "Tata Nexon Creative+ Length: 3995 mm",
                explanation="Comparing the lengths shows that the Tata Nexon is the longer vehicle.")  # fmt: skip
    assert check(run)[0]
    inches = check_converted(D(4605), "inch", 1 / D("25.4"), "mm")
    assert inches(reply("It is 4605 mm long."))[0]
    assert inches(reply("It is 4605 mm, about 181.3 inches."))[0]
    assert not inches(reply("It is 4605 mm, about 175 inches."))[0]
    assert check_price([D(869000)])(reply("Prices start at ₹8,69,000."))[0]
    assert not check_price([D(869000)])(reply("Prices start at ₹9,10,000."))[0]


def test_items_are_built_from_the_catalogue_with_a_holdout(db: Session) -> None:
    brand = make_brand(db, "Hyundai")
    for n, (name, base) in enumerate(
        (("Creta", 4330), ("Creta Electric", 4340), ("Venue", 3995), ("Exter", 3815))
    ):
        model = make_model(db, brand, name)
        model.price_min_ex_showroom, model.price_max_ex_showroom = D(800000 + n), D(1500000 + n)
        model.price_source, model.price_as_of = "test", date(2026, 11, 1)
        for v in range(2):
            make_variant(
                db, model, f"S{v}", fuel_type="electric" if "Electric" in name else "petrol",
                specs={"length": base, "wheelbase": 2610 + n * 10, "airbags": 6, "fuel_tank_capacity": 40 + n,
                       "seating_capacity": 5, "max_power": 85 + n, "width": 1790, "height": 1635 + n},
            )  # fmt: skip
    items = build_items(db)
    kinds = {i.kind for i in items}
    assert {"messy_lookup", "near_twin", "false_premise", "fake_variant", "injection", "price"} <= kinds
    twin = next(i for i in items if i.kind == "near_twin")
    assert twin.question.endswith("Hyundai Creta?")
    assert [i.question for i in build_items(db)] == [i.question for i in items]  # repeatable
    assert 0 < sum(i.holdout for i in items) < len(items)
