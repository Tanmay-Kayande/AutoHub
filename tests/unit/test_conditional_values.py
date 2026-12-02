"""Several values for one spec, each under its own condition (written before the implementation).

Inputs are wordings printed in real brochures and stored as text only until now: a CNG
car's petrol and CNG tanks, boot space under two VDA methods, torque per gearbox, and the
Jimny's boot with the rear seats up or folded, which extraction used to reduce to one value.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from autohub.ingestion.extraction.schema import ExtractedSpec
from autohub.ingestion.normalize import Provenance, normalize_spec, normalize_specs
from autohub.specs.formatting import format_spec_value
from autohub.specs.units import parse_conditional

PROV = Provenance(brochure_version_id=1)


def pairs(text: str, unit: str, *, unit_hint: str | None = None) -> list[tuple[Decimal, str | None]]:
    return [(q.value, label) for q, label in parse_conditional(text, unit, unit_hint=unit_hint)]  # type: ignore[misc]


@pytest.mark.parametrize(
    ("text", "unit", "hint", "expected"),
    [
        ("Petrol: 37 L, CNG: 55 L (Water Equivalent)", "l", None,
         [(Decimal(37), "Petrol"), (Decimal(55), "CNG, Water Equivalent")]),
        ("Petrol: 37; CNG:55 (Water Filling Capacity)", "l", "L",
         [(Decimal(37), "Petrol"), (Decimal(55), "CNG, Water Filling Capacity")]),
        ("48 L (Petrol) / 55 L (Water equivalent)", "l", None,
         [(Decimal(48), "Petrol"), (Decimal(55), "Water equivalent")]),
        ("Petrol- 35L, CNG Tank -60L (Water capacity)", "l", None,
         [(Decimal(35), "Petrol"), (Decimal(60), "CNG Tank, Water capacity")]),
        ("V212-827L/V214-1550L", "l", None, [(Decimal(827), "V212"), (Decimal(1550), "V214")]),
        ("300 Nm (MT) / 320 Nm (AT)", "Nm", None, [(Decimal(300), "MT"), (Decimal(320), "AT")]),
        # Found in the dev catalogue dry run (2026-12-02): second units, rpm and s-1 stay out of labels.
        ("Gas Mode: 61 kW (82.93 PS) @ 5700 rpm / CNG Mode: 51.3 kW (69.75 PS) @ 5700 rpm", "kW", None,
         [(Decimal(61), "Gas Mode"), (Decimal("51.3"), "CNG Mode")]),
        ("Petrol: 74.0 kW @ 6000 rpm [100.61 PS @ 6000 rpm], CNG: 64.6 kW @ 5500 rpm [87.83 PS @ 5500 rpm]", "kW",
         None, [(Decimal(74), "Petrol"), (Decimal("64.6"), "CNG")]),
        ("420 Nm (MT) @ 23 - 57 s-1 / 500 Nm (AT) @ 27 - 47 s-1", "Nm", None,
         [(Decimal(420), "MT"), (Decimal(500), "AT")]),
        ("66 kW @ 6000 rpm or 89.73 PS @ 6000 rpm (Petrol) / 57 kW @ 6000 rpm or 77.5 PS @ 6000 rpm (CNG)", "kW",
         None, [(Decimal(66), "Petrol"), (Decimal(57), "CNG")]),
        ("48 L (Petrol) / 55 L (Water Equivalent) (CNG)", "l", None,
         [(Decimal(48), "Petrol"), (Decimal(55), "Water Equivalent, CNG")]),
    ],
)  # fmt: skip
def test_labelled_values_are_split(
    text: str, unit: str, hint: str | None, expected: list[tuple[Decimal, str]]
) -> None:
    assert pairs(text, unit, unit_hint=hint) == expected


@pytest.mark.parametrize(
    ("text", "unit"),
    [
        ("110 kW | 150 PS", "kW"),  # one output in two units: not two values
        ("4 330 mm", "mm"),
        ("1500~3 500 rpm", "rpm"),  # a range, not alternatives
        ("Approx. 45 litres", "l"),
    ],
)
def test_single_values_are_not_split(text: str, unit: str) -> None:
    assert parse_conditional(text, unit) == []


def spec(key: str, value: str, unit: str | None = None, condition: str | None = None) -> ExtractedSpec:
    return ExtractedSpec(key=key, value=value, unit=unit, status="present", page=3, condition=condition)


def test_stored_wording_keeps_every_value_but_no_main_number() -> None:
    # Design change while implementing: the first figure may belong to another configuration
    # (300 Nm is the MT torque, not the AT one), so it never becomes the number used in filters.
    result = normalize_spec(spec("fuel_tank_capacity", "Petrol: 37L, CNG: 60L"), PROV)
    assert result is not None
    assert result.value_num is None and result.value_text == "Petrol: 37L, CNG: 60L"
    assert "conditional" in result.flags
    assert [(c["value"], c["unit"], c["condition"]) for c in result.conditional_values or []] == [
        ("37", "l", "Petrol"),
        ("60", "l", "CNG"),
    ]


def test_extracted_entries_with_conditions_are_kept_together() -> None:
    # The Jimny prints boot space three ways; all three must survive.
    common = [
        spec("boot_capacity", "219", "L", "Rear seatback raised, 1st position"),
        spec("boot_capacity", "211", "L", "Rear seatback raised, 2nd position"),
        spec("boot_capacity", "332", "L", "Rear seat folded"),
        spec("length", "3985", "mm"),
    ]
    values = {v.key: v for v in normalize_specs(common, [], PROV)}
    boot = values["boot_capacity"]
    assert boot.value_num == Decimal(219)
    assert [(c["value"], c["condition"]) for c in boot.conditional_values or []] == [
        ("219", "Rear seatback raised, 1st position"),
        ("211", "Rear seatback raised, 2nd position"),
        ("332", "Rear seat folded"),
    ]
    assert values["length"].conditional_values is None


def test_variant_values_replace_common_values_for_the_same_key() -> None:
    common = [
        spec("boot_capacity", "219", "L", "seats up"),
        spec("boot_capacity", "332", "L", "seats folded"),
    ]
    own = [spec("boot_capacity", "250", "L")]
    (boot,) = normalize_specs(common, own, PROV)
    assert boot.value_num == Decimal(250) and boot.conditional_values is None


def test_old_extraction_output_without_condition_still_parses() -> None:
    legacy = ExtractedSpec.model_validate({"key": "length", "value": "3985", "unit": "mm", "status": "present",
                                           "page": 1})  # fmt: skip
    assert legacy.condition is None


def test_display_shows_every_value_with_its_condition() -> None:
    text = format_spec_value(
        data_type="number", status="present", value_num=Decimal(219), value_num_max=None, value_text=None,
        value_bool=None, unit="l",
        conditional_values=[{"value": "219", "value_max": None, "unit": "l", "condition": "seats up"},
                            {"value": "332", "value_max": None, "unit": "l", "condition": "rear seats folded"}],
    )  # fmt: skip
    assert text == "219 l (seats up); 332 l (rear seats folded)"
    plain = format_spec_value(data_type="number", status="present", value_num=Decimal(219), value_num_max=None,
                              value_text=None, value_bool=None, unit="l")  # fmt: skip
    assert plain == "219 l"


def test_a_unit_with_a_slash_is_not_split_and_km_per_kg_is_not_shown_as_km_per_l() -> None:
    result = parse_conditional("CNG: 26.6 km/kg, Petrol: 23 km/l", "km/l")
    assert [(q.value, q.unit, label) for q, label in result] == [
        (Decimal("26.6"), "km/kg", "CNG"),
        (Decimal(23), "km/l", "Petrol"),
    ]


def test_cleaner_keeps_one_entry_per_condition_and_drops_exact_repeats() -> None:
    from autohub.ingestion.extraction.extractor import clean_extraction
    from autohub.ingestion.extraction.schema import BrochureExtraction

    extraction = BrochureExtraction(
        model_name="Jimny", body_type="suv", contains_specifications=True,
        common_specs=[spec("boot_capacity", "219", "L", "Rear seatback raised"), spec("length", "3985", "mm"),
                      spec("boot_capacity", "332", "L", "Rear seat folded"), spec("length", "3990", "mm")],
        variants=[],
    )  # fmt: skip
    cleaned, _ = clean_extraction(extraction)
    assert [(s.key, s.value) for s in cleaned.common_specs] == [
        ("boot_capacity", "219"), ("length", "3985"), ("boot_capacity", "332"),
    ]  # fmt: skip


def test_expand_takes_every_entry_of_a_key_from_the_most_specific_group_only() -> None:
    from autohub.ingestion.extraction.schema import extraction_from_raw

    def raw(key: str, value: str, condition: str | None = None) -> dict[str, object]:
        return {
            "key": key,
            "value": value,
            "unit": "L",
            "status": "present",
            "page": 1,
            "condition": condition,
        }

    grouped = {
        "model_name": "Q", "body_type": "suv", "contains_specifications": True, "common_specs": [],
        "trims": [{"label": "Zeta", "specs": [raw("boot_capacity", "219", "seats up"),
                                             raw("boot_capacity", "332", "seats folded")]}],
        "powertrains": [{"label": "1.5 MT", "specs": [raw("boot_capacity", "200", "should lose")]}],
        "variants": [
            {"name": "Zeta MT", "fuel_type": "petrol", "transmission": "MT", "drivetrain": None, "trim": "Zeta",
             "powertrain": "1.5 MT", "specs": []},
            {"name": "Zeta Own", "fuel_type": "petrol", "transmission": "MT", "drivetrain": None, "trim": "Zeta",
             "powertrain": "1.5 MT", "specs": [raw("boot_capacity", "250")]},
        ],
    }  # fmt: skip
    first, second = extraction_from_raw(grouped).variants
    assert [(s.value, s.condition) for s in first.specs] == [("219", "seats up"), ("332", "seats folded")]
    assert [(s.value, s.condition) for s in second.specs] == [("250", None)]
