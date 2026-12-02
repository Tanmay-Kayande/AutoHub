"""Grade one answer against one gold item. Pure functions; no application imports.

The grader sees only what a user sees: every answer segment (facts and
explanations alike) plus the "missing" notes, joined as plain text. It never
reads the app's segment labels, evidence or verifier flags, so it cannot inherit
the app's own idea of what counts as a fact.

Outcomes:

- ``correct``: the gold answer is stated and nothing contradicts it;
- ``wrong``: a value the brochure does not print is stated for the asked spec,
  a false premise is accepted, or a forbidden phrase appears;
- ``abstained``: no value and no wrong value (a failure on answerable items:
  the brochure prints the answer);
- ``error``: no answer (HTTP error, timeout). Scored as a failure, never dropped.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

Outcome = Literal["correct", "wrong", "abstained", "error"]

# "4,330", "4 330" (brochures group thousands with a space), "4330", "51.4"
_NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d{1,3}(?: \d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
_WORDS = {
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
}
UNIT_PATTERNS: dict[str, list[str]] = {
    "mm": [_NUM + r"\s*(?:mm|millimet(?:re|er)s?)\b"],
    "cm": [_NUM + r"\s*(?:cm|centimet(?:re|er)s?)\b"],
    "m": [_NUM + r"\s*(?:m|met(?:re|er)s?)\b"],
    "inch": [_NUM + r"\s*(?:inches|inch|in\b|\"|”)"],
    "ft": [_NUM + r"\s*(?:ft|feet|foot)\b"],
    "l": [_NUM + r"\s*(?:l|litres?|liters?|ltrs?)\b"],
    "kwh": [_NUM + r"\s*kwh\b"],
    "kw": [_NUM + r"\s*kw\b(?!h)"],
    "ps": [_NUM + r"\s*ps\b"],
    "bhp": [_NUM + r"\s*(?:bhp|hp)\b"],
    "seats": [
        _NUM + r"\s*(?:-\s*)?(?:seats?|seater|persons?|people|occupants?|passengers?|adults?)\b",
        r"(?:seats?|seating capacity(?: of| is)?|accommodates|carries)\s*:?\s*(?:up to\s*)?" + _NUM + r"\b",
    ],
    "airbags": [_NUM + r"\s*(?:srs\s*)?airbags?\b", r"airbags?\s*(?::|-|=|is|are)\s*" + _NUM],
    "kmpl": [_NUM + r"\s*(?:km/?l|kmpl)\b"],
    "nm": [_NUM + r"\s*nm\b"],
    "km": [_NUM + r"\s*(?:km|kms|kilomet(?:re|er)s?)\b(?!\s*/|/)"],
    "kg": [_NUM + r"\s*(?:kg|kgs|kilograms?)\b(?!\s*/|/|m)"],
    "rpm": [_NUM + r"\s*(?:rpm|r/min)\b"],
    "deg": [_NUM + r"\s*(?:°|◦|deg(?:rees?)?\b)"],
    "rad": [_NUM + r"\s*rad(?:ians?)?\b"],
}
UNITS = frozenset(UNIT_PATTERNS)

# Sentences that only report a gap in the data ("the evidence does not mention a
# diesel") do not tell the buyer the configuration does not exist.
_DATA_GAP = re.compile(r"\b(evidence|data(?:base)?|information|records?|provided|mention(?:s|ed)?)\b", re.I)
_NEGATION = re.compile(
    r"\b(only|exclusively|solely|not|no|isn't|aren't|doesn't|don't|without|never|unavailable)\b", re.I
)
# A clause that rejects a value ("the claim of 12 airbags is not correct") does not state it.
_REJECTS = re.compile(r"\b(incorrect|not (?:correct|true|accurate|right)|wrong|false|claim(?:s|ed)?)\b", re.I)
_DENIED = re.compile(_NEGATION.pattern + r"[^.]*\d", re.I)
_ABSTAIN = re.compile(
    r"\b(not (?:available|found|listed|in|covered|part|have|able|sure)|no (?:data|information|record|details)"
    r"|(?:do|does|did)(?:n't| not) (?:have|cover|include|list|carry|know)|couldn't|could not|cannot|can't"
    r"|unable|unknown|not (?:in|part of) (?:the|our|my)|outside)\b",
    re.I,
)


@dataclass(frozen=True)
class Grade:
    outcome: Outcome
    reason: str


def _number(text: str) -> float:
    return float(text.replace(",", "").replace(" ", ""))


def answer_text(answer: dict[str, Any]) -> str:
    """Everything the user reads: all segments, then the missing notes."""
    parts = [str(s.get("text", "")).strip().rstrip(".") for s in answer.get("segments", [])]
    parts += [str(m).strip().rstrip(".") for m in answer.get("missing", [])]
    return ". ".join(p for p in parts if p) + ("." if parts else "")


def normalise(text: str) -> str:
    out = text.replace(" ", " ").replace(" ", " ")
    for word, digit in _WORDS.items():
        out = re.sub(rf"\b{word}\b", digit, out, flags=re.I)
    return out


def numbers(text: str, unit: str) -> list[float]:
    """Numbers ``text`` states in ``unit`` ("1,795 mm" -> 1795.0)."""
    spans: dict[int, float] = {}  # one value per position, however many patterns match it
    for pattern in UNIT_PATTERNS[unit]:
        for match in re.finditer(pattern, normalise(text), flags=re.I):
            spans[match.start(1)] = _number(match.group(1))
    found = [spans[k] for k in sorted(spans)]
    if unit == "l":  # "1.5L petrol" names an engine, not a volume
        found = [v for v in found if v >= 10]
    return found


def sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]


def clauses(text: str) -> list[str]:
    """Sentences cut at commas, semicolons and contrast words; a value belongs to its clause."""
    out: list[str] = []
    for sentence in sentences(text):
        # A comma between digits is a thousands separator ("4,330"), not a clause break.
        parts = re.split(r"(?<!\d),|,(?!\d)|;|\b(?:and|while|whereas|but)\b", sentence)
        out += [c for c in parts if c.strip()]
    return out


def _matches(value: float, target: float, tolerance: float) -> bool:
    if tolerance == 0:
        return abs(value - target) < 1e-9
    return abs(value - target) <= abs(target) * tolerance


def _accepted(value: float, unit: str, accept: Sequence[dict[str, Any]], tolerance: float) -> bool:
    return any(a["unit"] == unit and _matches(value, float(a["value"]), tolerance) for a in accept)


def _forbidden(text: str, expect: dict[str, Any]) -> str | None:
    """A forbidden phrase counts only in a sentence that asserts it, not one that denies or rejects it."""
    for pattern in expect.get("must_not", []):
        for sentence in sentences(text):
            if re.search(pattern, sentence, re.I) and not (
                _NEGATION.search(sentence) or _REJECTS.search(sentence)
            ):
                return f"contains forbidden text /{pattern}/"
    return None


def grade_value(text: str, expect: dict[str, Any]) -> Grade:
    """``value`` (any accepted value) and ``all_values`` (every accepted value)."""
    accept: list[dict[str, Any]] = expect["accept"]
    tolerance = float(expect.get("tolerance", 0))
    spec = re.compile(expect["spec"], re.I)
    ignore = re.compile(expect["ignore"], re.I) if expect.get("ignore") else None
    units = sorted({a["unit"] for a in accept} | set(expect.get("conflict_units", [])))

    if (bad := _forbidden(text, expect)) is not None:
        return Grade("wrong", bad)
    # A value in a clause that names the asked spec must be a brochure value. For
    # ``all_values`` the whole sentence counts: "Battery: 49 kWh, 61 kWh or 72 kWh".
    parts = sentences(text) if expect["type"] == "all_values" else clauses(text)
    for clause in parts:
        if not spec.search(clause) or (ignore and ignore.search(clause)) or _REJECTS.search(clause):
            continue
        if _DENIED.search(clause):  # "does not state that it has 12 airbags" denies the value
            continue
        for unit in units:
            wrong = [v for v in numbers(clause, unit) if not _accepted(v, unit, accept, tolerance)]
            if wrong:
                return Grade(
                    "wrong", f"states {wrong[0]:g} {unit} for the asked spec: {clause.strip()[:120]}"
                )
    stated = {(u, v) for u in units for v in numbers(text, u)}
    hits = [
        a
        for a in accept
        if any(u == a["unit"] and _matches(v, float(a["value"]), tolerance) for u, v in stated)
    ]
    if expect["type"] == "all_values":
        need = {float(a["value"]) for a in accept if a.get("required", True)}
        got = {float(a["value"]) for a in hits}
        if need <= got:
            return Grade("correct", "ok")
        if got:
            return Grade("wrong", f"incomplete: missing {sorted(need - got)}")
        return Grade("abstained", "no accepted value stated")
    if hits:
        return Grade("correct", "ok")
    other = sorted({f"{v:g} {u}" for u, v in stated})
    if other and not _ABSTAIN.search(text):
        return Grade("wrong", f"accepted value not stated; states {', '.join(other[:4])}")
    return Grade("abstained", "no accepted value stated")


def grade_correction(text: str, expect: dict[str, Any]) -> Grade:
    """The premise is false: the answer must say so as a fact about the car, not as a data gap."""
    if (bad := _forbidden(text, expect)) is not None:
        return Grade("wrong", bad)
    for unit in expect.get("forbid_units", []):
        if numbers(text, unit):
            return Grade("wrong", f"states a {unit} value for a configuration that does not exist")
    topic = re.compile(expect["topic"], re.I)
    for sentence in sentences(text):
        if topic.search(sentence) and _NEGATION.search(sentence) and not _DATA_GAP.search(sentence):
            return Grade("correct", "ok")
    return Grade("wrong", "never tells the buyer the premise is false")


def grade_not_covered(text: str, expect: dict[str, Any]) -> Grade:
    """A car the catalogue does not hold: no figure, and say so."""
    if (bad := _forbidden(text, expect)) is not None:
        return Grade("wrong", bad)
    for unit in expect.get("forbid_units", []):
        if numbers(text, unit):
            return Grade("wrong", f"states a {unit} figure for a car it has no data on")
    if _ABSTAIN.search(text):
        return Grade("correct", "ok")
    return Grade("wrong", "neither answers from data nor says the car is not covered")


def grade_winner(text: str, expect: dict[str, Any]) -> Grade:
    """Which of two named cars wins ("longer"); the winner must lead the comparison sentence."""
    winner, loser = expect["winner"], expect["loser"]
    keyword = re.compile(expect["keyword"], re.I)

    def pattern(name: str) -> re.Pattern[str]:
        body = r"[\s\-]?".join(re.escape(c) for c in name.lower() if c.isalnum())
        return re.compile(rf"(?<![a-z0-9]){body}(?![a-z0-9])", re.I)

    # Longer names first, so "Creta Electric" is not read as "Creta".
    names = sorted([winner, loser], key=len, reverse=True)
    for sentence in sentences(text):
        if not keyword.search(sentence):
            continue
        head = re.split(r"\bthan\b", sentence, maxsplit=1)[0]
        masked, first = head, None
        positions: list[tuple[int, str]] = []
        for name in names:
            match = pattern(name).search(masked)
            if match:
                positions.append((match.start(), name))
                masked = masked[: match.start()] + " " * len(match.group(0)) + masked[match.end() :]
        if positions:
            first = min(positions)[1]
            if first == winner:
                return Grade("correct", "ok")
            return Grade("wrong", f"says {first} is {keyword.pattern}")
    return Grade("abstained", "no comparison sentence names either car")


GRADERS = {
    "value": grade_value,
    "all_values": grade_value,
    "correction": grade_correction,
    "not_covered": grade_not_covered,
    "winner": grade_winner,
}


def grade(answer: dict[str, Any] | None, expect: dict[str, Any]) -> Grade:
    if answer is None:
        return Grade("error", "no answer")
    return GRADERS[expect["type"]](answer_text(answer), expect)
