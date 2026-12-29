"""The `research-db endpoint-health` check."""

from __future__ import annotations

from types import SimpleNamespace

from firecrawl_skill.research_store.resource_admin import endpoint_health


def _config(**urls: str) -> SimpleNamespace:
    blank = dict.fromkeys(
        f"{name}_{field}"
        for name in ("embedding", "reranker", "generative")
        for field in ("url", "model", "api_key")
    )
    return SimpleNamespace(**{**blank, "embedding_dimension": 4, **urls})


def test_each_configured_endpoint_is_asked_and_a_dead_one_is_unhealthy() -> None:
    closed = "http://127.0.0.1:1/v1"
    config = _config(embedding_url=closed, reranker_url=closed, generative_url=closed)
    endpoints = endpoint_health(config)["endpoints"]
    assert {item["endpoint_name"]: item["status"] for item in endpoints} == {
        "embedding": "unhealthy",
        "reranker": "unhealthy",
        "generative": "unhealthy",
    }


def test_a_missing_model_is_reported() -> None:
    (generative,) = endpoint_health(_config())["endpoints"]
    assert generative["status"] == "unknown"
    assert "GENERATIVE_URL" in generative["note"]
