"""Study orchestration against the existing quality and blind-review contracts."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

from echo_v2.services.guard_glide_quality import QualityUnit
from echo_v2.services.guard_glide_studies import WEEK, GuardGlideStudyService


def _service():
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    session.execute = AsyncMock(return_value=MagicMock())
    session.commit = AsyncMock()
    quality = MagicMock()
    quality.glide_population = AsyncMock()
    quality._initial_labels = AsyncMock()
    quality._exposed_sample_ids = AsyncMock()
    sampling = MagicMock()
    service = GuardGlideStudyService(
        session_factory=factory, quality=quality, sampling=sampling
    )
    return service, session, quality, sampling


def _rows(n):
    return [
        {
            "sample_id": str(i),
            "evaluation_id": str(i),
            "analyzer_decision": "no_alert",
            "judge_decision": "no_alert",
            "inclusion_probability": 1,
            "status": "selected",
            "analyzer_model": "a",
            "analyzer_version": "v",
            "analyzer_prompt_version": "p",
            "judge_model": "j",
            "judge_prompt_version": "jp",
        }
        for i in range(n)
    ]


def _study(t, completed=False):
    return {
        "id": "study",
        "guard_type": "cognitive",
        "window_start": t - WEEK,
        "window_end": t,
        "completed_at": t if completed else None,
        "method": "uniform_pilot",
        "version_key": ["a", "v", "p", "j", "jp"],
        "excluded_versions": 0,
        "members": [
            {
                "sample_id": "case",
                "analyzer": "no_alert",
                "judge": "no_alert",
                "selected": True,
                "probability": 1,
            }
        ],
        "result": {
            "analyzer": {"accuracy": {"available": True, "value": 1}},
            "blind_labels": 1,
        }
        if completed
        else None,
        "baseline": {"analyzer": {"accuracy": {"available": True, "ci_low": 1}}}
        if completed
        else None,
        "observations": [
            {
                "analyzer": "no_alert",
                "judge": "no_alert",
                "probability": 1,
                "selected": True,
                "label": "no_alert",
            }
        ]
        if completed
        else None,
        "monitor": None,
    }


async def test_freeze_initial_pilot_once_after_successful_sweep():
    service, session, quality, sampling = _service()
    now = datetime(2026, 12, 28, tzinfo=timezone.utc)
    sampling.last_successful_sweep_at = now - timedelta(minutes=1)
    service._history = AsyncMock(return_value=[])
    frame = _rows(1351)
    quality.glide_population.return_value = (
        {r["evaluation_id"]: ("no_alert", "no_alert") for r in frame},
        frame,
    )
    await service._advance("cognitive", now)
    args = session.execute.call_args.args[1]
    assert args["method"] == "uniform_pilot"
    assert args["end"] == sampling.last_successful_sweep_at
    members = json.loads(args["members"])
    assert len(members) == 1351 and sum(m["selected"] for m in members) == 100
    assert quality.glide_population.call_args.kwargs["until"] == args["end"]
    session.commit.assert_awaited_once()


async def test_never_freeze_incomplete_frame_or_early_future_week():
    service, session, quality, sampling = _service()
    now = datetime(2026, 12, 28, tzinfo=timezone.utc)
    sampling.last_successful_sweep_at = now
    service._history = AsyncMock(return_value=[])
    quality.glide_population.return_value = ({"missing": ("no_alert", "no_alert")}, [])
    await service._advance("cognitive", now)
    session.execute.assert_not_awaited()
    service._history.return_value = [_study(now - timedelta(days=6), completed=True)]
    await service._advance("cognitive", now)
    session.execute.assert_not_awaited()
    service._history.return_value = [_study(now - WEEK, completed=True)]
    quality.glide_population.return_value = ({}, [])
    await service._advance("cognitive", now)
    args = session.execute.call_args.args[1]
    assert args["start"] == now - WEEK
    assert args["end"] == now


async def test_status_uses_frozen_queue_and_ignores_unselected_original_census():
    service, session, quality, _ = _service()
    now = datetime(2026, 12, 28, tzinfo=timezone.utc)
    study = _study(now)
    study["members"].append(
        {
            **study["members"][0],
            "sample_id": "not-pilot",
            "selected": False,
            "probability": 0.5,
        }
    )
    study["members"][0]["probability"] = 0.5
    service._history = AsyncMock(return_value=[study])
    session.execute.return_value.mappings.return_value.all.return_value = [
        {"sample_id": "case", "status": "selected"}
    ]
    quality._initial_labels.return_value = {}
    quality._exposed_sample_ids.return_value = set()
    status = await service.status("cognitive")
    assert status["next_sample_id"] == "case"
    assert status["selected"] == 1
    assert session.execute.call_args.args[1]["ids"] == ["case"]
    service._history.return_value = []
    assert (await service.status("cognitive"))["state"] == "awaiting_frozen_frame"


async def test_complete_only_after_all_selected_blind_labels_and_persist_estimate():
    service, session, _, _ = _service()
    now = datetime(2026, 12, 28, tzinfo=timezone.utc)
    study = _study(now)
    service._selected_labels = AsyncMock(
        return_value=([QualityUnit("no_alert", "no_alert", 1, True, None)], ["case"], 0)
    )
    await service._complete([study])
    session.execute.assert_not_awaited()
    service._selected_labels.return_value = (
        [QualityUnit("no_alert", "no_alert", 1, True, "no_alert")],
        [],
        0,
    )
    await service._complete([study])
    result = json.loads(session.execute.call_args.args[1]["result"])
    assert result["analyzer"]["accuracy"]["value"] == 1
    assert result["blind_labels"] == 1
    assert result["invalid_labels"] == 0
    assert (
        json.loads(session.execute.call_args.args[1]["observations"])[0]["label"]
        == "no_alert"
    )
    service._selected_labels.return_value = (
        [QualityUnit("no_alert", "no_alert", 1, True, None)],
        [],
        1,
    )
    await service._complete([study])
    args = session.execute.call_args.args[1]
    assert json.loads(args["result"])["invalid_labels"] == 1
    assert json.loads(args["observations"]) is None
