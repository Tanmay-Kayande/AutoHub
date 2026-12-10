"""Gold items, judge samples and the report. Pure: no Ragas, no network, no application imports.

A sample is what the user saw: ``response`` is every answer segment plus the "missing"
notes (the same text the independent grader reads); ``retrieved_contexts`` are the
evidence texts the API returned, notes excluded, in the order retrieval ranked them.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tools.independent_eval.grader import answer_text

METRICS = ("faithfulness", "context_recall", "context_precision", "factual_correctness")
CATEGORIES = frozenset(
    {"feature_lookup", "feature_list", "descriptive", "false_premise", "near_twin", "comparison"}
)
# Below this a score is flagged in the report.
THRESHOLDS = {
    "faithfulness": 1.0,
    "context_recall": 0.5,
    "context_precision": 0.5,
    "factual_correctness": 0.5,
}


@dataclass(frozen=True)
class Item:
    id: str
    category: str
    question: str
    reference: str
    source: str
    setup: tuple[str, ...] = ()
    holdout: bool = False


def load_items(path: Path, *, holdout: bool = False) -> list[Item]:
    data = json.loads(path.read_text(encoding="utf-8"))
    items = [
        Item(
            id=raw["id"],
            category=raw["category"],
            question=raw["question"],
            reference=raw["reference"],
            source=raw["source"],
            setup=tuple(raw.get("setup", ())),
            holdout=holdout,
        )
        for raw in data["items"]
    ]
    validate(items)
    return items


def validate(items: Sequence[Item]) -> None:
    """Reject a malformed gold set before any paid call."""
    seen: set[str] = set()
    for item in items:
        where = f"gold item {item.id!r}"
        if item.id in seen:
            raise ValueError(f"{where}: duplicate id")
        seen.add(item.id)
        if not (item.question.strip() and item.reference.strip() and item.source.strip()):
            raise ValueError(f"{where}: question, reference and source are required")
        if item.category not in CATEGORIES:
            raise ValueError(f"{where}: unknown category {item.category!r}")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass(frozen=True)
class Sample:
    user_input: str
    response: str
    retrieved_contexts: tuple[str, ...]
    reference: str


def contexts(evidence: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    """Evidence texts in retrieval order; "note" items say what is missing, they are not retrieved text."""
    return tuple(
        str(e["text"]).strip()
        for e in evidence
        if e.get("kind") != "note" and str(e.get("text") or "").strip()
    )


def build_sample(item: Item, reply: Mapping[str, Any]) -> Sample:
    return Sample(
        user_input=item.question,
        response=answer_text(reply.get("answer") or {}),
        retrieved_contexts=contexts(reply.get("evidence") or []),
        reference=item.reference,
    )


@dataclass
class Result:
    item: Item
    sample: Sample | None = None
    intent: str | None = None
    latency_ms: int = 0
    error: str | None = None  # the API gave no answer
    scores: dict[str, float | None] = field(default_factory=dict)  # None: no score (see notes)
    notes: dict[str, str] = field(default_factory=dict)  # metric -> why it has no score


def clean(value: float | None) -> float | None:
    """Ragas returns NaN when a metric has nothing to judge (an answer with no claims)."""
    if value is None or math.isnan(value):
        return None
    return float(value)


# ---------------------------------------------------------------- cost
@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0  # thinking tokens included: they are billed as output

    def add(self, input_tokens: int, output_tokens: int) -> None:
        self.calls += 1
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens


def cost_inr(usage: Usage, *, usd_in: float, usd_out: float, inr_per_usd: float) -> float:
    """Prices are USD per 1M tokens."""
    usd = usage.input_tokens / 1e6 * usd_in + usage.output_tokens / 1e6 * usd_out
    return usd * inr_per_usd


# ---------------------------------------------------------------- report
def metric_summary(results: Sequence[Result], metric: str) -> dict[str, Any]:
    """Mean over items that could be scored. An API or judge error scores 0: it is never dropped."""
    values: list[float] = []
    unscored = 0
    for r in results:
        value = r.scores.get(metric)
        if r.error is not None or r.notes.get(metric, "").startswith("error"):
            values.append(0.0)
        elif value is None:
            unscored += 1
        else:
            values.append(value)
    low = sum(v < THRESHOLDS[metric] for v in values)
    return {
        "mean": statistics.mean(values) if values else None,
        "n": len(values),
        "below": low,
        "unscored": unscored,
    }


def _fmt(summary: Mapping[str, Any]) -> str:
    if summary["mean"] is None:
        return "n/a"
    extra = f", {summary['unscored']} n/a" if summary["unscored"] else ""
    return f"{summary['mean']:.2f} ({summary['below']}/{summary['n']} low{extra})"


def _score(value: float | None, note: str | None) -> str:
    return f"{value:.2f}" if value is not None else f"n/a ({note})" if note else "n/a"


def report(results: Sequence[Result], meta: Mapping[str, str]) -> str:
    visible = [r for r in results if not r.item.holdout]
    held = [r for r in results if r.item.holdout]
    lines = [
        f"# Ragas evaluation of free-text answers — {meta['started']}",
        "",
        f"API `{meta['base_url']}` · judge `{meta['judge_model']}` · gold `{meta['gold_sha'][:12]}` · "
        f"code `{meta['code_sha'][:12]}`"
        + (f" · holdout `{meta['holdout_sha'][:12]}`" if meta.get("holdout_sha") else ""),
        "",
        "References were written from the brochures, not from the app's database. The judge is an LLM: "
        "check its verdicts against the calibration labels before trusting a score. API and judge errors "
        f"score 0. Context precision covers the top {meta['precision_k']} retrieved passages.",
        "",
        f"Judge usage: {meta['judge_calls']} calls, {meta['judge_input_tokens']} input + "
        f"{meta['judge_output_tokens']} output tokens ≈ ₹{meta['judge_cost_inr']} ({meta['price_note']})",
        "",
        "| Set | Items | Errors | " + " | ".join(METRICS) + " |",
        "|---|---|---|" + "---|" * len(METRICS),
    ]
    for name, group in (("All", list(results)), ("Visible", visible), ("Held out", held)):
        if group:
            errors = sum(r.error is not None for r in group)
            cells = " | ".join(_fmt(metric_summary(group, m)) for m in METRICS)
            lines.append(f"| {name} | {len(group)} | {errors} | {cells} |")
    lines += [
        "",
        "Cells: mean (items below the flag threshold / items scored, n/a = nothing to judge). Thresholds: "
        + ", ".join(f"{m} < {t}" for m, t in THRESHOLDS.items())
        + ".",
        "",
        "## By category (visible set)",
        "",
        "| Category | Items | " + " | ".join(METRICS) + " |",
        "|---|---|" + "---|" * len(METRICS),
    ]
    by_cat: dict[str, list[Result]] = defaultdict(list)
    for r in visible:
        by_cat[r.item.category].append(r)
    for category, group in sorted(by_cat.items()):
        cells = " | ".join(_fmt(metric_summary(group, m)) for m in METRICS)
        lines.append(f"| {category} | {len(group)} | {cells} |")

    flagged = [r for r in visible if is_flagged(r)]
    lines += ["", f"## Flagged visible items ({len(flagged)})", ""]
    for r in flagged:
        lines += _item_lines(r)
    lines += ["## All visible items", ""]
    for r in visible:
        if r not in flagged:
            lines += _item_lines(r)
    if held:
        lines += ["## Held-out items (questions and answers withheld)", ""]
        for r in held:
            cells = ", ".join(f"{m} {_score(r.scores.get(m), r.notes.get(m))}" for m in METRICS)
            lines.append(f"- `{r.item.id}`: " + (f"error {r.error}" if r.error else cells))
    return "\n".join(lines) + "\n"


def is_flagged(r: Result) -> bool:
    if r.error is not None or any(r.notes.get(m, "").startswith("error") for m in METRICS):
        return True
    return any((v := r.scores.get(m)) is not None and v < THRESHOLDS[m] for m in METRICS)


def _item_lines(r: Result) -> list[str]:
    out = [f"### {r.item.category} · `{r.item.id}`", f"- question: {r.item.question}"]
    out.append(f"- source: {r.item.source}")
    if r.error:
        return [*out, f"- error: {r.error}", ""]
    out.append(
        f"- intent `{r.intent}` · {len(r.sample.retrieved_contexts) if r.sample else 0} passages · "
        + ", ".join(f"{m} {_score(r.scores.get(m), r.notes.get(m))}" for m in METRICS)
    )
    if r.sample:
        out.append(f"- answer: {r.sample.response}")
        out.append(f"- reference: {r.item.reference}")
    return [*out, ""]


def to_json(results: Sequence[Result], meta: Mapping[str, str]) -> str:
    rows = []
    for r in results:
        row: dict[str, Any] = {
            "id": r.item.id,
            "category": r.item.category,
            "holdout": r.item.holdout,
            "error": r.error,
            "scores": r.scores,
            "notes": r.notes,
            "latency_ms": r.latency_ms,
        }
        if not r.item.holdout and r.sample is not None:
            row |= {
                "question": r.item.question,
                "intent": r.intent,
                "response": r.sample.response,
                "contexts": list(r.sample.retrieved_contexts),
            }
        rows.append(row)
    return json.dumps({"meta": dict(meta), "results": rows}, indent=2, ensure_ascii=False)
