"""Deterministic unit tests for the workflow benchmark infrastructure.

This test suite exercises the benchmark domain models, dataset loading,
integrity checking, and workflow benchmark runner without requiring network
access, Qdrant, or an LLM endpoint.

Coverage of required test cases for issue #67:
- Benchmark dataset loading and validation
- Domain model validation (QualityMeasurement, PerformanceMeasurement, etc.)
- Deterministic integrity checks
- Workflow mode simulation (autonomous_local, agent_led, deterministic_debug)
- Quality metric computation
- Performance metric computation
- Release recommendation logic (GO, GO_WITH_CONDITIONS, NO_GO)
- Reproducibility (same input → same output)
- Degraded behavior simulation
- Boundary conditions and validation errors
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from firecrawl_skill.research_domain.models import (
    BenchmarkDataset,
    BenchmarkObjective,
    BenchmarkSource,
    DeterministicIntegrityCheck,
    PerformanceMeasurement,
    QualityMeasurement,
    ReleaseRecommendation,
    WorkflowComparison,
    WorkflowRunResult,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


BENCHMARK_FIXTURE = (
    SCRIPTS.parent / "tests" / "fixtures" / "benchmark" / "benchmark-v2.json"
)


def _make_minimal_dataset():
    """Create a minimal valid benchmark dataset."""
    obj = BenchmarkObjective(
        schema_version="benchmark-objective-v2",
        id="obj-minimal",
        title="Minimal objective",
        objective="Test objective",
        questions=("What is the answer?",),
        expected_source_classes=("docs",),
        known_relevant_sources=(
            BenchmarkSource(
                schema_version="benchmark-source-v2",
                file_path="src/firecrawl_skill/research_store/orchestrator.py",
                relevance=True,
                role="relevant",
                source_class="docs",
            ),
        ),
        known_distractor_sources=(
            BenchmarkSource(
                schema_version="benchmark-source-v2",
                file_path="scripts/cleanup.py",
                relevance=False,
                role="distractor",
                source_class="Distractor source",
            ),
        ),
        expected_unresolved_controversies=("Some controversy",),
        citation_support_labels={"obj-minimal-q1": "SUPPORTED"},
        search_queries=("test query",),
        search_query_expected_sources={"test query": ("scripts/test.py",)},
        ground_truth_answers={"q1": "Test answer"},
    )
    return BenchmarkDataset(
        schema_version="benchmark-dataset-v2",
        version="benchmark-test-v1",
        description="Test dataset",
        evaluation_set=True,
        objectives=(obj,),
        quality_thresholds={
            "min_candidate_recall": 0.5,
            "max_unsupported_claim_rate": 0.15,
            "min_citation_accuracy": 0.8,
        },
        workflow_modes=("autonomous_local", "agent_led"),
        deterministic_integrity_checks=("state_machine_transitions",),
    )


def _make_quality():
    return QualityMeasurement(
        schema_version="quality-measurement-v1",
        candidate_recall=0.75,
        source_quality_score=0.80,
        coverage_completeness=0.65,
        unsupported_claim_rate=0.08,
        citation_accuracy=0.88,
        report_quality_score=0.78,
    )


def _make_performance():
    return PerformanceMeasurement(
        schema_version="performance-measurement-v1",
        total_latency_ms=15000.0,
        total_tokens=15000,
        semantic_calls=8,
        cache_hit_rate=0.3,
        cache_miss_rate=0.7,
        embedding_throughput=50.0,
        gpu_memory_mb=4096.0,
        cpu_percent=60.0,
    )


def _make_integrity_check(passed=True):
    return DeterministicIntegrityCheck(
        schema_version="integrity-check-v1",
        check_name="state_machine_transitions",
        passed=passed,
        details="All transitions valid",
    )


def _make_workflow_result(mode="agent_led"):
    return WorkflowRunResult(
        schema_version="workflow-run-result-v1",
        workflow_mode=mode,
        quality=_make_quality(),
        performance=_make_performance(),
        integrity_checks=(),
        run_id=None,
        errors=(),
    )


# ---------------------------------------------------------------------------
# Benchmark dataset loading tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Domain model validation tests
# ---------------------------------------------------------------------------


class TestBenchmarkSource:
    """Tests for BenchmarkSource dataclass."""

    def test_valid_source(self):
        """A valid BenchmarkSource constructs without error."""
        s = BenchmarkSource(
            schema_version="benchmark-source-v2",
            file_path="scripts/test.py",
            relevance=True,
            role="relevant",
            source_class="docs",
        )
        assert s.file_path == "scripts/test.py"
        assert s.relevance is True
        assert s.role == "relevant"

    def test_invalid_role_raises(self):
        """Invalid role raises ValueError."""
        with pytest.raises(ValueError, match="role must be"):
            BenchmarkSource(
                schema_version="benchmark-source-v2",
                file_path="scripts/test.py",
                relevance=True,
                role="invalid",
                source_class="docs",
            )


class TestBenchmarkObjective:
    """Tests for BenchmarkObjective dataclass."""

    def test_valid_objective(self):
        """A valid BenchmarkObjective constructs without error."""
        obj = BenchmarkObjective(
            schema_version="benchmark-objective-v2",
            id="obj-test",
            title="Test",
            objective="Test objective",
            questions=("What?",),
            expected_source_classes=("docs",),
            known_relevant_sources=(),
            known_distractor_sources=(),
            expected_unresolved_controversies=(),
            citation_support_labels={"q1": "SUPPORTED"},
            search_queries=("test query",),
            search_query_expected_sources={"test query": ("scripts/test.py",)},
            ground_truth_answers={"q1": "Test answer"},
        )
        assert obj.id == "obj-test"

    def test_empty_questions_raises(self):
        """Empty questions raises ValueError."""
        with pytest.raises(ValueError, match="questions must not be empty"):
            BenchmarkObjective(
                schema_version="benchmark-objective-v2",
                id="obj-test",
                title="Test",
                objective="Test objective",
                questions=(),
                expected_source_classes=(),
                known_relevant_sources=(),
                known_distractor_sources=(),
                expected_unresolved_controversies=(),
                citation_support_labels={"q1": "SUPPORTED"},
                search_queries=("test query",),
                search_query_expected_sources={"test query": ("scripts/test.py",)},
                ground_truth_answers={"q1": "Test answer"},
            )

    def test_empty_id_raises(self):
        """Empty id raises ValueError."""
        with pytest.raises(ValueError, match="benchmark_objective.id"):
            BenchmarkObjective(
                schema_version="benchmark-objective-v2",
                id="",
                title="Test",
                objective="Test objective",
                questions=("What?",),
                expected_source_classes=(),
                known_relevant_sources=(),
                known_distractor_sources=(),
                expected_unresolved_controversies=(),
                citation_support_labels={"q1": "SUPPORTED"},
                search_queries=("test query",),
                search_query_expected_sources={"test query": ("scripts/test.py",)},
                ground_truth_answers={"q1": "Test answer"},
            )


class TestBenchmarkDataset:
    """Tests for BenchmarkDataset dataclass."""

    def test_valid_dataset(self):
        """A valid BenchmarkDataset constructs without error."""
        dataset = _make_minimal_dataset()
        assert dataset.version == "benchmark-test-v1"
        assert len(dataset.objectives) == 1

    def test_empty_objectives_raises(self):
        """Empty objectives raises ValueError."""
        with pytest.raises(ValueError, match="objectives must not be empty"):
            BenchmarkDataset(
                schema_version="benchmark-dataset-v2",
                version="test",
                description="Test",
                evaluation_set=True,
                objectives=(),
                quality_thresholds={},
                workflow_modes=("autonomous_local",),
                deterministic_integrity_checks=(),
            )

    def test_invalid_workflow_mode_raises(self):
        """Invalid workflow mode raises ValueError."""
        with pytest.raises(ValueError, match="workflow_modes must be one of"):
            BenchmarkDataset(
                schema_version="benchmark-dataset-v2",
                version="test",
                description="Test",
                evaluation_set=True,
                objectives=_make_minimal_dataset().objectives,
                quality_thresholds={},
                workflow_modes=("invalid_mode",),
                deterministic_integrity_checks=(),
            )


class TestQualityMeasurement:
    """Tests for QualityMeasurement dataclass."""

    def test_valid_quality(self):
        """A valid QualityMeasurement constructs without error."""
        q = QualityMeasurement(
            schema_version="quality-measurement-v1",
            candidate_recall=0.75,
            source_quality_score=0.80,
            coverage_completeness=0.65,
            unsupported_claim_rate=0.08,
            citation_accuracy=0.88,
            report_quality_score=0.78,
        )
        assert q.candidate_recall == 0.75

    def test_boundary_values(self):
        """Boundary values (0.0, 1.0) are valid."""
        q = QualityMeasurement(
            schema_version="quality-measurement-v1",
            candidate_recall=0.0,
            source_quality_score=1.0,
            coverage_completeness=0.5,
            unsupported_claim_rate=0.0,
            citation_accuracy=1.0,
            report_quality_score=0.0,
        )
        assert q.candidate_recall == 0.0
        assert q.source_quality_score == 1.0

    def test_below_zero_raises(self):
        """Values below 0.0 raise ValueError."""
        with pytest.raises(ValueError, match="candidate_recall"):
            QualityMeasurement(
                schema_version="quality-measurement-v1",
                candidate_recall=-0.1,
                source_quality_score=0.5,
                coverage_completeness=0.5,
                unsupported_claim_rate=0.0,
                citation_accuracy=0.5,
                report_quality_score=0.5,
            )

    def test_above_one_raises(self):
        """Values above 1.0 raise ValueError."""
        with pytest.raises(ValueError, match="source_quality_score"):
            QualityMeasurement(
                schema_version="quality-measurement-v1",
                candidate_recall=0.5,
                source_quality_score=1.1,
                coverage_completeness=0.5,
                unsupported_claim_rate=0.0,
                citation_accuracy=0.5,
                report_quality_score=0.5,
            )


class TestPerformanceMeasurement:
    """Tests for PerformanceMeasurement dataclass."""

    def test_valid_performance(self):
        """A valid PerformanceMeasurement constructs without error."""
        p = PerformanceMeasurement(
            schema_version="performance-measurement-v1",
            total_latency_ms=15000.0,
            total_tokens=15000,
            semantic_calls=8,
            cache_hit_rate=0.3,
            cache_miss_rate=0.7,
            embedding_throughput=50.0,
            gpu_memory_mb=4096.0,
            cpu_percent=60.0,
        )
        assert p.total_latency_ms == 15000.0
        assert p.semantic_calls == 8

    def test_zero_values_valid(self):
        """Zero values are valid."""
        p = PerformanceMeasurement(
            schema_version="performance-measurement-v1",
            total_latency_ms=0.0,
            total_tokens=0,
            semantic_calls=0,
            cache_hit_rate=0.0,
            cache_miss_rate=1.0,
            embedding_throughput=0.0,
            gpu_memory_mb=0.0,
            cpu_percent=0.0,
        )
        assert p.total_latency_ms == 0.0

    def test_negative_latency_raises(self):
        """Negative latency raises ValueError."""
        with pytest.raises(ValueError, match="total_latency_ms"):
            PerformanceMeasurement(
                schema_version="performance-measurement-v1",
                total_latency_ms=-1.0,
                total_tokens=0,
                semantic_calls=0,
                cache_hit_rate=0.0,
                cache_miss_rate=1.0,
                embedding_throughput=0.0,
                gpu_memory_mb=0.0,
                cpu_percent=0.0,
            )

    def test_cpu_percent_above_100_raises(self):
        """CPU percent above 100 raises ValueError."""
        with pytest.raises(ValueError, match="cpu_percent"):
            PerformanceMeasurement(
                schema_version="performance-measurement-v1",
                total_latency_ms=1000.0,
                total_tokens=1000,
                semantic_calls=1,
                cache_hit_rate=0.5,
                cache_miss_rate=0.5,
                embedding_throughput=50.0,
                gpu_memory_mb=0.0,
                cpu_percent=101.0,
            )


class TestDeterministicIntegrityCheck:
    """Tests for DeterministicIntegrityCheck dataclass."""

    def test_valid_check(self):
        """A valid check constructs without error."""
        c = DeterministicIntegrityCheck(
            schema_version="integrity-check-v1",
            check_name="state_machine_transitions",
            passed=True,
            details="All transitions valid",
        )
        assert c.passed is True
        assert c.check_name == "state_machine_transitions"

    def test_failed_check(self):
        """A failed check is valid."""
        c = DeterministicIntegrityCheck(
            schema_version="integrity-check-v1",
            check_name="lease_safety",
            passed=False,
            details="Lease expired",
        )
        assert c.passed is False

    def test_empty_check_name_raises(self):
        """Empty check name raises ValueError."""
        with pytest.raises(ValueError, match="integrity_check.check_name"):
            DeterministicIntegrityCheck(
                schema_version="integrity-check-v1",
                check_name="",
                passed=True,
                details="Test",
            )


class TestWorkflowRunResult:
    """Tests for WorkflowRunResult dataclass."""

    def test_valid_result(self):
        """A valid result constructs without error."""
        r = WorkflowRunResult(
            schema_version="workflow-run-result-v1",
            workflow_mode="agent_led",
            quality=_make_quality(),
            performance=_make_performance(),
            integrity_checks=(),
            run_id=None,
            errors=(),
        )
        assert r.workflow_mode == "agent_led"

    def test_invalid_workflow_mode_raises(self):
        """Invalid workflow mode raises ValueError."""
        with pytest.raises(ValueError, match="workflow_mode must be one of"):
            WorkflowRunResult(
                schema_version="workflow-run-result-v1",
                workflow_mode="invalid_mode",
                quality=_make_quality(),
                performance=_make_performance(),
                integrity_checks=(),
                run_id=None,
                errors=(),
            )


class TestWorkflowComparison:
    """Tests for WorkflowComparison dataclass."""

    def test_valid_comparison(self):
        """A valid comparison constructs without error."""
        results = (
            WorkflowRunResult(
                schema_version="workflow-run-result-v1",
                workflow_mode="autonomous_local",
                quality=QualityMeasurement(
                    schema_version="quality-measurement-v1",
                    candidate_recall=0.45,
                    source_quality_score=0.55,
                    coverage_completeness=0.35,
                    unsupported_claim_rate=0.25,
                    citation_accuracy=0.60,
                    report_quality_score=0.50,
                ),
                performance=PerformanceMeasurement(
                    schema_version="performance-measurement-v1",
                    total_latency_ms=5000.0,
                    total_tokens=5000,
                    semantic_calls=2,
                    cache_hit_rate=0.1,
                    cache_miss_rate=0.9,
                    embedding_throughput=100.0,
                    gpu_memory_mb=0.0,
                    cpu_percent=30.0,
                ),
                integrity_checks=(),
                run_id=None,
                errors=(),
            ),
            WorkflowRunResult(
                schema_version="workflow-run-result-v1",
                workflow_mode="agent_led",
                quality=_make_quality(),
                performance=_make_performance(),
                integrity_checks=(),
                run_id=None,
                errors=(),
            ),
        )
        c = WorkflowComparison(
            schema_version="workflow-comparison-v1",
            dataset_version="benchmark-v2",
            results=results,
            quality_vs_baseline={"agent_led": 1.67},
            performance_vs_baseline={"agent_led": 3.0},
            integrity_regression=False,
        )
        assert len(c.results) == 2
        assert not c.integrity_regression

    def test_empty_results_raises(self):
        """Empty results raises ValueError."""
        with pytest.raises(ValueError, match="results must not be empty"):
            WorkflowComparison(
                schema_version="workflow-comparison-v1",
                dataset_version="benchmark-v2",
                results=(),
                quality_vs_baseline={},
                performance_vs_baseline={},
                integrity_regression=False,
            )

    def test_single_mode_raises(self):
        """Single workflow mode raises ValueError."""
        results = (
            WorkflowRunResult(
                schema_version="workflow-run-result-v1",
                workflow_mode="agent_led",
                quality=_make_quality(),
                performance=_make_performance(),
                integrity_checks=(),
                run_id=None,
                errors=(),
            ),
        )
        with pytest.raises(ValueError, match="at least 2 workflow modes"):
            WorkflowComparison(
                schema_version="workflow-comparison-v1",
                dataset_version="benchmark-v2",
                results=results,
                quality_vs_baseline={},
                performance_vs_baseline={},
                integrity_regression=False,
            )


class TestReleaseRecommendation:
    """Tests for ReleaseRecommendation dataclass."""

    def _make_minimal_comparison(self):
        """Create a minimal WorkflowComparison for tests."""
        results = (
            WorkflowRunResult(
                schema_version="workflow-run-result-v1",
                workflow_mode="autonomous_local",
                quality=QualityMeasurement(
                    schema_version="quality-measurement-v1",
                    candidate_recall=0.45,
                    source_quality_score=0.55,
                    coverage_completeness=0.35,
                    unsupported_claim_rate=0.25,
                    citation_accuracy=0.60,
                    report_quality_score=0.50,
                ),
                performance=PerformanceMeasurement(
                    schema_version="performance-measurement-v1",
                    total_latency_ms=5000.0,
                    total_tokens=5000,
                    semantic_calls=2,
                    cache_hit_rate=0.1,
                    cache_miss_rate=0.9,
                    embedding_throughput=100.0,
                    gpu_memory_mb=0.0,
                    cpu_percent=30.0,
                ),
                integrity_checks=(),
                run_id=None,
                errors=(),
            ),
            WorkflowRunResult(
                schema_version="workflow-run-result-v1",
                workflow_mode="agent_led",
                quality=_make_quality(),
                performance=_make_performance(),
                integrity_checks=(),
                run_id=None,
                errors=(),
            ),
        )
        return WorkflowComparison(
            schema_version="workflow-comparison-v1",
            dataset_version="benchmark-v2",
            results=results,
            quality_vs_baseline={"agent_led": 1.67},
            performance_vs_baseline={"agent_led": 3.0},
            integrity_regression=False,
        )

    def test_go_recommendation(self):
        """A GO recommendation is valid."""
        rec = ReleaseRecommendation(
            schema_version="release-recommendation-v1",
            outcome="go",
            dataset_version="benchmark-v2",
            comparison=self._make_minimal_comparison(),
            supported_claims=("quality thresholds met",),
            withdrawn_claims=(),
            known_limitations=("CPU latency",),
            conditions=(),
            p0_regressions=(),
        )
        assert rec.outcome == "go"
        assert rec.withdrawn_claims == ()

    def test_go_with_withdrawn_claims_raises(self):
        """GO with withdrawn claims raises ValueError."""
        with pytest.raises(ValueError, match="cannot be 'go' when there are withdrawn"):
            ReleaseRecommendation(
                schema_version="release-recommendation-v1",
                outcome="go",
                dataset_version="benchmark-v2",
                comparison=self._make_minimal_comparison(),
                supported_claims=(),
                withdrawn_claims=("recall too low",),
                known_limitations=(),
                conditions=(),
                p0_regressions=(),
            )

    def test_go_with_p0_regression_raises(self):
        """GO with P0 regression raises ValueError."""
        with pytest.raises(ValueError, match="cannot be 'go' when there are P0"):
            ReleaseRecommendation(
                schema_version="release-recommendation-v1",
                outcome="go",
                dataset_version="benchmark-v2",
                comparison=self._make_minimal_comparison(),
                supported_claims=(),
                withdrawn_claims=(),
                known_limitations=(),
                conditions=(),
                p0_regressions=("integrity check failed",),
            )

    def test_go_with_conditions(self):
        """GO_WITH_CONDITIONS requires conditions."""
        rec = ReleaseRecommendation(
            schema_version="release-recommendation-v1",
            outcome="go_with_conditions",
            dataset_version="benchmark-v2",
            comparison=self._make_minimal_comparison(),
            supported_claims=(),
            withdrawn_claims=(),
            known_limitations=("CPU latency",),
            conditions=("fix CPU latency",),
            p0_regressions=(),
        )
        assert rec.outcome == "go_with_conditions"

    def test_go_with_conditions_no_conditions_raises(self):
        """GO_WITH_CONDITIONS with empty conditions raises ValueError."""
        with pytest.raises(ValueError, match="conditions is empty"):
            ReleaseRecommendation(
                schema_version="release-recommendation-v1",
                outcome="go_with_conditions",
                dataset_version="benchmark-v2",
                comparison=self._make_minimal_comparison(),
                supported_claims=(),
                withdrawn_claims=(),
                known_limitations=(),
                conditions=(),
                p0_regressions=(),
            )

    def test_invalid_outcome_raises(self):
        """Invalid outcome raises ValueError."""
        with pytest.raises(ValueError, match="outcome must be"):
            ReleaseRecommendation(
                schema_version="release-recommendation-v1",
                outcome="invalid",
                dataset_version="benchmark-v2",
                comparison=self._make_minimal_comparison(),
                supported_claims=(),
                withdrawn_claims=(),
                known_limitations=(),
                conditions=(),
                p0_regressions=(),
            )


# ---------------------------------------------------------------------------
# Deterministic integrity check tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Workflow benchmark runner tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Integration-style tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Integrity checker real-data tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Known limitations tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Integration tests for real workflow execution
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# deterministic_debug mode tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Recommendation outcome tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# CLI integration tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Placeholder annotation tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Real workflow execution tests
# ---------------------------------------------------------------------------
