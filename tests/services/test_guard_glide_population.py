"""Read-only population adapter preserves the existing review contract."""

from unittest.mock import AsyncMock, MagicMock

from echo_v2.services.guard_quality_estimation import GuardQualityEstimationService


async def test_glide_population_uses_first_blind_label_and_exact_latest_frame():
    session_factory = MagicMock()
    session = session_factory.return_value.__aenter__.return_value
    query_result = MagicMock()
    session.execute = AsyncMock(return_value=query_result)
    query_result.mappings.return_value.all.return_value = [
        {
            "evaluation_id": "latest",
            "analyzer_decision": "alert",
            "judge_decision": "review",
        },
    ]
    row = {
        "evaluation_id": "latest",
        "sample_id": "sample",
        "analyzer_decision": "alert",
        "judge_decision": "review",
        "analyzer_model": "a",
        "analyzer_version": "a1",
        "analyzer_prompt_version": "p1",
        "judge_model": "j",
        "judge_prompt_version": "p2",
        "inclusion_probability": 1,
        "status": "reviewed",
        "human_label": "review",
    }
    sampling = MagicMock()
    sampling.population_projection = AsyncMock(
        return_value=[row, {**row, "evaluation_id": "superseded"}]
    )
    service = GuardQualityEstimationService(
        session_factory=session_factory, sampling=sampling
    )
    service._initial_labels = AsyncMock(return_value={"sample": "alert"})
    service._exposed_sample_ids = AsyncMock(return_value=set())
    result = await service.glide_estimates(
        period="all", guard_type="cognitive", analyzer_prompt_version=None
    )
    assert result["eligible_population"] == 1
    assert result["frame_missing"] == 0
    assert result["analyzer"]["accuracy"]["value"] == 1
    assert result["judge"]["accuracy"]["value"] == 0
    service._exposed_sample_ids = AsyncMock(return_value={"sample"})
    excluded = await service.glide_estimates(
        period="all", guard_type="cognitive", analyzer_prompt_version=None
    )
    assert excluded["blind_labels"] == 0
    assert excluded["analyzer"]["accuracy"]["reason"] == "selected_labels_incomplete"
    sampling.population_projection.return_value = []
    missing = await service.glide_estimates(
        period="all", guard_type="cognitive", analyzer_prompt_version=None
    )
    assert missing["frame_missing"] == 1
    assert missing["analyzer"]["accuracy"]["reason"] == "incomplete_frame"


async def test_newsletter_empty_cohort_is_not_cognitive_population():
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    query_result = MagicMock()
    session.execute = AsyncMock(return_value=query_result)
    query_result.mappings.return_value.all.return_value = []
    sampling = MagicMock()
    sampling.population_projection = AsyncMock(return_value=[])
    service = GuardQualityEstimationService(session_factory=factory, sampling=sampling)
    result = await service.glide_estimates(
        period="all", guard_type="newsletter", analyzer_prompt_version="newsletter-v2"
    )
    assert result["guard_type"] == "newsletter"
    assert result["unit"] == "judged window"
    assert result["analyzer"]["accuracy"]["reason"] == "empty_population"
    assert result["sampling"]["reason"] == "empty_population"
