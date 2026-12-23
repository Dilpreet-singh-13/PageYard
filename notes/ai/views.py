# These endpoints return JSON, not HTML partials, on purpose. Transform
# results are raw Markdown that the editor JS splices into EasyMDE, and chat
# history lives client-side and is re-sent on every request, so the client
# owns the UI state. Summary/chat also return sanitized rendered_html so the
# page can show them directly. No streaming in v1: request - response, client waits.

import json
import logging
from functools import wraps
from math import ceil

from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_POST
from django_ratelimit.core import get_usage

from notes.ai.constants import AI_REQUEST_RATE
from notes.ai.forms import AskForm, NoteSourceForm, TransformForm
from notes.ai.prompts import build_chat_prompt, build_transform_prompt
from notes.ai.providers import AIConfigurationError, AIProviderError, get_ai_model
from notes.ai.services import get_or_create_summary
from notes.models import Note
from notes.render import render_markdown

logger = logging.getLogger(__name__)


# kwargs use underscores, converted to hyphens
# (Retry_After -> Retry-After)
def _error(code: str, message: str, status: int, **headers) -> JsonResponse:
    response = JsonResponse(
        {"error": {"code": code, "message": message}}, status=status
    )
    for key, value in headers.items():
        response[key.replace("_", "-")] = value
    return response


def _json_body(request) -> dict | None:
    if request.content_type != "application/json":
        return None
    try:
        payload = json.loads(request.body)
    except ValueError:  # JSONDecodeError and UnicodeDecodeError both subclass it
        return None
    return payload if isinstance(payload, dict) else None


def ai_endpoint(form_class):
    """POST-only JSON endpoint for one note: auth, validation, rate limit, provider errors.

    The wrapped view receives (request, note, cleaned_data).
    """

    def decorator(view):
        @require_POST
        @wraps(view)
        def wrapper(request, note_id):
            user = request.user
            if not user.is_authenticated:
                return _error(
                    "unauthenticated",
                    "Your session has expired. Refresh the page and sign in again.",
                    401,
                )

            if not user.ai_enabled:
                return _error(
                    "ai_disabled",
                    "Enable AI features in Profile & Settings to continue.",
                    403,
                )

            payload = _json_body(request)
            if payload is None:
                return _error(
                    "invalid_request", "Send a JSON object as the request body.", 400
                )

            note = get_object_or_404(Note.objects.by_user(user).active(), id=note_id)
            form = form_class(payload, note=note)
            if not form.is_valid():
                first_errors = next(iter(form.errors.values()))
                return _error("invalid_request", first_errors[0], 400)

            usage = get_usage(
                request,
                group="notes.ai.note_assistant",
                key="user",
                rate=AI_REQUEST_RATE,
                method="POST",
                increment=True,
            )
            if usage and usage["should_limit"]:
                logger.warning("AI rate limit exceeded for user %s", user.id)
                return _error(
                    "rate_limited",
                    "You have reached the AI request limit. Try again shortly.",
                    429,
                    Retry_After=str(max(1, ceil(usage["time_left"]))),
                )

            logger.info("AI %s user=%s note=%s", view.__name__, user.id, note.id)
            try:
                return view(request, note, form.cleaned_data)
            except AIConfigurationError:
                logger.error("AI provider is not configured")
                return _error(
                    "ai_unavailable",
                    "The AI assistant is not configured. Try again later.",
                    503,
                )
            except AIProviderError as exc:
                logger.warning(
                    "AI provider failed for note %s (HTTP %s)", note.id, exc.status_code
                )
                return _error("ai_request_failed", str(exc), exc.status_code)

        return wrapper

    return decorator


@ai_endpoint(NoteSourceForm)
def note_ai_summarize_view(request, note, data):
    summary, saved = get_or_create_summary(
        note=note, title=data["title"], markdown=data["markdown"]
    )
    return JsonResponse(
        {"result": summary, "rendered_html": render_markdown(summary), "saved": saved}
    )


@ai_endpoint(AskForm)
def note_ai_ask_view(request, note, data):
    # field names == builder kwargs, see forms.py
    answer = get_ai_model().generate_text(build_chat_prompt(**data))
    return JsonResponse({"result": answer, "rendered_html": render_markdown(answer)})


@ai_endpoint(TransformForm)
def note_ai_transform_view(request, note, data):
    result = get_ai_model().generate_text(build_transform_prompt(**data))
    return JsonResponse({"result": result})
