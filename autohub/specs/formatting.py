"""Human-readable rendering of specification values (one place, used by API, search and assistant)."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

_STATUS_TEXT = {"not_applicable": "N/A", "not_available": "No", "optional": "Optional"}


def format_number(value: Decimal | float | int) -> str:
    """``Decimal("2184.0000")`` -> ``"2184"``; ``Decimal("10.2500")`` -> ``"10.25"``."""
    number = Decimal(str(value))
    if number == number.to_integral_value():
        return f"{int(number):d}"
    return format(number.normalize(), "f")


def _shown(value: Decimal | float | int | str) -> str:
    """A stored figure for display: at most two decimals (73.4 PS is stored as 53.9856 kW)."""
    number = Decimal(str(value))
    if number.as_tuple().exponent < -2:  # type: ignore[operator]
        number = number.quantize(Decimal("0.01"))
    return format_number(number)


def format_spec_value(
    *,
    data_type: str,
    status: str,
    value_num: Decimal | None,
    value_num_max: Decimal | None,
    value_text: str | None,
    value_bool: bool | None,
    unit: str | None,
    conditional_values: Sequence[dict[str, Any]] | None = None,
) -> str:
    if status != "present":
        base = _STATUS_TEXT.get(status, status)
        return f"{base} ({value_text})" if value_text and status == "optional" else base
    if data_type == "boolean":
        if value_bool is None:
            return value_text or "Yes"
        text = "Yes" if value_bool else "No"
        return f"{text} ({value_text})" if value_text else text
    if conditional_values and data_type == "number":
        return "; ".join(_conditional(item, unit) for item in conditional_values)
    if value_num is not None:
        number = _shown(value_num)
        if value_num_max is not None and value_num_max != value_num:
            number = f"{number}–{_shown(value_num_max)}"
        return f"{number} {unit}" if unit else number
    return value_text or ""


def _conditional(item: dict[str, Any], unit: str | None) -> str:
    """One value of several: "332 l (Rear seat folded)"."""
    number = _shown(item["value"])
    if item.get("value_max") not in (None, item["value"]):
        number = f"{number}–{_shown(item['value_max'])}"
    shown_unit = item.get("unit") or unit
    text = f"{number} {shown_unit}" if shown_unit else number
    return f"{text} ({item['condition']})" if item.get("condition") else text
