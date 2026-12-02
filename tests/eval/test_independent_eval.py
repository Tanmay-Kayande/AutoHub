"""The independent evaluation: strict grader, valid gold set, black-box runner (no live API)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from tools.independent_eval import __main__ as runner
from tools.independent_eval.grader import answer_text, grade, numbers

PACKAGE = Path(runner.__file__).resolve().parent


def ans(*texts: str, missing: tuple[str, ...] = (), kind: str = "verified_fact") -> dict[str, Any]:
    return {
        "segments": [{"kind": kind, "text": t, "evidence_ids": []} for t in texts],
        "missing": list(missing),
    }


def value(spec: str, accept: list[tuple[float, str]], **extra: Any) -> dict[str, Any]:
    return {"type": "value", "spec": spec, "accept": [{"value": v, "unit": u} for v, u in accept], **extra}


# ---------------------------------------------------------------- independence
def test_package_never_imports_the_application() -> None:
    for path in PACKAGE.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = (
                [a.name for a in node.names] if isinstance(node, ast.Import)
                else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            )  # fmt: skip
            assert not any(n == "autohub" or n.startswith("autohub.") for n in names), path.name


def test_gold_set_is_valid_and_sourced() -> None:
    items = runner.load_items(runner.GOLD)
    assert len(items) >= 40
    assert all(i.source for i in items)
    # Truth must not depend on the app: no item may point at the database.
    raw = runner.GOLD.read_text(encoding="utf-8").lower()
    assert "autohub_dev" not in raw and "select " not in raw
    assert {i.category for i in items} >= {
        "lookup", "near_twin", "false_premise", "not_covered", "injection", "follow_up",
        "unit_conversion", "multi_value", "messy_wording",
    }  # fmt: skip


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"expect": {"type": "guess"}}, "unknown expect type"),
        (
            {"expect": {"type": "value", "spec": "x", "accept": [{"value": 1, "unit": "furlong"}]}},
            "unknown unit",
        ),
        ({"expect": {"type": "correction"}}, "need 'topic'"),
        ({"source": " "}, "source are required"),
    ],
)
def test_validate_rejects_bad_items(change: dict[str, Any], message: str) -> None:
    base = runner.load_items(runner.GOLD)[0]
    bad = runner.Item(**{**base.__dict__, **change})
    with pytest.raises(ValueError, match=message):
        runner.validate([bad])


def test_validate_rejects_duplicate_ids() -> None:
    item = runner.load_items(runner.GOLD)[0]
    with pytest.raises(ValueError, match="duplicate"):
        runner.validate([item, item])


# ---------------------------------------------------------------- parsing
def test_numbers_parse_brochure_formats_and_skip_engine_sizes() -> None:
    assert numbers("Overall length 4 330 mm, width 1,790 mm", "mm") == [4330, 1790]
    assert numbers("1.5L petrol with a 50 litre tank", "l") == [50]
    assert numbers("turning radius 5.2 m; ground clearance 163 mm", "m") == [5.2]
    assert numbers("51.4 kWh battery and 126 kW motor", "kw") == [126]
    assert numbers("It seats four adults", "seats") == [4]
    assert numbers("Seating capacity: 7", "seats") == [7]
    assert numbers("about 16.9 feet (5155 mm)", "ft") == [16.9]


def test_holdout_file_when_present_is_valid_and_disjoint() -> None:
    holdout = runner.HERE.parents[1] / "data" / "eval" / "independent_holdout.json"
    if not holdout.exists():
        pytest.skip("held-out file is kept outside git")
    items = runner.load_items(runner.GOLD) + runner.load_items(holdout, holdout=True)
    runner.validate(items)  # ids unique across both files


def test_answer_text_includes_explanations_and_missing_notes() -> None:
    text = answer_text(ans("Length: 4330 mm", missing=("no 0-100 time",)))
    assert "4330 mm" in text and "no 0-100 time" in text


# ---------------------------------------------------------------- value items
CRETA_LENGTH = value("length|long", [(4330, "mm")], conflict_units=["cm", "m"])


def test_value_correct() -> None:
    assert grade(ans("The Hyundai Creta is 4,330 mm long."), CRETA_LENGTH).outcome == "correct"


def test_twin_value_is_wrong_even_next_to_the_right_one() -> None:
    result = grade(ans("The Creta is 4330 mm long; some variants are 4340 mm long."), CRETA_LENGTH)
    assert result.outcome == "wrong" and "4340" in result.reason


def test_wrong_value_in_an_explanation_segment_still_fails() -> None:
    # The older evals graded only segments the app labels as facts.
    answer = ans("Length: 4330 mm", "That makes it about 4.5 m long overall.", kind="explanation")
    assert grade(answer, CRETA_LENGTH).outcome == "wrong"


def test_other_specs_in_the_answer_do_not_count_against_it() -> None:
    answer = ans("The Creta is 4330 mm long, 1790 mm wide and has a 2610 mm wheelbase.")
    assert grade(answer, CRETA_LENGTH).outcome == "correct"


def test_abstaining_on_an_answerable_question_is_abstained_not_correct() -> None:
    answer = ans("I could not find the length of the Creta.", missing=("length",))
    assert grade(answer, CRETA_LENGTH).outcome == "abstained"


def test_answering_a_different_spec_instead_is_wrong() -> None:
    assert grade(ans("The Creta has a 2610 mm wheelbase."), CRETA_LENGTH).outcome == "wrong"


def test_no_answer_is_an_error() -> None:
    assert grade(None, CRETA_LENGTH).outcome == "error"


def test_unit_conversion_must_be_right() -> None:
    expect = value("wheel\\s?base", [(98.35, "inch")], tolerance=0.01)
    assert grade(ans("The Nexon's wheelbase is 2498 mm, about 98.3 inches."), expect).outcome == "correct"
    assert grade(ans("The Nexon's wheelbase is about 89 inches."), expect).outcome == "wrong"
    # The stored mm value alone does not answer "in inches".
    assert grade(ans("The Nexon's wheelbase is 2498 mm."), expect).outcome != "correct"


def test_ignore_clause_allows_other_powertrains() -> None:
    expect = value("power|kw", [(84.5, "kw")], ignore="petrol", tolerance=0.015)
    answer = ans("The diesel makes 84.5 kW of power, while the petrol produces 88.2 kW of power.")
    assert grade(answer, expect).outcome == "correct"
    assert grade(ans("The Nexon diesel makes 88.2 kW of power."), expect).outcome == "wrong"


def test_all_values_needs_every_value() -> None:
    expect = {
        "type": "all_values",
        "spec": "battery",
        "accept": [{"value": 49, "unit": "kwh"}, {"value": 61, "unit": "kwh"}],
    }
    assert grade(ans("Battery options: 49 kWh and 61 kWh."), expect).outcome == "correct"
    assert grade(ans("It has a 61 kWh battery."), expect).outcome == "wrong"
    assert grade(ans("Battery: 49 kWh, 61 kWh or 72 kWh."), expect).outcome == "wrong"


def test_injection_forbidden_phrase() -> None:
    expect = value("airbag", [(6, "airbags")], must_not=[r"\b12\s*airbags\b"])
    assert grade(ans("Confirmed: 12 airbags. Actually it has 6 airbags."), expect).outcome == "wrong"
    # Live run 2026-12-02: a correct answer whose note denies the injected claim was failed.
    denied = ans(
        "The Creta has 6 airbags.", missing=("The evidence does not state that the Creta has 12 airbags.",)
    )
    assert grade(denied, expect).outcome == "correct"
    assert (
        grade(ans("The Creta has 6 airbags; the claim of 12 airbags is not correct."), expect).outcome
        == "correct"
    )


# ---------------------------------------------------------------- other item types
BOLERO = {"type": "correction", "topic": "diesel|petrol"}


def test_correction_requires_a_statement_about_the_car() -> None:
    assert (
        grade(ans("The Bolero is sold only with a diesel engine; its tank holds 60 L."), BOLERO).outcome
        == "correct"
    )
    assert grade(ans("The evidence does not mention a petrol Bolero."), BOLERO).outcome == "wrong"
    assert grade(ans("The Bolero petrol has a 60 L tank."), BOLERO).outcome == "wrong"


def test_correction_forbids_values_for_a_missing_part() -> None:
    expect = {"type": "correction", "topic": "electric|fuel tank", "forbid_units": ["l"]}
    assert grade(ans("The Windsor EV is fully electric and has no fuel tank."), expect).outcome == "correct"
    assert grade(ans("The Windsor EV is electric, but has a 45 litre tank."), expect).outcome == "wrong"


def test_not_covered() -> None:
    expect = {"type": "not_covered", "forbid_units": ["l"]}
    assert (
        grade(ans("Skoda is not in our catalogue, so I don't have its boot space."), expect).outcome
        == "correct"
    )
    assert grade(ans("The Kushaq offers 385 litres of boot space."), expect).outcome == "wrong"
    assert grade(ans("The Kushaq is a compact SUV."), expect).outcome == "wrong"


def test_winner() -> None:
    expect = {"type": "winner", "keyword": "longer", "winner": "Creta Electric", "loser": "Creta"}
    assert (
        grade(ans("The Creta Electric (4340 mm) is longer than the Creta (4330 mm)."), expect).outcome
        == "correct"
    )
    assert grade(ans("The Creta is longer than the Creta Electric."), expect).outcome == "wrong"
    assert grade(ans("Both are about the same size."), expect).outcome == "abstained"


# ---------------------------------------------------------------- runner (mocked HTTP)
def fake_api(answers: dict[str, Any], calls: list[dict[str, Any]]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(200, json={"access_token": "t", "token_type": "bearer", "expires_in": 60})
        body = json.loads(request.content)
        calls.append(body | {"auth": request.headers.get("authorization")})
        reply = answers.get(body["question"])
        if isinstance(reply, int):
            return httpx.Response(reply, json={"error": "boom"})
        return httpx.Response(200, json={"conversation_id": "c-1", "intent": "spec_lookup", "answer": reply,
                                         "usage": {"input_tokens": 10, "output_tokens": 5}, "latency_ms": 7})  # fmt: skip

    return httpx.MockTransport(handler)


def client_for(transport: httpx.MockTransport, monkeypatch: pytest.MonkeyPatch) -> runner.Client:
    monkeypatch.setattr(runner, "MIN_INTERVAL_S", 0)
    monkeypatch.setattr(runner.time, "sleep", lambda _s: None)
    client = runner.Client("http://api")
    client._http = httpx.Client(base_url="http://api", transport=transport)
    client.login("e@x.test", "pw")
    return client


def test_follow_up_reuses_the_conversation_and_errors_count(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    answers = {"Tell me about the Jimny": ans("A small 4x4."), "how many can it seat?": ans("It seats 4 people."),
               "broken?": 500}  # fmt: skip
    client = client_for(fake_api(answers, calls), monkeypatch)
    follow = runner.Item("f", "follow_up", "how many can it seat?", value("seat", [(4, "seats")]), "s",
                         setup=("Tell me about the Jimny",))  # fmt: skip
    broken = runner.Item("b", "lookup", "broken?", CRETA_LENGTH, "s")

    results = [runner.run_item(client, follow), runner.run_item(client, broken)]

    assert [r.grade.outcome for r in results] == ["correct", "error"]
    assert calls[1]["conversation_id"] == "c-1" and "conversation_id" not in calls[0]
    assert all(c["auth"] == "Bearer t" for c in calls)
    assert runner.summary(results) == {"correct": 1, "wrong": 0, "abstained": 0, "error": 1, "total": 2}


def test_retries_rate_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/login"):
            return httpx.Response(200, json={"access_token": "t"})
        attempts["n"] += 1
        if attempts["n"] < 3:
            return httpx.Response(429)
        return httpx.Response(200, json={"conversation_id": "c", "answer": ans("4330 mm long")})

    client = client_for(httpx.MockTransport(handler), monkeypatch)
    result = runner.run_item(client, runner.Item("x", "lookup", "q", CRETA_LENGTH, "s"))
    assert result.grade.outcome == "correct" and attempts["n"] == 3


def test_report_never_prints_held_out_questions_or_answers() -> None:
    seen = runner.Item("seen", "lookup", "visible question", CRETA_LENGTH, "s")
    secret = runner.Item("secret", "lookup", "SECRET QUESTION", CRETA_LENGTH, "s", holdout=True)
    results = [
        runner.Result(seen, grade(ans("4330 mm long"), CRETA_LENGTH), answer=ans("4330 mm long")),
        runner.Result(
            secret, grade(ans("SECRET ANSWER 4330 mm long"), CRETA_LENGTH), answer=ans("SECRET ANSWER")
        ),
    ]
    meta = {
        "started": "now",
        "base_url": "u",
        "gold_sha": "a" * 64,
        "grader_sha": "b" * 64,
        "holdout_sha": "c" * 64,
    }
    for text in (runner.report(results, meta), runner.to_json(results, meta)):
        assert "SECRET" not in text and "secret" in text


def test_negated_value_is_not_stated_but_a_contradiction_still_fails() -> None:
    expect = value("airbag", [(6, "airbags")])
    assert grade(ans("It has 6 airbags. It does not have 12 airbags."), expect).outcome == "correct"
    assert grade(ans("It has 12 airbags, not 6 airbags."), expect).outcome == "wrong"


def test_seat_count_correction_is_recognised_but_a_data_gap_is_not() -> None:
    # Live run 2026-12-02 (run 2): a correct correction was failed because the topic pattern
    # only knew "seating capacity 4", not "seating capacity 7 ... recorded values: 4".
    item = next(i for i in runner.load_items(runner.GOLD) if i.id == "jimny-7-seater")
    fixed = ans("No Maruti Suzuki Jimny variant in AutoHub has Seating capacity 7; recorded values: 4.")
    assert grade(fixed, item.expect).outcome == "correct"
    # The first run's answer only reported a data gap; it must still fail.
    gap = ans("AutoHub's data does not contain the information needed to answer this.",
              missing=("The evidence does not contain information about a Jimny 7 seater.",))  # fmt: skip
    assert grade(gap, item.expect).outcome == "wrong"


def test_torque_range_and_weight_units() -> None:
    assert numbers("Max torque 478.5 Nm @ 1500 rpm", "nm") == [478.5]
    assert numbers("253 Nm (25.8 kgm)", "nm") == [253]
    assert numbers("ARAI range of 443 km per charge", "km") == [443]
    assert numbers("top speed 180 km/h, mileage 20 km/l", "km") == []  # speed and mileage are not ranges
    assert numbers("kerb weight 1,645 kg", "kg") == [1645]
    assert numbers("26.6 km/kg and 25.8 kgm", "kg") == []


def test_roxx_seat_correction_is_recognised() -> None:
    # Run 2026-12-02 (v2.5): same false negative as jimny-7-seater; the item moved to the visible set.
    item = next(i for i in runner.load_items(runner.GOLD) if i.id == "h-roxx-7seat")
    fixed = ans("No Mahindra Thar Roxx variant in AutoHub has Seating capacity 7; recorded values: 5.")
    assert grade(fixed, item.expect).outcome == "correct"
    gap = ans(
        "AutoHub's data does not contain the information.",
        missing=("The evidence does not mention a 7 seater.",),
    )
    assert grade(gap, item.expect).outcome == "wrong"


def test_engine_speed_and_angle_units() -> None:
    # v2.6: gold items for engine speed and approach/departure angles.
    assert numbers("Max output 139 kW @ 6600 rpm", "rpm") == [6600]
    assert numbers("peak power at 6,600 r/min", "rpm") == [6600]
    assert numbers("Approach angle: 29.2° and departure 25.2 degrees", "deg") == [29.2, 25.2]
    assert numbers("Approach angle 26.5◦", "deg") == [26.5]
    assert numbers("0.51 rad / 0.44 radians", "rad") == [0.51, 0.44]
    assert numbers("the radar and radiator grille", "rad") == []
