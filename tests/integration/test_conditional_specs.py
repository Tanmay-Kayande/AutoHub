"""Several values per spec through the writer, the re-parse tool and the assistant (written first)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from autohub.assistant.intent import resolve
from autohub.assistant.retrieval import retrieve
from autohub.assistant.schemas import AnswerOut, AnswerSegment, AssistantContext, QueryPlan
from autohub.assistant.service import verify
from autohub.db.models import SpecDefinition, VariantSpec, VariantSpecHistory
from autohub.ingestion.extraction.prompt import current_prompt_versions
from autohub.specs.service import SpecValueInput, apply_spec_values
from tests.factories import make_brand, make_model, make_variant
from tests.integration.test_assistant import plan
from tests.integration.test_renormalize_specs import _version
from tools.renormalize_specs import renormalize

FOLDED = [
    {"value": "219", "value_max": None, "unit": "l", "condition": "Rear seatback raised"},
    {"value": "332", "value_max": None, "unit": "l", "condition": "Rear seat folded"},
]


def boot(values: list[dict[str, Any]] | None, first: str = "219") -> SpecValueInput:
    return SpecValueInput(key="boot_capacity", source_type="official_brochure", value_num=Decimal(first),
                          unit="l", original_value=f"{first} L", conditional_values=values)  # fmt: skip


def stored(db: Session, variant_id: int, key: str) -> VariantSpec:
    return db.execute(
        select(VariantSpec)
        .join(SpecDefinition, SpecDefinition.id == VariantSpec.spec_definition_id)
        .where(VariantSpec.variant_id == variant_id, SpecDefinition.key == key)
    ).scalar_one()


def test_writer_stores_compares_and_keeps_history_of_conditional_values(db: Session) -> None:
    variant = make_variant(db, make_model(db, make_brand(db)), "Zeta MT")
    assert apply_spec_values(db, variant.id, [boot(None)]).written == 1
    # Same main number, now with every condition: a real change, and the old row goes to history.
    assert apply_spec_values(db, variant.id, [boot(FOLDED)]).written == 1
    assert stored(db, variant.id, "boot_capacity").conditional_values == FOLDED
    history = db.execute(select(VariantSpecHistory)).scalars().all()
    assert len(history) == 1 and history[0].conditional_values is None
    assert apply_spec_values(db, variant.id, [boot(FOLDED)]).unchanged == 1


def test_renormalize_adds_every_value_and_condition_to_stored_wording(db: Session) -> None:
    brand = make_brand(db)
    variant = make_variant(db, make_model(db, brand), "VXi CNG")
    version = _version(db, brand.id)
    wording = SpecValueInput(key="fuel_tank_capacity", source_type="official_brochure",
                             value_text="Petrol: 37L, CNG: 60L", original_value="Petrol: 37L, CNG: 60L",
                             brochure_version_id=version.id, source_page=9)  # fmt: skip
    apply_spec_values(db, variant.id, [wording])
    result = renormalize(db, commit=True)
    assert (result.parseable, result.written) == (1, 1)
    row = stored(db, variant.id, "fuel_tank_capacity")
    assert (
        row.value_num is None and row.value_text == "Petrol: 37L, CNG: 60L"
    )  # no main number (see unit test)
    assert [(c["value"], c["condition"]) for c in row.conditional_values or []] == [
        ("37", "Petrol"),
        ("60", "CNG"),
    ]


def test_assistant_evidence_lists_every_condition_and_an_answer_may_cite_the_folded_value(
    db: Session,
) -> None:
    model = make_model(db, make_brand(db, "Kappa"), "Tau")
    variant = make_variant(db, model, "Zeta MT")
    apply_spec_values(db, variant.id, [boot(FOLDED)])
    resolved = resolve(db, QueryPlan.model_validate(plan(models=["Tau"], spec_keys=["boot_capacity"])),
                       AssistantContext())  # fmt: skip
    evidence = retrieve(db, resolved, "Tau boot space with the rear seats folded?", None)
    fact = next(e for e in evidence if "Boot" in e.text and e.kind == "brochure_fact")
    assert fact.text.endswith("219 l (Rear seatback raised); 332 l (Rear seat folded)")
    draft = AnswerOut(segments=[AnswerSegment(kind="verified_fact", text="With the rear seat folded it holds 332 l.",
                                              evidence_ids=[fact.id])], missing=[])  # fmt: skip
    kept, _ = verify(draft, evidence)
    assert [s.text for s in kept.segments] == ["With the rear seat folded it holds 332 l."]


def test_prompt_change_keeps_existing_runs_current() -> None:
    # Runs under the prompt before conditions were added stay current: no catalogue-wide re-extraction.
    assert "v2.4-8e1ab811" in current_prompt_versions()
