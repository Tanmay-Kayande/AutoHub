"""v2.6: brochure wordings whose unit is printed but which the parser stored as text only.

Written before the fix. Inputs are verbatim stored values from the dev catalogue (2026-12-02
audit of number specs with wording but no number). Expected figures come from the printed
text and standard conversions (1 s-1 = 60 rpm, 1 rad = 57.2958 deg), not from the app.
Bare numbers whose unit sits only in a table heading ("150 (110)", "96") stay unparsed:
a unit is never assumed.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from autohub.ingestion.extraction.schema import ExtractedSpec
from autohub.ingestion.normalize import Provenance, normalize_spec
from autohub.specs.units import parse_at_rpm, parse_conditional, parse_quantity

D = Decimal
PROV = Provenance(brochure_version_id=1)


def pairs(text: str, unit: str) -> list[tuple[Decimal | None, str | None]]:
    return [(q.value, label) for q, label in parse_conditional(text, unit)]


# --- revolutions per second (Toyota prints engine speed in s-1) ---------------------
def test_engine_speed_in_per_second_is_converted_to_rpm() -> None:
    parsed = parse_quantity("110 s-1", "rpm")
    assert (parsed.value, parsed.unit) == (D("6600"), "rpm")


def test_engine_speed_range_in_per_second() -> None:
    parsed = parse_quantity("23.33–46.66 s-1", "rpm")
    assert (parsed.value, parsed.value_max) == (D("1399.8"), D("2799.6"))


def test_engine_speed_range_with_unit_on_both_ends() -> None:
    parsed = parse_quantity("73.3 s-1 - 86.6 s-1", "rpm")
    assert (parsed.value, parsed.value_max) == (D("4398"), D("5196"))


def test_at_qualifier_in_per_second_is_not_read_as_rpm() -> None:
    # "@ 73.33 s-1" is 4400 rpm; reading it as 73.33 rpm would be a wrong number.
    assert parse_at_rpm("113 Nm @ 73.33 s-1").value == D("4399.8")


# --- angles ---------------------------------------------------------------------------
def test_angle_in_radians_is_converted_to_degrees() -> None:
    assert parse_quantity("0.44 rad", "deg").value == D("25.2101")


def test_degree_sign_printed_as_white_bullet() -> None:
    assert parse_quantity("26.5◦", "deg").value == D("26.5")


# --- ranges and the same figure in two units -----------------------------------------
def test_range_with_unit_on_both_ends_is_a_range_not_two_values() -> None:
    parsed = parse_quantity("1155kg ~ 1185kg", "kg")
    assert (parsed.value, parsed.value_max) == (D("1155"), D("1185"))
    assert "multi_value" not in parsed.flags


def test_same_output_in_kw_and_hp_with_a_loose_conversion_is_one_value() -> None:
    # 172.992 HP is 129.0 kW: the brochure's own conversion of 126 kW, 2.4 % off.
    assert parse_quantity("126 kW (172.992 HP)", "kW").value == D("126")


def test_different_outputs_in_two_units_are_still_two_values() -> None:
    # 150 PS is 110.3 kW, 10 % above 100 kW: two figures, not one restated.
    assert parse_quantity("100 kW / 150 PS", "kW").flags == ("multi_value",)


def test_same_unit_values_a_few_percent_apart_are_still_two_values() -> None:
    assert parse_quantity("300 Nm (MT) / 310 Nm (AT)", "Nm").flags == ("multi_value",)


# --- one value per fuel ---------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "unit", "expected"),
    [
        # Kia: a slash right after the unit, then the engine speed.
        ("Petrol: 84.4 kW/ 6 300 rpm, CNG: 70.6 kW/ 6 000 rpm", "kW",
         [(D("84.4"), "Petrol"), (D("70.6"), "CNG")]),
        ("Petrol: 143.8 Nm/ 4 500 rpm, CNG: 123.2 Nm/ 4 500 rpm", "Nm",
         [(D("143.8"), "Petrol"), (D("123.2"), "CNG")]),
        # No separator between the two fuels.
        ("Petrol: 61 kW (83 PS) @ 6 000 rpm CNG: 50.5 kW (69 PS) @ 6 000 rpm", "kW",
         [(D("61"), "Petrol"), (D("50.5"), "CNG")]),
    ],
)  # fmt: skip
def test_values_per_fuel_are_split(text: str, unit: str, expected: list[tuple[Decimal, str]]) -> None:
    assert pairs(text, unit) == expected


def test_a_figure_in_another_unit_is_never_taken_as_a_value() -> None:
    values = [value for value, _ in pairs("Petrol: 84.4 kW/ 6 300 rpm, CNG: 70.6 kW/ 6 000 rpm", "kW")]
    assert D("6300") not in values and D("6000") not in values


def test_stored_kia_wording_gets_conditional_values_but_no_main_number() -> None:
    spec = ExtractedSpec(
        key="max_power",
        value="Petrol: 84.4 kW/ 6 300 rpm, CNG: 70.6 kW/ 6 000 rpm",
        unit=None,
        status="present",
        page=3,
        condition=None,
    )
    result = normalize_spec(spec, PROV)
    assert result is not None
    assert result.value_num is None
    assert result.original_unit == "kW"
    assert [(c["value"], c["unit"], c["condition"]) for c in result.conditional_values or []] == [
        ("84.4", "kW", "Petrol"),
        ("70.6", "kW", "CNG"),
    ]


# --- still refused: the unit is not printed beside the figure ------------------------
@pytest.mark.parametrize(
    ("text", "unit"),
    [("150 (110)", "kW"), ("96", "Nm"), ("21.11 (MT)", "km/l"), ("139 @ 4300", "Nm")],
)
def test_figures_without_a_printed_unit_are_not_guessed(text: str, unit: str) -> None:
    assert parse_quantity(text, unit).value is None
