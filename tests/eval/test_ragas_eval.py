"""The Ragas evaluation: valid gold set, sample building and report maths (no network, no Ragas)."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from tools.independent_eval.__main__ import ApiError
from tools.ragas_eval import __main__ as runner
from tools.ragas_eval.scoring import (
    CATEGORIES,
    METRICS,
    Item,
    Result,
    Usage,
    build_sample,
    clean,
    contexts,
    cost_inr,
    is_flagged,
    load_items,
    metric_summary,
    report,
    validate,
)

PACKAGE = Path(runner.__file__).resolve().parent
REPO = PACKAGE.parents[1]
BROCHURES = REPO / "data" / "brochures"
HOLDOUT = REPO / "data" / "eval" / "ragas_holdout.json"


def item(**changes: Any) -> Item:
    base: dict[str, Any] = {
        "id": "x",
        "category": "descriptive",
        "question": "What is special about the Creta Knight?",
        "reference": "All-black exteriors.",
        "source": "Hyundai Creta 483b8a p10",
    }
    return Item(**(base | changes))


def reply(
    *texts: str, missing: tuple[str, ...] = (), evidence: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "intent": "descriptive",
        "latency_ms": 1200,
        "answer": {
            "segments": [{"kind": "sourced_info", "text": t, "evidence_ids": ["E1"]} for t in texts],
            "missing": list(missing),
        },
        "evidence": evidence or [],
    }


# ---------------------------------------------------------------- independence
def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in tree.body:  # module level only: judge.py is imported lazily inside main()
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names.append(node.module or "")
    return names


def test_package_never_imports_the_application() -> None:
    for path in PACKAGE.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = (
                [a.name for a in node.names] if isinstance(node, ast.Import)
                else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            )  # fmt: skip
            assert not any(n == "autohub" or n.startswith("autohub.") for n in names), path.name


def test_only_the_judge_imports_ragas() -> None:
    for path in PACKAGE.glob("*.py"):
        uses_ragas = any(n == "ragas" or n.startswith("ragas.") for n in _imports(path))
        assert uses_ragas == (path.name == "judge.py"), path.name


def test_judge_turns_ragas_telemetry_off_before_importing_it() -> None:
    source = (PACKAGE / "judge.py").read_text(encoding="utf-8")
    assert source.index('os.environ["RAGAS_DO_NOT_TRACK"] = "true"') < source.index("from ragas")


# ---------------------------------------------------------------- gold set
def test_gold_set_is_valid_and_sourced() -> None:
    items = load_items(runner.GOLD)
    assert len(items) >= 25
    assert {i.category for i in items} == CATEGORIES
    raw = runner.GOLD.read_text(encoding="utf-8").lower()
    assert "autohub_dev" not in raw and "select " not in raw  # truth never comes from the database


def test_gold_sources_name_existing_brochures() -> None:
    if not BROCHURES.is_dir():
        pytest.skip("brochure PDFs are not in this checkout (data/ is git-ignored)")
    prefixes = {p.name[:6] for p in BROCHURES.glob("*.pdf")}
    for gold in load_items(runner.GOLD):
        cited = [
            w
            for w in gold.source.replace(":", " ").split()
            if len(w) == 6 and all(c in "0123456789abcdef" for c in w)
        ]
        assert cited, f"{gold.id}: source names no brochure"
        assert set(cited) <= prefixes, f"{gold.id}: unknown brochure {cited}"


def test_holdout_ids_do_not_clash_with_visible_ids() -> None:
    if not HOLDOUT.is_file():
        pytest.skip("held-out file is not in this checkout")
    validate(load_items(runner.GOLD) + load_items(HOLDOUT, holdout=True))


@pytest.mark.parametrize(
    ("items", "message"),
    [
        ([item(), item()], "duplicate id"),
        ([item(category="guess")], "unknown category"),
        ([item(reference=" ")], "required"),
        ([item(source="")], "required"),
    ],
)
def test_validate_rejects_bad_items(items: list[Item], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate(items)


# ---------------------------------------------------------------- samples
def test_contexts_keep_retrieval_order_and_drop_notes_and_blanks() -> None:
    evidence = [
        {"id": "E1", "kind": "brochure_fact", "text": "Creta Knight — black alloys"},
        {"id": "N1", "kind": "note", "text": "No data on top speed"},
        {"id": "E2", "kind": "sourced", "text": "  "},
        {"id": "E3", "kind": "catalogue", "text": "Creta Knight — red calipers"},
    ]
    assert contexts(evidence) == ("Creta Knight — black alloys", "Creta Knight — red calipers")


def test_sample_reads_what_the_user_sees() -> None:
    sample = build_sample(
        item(),
        reply(
            "It has black alloys",
            missing=("Top speed is not listed",),
            evidence=[{"kind": "brochure_fact", "text": "t"}],
        ),
    )
    assert sample.user_input == item().question
    assert "black alloys" in sample.response and "Top speed is not listed" in sample.response
    assert sample.retrieved_contexts == ("t",)
    assert sample.reference == item().reference


def test_ask_records_api_errors_as_failed_items() -> None:
    class Down:
        def ask(self, question: str, conversation_id: str | None = None) -> dict[str, Any]:
            raise ApiError("HTTP 503: unavailable")

    result = runner.ask(Down(), item())  # type: ignore[arg-type]
    assert result.error == "HTTP 503: unavailable" and result.sample is None


def test_ask_runs_setup_turns_in_the_same_conversation() -> None:
    calls: list[tuple[str, str | None]] = []

    class Api:
        def ask(self, question: str, conversation_id: str | None = None) -> dict[str, Any]:
            calls.append((question, conversation_id))
            return reply("ok") | {"conversation_id": "c1"}

    result = runner.ask(Api(), item(setup=("Tell me about the Creta",)))  # type: ignore[arg-type]
    assert calls == [("Tell me about the Creta", None), (item().question, "c1")]
    assert result.sample is not None and result.intent == "descriptive" and result.latency_ms == 1200


# ---------------------------------------------------------------- scores and report
def scored(id: str, holdout: bool = False, **scores: float | None) -> Result:
    r = Result(item(id=id, holdout=holdout))
    r.sample = build_sample(r.item, reply("answer text"))
    base: dict[str, float | None] = dict.fromkeys(METRICS, 1.0)
    r.scores = base | scores
    return r


def test_nan_means_nothing_to_judge() -> None:
    assert clean(float("nan")) is None and clean(0.25) == 0.25 and clean(None) is None


def test_errors_score_zero_and_nothing_to_judge_is_not_counted() -> None:
    ok = scored("a", faithfulness=1.0)
    empty = scored("b", faithfulness=None)
    empty.notes["faithfulness"] = "nothing to judge"
    judge_error = scored("c", faithfulness=None)
    judge_error.notes["faithfulness"] = "error: TimeoutError"
    api_error = Result(item(id="d"), error="HTTP 500")
    summary = metric_summary([ok, empty, judge_error, api_error], "faithfulness")
    assert summary == {"mean": pytest.approx(1 / 3), "n": 3, "below": 2, "unscored": 1}


def test_flags_low_scores_and_errors() -> None:
    assert not is_flagged(scored("a"))
    assert is_flagged(scored("b", faithfulness=0.8))  # any unsupported claim
    assert not is_flagged(scored("c", context_recall=0.5))  # at the threshold
    errored = scored("d")
    errored.notes["context_precision"] = "error: boom"
    assert is_flagged(errored)


def test_cost_in_rupees() -> None:
    usage = Usage()
    usage.add(1_000_000, 0)
    usage.add(0, 100_000)
    assert usage.calls == 2
    assert cost_inr(usage, usd_in=1.5, usd_out=9.0, inr_per_usd=88.0) == pytest.approx((1.5 + 0.9) * 88.0)


def test_report_withholds_held_out_questions_and_answers() -> None:
    visible = scored("visible-one", faithfulness=0.5)
    held = scored("held-one", holdout=True)
    held.item = item(id="held-one", question="SECRET QUESTION", reference="SECRET REF", holdout=True)
    held.sample = build_sample(held.item, reply("SECRET ANSWER"))
    meta = {
        "started": "now", "base_url": "http://x", "judge_model": "m", "precision_k": "10", "gold_sha": "a" * 64,
        "code_sha": "b" * 64, "judge_calls": "1", "judge_input_tokens": "1", "judge_output_tokens": "1",
        "judge_cost_inr": "0.1", "price_note": "p",
    }  # fmt: skip
    text = report([visible, held], meta)
    assert "SECRET" not in text and "`held-one`" in text
    assert "## Flagged visible items (1)" in text and "visible-one" in text
    data = json.loads(runner.to_json([visible, held], meta))
    held_row = next(r for r in data["results"] if r["id"] == "held-one")
    assert "question" not in held_row and "response" not in held_row
