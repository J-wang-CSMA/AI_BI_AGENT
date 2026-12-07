"""Extract word order and semantic-role features for a small sentence-level access model."""

from collections import Counter
from math import exp, sqrt


def terms(tokens, lexicon):
    """Describe word identity, suffix, position, and relationships between neighboring resource classes."""
    tokens = [w.casefold().replace("’", "'").removesuffix("'s") for w in tokens]
    concepts = [lexicon.get(w) for w in tokens]
    out = Counter()
    for i, w in enumerate(tokens):
        tag = concepts[i]
        out["word " + w] = 1.25
        if i < 3:
            out[f"head {i} {w}"] = 1.3
        if len(w) > 4:
            for n in (3, 4):
                out["end " + w[-n:]] = 0.55
        if i:
            out["pair " + tokens[i - 1] + " " + w] = 1.25
        if tag:
            out["role " + tag] = 1.4
            if i < 3:
                out[f"early {i} {tag}"] = 1.3
            for j in range(max(0, i - 8), i):
                if concepts[j]:
                    out["roles " + concepts[j] + " " + tag] = 2.1
                if i - j <= 4:
                    out["into " + tokens[j] + " " + tag] = 0.85
                    if j + 1 < len(tokens):
                        out["after " + tag + " " + tokens[j]] = 0.4
    return out


def prediction(tokens, model):
    """Estimate the probability of retrieving narrative or changing stored records for one action span."""
    fit = model["sentence_evidence"]
    features = terms(tokens, model["lexicon"])
    vector = [
        (fit["weights"][k], v) for k, v in features.items() if k in fit["weights"]
    ]
    norm = sqrt(sum(v * v for _, v in vector)) or 1
    score = list(fit["bias"])
    for w, v in vector:
        for i in range(len(score)):
            score[i] += w[i] * v / norm
    high = max(score)
    prob = [exp(v - high) for v in score]
    total = sum(prob)
    return {name: v / total for name, v in zip(fit["labels"], prob, strict=True)}
