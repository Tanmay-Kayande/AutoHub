"""Ragas evaluation of the assistant's free-text answers, black box over the HTTP API.

The independent evaluation grades numbers exactly; this one measures what it cannot:

- **faithfulness**: is every claim in the answer supported by the passages the API returned?
- **context recall**: do the returned passages contain what the brochure reference says?
- **context precision**: are the relevant passages ranked near the top (top ``--precision-k``)?
- **factual correctness**: does the answer agree with the brochure reference (claim-level F1)?

References in ``gold.json`` were written by hand from the brochure PDFs. Questions go to
``POST /api/v1/assistant/ask`` as a signed-in user, all of them first, then the judge
scores the saved answers. ``--holdout FILE`` (same format, kept outside the repo) is
scored separately and never printed.

Runs in its own venv (Ragas is not an app dependency)::

    uv venv .venv-eval --python 3.12
    uv pip install --python .venv-eval -r tools/ragas_eval/requirements.txt
    .venv-eval/Scripts/python -m tools.ragas_eval --list
    .venv-eval/Scripts/python -m tools.ragas_eval --dry-run --limit 3   # API only, no judge
    .venv-eval/Scripts/python -m tools.ragas_eval --holdout data/eval/ragas_holdout.json

Needs ``AUTOHUB_EVAL_EMAIL``/``AUTOHUB_EVAL_PASSWORD`` and, for the judge,
``GEMINI_API_KEY`` (plus ``GEMINI_USE_VERTEXAI=true`` for a Vertex AI key).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from tools.independent_eval.__main__ import ApiError, Client
from tools.ragas_eval.scoring import (
    Item,
    Result,
    Usage,
    build_sample,
    cost_inr,
    load_items,
    report,
    sha256,
    to_json,
    validate,
)

HERE = Path(__file__).resolve().parent
GOLD = HERE / "gold.json"
REPORTS = HERE.parents[1] / "docs" / "V2" / "reports"
DEFAULT_JUDGE = "gemini-3.5-flash"  # stronger than the assistant's gemini-3.5-flash-lite


def code_sha() -> str:
    digest = hashlib.sha256()
    for name in ("scoring.py", "judge.py", "__main__.py"):
        digest.update((HERE / name).read_bytes())
    return digest.hexdigest()


def ask(client: Client, item: Item) -> Result:
    result = Result(item)
    try:
        conversation: str | None = None
        for turn in item.setup:  # earlier turns of the same chat; not scored
            conversation = str(client.ask(turn, conversation)["conversation_id"])
        reply = client.ask(item.question, conversation)
    except ApiError as exc:
        result.error = str(exc)[:300]
        return result
    result.sample = build_sample(item, reply)
    result.intent = reply.get("intent")
    result.latency_ms = int(reply.get("latency_ms") or 0)
    return result


async def judge_all(results: list[Result], model: str, precision_k: int, concurrency: int) -> Usage:
    from tools.ragas_eval.judge import Judge  # Ragas is only needed when judging

    judge = Judge(model, precision_k=precision_k, concurrency=concurrency)
    done = 0

    async def one(result: Result) -> None:
        nonlocal done
        await judge.score(result)
        done += 1
        label = "held-out item" if result.item.holdout else result.item.id
        print(f"[judge {done}/{len(results)}] {label}", flush=True)

    await asyncio.gather(*(one(r) for r in results))
    return judge.usage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ragas evaluation of the assistant's free-text answers")
    parser.add_argument("--base-url", default=os.environ.get("AUTOHUB_EVAL_URL", "http://127.0.0.1:8001"))
    parser.add_argument("--gold", type=Path, default=GOLD)
    parser.add_argument("--holdout", type=Path, help="extra gold file kept outside the repo; never printed")
    parser.add_argument("--only", help="comma-separated item ids or categories")
    parser.add_argument("--limit", type=int, help="first N items only")
    parser.add_argument("--list", action="store_true", help="validate and list the visible items; no calls")
    parser.add_argument(
        "--dry-run", action="store_true", help="ask the API and print samples; no judge calls"
    )
    parser.add_argument("--judge-model", default=DEFAULT_JUDGE)
    parser.add_argument("--precision-k", type=int, default=10, help="passages scored for context precision")
    parser.add_argument("--concurrency", type=int, default=4, help="judge calls in flight")
    # Judge price in USD per 1M tokens (Vertex AI gemini-3.5-flash, standard tier) and the exchange rate.
    parser.add_argument("--usd-in", type=float, default=1.50)
    parser.add_argument("--usd-out", type=float, default=9.00)
    parser.add_argument("--inr-per-usd", type=float, default=88.0)
    parser.add_argument("--out", type=Path, default=REPORTS)
    args = parser.parse_args(argv)

    items = load_items(args.gold)
    if args.holdout:
        items += load_items(args.holdout, holdout=True)
        validate(items)  # ids must stay unique across both files
    if args.only:
        wanted = {w.strip() for w in args.only.split(",")}
        items = [i for i in items if i.id in wanted or i.category in wanted]
    if args.limit is not None:
        items = items[: args.limit]
    if args.list:
        for item in items:
            if not item.holdout:
                print(f"{item.category:15} {item.id:34} {item.question}")
        print(f"{len(items)} items ({sum(i.holdout for i in items)} held out)")
        return 0

    email, password = os.environ.get("AUTOHUB_EVAL_EMAIL"), os.environ.get("AUTOHUB_EVAL_PASSWORD")
    if not email or not password:
        print(
            "set AUTOHUB_EVAL_EMAIL and AUTOHUB_EVAL_PASSWORD (a signed-in user avoids the anonymous limit)"
        )
        return 2

    started = f"{datetime.now(UTC):%Y-%m-%d %H:%M} UTC"
    client = Client(args.base_url)
    try:
        client.login(email, password)
        results = []
        for number, item in enumerate(items, 1):
            results.append(ask(client, item))
            label = "held-out item" if item.holdout else item.id
            print(
                f"[ask {number}/{len(items)}] {label}: {'error' if results[-1].error else 'ok'}", flush=True
            )
    finally:
        client.close()

    if args.dry_run:
        for r in results:
            if r.item.holdout:
                continue
            print(f"\n## {r.item.id} · intent {r.intent} · error {r.error}")
            if r.sample:
                print(f"response: {r.sample.response}")
                print(f"passages ({len(r.sample.retrieved_contexts)}):")
                for text in r.sample.retrieved_contexts[: args.precision_k]:
                    print(f"  - {text[:200]}")
        return 0

    usage = asyncio.run(judge_all(results, args.judge_model, args.precision_k, args.concurrency))
    inr = cost_inr(usage, usd_in=args.usd_in, usd_out=args.usd_out, inr_per_usd=args.inr_per_usd)
    meta = {
        "started": started,
        "base_url": args.base_url,
        "judge_model": args.judge_model,
        "precision_k": str(args.precision_k),
        "gold_sha": sha256(args.gold),
        "code_sha": code_sha(),
        "judge_calls": str(usage.calls),
        "judge_input_tokens": str(usage.input_tokens),
        "judge_output_tokens": str(usage.output_tokens),
        "judge_cost_inr": f"{inr:.1f}",
        "price_note": f"${args.usd_in}/${args.usd_out} per 1M in/out, ₹{args.inr_per_usd}/$",
    }
    if args.holdout:
        meta["holdout_sha"] = sha256(args.holdout)

    args.out.mkdir(parents=True, exist_ok=True)
    stem = f"ragas_eval_{datetime.now(UTC):%Y%m%dT%H%M%S}"
    text = report(results, meta)
    (args.out / f"{stem}.md").write_text(text, encoding="utf-8")
    (args.out / f"{stem}.json").write_text(to_json(results, meta), encoding="utf-8")
    print(text.split("## By category")[0])
    print(f"report: {args.out / stem}.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
