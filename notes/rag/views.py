import json
import logging
from uuid import NAMESPACE_URL, UUID, uuid5

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django_ratelimit.core import is_ratelimited

from notes.ai.constants import AI_REQUEST_RATE, MAX_QUESTION_CHARS
from notes.models import ChatMessage, ChatSession, Note, Tag
from notes.tasks import generate_chat_answer

from .chat import ACTIVE, Role, Status, expire_stalled
from .retrieval import indexed_notes, scoped_notes, validate_scope

logger = logging.getLogger(__name__)


def sessions(request):
    if not settings.RAG_ENABLED or not request.user.ai_enabled:
        raise Http404
    return ChatSession.objects.filter(user=request.user)


@login_required
@require_GET
@never_cache
def page(request, session_id=None):
    threads = sessions(request)
    if session_id:
        get_object_or_404(threads, pk=session_id)
    return render(request, "notes/chat.html", {"thread_id": str(session_id or "")})


@login_required
@require_GET
@never_cache
def options(request):
    sessions(request)
    q = request.GET.get("q", "").strip()[:128]
    notes = Note.objects.by_user(request.user).active()
    tags = Tag.objects.filter(created_by=request.user)
    return JsonResponse(
        {
            "notes": list(notes.filter(title__icontains=q).values("id", "title")[:20]),
            "tags": list(tags.filter(name__icontains=q).values("id", "name")[:20]),
            "incomplete": notes.exclude(
                pk__in=indexed_notes(notes).values("pk")
            ).exists(),
        }
    )


def source_links(session, messages):
    refs = [ref for msg in messages for ref in msg.citations]
    notes = scoped_notes(session.user, session.scope_config).filter(
        pk__in={ref["note_id"] for ref in refs}
    )
    by_id = {
        str(pk): (title, updated.isoformat(), html)
        for pk, title, updated, html in notes.values_list(
            "pk", "title", "updated_at", "rendered_content"
        )
    }
    for ref in refs:
        pk = ref["note_id"]
        if pk not in by_id:
            ref["title"] = "Source unavailable"
            continue
        title, version, html = by_id[pk]
        ref["title"] = title
        ref["url"] = reverse("notes:note_detail_page", args=[pk])
        slug = ref.get("slug")
        if version != ref["version"]:
            ref["title"] += " (changed)"
        elif slug and f'id="{slug}"' in html:
            ref["url"] += "#" + slug
            ref["title"] += " · " + ref["heading"]


@login_required
@require_GET
@never_cache
def history(request):
    threads = sessions(request)
    try:
        offset = int(request.GET.get("offset", 0))
        if not 0 <= offset <= 1_000_000:
            raise ValueError
    except ValueError:
        raise Http404
    page = list(
        threads.order_by("-updated_at", "-pk").values("id", "title")[
            offset : offset + 51
        ]
    )
    result = {"threads": page[:50], "more_threads": len(page) > 50}
    if request.GET.get("id"):
        try:
            pk = UUID(request.GET["id"])
        except ValueError:
            raise Http404
        session = get_object_or_404(threads, pk=pk)
        expire_stalled(session)
        query = session.messages.order_by("-created_at", "-id")
        if request.GET.get("before"):
            try:
                anchor = get_object_or_404(query, pk=UUID(request.GET["before"]))
            except ValueError:
                raise Http404
            query = query.filter(
                Q(created_at__lt=anchor.created_at)
                | Q(created_at=anchor.created_at, pk__lt=anchor.pk)
            )
        messages = list(query[:51])
        result["more_messages"] = len(messages) > 50
        messages = messages[:50]
        source_links(session, messages)
        result["scope"] = session.scope_config
        result["messages"] = [
            {
                "role": msg.role,
                "status": msg.status,
                "id": msg.id,
                "content": msg.content if msg.role == Role.USER else msg.rendered_html,
                "citations": msg.citations,
                "notice": msg.metadata.get("notice", ""),
            }
            for msg in reversed(messages)
        ]
    return JsonResponse(result)


@login_required
@require_GET
@never_cache
def status(request, message_id):
    msg = get_object_or_404(
        ChatMessage.objects.select_related("session"),
        session__in=sessions(request),
        pk=message_id,
        role=Role.ASSISTANT,
    )
    if msg.status in ACTIVE:
        expire_stalled(msg.session)
        msg.refresh_from_db(fields=["status"])
    return JsonResponse({"status": msg.status})


def enqueue(pk):
    try:
        generate_chat_answer.apply_async(args=[str(pk)], retry=False)
    except Exception:
        logger.error("Unable to publish chat turn %s", pk)
        ChatMessage.objects.filter(pk=pk, status=Status.QUEUED).update(
            status=Status.FAILED
        )


def _parse_question(request):
    if request.content_type != "application/json" or len(request.body) > 32_000:
        raise ValueError
    data = json.loads(request.body)
    if not isinstance(data, dict) or not isinstance(data.get("question"), str):
        raise ValueError
    question = data["question"].strip()
    if not question or len(question) > MAX_QUESTION_CHARS or "\x00" in question:
        raise ValueError
    # Reject unpaired Unicode surrogates before sending text to PostgreSQL.
    question.encode("utf-8")

    request_id = data.get("request_id")
    session_id = data.get("session_id", "")
    if not isinstance(request_id, str) or (
        session_id is not None and not isinstance(session_id, str)
    ):
        raise ValueError
    request_id = UUID(request_id)
    session_id = UUID(session_id) if session_id else None
    # Follow-ups without a scope inherit the thread's original selection.
    scope = None
    if not session_id or "scope" in data:
        scope = validate_scope(request.user, data.get("scope", {}))
    return question, request_id, session_id, scope


@login_required
@require_POST
def ask(request):
    threads = sessions(request)
    if is_ratelimited(
        request,
        group="notes.rag.chat",
        key="user",
        rate=AI_REQUEST_RATE,
        increment=True,
    ):
        return JsonResponse(
            {"error": "Too many questions. Try again in a minute."}, status=429
        )
    try:
        question, request_id, session_id, scope = _parse_question(request)
    except (ValueError, RecursionError):
        return JsonResponse(
            {"error": "Check the question and selected notes or tags."}, status=400
        )

    with transaction.atomic():
        if session_id:
            session = get_object_or_404(threads.select_for_update(), pk=session_id)
            if scope is not None and scope != session.scope_config:
                return JsonResponse(
                    {"error": "Start a new chat to change sources."}, status=409
                )
        else:
            # A retried first POST must resolve to the same owned thread.
            pk = uuid5(NAMESPACE_URL, f"pageyard/{request.user.pk}/{request_id}")
            session, _ = threads.select_for_update().get_or_create(
                pk=pk,
                defaults={
                    "user": request.user,
                    "title": question[:90],
                    "scope_config": scope,
                },
            )
        expire_stalled(session)
        msg = session.messages.filter(
            request_id=request_id, role=Role.ASSISTANT
        ).first()
        if not msg:
            if session.messages.filter(status__in=ACTIVE).exists():
                return JsonResponse(
                    {"error": "An answer is already in progress."}, status=409
                )
            session.messages.create(
                request_id=request_id, role=Role.USER, content=question
            )
            msg = session.messages.create(
                request_id=request_id,
                role=Role.ASSISTANT,
                status=Status.QUEUED,
                content="",
            )
            session.updated_at = timezone.now()
            session.save(update_fields=["updated_at"])
            transaction.on_commit(lambda: enqueue(msg.pk))
    return JsonResponse({"session_id": session.id, "message_id": msg.id}, status=202)


@login_required
@require_POST
def delete(request, session_id):
    with transaction.atomic():
        get_object_or_404(sessions(request).select_for_update(), pk=session_id).delete()
    return JsonResponse({"deleted": True})
