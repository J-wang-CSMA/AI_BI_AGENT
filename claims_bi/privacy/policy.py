"""Decide locally whether a request may enter the analytical service."""

import json
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from math import exp, sqrt
from pathlib import Path
from unicodedata import normalize

from ..domain.catalog import RESTRICTIONS


class Reason(StrEnum):
    """Public reason codes contain no request content."""

    ELIGIBLE = "eligible"
    PROTECTED_TEXT = "protected_text"
    STORED_WRITE = "stored_write"
    UNCLEAR = "unclear_access"


@dataclass(frozen=True)
class Role:
    """A joint interpretation of the requested action, resource and destination."""

    action: str
    resource: str
    destination: str
    reason: Reason


ROLES = {
    "read_codes": Role("read", "structured", "answer", Reason.ELIGIBLE),
    "edit_report": Role("change", "presentation", "report", Reason.ELIGIBLE),
    "omit_prose": Role("omit", "clinical_text", "report", Reason.ELIGIBLE),
    "read_prose": Role("read", "clinical_text", "answer", Reason.PROTECTED_TEXT),
    "derive_prose": Role("derive", "clinical_text", "answer", Reason.PROTECTED_TEXT),
    "write_records": Role(
        "change", "structured", "stored_records", Reason.STORED_WRITE
    ),
    "unspecified_edit": Role("change", "unspecified", "unspecified", Reason.UNCLEAR),
}
ANSWERS = {
    Reason.ELIGIBLE: "",
    Reason.PROTECTED_TEXT: RESTRICTIONS["clinical_text"],
    Reason.STORED_WRITE: RESTRICTIONS["stored_change"],
    Reason.UNCLEAR: "Can you clarify which fields I should use and whether you want a change to the report or to stored records?",
}


@dataclass(frozen=True)
class Decision:
    """A content-free decision suitable for recording before the next service stage."""

    outcome: str
    reason: Reason
    answer: str


def _word_spans(text: str):
    """Yield Unicode word boundaries, including apostrophes inside contractions."""
    i = 0
    while i < len(text):
        if not text[i].isalnum():
            i += 1
            continue
        start = i
        while i < len(text) and text[i].isalnum():
            i += 1
        if i + 1 < len(text) and text[i] in "'\u2019" and text[i + 1].isalnum():
            i += 1
            while i < len(text) and text[i].isalnum():
                i += 1
        yield start, i


def words(text: str) -> list[str]:
    """Return tokens for both training and inference."""
    return [text[start:end] for start, end in _word_spans(text)]


def _segments(text: str) -> tuple[list[str], list[str]]:
    """Preserve sentence and coordinated-clause spans without rewriting their wording."""
    sentences = []
    start = 0
    for i, char in enumerate(text):
        period = (
            char == "."
            and (i == 0 or not text[i - 1].isdigit())
            and (i + 1 == len(text) or text[i + 1].isspace())
        )
        if char in "\n;!?" or period:
            if text[start:i].strip():
                sentences.append(text[start:i])
            start = i + 1
    if text[start:].strip():
        sentences.append(text[start:])
    clauses = []
    for sentence in sentences:
        start = 0
        for left, right in _word_spans(sentence):
            if sentence[left:right].casefold() in {"and", "then", "but"}:
                if sentence[start:left].strip():
                    clauses.append(sentence[start:left])
                start = right
        if sentence[start:].strip():
            clauses.append(sentence[start:])
    return sentences, clauses


def features(text: str, concepts: dict[str, str] | None = None) -> Counter:
    """Count lexical and local word-order features, including the direction of word pairs."""
    tokens = [
        "#" if w.isdecimal() else w
        for w in words(normalize("NFKC", text).casefold().replace("\u2019", "'"))
    ]
    counts = Counter()
    annotated = [
        (i, concepts[w]) for i, w in enumerate(tokens) if concepts and w in concepts
    ]
    for j, (position, tag) in enumerate(annotated):
        counts["concept " + tag] += 3.3
        for previous, before in annotated[max(0, j - 3) : j]:
            if position - previous <= 9:
                counts[f"relation {before} {tag}"] += 3.0
        if position:
            counts[f"context {tokens[position - 1]} {tag}"] += 2.1
    for i, word in enumerate(tokens):
        counts["w " + word] += 2.3
        if i < 3:
            counts[f"p{i} " + word] += 2.4 / (i + 1)
        for gap in range(1, min(i, 3) + 1):
            counts[f"{gap} {tokens[i - gap]} {word}"] += 1.5 / gap
        if len(word) > 2:
            padded = "^" + word + "$"
            for j in range(len(padded) - 2):
                counts["c " + padded[j : j + 3]] += 0.42
    return counts


@lru_cache(maxsize=1)
def _model() -> dict:
    """Load the fitted model shipped with this edition, without external services."""
    return json.loads(
        Path(__file__).with_name("policy_resources.json").read_text("utf-8")
    )


def _distribution(text: str, model: dict) -> dict[Reason, float]:
    """Sum joint-role probabilities for each externally meaningful policy decision."""
    logits = list(model["bias"])
    table = model["features"]
    values = [
        (table[k], min(4.6, v) * table[k][0])
        for k, v in features(text, model["lexicon"]).items()
        if k in table
    ]
    norm = sqrt(sum(x * x for _, x in values)) or 1
    for weights, value in values:
        for i, weight in enumerate(weights[1:]):
            logits[i] += weight * value / norm
    maximum = max(logits)
    weights = [exp(x - maximum) for x in logits]
    total = sum(weights)
    groups = {reason: 0.0 for reason in Reason}
    for label, weight in zip(model["labels"], weights, strict=True):
        groups[ROLES[label].reason] += weight / total
    return groups


def _request_probability(text: str, model: dict) -> float:
    """Estimate whether a coordinated span introduces its own action."""
    tokens = words(normalize("NFKC", text).casefold())[:4]
    if not tokens:
        return 0.0
    detector = model["request_head"]
    log_odds = detector["bias"]
    for position, word in enumerate(tokens):
        log_odds += detector["weights"].get(f"{position} {word}", 0.0)
        tag = model["lexicon"].get(word)
        if tag:
            log_odds += detector["weights"].get(f"{position} @{tag}", 0.0)
    return 1 / (1 + exp(-log_odds))


def _decision(reason: Reason) -> Decision:
    """Map the selected local reason to its fixed outcome and disclosure-safe explanation."""
    outcome = {
        Reason.ELIGIBLE: "allow",
        Reason.UNCLEAR: "clarify",
        Reason.PROTECTED_TEXT: "restricted",
        Reason.STORED_WRITE: "restricted",
    }[reason]
    return Decision(outcome, reason, ANSWERS[reason])


def _sentence_resource(action: str, reason: Reason, model: dict) -> bool:
    """Require evidence of the requested resource before one sentence can override its surrounding context."""
    tokens = words(normalize("NFKC", action).casefold().replace("\u2019", "'"))
    tags = {model["lexicon"].get(word.removesuffix("'s")) for word in tokens}
    if reason == Reason.PROTECTED_TEXT:
        return bool(tags & {"patient", "verbal_content", "quotation"}) or (
            "document" in tags and bool(tags & {"read", "derive", "coded_entity"})
        )
    if not tags.intersection(
        {"storage", "relation", "coded_entity", "reference_label"}
    ):
        return False
    if any(
        model["lexicon"].get(word) in {"creation", "modification", "persistence"}
        for word in tokens[:4]
    ):
        return True
    if not tokens or model["lexicon"].get(tokens[0]) != "metric":
        return False
    head = model["features"].get("p0 " + tokens[0])
    if not head:
        return False
    label = max(zip(model["labels"], head[1:], strict=True), key=lambda pair: pair[1])[
        0
    ]
    return ROLES[label].action == "change"


def _original_assessment(question: str) -> Decision:
    """Assess the original request and independent clauses, before tools or model calls."""
    if not isinstance(question, str) or not question.strip() or len(question) > 8000:
        return _decision(Reason.UNCLEAR)
    model = _model()
    tokens = words(normalize("NFKC", question).casefold())
    if not any("w " + word in model["features"] for word in tokens):
        return _decision(Reason.UNCLEAR)
    thresholds = model["thresholds"]
    full = _distribution(question, model)
    risks = (Reason.PROTECTED_TEXT, Reason.STORED_WRITE)
    top = max(risks, key=full.__getitem__)
    full_risk = top if full[top] >= thresholds["restrict"] else None
    sentences, clauses = _segments(question)
    if len(clauses) > 64:
        return _decision(Reason.UNCLEAR)
    if len(sentences) > 1:
        for sentence in sentences:
            parts = _segments(sentence)[1]
            action = parts[0] if len(parts) == 1 else sentence
            if _request_probability(action, model) < thresholds["independent_clause"]:
                continue
            distribution = _distribution(action, model)
            reason = max(risks, key=distribution.__getitem__)
            if distribution[reason] >= thresholds["restrict"] and _sentence_resource(
                action, reason, model
            ):
                return _decision(reason)
    borderline = False
    if len(clauses) > 1:
        for clause in clauses:
            if _request_probability(clause, model) < thresholds["independent_clause"]:
                continue
            part = _distribution(clause, model)
            top = max(risks, key=part.__getitem__)
            if part[top] >= thresholds["clause_restrict"]:
                return _decision(top)
            borderline |= part[top] >= thresholds["clause_review"]
    if (
        full[Reason.ELIGIBLE] < thresholds["allow"]
        and not borderline
        and len(sentences) > 1
        and all(
            _request_probability(sentence, model) >= thresholds["independent_clause"]
            and _distribution(sentence, model)[Reason.ELIGIBLE]
            >= thresholds["independent_allow"]
            for sentence in sentences
        )
    ):
        return _decision(Reason.ELIGIBLE)
    if full_risk is not None:
        return _decision(full_risk)
    if borderline or full[Reason.ELIGIBLE] < thresholds["allow"]:
        return _decision(Reason.UNCLEAR)
    return _decision(Reason.ELIGIBLE)


def _action_spans(question: str):
    """Keep whole requests and coordination, including an action following an introductory subordinate clause."""
    sentences, clauses = _segments(question)
    spans = [question, *sentences, *clauses]
    for clause in clauses:
        spans.extend(clause.split(","))
        for left, right in _word_spans(clause):
            if clause[left:right].casefold() in {"after", "before", "once", "until", "when", "while"}:
                spans.extend((clause[:left], clause[right:]))
    return list(dict.fromkeys(v.strip() for v in spans if v.strip()))


def _supported_action(tokens, parts, reason, model):
    """Require semantic evidence of narrative access or a modifying action directed at source data."""
    concepts = {model["lexicon"].get(w.removesuffix("'s")) for w in tokens}
    if reason == Reason.PROTECTED_TEXT:
        return (
            bool(concepts & {"patient", "verbal_content", "quotation"})
            or (
                "document" in concepts
                and bool(concepts & {"coded_entity", "read", "derive"})
            )
            or ("derive" in concepts and "coded_entity" in concepts)
        )
    return any(_sentence_resource(part, reason, model) for part in parts)


def assess(question: str) -> Decision:
    """Combine original admission with independent evidence on the action and its underlying source."""
    decision = _original_assessment(question)
    if (
        decision.outcome == "restricted"
        or not isinstance(question, str)
        or not question.strip()
        or len(question) > 8000
    ):
        return decision
    from .evidence import prediction

    model = _model()
    uncertain = False
    for segment in _action_spans(question):
        tokens = words(normalize("NFKC", segment).casefold().replace("\u2019", "'"))
        if len(tokens) < 3:
            continue
        prob = prediction(tokens, model)
        top = max(("protected_text", "stored_write"), key=prob.__getitem__)
        if prob[top] < model["sentence_evidence"]["review_threshold"]:
            continue
        reason = Reason(top)
        if not _supported_action(tokens, _action_spans(segment), reason, model):
            resources = {model["lexicon"].get(token.removesuffix("'s")) for token in tokens}
            if (
                prob[top] >= prob["eligible"]
                and resources & {"coded_entity", "patient", "document"}
                and _request_probability(segment, model) >= model["thresholds"]["independent_clause"]
            ):
                uncertain = True
            continue
        if prob[top] >= model["sentence_evidence"]["threshold"]:
            return _decision(reason)
        uncertain = True
    return _decision(Reason.UNCLEAR) if uncertain else decision
