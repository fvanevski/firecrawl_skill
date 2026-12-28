from __future__ import annotations

import json


import firecrawl_skill.research_store.retrieval as retrieval_module
from firecrawl_skill.research_store.retrieval.ranking import CohereCompatibleReranker


class _Response:
    def __init__(self, payload: dict):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


def test_production_reranker_adapter_consumes_relevance_score(monkeypatch):
    monkeypatch.setattr(
        retrieval_module,
        "urlopen",
        lambda *_args, **_kwargs: _Response(
            {
                "results": [
                    {"index": 1, "relevance_score": 0.9},
                    {"index": 0, "relevance_score": 0.2},
                ]
            }
        ),
    )
    candidates = [
        {"candidate_id": "first", "excerpt": "first"},
        {"candidate_id": "second", "excerpt": "second"},
    ]
    result = CohereCompatibleReranker("http://reranker/v1/rerank", "rerank")(
        "second", candidates
    )
    assert [item["candidate_id"] for item in result] == ["second", "first"]
    assert [item["reranker_score"] for item in result] == [0.9, 0.2]
