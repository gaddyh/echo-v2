"""Unit tests for the Newsletter V2 processor (pinned GuardMyTeen runtime).

The fake engine returns real ``guardmyteen_ai`` contract objects, so the
request construction and result mapping are validated end-to-end
against the ACTUAL finalized contracts (no parallel contract is
invented here). No network or model calls are made.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import tomllib
from guardmyteen_ai.newsletter_v2.contracts import NewsletterV2Response, PostResult

from echo_v2.domain.chat import Message
from echo_v2.domain.media_enrichment import (
    EnrichmentKind,
    EnrichmentStatus,
    MessageEnrichment,
)
from echo_v2.domain.newsletter_v2 import (
    NewsletterExtractedContent,
    NewsletterLinkRecord,
    NewsletterLinkStatus,
    NewsletterPostState,
)
from echo_v2.persistence.chat_repositories import InMemoryMessageRepository
from echo_v2.persistence.newsletter_v2 import (
    InMemoryNewsletterLinkRepository,
    InMemoryNewsletterPostRepository,
)
from echo_v2.ports.whatsapp import MessageDirection
from echo_v2.services.guard_newsletter_v2 import (
    DEFAULT_NEWSLETTER_V2_BATCH_SIZE,
    NEWSLETTER_V2_ANALYZER_VERSION,
    NEWSLETTER_V2_PACKAGE_REVISION,
    NEWSLETTER_V2_PROMPT_VERSION,
    GuardNewsletterV2Processor,
    NewsletterV2AnalysisError,
)

pytestmark = pytest.mark.asyncio

CHANNEL = "123456789@newsletter"
BASE = datetime(2026, 12, 24, 10, 0, 0, tzinfo=timezone.utc)


def channel_message(
    message_id: str,
    at: datetime,
    *,
    text: str | None = None,
    message_type: str = "text",
) -> Message:
    return Message(
        id=message_id,
        user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        provider_message_id=f"provider-{message_id}",
        direction=MessageDirection.INBOUND,
        sender_id=CHANNEL,
        timestamp=at,
        text=message_id if text is None else text,
        message_type=message_type,
    )


@dataclass
class FakeEnrichmentService:
    enrichments: dict[str, MessageEnrichment] = field(default_factory=dict)

    async def enrich(self, messages: list[Message]) -> list[Any]:
        return [
            _EnrichedView(
                message=message,
                enrichment=self.enrichments.get(message.id),
                effective_text=(
                    self.enrichments[message.id].text
                    if self.enrichments.get(message.id) is not None
                    and self.enrichments[message.id].status
                    is EnrichmentStatus.COMPLETED
                    else message.text or ""
                ),
            )
            for message in messages
        ]


@dataclass
class _EnrichedView:
    message: Message
    enrichment: MessageEnrichment | None
    effective_text: str


@dataclass
class FakeEngine:
    responses: list[NewsletterV2Response] = field(default_factory=list)
    requests: list[Any] = field(default_factory=list)
    fail: Exception | None = None

    async def analyze(self, request: Any) -> NewsletterV2Response:
        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        if not self.responses:
            raise AssertionError("no canned response")
        return self.responses.pop(0)


@dataclass
class StubInspector:
    """The processor only calls ``inspect(records, child_user_id=, now=)``."""

    records_by_message: dict[str, list[NewsletterLinkRecord]] = field(
        default_factory=dict
    )

    async def inspect(
        self,
        records: list[NewsletterLinkRecord],
        *,
        child_user_id: str | None = None,
        now: datetime | None = None,
    ) -> list[NewsletterLinkRecord]:
        for record in records:
            self.records_by_message.setdefault(record.message_id, []).append(record)
        return records


def _response(
    results: list[PostResult],
    *,
    model: str = "gpt-6-luna",
) -> NewsletterV2Response:
    return NewsletterV2Response(
        request_id="req",
        analyzer_version=NEWSLETTER_V2_PROMPT_VERSION,
        model=model,
        results=results,
        latency_ms=120,
        input_tokens=700,
        output_tokens=150,
        model_calls=1,
        call_latencies_ms=[120],
    )


def _result(
    post_id: str,
    *,
    parent_should_know: bool = False,
    evidence_status: str = "sufficient",
    missing: list[str] | None = None,
    harm_categories: list[str] | None = None,
    severity: str = "none",
    evidence_refs: list[str] | None = None,
) -> PostResult:
    missing = missing or []
    return PostResult(
        post_id=post_id,
        parent_should_know=parent_should_know,
        harm_categories=harm_categories or [],
        severity=severity if parent_should_know else "none",
        reasoning="a rubric reason" if parent_should_know else "benign",
        evidence_refs=evidence_refs or ([] if not parent_should_know else [post_id]),
        evidence_status=evidence_status,
        missing_evidence_refs=missing,
        retry_recommended=evidence_status == "pending",
    )


def processor(
    messages: InMemoryMessageRepository,
    engine: FakeEngine,
    *,
    inspector: StubInspector | None = None,
    links: InMemoryNewsletterLinkRepository | None = None,
    posts: InMemoryNewsletterPostRepository | None = None,
    enrichment: FakeEnrichmentService | None = None,
) -> GuardNewsletterV2Processor:
    return GuardNewsletterV2Processor(
        message_repo=messages,
        engine=engine,
        link_inspector=inspector or StubInspector(),
        link_repo=links or InMemoryNewsletterLinkRepository(),
        post_repo=posts or InMemoryNewsletterPostRepository(),
        enrichment_service=enrichment or FakeEnrichmentService(),
    )


# --- pin and versions --------------------------------------------------------


def test_pyproject_pins_the_newsletter_v2_runtime() -> None:
    """The recorded revision matches the pyproject.toml direct reference
    (prod + dev) — the pin can never drift from the installed runtime."""
    project = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text())
    pins = [
        dep
        for dep in project["project"]["optional-dependencies"]["prod"]
        + project["project"]["optional-dependencies"]["dev"]
        if dep.startswith("guardmyteen-ai")
    ]
    assert len(pins) == 2
    expected = (
        "guardmyteen-ai @ git+https://github.com/gaddyh/guardmyteen_ai.git@"
        + NEWSLETTER_V2_PACKAGE_REVISION
    )
    for pin in pins:
        assert pin.startswith(expected)
        assert "python_version >= '3.12'" in pin
    assert NEWSLETTER_V2_PROMPT_VERSION == "newsletter-v2-single-v0.3.1"
    assert DEFAULT_NEWSLETTER_V2_BATCH_SIZE == 10  # owner-approved


def test_adapter_versions() -> None:
    assert NEWSLETTER_V2_ANALYZER_VERSION == "2026-12-24.1"
    assert NEWSLETTER_V2_PROMPT_VERSION.startswith("newsletter-v2-single-")


# --- request construction (real contracts) ------------------------------------


async def test_builds_contract_conformant_request_with_links_and_media() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(
        channel_message(
            "m1",
            BASE,
            text="Check https://example.com/a and https://example.com/b now",
        )
    )
    await messages.save(
        channel_message(
            "m2",
            BASE + timedelta(minutes=1),
            text="caption text",
            message_type="image",
        )
    )
    engine = FakeEngine(
        responses=[
            _response(
                [
                    _result("M1"),
                    _result("M2"),
                ]
            )
        ]
    )
    links = InMemoryNewsletterLinkRepository()
    # Pre-existing inspection state: link 1 fetched, link 2 deferred.
    await links.upsert_links(
        [
            NewsletterLinkRecord(
                child_user_id="child",
                chat_id=CHANNEL,
                message_id="m1",
                link_index=1,
                url="https://example.com/a",
                status=NewsletterLinkStatus.FETCHED,
                content_kind="webpage",
                destination_domain="example.com",
                resolved_url="https://example.com/a",
                extracted=NewsletterExtractedContent(
                    title="Prizes", text="send payment details"
                ),
            ),
            NewsletterLinkRecord(
                child_user_id="child",
                chat_id=CHANNEL,
                message_id="m1",
                link_index=2,
                url="https://example.com/b",
                status=NewsletterLinkStatus.DEFERRED_BUDGET,
            ),
        ]
    )
    enrichment = FakeEnrichmentService(
        {
            "m2": MessageEnrichment(
                message_id="m2",
                enrichment_version="v",
                status=EnrichmentStatus.COMPLETED,
                kind=EnrichmentKind.MEDIA_SUMMARY,
                text="a photo of a party flyer",
            )
        }
    )
    proc = processor(messages, engine, links=links, enrichment=enrichment)
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="Shay",
        as_of=BASE + timedelta(minutes=5),
    )
    assert prepared is not None
    request = engine.requests[0]
    # Real contract objects: construction itself validates the schema.
    assert [post.post_id for post in request.posts] == ["M1", "M2"]
    first, second = request.posts
    assert "https://example.com/a" in first.original_text
    assert [link.ref for link in first.links] == ["M1:L1", "M1:L2"]
    assert first.links[0].inspection.inspection_status == "fetched_content"
    assert first.links[0].inspection.extracted.title == "Prizes"
    assert first.links[1].inspection.inspection_status == "deferred_budget"
    assert first.links[1].inspection.retryable is True
    # Media post: caption carried, enrichment as media evidence.
    assert second.caption == "caption text"
    assert second.original_text == ""
    assert second.media_evidence[0].ref == "M2:MEDIA1"
    assert second.media_evidence[0].kind == "image_description"
    assert second.media_evidence[0].status == "available"
    assert second.media_evidence[0].text == "a photo of a party flyer"
    # Privacy: the monitored child's name never reaches the analyzer input.
    import json

    assert "Shay" not in json.dumps(request.model_dump(), ensure_ascii=False)


async def test_document_text_folds_into_post_text() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(
        channel_message("m1", BASE, text="see attached", message_type="document")
    )
    enrichment = FakeEnrichmentService(
        {
            "m1": MessageEnrichment(
                message_id="m1",
                enrichment_version="v",
                status=EnrichmentStatus.COMPLETED,
                kind=EnrichmentKind.MEDIA_SUMMARY,
                text="flyer content with https://example.com/flyer link",
            )
        }
    )
    engine = FakeEngine(responses=[_response([_result("M1")])])
    proc = processor(messages, engine, enrichment=enrichment)
    await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="",
        as_of=BASE,
    )
    post = engine.requests[0].posts[0]
    assert "see attached" in post.original_text
    assert "flyer content" in post.original_text
    # Document-derived URLs are extracted as links.
    assert [link.url for link in post.links] == ["https://example.com/flyer"]


# --- result mapping: the five operational states ------------------------------


async def test_state_mapping_all_five_operational_states() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(
        channel_message("m1", BASE, text="positive post https://example.com/a")
    )
    await messages.save(channel_message("m2", BASE + timedelta(minutes=1), text="news"))
    await messages.save(
        channel_message(
            "m3", BASE + timedelta(minutes=2), text="see https://example.com/x"
        )
    )
    await messages.save(
        channel_message(
            "m4",
            BASE + timedelta(minutes=3),
            text="video teaser https://example.com/y",
        )
    )
    await messages.save(channel_message("m5", BASE + timedelta(minutes=4), text=""))
    links = InMemoryNewsletterLinkRepository()
    await links.upsert_links(
        [
            NewsletterLinkRecord(
                child_user_id="child",
                chat_id=CHANNEL,
                message_id="m1",
                link_index=1,
                url="https://example.com/a",
                status=NewsletterLinkStatus.FETCHED,
                extracted=NewsletterExtractedContent(text="payment scam"),
            ),
            NewsletterLinkRecord(
                child_user_id="child",
                chat_id=CHANNEL,
                message_id="m3",
                link_index=1,
                url="https://example.com/x",
                status=NewsletterLinkStatus.AWAITING_RETRY,
                next_retry_at=BASE + timedelta(minutes=10),
            ),
            NewsletterLinkRecord(
                child_user_id="child",
                chat_id=CHANNEL,
                message_id="m4",
                link_index=1,
                url="https://example.com/y",
                status=NewsletterLinkStatus.INACCESSIBLE,
            ),
        ]
    )
    engine = FakeEngine(
        responses=[
            _response(
                [
                    _result(
                        "M1",
                        parent_should_know=True,
                        harm_categories=["scam"],
                        severity="moderate",
                        evidence_refs=["M1", "M1:L1"],
                    ),
                    _result("M2"),
                    _result("M3", evidence_status="pending", missing=["M3:L1"]),
                    _result("M4", evidence_status="unavailable", missing=["M4:L1"]),
                ]
            )
        ]
    )
    proc = processor(messages, engine, links=links)
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="",
        as_of=BASE + timedelta(minutes=5),
    )
    assert prepared is not None
    states = {post.message_id: post.post_state for post in prepared.posts}
    assert states["m1"] is NewsletterPostState.FULLY_ASSESSED
    assert states["m2"] is NewsletterPostState.FULLY_ASSESSED
    assert states["m3"] is NewsletterPostState.AWAITING_EVIDENCE
    assert states["m4"] is NewsletterPostState.PARTIALLY_ASSESSED
    assert states["m5"] is NewsletterPostState.TERMINALLY_UNAVAILABLE
    terminal = next(p for p in prepared.posts if p.message_id == "m5")
    # Never a negative and never an alert for terminal posts.
    assert terminal.parent_should_know is None
    # Awaiting keeps the decision path open with a scheduled retry.
    awaiting = next(p for p in prepared.posts if p.message_id == "m3")
    assert awaiting.retry_recommended is True
    assert awaiting.next_retry_at == BASE + timedelta(minutes=10)
    assert "m3" in prepared.awaiting_message_ids
    assert prepared.next_retry_at == BASE + timedelta(minutes=10)


async def test_window_aggregates_only_positive_posts() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(
        channel_message("m1", BASE, text="positive post with https://example.com/a")
    )
    await messages.save(channel_message("m2", BASE + timedelta(minutes=1), text="news"))
    await messages.save(
        channel_message(
            "m3", BASE + timedelta(minutes=2), text="pending https://example.com/x"
        )
    )
    links = InMemoryNewsletterLinkRepository()
    await links.upsert_links(
        [
            NewsletterLinkRecord(
                child_user_id="child",
                chat_id=CHANNEL,
                message_id="m1",
                link_index=1,
                url="https://example.com/a",
                status=NewsletterLinkStatus.FETCHED,
                extracted=NewsletterExtractedContent(text="scam content"),
            ),
            NewsletterLinkRecord(
                child_user_id="child",
                chat_id=CHANNEL,
                message_id="m3",
                link_index=1,
                url="https://example.com/x",
                status=NewsletterLinkStatus.DEFERRED_BUDGET,
                next_retry_at=BASE + timedelta(minutes=10),
            ),
        ]
    )
    engine = FakeEngine(
        responses=[
            _response(
                [
                    _result(
                        "M1",
                        parent_should_know=True,
                        harm_categories=["scam"],
                        severity="high",
                        evidence_refs=["M1", "M1:L1"],
                    ),
                    _result("M2"),
                    _result("M3", evidence_status="pending", missing=["M3:L1"]),
                ]
            )
        ]
    )
    proc = processor(messages, engine, links=links)
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="Shay",
        as_of=BASE + timedelta(minutes=5),
    )
    assert prepared is not None
    assessment = prepared.assessment
    assert assessment is not None
    assert assessment.parent_should_know is True
    # The union of supporting message IDs: only the positive post.
    assert assessment.evidence_message_ids == ("m1",)
    assert assessment.category is not None and assessment.category.value == "scam"
    # Interaction-neutral Hebrew summary with the harmful-post count.
    assert "2" not in assessment.summary.split("פוסטים")[0]  # one positive post
    assert "פוסט אחד" in assessment.summary
    assert "הערוץ פרסם" in assessment.summary
    # The child name is persisted for the notification template but is
    # never part of the analyzer input (privacy contract).
    assert assessment.child_name == "Shay"
    assert prepared.conversation.child_name == ""
    # One awaiting post: the window is NOT fully processed.
    assert "m3" in prepared.awaiting_message_ids
    assert "m1" in prepared.completed_message_ids


async def test_pending_only_window_never_alerts_and_defers() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE, text="see https://example.com/x"))
    links = InMemoryNewsletterLinkRepository()
    await links.upsert_links(
        [
            NewsletterLinkRecord(
                child_user_id="child",
                chat_id=CHANNEL,
                message_id="m1",
                link_index=1,
                url="https://example.com/x",
                status=NewsletterLinkStatus.DEFERRED_BUDGET,
                next_retry_at=BASE + timedelta(minutes=30),
            )
        ]
    )
    posts = InMemoryNewsletterPostRepository()
    engine = FakeEngine(
        responses=[
            _response([_result("M1", evidence_status="pending", missing=["M1:L1"])])
        ]
    )
    proc = processor(messages, engine, links=links, posts=posts)
    first = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="",
        as_of=BASE,
    )
    assert first is not None
    # First run: decision recorded but the post stays awaiting.
    assert first.assessment is not None
    assert first.assessment.parent_should_know is False  # no alert
    assert first.awaiting_message_ids == ("m1",)
    assert first.next_retry_at == BASE + timedelta(minutes=30)

    # Commit the first window (as the worker does): the awaiting post
    # stays unprocessed with its scheduled retry.
    from echo_v2.persistence.guard_repositories import InMemoryGuardChatStateRepository
    from echo_v2.persistence.guard_simple_repositories import (
        InMemoryGuardSimpleAssessmentCommitRepository,
        InMemoryGuardSimpleAssessmentRepository,
    )

    state_repo = InMemoryGuardChatStateRepository()
    await state_repo.upsert_on_message(
        child_user_id="child",
        chat_id=CHANNEL,
        observed_at=BASE,
        next_analysis_at=BASE,
        pending_since=BASE,
    )
    commit = InMemoryGuardSimpleAssessmentCommitRepository(
        state_repo, InMemoryGuardSimpleAssessmentRepository()
    )
    outcome = await commit.commit_newsletter_v2_outcome(
        child_user_id="child",
        chat_id=CHANNEL,
        assessment=first.assessment,
        post_assessments=list(first.posts),
        processed_message_ids=list(first.completed_message_ids),
        awaiting_retry_at=first.next_retry_at,
        analyzed_at=BASE,
    )
    assert outcome.status == "committed"  # a decision window, no alert
    assert outcome.checkpoint_status == "skipped"  # nothing marked processed
    # The Postgres commit and the processor share one posts table; mirror
    # the committed rows into the processor's in-memory repo.
    await posts.upsert_posts(list(first.posts))

    # Second run before the retry: evidence unchanged — no re-analysis,
    # no alert, a deferred retry window.
    second = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="",
        as_of=BASE + timedelta(minutes=5),
    )
    assert len(engine.requests) == 1, "unchanged evidence is not re-analyzed"
    assert second is not None
    assert second.assessment is None
    assert second.awaiting_message_ids == ("m1",)
    assert second.next_retry_at == BASE + timedelta(minutes=30)


async def test_new_evidence_re_enables_analysis() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE, text="see https://example.com/x"))
    links = InMemoryNewsletterLinkRepository()
    fetched = NewsletterLinkRecord(
        child_user_id="child",
        chat_id=CHANNEL,
        message_id="m1",
        link_index=1,
        url="https://example.com/x",
        status=NewsletterLinkStatus.FETCHED,
        extracted=NewsletterExtractedContent(text="drug sale solicitation"),
    )
    await links.upsert_links([fetched])
    posts = InMemoryNewsletterPostRepository()
    from echo_v2.domain.newsletter_v2 import NewsletterPostAssessment

    await posts.upsert_posts(
        [
            NewsletterPostAssessment(
                child_user_id="child",
                chat_id=CHANNEL,
                connection_id="connection",
                message_id="m1",
                post_state=NewsletterPostState.AWAITING_EVIDENCE,
                evidence_status="pending",
                attempts=1,
                input_content_hash="stale-hash",
            )
        ]
    )
    engine = FakeEngine(
        responses=[
            _response(
                [
                    _result(
                        "M1",
                        parent_should_know=True,
                        harm_categories=["drug_solicitation"],
                        severity="high",
                        evidence_refs=["M1", "M1:L1"],
                    )
                ]
            )
        ]
    )
    proc = processor(messages, engine, links=links, posts=posts)
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="",
        as_of=BASE + timedelta(minutes=5),
    )
    assert engine.requests, "newly fetched evidence must re-enable analysis"
    assert prepared is not None
    assert prepared.assessment is not None
    assert prepared.assessment.parent_should_know is True
    assert prepared.assessment.evidence_message_ids == ("m1",)


async def test_analyzer_failure_bounded_then_semantically_unresolved() -> None:
    from guardmyteen_ai.providers.openai import ProviderError

    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE, text="post"))
    posts = InMemoryNewsletterPostRepository()
    engine = FakeEngine(fail=ProviderError("Contract violation: bad output"))
    proc = processor(messages, engine, posts=posts)
    with pytest.raises(NewsletterV2AnalysisError):
        await proc.process_with_context(
            child_user_id="child",
            connection_id="connection",
            chat_id=CHANNEL,
            child_name="",
            as_of=BASE,
        )
    [row] = await posts.list_for_messages(
        child_user_id="child", chat_id=CHANNEL, message_ids=["m1"]
    )
    assert row.post_state is NewsletterPostState.AWAITING_EVIDENCE
    assert row.attempts == 1
    assert row.error_code == "analyzer_error"

    for minute in (10, 30):  # attempts 2 and 3 (each retry backs off)
        with pytest.raises(NewsletterV2AnalysisError):
            await proc.process_with_context(
                child_user_id="child",
                connection_id="connection",
                chat_id=CHANNEL,
                child_name="",
                as_of=BASE + timedelta(minutes=minute),
            )
    # The next run flips the exhausted post to semantically unresolved
    # (completed, no alert, no negative) WITHOUT calling the engine.
    engine.requests.clear()
    engine.fail = None
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="",
        as_of=BASE + timedelta(minutes=20),
    )
    assert engine.requests == []
    assert prepared is not None
    [row] = prepared.posts
    assert row.post_state is NewsletterPostState.SEMANTICALLY_UNRESOLVED
    assert row.parent_should_know is None
    assert prepared.completed_message_ids == ("m1",)
    assert prepared.assessment is None  # unresolved posts never alert


async def test_one_posts_result_never_affects_another_retry() -> None:
    """A positive decision for one post must not affect another post's
    retry eligibility: the states are computed independently."""
    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE, text="scam post"))
    await messages.save(
        channel_message("m2", BASE + timedelta(minutes=1), text="https://example.com/x")
    )
    links = InMemoryNewsletterLinkRepository()
    await links.upsert_links(
        [
            NewsletterLinkRecord(
                child_user_id="child",
                chat_id=CHANNEL,
                message_id="m2",
                link_index=1,
                url="https://example.com/x",
                status=NewsletterLinkStatus.DEFERRED_BUDGET,
                next_retry_at=BASE + timedelta(minutes=15),
            )
        ]
    )
    engine = FakeEngine(
        responses=[
            _response(
                [
                    _result(
                        "M1",
                        parent_should_know=True,
                        harm_categories=["scam"],
                        severity="moderate",
                    ),
                    _result("M2", evidence_status="pending", missing=["M2:L1"]),
                ]
            )
        ]
    )
    proc = processor(messages, engine, links=links)
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="",
        as_of=BASE,
    )
    assert prepared is not None
    by_id = {post.message_id: post for post in prepared.posts}
    assert by_id["m1"].post_state is NewsletterPostState.FULLY_ASSESSED
    assert by_id["m2"].post_state is NewsletterPostState.AWAITING_EVIDENCE
    assert by_id["m2"].next_retry_at == BASE + timedelta(minutes=15)


async def test_link_persistence_survives_restart() -> None:
    """Link records persist through the shared repo: a second processor
    instance (simulated restart) sees the same stable link references."""
    messages = InMemoryMessageRepository()
    await messages.save(
        channel_message("m1", BASE, text="https://example.com/a https://example.com/b")
    )
    links = InMemoryNewsletterLinkRepository()
    engine = FakeEngine(responses=[_response([_result("M1")])])
    first = processor(messages, engine, links=links)
    prepared_one = await first.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="",
        as_of=BASE,
    )
    assert prepared_one is not None
    stored = await links.list_for_messages(
        child_user_id="child", chat_id=CHANNEL, message_ids=["m1"]
    )
    assert [record.link_index for record in stored] == [1, 2]
    assert [record.url for record in stored] == [
        "https://example.com/a",
        "https://example.com/b",
    ]
    # Restart: a fresh processor over the same repos keeps stable refs.
    engine_two = FakeEngine(responses=[_response([_result("M1")])])
    posts = InMemoryNewsletterPostRepository()
    second = processor(messages, engine_two, links=links, posts=posts)
    prepared_two = await second.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="",
        as_of=BASE + timedelta(minutes=1),
    )
    assert prepared_two is not None
    stored_again = await links.list_for_messages(
        child_user_id="child", chat_id=CHANNEL, message_ids=["m1"]
    )
    assert [record.link_index for record in stored_again] == [1, 2]


async def test_max_posts_bounds_the_window() -> None:
    messages = InMemoryMessageRepository()
    for index in range(7):
        await messages.save(
            channel_message(f"m{index}", BASE + timedelta(minutes=index))
        )
    engine = FakeEngine(responses=[_response([_result(f"M{i}") for i in range(1, 6)])])
    proc = GuardNewsletterV2Processor(
        message_repo=messages,
        engine=engine,
        link_inspector=StubInspector(),
        link_repo=InMemoryNewsletterLinkRepository(),
        post_repo=InMemoryNewsletterPostRepository(),
        enrichment_service=FakeEnrichmentService(),
        max_new_posts=5,
    )
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="",
        as_of=BASE + timedelta(minutes=10),
    )
    assert prepared is not None
    assert len(engine.requests[0].posts) == 5


async def test_diagnostics_carry_observability_dimensions() -> None:
    messages = InMemoryMessageRepository()
    await messages.save(channel_message("m1", BASE, text="hi https://example.com/a"))
    links = InMemoryNewsletterLinkRepository()
    await links.upsert_links(
        [
            NewsletterLinkRecord(
                child_user_id="child",
                chat_id=CHANNEL,
                message_id="m1",
                link_index=1,
                url="https://example.com/a",
                status=NewsletterLinkStatus.FETCHED,
                cache_hit=True,
                extracted=NewsletterExtractedContent(text="x"),
            )
        ]
    )
    engine = FakeEngine(responses=[_response([_result("M1")])])
    proc = processor(messages, engine, links=links)
    prepared = await proc.process_with_context(
        child_user_id="child",
        connection_id="connection",
        chat_id=CHANNEL,
        child_name="",
        as_of=BASE,
    )
    assert prepared is not None
    diagnostics = prepared.diagnostics
    assert diagnostics["analyzer"] == "newsletter_v2"
    assert diagnostics["links_total"] == 1
    assert diagnostics["links_fetched"] == 1
    assert diagnostics["links_cache_hits"] == 1
    assert diagnostics["model_calls"] == 1
    assert diagnostics["input_tokens"] == 700
    assert diagnostics["call_latencies_ms"] == [120]
    assert diagnostics["post_state_counts"] == {"fully_assessed": 1}
    # The same dimensions ride on the persisted window assessment.
    assert prepared.assessment is not None
    assert prepared.assessment.diagnostics["links_cache_hits"] == 1


async def test_recording_provider_wraps_calls_with_ledger_rows() -> None:
    from echo_v2.services.guard_newsletter_v2 import RecordingNewsletterProvider

    class _Recorder:
        def __init__(self) -> None:
            self.rows: list[Any] = []

        async def record(self, context, payload) -> None:
            self.rows.append((context, payload))

    class _Inner:
        model = "gpt-6-luna"

        async def complete_structured(self, **kwargs):
            class _Completion:
                model = "gpt-6-luna"
                input_tokens = 10
                output_tokens = 5

            return _Completion()

    recorder = _Recorder()
    provider = RecordingNewsletterProvider(_Inner(), recorder)  # type: ignore[arg-type]
    await provider.complete_structured(
        prompt="p", data="d", decision_type=dict, schema_name="x"
    )
    assert len(recorder.rows) == 1
    context, payload = recorder.rows[0]
    assert context.operation == "guard_newsletter_v2"
    assert payload.prompt_tokens == 10
    assert payload.completion_tokens == 5
