"""Check that the model endpoints answer."""

from __future__ import annotations

import urllib.request
from typing import Any

from firecrawl_skill.research_store.retrieval.projection.indexing import (
    OpenAICompatibleEmbedder,
)

from .retrieval import CohereCompatibleReranker


def endpoint_health(config) -> dict[str, Any]:
    result: dict[str, Any] = {"endpoints": []}
    if config.embedding_url:
        try:
            vector = OpenAICompatibleEmbedder(
                config.embedding_url,
                config.embedding_model,
                config.embedding_api_key,
                config.embedding_dimension,
            )("resource-governance-health-check")
            result["endpoints"].append(
                {
                    "endpoint_name": "embedding",
                    "url": config.embedding_url,
                    "status": "healthy",
                    "dimension": len(vector),
                    "live_probe": True,
                }
            )
        except Exception as exc:  # noqa: BLE001
            result["endpoints"].append(
                {
                    "endpoint_name": "embedding",
                    "url": config.embedding_url,
                    "status": "unhealthy",
                    "error": str(exc),
                    "live_probe": True,
                }
            )

    if config.reranker_url:
        try:
            ranked = CohereCompatibleReranker(
                config.reranker_url,
                config.reranker_model,
                config.reranker_api_key,
            )(
                "resource-governance-health-check",
                [
                    {"candidate_id": "relevant", "excerpt": "health check"},
                    {"candidate_id": "other", "excerpt": "noise"},
                ],
            )
            if not ranked or ranked[0]["candidate_id"] != "relevant":
                raise RuntimeError("unexpected reranker ordering")
            result["endpoints"].append(
                {
                    "endpoint_name": "reranker",
                    "url": config.reranker_url,
                    "status": "healthy",
                    "live_probe": True,
                }
            )
        except Exception as exc:  # noqa: BLE001
            result["endpoints"].append(
                {
                    "endpoint_name": "reranker",
                    "url": config.reranker_url,
                    "status": "unhealthy",
                    "error": str(exc),
                    "live_probe": True,
                }
            )

    if config.generative_url:
        try:
            model_url = config.generative_url.rstrip("/") + "/models"
            req = urllib.request.Request(model_url, method="GET")
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"unexpected status {resp.status}")
            result["endpoints"].append(
                {
                    "endpoint_name": "generative",
                    "url": config.generative_url,
                    "status": "healthy",
                    "live_probe": True,
                }
            )
        except Exception as exc:  # noqa: BLE001
            result["endpoints"].append(
                {
                    "endpoint_name": "generative",
                    "url": config.generative_url,
                    "status": "unhealthy",
                    "error": str(exc),
                    "live_probe": True,
                }
            )
    else:
        result["endpoints"].append(
            {
                "endpoint_name": "generative",
                "url": "",
                "status": "unknown",
                "note": "GENERATIVE_URL not configured",
            }
        )
    return result
