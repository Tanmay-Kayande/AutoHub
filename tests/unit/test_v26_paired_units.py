"""v2.6: a figure pair whose units are printed as a pair in the table heading.

Written before the fix. VW brochures print "Max. Power PS (kW)" in the heading and
"115 (85)" in the cell; the extraction stores value "115 (85)" with unit "PS (kW)".
The unit is printed, so it is not assumed: the first figure is PS, the one in
brackets kW, and the two must agree (115 PS = 84.6 kW). When they agree, the figure
printed in the stored unit (85 kW) is kept, not a conversion of the other one.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from autohub.ingestion.extraction.schema import ExtractedSpec
from autohub.ingestion.normalize import Provenance, normalize_spec
from autohub.specs.units import parse_quantity

D = Decimal
PROV = Provenance(brochure_version_id=1)


def spec(value: str, unit: str | None) -> ExtractedSpec:
    return ExtractedSpec(key="max_power", value=value, unit=unit, status="present", page=15, condition=None)


@pytest.mark.parametrize(
    ("value", "unit", "kw"),
    [
        ("115 (85)", "PS (kW)", D(85)),  # Virtus / Taigun 1.0 TSI
        ("150 (110)", "PS (kW)", D(110)),  # Virtus 1.5 TSI
        ("265 (195)", "PS (kW)", D(195)),  # Golf GTI
        ("135 (184) kW (ps)", "kW (ps)", D(135)),  # unit repeated in the value
    ],
)
def test_a_pair_of_figures_with_a_pair_of_units_is_read(value: str, unit: str, kw: Decimal) -> None:
    result = normalize_spec(spec(value, unit), PROV)
    assert result is not None
    assert (result.value_num, result.unit) == (kw, "kW")
    assert result.original_value == value and result.original_unit == unit  # printed form kept


def test_a_pair_that_disagrees_is_refused() -> None:
    result = normalize_spec(spec("115 (60)", "PS (kW)"), PROV)
    assert result is not None and result.value_num is None and result.value_text == "115 (60)"


@pytest.mark.parametrize(
    ("value", "unit"), [("115 (85)", None), ("115 (85) (90)", "PS (kW)"), ("115", "PS (kW)")]
)
def test_no_pair_no_number(value: str, unit: str | None) -> None:
    result = normalize_spec(spec(value, unit), PROV)
    assert result is not None and result.value_num is None


def test_agreeing_figures_keep_the_one_printed_in_the_stored_unit() -> None:
    assert parse_quantity("115 PS (85 kW)", "kW").value == D(85)
    assert parse_quantity("150 PS | 110 kW", "kW").value == D(110)
    assert parse_quantity("126 kW (172.992 HP)", "kW").value == D(126)
    assert parse_quantity("150 PS", "kW").value == D("110.3248")  # one figure: converted as before


@pytest.mark.parametrize(
    ("value", "unit", "kw"),
    [
        ("93 [126]", "kW [ps]", D(93)),  # Honda City e:HEV system output (run 233, p30)
        ("74 (100)", "kW [PS]", D(74)),  # City e:HEV engine: round figures under a square heading
        ("135 [184]", "kW [ps]", D(135)),  # Honda ZR-V e:HEV system output (run 234, p21)
        ("89 [121]", "kW [PS]", D(89)),  # City petrol
    ],
)
def test_square_brackets_pair_like_round_ones(value: str, unit: str, kw: Decimal) -> None:
    result = normalize_spec(spec(value, unit), PROV)
    assert result is not None
    assert (result.value_num, result.unit) == (kw, "kW")
    assert result.original_value == value and result.original_unit == unit


def test_a_square_pair_that_disagrees_is_refused() -> None:
    result = normalize_spec(spec("93 [150]", "kW [ps]"), PROV)
    assert result is not None and result.value_num is None
