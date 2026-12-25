"""Per-intent retrieval into numbered, attributed evidence.

Facts come from SQL (``variant_specs``) with their provenance; descriptive
context comes from hybrid search. A spec the question asks about but the
database does not hold becomes an explicit ``note`` evidence item, so the
answer reports it as missing instead of guessing.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from autohub.assistant.intent import ResolvedPlan
from autohub.assistant.schemas import Evidence, EvidenceKind
from autohub.db.models import (
    Brand,
    Brochure,
    BrochureVersion,
    ModelGeneration,
    SpecDefinition,
    Variant,
    VariantSpec,
    VehicleModel,
)
from autohub.search.embedder import EmbeddingProvider
from autohub.search.service import SearchHit, SearchScope, hybrid_search
from autohub.search.structured import StructuredQuery, litre_band, run_structured
from autohub.specs.formatting import format_number, format_spec_value

logger = logging.getLogger(__name__)

MAX_EVIDENCE = 40
MAX_CHARS = 14000
MAX_VARIANTS = 8
CONTEXT_HITS = 6
# Brochure passages a lookup or comparison reads beside its spec rows ("does it have V2L?" is
# rarely a spec key), and the per-car minimum when several cars are asked about.
LOOKUP_CONTEXT_HITS = 4
MIN_HITS_PER_MODEL = 2
PASSAGE_CHARS = 1500


def evidence_kind(source_type: str) -> EvidenceKind:
    return "brochure_fact" if source_type in ("official_brochure", "official_website") else "sourced"


@dataclass
class EvidenceBuilder:
    items: list[Evidence] = field(default_factory=list)
    _seen: set[str] = field(default_factory=set)
    _chars: int = 0
    # Room kept for brochure passages added last, so spec rows cannot use up the whole budget.
    _reserved_items: int = 0
    _reserved_chars: int = 0

    def reserve(self, texts: Sequence[str]) -> None:
        """Keep room for ``texts`` (at most half the budget, so the spec rows always get the rest)."""
        self._reserved_items = min(len(texts), MAX_EVIDENCE // 2)
        self._reserved_chars = min(sum(len(t) for t in texts), MAX_CHARS // 2)

    def add(
        self,
        kind: EvidenceKind,
        text: str,
        *,
        source: dict[str, Any] | None = None,
        refs: dict[str, Any] | None = None,
        confidence: float | None = None,
        reserved: bool = False,
    ) -> None:
        max_items = MAX_EVIDENCE - (0 if reserved else self._reserved_items)
        max_chars = MAX_CHARS - (0 if reserved else self._reserved_chars)
        if text in self._seen or len(self.items) >= max_items or self._chars + len(text) > max_chars:
            return
        self._seen.add(text)
        self._chars += len(text)
        self.items.append(
            Evidence(f"E{len(self.items) + 1}", kind, text, source or {}, refs or {}, confidence)
        )


@dataclass
class VariantLabel:
    variant_id: int
    model_id: int
    label: str


def _labels(db: Session, variant_ids: Iterable[int]) -> dict[int, VariantLabel]:
    rows = db.execute(
        select(Variant.id, VehicleModel.id, Brand.name, VehicleModel.name, Variant.name)
        .join(ModelGeneration, ModelGeneration.id == Variant.generation_id)
        .join(VehicleModel, VehicleModel.id == ModelGeneration.model_id)
        .join(Brand, Brand.id == VehicleModel.brand_id)
        .where(Variant.id.in_(list(variant_ids)))
    ).all()
    return {r[0]: VariantLabel(r[0], r[1], f"{r[2]} {r[3]} {r[4]}") for r in rows}


def _with_values_first(db: Session, variant_ids: list[int], keys: Sequence[str]) -> list[int]:
    """``variant_ids`` with those that have any of ``keys`` recorded first, each group in its order.

    A model-level question reads only the first few variants; without this, an edition with no
    value for the asked spec ("Sierra #DARK") would hide the variants that have it.
    """
    if not variant_ids or not keys:
        return variant_ids
    wanted = {*keys, *(SIBLING_KEYS[k] for k in keys if k in SIBLING_KEYS)}
    recorded = set(
        db.execute(
            select(VariantSpec.variant_id)
            .join(SpecDefinition, SpecDefinition.id == VariantSpec.spec_definition_id)
            .where(VariantSpec.variant_id.in_(variant_ids), SpecDefinition.key.in_(wanted))
        ).scalars()
    )
    return sorted(variant_ids, key=lambda v: v not in recorded)  # stable: id order within each group


def _model_variants(
    db: Session, model_ids: Sequence[int], keys: Sequence[str] = (), limit: int = MAX_VARIANTS
) -> list[int]:
    out: list[int] = []
    for model_id in model_ids:
        ids = list(
            db.execute(
                select(Variant.id)
                .join(ModelGeneration, ModelGeneration.id == Variant.generation_id)
                .where(
                    ModelGeneration.model_id == model_id,
                    ModelGeneration.is_current.is_(True),
                    Variant.is_active.is_(True),
                )
                .order_by(Variant.id)
            ).scalars()
        )
        out.extend(_with_values_first(db, ids, keys)[:limit])
    return out


def _source(db: Session, row: VariantSpec) -> dict[str, Any]:
    source: dict[str, Any] = {"type": row.source_type}
    if row.brochure_version_id is not None:
        found = db.execute(
            select(Brochure.id, Brochure.source_url, Brochure.title)
            .join(BrochureVersion, BrochureVersion.brochure_id == Brochure.id)
            .where(BrochureVersion.id == row.brochure_version_id)
        ).first()
        if found:
            source.update(
                brochure_id=found[0],
                url=found[1],
                brochure_title=found[2],
                brochure_version_id=row.brochure_version_id,
            )
        if row.source_page:
            source["page"] = row.source_page
    elif row.source_url:
        source["url"] = row.source_url
    return source


# Keys brochures use for the same figure: an EV's power may be stored as motor or maximum power.
SIBLING_KEYS = {
    "motor_power": "max_power",
    "max_power": "motor_power",
    "motor_torque": "max_torque",
    "max_torque": "motor_torque",
}


def add_spec_evidence(
    db: Session,
    builder: EvidenceBuilder,
    variant_ids: Sequence[int],
    keys: Sequence[str],
    *,
    note_missing: bool = True,
) -> None:
    if not variant_ids or not keys:
        return
    wanted = {*keys, *(SIBLING_KEYS[k] for k in keys if k in SIBLING_KEYS)}
    definitions = {
        d.key: d for d in db.execute(select(SpecDefinition).where(SpecDefinition.key.in_(wanted))).scalars()
    }
    labels = _labels(db, variant_ids)
    rows = {
        (r.variant_id, r.spec_definition_id): r
        for r in db.execute(
            select(VariantSpec).where(
                VariantSpec.variant_id.in_(list(variant_ids)),
                VariantSpec.spec_definition_id.in_([d.id for d in definitions.values()]),
            )
        ).scalars()
    }
    for variant_id in variant_ids:
        label = labels.get(variant_id)
        if label is None:
            continue
        for key in keys:
            definition = definitions.get(key)
            if definition is None:
                continue
            row = rows.get((variant_id, definition.id))
            sibling = definitions.get(SIBLING_KEYS.get(key, ""))
            if row is None and sibling is not None and (variant_id, sibling.id) in rows:
                # The same figure stored under the equivalent key ("Motor power" -> "Maximum power").
                definition, row = sibling, rows[(variant_id, sibling.id)]
            if row is None:
                if note_missing:
                    builder.add(
                        "note",
                        f"{definition.name} is not recorded for {label.label}.",
                        refs={"variant_id": variant_id, "spec_key": key},
                    )
                continue
            display = format_spec_value(
                data_type=definition.data_type,
                status=row.status,
                value_num=row.value_num,
                value_num_max=row.value_num_max,
                value_text=row.value_text,
                value_bool=row.value_bool,
                unit=row.unit,
                conditional_values=row.conditional_values,
            )
            builder.add(
                evidence_kind(row.source_type),
                f"{label.label} — {definition.name}: {display}",
                source=_source(db, row),
                refs={
                    "variant_id": variant_id,
                    "model_id": label.model_id,
                    "spec_key": key,
                    "variant_spec_id": row.id,
                },
                confidence=float(row.confidence) if row.confidence is not None else None,
            )


def _key_spec_keys(db: Session) -> list[str]:
    return list(
        db.execute(
            select(SpecDefinition.key)
            .where(SpecDefinition.is_key_spec.is_(True))
            .order_by(SpecDefinition.sort_order)
        ).scalars()
    )


def _catalogue_evidence(db: Session, builder: EvidenceBuilder, variant_ids: Sequence[int]) -> None:
    labels = _labels(db, variant_ids)
    for variant in db.execute(select(Variant).where(Variant.id.in_(list(variant_ids)))).scalars():
        label = labels[variant.id]
        parts = [
            p for p in (variant.fuel_type, variant.transmission_type, (variant.drivetrain or "").upper()) if p
        ]
        text = f"{label.label} — {', '.join(parts)}" if parts else label.label
        if variant.price_ex_showroom is not None:
            text += f"; ex-showroom {variant.price_currency or 'INR'} {format_number(variant.price_ex_showroom)} ({variant.price_source})"
        builder.add("catalogue", text, refs={"variant_id": variant.id, "model_id": label.model_id})


class _QueryOnce:
    """Embeds the query once when several cars are searched with it (one call, not one per car)."""

    def __init__(self, inner: EmbeddingProvider) -> None:
        self.inner = inner
        self.name = inner.name
        self.model = inner.model
        self.dimensions = inner.dimensions
        self._cache: dict[str, list[float]] = {}

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return self.inner.embed_documents(texts)

    def embed_query(self, text: str) -> list[float]:
        if text not in self._cache:
            self._cache[text] = self.inner.embed_query(text)
        return self._cache[text]


DESCRIPTIVE_TYPES = ("brochure_page", "spec_group", "model")


def _context_hits(
    db: Session,
    embedder: EmbeddingProvider | None,
    query: str,
    model_ids: Sequence[int],
    *,
    entity_types: Sequence[str],
    limit: int,
) -> list[SearchHit]:
    """Search hits for ``query``; with several cars, each car's own best hits (one shared search
    lets the car with more matching pages crowd the other one out of a comparison)."""
    groups = [list(model_ids)] if len(model_ids) <= 1 else [[m] for m in model_ids]
    per_group = limit if len(groups) == 1 else max(MIN_HITS_PER_MODEL, limit // len(groups))
    search_embedder = _QueryOnce(embedder) if embedder is not None and len(groups) > 1 else embedder
    hits: list[SearchHit] = []
    for group in groups:
        scope = SearchScope(model_ids=group, entity_types=list(entity_types))
        try:
            found, _ = hybrid_search(db, search_embedder, query, scope=scope, limit=per_group)
        except Exception as exc:  # search is supporting context; the SQL facts still stand
            logger.warning("assistant_context_search_failed error=%s", exc)
            return hits
        hits.extend(found)
    return hits


def _hit_text(hit: SearchHit) -> str:
    return hit.content[:PASSAGE_CHARS] if hit.entity_type == "brochure_page" else hit.content[:1200]


def _add_hits(builder: EvidenceBuilder, hits: Sequence[SearchHit]) -> None:
    for hit in hits:
        meta = hit.meta
        if hit.entity_type == "brochure_page":
            source = {
                "type": "official_brochure",
                "brochure_id": meta.get("brochure_id"),
                "brochure_version_id": meta.get("brochure_version_id"),
                "page": meta.get("page"),
                "url": meta.get("url"),
            }
            builder.add(
                "brochure_fact",
                _hit_text(hit),
                source=source,
                refs={"model_id": hit.model_id, "embedding_id": hit.id},
                reserved=True,
            )
        else:
            builder.add(
                "catalogue",
                _hit_text(hit),
                refs={"model_id": hit.model_id, "variant_id": hit.variant_id, "embedding_id": hit.id},
                reserved=True,
            )


def _context_evidence(
    db: Session,
    builder: EvidenceBuilder,
    embedder: EmbeddingProvider | None,
    query: str,
    model_ids: Sequence[int],
) -> None:
    hits = _context_hits(db, embedder, query, model_ids, entity_types=DESCRIPTIVE_TYPES, limit=CONTEXT_HITS)
    _add_hits(builder, hits)


# "Automatic" in everyday speech covers every two-pedal gearbox, single-speed EVs included.
AUTOMATIC_FAMILY = frozenset({"automatic", "amt", "cvt", "dct", "single_speed"})
_OPS: dict[str, Any] = {
    "eq": lambda v, a, b: v == a,
    "ne": lambda v, a, b: v != a,
    "gt": lambda v, a, b: v > a,
    "gte": lambda v, a, b: v >= a,
    "lt": lambda v, a, b: v < a,
    "lte": lambda v, a, b: v <= a,
    "between": lambda v, a, b: a <= v <= (b if b is not None else a),
}
_OP_WORDS = {"eq": "", "ne": "other than ", "gt": "above ", "gte": "of at least ", "lt": "below ",
             "lte": "of at most ", "between": "between "}  # fmt: skip


def _wanted_transmissions(requested: Sequence[str]) -> set[str]:
    wanted = {t.lower() for t in requested}
    return wanted | AUTOMATIC_FAMILY if "automatic" in wanted else wanted


def _join(words: Iterable[str]) -> str:
    items = sorted(set(words))
    return ", ".join(items[:-1]) + (" or " if len(items) > 1 else "") + items[-1] if items else ""


def select_variants(
    db: Session,
    builder: EvidenceBuilder,
    resolved: ResolvedPlan,
    model_ids: Sequence[int],
    keys: Sequence[str] = (),
) -> list[int]:
    """Variants of ``model_ids`` that have the fuel, gearbox, drivetrain and spec values the question names.

    For a model with no such variant a ``catalogue`` statement says so ("Bolero is not offered with
    petrol; it is offered with: diesel"), and all its variants are used, so the answer can correct
    the premise and still give the facts of what exists. Within each model, variants that have a
    value for one of ``keys`` (the specs asked about) come first.
    """
    plan = resolved.plan
    fuels = {f.lower() for f in plan.filters.fuel_type}
    gearboxes = _wanted_transmissions(plan.filters.transmission_type)
    drives = {d.lower() for d in plan.filters.drivetrain}
    numeric = [f for f in plan.spec_filters if f.op in _OPS and f.value is not None]
    if not (fuels or gearboxes or drives or numeric):
        return _model_variants(db, model_ids, keys)
    rows = db.execute(
        select(Variant.id, ModelGeneration.model_id, Variant.fuel_type, Variant.transmission_type,
               Variant.drivetrain, Brand.name, VehicleModel.name)
        .join(ModelGeneration, ModelGeneration.id == Variant.generation_id)
        .join(VehicleModel, VehicleModel.id == ModelGeneration.model_id)
        .join(Brand, Brand.id == VehicleModel.brand_id)
        .where(ModelGeneration.model_id.in_(list(model_ids)), ModelGeneration.is_current.is_(True),
               Variant.is_active.is_(True))
        .order_by(Variant.id)
    ).all()  # fmt: skip
    definitions = {
        d.key: d
        for d in db.execute(
            select(SpecDefinition).where(SpecDefinition.key.in_([f.key for f in numeric]))
        ).scalars()
    }
    values: dict[tuple[int, str], Any] = {}
    if definitions:
        for variant_id, key, value in db.execute(
            select(VariantSpec.variant_id, SpecDefinition.key, VariantSpec.value_num)
            .join(SpecDefinition, SpecDefinition.id == VariantSpec.spec_definition_id)
            .where(VariantSpec.variant_id.in_([r[0] for r in rows]), SpecDefinition.key.in_(definitions))
        ).all():
            if value is not None:
                values[(variant_id, key)] = value

    def meets(row: Any, item: Any) -> bool:
        value = values.get((row[0], item.key))
        if value is None:
            return False
        band = litre_band(item.key, item.op, float(item.value))
        if band is not None:
            return band[0] <= float(value) < band[1]
        return bool(_OPS[item.op](float(value), item.value, item.value_max))

    chosen: list[int] = []
    for model_id in model_ids:
        own = [r for r in rows if r[1] == model_id]
        if not own:
            continue
        name = f"{own[0][5]} {own[0][6]}"
        matching = own
        if fuels:
            have = [r for r in matching if (r[2] or "").lower() in fuels]
            if not have:
                offered = _join(r[2] for r in own if r[2])
                builder.add("catalogue", f"{name} is not offered with {_join(fuels)} in AutoHub's catalogue; "
                                         f"it is offered with: {offered}.", refs={"model_id": model_id})  # fmt: skip
            matching = have or matching
        if gearboxes:
            have = [r for r in matching if (r[3] or "").lower() in gearboxes]
            if not have:
                asked = "an automatic gearbox" if gearboxes & AUTOMATIC_FAMILY else _join(gearboxes)
                offered = _join(r[3] for r in own if r[3])
                builder.add("catalogue", f"{name} is not offered with {asked} in AutoHub's catalogue; "
                                         f"it is offered with: {offered}.", refs={"model_id": model_id})  # fmt: skip
            matching = have or matching
        if drives:
            have = [r for r in matching if (r[4] or "").lower() in drives]
            if not have:
                offered = _join((r[4] or "").upper() for r in own if r[4]) or "no recorded drivetrain"
                builder.add("catalogue", f"{name} is not offered with {_join(d.upper() for d in drives)} in "
                                         f"AutoHub's catalogue; it is offered with: {offered}.",
                            refs={"model_id": model_id})  # fmt: skip
            matching = have or matching
        for item in numeric:
            definition = definitions.get(item.key)
            if definition is None or item.value is None:
                continue
            have = [r for r in matching if meets(r, item)]
            if not have:
                recorded = sorted({values[(r[0], item.key)] for r in own if (r[0], item.key) in values})
                bound = format_number(item.value) + (
                    f" and {format_number(item.value_max)}" if item.op == "between" and item.value_max else ""
                )
                shown = ", ".join(format_number(v) for v in recorded) if recorded else "none"
                builder.add("catalogue", f"No {name} variant in AutoHub has {definition.name} "
                                         f"{_OP_WORDS[item.op]}{bound}; recorded values: {shown}.",
                            refs={"model_id": model_id, "spec_key": item.key})  # fmt: skip
            matching = have or matching
        chosen.extend(_with_values_first(db, [r[0] for r in matching], keys)[:MAX_VARIANTS])
    return chosen


# Units a buyer may ask for, converted by code from the stored unit (never by the model).
_CONVERSIONS = (
    (
        re.compile(r"\binch(?:es)?\b|\d\s*(?:\"|”)|\bin inches\b", re.I),
        "mm",
        "in",
        Decimal("0.0393700787"),
        1,
    ),
    (re.compile(r"\bfeet\b|\bfoot\b|\bft\b", re.I), "mm", "ft", Decimal("0.0032808399"), 2),
    (re.compile(r"\bcm\b|\bcentimet(?:re|er)s?\b", re.I), "mm", "cm", Decimal("0.1"), 1),
    (re.compile(r"\bps\b|\bmetric horsepower\b", re.I), "kW", "PS", Decimal("1.35962162"), 1),
    (re.compile(r"\bb?hp\b|\bhorsepower\b", re.I), "kW", "bhp", Decimal("1.34102209"), 1),
)
_STORED = re.compile(r" — (?P<spec>[^:]+): (?P<value>\d+(?:\.\d+)?) (?P<unit>mm|kW)\b")


def add_conversions(builder: EvidenceBuilder, question: str) -> None:
    """Add "2498 mm = 98.3 in" lines for the units the question asks for, from the stated values."""
    targets = [c for c in _CONVERSIONS if c[0].search(question)]
    if not targets:
        return
    seen: set[tuple[str, str, str]] = set()
    for item in list(builder.items):
        if item.kind not in ("brochure_fact", "sourced"):
            continue
        match = _STORED.search(item.text)
        if match is None:
            continue
        for _, source_unit, target, factor, places in targets:
            if match["unit"] != source_unit or (match["spec"], match["value"], target) in seen:
                continue
            seen.add((match["spec"], match["value"], target))
            converted = (Decimal(match["value"]) * factor).quantize(Decimal(1).scaleb(-places))
            builder.add("catalogue", f"Unit conversion computed by AutoHub: {match['spec']} "
                                     f"{match['value']} {source_unit} = {converted} {target}.",
                        refs={"converted_from": item.id})  # fmt: skip


def is_model_listing(resolved: ResolvedPlan) -> bool:
    """A plain "which cars do you have" question ("all Honda cars", "list the diesel SUVs").

    Nothing is ranked or compared by value, so the answer is just the models. A price limit is
    left out: variants without a recorded price would silently look like "no match".
    """
    query = resolved.structured
    return (
        resolved.intent == "filter"
        and query is not None
        and not resolved.model_ids
        and not resolved.unresolved
        and not query.spec_filters
        and query.sort is None
        and query.filters.price_min is None
        and query.filters.price_max is None
    )


def _listing_evidence(db: Session, builder: EvidenceBuilder, query: StructuredQuery) -> None:
    """One statement naming every matching model (not just the first page of variants)."""
    result = run_structured(db, query)
    if not result.models:
        builder.add("catalogue", "No car in AutoHub's catalogue matches these conditions.")
        return
    models, variants = len(result.models), result.total_matched
    builder.add(
        "catalogue",
        f"AutoHub has {models} {'model' if models == 1 else 'models'} matching this "
        f"({variants} {'variant' if variants == 1 else 'variants'}): {', '.join(result.models)}.",
    )


def retrieve(
    db: Session, resolved: ResolvedPlan, question: str, embedder: EmbeddingProvider | None
) -> list[Evidence]:
    builder = EvidenceBuilder()
    intent = resolved.intent
    for name in resolved.unresolved:
        close = resolved.suggestions.get(name) or []
        hint = f" Close matches: {', '.join(close)}." if close else ""
        builder.add("note", f'"{name}" does not match any vehicle in AutoHub.{hint}')

    if is_model_listing(resolved):
        assert resolved.structured is not None
        _listing_evidence(db, builder, resolved.structured)
        return builder.items

    if intent in ("ranking", "filter") and resolved.structured is not None:
        result = run_structured(db, resolved.structured)
        keys = sorted(
            {f.key for f in resolved.structured.spec_filters}
            | (
                {resolved.structured.sort.key}
                if resolved.structured.sort and resolved.structured.sort.key != "price"
                else set()
            )
        )
        for position, row in enumerate(result.rows, start=1):
            values = "; ".join(f"{k}: {row.values[k]['display']}" for k in keys if k in row.values)
            price = (
                f"; ex-showroom INR {format_number(row.price_ex_showroom)}"
                if row.price_ex_showroom is not None
                else ""
            )
            sources = [row.values[k] for k in keys if k in row.values]
            kind: EvidenceKind = (
                "brochure_fact"
                if sources and all(evidence_kind(v["source_type"]) == "brochure_fact" for v in sources)
                else ("sourced" if sources else "catalogue")
            )
            source = {"type": sources[0]["source_type"], "page": sources[0]["source_page"]} if sources else {}
            builder.add(
                kind,
                f"#{position} {row.brand} {row.model} {row.variant} ({row.fuel_type or '?'}, {row.transmission_type or '?'}){': ' + values if values else ''}{price}",
                source=source,
                refs={"variant_id": row.variant_id, "model_id": row.model_id},
            )
        builder.add("catalogue", f"{result.total_matched} variants matched these conditions in AutoHub.")
        for key, missing in result.missing_value_counts.items():
            if missing:
                builder.add(
                    "note",
                    f"{missing} otherwise matching variants have no recorded {key} and were not ranked.",
                )
        return builder.items

    if intent not in ("spec_lookup", "comparison", "descriptive"):
        if intent == "general" and resolved.model_ids:
            _context_evidence(
                db, builder, embedder, resolved.plan.semantic_query or question, resolved.model_ids
            )
        return builder.items
    # Brochure text for every vehicle question: a lookup about something that is not a spec key
    # ("can it power my appliances?") or about an edition is answered by a brochure page, not by
    # spec rows. The hits are fetched first so their room is kept while the spec rows are added.
    descriptive = intent == "descriptive"
    hits = (
        _context_hits(
            db,
            embedder,
            resolved.plan.semantic_query or question,
            resolved.model_ids,
            entity_types=DESCRIPTIVE_TYPES if descriptive else ("brochure_page",),
            limit=CONTEXT_HITS if descriptive else LOOKUP_CONTEXT_HITS,
        )
        if resolved.model_ids or descriptive  # descriptive without a car: as before, all cars
        else []
    )
    builder.reserve([_hit_text(h) for h in hits])
    keys = resolved.spec_keys or _key_spec_keys(db)
    if intent == "comparison":
        chosen = list(resolved.variant_ids) or [
            v for m in resolved.model_ids for v in select_variants(db, builder, resolved, [m], keys)[:3]
        ]
        variant_ids = chosen[:MAX_VARIANTS]
    else:
        limit = MAX_VARIANTS if intent == "spec_lookup" else 4
        variant_ids = (
            list(resolved.variant_ids) or select_variants(db, builder, resolved, resolved.model_ids, keys)
        )[:limit]
    _catalogue_evidence(db, builder, variant_ids)
    add_spec_evidence(db, builder, variant_ids, keys, note_missing=intent != "descriptive")
    add_conversions(builder, question)
    _add_hits(builder, hits)
    return builder.items
