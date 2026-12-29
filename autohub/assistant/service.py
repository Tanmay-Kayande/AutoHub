"""Assistant orchestration: understand → retrieve → generate → verify.

The generator writes from numbered evidence only, and code re-checks its work:

- citations to evidence ids that were never supplied are removed;
- a ``verified_fact`` must cite brochure evidence, a ``sourced_info`` any real
  evidence; otherwise the segment is downgraded (and flagged);
- a number in an answer must appear in the evidence that segment cites; an
  explanation may not contain specification numbers at all. Offending segments
  are dropped, so a missing spec can never surface as a number.

When a factual question has no evidence, the model is not asked to improvise:
a fixed answer says the data is not in AutoHub.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from autohub.assistant.intent import ResolvedPlan, understand
from autohub.assistant.llm import LLMProvider
from autohub.assistant.prompts import ANSWER_RULES, answer_user_prompt
from autohub.assistant.retrieval import is_model_listing, retrieve
from autohub.assistant.schemas import (
    FACTUAL_INTENTS,
    AnswerOut,
    AnswerSegment,
    AssistantContext,
    Evidence,
)
from autohub.db.models import Brand
from autohub.search.embedder import EmbeddingProvider

logger = logging.getLogger(__name__)

# A standalone number, or one glued to a unit ("4330mm", "1.5L"), but not part of a name like
# "AX7", "XUV 3XO", "6MT" or "i20". The final look-ahead also stops "1.5L" backtracking to "1".
_NUMBER = re.compile(
    r"(?<![A-Za-z\d.])\d+(?:[.,]\d+)*"
    r"(?=(?i:mm|cm|kwh|kw|kg|kmpl|km|l|ps|bhp|hp|nm|cc|rpm)?(?![A-Za-z\d]|[.,]\d))"
)
_STANDALONE = re.compile(r"\d+(?:[.,]\d+)*")
# Thousands grouped with a space within one line, as brochure pages print them ("4 330", "1 790").
_SPACE_GROUPED = re.compile(r"(?<![\d.,])\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?![\d]|[.,]\d)")
OUT_OF_SCOPE_TEXT = (
    "I can help with questions about the cars in AutoHub's catalogue: specifications, features, "
    "comparisons and which models fit your needs."
)
NO_DATA_TEXT = "AutoHub's data does not contain the information needed to answer this."
# Intents about named cars; with no car resolved there is nothing to answer from.
VEHICLE_INTENTS = frozenset({"spec_lookup", "comparison"})


def not_in_catalogue_text(db: Session, names: list[str]) -> str:
    brands = list(
        db.execute(select(Brand.name).where(Brand.is_active.is_(True)).order_by(Brand.name)).scalars()
    )
    covers = f"AutoHub covers {', '.join(brands)}."
    if not names:
        # Either no car was named ("compare 2 SUVs") or the planner dropped a name it did not
        # know, so the reply has to be right in both cases.
        return (
            "Which car do you mean? Name the model, or both models for a comparison. A car I "
            f"cannot match is not in AutoHub's catalogue, so I have no data on it. {covers}"
        )
    subject = ", ".join(f'"{n}"' for n in names)
    verb = "is" if len(names) == 1 else "are"
    return f"{subject} {verb} not in AutoHub's catalogue, so I have no data on it. {covers}"


@dataclass
class AssistantReply:
    intent: str
    answer: AnswerOut
    evidence: list[Evidence]
    flags: list[str] = field(default_factory=list)
    plan: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)
    latency_ms: int = 0
    model: str | None = None
    model_ids: list[int] = field(default_factory=list)  # catalogue models this turn was about


def _numbers(text: str, names: re.Pattern[str] | None = None) -> set[str]:
    if names is not None:
        text = names.sub(" ", text)
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


def _evidence_numbers(text: str, names: re.Pattern[str] | None = None) -> set[str]:
    """Numbers an evidence item supports: those of ``_numbers`` plus space-grouped thousands."""
    if names is not None:
        text = names.sub(" ", text)
    grouped = {re.sub(r"\D", "", m) for m in _SPACE_GROUPED.findall(text)}
    return _numbers(text) | grouped


def _name_pattern(evidence: list[Evidence]) -> re.Pattern[str] | None:
    """Digit-bearing parts of the vehicle names in the evidence ("Z8S 7 STR", "7-Seater", "1.5L").

    A bare digit is only taken together with a neighbouring word, so the "7" of "7 STR" never
    licenses "7 airbags"; it is removed from both the evidence and the answer before checking.
    """
    phrases: set[str] = set()
    for item in evidence:
        name, sep, _ = item.text.partition(" — ")
        words = name.split() if sep else []
        for i, word in enumerate(words):
            if not any(c.isdigit() for c in word):
                continue
            if _STANDALONE.fullmatch(word):
                phrases.update(" ".join(words[j : j + 2]) for j in (i - 1, i) if 0 <= j < len(words) - 1)
            else:
                phrases.add(word)
    if not phrases:
        return None
    alternatives = "|".join(re.escape(p) for p in sorted(phrases, key=len, reverse=True))
    return re.compile(rf"(?<![\w.])(?:{alternatives})(?![\w])", re.IGNORECASE)


def verify(answer: AnswerOut, evidence: list[Evidence]) -> tuple[AnswerOut, list[str]]:
    by_id = {e.id: e for e in evidence}
    names = _name_pattern(evidence)
    flags: list[str] = []
    segments: list[AnswerSegment] = []
    for index, segment in enumerate(answer.segments):
        cited = [i for i in dict.fromkeys(segment.evidence_ids) if i in by_id and by_id[i].kind != "note"]
        fabricated = [i for i in segment.evidence_ids if i not in by_id]
        if fabricated:
            flags.append(f"segment {index}: removed unknown citation(s) {', '.join(fabricated)}")
        kind = segment.kind
        kinds = {by_id[i].kind for i in cited}
        if kind == "verified_fact" and "brochure_fact" not in kinds:
            new_kind = "sourced_info" if cited else "explanation"
            flags.append(f"segment {index}: verified_fact without brochure evidence -> {new_kind}")
            kind = new_kind  # type: ignore[assignment]
        if kind == "sourced_info" and not cited:
            flags.append(f"segment {index}: sourced_info without evidence -> explanation")
            kind = "explanation"
        if kind == "explanation":
            cited = []
        numbers = _numbers(segment.text, names)
        allowed = set().union(*(_evidence_numbers(by_id[i].text, names) for i in cited)) if cited else set()
        unsupported = numbers - allowed
        if unsupported:
            flags.append(f"segment {index}: dropped, number(s) {sorted(unsupported)} not in cited evidence")
            continue
        segments.append(AnswerSegment(kind=kind, text=segment.text.strip(), evidence_ids=cited))
    missing = [m for m in answer.missing if m.strip()]
    return AnswerOut(segments=segments, missing=missing), flags


def _fixed(intent: str, text: str, evidence: list[Evidence], resolved: ResolvedPlan | None) -> AssistantReply:
    missing = [e.text for e in evidence if e.kind == "note"]
    return AssistantReply(
        intent=intent,
        answer=AnswerOut(
            segments=[AnswerSegment(kind="explanation", text=text, evidence_ids=[])], missing=missing
        ),
        evidence=evidence,
        flags=["fixed_answer"],
        plan=resolved.plan.model_dump() if resolved else {},
        usage=dict(resolved.usage) if resolved else {},
    )


def ask(
    db: Session,
    question: str,
    *,
    context: AssistantContext,
    provider: LLMProvider,
    embedder: EmbeddingProvider | None,
) -> AssistantReply:
    started = time.monotonic()
    resolved = understand(db, provider, question, context)
    if resolved.intent == "out_of_scope":
        reply = _fixed("out_of_scope", OUT_OF_SCOPE_TEXT, [], resolved)
    elif (
        not resolved.model_ids
        and not resolved.variant_ids
        and (
            (resolved.unresolved and resolved.intent in VEHICLE_INTENTS | {"descriptive"})
            or (resolved.unresolved and resolved.intent == "filter" and not resolved.brand_ids)
            or (resolved.intent in VEHICLE_INTENTS and not resolved.brand_ids)
        )
    ):
        # A named car or brand that is not in the catalogue, or a question that names no car.
        notes = [e for e in retrieve(db, resolved, question, embedder) if e.kind == "note"]
        reply = _fixed(resolved.intent, not_in_catalogue_text(db, resolved.unresolved), notes, resolved)
    else:
        evidence = retrieve(db, resolved, question, embedder)
        facts = [e for e in evidence if e.kind != "note"]
        if resolved.intent in FACTUAL_INTENTS and not facts:
            reply = _fixed(resolved.intent, NO_DATA_TEXT, evidence, resolved)
        elif is_model_listing(resolved):
            # The list is already complete; a model rewriting it could drop or pad names.
            listing = AnswerSegment(kind="sourced_info", text=facts[0].text, evidence_ids=[facts[0].id])
            reply = AssistantReply(
                intent=resolved.intent,
                answer=AnswerOut(segments=[listing], missing=[]),
                evidence=evidence,
                plan=resolved.plan.model_dump(),
                usage=dict(resolved.usage),
            )
        else:
            lines = [f"[{e.id}] ({e.kind}) {e.text}" for e in evidence]
            result = provider.generate_structured(
                system=ANSWER_RULES,
                prompt=answer_user_prompt(question, lines),
                schema=AnswerOut,
                max_output_tokens=2048,
            )
            answer, flags = verify(result.value, evidence)
            if not answer.segments:
                answer = AnswerOut(
                    segments=[AnswerSegment(kind="explanation", text=NO_DATA_TEXT, evidence_ids=[])],
                    missing=answer.missing,
                )
                flags.append("all segments failed verification")
            usage = {
                "input_tokens": resolved.usage.get("input_tokens", 0) + result.usage.input_tokens,
                "output_tokens": resolved.usage.get("output_tokens", 0) + result.usage.output_tokens,
            }
            reply = AssistantReply(
                intent=resolved.intent,
                answer=answer,
                evidence=evidence,
                flags=flags,
                plan=resolved.plan.model_dump(),
                usage=usage,
            )
    reply.latency_ms = int((time.monotonic() - started) * 1000)
    reply.model = provider.model
    reply.model_ids = list(resolved.model_ids)
    if resolved.unresolved:
        reply.flags.append(f"unresolved names: {', '.join(resolved.unresolved)}")
    if resolved.dropped:
        reply.flags.append(f"plan items dropped: {', '.join(resolved.dropped)}")
    logger.info(
        "assistant_answer intent=%s evidence=%s segments=%s flags=%s latency_ms=%s",
        reply.intent,
        len(reply.evidence),
        len(reply.answer.segments),
        len(reply.flags),
        reply.latency_ms,
    )
    return reply
