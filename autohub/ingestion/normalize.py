"""Turn extracted, verbatim values into typed spec values in canonical units.

The guiding rule of :mod:`autohub.specs.units` applies: no number is better
than a wrong number. A value whose unit cannot be established is kept as
``original_value`` with a flag and no ``value_num``; the guarded writer then
refuses to let it replace a good number already on file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from autohub.ingestion.extraction.schema import ExtractedSpec
from autohub.specs.formatting import format_number
from autohub.specs.service import SpecValueInput
from autohub.specs.taxonomy import SpecDef, get_spec
from autohub.specs.units import (
    ParsedQuantity,
    is_unit,
    parse_at_rpm,
    parse_conditional,
    parse_feature,
    parse_quantity,
)

CONFIDENCE_CLEAN = Decimal("0.90")
CONFIDENCE_FLAGGED = Decimal("0.60")
TEXT_LIMIT = 500
# Footnote markers printed next to figures ("1635***", "209 mm#", "6†").
_FOOTNOTES = re.compile(r"[*†‡#^]+")
_RPM_KEYS = frozenset({"max_power_rpm", "max_torque_rpm"})
# Unitless counts where a bare number is the expected form.
_DEFAULT_UNITS: dict[str, str] = {
    "touchscreen_size": "inch",
    "instrument_cluster_size": "inch",
    "wheel_size": "inch",
}


@dataclass(frozen=True)
class Provenance:
    brochure_version_id: int
    source_type: str = "official_brochure"


# A heading that names two units for a figure pair: "Max. Power PS (kW)" over "115 (85)".
# Honda prints square brackets ("kW [PS]" over "93 [126]", or "74 (100)"); the two figures must
# still agree, so the bracket shape decides nothing.
_PAIRED_UNIT = re.compile(r"^\s*([^\s()\[\]]+)\s*[(\[]\s*([^\s()\[\]]+)\s*[)\]]\s*$")
_PAIRED_FIGURES = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*[(\[]\s*(\d+(?:\.\d+)?)\s*[)\]]\s*$")


def _paired_unit(spec: ExtractedSpec) -> re.Match[str] | None:
    pair = _PAIRED_UNIT.match(spec.unit or "")
    return pair if pair and is_unit(pair[1]) and is_unit(pair[2]) else None


def _text_with_unit(spec: ExtractedSpec) -> str:
    value = spec.value.strip()
    unit = (spec.unit or "").strip()
    pair = _paired_unit(spec)
    if pair is not None:
        core = re.sub(re.escape(unit), " ", value, flags=re.IGNORECASE).strip()
        figures = _PAIRED_FIGURES.match(core)
        if figures is None:
            return core  # not exactly one figure per unit: which unit is which is not assumed
        # "115 PS (85 kW)": the parser checks that the two agree.
        return f"{figures[1]} {pair[1]} ({figures[2]} {pair[2]})"
    if unit and unit.lower() not in value.lower():
        return f"{value} {unit}"
    return value


def normalize_spec(spec: ExtractedSpec, provenance: Provenance) -> SpecValueInput | None:
    """One extracted item to a writer input; ``None`` when the key is unknown or the item is empty."""
    definition: SpecDef | None = get_spec(spec.key)
    if definition is None or not spec.value.strip():
        return None
    original = spec.value.strip()[:TEXT_LIMIT]
    base = SpecValueInput(
        key=definition.key,
        source_type=provenance.source_type,
        original_value=original,
        original_unit=(spec.unit or None),
        brochure_version_id=provenance.brochure_version_id,
        source_page=spec.page if spec.page and spec.page > 0 else None,
        confidence=CONFIDENCE_CLEAN,
    )

    if definition.data_type == "boolean":
        value, status = parse_feature(original)
        if status is None and spec.status != "present":
            status = spec.status
            value = False if spec.status == "not_available" else None
        if status is None:
            # Descriptive text instead of Yes/No: the key mapping is too uncertain to record.
            return None
        base.status = status
        base.value_bool = value
        return base

    if definition.data_type == "text":
        if spec.status != "present":
            base.status = spec.status
            return base
        base.value_text = original
        return base

    # number
    if spec.status != "present":
        base.status = spec.status
        return base
    text = _FOOTNOTES.sub("", _text_with_unit(spec)).strip()
    if definition.key in _RPM_KEYS and "@" in text:
        parsed = parse_at_rpm(text)
    else:
        parsed = parse_quantity(text, definition.unit, default_unit=_DEFAULT_UNITS.get(definition.key))
    split: list[tuple[ParsedQuantity, str | None]] = []
    if parsed.value is None and set(parsed.flags) & {"multi_value", "unit_missing"}:
        # One value per condition ("Petrol: 37 L, CNG: 55 L", "300 Nm (MT) / 320 Nm (AT)"): keep
        # every value with its label, but no main number, since the first may belong to another
        # configuration than this variant (no number is better than a wrong number).
        split = parse_conditional(spec.value, definition.unit, unit_hint=spec.unit)
        if split:
            base.conditional_values = [_conditional_item(q, label) for q, label in split]
    base.value_num = parsed.value
    base.value_num_max = parsed.value_max
    base.unit = parsed.unit if parsed.value is not None else None
    if _paired_unit(spec) is None:
        base.original_unit = parsed.original_unit or base.original_unit
    base.flags = (*parsed.flags, "conditional") if split else parsed.flags
    if parsed.value is None:
        # Keep the wording for display; the writer never lets this replace a number.
        base.value_text = original
        base.confidence = CONFIDENCE_FLAGGED
    elif set(parsed.flags) - {"range"}:
        base.confidence = CONFIDENCE_FLAGGED
    return base


def _conditional_item(parsed: ParsedQuantity, condition: str | None) -> dict[str, Any]:
    assert parsed.value is not None
    return {
        "value": format_number(parsed.value),
        "value_max": format_number(parsed.value_max) if parsed.value_max is not None else None,
        "unit": parsed.unit,
        "condition": condition,
    }


def _grouped(specs: list[ExtractedSpec]) -> dict[str, list[ExtractedSpec]]:
    groups: dict[str, list[ExtractedSpec]] = {}
    for spec in specs:
        groups.setdefault(spec.key, []).append(spec)
    return groups


def _normalize_group(group: list[ExtractedSpec], provenance: Provenance) -> SpecValueInput | None:
    """Entries of one key: several with conditions become one value with every condition kept."""
    if len(group) == 1 and not group[0].condition:
        return normalize_spec(group[0], provenance)
    definition = get_spec(group[0].key)
    if definition is None or definition.data_type != "number":
        return normalize_spec(group[-1], provenance)  # as before: the last entry for a key wins
    results = [(spec, normalize_spec(spec, provenance)) for spec in group]
    numbered = [(spec, r) for spec, r in results if r is not None and r.value_num is not None]
    if not numbered:
        return results[-1][1]
    primary = numbered[0][1]
    assert primary is not None
    primary.conditional_values = [
        {
            "value": format_number(r.value_num),
            "value_max": format_number(r.value_num_max) if r.value_num_max is not None else None,
            "unit": r.unit,
            "condition": spec.condition,
        }
        for spec, r in numbered
        if r is not None and r.value_num is not None
    ]
    return primary


def normalize_specs(
    common: list[ExtractedSpec], own: list[ExtractedSpec], provenance: Provenance
) -> list[SpecValueInput]:
    """Common values overlaid by the variant's own values (same key: the variant's entries win).

    Several entries for one key with conditions ("Rear seat folded") are kept together.
    """
    merged = _grouped(common)
    merged.update(_grouped(own))
    values = [_normalize_group(group, provenance) for group in merged.values()]
    return [v for v in values if v is not None]
