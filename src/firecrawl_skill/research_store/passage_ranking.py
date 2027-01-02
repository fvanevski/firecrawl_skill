"""Order passages, saved or new, by how well they match research questions."""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Hashable, Mapping, Sequence

_WORD = re.compile(r"\w+")
_K1 = 1.2
_B = 0.75
BEST_FIRST = 4
BEST_FIRST_PER_QUESTION = 2


def _terms(text: str) -> list[str]:
    """Split text into lowercase words, folding simple plurals together."""

    return [
        word[:-1] if len(word) > 3 and word[-1] == "s" and word[-2] != "s" else word
        for word in _WORD.findall(text.lower())
    ]


def distinct_words(text: str) -> list[str]:
    """Return each word of a question once, as passages are matched against it."""

    return list(dict.fromkeys(_terms(text)))


def word_weight(passages: int, containing: int) -> float:
    """Return how much a word says about a passage: rare words say the most."""

    return math.log(1 + (passages - containing + 0.5) / (containing + 0.5))


def score_passages(weights: Mapping[str, float], texts: Sequence[str]) -> list[float]:
    """Score each text with BM25 for the weighted words."""

    return _score(weights, [Counter(_terms(text)) for text in texts])


def _score(
    weights: Mapping[str, float], documents: Sequence[Counter[str]]
) -> list[float]:
    lengths = [document.total() for document in documents]
    average_length = (sum(lengths) / len(lengths) if lengths else 0) or 1
    return [
        sum(
            weight
            * document[term]
            * (_K1 + 1)
            / (document[term] + _K1 * (1 - _B + _B * length / average_length))
            for term, weight in weights.items()
        )
        for document, length in zip(documents, lengths)
    ]


def rank_passages(questions: Sequence[str], texts: Sequence[str]) -> list[int]:
    """Return every index of ``texts``, best matches first.

    Each question is scored separately with BM25 and the questions take turns, so
    one question cannot use up the whole passage allowance. Words common to most
    passages carry little weight, which makes a stop-word list unnecessary. Equal
    scores, and passages matching no question, keep the order they were given in.
    """

    documents = [Counter(_terms(text)) for text in texts]
    frequency = Counter(term for document in documents for term in document)

    rankings: list[list[int]] = []
    for question in questions:
        weights = {
            term: word_weight(len(texts), frequency[term])
            for term in distinct_words(question)
            if term in frequency
        }
        scores = _score(weights, documents)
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


def share_between_pages[Passage, Page: Hashable](
    ranked: Sequence[tuple[Passage, Page]],
    questions: int = 1,
    leads: Mapping[Page, Passage] | None = None,
    page_tiers: Mapping[Page, int] | None = None,
) -> list[Passage]:
    """Reorder ``(passage, page)`` pairs, best first, so that every page is heard.

    The few best passages come first (prioritizing non-low-authority pages when
    ``page_tiers`` is supplied), more of them for many questions, then the best
    of each page ordered by authority tier, then each page's opening passage (if
    given and not already included), then the rest. Otherwise one long SEO page
    can use up every place and hide what official sources say.
    """
    best_of_page: dict[Page, Passage] = {}
    for passage, page in ranked:
        best_of_page.setdefault(page, passage)
    best_limit = max(BEST_FIRST, BEST_FIRST_PER_QUESTION * questions)
    if page_tiers:
        # Prefer higher-authority (non-low-authority, tier < 2) passages in the
        # top slots so verbose tutorials/blogs cannot crowd out official specs.
        non_low = [passage for passage, page in ranked if page_tiers.get(page, 1) < 2]
        low = [passage for passage, page in ranked if page_tiers.get(page, 1) >= 2]
        best = [*non_low, *low][:best_limit]
        ordered_pages = sorted(
            best_of_page,
            key=lambda page: page_tiers.get(page, 1),
        )
        best_per_page = [best_of_page[page] for page in ordered_pages]
        lead_passages = (
            [leads[page] for page in ordered_pages if page in leads] if leads else []
        )
        passages = [*non_low, *low]
    else:
        passages = [passage for passage, _ in ranked]
        best = passages[:best_limit]
        best_per_page = list(best_of_page.values())
        lead_passages = (
            [leads[page] for page in best_of_page if page in leads] if leads else []
        )
    return list(dict.fromkeys([*best, *best_per_page, *lead_passages, *passages]))
