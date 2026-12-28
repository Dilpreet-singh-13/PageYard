"""Persisted, source-grounded chat turns. No network calls inside transactions."""

import logging
import re
from datetime import timedelta

import nh3
from django.conf import settings
from django.utils import timezone

from notes.ai.prompts import _UNTRUSTED, _build
from notes.ai.providers import AIProviderError, get_ai_model
from notes.ai.providers.base import AIConfigurationError
from notes.models import ChatMessage, NoteChunk
from notes.render import render_markdown

from .retrieval import Result, full_notes, hybrid_search, indexed_notes, scoped_notes

logger = logging.getLogger(__name__)
Status = ChatMessage.Status
Role = ChatMessage.Role
ACTIVE = (Status.QUEUED, Status.RUNNING)
CITATION = re.compile(r"\[(\d{1,5})\]")
FOLLOW_UP = re.compile(
    r"\b(it|its|that|this|those|them|these|they|he|she|there|more|also|above|earlier)\b",
    re.I,
)


def expire_stalled(session):
    now = timezone.now()
    session.messages.filter(
        status__in=ACTIVE, updated_at__lt=now - timedelta(minutes=5)
    ).update(status=Status.FAILED, updated_at=now)


def versions(session, references):
    ids = {ref["note_id"] for ref in references}
    notes = scoped_notes(session.user, session.scope_config).filter(pk__in=ids)
    return {
        str(pk): timestamp.isoformat()
        for pk, timestamp in notes.values_list("id", "updated_at")
    }


def recent_history(session):
    replies = list(
        session.messages.filter(
            role=Role.ASSISTANT,
            status=Status.COMPLETE,
        ).order_by("-created_at")[:3]
    )
    questions = dict(
        session.messages.filter(
            role=Role.USER, request_id__in=[reply.request_id for reply in replies]
        ).values_list("request_id", "content")
    )
    refs = [ref for reply in replies for ref in reply.citations]
    current = versions(session, refs)
    return [
        {"question": questions[reply.request_id], "answer": reply.content[:1500]}
        for reply in reversed(replies)
        if reply.citations
        and reply.request_id in questions
        and all(
            current.get(ref["note_id"]) == ref["version"] for ref in reply.citations
        )
    ]


def rewrite(question, history):
    if not history or (len(question.split()) > 5 and not FOLLOW_UP.search(question)):
        return question
    prompt = _build(
        "query_rewrite",
        _UNTRUSTED
        + "Rewrite the follow-up as a standalone search query in the original language. "
        "Return only the query. Do not answer it.",
        {"history": history, "question": question},
    )
    try:
        return get_ai_model(timeout=5).generate_text(prompt)[:1000] or question
    except (AIProviderError, AIConfigurationError):
        return question


def retrieve(user, scope, question, history=()):
    notes = scoped_notes(user, scope)
    if any(scope.values()):
        sources = full_notes(notes)
        if sources is not None:
            return Result(sources, bypassed=True)
    ready = indexed_notes(notes)
    partial = notes.exclude(pk__in=ready.values("pk")).exists()
    notice = (
        "Some notes are still waiting for indexing or need a retry." if partial else ""
    )
    chunks = NoteChunk.objects.filter(note_id__in=ready.values("pk"))
    if not chunks.exists():
        return Result([], notice=notice)
    query = rewrite(question, history)
    user.refresh_from_db(fields=["ai_enabled"])
    if not user.ai_enabled:
        return Result([])
    return hybrid_search(chunks, query, notice)


def render_answer(text):
    # Chat output needs formatting only. Links are constructed from trusted source IDs.
    return nh3.clean(
        render_markdown(text),
        tags={
            "p",
            "br",
            "strong",
            "em",
            "del",
            "code",
            "pre",
            "ul",
            "ol",
            "li",
            "blockquote",
            "h2",
            "h3",
            "h4",
            "table",
            "thead",
            "tbody",
            "tr",
            "td",
            "th",
        },
        attributes={},
    )


def answer_turn(message):
    session = message.session
    question = session.messages.get(
        request_id=message.request_id, role=Role.USER
    ).content
    history = recent_history(session)
    result = retrieve(session.user, session.scope_config, question, history)
    metadata = {"bypassed_rag": result.bypassed, "notice": result.notice}
    if not result.sources:
        return (
            "I couldn't find supporting text in the available notes. Try another question or selection.",
            [],
            metadata,
        )

    sources = {
        str(i): {"title": src.title, "section": src.heading, "text": src.text}
        for i, src in enumerate(result.sources, 1)
    }
    prompt = _build(
        "rag_chat",
        _UNTRUSTED
        + "Answer using only the numbered sources. History is only for interpreting the question. "
        "Cite each supported claim with [1], [2] etc. Use only supplied numbers. "
        "If evidence is insufficient, say so. Return Markdown without HTML, images or links.",
        {"sources": sources, "history": history, "question": question},
    )
    # The account may have opted out while retrieval was in progress.
    session.user.refresh_from_db(fields=["ai_enabled"])
    if not session.user.ai_enabled:
        raise ValueError("AI disabled")
    answer = get_ai_model(timeout=settings.RAG_TIMEOUT_SECONDS).generate_text(prompt)
    references = [src.reference() for src in result.sources]
    current = versions(session, references)
    if any(current.get(ref["note_id"]) != ref["version"] for ref in references):
        raise ValueError("Sources changed while generating")
    cited = set(CITATION.findall(answer))
    citations = [
        dict(ref, number=i) for i, ref in enumerate(references, 1) if str(i) in cited
    ]
    answer = CITATION.sub(lambda m: m[0] if m[1] in sources else "", answer)
    if not citations:
        answer = "I couldn't verify an answer from the selected notes. Try a more specific question."
    return answer, citations, metadata


def generate_answer(message_id):
    pending = ChatMessage.objects.filter(
        pk=message_id,
        role=Role.ASSISTANT,
        session__user__ai_enabled=True,
    )
    if not settings.RAG_ENABLED:
        pending.filter(status=Status.QUEUED).update(status=Status.FAILED)
        return
    if not pending.filter(status=Status.QUEUED).update(
        status=Status.RUNNING, updated_at=timezone.now()
    ):
        return
    running = pending.filter(status=Status.RUNNING)
    try:
        message = running.select_related("session__user").get()
        answer, citations, metadata = answer_turn(message)
        running.update(
            status=Status.COMPLETE,
            content=answer,
            rendered_html=render_answer(answer),
            citations=citations,
            metadata=metadata,
            updated_at=timezone.now(),
        )
    except Exception as exc:
        logger.warning("Chat turn %s failed (%s)", message_id, type(exc).__name__)
        running.update(status=Status.FAILED, updated_at=timezone.now())
