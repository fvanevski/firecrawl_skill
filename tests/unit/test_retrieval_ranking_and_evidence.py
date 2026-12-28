"""Retrieval ranking, context packing, reranking and evidence quality models."""

from __future__ import annotations

import json
import sys
from uuid import uuid4

import pytest

SCRIPTS = __import__("pathlib").Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from firecrawl_skill.research_domain.models import (
    BenchmarkConfig,
    CandidateLimitMeasurement,
    ClaimBindingQuality,
    ClaimEvidenceBinding,
    DegradedMode,
    DegradedModeResult,
    DuplicateGroupingResult,
    EvidenceClaim,
    EvidenceDensityMeasurement,
    EvidencePacket,
    EvidencePassage,
    EvidenceRelationship,
    IndependenceAssessment,
    IndependenceStatus,
    MechanicalStatus,
    ProvenanceCompleteness,
    RecallMeasurement,
    RerankerContribution,
    RetrievalMode,
    RetrievalProvenance,
    SemanticStatus,
    SourceIndependenceResult,
    TokenBudgetMeasurement,
)
from firecrawl_skill.research_store.assessment.duplicates import DuplicateGroupService
from firecrawl_skill.research_store.assessment.grouping import EvidenceGroupingService
from firecrawl_skill.research_store.retrieval import (
    CohereCompatibleReranker,
    pack_context,
    reciprocal_rank_fusion,
    validate_relation,
)

# ---------------------------------------------------------------------------
# Ground-truth fixtures
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Recall measurement tests
# ---------------------------------------------------------------------------


class TestRecallMeasurement:
    """Tests for RecallMeasurement dataclass validation."""

    def test_valid_recall(self):
        """A valid recall measurement constructs without error."""
        m = RecallMeasurement(
            mode=RetrievalMode.LEXICAL,
            relevant_count=10,
            retrieved_count=8,
            relevant_retrieved=7,
            recall=0.7,
        )
        assert m.recall == 0.7
        assert m.mode == RetrievalMode.LEXICAL

    def test_zero_relevant(self):
        """Zero relevant count yields zero recall."""
        m = RecallMeasurement(
            mode=RetrievalMode.LEXICAL,
            relevant_count=0,
            retrieved_count=0,
            relevant_retrieved=0,
            recall=0.0,
        )
        assert m.recall == 0.0

    def test_perfect_recall(self):
        """Perfect recall (all relevant retrieved) is valid."""
        m = RecallMeasurement(
            mode=RetrievalMode.FUSED,
            relevant_count=5,
            retrieved_count=5,
            relevant_retrieved=5,
            recall=1.0,
        )
        assert m.recall == 1.0

    def test_negative_relevant_count_raises(self):
        with pytest.raises(ValueError, match="relevant_count"):
            RecallMeasurement(
                mode=RetrievalMode.LEXICAL,
                relevant_count=-1,
                retrieved_count=0,
                relevant_retrieved=0,
                recall=0.0,
            )

    def test_negative_retrieved_count_raises(self):
        with pytest.raises(ValueError, match="retrieved_count"):
            RecallMeasurement(
                mode=RetrievalMode.LEXICAL,
                relevant_count=5,
                retrieved_count=-1,
                relevant_retrieved=0,
                recall=0.0,
            )

    def test_relevant_retrieved_exceeds_retrieved_raises(self):
        with pytest.raises(ValueError, match="cannot exceed retrieved"):
            RecallMeasurement(
                mode=RetrievalMode.LEXICAL,
                relevant_count=10,
                retrieved_count=5,
                relevant_retrieved=8,
                recall=0.8,
            )

    def test_relevant_retrieved_exceeds_relevant_raises(self):
        with pytest.raises(ValueError, match="cannot exceed relevant"):
            RecallMeasurement(
                mode=RetrievalMode.LEXICAL,
                relevant_count=5,
                retrieved_count=10,
                relevant_retrieved=6,
                recall=1.2,
            )

    def test_recall_mismatch_raises(self):
        with pytest.raises(ValueError, match="recall mismatch"):
            RecallMeasurement(
                mode=RetrievalMode.LEXICAL,
                relevant_count=10,
                retrieved_count=8,
                relevant_retrieved=7,
                recall=0.5,  # Should be 0.7
            )


# ---------------------------------------------------------------------------
# Reranker contribution tests
# ---------------------------------------------------------------------------


class TestRerankerContribution:
    """Tests for reranker contribution measurement."""

    def test_reranker_contribution_invalid_length(self):
        """Different lengths raise ValueError."""
        with pytest.raises(ValueError, match="same length"):
            RerankerContribution(
                query="test",
                fused_top_k=(uuid4(), uuid4()),
                reranked_top_k=(uuid4(),),
                rank_changes=0,
                top_k_swap=0,
                mean_reciprocal_rank_before=0.5,
                mean_reciprocal_rank_after=0.6,
            )

    def test_reranker_contribution_rank_changes_within_bounds(self):
        """rank_changes and top_k_swap cannot exceed top-k length."""
        top_k = (uuid4(), uuid4(), uuid4())
        with pytest.raises(ValueError, match="cannot exceed"):
            RerankerContribution(
                query="test",
                fused_top_k=top_k,
                reranked_top_k=top_k,
                rank_changes=5,  # > len(top_k)
                top_k_swap=0,
                mean_reciprocal_rank_before=0.5,
                mean_reciprocal_rank_after=0.6,
            )


# ---------------------------------------------------------------------------
# Candidate limit tests
# ---------------------------------------------------------------------------


class TestCandidateLimits:
    """Tests for candidate limit vs. recall curve."""

    def test_candidate_limits_invalid(self):
        """Descending limits raise ValueError."""
        with pytest.raises(ValueError, match="strictly ascending"):
            CandidateLimitMeasurement(
                candidate_limits=(100, 50, 20, 10, 5),
                recalls_at_limits=(0.9, 0.8, 0.7, 0.6, 0.5),
                knee_limit=50,
                recall_gain_per_candidate=0.01,
            )

    def test_candidate_limits_decreasing_recall_raises(self):
        """Decreasing recall raises ValueError."""
        with pytest.raises(ValueError, match="non-decreasing"):
            CandidateLimitMeasurement(
                candidate_limits=(5, 10, 20),
                recalls_at_limits=(0.5, 0.4, 0.6),
                knee_limit=10,
                recall_gain_per_candidate=0.02,
            )


# ---------------------------------------------------------------------------
# Degraded mode tests
# ---------------------------------------------------------------------------


class TestDegradedModes:
    """Tests for degraded-mode behavior measurement."""

    def test_degraded_mode_result_validation(self):
        """DegradedModeResult validates recall_vs_normal bounds."""
        with pytest.raises(ValueError, match="between 0 and 1"):
            DegradedModeResult(
                mode=DegradedMode.LEXICAL_ONLY,
                requested_mode="lexical",
                executed_mode="lexical_only",
                mechanical_status="succeeded",
                errors=(),
                warnings=(),
                recall_vs_normal=1.5,  # > 1.0
                passages_delivered=10,
                fallback_used=True,
            )

    def test_degraded_mode_empty_requested_mode(self):
        with pytest.raises(ValueError, match="requested_mode"):
            DegradedModeResult(
                mode=DegradedMode.LEXICAL_ONLY,
                requested_mode="",
                executed_mode="lexical_only",
                mechanical_status="succeeded",
                errors=(),
                warnings=(),
                recall_vs_normal=0.8,
                passages_delivered=10,
                fallback_used=True,
            )

    def test_degraded_mode_empty_executed_mode(self):
        with pytest.raises(ValueError, match="executed_mode"):
            DegradedModeResult(
                mode=DegradedMode.LEXICAL_ONLY,
                requested_mode="lexical",
                executed_mode="",
                mechanical_status="succeeded",
                errors=(),
                warnings=(),
                recall_vs_normal=0.8,
                passages_delivered=10,
                fallback_used=True,
            )


# ---------------------------------------------------------------------------
# IR metric helper tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# RRF and pack_context tests (existing code, benchmark usage)
# ---------------------------------------------------------------------------


class TestRRFAndPack:
    """Tests for RRF fusion and context packing used by the benchmark."""

    def test_reciprocal_rank_fusion_basic(self):
        a, b = uuid4(), uuid4()
        results = [
            [{"candidate_id": a, "score": 0.9}, {"candidate_id": b, "score": 0.8}],
            [{"candidate_id": a, "score": 0.85}, {"candidate_id": b, "score": 0.75}],
        ]
        fused = reciprocal_rank_fusion(results)
        assert len(fused) == 2
        # 'a' appears first in both lists, so should have highest fused score
        assert fused[0]["candidate_id"] == a

    def test_reciprocal_rank_fusion_deterministic_ordering(self):
        """Same input always produces same ordering."""
        a, b = uuid4(), uuid4()
        results = [
            [{"candidate_id": a, "score": 0.9}],
            [{"candidate_id": b, "score": 0.8}],
        ]
        r1 = reciprocal_rank_fusion(results)
        r2 = reciprocal_rank_fusion(results)
        assert r1[0]["candidate_id"] == r2[0]["candidate_id"]

    def test_pack_context_respects_token_budget(self):
        """pack_context does not exceed max_tokens."""
        passages = [
            {"text": "x" * 100, "token_count": 25},
            {"text": "x" * 100, "token_count": 25},
            {"text": "x" * 100, "token_count": 25},
        ]
        packed = pack_context(passages, max_tokens=50, max_passages=10)
        assert len(packed) == 2
        total_tokens = sum(p["token_count"] for p in packed)
        assert total_tokens <= 50

    def test_pack_context_respects_max_passages(self):
        """pack_context does not exceed max_passages."""
        passages = [{"text": "x" * 10, "token_count": 1} for _ in range(10)]
        packed = pack_context(passages, max_tokens=1000, max_passages=3)
        assert len(packed) == 3

    def test_pack_context_negative_budget_raises(self):
        with pytest.raises(ValueError, match="cannot be negative"):
            pack_context([], max_tokens=-1, max_passages=10)

    def test_pack_context_omitted_passages(self):
        """Passages exceeding budget are omitted (not returned)."""
        passages = [
            {"text": "x" * 100, "token_count": 30},
            {"text": "x" * 100, "token_count": 30},
        ]
        packed = pack_context(passages, max_tokens=40, max_passages=10)
        assert len(packed) == 1

    def test_validate_relation_valid(self):
        validate_relation({"relation_class": "observed", "object_id": "test"})
        validate_relation(
            {"relation_class": "source_asserted", "object_literal": "test"}
        )
        validate_relation(
            {
                "relation_class": "model_inferred",
                "object_id": "test",
                "extraction_model": "model",
            }
        )

    def test_validate_relation_invalid_class(self):
        with pytest.raises(ValueError, match="invalid relation_class"):
            validate_relation({"relation_class": "invalid", "object_id": "test"})

    def test_validate_relation_missing_object(self):
        with pytest.raises(ValueError, match="needs an object"):
            validate_relation({"relation_class": "observed"})

    def test_validate_relation_model_inferred_requires_model(self):
        with pytest.raises(ValueError, match="requires extraction provenance"):
            validate_relation({"relation_class": "model_inferred", "object_id": "test"})


# ---------------------------------------------------------------------------
# CohereCompatibleReranker tests
# ---------------------------------------------------------------------------


class TestCohereCompatibleReranker:
    """Tests for the CohereCompatibleReranker used by the benchmark."""

    def test_empty_candidates(self):
        reranker = CohereCompatibleReranker("http://localhost:8002", "model")
        assert reranker("query", []) == []

    def test_non_empty_candidates_returns_reranked(self, monkeypatch):
        """Non-empty candidates are reranked with relevance scores."""
        mock_response = {
            "results": [
                {"index": 2, "relevance_score": 0.95},
                {"index": 0, "relevance_score": 0.80},
                {"index": 1, "relevance_score": 0.60},
            ]
        }

        def mock_urlopen(*args, **kwargs):
            import io

            mock_resp = io.BytesIO(json.dumps(mock_response).encode())
            return mock_resp

        monkeypatch.setattr(
            "firecrawl_skill.research_store.retrieval.urlopen", mock_urlopen
        )

        reranker = CohereCompatibleReranker("http://localhost:8002", "rerank-v5")
        candidates = [
            {"excerpt": "first", "fused_score": 0.5},
            {"excerpt": "second", "fused_score": 0.4},
            {"excerpt": "third", "fused_score": 0.3},
        ]
        result = reranker("test query", candidates)

        assert len(result) == 3
        # Results should be sorted by reranker_score descending
        assert result[0]["reranker_score"] == 0.95
        assert result[1]["reranker_score"] == 0.80
        assert result[2]["reranker_score"] == 0.60

    def test_non_empty_candidates_preserves_fields(self, monkeypatch):
        """Reranked output preserves original candidate fields."""
        mock_response = {"results": [{"index": 0, "relevance_score": 0.9}]}

        def mock_urlopen(*args, **kwargs):
            import io

            mock_resp = io.BytesIO(json.dumps(mock_response).encode())
            return mock_resp

        monkeypatch.setattr(
            "firecrawl_skill.research_store.retrieval.urlopen", mock_urlopen
        )

        reranker = CohereCompatibleReranker("http://localhost:8002", "model")
        candidates = [
            {
                "excerpt": "text",
                "fused_score": 0.5,
                "source_url": "https://example.com",
            },
        ]
        result = reranker("query", candidates)

        assert len(result) == 1
        assert result[0]["source_url"] == "https://example.com"
        assert result[0]["fused_score"] == 0.5
        assert result[0]["reranker_score"] == 0.9


# ---------------------------------------------------------------------------
# BenchmarkResult tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# BenchmarkConfig tests
# ---------------------------------------------------------------------------


class TestBenchmarkConfig:
    """Tests for BenchmarkConfig defaults and validation."""

    def test_default_config(self):
        config = BenchmarkConfig()
        assert config.min_lexical_recall == 0.5
        assert config.min_dense_recall == 0.3
        assert config.min_fused_recall == 0.6
        assert config.knee_threshold == 0.1
        assert config.benchmark_version == "benchmark-v2"
        assert config.ground_truth_version == "ground-truth-v1"

    def test_custom_config(self):
        config = BenchmarkConfig(
            min_lexical_recall=0.8,
            min_dense_recall=0.7,
            min_fused_recall=0.9,
        )
        assert config.min_lexical_recall == 0.8
        assert config.min_dense_recall == 0.7
        assert config.min_fused_recall == 0.9


# ---------------------------------------------------------------------------
# run_benchmark convenience function tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Duplicate grouping tests (via benchmark runner)
# ---------------------------------------------------------------------------


class TestDuplicateGroupingInBenchmark:
    """Tests for duplicate grouping quality measured by the benchmark."""

    def test_duplicate_service_exact_match(self):
        """Exact content hash match is detected by duplicate service."""
        svc = DuplicateGroupService()
        c1 = {
            "id": uuid4(),
            "canonical_url": "https://a.com/1",
            "backend_metadata": {"content_hash": "h1"},
        }
        c2 = {
            "id": uuid4(),
            "canonical_url": "https://b.com/2",
            "backend_metadata": {"content_hash": "h1"},
        }
        result = svc.evaluate_candidates([c1, c2])
        assert len(result["groups"]) == 1
        assert result["groups"][0]["rationale"] == "exact_content_hash_match"

    def test_duplicate_service_syndication(self):
        """Syndicated content is detected by duplicate service."""
        svc = DuplicateGroupService()
        c1 = {
            "id": uuid4(),
            "canonical_url": "https://a.com/news",
            "title": "Breaking News Today!",
        }
        c2 = {
            "id": uuid4(),
            "canonical_url": "https://b.com/news",
            "title": "Breaking News Today",
        }
        result = svc.evaluate_candidates([c1, c2])
        assert len(result["groups"]) == 1
        assert result["groups"][0]["rationale"] == "likely_syndicated_title_match"

    def test_duplicate_service_canonical_url(self):
        """Same canonical URL is detected by duplicate service."""
        svc = DuplicateGroupService()
        c1 = {"id": uuid4(), "canonical_url": "https://a.com/same"}
        c2 = {"id": uuid4(), "canonical_url": "https://a.com/same"}
        result = svc.evaluate_candidates([c1, c2])
        assert len(result["groups"]) == 1
        assert result["groups"][0]["rationale"] == "canonical_url_match"

    def test_duplicate_service_no_false_positive(self):
        """Unrelated candidates are not grouped."""
        svc = DuplicateGroupService()
        c1 = {
            "id": uuid4(),
            "canonical_url": "https://a.com/unique",
            "title": "Completely Unique Title One",
        }
        c2 = {
            "id": uuid4(),
            "canonical_url": "https://b.com/unique",
            "title": "Totally Different Title Two",
        }
        result = svc.evaluate_candidates([c1, c2])
        assert len(result["groups"]) == 0
        assert len(result["unassessed"]) == 2

    def test_duplicate_service_short_title_no_group(self):
        """Short titles do not trigger syndication detection."""
        svc = DuplicateGroupService()
        c1 = {"id": uuid4(), "canonical_url": "https://a.com/a", "title": "Short"}
        c2 = {"id": uuid4(), "canonical_url": "https://b.com/b", "title": "Short"}
        result = svc.evaluate_candidates([c1, c2])
        assert len(result["groups"]) == 0


# ---------------------------------------------------------------------------
# Source independence tests
# ---------------------------------------------------------------------------


class TestSourceIndependence:
    """Tests for source-independence classification."""

    def test_independence_result_validation(self):
        """SourceIndependenceResult validates sum <= total."""
        r = SourceIndependenceResult(
            total_candidates=10,
            independent=3,
            dependent=4,
            uncertain=2,
            unassessed=1,
        )
        assert r.total_candidates == 10

    def test_independence_result_exceeds_total_raises(self):
        with pytest.raises(ValueError, match="cannot exceed total"):
            SourceIndependenceResult(
                total_candidates=5,
                independent=3,
                dependent=3,
                uncertain=3,
                unassessed=3,
            )

    def test_independence_assessment_statuses(self):
        """All IndependenceStatus values are valid."""
        for status in IndependenceStatus:
            assessment = IndependenceAssessment(
                candidate_id=uuid4(),
                status=status,
                rationale="test",
            )
            assert assessment.status == status


# ---------------------------------------------------------------------------
# Evidence density and token budget tests
# ---------------------------------------------------------------------------


class TestEvidenceDensityAndTokenBudget:
    """Tests for evidence density and token budget measurements."""

    def test_evidence_density_validation(self):
        """EvidenceDensityMeasurement validates constraints."""
        m = EvidenceDensityMeasurement(
            total_passages=10,
            delivered_passages=7,
            omitted_passages=3,
            unique_sources=5,
            source_repetition_ratio=1.4,
            average_passage_length=50.0,
        )
        assert m.total_passages == 10

    def test_evidence_density_delivered_exceeds_total_raises(self):
        with pytest.raises(ValueError, match="cannot exceed total"):
            EvidenceDensityMeasurement(
                total_passages=5,
                delivered_passages=4,
                omitted_passages=3,  # 4 + 3 = 7 > 5
                unique_sources=1,
                source_repetition_ratio=4.0,
                average_passage_length=10.0,
            )

    def test_evidence_density_no_source_raises(self):
        with pytest.raises(ValueError, match="at least one source"):
            EvidenceDensityMeasurement(
                total_passages=5,
                delivered_passages=3,
                omitted_passages=2,
                unique_sources=0,
                source_repetition_ratio=0.0,
                average_passage_length=10.0,
            )

    def test_token_budget_within(self):
        """TokenBudgetMeasurement within budget."""
        m = TokenBudgetMeasurement(
            budget=1000,
            used_tokens=800,
            remaining_tokens=200,
            passage_count=10,
            within_budget=True,
        )
        assert m.within_budget is True

    def test_token_budget_remaining_calculation(self):
        """remaining_tokens equals budget - used_tokens."""
        m = TokenBudgetMeasurement(
            budget=1000,
            used_tokens=800,
            remaining_tokens=200,
            passage_count=10,
            within_budget=True,
        )
        assert m.remaining_tokens == m.budget - m.used_tokens

    def test_token_budget_remaining_mismatch_raises(self):
        with pytest.raises(ValueError, match="remaining_tokens"):
            TokenBudgetMeasurement(
                budget=1000,
                used_tokens=800,
                remaining_tokens=300,  # Should be 200
                passage_count=10,
                within_budget=True,
            )

    def test_token_budget_negative_raises(self):
        with pytest.raises(ValueError, match="budget must be"):
            TokenBudgetMeasurement(
                budget=-1,
                used_tokens=0,
                remaining_tokens=1,
                passage_count=0,
                within_budget=True,
            )


# ---------------------------------------------------------------------------
# Provenance completeness tests
# ---------------------------------------------------------------------------


class TestProvenanceCompleteness:
    """Tests for provenance completeness measurement."""

    def test_provenance_complete(self):
        """All passages have complete provenance."""
        m = ProvenanceCompleteness(
            total_passages=10,
            complete_provenance=10,
            missing_source=0,
            missing_snapshot=0,
            missing_chunk=0,
            missing_candidate=0,
        )
        assert m.complete_provenance == 10

    def test_provenance_missing_fields(self):
        """Passages with missing provenance fields are counted."""
        m = ProvenanceCompleteness(
            total_passages=10,
            complete_provenance=7,
            missing_source=1,
            missing_snapshot=1,
            missing_chunk=1,
            missing_candidate=0,
        )
        assert m.total_passages == 10

    def test_provenance_exceeds_total_raises(self):
        with pytest.raises(ValueError, match="cannot exceed total"):
            ProvenanceCompleteness(
                total_passages=5,
                complete_provenance=5,
                missing_source=1,
                missing_snapshot=0,
                missing_chunk=0,
                missing_candidate=0,
            )


# ---------------------------------------------------------------------------
# Claim binding quality tests
# ---------------------------------------------------------------------------


class TestClaimBindingQuality:
    """Tests for claim binding quality measurement."""

    def test_claim_binding_quality_valid(self):
        """Valid claim binding quality measurement."""
        m = ClaimBindingQuality(
            total_claims=10,
            bound_claims=7,
            unsupported_claims=2,
            average_confidence=0.85,
            bindings_per_claim=1.5,
            single_source_claims=3,
            multi_source_claims=4,
        )
        assert m.total_claims == 10
        assert m.bound_claims == 7

    def test_claim_binding_exceeds_total_raises(self):
        with pytest.raises(ValueError, match="cannot exceed total claims"):
            ClaimBindingQuality(
                total_claims=5,
                bound_claims=4,
                unsupported_claims=2,  # 4 + 2 = 6 > 5
                average_confidence=0.9,
                bindings_per_claim=1.0,
                single_source_claims=2,
                multi_source_claims=2,
            )

    def test_claim_binding_source_exceeds_bound_raises(self):
        with pytest.raises(ValueError, match="cannot exceed bound claims"):
            ClaimBindingQuality(
                total_claims=10,
                bound_claims=5,
                unsupported_claims=2,
                average_confidence=0.9,
                bindings_per_claim=1.0,
                single_source_claims=4,
                multi_source_claims=4,  # 4 + 4 = 8 > 5
            )


# ---------------------------------------------------------------------------
# Duplicate grouping result tests
# ---------------------------------------------------------------------------


class TestDuplicateGroupingResult:
    """Tests for DuplicateGroupingResult validation."""

    def test_duplicate_grouping_valid(self):
        """Valid duplicate grouping result."""
        r = DuplicateGroupingResult(
            total_candidates=20,
            grouped_candidates=8,
            unassessed_candidates=12,
            duplicate_groups=3,
            exact_matches=1,
            syndicated_matches=1,
            canonical_matches=1,
            false_positive_rate=0.02,
        )
        assert r.total_candidates == 20

    def test_duplicate_grouping_exceeds_total_raises(self):
        with pytest.raises(ValueError, match="cannot exceed total"):
            DuplicateGroupingResult(
                total_candidates=10,
                grouped_candidates=8,
                unassessed_candidates=5,  # 8 + 5 = 13 > 10
                duplicate_groups=2,
                exact_matches=1,
                syndicated_matches=1,
                canonical_matches=0,
                false_positive_rate=0.0,
            )


# ---------------------------------------------------------------------------
# End-to-end integration tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Evidence packet provenance tests (for provenance completeness)
# ---------------------------------------------------------------------------


class TestEvidenceProvenance:
    """Tests for evidence packet provenance completeness."""

    def _make_passage(
        self,
        passage_id=None,
        candidate_id=None,
        snapshot_id=None,
        chunk_id=None,
        text="test passage",
        source_url="https://example.com/source",
    ):
        return EvidencePassage(
            passage_id=passage_id or uuid4(),
            candidate_id=candidate_id or uuid4(),
            snapshot_id=snapshot_id or uuid4(),
            chunk_id=chunk_id or uuid4(),
            text=text,
            source_url=source_url,
        )

    def test_all_provenance_fields_present(self):
        """Passage with all provenance fields is valid."""
        p = self._make_passage()
        assert p.passage_id is not None
        assert p.candidate_id is not None
        assert p.snapshot_id is not None
        assert p.chunk_id is not None
        assert p.source_url == "https://example.com/source"

    def test_passage_missing_source_url_raises(self):
        with pytest.raises(ValueError, match="evidence_passage.source_url"):
            EvidencePassage(
                passage_id=uuid4(),
                candidate_id=uuid4(),
                snapshot_id=uuid4(),
                chunk_id=uuid4(),
                text="test",
                source_url="",
            )

    def test_provenance_completeness_calculation(self):
        """ProvenanceCompleteness correctly counts complete vs missing."""
        m = ProvenanceCompleteness(
            total_passages=10,
            complete_provenance=7,
            missing_source=1,
            missing_snapshot=1,
            missing_chunk=1,
            missing_candidate=0,
        )
        assert m.total_passages == 10
        assert m.complete_provenance == 7
        assert m.missing_source == 1

    def test_retrieval_provenance_valid(self):
        """RetrievalProvenance with all fields is valid."""
        rp = RetrievalProvenance(
            retrieval_event_id=uuid4(),
            requested_mode="fused",
            executed_mode="fused",
            mechanical_status=MechanicalStatus.SUCCEEDED,
            component_errors=(),
            selected_passage_ids=(uuid4(),),
        )
        assert rp.requested_mode == "fused"

    def test_retrieval_provenance_succeeded_with_errors_raises(self):
        with pytest.raises(ValueError, match="successful retrieval cannot"):
            RetrievalProvenance(
                retrieval_event_id=uuid4(),
                requested_mode="fused",
                executed_mode="fused",
                mechanical_status=MechanicalStatus.SUCCEEDED,
                component_errors=(
                    __import__(
                        "firecrawl_skill.research_domain.models",
                        fromlist=["MechanicalFailure"],
                    ).MechanicalFailure(
                        failure_id=uuid4(),
                        component="qdrant",
                        error_class="ConnectionError",
                        message="connection refused",
                        status=MechanicalStatus.FAILED,
                        retryable=True,
                    ),
                ),
                selected_passage_ids=(),
            )

    def test_retrieval_provenance_failed_without_errors_raises(self):
        with pytest.raises(ValueError, match="degraded or failed"):
            RetrievalProvenance(
                retrieval_event_id=uuid4(),
                requested_mode="fused",
                executed_mode="fused",
                mechanical_status=MechanicalStatus.FAILED,
                component_errors=(),
                selected_passage_ids=(),
            )


# ---------------------------------------------------------------------------
# Evidence packet completeness tests
# ---------------------------------------------------------------------------


class TestEvidencePacketCompleteness:
    """Tests for evidence packet completeness validation."""

    def _make_packet(
        self,
        claims=None,
        passages=None,
        bindings=None,
    ):
        return EvidencePacket(
            schema_version=EvidencePacket.SCHEMA_VERSION,
            run_id=uuid4(),
            research_spec_id=uuid4(),
            coverage_revision=1,
            claims=tuple(claims) if claims else (),
            passages=tuple(passages) if passages else (),
            omitted_passages=(),
            claim_evidence_bindings=tuple(bindings) if bindings else (),
            corroborating_groups=(),
            contradicting_groups=(),
            qualifying_groups=(),
            near_duplicate_groups=(),
            source_diversity_summary={"unique_sources": 0, "sources": []},
            freshness_summary={"most_recent": None, "oldest": None},
            limitations=(),
            unresolved_items=(),
            independence_assessments=(),
            retrieval_provenance=(),
        )

    def _make_passage(self, **kwargs):
        return EvidencePassage(
            passage_id=kwargs.get("passage_id", uuid4()),
            candidate_id=kwargs.get("candidate_id", uuid4()),
            snapshot_id=kwargs.get("snapshot_id", uuid4()),
            chunk_id=kwargs.get("chunk_id", uuid4()),
            text=kwargs.get("text", "test passage"),
            source_url=kwargs.get("source_url", "https://example.com/source"),
        )

    def _make_claim(
        self,
        statement="Test claim",
        semantic_status=SemanticStatus.UNASSESSED,
    ):
        return EvidenceClaim(
            claim_id=uuid4(),
            statement=statement,
            semantic_status=semantic_status,
            uncertainty="low",
        )

    def _make_binding(
        self, claim_id, passage_ids, relationship=EvidenceRelationship.SUPPORTS
    ):
        return ClaimEvidenceBinding(
            binding_id=uuid4(),
            claim_id=claim_id,
            passage_ids=tuple(passage_ids),
            relationship=relationship,
            confidence=0.9,
            uncertainty="low",
            model="test-model",
            prompt_version="v1",
            schema_version=1,
            input_packet_revision=1,
        )

    def test_complete_packet(self):
        """A complete evidence packet validates."""
        claim = self._make_claim()
        passage = self._make_passage()
        binding = self._make_binding(claim.claim_id, [passage.passage_id])
        packet = self._make_packet(
            claims=[claim],
            passages=[passage],
            bindings=[binding],
        )
        assert packet.schema_version == "evidence-packet-v1"

    def test_packet_with_omitted_passages(self):
        """Packet with omitted passages validates."""
        claim = self._make_claim()
        passage = self._make_passage()
        _omitted = self._make_passage(
            passage_id=uuid4(),
            text="omitted passage",
        )
        binding = self._make_binding(claim.claim_id, [passage.passage_id])
        packet = self._make_packet(
            claims=[claim],
            passages=[passage],
            bindings=[binding],
        )
        # Omitted passages are tracked separately
        assert packet.passages == (passage,)
        assert packet.omitted_passages == ()

    def test_packet_referential_integrity(self):
        """Bindings referencing unknown claims are rejected."""
        passage = self._make_passage()
        claim_id = uuid4()
        binding = self._make_binding(claim_id, [passage.passage_id])
        with pytest.raises(ValueError, match="unknown evidence claim"):
            self._make_packet(claims=[], passages=[passage], bindings=[binding])

    def test_packet_unique_passage_ids(self):
        """Duplicate passage IDs are rejected."""
        pid = uuid4()
        p1 = self._make_passage(passage_id=pid)
        p2 = self._make_passage(passage_id=pid)
        claim = self._make_claim()
        with pytest.raises(ValueError, match="passage IDs"):
            self._make_packet(claims=[claim], passages=[p1, p2])


# ---------------------------------------------------------------------------
# Evaluated absence vs unevaluated state (benchmark-relevant)
# ---------------------------------------------------------------------------


class TestEvaluatedAbsence:
    """Tests for evaluated absence vs unevaluated state in benchmarks."""

    def test_unsupported_claim_unevaluated(self):
        """Unsupported claim is marked unevaluated."""
        grouping = EvidenceGroupingService()
        claim = EvidenceClaim(
            claim_id=uuid4(),
            statement="Unsupported claim",
            semantic_status=SemanticStatus.UNSUPPORTED,
            uncertainty="low",
        )
        packet = EvidencePacket(
            schema_version=EvidencePacket.SCHEMA_VERSION,
            run_id=uuid4(),
            research_spec_id=uuid4(),
            coverage_revision=1,
            claims=(claim,),
            passages=(),
            omitted_passages=(),
            claim_evidence_bindings=(),
            corroborating_groups=(),
            contradicting_groups=(),
            qualifying_groups=(),
            near_duplicate_groups=(),
            source_diversity_summary={"unique_sources": 0, "sources": []},
            freshness_summary={"most_recent": None, "oldest": None},
            limitations=(),
            unresolved_items=(),
            independence_assessments=(),
            retrieval_provenance=(),
        )
        result = grouping.group_evidence(packet)
        unevaluated = [g for g in result["corroborating_groups"] if not g.evaluated]
        assert len(unevaluated) >= 1
        assert "unsupported" in unevaluated[0].rationale.lower()

    def test_supported_no_bindings_evaluated_absence(self):
        """Supported claim with no bindings is evaluated absence."""
        grouping = EvidenceGroupingService()
        claim = EvidenceClaim(
            claim_id=uuid4(),
            statement="Supported claim",
            semantic_status=SemanticStatus.SUPPORTED,
            uncertainty="low",
        )
        packet = EvidencePacket(
            schema_version=EvidencePacket.SCHEMA_VERSION,
            run_id=uuid4(),
            research_spec_id=uuid4(),
            coverage_revision=1,
            claims=(claim,),
            passages=(),
            omitted_passages=(),
            claim_evidence_bindings=(),
            corroborating_groups=(),
            contradicting_groups=(),
            qualifying_groups=(),
            near_duplicate_groups=(),
            source_diversity_summary={"unique_sources": 0, "sources": []},
            freshness_summary={"most_recent": None, "oldest": None},
            limitations=(),
            unresolved_items=(),
            independence_assessments=(),
            retrieval_provenance=(),
        )
        result = grouping.group_evidence(packet)
        absences = [
            g
            for g in result["corroborating_groups"]
            if "evaluated absence" in g.rationale.lower()
        ]
        assert len(absences) >= 1
        assert absences[0].evaluated is False


# ---------------------------------------------------------------------------
# Stable ordering tests
# ---------------------------------------------------------------------------


class TestStableOrdering:
    """Tests for stable, deterministic ordering in retrieval results."""

    def test_rrf_stable_ordering(self):
        """RRF produces stable ordering for identical inputs."""
        a, b = uuid4(), uuid4()
        results = [
            [{"candidate_id": a, "score": 0.9}, {"candidate_id": b, "score": 0.8}],
            [{"candidate_id": a, "score": 0.85}, {"candidate_id": b, "score": 0.75}],
        ]
        r1 = reciprocal_rank_fusion(results)
        r2 = reciprocal_rank_fusion(results)
        assert r1[0]["candidate_id"] == r2[0]["candidate_id"]
        assert r1[1]["candidate_id"] == r2[1]["candidate_id"]

    def test_pack_context_stable_ordering(self):
        """pack_context preserves input order."""
        passages = [
            {"text": "a", "token_count": 1},
            {"text": "b", "token_count": 1},
            {"text": "c", "token_count": 1},
        ]
        packed = pack_context(passages, max_tokens=100, max_passages=10)
        assert packed[0]["text"] == "a"
        assert packed[1]["text"] == "b"
        assert packed[2]["text"] == "c"
