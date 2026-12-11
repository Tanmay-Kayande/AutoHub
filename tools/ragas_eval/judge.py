"""The LLM judge: the only module that imports Ragas (installed in the separate eval venv).

Ragas' anonymous usage telemetry is switched off before Ragas is imported. The Gemini
client retries rate limits and server errors itself (exponential backoff) and every call
has a timeout. Token use is counted from each response's ``usage_metadata``.
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

os.environ["RAGAS_DO_NOT_TRACK"] = "true"  # never send usage events to the Ragas maintainers

from google import genai
from google.genai import types
from ragas.llms import llm_factory
from ragas.metrics.collections import (
    ContextPrecisionWithReference,
    ContextRecall,
    FactualCorrectness,
    Faithfulness,
)

from tools.ragas_eval.scoring import Result, Sample, Usage, clean

# Per metric, not per request: context precision makes one judge call per passage, in sequence.
METRIC_TIMEOUT_S = 900.0


def gemini_client(timeout_s: float = 60.0) -> genai.Client:
    """Same key and endpoint settings as the app (``GEMINI_API_KEY``, ``GEMINI_USE_VERTEXAI``)."""
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        raise RuntimeError("set GEMINI_API_KEY (and GEMINI_USE_VERTEXAI=true for a Vertex AI key)")
    vertexai = os.environ.get("GEMINI_USE_VERTEXAI", "").lower() == "true"
    return genai.Client(
        vertexai=vertexai,
        api_key=key,
        http_options=types.HttpOptions(
            timeout=int(timeout_s * 1000),
            retry_options=types.HttpRetryOptions(attempts=5, initial_delay=2.0, max_delay=60.0),
        ),
    )


class Judge:
    def __init__(self, model: str, *, precision_k: int = 10, concurrency: int = 4) -> None:
        self.model = model
        self.precision_k = precision_k
        self.usage = Usage()
        self._limit = asyncio.Semaphore(concurrency)
        llm = llm_factory(model, provider="google", client=gemini_client(), temperature=0.0)
        llm.client.on("completion:response", self._count)
        self._faithfulness = Faithfulness(llm=llm)
        self._recall = ContextRecall(llm=llm)
        self._precision = ContextPrecisionWithReference(llm=llm)
        self._correctness = FactualCorrectness(llm=llm, mode="f1")

    def _count(self, response: Any, *args: Any, **kwargs: Any) -> None:
        meta = getattr(response, "usage_metadata", None)
        if meta is None:
            self.usage.add(0, 0)
            return
        output = (getattr(meta, "candidates_token_count", 0) or 0) + (
            getattr(meta, "thoughts_token_count", 0) or 0
        )
        self.usage.add(getattr(meta, "prompt_token_count", 0) or 0, output)

    async def _run(self, result: Result, metric: str, call: Any) -> None:
        async with self._limit:
            try:
                outcome = await asyncio.wait_for(call, timeout=METRIC_TIMEOUT_S)
            except Exception as exc:  # a failed metric scores 0 in the report; the run goes on
                result.notes[metric] = f"error: {type(exc).__name__}: {exc}"[:300]
                result.scores[metric] = None
                return
        value = clean(outcome.value)
        result.scores[metric] = value
        if value is None:
            result.notes[metric] = "nothing to judge"

    async def score(self, result: Result) -> None:
        sample: Sample | None = result.sample
        if sample is None:
            return
        contexts = list(sample.retrieved_contexts)
        calls: list[tuple[str, Any]] = [
            (
                "factual_correctness",
                self._correctness.ascore(response=sample.response, reference=sample.reference),
            ),
        ]
        if contexts:
            calls += [
                (
                    "faithfulness",
                    self._faithfulness.ascore(
                        user_input=sample.user_input, response=sample.response, retrieved_contexts=contexts
                    ),
                ),
                (
                    "context_recall",
                    self._recall.ascore(
                        user_input=sample.user_input, retrieved_contexts=contexts, reference=sample.reference
                    ),
                ),
                (
                    "context_precision",
                    self._precision.ascore(
                        user_input=sample.user_input,
                        reference=sample.reference,
                        retrieved_contexts=contexts[: self.precision_k],
                    ),
                ),
            ]
        else:
            # Nothing was retrieved: retrieval found none of the reference, and there is no
            # evidence an answer could be faithful to.
            result.scores |= {"context_recall": 0.0, "context_precision": 0.0, "faithfulness": None}
            result.notes["faithfulness"] = "no passages retrieved"
        await asyncio.gather(*(self._run(result, metric, call) for metric, call in calls))
