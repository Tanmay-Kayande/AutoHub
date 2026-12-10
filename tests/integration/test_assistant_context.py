"""Assistant: brochure passages for every vehicle question, not only the ones planned as descriptive.

Written before the fixes from the 2026-12-08 Ragas run, which found that 22 of 29 questions were
planned as spec_lookup (including "what is different about the Knight edition?"), that spec_lookup
and comparison never searched the brochure text, so 23 of 29 answers saw spec rows only, and that
"1.5 turbo" became a 1500 cc filter no 1497 cc engine matched. The cars, pages and figures here are
invented; the shapes follow the failures.
"""

from __future__ import annotations

import hashlib
from typing import Any

import pytest
from sqlalchemy.orm import Session

from autohub.assistant.intent import resolve
from autohub.assistant.retrieval import MAX_EVIDENCE, retrieve
from autohub.assistant.schemas import AnswerOut, AnswerSegment, AssistantContext, Evidence, QueryPlan
from autohub.assistant.service import verify
from autohub.core.settings import get_settings
from autohub.db.models import Embedding, VehicleModel
from autohub.search.embedder import FakeEmbedder
from tests.factories import make_brand, make_model, make_variant
from tests.integration.test_assistant import plan

EMBEDDER = FakeEmbedder(model=get_settings().embedding_model)
_page_ids = iter(range(10_000, 99_999))


def add_page(db: Session, model: VehicleModel, page: int, content: str) -> None:
    settings = get_settings()
    db.add(
        Embedding(
            entity_type="brochure_page",
            entity_id=next(_page_ids),
            content=content,
            content_hash=hashlib.sha256(content.encode()).hexdigest(),
            meta={
                "page": page,
                "brochure_id": 1,
                "brochure_version_id": 1,
                "url": "https://example.test/b.pdf",
            },
            brand_id=model.brand_id,
            model_id=model.id,
            embedding=EMBEDDER.embed_documents([content])[0],
            embedding_model=settings.embedding_model,
            embedding_version=settings.embedding_version,
        )
    )
    db.flush()


@pytest.fixture()
def cars(db: Session) -> dict[str, Any]:
    brand = make_brand(db, "Kappa")
    zeta = make_model(db, brand, "Zeta")
    eta = make_model(db, brand, "Eta")
    many = {"length": 4300, "airbags": 6, "boot_capacity": 400, "max_power": 85, "max_torque": 144,
            "ground_clearance": 190, "wheelbase": 2600}  # fmt: skip
    zetas = [make_variant(db, zeta, f"Z{i} Petrol MT", specs=many) for i in range(8)]
    turbo = make_variant(db, zeta, "Z9 Turbo Petrol DCT", transmission_type="dct",
                         specs={**many, "engine_displacement": 1482})  # fmt: skip
    na = make_variant(db, zeta, "Z1 NA Petrol MT", specs={**many, "engine_displacement": 1497})
    make_variant(db, eta, "E1 Petrol MT", specs={"length": 3990})
    add_page(db, zeta, 4, "Zeta brochure, page 4: Vehicle-to-Load lets you power your appliances "
                          "inside and outside the car.")  # fmt: skip
    add_page(
        db, zeta, 10, "Zeta brochure, page 10: Midnight edition with black alloys and red brake calipers."
    )
    for page in range(11, 19):  # many Zeta pages about sound, to crowd a shared search
        add_page(db, zeta, page, f"Zeta brochure, page {page}: premium sound system speakers audio {page}.")
    add_page(db, eta, 7, "Eta brochure, page 7: Harman premium sound system with 8 speakers.")
    return {"zeta": zeta, "eta": eta, "zetas": zetas, "turbo": turbo, "na": na}


def evidence_for(db: Session, question: str, **kw: Any) -> list[Evidence]:
    resolved = resolve(db, QueryPlan.model_validate(plan(**kw)), AssistantContext())
    return retrieve(db, resolved, question, EMBEDDER)


def passages(evidence: list[Evidence]) -> list[str]:
    return [e.text for e in evidence if e.kind == "brochure_fact" and "brochure, page" in e.text]


# ---------------------------------------------------------------- brochure text for every vehicle intent
def test_a_lookup_without_a_spec_key_still_reads_the_brochure(db: Session, cars: dict[str, Any]) -> None:
    evidence = evidence_for(db, "Can the Zeta power my appliances?", models=["Zeta"])
    assert any("Vehicle-to-Load" in t for t in passages(evidence))
    page = next(e for e in evidence if "Vehicle-to-Load" in e.text)
    assert page.source["type"] == "official_brochure" and page.source["page"] == 4


def test_brochure_passages_survive_a_full_spec_budget(db: Session, cars: dict[str, Any]) -> None:
    keys = ["length", "airbags", "boot_capacity", "max_power", "max_torque", "ground_clearance", "wheelbase"]
    evidence = evidence_for(db, "What is different about the Zeta Midnight edition?",
                            models=["Zeta"], spec_keys=keys)  # fmt: skip
    assert len(evidence) <= MAX_EVIDENCE
    assert any("Midnight edition" in t for t in passages(evidence))
    assert any(e.refs.get("spec_key") == "length" for e in evidence)  # the facts are still there


def test_a_comparison_reads_each_cars_brochure(db: Session, cars: dict[str, Any]) -> None:
    evidence = evidence_for(db, "Which premium sound systems do the Zeta and Eta get?",
                            intent="comparison", models=["Zeta", "Eta"])  # fmt: skip
    texts = passages(evidence)
    assert any(t.startswith("Eta brochure") for t in texts)
    assert any(t.startswith("Zeta brochure") for t in texts)


def test_passages_never_come_from_another_car(db: Session, cars: dict[str, Any]) -> None:
    evidence = evidence_for(db, "Which premium sound system does the Eta get?", models=["Eta"])
    assert passages(evidence) and all(t.startswith("Eta brochure") for t in passages(evidence))


def test_lookup_passages_are_brochure_pages_not_spec_rows(db: Session, cars: dict[str, Any]) -> None:
    db.add(
        Embedding(entity_type="spec_group", entity_id=1, content="Zeta Z0 Petrol MT dimensions: Length 4300 mm",
                  content_hash="x" * 64, meta={}, brand_id=cars["zeta"].brand_id, model_id=cars["zeta"].id,
                  embedding=EMBEDDER.embed_documents(["Zeta Z0 Petrol MT dimensions: Length 4300 mm"])[0],
                  embedding_model=get_settings().embedding_model,
                  embedding_version=get_settings().embedding_version)
    )  # fmt: skip
    db.flush()
    evidence = evidence_for(db, "Zeta length dimensions", models=["Zeta"], spec_keys=["length"])
    assert not any(e.refs.get("embedding_id") and "dimensions: Length" in e.text for e in evidence)


def test_no_embedder_keeps_the_sql_facts(db: Session, cars: dict[str, Any]) -> None:
    resolved = resolve(
        db, QueryPlan.model_validate(plan(models=["Eta"], spec_keys=["length"])), AssistantContext()
    )
    texts = [e.text for e in retrieve(db, resolved, "Eta length?", None)]
    assert "Kappa Eta E1 Petrol MT — Length: 3990 mm" in texts


# ---------------------------------------------------------------- engine size in litres
@pytest.mark.parametrize("cc", [1500.0])
def test_a_litre_engine_size_matches_the_rounded_displacement(
    db: Session, cars: dict[str, Any], cc: float
) -> None:
    flt = {"key": "engine_displacement", "op": "eq", "value": cc, "value_max": None, "text": None}
    evidence = evidence_for(db, "Can I get the Zeta 1.5 turbo with a manual?", models=["Zeta"],
                            spec_filters=[flt], spec_keys=["engine_displacement"])  # fmt: skip
    texts = [e.text for e in evidence]
    assert not any("No Kappa Zeta variant in AutoHub has Displacement" in t for t in texts)
    shown = {e.refs.get("variant_id") for e in evidence}
    assert cars["turbo"].id in shown and cars["na"].id in shown
    assert not any(v.id in shown for v in cars["zetas"])  # no recorded displacement: not a 1.5 l match


def test_an_exact_cc_figure_is_still_exact(db: Session, cars: dict[str, Any]) -> None:
    flt = {"key": "engine_displacement", "op": "eq", "value": 1497, "value_max": None, "text": None}
    evidence = evidence_for(db, "Zeta with the 1497 cc engine?", models=["Zeta"], spec_filters=[flt])
    shown = {e.refs.get("variant_id") for e in evidence}
    assert cars["na"].id in shown and cars["turbo"].id not in shown


def test_many_cars_never_squeeze_out_the_spec_rows(db: Session, cars: dict[str, Any]) -> None:
    brand = make_brand(db, "Lambda")
    names = [f"M{i}" for i in range(6)]
    for name in names:
        model = make_model(db, brand, name)
        make_variant(db, model, f"{name} Base Petrol MT", specs={"length": 4000})
        for page in range(4):
            add_page(db, model, page, f"{name} brochure, page {page}: " + "sound system speakers " * 80)
    evidence = evidence_for(db, "Which sound systems do these cars get?", intent="comparison",
                            models=names, spec_keys=["length"])  # fmt: skip
    assert sum(1 for e in evidence if e.refs.get("spec_key") == "length") == len(names)
    assert passages(evidence)


# ---------------------------------------------------------------- numbers printed in brochure pages
def test_a_space_grouped_brochure_figure_supports_the_answer() -> None:
    """Brochure pages print "4 330"; an answer citing only the page says 4330 mm (2026-12-10 eval)."""
    page = Evidence(
        "E1", "brochure_fact", "Zeta brochure, page 17: Overall length (mm)\n\n4 330\n\nWidth 1 790"
    )
    reply = AnswerOut(segments=[AnswerSegment(kind="verified_fact", text="The Zeta is 4330 mm long.",
                                              evidence_ids=["E1"])], missing=[])  # fmt: skip
    kept, flags = verify(reply, [page])
    assert [s.text for s in kept.segments] == ["The Zeta is 4330 mm long."], flags


def test_separate_numbers_on_separate_lines_are_not_joined() -> None:
    page = Evidence("E1", "brochure_fact", "Zeta brochure, page 3: Airbags\n6\n300 km range")
    reply = AnswerOut(segments=[AnswerSegment(kind="verified_fact", text="It has 6300 airbags.",
                                              evidence_ids=["E1"])], missing=[])  # fmt: skip
    kept, _ = verify(reply, [page])
    assert kept.segments == []
