"""Order a run's passages by how well they match its research questions."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence

_WORD = re.compile(r"\w+")
_K1 = 1.2
_B = 0.75


def _terms(text: str) -> list[str]:
    """Split text into lowercase words, folding simple plurals together."""

    return [
        word[:-1] if len(word) > 3 and word[-1] == "s" and word[-2] != "s" else word
        for word in _WORD.findall(text.lower())
    ]


def rank_passages(questions: Sequence[str], texts: Sequence[str]) -> list[int]:
    """Return every index of ``texts``, best matches first.

    Each question is scored separately with BM25 and the questions take turns, so
    one question cannot use up the whole passage allowance. Words common to most
    passages carry little weight, which makes a stop-word list unnecessary. Equal
    scores, and passages matching no question, keep the order they were given in.
    """

    documents = [Counter(_terms(text)) for text in texts]
    lengths = [document.total() for document in documents]
    average_length = (sum(lengths) / len(lengths) if lengths else 0) or 1
    frequency = Counter(term for document in documents for term in document)

    rankings: list[list[int]] = []
    for question in questions:
        weights = {
            term: math.log(
                1 + (len(texts) - frequency[term] + 0.5) / (frequency[term] + 0.5)
            )
            for term in set(_terms(question))
            if term in frequency
        }
        scores = [
            sum(
                weight
                * document[term]
                * (_K1 + 1)
                / (document[term] + _K1 * (1 - _B + _B * length / average_length))
                for term, weight in weights.items()
            )
            for document, length in zip(documents, lengths)
        ]
        matching = [index for index, score in enumerate(scores) if score > 0]
        rankings.append(sorted(matching, key=lambda index: -scores[index]))

    ordered: dict[int, None] = {}
    for depth in range(max(map(len, rankings), default=0)):
        for ranking in rankings:
            if depth < len(ranking):
                ordered.setdefault(ranking[depth])
    for index in range(len(texts)):
        ordered.setdefault(index)
    return list(ordered)
