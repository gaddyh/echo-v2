"""Publish a selected WaitingForMe case to the existing user queue.

This is an explicit development integration check. Use only a synthetic or
approved de-identified result in a development database/project.

Usage:
    ECHO_ENVIRONMENT=development \
    LANGSMITH_EVAL_PUBLISHING_ENABLED=true \
    LANGSMITH_EVAL_CONTENT_EXPORT_APPROVED=true \
    .venv/bin/python scripts/verify_user_annotation_queue.py <result_id>
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from dotenv import load_dotenv

load_dotenv()


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("result_id")
    args = parser.parse_args()
    if (
        os.environ.get("ECHO_ENVIRONMENT", "production").strip().lower()
        != "development"
    ):
        raise SystemExit("Refusing to publish unless ECHO_ENVIRONMENT=development")
    if os.environ.get(
        "LANGSMITH_EVAL_CONTENT_EXPORT_APPROVED", "false"
    ).lower() not in {
        "1",
        "true",
        "yes",
    }:
        raise SystemExit("Explicit development content approval is required")
    if not os.environ.get("USER_ANNOTATION_QUEUE_ID"):
        raise SystemExit("USER_ANNOTATION_QUEUE_ID is required")

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_session_factory, create_async_engine

    from echo_v2.domain.feedback import FeedbackVerdict, WaitingForMeFeedback
    from echo_v2.persistence.evaluation_publications import (
        PostgresEvaluationPublicationRepository,
    )
    from echo_v2.persistence.postgres_chat import PostgresWaitingForMeResultRepository
    from echo_v2.persistence.settings import load_db_settings
    from echo_v2.services.evaluation_publisher import (
        EvaluationPublisherSettings,
        LangSmithEvaluationPublisher,
    )

    engine = create_async_engine(load_db_settings().database_url)
    factory = async_session_factory(engine)
    result_repo = PostgresWaitingForMeResultRepository(factory)
    publisher = LangSmithEvaluationPublisher(
        repository=PostgresEvaluationPublicationRepository(factory),
        wfm_results=result_repo,
        settings=EvaluationPublisherSettings.from_env(),
    )
    if not publisher.enabled:
        await engine.dispose()
        raise SystemExit("LangSmith evaluation publishing is not fully configured")

    result = await result_repo.get_by_id(args.result_id)
    if result is None or not result.conversation_snapshot:
        await engine.dispose()
        raise SystemExit("Result is missing or has no original conversation snapshot")
    now = datetime.now(timezone.utc)
    feedback = WaitingForMeFeedback(
        id=str(uuid4()),
        user_id="development-review",
        chat_id="development-review",
        result_id=args.result_id,
        target_version=result.target_version,
        verdict=FeedbackVerdict.FALSE_POSITIVE,
        provider_message_id=f"development:{uuid4()}",
        created_at=now,
        expires_at=now + timedelta(days=1),
    )
    try:
        if not await publisher.enqueue_user_feedback(feedback):
            raise SystemExit("Case was not eligible for evaluation publication")
        await publisher.run_once(limit=1)
        async with factory() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT status, run_id FROM evaluation_publications "
                        "WHERE case_key = :case_key"
                    ),
                    {"case_key": f"wfm:{args.result_id}"},
                )
            ).first()
        if row is None or row.status != "completed":
            raise SystemExit("Publication did not complete; inspect application logs")
        print(f"Selected development case published; run_id={row.run_id}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
