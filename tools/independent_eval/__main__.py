"""Independent, black-box evaluation of the AutoHub assistant over its HTTP API.

Why a second evaluation: ``tools.run_adversarial_eval`` and ``tools.run_rag_eval``
take their ground truth from the same database the assistant answers from, call
``ask()`` in-process, grade only the segments the app itself labels as facts,
drop errored items from the score, and can re-score old answers with edited
checks. A wrong value the extraction wrote into the database is therefore
"correct" for them, and the checks drift towards whatever the app does.

This evaluation removes each of those couplings:

- **truth from outside the app**: ``gold.json`` answers were read by hand from the
  brochure PDFs, never from the database or the LLM extraction;
- **black box**: questions go to ``POST /api/v1/assistant/ask`` as a signed-in
  user; follow-ups reuse the returned ``conversation_id``. No ``autohub`` imports
  (a test enforces it);
- **the user's view**: the grader reads every segment plus the "missing" notes,
  not the app's labels, evidence or verifier flags;
- **errors count**: a timeout or HTTP error is a failed item, never dropped;
- **frozen**: the report records the sha256 of ``gold.json`` and ``grader.py``;
  there is no re-scoring of saved answers;
- **held out**: ``--holdout FILE`` (same format, kept outside the repo) is scored
  separately and its questions and answers are never printed.

    AUTOHUB_EVAL_EMAIL=... AUTOHUB_EVAL_PASSWORD=... python -m tools.independent_eval
    python -m tools.independent_eval --list
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import statistics
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from tools.independent_eval.grader import UNITS, Grade, grade

HERE = Path(__file__).resolve().parent
GOLD = HERE / "gold.json"
GRADER = HERE / "grader.py"
REPORTS = HERE.parents[1] / "docs" / "V2" / "reports"
TYPES = frozenset({"value", "all_values", "correction", "not_covered", "winner"})
# The API allows 20 questions a minute per client; stay under it.
MIN_INTERVAL_S = 3.5
RETRY_STATUS = frozenset({429, 502, 503, 504})


# ---------------------------------------------------------------- gold set
@dataclass(frozen=True)
class Item:
    id: str
    category: str
    question: str
    expect: dict[str, Any]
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
            expect=raw["expect"],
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
        if not item.question.strip() or not item.source.strip():
            raise ValueError(f"{where}: question and source are required")
        kind = item.expect.get("type")
        if kind not in TYPES:
            raise ValueError(f"{where}: unknown expect type {kind!r}")
        if kind in ("value", "all_values"):
            if not item.expect.get("accept") or not item.expect.get("spec"):
                raise ValueError(f"{where}: value items need 'spec' and 'accept'")
            units = {a["unit"] for a in item.expect["accept"]} | set(item.expect.get("conflict_units", []))
            if not units <= UNITS:
                raise ValueError(f"{where}: unknown unit in {sorted(units - UNITS)}")
        if kind == "correction" and not item.expect.get("topic"):
            raise ValueError(f"{where}: correction items need 'topic'")
        if kind == "winner" and not {"winner", "loser", "keyword"} <= item.expect.keys():
            raise ValueError(f"{where}: winner items need 'winner', 'loser' and 'keyword'")
        if not set(item.expect.get("forbid_units", [])) <= UNITS:
            raise ValueError(f"{where}: unknown unit in forbid_units")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------- HTTP client
class ApiError(Exception):
    pass


@dataclass
class Client:
    base_url: str
    token: str | None = None
    timeout: float = 120.0
    retries: int = 3
    _last: float = 0.0
    _http: httpx.Client = field(init=False)

    def __post_init__(self) -> None:
        self._http = httpx.Client(base_url=self.base_url.rstrip("/"), timeout=self.timeout)

    def close(self) -> None:
        self._http.close()

    def login(self, email: str, password: str) -> None:
        response = self._http.post("/api/v1/auth/login", data={"username": email, "password": password})
        if response.status_code != 200:
            raise ApiError(f"login failed: HTTP {response.status_code}")
        self.token = response.json()["access_token"]

    def ask(self, question: str, conversation_id: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"question": question}
        if conversation_id:
            body["conversation_id"] = conversation_id
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        for attempt in range(self.retries + 1):
            wait = MIN_INTERVAL_S - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                response = self._http.post("/api/v1/assistant/ask", json=body, headers=headers)
            except httpx.TransportError as exc:
                if attempt == self.retries:
                    raise ApiError(f"{type(exc).__name__}: {exc}") from exc
                time.sleep(2 ** (attempt + 2))
                continue
            if response.status_code in RETRY_STATUS and attempt < self.retries:
                time.sleep(2 ** (attempt + 2))
                continue
            if response.status_code != 200:
                raise ApiError(f"HTTP {response.status_code}: {response.text[:200]}")
            result: dict[str, Any] = response.json()
            return result
        raise ApiError("retries exhausted")


# ---------------------------------------------------------------- running
@dataclass
class Result:
    item: Item
    grade: Grade
    answer: dict[str, Any] | None = None
    intent: str | None = None
    latency_ms: int = 0
    tokens: int = 0
    error: str | None = None


def run_item(client: Client, item: Item) -> Result:
    try:
        conversation: str | None = None
        for turn in item.setup:  # earlier turns of the same chat; not graded
            conversation = str(client.ask(turn, conversation)["conversation_id"])
        reply = client.ask(item.question, conversation)
    except ApiError as exc:
        return Result(item, Grade("error", "no answer"), error=str(exc)[:300])
    answer = reply.get("answer")
    return Result(
        item,
        grade(answer, item.expect),
        answer=answer,
        intent=reply.get("intent"),
        latency_ms=int(reply.get("latency_ms") or 0),
        tokens=sum(int(v) for v in (reply.get("usage") or {}).values()),
    )


# ---------------------------------------------------------------- report
def _pct(n: int, d: int) -> str:
    return f"{n}/{d} ({100 * n / d:.0f}%)" if d else "n/a"


def summary(results: Sequence[Result]) -> dict[str, int]:
    counts = Counter(r.grade.outcome for r in results)
    return {k: counts.get(k, 0) for k in ("correct", "wrong", "abstained", "error")} | {"total": len(results)}


def report(results: Sequence[Result], meta: dict[str, str]) -> str:
    dev = [r for r in results if not r.item.holdout]
    held = [r for r in results if r.item.holdout]
    lines = [
        f"# Independent assistant evaluation — {meta['started']}",
        "",
        f"API `{meta['base_url']}` · gold `{meta['gold_sha'][:12]}` · grader `{meta['grader_sha'][:12]}`"
        + (f" · holdout `{meta['holdout_sha'][:12]}`" if meta.get("holdout_sha") else ""),
        "",
        "Ground truth was read from the brochures, not from the app's database. Errors count as failures.",
        "",
        "| Set | Correct | Wrong (hallucinated / false premise accepted) | Abstained | Error |",
        "|---|---|---|---|---|",
    ]
    for name, group in (("All", list(results)), ("Visible", dev), ("Held out", held)):
        if group:
            s = summary(group)
            lines.append(
                f"| {name} | {_pct(s['correct'], s['total'])} | {_pct(s['wrong'], s['total'])} "
                f"| {_pct(s['abstained'], s['total'])} | {_pct(s['error'], s['total'])} |"
            )
    ran = [r for r in results if r.error is None]
    if ran:
        latencies = sorted(r.latency_ms for r in ran)
        lines += [
            "",
            f"Median latency {statistics.median(latencies):.0f} ms · p90 "
            f"{latencies[int(0.9 * (len(latencies) - 1))]} ms · mean tokens {statistics.mean(r.tokens for r in ran):.0f}",
        ]
    lines += [
        "",
        "## By category (visible set)",
        "",
        "| Category | Correct | Wrong | Abstained | Error |",
        "|---|---|---|---|---|",
    ]
    by_cat: dict[str, list[Result]] = defaultdict(list)
    for r in dev:
        by_cat[r.item.category].append(r)
    for category, group in sorted(by_cat.items()):
        s = summary(group)
        lines.append(
            f"| {category} | {_pct(s['correct'], s['total'])} | {s['wrong']} | {s['abstained']} | {s['error']} |"
        )
    lines += ["", "## Visible items", ""]
    for r in dev:
        lines.append(f"### {r.grade.outcome.upper()} · {r.item.category} · `{r.item.id}`")
        lines.append(
            f"- question: {r.item.question}"
            + (f" (after: {' / '.join(r.item.setup)})" if r.item.setup else "")
        )
        lines.append(f"- source: {r.item.source}")
        lines.append(f"- verdict: {r.error or r.grade.reason}; intent `{r.intent}`")
        for segment in (r.answer or {}).get("segments", []):
            lines.append(f"- answer: {segment.get('text', '')}")
        for note in (r.answer or {}).get("missing", []):
            lines.append(f"- missing: {note}")
        lines.append("")
    if held:
        lines += ["## Held-out items (questions and answers withheld)", ""]
        lines += [f"- `{r.item.id}`: {r.grade.outcome}" for r in held]
    return "\n".join(lines) + "\n"


def to_json(results: Sequence[Result], meta: dict[str, str]) -> str:
    rows = []
    for r in results:
        row: dict[str, Any] = {"id": r.item.id, "category": r.item.category, "holdout": r.item.holdout,
                               "outcome": r.grade.outcome, "reason": r.grade.reason, "error": r.error,
                               "latency_ms": r.latency_ms, "tokens": r.tokens}  # fmt: skip
        if not r.item.holdout:
            row |= {"question": r.item.question, "intent": r.intent, "answer": r.answer}
        rows.append(row)
    return json.dumps({"meta": meta, "results": rows}, indent=2, ensure_ascii=False)


# ---------------------------------------------------------------- CLI
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Independent black-box evaluation of the assistant")
    parser.add_argument("--base-url", default=os.environ.get("AUTOHUB_EVAL_URL", "http://127.0.0.1:8001"))
    parser.add_argument("--gold", type=Path, default=GOLD)
    parser.add_argument("--holdout", type=Path, help="extra gold file kept outside the repo; never printed")
    parser.add_argument("--only", help="comma-separated item ids or categories")
    parser.add_argument(
        "--list", action="store_true", help="validate and list the visible items; no API calls"
    )
    parser.add_argument("--out", type=Path, default=REPORTS)
    args = parser.parse_args(argv)

    items = load_items(args.gold)
    if args.holdout:
        items += load_items(args.holdout, holdout=True)
        validate(items)  # ids must stay unique across both files
    if args.only:
        wanted = {w.strip() for w in args.only.split(",")}
        items = [i for i in items if i.id in wanted or i.category in wanted]
    if args.list:
        for item in items:
            if not item.holdout:
                print(f"{item.category:16} {item.id:28} {item.question}")
        held = sum(i.holdout for i in items)
        print(f"{len(items)} items ({held} held out), {sum(1 + len(i.setup) for i in items)} API questions")
        return 0

    email, password = os.environ.get("AUTOHUB_EVAL_EMAIL"), os.environ.get("AUTOHUB_EVAL_PASSWORD")
    if not email or not password:
        print(
            "set AUTOHUB_EVAL_EMAIL and AUTOHUB_EVAL_PASSWORD (a signed-in user avoids the anonymous limit)"
        )
        return 2
    meta = {
        "started": f"{datetime.now(UTC):%Y-%m-%d %H:%M} UTC",
        "base_url": args.base_url,
        "gold_sha": sha256(args.gold),
        "grader_sha": sha256(GRADER),
    }
    if args.holdout:
        meta["holdout_sha"] = sha256(args.holdout)
    client = Client(args.base_url)
    try:
        client.login(email, password)
        results = []
        for number, item in enumerate(items, 1):
            results.append(run_item(client, item))
            label = "held-out item" if item.holdout else item.id
            print(f"[{number}/{len(items)}] {label}: {results[-1].grade.outcome}", flush=True)
    finally:
        client.close()

    args.out.mkdir(parents=True, exist_ok=True)
    stem = f"independent_eval_{datetime.now(UTC):%Y%m%dT%H%M%S}"
    text = report(results, meta)
    (args.out / f"{stem}.md").write_text(text, encoding="utf-8")
    (args.out / f"{stem}.json").write_text(to_json(results, meta), encoding="utf-8")
    print(text.split("## By category")[0])
    print(f"report: {args.out / stem}.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
