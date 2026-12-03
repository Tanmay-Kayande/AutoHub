"""v2.6 fixes, written before the code.

1. A strong hybrid named in the variant name ("S Hybrid e-Drive", "Strong Hybrid E-Tech 160")
   was stored as petrol because the brochure's fuel cell only says "Petrol"; the assistant then
   told buyers the model is not sold as a hybrid. A mild hybrid is still petrol.
2. A model-level question ("Tata Sierra departure angle?") looked at the first eight variants
   by id only; when those (an edition) had no value, the answer said "not recorded" although
   most variants have it.
"""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from autohub.assistant.intent import resolve
from autohub.assistant.retrieval import MAX_VARIANTS, retrieve
from autohub.assistant.schemas import AssistantContext, QueryPlan
from autohub.catalog.vocab import normalize_fuel_type
from autohub.ingestion.extraction.schema import ExtractedVariant
from autohub.ingestion.writer import _codes
from tests.factories import make_brand, make_model, make_variant
from tests.integration.test_assistant import plan
from tools.clean_variants import clean


# ---------------------------------------------------------------- hybrid named in the variant name
@pytest.mark.parametrize(
    ("name", "fuel", "code"),
    [
        ("S Hybrid e-Drive", "Petrol", "hybrid"),  # Toyota Hyryder brochure
        ("emotion Strong Hybrid E-Tech 160", "petrol", "hybrid"),  # Renault Duster brochure
        ("ZX+ 1.5L e:HEV Hybrid e-CVT", "Petrol Hybrid", "hybrid"),
        ("ESSENCE 7-Seater 1.5L PHEV DHT", "Petrol", "phev"),
        ("KR15 VC-TURBO 2WD MILD HYBRID XTRONIC CVT", "Petrol", "petrol"),  # mild hybrid: still petrol
        ("Zxi Smart Hybrid AT", "Petrol", "petrol"),
        ("S neoDrive 5MT", "Petrol", "petrol"),
        ("S e-CNG 5MT", "CNG", "cng"),
        ("LXT Diesel AT", None, "diesel"),
        ("AX5 Hybrid", None, "hybrid"),
    ],
)  # fmt: skip
def test_a_hybrid_in_the_variant_name_refines_a_plain_fuel(name: str, fuel: str | None, code: str) -> None:
    variant = ExtractedVariant(name=name, fuel_type=fuel, transmission=None, drivetrain=None, specs=[])
    assert _codes(variant)[0] == code


def test_a_mild_hybrid_is_not_a_hybrid() -> None:
    assert normalize_fuel_type("Petrol Mild Hybrid") == "petrol"
    assert normalize_fuel_type("Diesel (mHEV)") == "diesel"
    assert normalize_fuel_type("Mild Hybrid") is None  # no fuel named: not guessed
    assert normalize_fuel_type("Strong Hybrid") == "hybrid"


def test_clean_variants_refines_petrol_codes_of_named_hybrids_only(db: Session) -> None:
    model = make_model(db, make_brand(db, "Toyota"), "Hyryder")
    strong = make_variant(db, model, "S Hybrid e-Drive", fuel_type="petrol", transmission_type=None)
    strong.fuel_type_raw = "Petrol"
    plug_in = make_variant(db, model, "X 1.5L PHEV", fuel_type="petrol")
    mild = make_variant(db, model, "KR15 MILD HYBRID CVT", fuel_type="petrol")
    plain = make_variant(db, model, "S neoDrive 5MT", fuel_type="petrol")
    cng = make_variant(db, model, "S e-CNG 5MT", fuel_type="cng")
    db.commit()  # the dry run rolls back

    dry = clean(db, commit=False)
    assert "Hyryder / S Hybrid e-Drive: fuel_type=hybrid" in dry.reclassified
    db.refresh(strong)
    assert strong.fuel_type == "petrol"  # dry run wrote nothing

    clean(db, commit=True)
    assert (strong.fuel_type, plug_in.fuel_type) == ("hybrid", "phev")
    assert (mild.fuel_type, plain.fuel_type, cng.fuel_type) == ("petrol", "petrol", "cng")
    assert not any("fuel_type" in line for line in clean(db, commit=True).reclassified)  # idempotent


def test_a_hybrid_question_finds_the_refined_variants(db: Session) -> None:
    model = make_model(db, make_brand(db, "Toyota"), "Hyryder")
    make_variant(db, model, "S neoDrive 5MT", fuel_type="petrol", specs={"kerb_weight": 1155})
    make_variant(db, model, "S Hybrid e-Drive", fuel_type="hybrid", transmission_type=None,
                 specs={"kerb_weight": 1265})  # fmt: skip
    asked = plan(models=["Hyryder"], spec_keys=["kerb_weight"])
    asked["filters"]["fuel_type"] = ["hybrid"]
    resolved = resolve(db, QueryPlan.model_validate(asked), AssistantContext())
    texts = [e.text for e in retrieve(db, resolved, "how heavy is the hyryder strong hybrid", None)]
    assert any("S Hybrid e-Drive" in t and "1265" in t for t in texts), texts
    assert not any("not offered with hybrid" in t for t in texts), texts


# ---------------------------------------------------------------- variants that hold the asked value
def _sierra(db: Session) -> list[int]:
    model = make_model(db, make_brand(db, "Tata"), "Sierra")
    editions = [
        make_variant(db, model, f"Pure {n} #DARK", specs={"length": 4340}) for n in range(MAX_VARIANTS + 2)
    ]
    with_angle = [
        make_variant(db, model, f"Adventure {n}", specs={"length": 4340, "departure_angle": 31.6})
        for n in range(2)
    ]
    return [v.id for v in editions + with_angle]


def test_a_model_question_uses_variants_that_have_the_asked_value(db: Session) -> None:
    _sierra(db)
    resolved = resolve(
        db,
        QueryPlan.model_validate(plan(models=["Sierra"], spec_keys=["departure_angle"])),
        AssistantContext(),
    )
    texts = [e.text for e in retrieve(db, resolved, "Tata Sierra departure angle?", None)]
    assert any("Adventure 0 — Departure angle: 31.6" in t for t in texts), texts
    assert any("Adventure 1 — Departure angle: 31.6" in t for t in texts), texts


def test_variants_without_the_value_still_fill_the_list_and_are_named(db: Session) -> None:
    ids = _sierra(db)
    resolved = resolve(
        db,
        QueryPlan.model_validate(plan(models=["Sierra"], spec_keys=["departure_angle"])),
        AssistantContext(),
    )
    evidence = retrieve(db, resolved, "Tata Sierra departure angle?", None)
    used = {e.refs["variant_id"] for e in evidence if e.kind == "catalogue" and "variant_id" in e.refs}
    assert len(used) == MAX_VARIANTS
    assert set(ids[-2:]) <= used  # the two with a value come first, then the rest in id order
    assert used - set(ids[-2:]) == set(ids[: MAX_VARIANTS - 2])


def test_comparison_prefers_variants_that_have_the_asked_value(db: Session) -> None:
    _sierra(db)
    other = make_model(db, make_brand(db, "Mahindra"), "Thar")
    make_variant(db, other, "LX", specs={"departure_angle": 37})
    resolved = resolve(
        db,
        QueryPlan.model_validate(
            plan("comparison", models=["Sierra", "Thar"], spec_keys=["departure_angle"])
        ),
        AssistantContext(),
    )
    texts = [e.text for e in retrieve(db, resolved, "Sierra vs Thar departure angle", None)]
    assert any("Sierra Adventure 0 — Departure angle: 31.6" in t for t in texts), texts
    assert any("Thar LX — Departure angle: 37" in t for t in texts), texts
