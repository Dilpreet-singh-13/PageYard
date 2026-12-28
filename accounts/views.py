from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import transaction
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect
from django.views.decorators.http import require_http_methods

from notes.models import ChatMessage, Note, Tag
from notes.tasks import resume_note_indexing


@login_required
def profile_view(request):
    context = {
        "note_count": Note.objects.by_user(request.user).active().count(),
        "tag_count": Tag.objects.filter(created_by=request.user).count(),
    }
    return render(request, "profile.html", context)


@login_required
@require_http_methods(["POST"])
def ai_preference(request):
    enabled = request.POST.get("ai_enabled") == "on"
    with transaction.atomic():
        user = get_user_model().objects.select_for_update().get(pk=request.user.pk)
        if user.ai_enabled != enabled:
            user.ai_enabled = enabled
            user.save(update_fields=["ai_enabled"])
            if not enabled:
                # A running worker can only persist an answer while its row is running.
                ChatMessage.objects.filter(
                    session__user=user,
                    status__in=[ChatMessage.Status.QUEUED, ChatMessage.Status.RUNNING],
                ).update(status=ChatMessage.Status.FAILED)
            elif settings.RAG_ENABLED:
                transaction.on_commit(
                    lambda: resume_note_indexing.apply_async(
                        args=[user.pk], retry=False
                    ),
                    robust=True,
                )
    messages.success(
        request, "AI features enabled." if enabled else "AI features disabled."
    )
    return redirect("accounts:profile")


@login_required()
@require_http_methods(["DELETE"])
def delete_account_view(request):
    user = request.user
    logout(request)
    user.delete()

    messages.success(
        request, "Your account and all associated data have been permanently deleted."
    )

    return redirect("notes:home")
