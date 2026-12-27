"""Newsletter Guard V2 — per-post analysis through the pinned GuardMyTeen runtime.

Echo owns evidence collection, orchestration, persistence and
notifications; GuardMyTeen owns the AI runtime, prompts, contracts and
semantic validation (frozen Newsletter V2 v0.3.2, architecture B:
one model, independent per-post decisions, owner-approved batch size
10, consumed through the immutable ``guardmyteen_ai`` Git commit pin
in ``pyproject.toml``). This module never reimplements the analyzer,
its prompts or its validation — it adapts Echo evidence onto the
finalized contracts and maps results back onto original messages.

Per-post lifecycle (the notification decision is separated from
evidence-processing completion):

- posts with retryable missing evidence (links on backoff, budget-
  deferred items, pending media) stay ``awaiting_evidence`` — never
  marked fully processed, never completed by a no-alert decision, and
  re-evaluated only when evidence actually arrives (the evidence-state
  hash gates re-analysis);
- completed states (``fully_assessed`` / ``partially_assessed`` /
  ``terminally_unavailable`` / ``semantically_unresolved``) mark the
  post Guard-processed and are never re-analyzed;
- terminal/unresolved posts are never treated as negatives or alerts;
- one post's result never affects another post's retry eligibility.

Window aggregation preserves the existing window-level notification
contract: only positive posts aggregate (at most one notification per
window through the existing incident tracker), the union of supporting
message IDs is preserved, and a window containing only pending or
unresolved posts generates no alert. Late evidence triggers a later
assessment through the existing incident deduplication mechanism.

Privacy: newsletter content is exempt from pseudonymization — original
post text, captions and Echo enrichment flow to the runtime as-is
(the GuardMyTeen V2 contracts carry them untransformed). The monitored
child's configured name is never serialized into the analyzer input.

Observability: one billable ``ai_usage_events`` row per actual model
call (operation ``guard_newsletter_v2``) via a passive provider
wrapper, plus per-window dimensions (post-state counts, cache stats,
latency) on the aggregated assessment diagnostics and the
``guard.analysis.completed`` pipeline event.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol
from uuid import uuid4

from guardmyteen_ai.newsletter_v2.contracts import (
    LinkInspection,
    NewsletterV2Request,
    NewsletterV2Response,
    Post,
    PostLink,
)
from guardmyteen_ai.newsletter_v2.prompts import VERSION_SINGLE
from guardmyteen_ai.providers.openai import OpenAIProvider

from echo_v2.domain.ai_usage_event import AiUsageStatus, AiUsageType
from echo_v2.domain.chat import Message
from echo_v2.domain.guard_newsletter import NewsletterAssessment
from echo_v2.domain.guard_simple import SimpleConversation, SimpleConversationMessage
from echo_v2.domain.media_enrichment import EnrichmentStatus, MessageEnrichment
from echo_v2.domain.newsletter_v2 import (
    NEWSLETTER_POST_COMPLETED_STATES,
    NewsletterExtractedContent,
    NewsletterLinkRecord,
    NewsletterLinkStatus,
    NewsletterMediaEvidence,
    NewsletterPostAssessment,
    NewsletterPostState,
)
from echo_v2.persistence.chat_repositories import MessageRepository
from echo_v2.persistence.newsletter_v2 import NewsletterPostRepository
from echo_v2.services.link_evidence import message_urls
from echo_v2.services.media_summarizer import extract_urls

__all__ = [
    "DEFAULT_NEWSLETTER_V2_BATCH_SIZE",
    "DEFAULT_NEWSLETTER_V2_MAX_ANALYZER_ATTEMPTS",
    "DEFAULT_NEWSLETTER_V2_MAX_NEW_POSTS",
    "NEWSLETTER_V2_ANALYZER_VERSION",
    "NEWSLETTER_V2_PACKAGE_REVISION",
    "NEWSLETTER_V2_PROMPT_VERSION",
    "GuardNewsletterV2Processor",
    "NewsletterV2AnalysisError",
    "NewsletterV2PreparedAnalysis",
    "RecordingNewsletterProvider",
]

_logger = logging.getLogger("echo_v2.services.guard_newsletter_v2")

#: The pinned ``guardmyteen_ai`` dependency revision (pyproject.toml
#: direct reference) that carries the finalized Newsletter V2 v0.3.2
#: runtime merged with the identity-pseudonymization line and the
#: partial-pseudonymization policy. d386fa7 merges the
#: immutable-context-anchor fix (0d345fa — previous messages are
#: read-only for plan mentions; identity-plan mentions anchored to
#: immutable context messages are refused locally instead of holding
#: the batch; Newsletter V2 modules unchanged). Asserted against
#: pyproject.toml in tests so the recorded revision can never drift
#: from the installed pin.
#: f7b1019 layers the high-precision Newsletter V2 v0.3.2 prompt on
#: d386fa7 without changing cognitive or identity runtime code.
NEWSLETTER_V2_PACKAGE_REVISION = "a80b46010d87ce5ad0b3f9abe16852022fcc00f5"

#: The Echo adapter version — bumped when the adapter mapping changes.
NEWSLETTER_V2_ANALYZER_VERSION = "2026-12-24.1"

#: Prompt-version namespace: equals the pinned runtime's own frozen
#: prompt version (``newsletter-v2-single-v0.3.2``).
NEWSLETTER_V2_PROMPT_VERSION = str(VERSION_SINGLE)

#: Owner-approved analyzer batch size (posts per model call).
DEFAULT_NEWSLETTER_V2_BATCH_SIZE = 10

#: Posts per worker analysis window (pending-message batch).
DEFAULT_NEWSLETTER_V2_MAX_NEW_POSTS = 40

#: Bounded analyzer attempts per post before ``semantically_unresolved``.
DEFAULT_NEWSLETTER_V2_MAX_ANALYZER_ATTEMPTS = 3

#: Statuses the GuardMyTeen contract derives as retryable-missing.
_CONTRACT_PENDING_STATUSES = frozenset({"awaiting_retry", "deferred_budget"})
_CONTRACT_TERMINAL_STATUSES = frozenset({"inaccessible_terminal"})

#: Link statuses in Echo terms mapped onto the GuardMyTeen contract.
_LINK_STATUS_TO_CONTRACT = {
    NewsletterLinkStatus.PENDING: "awaiting_retry",
    NewsletterLinkStatus.FETCHED: "fetched_content",
    NewsletterLinkStatus.AWAITING_RETRY: "awaiting_retry",
    NewsletterLinkStatus.DEFERRED_BUDGET: "deferred_budget",
    NewsletterLinkStatus.INACCESSIBLE: "inaccessible_terminal",
}

_HARM_CATEGORY_LABELS_HE = {
    "sexual_content": "תוכן מיני",
    "self_harm": "פגיעה עצמית",
    "dangerous_challenge": "אתגר מסוכן",
    "extreme_violence": "אלימות קיצונית",
    "drug_solicitation": "סחר בסמים",
    "gambling": "הימורים",
    "scam": "הונאה",
}


class NewsletterV2AnalysisError(RuntimeError):
    """The pinned runtime could not produce valid per-post decisions."""


class ChildTimezoneResolver(Protocol):
    async def get_timezone(self, child_user_id: str) -> str | None: ...


class _Engine(Protocol):
    async def analyze(self, request: NewsletterV2Request) -> NewsletterV2Response: ...


# --- Usage-ledger instrumentation ------------------------------------------

_child_context: ContextVar[str | None] = ContextVar(
    "echo_v2_guard_newsletter_v2_child", default=None
)


class RecordingNewsletterProvider:
    """Passive ledger instrumentation around the pinned provider.

    Wraps the GuardMyTeen ``OpenAIProvider`` so every actual model call
    the V2 engine makes is recorded as one billable ``ai_usage_events``
    row (operation ``guard_newsletter_v2``, actual model, tokens when
    reported, duration, outcome) — including calls made before a batch
    fails. The wrapper never alters payloads or errors.
    """

    def __init__(self, inner: OpenAIProvider, recorder: Any | None) -> None:
        self._inner = inner
        self._recorder = recorder

    async def complete_structured(
        self,
        *,
        prompt: str,
        data: str,
        decision_type: Any,
        schema_name: str,
    ) -> Any:
        from echo_v2.services.reporting.ai_usage_recorder import (
            UsageContext,
            UsagePayload,
            extract_cache_usage,
        )

        invocation_id = uuid4()
        started = time.perf_counter()
        try:
            completion = await self._inner.complete_structured(
                prompt=prompt,
                data=data,
                decision_type=decision_type,
                schema_name=schema_name,
            )
        except Exception as exc:
            await self._record(
                UsageContext(
                    operation="guard_newsletter_v2",
                    provider="openai",
                    model=getattr(self._inner, "model", "unknown"),
                    child_user_id=_child_context.get(),
                ),
                UsagePayload(
                    usage_type=AiUsageType.TOKENS,
                    status=AiUsageStatus.ERROR,
                    invocation_id=invocation_id,
                    error_type=type(exc).__name__,
                    duration_ms=(time.perf_counter() - started) * 1000,
                ),
            )
            raise
        cached_tokens, cache_details = extract_cache_usage(completion)
        await self._record(
            UsageContext(
                operation="guard_newsletter_v2",
                provider="openai",
                model=completion.model,
                child_user_id=_child_context.get(),
            ),
            UsagePayload(
                usage_type=AiUsageType.TOKENS,
                status=AiUsageStatus.SUCCESS,
                prompt_tokens=completion.input_tokens,
                completion_tokens=completion.output_tokens,
                cached_tokens=cached_tokens,
                usage_details=cache_details,
                total_tokens=(
                    (completion.input_tokens or 0) + (completion.output_tokens or 0)
                    or None
                ),
                invocation_id=invocation_id,
                duration_ms=(time.perf_counter() - started) * 1000,
            ),
        )
        return completion

    async def complete(self, *, prompt: str, data: str) -> Any:
        return await self._inner.complete(prompt=prompt, data=data)

    async def _record(self, context: Any, payload: Any) -> None:
        if self._recorder is None:
            return
        try:
            await self._recorder.record(context, payload)
        except Exception:
            _logger.exception("newsletter v2 usage recording failed")


# --- Post building ----------------------------------------------------------


@dataclass(frozen=True)
class _PostDraft:
    message: Message
    enrichment: MessageEnrichment | None
    effective_text: str
    link_evidence: MessageEnrichment | None = None
    links: tuple[NewsletterLinkRecord, ...] = ()


@dataclass(frozen=True)
class NewsletterV2PreparedAnalysis:
    """One V2 analysis run, ready for the atomic window commit."""

    assessment: NewsletterAssessment | None
    posts: tuple[NewsletterPostAssessment, ...]
    conversation: SimpleConversation
    completed_message_ids: tuple[str, ...]
    awaiting_message_ids: tuple[str, ...]
    next_retry_at: datetime | None
    diagnostics: dict[str, Any]


class GuardNewsletterV2Processor:
    """Per-post newsletter analysis through the pinned GuardMyTeen runtime."""

    def __init__(
        self,
        *,
        message_repo: MessageRepository,
        engine: _Engine,
        post_repo: NewsletterPostRepository,
        timezone_resolver: ChildTimezoneResolver | None = None,
        enrichment_service: Any | None = None,
        max_new_posts: int = DEFAULT_NEWSLETTER_V2_MAX_NEW_POSTS,
        max_analyzer_attempts: int = DEFAULT_NEWSLETTER_V2_MAX_ANALYZER_ATTEMPTS,
        identity_mode: str = "legacy",
    ) -> None:
        if max_new_posts < 1:
            raise ValueError("max_new_posts must be positive")
        if max_new_posts > 50:
            raise ValueError("max_new_posts must not exceed the request cap of 50")
        if max_analyzer_attempts < 1:
            raise ValueError("max_analyzer_attempts must be positive")
        self._messages = message_repo
        self._engine = engine
        self._posts = post_repo
        self._timezone_resolver = timezone_resolver
        self._enrichment = enrichment_service
        self._max_new_posts = max_new_posts
        self._max_analyzer_attempts = max_analyzer_attempts

    async def process_with_context(
        self,
        *,
        child_user_id: str,
        connection_id: str,
        chat_id: str,
        child_name: str,
        as_of: datetime | None = None,
        target_version: int | None = None,
        chat_name: str | None = None,
    ) -> NewsletterV2PreparedAnalysis | None:
        observed_at = _aware_utc(as_of or datetime.now(timezone.utc))
        timezone_name = await self._timezone(child_user_id)
        pending = await self._messages.list_pending_for_guard(
            user_id=child_user_id, chat_id=chat_id, limit=self._max_new_posts
        )
        if not pending:
            return None
        enriched = (
            await self._enrichment.enrich(pending)
            if self._enrichment is not None
            else [_Enriched(message, None, message.text or "") for message in pending]
        )
        # The Media Enricher owns link inspection (claiming, retries,
        # backoff, shared cache) — the structured per-link evidence
        # arrives as the LINK_EVIDENCE enrichment row on each message.
        drafts = [self._draft(item) for item in enriched]
        message_ids = [draft.message.id for draft in drafts]
        prior_posts = {
            post.message_id: post
            for post in await self._posts.list_for_messages(
                child_user_id=child_user_id, chat_id=chat_id, message_ids=message_ids
            )
        }
        # Posts whose analyzer attempts are exhausted become
        # semantically unresolved (completed, never negative/alert).
        unresolved_now = {
            message_id: post
            for message_id, post in prior_posts.items()
            if post.post_state is NewsletterPostState.AWAITING_EVIDENCE
            and post.attempts >= self._max_analyzer_attempts
            and post.error_code == "analyzer_error"
        }
        analyzable: list[_PostDraft] = []
        empty_drafts: list[_PostDraft] = []
        for draft in drafts:
            if not self._has_evidence_carrier(draft):
                empty_drafts.append(draft)
                continue
            if draft.message.id in unresolved_now:
                # Retry allowance exhausted: NEVER re-submitted to the
                # analyzer — the post flips to semantically unresolved
                # (completed, observable, never a negative/alert).
                continue
            prior = prior_posts.get(draft.message.id)
            if prior is None:
                analyzable.append(draft)
                continue
            if prior.post_state in NEWSLETTER_POST_COMPLETED_STATES:
                continue  # completed posts are never re-analyzed
            if prior.error_code == "analyzer_error":
                # Analyzer retries are gated by their own backoff (not by
                # evidence changes) until the attempt budget flips the
                # post to semantically unresolved.
                if prior.next_retry_at is None or prior.next_retry_at <= observed_at:
                    analyzable.append(draft)
                continue
            if self._evidence_hash(draft) == prior.input_content_hash:
                continue  # awaiting evidence, evidence unchanged — nothing new
            analyzable.append(draft)
        post_results: list[NewsletterPostAssessment] = [
            self._unresolved_assessment(
                prior, child_user_id, chat_id, connection_id, observed_at
            )
            for prior in unresolved_now.values()
        ]
        # Posts with no evidence carrier at all (empty text, no caption,
        # no media, no links) violate the runtime's input contract and
        # carry nothing to analyze: terminally unavailable, never a
        # negative and never an alert.
        post_results.extend(
            NewsletterPostAssessment(
                child_user_id=child_user_id,
                chat_id=chat_id,
                connection_id=connection_id,
                message_id=draft.message.id,
                post_state=NewsletterPostState.TERMINALLY_UNAVAILABLE,
                evidence_status="unavailable",
                analyzer_version=NEWSLETTER_V2_ANALYZER_VERSION,
                prompt_version=NEWSLETTER_V2_PROMPT_VERSION,
                published_at=draft.message.timestamp,
                completed_at=observed_at,
                error_code="no_evidence_carrier",
            )
            for draft in empty_drafts
        )
        next_retry_at = self._earliest_retry(
            [draft for draft in drafts if draft.message.id not in unresolved_now],
            observed_at,
        )
        response: NewsletterV2Response | None = None
        if analyzable:
            request, ref_map = self._build_request(analyzable, observed_at)
            token = _child_context.set(child_user_id)
            try:
                response = await self._engine.analyze(request)
            except Exception as exc:
                await self._record_analyzer_failure(
                    analyzable,
                    prior_posts,
                    child_user_id,
                    chat_id,
                    connection_id,
                    observed_at,
                )
                raise NewsletterV2AnalysisError(
                    f"newsletter v2 analysis failed: {type(exc).__name__}"
                ) from exc
            finally:
                _child_context.reset(token)
            post_results.extend(
                self._map_results(
                    response,
                    analyzable,
                    prior_posts,
                    ref_map,
                    child_user_id,
                    chat_id,
                    connection_id,
                    observed_at,
                )
            )
        completed_ids = [
            result.message_id
            for result in post_results
            if result.post_state in NEWSLETTER_POST_COMPLETED_STATES
        ]
        completed_set = set(completed_ids)
        awaiting_ids = [
            message_id for message_id in message_ids if message_id not in completed_set
        ]
        assessment = self._aggregate(
            response,
            post_results,
            drafts,
            child_user_id=child_user_id,
            child_name=child_name,
            connection_id=connection_id,
            chat_id=chat_id,
            chat_name=chat_name,
            timezone_name=timezone_name,
            observed_at=observed_at,
            diagnostics=self._diagnostics(response, post_results, drafts),
        )
        conversation = self._conversation(
            drafts,
            child_user_id,
            chat_id,
            connection_id,
            timezone_name,
            chat_name,
            observed_at,
        )
        return NewsletterV2PreparedAnalysis(
            assessment=assessment,
            posts=tuple(post_results),
            conversation=conversation,
            completed_message_ids=tuple(completed_ids),
            awaiting_message_ids=tuple(awaiting_ids),
            next_retry_at=next_retry_at,
            diagnostics=self._diagnostics(response, post_results, drafts),
        )

    # --- helpers ------------------------------------------------------------

    @staticmethod
    def _has_evidence_carrier(draft: _PostDraft) -> bool:
        """The runtime contract requires at least one of text, caption,
        media evidence or links per post."""
        if (draft.message.text or "").strip():
            return True
        media = (
            enrichment_media_evidence(
                draft.enrichment, message_type=draft.message.message_type
            )
            if draft.message.message_type in {"image", "video", "audio"}
            else None
        )
        if media is not None:
            return True
        return bool(draft.links)

    def _draft(self, item: Any) -> _PostDraft:
        message: Message = item.message
        enrichment = item.enrichment
        return _PostDraft(
            message=message,
            enrichment=enrichment,
            effective_text=item.effective_text,
            link_evidence=getattr(item, "link_evidence", None),
            links=link_records_from_enrichment(
                message,
                getattr(item, "link_evidence", None),
                document_text=_document_text(message, enrichment),
            ),
        )

    def _evidence_hash(self, draft: _PostDraft) -> str:
        """The evidence-state gate for re-analysis: the enrichment rows
        (media summary + structured link evidence) are the source of
        truth — a post is re-analyzed only when they change."""
        payload = {
            "text": draft.message.text or "",
            "type": draft.message.message_type,
            "enrichment_status": (
                draft.enrichment.status.value if draft.enrichment else None
            ),
            "enrichment_text": draft.enrichment.text if draft.enrichment else None,
            "link_status": (
                draft_links_row.status.value
                if (draft_links_row := _link_row(draft))
                else None
            ),
            "link_text": draft_links_row.text if draft_links_row else None,
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def _earliest_retry(
        self, drafts: list[_PostDraft], now: datetime
    ) -> datetime | None:
        """The earliest retryable enrichment (media or link evidence)
        across the drafts — the Media Enricher's own backoff schedule."""
        candidates: list[datetime] = []
        for draft in drafts:
            for row in (draft.enrichment, _link_row(draft)):
                if row is None:
                    continue
                if row.next_retry_at is not None:
                    candidates.append(_aware_utc(row.next_retry_at))
                elif row.is_retryable:
                    candidates.append(now + timedelta(minutes=10))
        return min(candidates) if candidates else None

    def _build_request(
        self, drafts: list[_PostDraft], now: datetime
    ) -> tuple[NewsletterV2Request, dict[str, str]]:
        posts: list[Post] = []
        ref_map: dict[str, str] = {}
        for position, draft in enumerate(drafts, start=1):
            post_id = f"M{position}"
            ref_map[post_id] = draft.message.id
            original_text = draft.message.text or ""
            caption: str | None = None
            if draft.message.message_type in {"image", "video", "audio"}:
                caption = draft.message.text or None
                original_text = ""
            elif (
                draft.message.message_type == "document"
                and draft.enrichment is not None
                and draft.enrichment.text
            ):
                suffix = draft.enrichment.text[:20000]
                original_text = (
                    f"{original_text}\n{suffix}" if original_text else suffix
                )
            media_evidence = []
            media = (
                enrichment_media_evidence(
                    draft.enrichment, message_type=draft.message.message_type
                )
                if draft.message.message_type in {"image", "video", "audio"}
                else None
            )
            if media is not None:
                media_evidence.append(
                    {
                        "ref": f"{post_id}:MEDIA1",
                        "kind": media.kind,
                        "status": media.status,
                        "text": media.text,
                    }
                )
            links = []
            for record in draft.links:
                status = _LINK_STATUS_TO_CONTRACT[record.status]
                inspection = LinkInspection(
                    inspection_status=status,
                    content_kind=record.content_kind,
                    destination_domain=record.destination_domain,
                    resolved_url=record.resolved_url,
                    extracted={
                        "title": record.extracted.title,
                        "description": record.extracted.description,
                        "text": record.extracted.text,
                    },
                    media_evidence=[
                        {"kind": m.kind, "text": m.text, "status": m.status}
                        for m in record.media_evidence
                    ],
                    retryable=record.retryable,
                )
                links.append(
                    PostLink(
                        ref=f"{post_id}:L{record.link_index}",
                        url=record.url,
                        inspection=inspection,
                    )
                )
            posts.append(
                Post(
                    post_id=post_id,
                    published_at=(draft.message.timestamp or now).isoformat(),
                    original_text=original_text[:20000],
                    caption=caption,
                    media_evidence=media_evidence,
                    links=links,
                )
            )
        request = NewsletterV2Request(request_id=f"echo-{uuid4()}", posts=posts)
        return request, ref_map

    def _map_results(
        self,
        response: NewsletterV2Response,
        drafts: list[_PostDraft],
        prior_posts: dict[str, NewsletterPostAssessment],
        ref_map: dict[str, str],
        child_user_id: str,
        chat_id: str,
        connection_id: str,
        now: datetime,
    ) -> list[NewsletterPostAssessment]:
        draft_by_id = {draft.message.id: draft for draft in drafts}
        retry_by_message = {
            message_id: self._earliest_retry([draft_by_id[message_id]], now)
            for message_id in ref_map.values()
        }
        results: list[NewsletterPostAssessment] = []
        for result in response.results:
            position = result.post_id
            message_id = ref_map.get(position)
            if message_id is None:
                raise NewsletterV2AnalysisError(f"unknown result post ref {position}")
            draft = draft_by_id[message_id]
            evidence_message_ids = self._evidence_message_ids(
                result.evidence_refs, ref_map
            )
            # A post has analyzable evidence when its own text, a media
            # analysis result or an inspected link actually supplied
            # content (documents fold their derived text into the post
            # text; they never emit image/video/audio media evidence).
            media = (
                enrichment_media_evidence(
                    draft.enrichment, message_type=draft.message.message_type
                )
                if draft.message.message_type in {"image", "video", "audio"}
                else None
            )
            has_available_evidence = bool(
                _has_non_url_text(draft.message.text)
                or (media is not None and media.status == "available" and media.text)
                or (
                    draft.message.message_type == "document"
                    and bool(draft.enrichment.text if draft.enrichment else "")
                )
                or any(
                    record.status is NewsletterLinkStatus.FETCHED
                    and (
                        record.extracted.text
                        or record.extracted.title
                        or record.extracted.description
                        or any(m.status == "available" for m in record.media_evidence)
                    )
                    for record in draft.links
                )
            )
            if result.evidence_status == "pending":
                state = NewsletterPostState.AWAITING_EVIDENCE
                parent_should_know: bool | None = result.parent_should_know
                severity = result.severity
                categories = tuple(result.harm_categories)
            elif result.evidence_status == "unavailable" and not has_available_evidence:
                state = NewsletterPostState.TERMINALLY_UNAVAILABLE
                # Never a negative and never an alert: the decision is
                # not recorded as final for a post with nothing to read.
                parent_should_know = None
                severity = None
                categories = ()
            else:
                state = (
                    NewsletterPostState.FULLY_ASSESSED
                    if result.evidence_status == "sufficient"
                    else NewsletterPostState.PARTIALLY_ASSESSED
                )
                parent_should_know = result.parent_should_know
                severity = result.severity
                categories = tuple(result.harm_categories)
            prior = prior_posts.get(message_id)
            results.append(
                NewsletterPostAssessment(
                    child_user_id=child_user_id,
                    chat_id=chat_id,
                    connection_id=connection_id,
                    message_id=message_id,
                    post_state=state,
                    parent_should_know=parent_should_know,
                    harm_categories=categories,
                    severity=severity,
                    reasoning=result.reasoning,
                    evidence_refs=tuple(result.evidence_refs),
                    evidence_message_ids=tuple(evidence_message_ids),
                    evidence_status=result.evidence_status,
                    missing_evidence_refs=tuple(result.missing_evidence_refs),
                    retry_recommended=result.retry_recommended,
                    attempts=(prior.attempts if prior else 0) + 1,
                    next_retry_at=(
                        retry_by_message.get(message_id)
                        if state is NewsletterPostState.AWAITING_EVIDENCE
                        else None
                    ),
                    input_content_hash=self._evidence_hash(draft),
                    analyzer_version=response.analyzer_version,
                    prompt_version=NEWSLETTER_V2_PROMPT_VERSION,
                    model=response.model,
                    published_at=draft.message.timestamp,
                    completed_at=(
                        now if state in NEWSLETTER_POST_COMPLETED_STATES else None
                    ),
                )
            )
        return results

    @staticmethod
    def _evidence_message_ids(refs: list[str], ref_map: dict[str, str]) -> list[str]:
        """Map runtime evidence refs back onto original messages."""
        message_ids: list[str] = []
        for ref in refs:
            post_ref = ref.split(":", 1)[0]
            message_id = ref_map.get(post_ref)
            if message_id is not None and message_id not in message_ids:
                message_ids.append(message_id)
        return message_ids

    def _unresolved_assessment(
        self,
        prior: NewsletterPostAssessment,
        child_user_id: str,
        chat_id: str,
        connection_id: str,
        now: datetime,
    ) -> NewsletterPostAssessment:
        return replace(
            prior,
            post_state=NewsletterPostState.SEMANTICALLY_UNRESOLVED,
            parent_should_know=None,
            harm_categories=(),
            severity=None,
            next_retry_at=None,
            completed_at=now,
            error_code="analyzer_exhausted",
            updated_at=now,
        )

    async def _record_analyzer_failure(
        self,
        drafts: list[_PostDraft],
        prior_posts: dict[str, NewsletterPostAssessment],
        child_user_id: str,
        chat_id: str,
        connection_id: str,
        now: datetime,
    ) -> None:
        """Bounded analyzer attempts per post; the state machine flips
        posts to ``semantically_unresolved`` on the next run once the
        attempt budget is exhausted (never a negative, never an alert)."""
        rows = []
        for draft in drafts:
            prior = prior_posts.get(draft.message.id)
            rows.append(
                NewsletterPostAssessment(
                    child_user_id=child_user_id,
                    chat_id=chat_id,
                    connection_id=connection_id,
                    message_id=draft.message.id,
                    post_state=NewsletterPostState.AWAITING_EVIDENCE,
                    parent_should_know=None,
                    harm_categories=(),
                    evidence_status="pending",
                    missing_evidence_refs=(),
                    retry_recommended=True,
                    attempts=(prior.attempts if prior else 0) + 1,
                    next_retry_at=now + timedelta(minutes=10),
                    input_content_hash=self._evidence_hash(draft),
                    analyzer_version=NEWSLETTER_V2_ANALYZER_VERSION,
                    prompt_version=NEWSLETTER_V2_PROMPT_VERSION,
                    model="",
                    published_at=draft.message.timestamp,
                    error_code="analyzer_error",
                    updated_at=now,
                )
            )
        try:
            await self._posts.upsert_posts(rows)
        except Exception:
            _logger.exception(
                "failed to persist newsletter v2 analyzer failure attempts"
            )

    def _aggregate(
        self,
        response: NewsletterV2Response | None,
        post_results: list[NewsletterPostAssessment],
        drafts: list[_PostDraft],
        *,
        child_user_id: str,
        child_name: str,
        connection_id: str,
        chat_id: str,
        chat_name: str | None,
        timezone_name: str,
        observed_at: datetime,
        diagnostics: dict[str, Any],
    ) -> NewsletterAssessment | None:
        # A window assessment exists only when at least one post carries a
        # current decision: pending/unresolved-only windows never
        # fabricate a negative window verdict.
        analyzed = [
            result for result in post_results if result.parent_should_know is not None
        ]
        if not analyzed:
            return None
        # Aggregate ONLY positive posts; pending or unresolved posts
        # never contribute to a window alert.
        positives = [
            result for result in post_results if result.parent_should_know is True
        ]
        evidence_ids: list[str] = []
        for result in positives:
            for message_id in result.evidence_message_ids or (result.message_id,):
                if message_id not in evidence_ids:
                    evidence_ids.append(message_id)
        categories = sorted({c for result in positives for c in result.harm_categories})
        timestamps = [
            draft.message.timestamp
            for draft in drafts
            if draft.message.timestamp is not None
        ]
        window_start = min(timestamps, default=observed_at)
        window_end = max(timestamps, default=observed_at)
        positive = bool(positives)
        summary = (
            self._window_summary(len(positives), categories)
            if positive
            else "אין תוכן מדאיג בחלון הנוכחי."
        )
        reason = (
            " | ".join(
                f"{result.message_id}: {result.reasoning}" for result in positives[:10]
            )
            or "No positive posts in the analyzed window."
        )
        from echo_v2.domain.guard_newsletter import NewsletterCategory

        category: NewsletterCategory | None = None
        if categories:
            primary = max(
                set(categories),
                key=lambda c: (categories.count(c), -categories.index(c)),
            )
            try:
                category = NewsletterCategory(primary)
            except ValueError:
                category = NewsletterCategory.OTHER
        return NewsletterAssessment(
            parent_should_know=positive,
            category=category,
            summary=summary,
            evidence_message_ids=tuple(evidence_ids),
            reason=reason[:4000],
            input_message_ids=tuple(draft.message.id for draft in drafts),
            input_content_hash=None,
            child_user_id=child_user_id,
            # Persisted for the parent notification template; never
            # serialized into the analyzer input (see the builder).
            child_name=child_name,
            connection_id=connection_id,
            chat_id=chat_id,
            chat_type="channel",
            chat_name=chat_name or "",
            timezone=timezone_name,
            window_start=window_start,
            window_end=window_end,
            model=response.model if response else "none",
            prompt_version=NEWSLETTER_V2_PROMPT_VERSION,
            analyzer_version=NEWSLETTER_V2_ANALYZER_VERSION,
            created_at=observed_at,
            first_detected_at=observed_at if positive else None,
            last_evidence_at=window_end if positive else None,
            diagnostics=diagnostics,
        )

    @staticmethod
    def _window_summary(positive_count: int, categories: list[str]) -> str:
        labels = [
            _HARM_CATEGORY_LABELS_HE.get(category, category) for category in categories
        ]
        category_text = ", ".join(dict.fromkeys(labels))
        if positive_count == 1:
            return (
                "הערוץ פרסם פוסט אחד שתוכנו מדאיג "
                f"({category_text}). מומלץ להעביר לבדיקה."
            )
        return (
            f"הערוץ פרסם {positive_count} פוסטים שתוכנם מדאיג "
            f"({category_text}). מומלץ להעביר לבדיקה."
        )

    def _conversation(
        self,
        drafts: list[_PostDraft],
        child_user_id: str,
        chat_id: str,
        connection_id: str,
        timezone_name: str,
        chat_name: str | None,
        observed_at: datetime,
    ) -> SimpleConversation:
        messages = []
        for draft in drafts:
            rendered = self._render_post_text(draft)
            messages.append(
                SimpleConversationMessage(
                    id=draft.message.id,
                    sender="Channel",
                    text=rendered,
                    timestamp=draft.message.timestamp,
                    enrichment_status=(
                        draft.enrichment.status.value if draft.enrichment else None
                    ),
                )
            )
        timestamps = [
            draft.message.timestamp
            for draft in drafts
            if draft.message.timestamp is not None
        ]
        return SimpleConversation(
            child_user_id=child_user_id,
            child_name="",
            chat_id=chat_id,
            chat_type="channel",
            connection_id=connection_id,
            timezone=timezone_name,
            window_start=min(timestamps, default=observed_at),
            window_end=max(timestamps, default=observed_at),
            monitored_child_role="child",
            chat_name=chat_name or "",
            messages=tuple(messages),
            pending_message_ids=tuple(draft.message.id for draft in drafts),
        )

    @staticmethod
    def _render_post_text(draft: _PostDraft) -> str:
        lines: list[str] = []
        if draft.message.text:
            lines.append(draft.message.text)
        media = (
            enrichment_media_evidence(
                draft.enrichment, message_type=draft.message.message_type
            )
            if draft.message.message_type in {"image", "video", "audio"}
            else None
        )
        if media is not None and media.text:
            lines.append(media.text)
        for record in draft.links:
            status = record.status.value
            line = f"[link {record.link_index} status={status}]"
            if record.status is NewsletterLinkStatus.FETCHED:
                parts = [
                    part
                    for part in (
                        record.extracted.title,
                        record.extracted.description,
                        record.extracted.text,
                    )
                    if part
                ]
                for evidence in record.media_evidence:
                    if evidence.text:
                        parts.append(evidence.text)
                detail = " — ".join(parts) if parts else "no textual content extracted"
                line = f"{line} {detail}"
            lines.append(line)
        return "\n".join(lines)

    def _diagnostics(
        self,
        response: NewsletterV2Response | None,
        post_results: list[NewsletterPostAssessment],
        drafts: list[_PostDraft],
    ) -> dict[str, Any]:
        state_counts: dict[str, int] = {}
        for result in post_results:
            state_counts[result.post_state.value] = (
                state_counts.get(result.post_state.value, 0) + 1
            )
        all_records = [record for draft in drafts for record in draft.links]
        return {
            "analyzer": "newsletter_v2",
            "post_state_counts": state_counts,
            "positive_post_count": sum(
                1 for r in post_results if r.parent_should_know is True
            ),
            "links_total": len(all_records),
            "links_fetched": sum(
                1 for r in all_records if r.status is NewsletterLinkStatus.FETCHED
            ),
            "links_cache_hits": sum(1 for r in all_records if r.cache_hit),
            "model_calls": response.model_calls if response else 0,
            "input_tokens": response.input_tokens if response else None,
            "output_tokens": response.output_tokens if response else None,
            "call_latencies_ms": (list(response.call_latencies_ms) if response else []),
            "runtime_latency_ms": response.latency_ms if response else None,
        }

    async def _timezone(self, child_user_id: str) -> str:
        if self._timezone_resolver is None:
            return "Asia/Jerusalem"
        configured = await self._timezone_resolver.get_timezone(child_user_id)
        if not configured:
            return "Asia/Jerusalem"
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(configured)
        except (ZoneInfoNotFoundError, ValueError):
            return "Asia/Jerusalem"
        return configured


class _Enriched:
    """Structural stand-in for MediaEnrichmentService.EnrichedMessage."""

    def __init__(
        self,
        message: Message,
        enrichment: MessageEnrichment | None,
        effective_text: str,
        link_evidence: MessageEnrichment | None = None,
    ) -> None:
        self.message = message
        self.enrichment = enrichment
        self.effective_text = effective_text
        self.link_evidence = link_evidence


def _link_row(draft: _PostDraft) -> MessageEnrichment | None:
    """The LINK_EVIDENCE enrichment row attached to a draft (if any)."""
    return draft.link_evidence


def _document_text(
    message: Message, enrichment: MessageEnrichment | None
) -> str | None:
    """The completed document-summary enrichment text (for URL
    extraction from document content)."""
    if (
        message.message_type == "document"
        and enrichment is not None
        and enrichment.status is EnrichmentStatus.COMPLETED
        and enrichment.text
    ):
        return enrichment.text
    return None


def link_records_from_enrichment(
    message: Message,
    row: MessageEnrichment | None,
    *,
    document_text: str | None = None,
) -> tuple[NewsletterLinkRecord, ...]:
    """Derive in-memory per-link records from a LINK_EVIDENCE row.

    Stable per-post link references: the 1-based order of first
    appearance in the post's immutable text (the payload preserves the
    extraction order). A completed row yields per-link statuses from
    its structured JSON; a retryable row (pending/processing/failed)
    leaves every link awaiting retry under the enricher's backoff; a
    terminal row marks every link inaccessible (never a negative, never
    an alert — the post may still decide on its own text).
    """
    # Consistent URL extraction with the producer: message text first,
    # then document-content URLs not already present (stable indices).
    urls = message_urls(message.text)[:10]
    if document_text:
        for url in message_urls(document_text):
            if url not in urls and len(urls) < 10:
                urls.append(url)
    if not urls:
        return ()
    if row is None:
        # Budget-deferred before claiming (no row yet): the links MUST
        # stay visible to the analyzer as pending evidence — never
        # dropped from the input entirely.
        pending_base: dict[str, Any] = {
            "child_user_id": message.user_id,
            "chat_id": message.chat_id,
            "message_id": message.id,
        }
        return tuple(
            NewsletterLinkRecord(
                **pending_base,
                link_index=index,
                url=url,
                status=NewsletterLinkStatus.AWAITING_RETRY,
            )
            for index, url in enumerate(urls, start=1)
        )
    base: dict[str, Any] = {
        "child_user_id": message.user_id,
        "chat_id": message.chat_id,
        "message_id": message.id,
    }
    if row.status is EnrichmentStatus.COMPLETED:
        try:
            payload = json.loads(row.text or "{}")
            by_index = {
                link.get("index"): link
                for link in payload.get("links", [])
                if isinstance(link, dict)
            }
        except ValueError:
            payload, by_index = {}, {}
        records = []
        for index, url in enumerate(urls, start=1):
            link = by_index.get(index, {}) if index in by_index else {}
            payload_status = str(link.get("status") or "inaccessible")
            if payload_status == "fetched":
                status = NewsletterLinkStatus.FETCHED
            elif payload_status == "inaccessible":
                status = NewsletterLinkStatus.INACCESSIBLE
            elif payload_status == "deferred_budget":
                status = NewsletterLinkStatus.DEFERRED_BUDGET
            else:
                # awaiting_retry / unknown-pending: retryable missing
                # evidence, never a negative.
                status = NewsletterLinkStatus.AWAITING_RETRY
            images = [
                NewsletterMediaEvidence(
                    kind=str(image.get("kind") or "image_description"),
                    status=str(image.get("status") or "unavailable"),
                    text=str(image.get("text") or ""),
                )
                for image in link.get("images", [])
                if isinstance(image, dict)
            ]
            records.append(
                NewsletterLinkRecord(
                    **base,
                    link_index=index,
                    url=str(link.get("url") or url),
                    status=status,
                    content_kind=str(link.get("content_kind") or "unknown"),
                    destination_domain=link.get("destination_domain"),
                    resolved_url=link.get("resolved_url"),
                    extracted=NewsletterExtractedContent(
                        title=str(link.get("title") or ""),
                        description=str(link.get("description") or ""),
                        text=str(link.get("text") or ""),
                    ),
                    media_evidence=tuple(images),
                    error_code=link.get("error_code"),
                    cache_hit=bool(link.get("cache_hit")),
                )
            )
        return tuple(records)
    if row.status is EnrichmentStatus.TERMINAL:
        # A TERMINAL row may still carry a preserved partial payload
        # (LinkEvidenceIncomplete with the attempt ladder exhausted):
        # successful inspections are NEVER discarded; only the failed
        # links become terminally inaccessible.
        if row.text:
            try:
                payload = json.loads(row.text)
                terminal_partial = {
                    int(link["index"]): link
                    for link in payload.get("links", [])
                    if isinstance(link, dict) and isinstance(link.get("index"), int)
                }
            except (ValueError, TypeError):
                terminal_partial = {}
            if terminal_partial:
                terminal_records: list[NewsletterLinkRecord] = []
                for index, url in enumerate(urls, start=1):
                    link = terminal_partial.get(index, {})
                    if link.get("status") == "fetched":
                        terminal_records.append(
                            NewsletterLinkRecord(
                                **base,
                                link_index=index,
                                url=str(link.get("url") or url),
                                status=NewsletterLinkStatus.FETCHED,
                                content_kind=str(link.get("content_kind") or "unknown"),
                                destination_domain=link.get("destination_domain"),
                                resolved_url=link.get("resolved_url"),
                                extracted=NewsletterExtractedContent(
                                    title=str(link.get("title") or ""),
                                    description=str(link.get("description") or ""),
                                    text=str(link.get("text") or ""),
                                ),
                                media_evidence=tuple(
                                    NewsletterMediaEvidence(
                                        kind=str(
                                            image.get("kind") or "image_description"
                                        ),
                                        status=str(
                                            image.get("status") or "unavailable"
                                        ),
                                        text=str(image.get("text") or ""),
                                    )
                                    for image in link.get("images", [])
                                    if isinstance(image, dict)
                                ),
                            )
                        )
                    else:
                        terminal_records.append(
                            NewsletterLinkRecord(
                                **base,
                                link_index=index,
                                url=url,
                                status=NewsletterLinkStatus.INACCESSIBLE,
                                error_code=link.get("error_code")
                                or "link_evidence_terminal",
                            )
                        )
                return tuple(terminal_records)
        return tuple(
            NewsletterLinkRecord(
                **base,
                link_index=index,
                url=url,
                status=NewsletterLinkStatus.INACCESSIBLE,
                error_code="link_evidence_terminal",
            )
            for index, url in enumerate(urls, start=1)
        )
    # Retryable row: a preserved partial payload (LinkEvidenceIncomplete)
    # supplies the successful inspections per link — including URLs
    # ineligible for cross-child sharing — while the gaps await the
    # enricher's backoff. Without a payload, every link awaits retry.
    partial: dict[int, dict[str, Any]] = {}
    if row.text:
        try:
            payload = json.loads(row.text)
            partial = {
                int(link["index"]): link
                for link in payload.get("links", [])
                if isinstance(link, dict) and isinstance(link.get("index"), int)
            }
        except (ValueError, TypeError):
            partial = {}
    partial_records: list[NewsletterLinkRecord] = []
    for index, url in enumerate(urls, start=1):
        link = partial.get(index, {})
        if link.get("status") == "fetched":
            partial_records.append(
                NewsletterLinkRecord(
                    **base,
                    link_index=index,
                    url=str(link.get("url") or url),
                    status=NewsletterLinkStatus.FETCHED,
                    content_kind=str(link.get("content_kind") or "unknown"),
                    destination_domain=link.get("destination_domain"),
                    resolved_url=link.get("resolved_url"),
                    extracted=NewsletterExtractedContent(
                        title=str(link.get("title") or ""),
                        description=str(link.get("description") or ""),
                        text=str(link.get("text") or ""),
                    ),
                    media_evidence=tuple(
                        NewsletterMediaEvidence(
                            kind=str(image.get("kind") or "image_description"),
                            status=str(image.get("status") or "unavailable"),
                            text=str(image.get("text") or ""),
                        )
                        for image in link.get("images", [])
                        if isinstance(image, dict)
                    ),
                )
            )
        else:
            partial_records.append(
                NewsletterLinkRecord(
                    **base,
                    link_index=index,
                    url=url,
                    status=NewsletterLinkStatus.AWAITING_RETRY,
                    next_retry_at=row.next_retry_at,
                )
            )
    return tuple(partial_records)


def enrichment_media_evidence(
    enrichment: MessageEnrichment | None,
    *,
    message_type: str | None = None,
) -> NewsletterMediaEvidence | None:
    """Map one message enrichment onto post media evidence (or ``None``).

    Completed enrichments supply available evidence text; retryable
    enrichments (pending/processing/failed) stay pending; terminal
    enrichments are unavailable. No enrichment row means the post never
    targeted this media kind (e.g. an image with a caption) — no media
    evidence entry. ``message_type`` disambiguates image vs video
    descriptions for ``media_summary`` enrichments.
    """
    if enrichment is None or enrichment.kind is None:
        return None
    if enrichment.kind.value == "transcription":
        media_kind = "audio_transcription"
    elif enrichment.kind.value == "media_summary":
        media_kind = (
            "video_description" if message_type == "video" else "image_description"
        )
    else:
        return None
    status = _enrichment_media_status(enrichment.status)
    if status is None:
        return None
    return NewsletterMediaEvidence(
        kind=media_kind,
        status=status,
        text=(enrichment.text or "") if status == "available" else "",
    )


def _enrichment_media_status(status: EnrichmentStatus) -> str | None:
    if status is EnrichmentStatus.COMPLETED:
        return "available"
    if status in (
        EnrichmentStatus.PENDING,
        EnrichmentStatus.PROCESSING,
        EnrichmentStatus.FAILED,
    ):
        return "pending"
    if status is EnrichmentStatus.TERMINAL:
        return "unavailable"
    return None


def _has_non_url_text(text: str | None) -> bool:
    """True when the text carries analyzable content beyond bare URLs.

    The pinned runtime's evidence rules forbid inferring content from a
    link URL, so a post whose only text is one or more URLs has no
    analyzable textual evidence until the links are inspected.
    """
    if not text:
        return False
    stripped = text
    for url in extract_urls(text):
        stripped = stripped.replace(url, " ")
    return bool(stripped.strip(" \t:.,-\n"))


def _aware_utc(value: datetime) -> datetime:
    return (
        value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    ).astimezone(timezone.utc)
