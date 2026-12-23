import json
import logging
from pathlib import Path
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.postgres.search import SearchQuery, SearchRank
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Q
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from .ai.constants import AI_CLIENT_LIMITS
from .constants import (
    NOTES_PER_PAGE,
    SEARCH_NOTES_PER_PAGE,
    TAG_SEARCH_LIMIT,
    TRASH_RETENTION_DAYS,
)
from .forms import NoteForm, SearchFilters, TagForm
from .models import Note, NoteAttachment, Tag
from .storage import get_r2_client
from .utils import _str_to_bool, build_attachment_key, htmx_toast, reconcile_pending

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
MAX_IMAGE_SIZE = 5 * 1024 * 1024  # Matches imageMaxSize in note-editor.js.


def home_view(request):
    return render(request, "notes/home_page.html")


def privacy_policy_view(request):
    return render(request, "notes/privacy_policy.html")


@login_required()
def dashboard_view(request):
    logger.debug("Dashboard loaded for user %s", request.user.id)
    user_notes = Note.objects.by_user(request.user).active()

    cards = user_notes.for_cards()
    counts = user_notes.aggregate(
        note_count=Count("pk"), starred_count=Count("pk", filter=Q(is_starred=True))
    )
    context = {
        "recent_notes": cards[:8],
        "starred_notes": cards.filter(is_starred=True)[:8],
        **counts,
        "tag_count": Tag.objects.filter(created_by=request.user).count(),
    }
    return render(request, "notes/dashboard.html", context)


@login_required()
def notes_list_view(request):
    notes_queryset = Note.objects.by_user(request.user).active().for_cards()

    # show NOTES_PER_PAGE notes per page
    paginator = Paginator(notes_queryset, NOTES_PER_PAGE)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    context = {"notes_list": page_obj}
    # if request is sent by htmx, render the partial, otherwise render the full page
    # this replaces the "load more" div with the next 'n' notes from the paginator & adds a new load more button
    if request.htmx:
        return render(request, "notes/partials/partial_notes_list.html", context)

    return render(request, "notes/notes_list.html", context)


@login_required()
def notes_search_view(request):
    """
    Search the current user’s active notes with PostgreSQL full-text search.
    """
    user_notes = Note.objects.by_user(request.user).active().for_cards()

    q = request.GET.get("q", "").strip()
    filters = SearchFilters(request.GET)
    valid = filters.is_valid()
    is_starred = _str_to_bool(request.GET.get("is_starred"))
    title_only = _str_to_bool(request.GET.get("title_only"))

    if not valid:
        user_notes = user_notes.none()

    if q:
        if title_only:
            # Bypass the combined vector and do a text search on the title
            user_notes = user_notes.filter(title__search=q).order_by(
                "-updated_at", "-pk"
            )
        else:
            # PostgreSQL GIN-indexed full-text search with rank scoring
            search_query = SearchQuery(q)
            user_notes = (
                user_notes.filter(search_vector=search_query)
                .annotate(rank=SearchRank(F("search_vector"), search_query))
                .order_by("-rank", "-updated_at", "-pk")
            )

    if tag_id := filters.cleaned_data.get("tag"):
        user_notes = user_notes.filter(tags__pk=tag_id, tags__created_by=request.user)

    if is_starred:
        user_notes = user_notes.filter(is_starred=True)

    if start_date := filters.cleaned_data.get("start_date"):
        user_notes = user_notes.filter(updated_at__date__gte=start_date)
    if end_date := filters.cleaned_data.get("end_date"):
        user_notes = user_notes.filter(updated_at__date__lte=end_date)

    paginator = Paginator(user_notes, SEARCH_NOTES_PER_PAGE)
    notes_page_obj = paginator.get_page(request.GET.get("page", 1))

    context = {
        "notes_list": notes_page_obj,
        "invalid_filters": not valid,
        "is_starred": is_starred,
        "title_only": title_only,
    }

    if request.htmx:
        return render(request, "notes/partials/partial_notes_list.html", context)

    context["user_tags"] = Tag.objects.filter(created_by=request.user)
    return render(request, "notes/notes_search.html", context)


@login_required()
@require_POST
def create_note_view(request):
    note = Note.objects.create(created_by=request.user)
    logger.info("User %s created a new note (ID: %s)", request.user.id, note.id)
    return redirect("notes:note_edit_page", note_id=note.id)


@login_required()
@require_http_methods(["DELETE"])
def delete_note_view(request, note_id: str):
    try:
        with transaction.atomic():
            note = get_object_or_404(
                Note.objects.by_user(request.user).trashed().select_for_update(),
                id=note_id,
            )
            note.delete()
    except Http404:
        raise
    except Exception:
        logger.exception("Failed to delete note %s", note_id)
        messages.error(request, "Could not delete note. Please try again.")
        response = HttpResponse(status=500)
        response["HX-Redirect"] = reverse(
            "notes:note_detail_page", kwargs={"note_id": note_id}
        )
        return response

    messages.success(request, "Note deleted successfully.")
    response = HttpResponse(status=204)
    response["HX-Redirect"] = reverse("notes:note_trash_list_page")
    return response


@login_required()
@require_http_methods(["GET"])
def note_detail_view(request, note_id: str):
    note: Note = get_object_or_404(
        Note.objects.by_user(request.user),
        id=note_id,
    )

    context = {
        "note": note,
        "is_owner": True,
        "ai_limits": AI_CLIENT_LIMITS,
    }
    return render(request, "notes/note_detail.html", context)


@login_required()
@require_http_methods(["GET", "POST"])
def edit_note_page_view(request, note_id: str):
    notes = Note.objects.by_user(request.user).active()
    if request.method == "POST":
        with transaction.atomic():
            note = get_object_or_404(notes.select_for_update(), id=note_id)
            form = NoteForm(request.POST, instance=note)
            if form.is_valid():
                note = form.save()
                if "raw_content" in form.changed_data:
                    note.sync_attachments()
        if not form.errors:
            logger.info("User %s updated note (ID: %s)", request.user.id, note.id)
            messages.success(request, "Note saved successfully.")
            return redirect("notes:note_detail_page", note_id=note.id)
        else:
            messages.error(request, "Could not save note. Please fix the errors below.")
    else:
        note = get_object_or_404(notes, id=note_id)
        form = NoteForm(instance=note)

    context = {
        "note": note,
        "form": form,
        "ai_limits": AI_CLIENT_LIMITS,
    }

    return render(request, "notes/note_edit.html", context)


@login_required()
@require_http_methods(["POST"])
def toggle_star_view(request, note_id: str):
    note = get_object_or_404(Note.objects.by_user(request.user).active(), id=note_id)
    try:
        note.is_starred = not note.is_starred
        note.save(update_fields=["is_starred", "updated_at"])
    except Exception:
        logger.exception("Failed to toggle star for note %s", note_id)
        return htmx_toast("Could not update star status. Please try again.")

    return render(request, "notes/partials/partial_star_button.html", {"note": note})


@login_required()
@require_POST
def note_trash_view(request, note_id: str):
    note = get_object_or_404(Note.objects.by_user(request.user).active(), id=note_id)

    try:
        note.trash()
        logger.info("User %s trashed note (ID: %s)", request.user.id, note.id)
    except Exception:
        logger.exception("Failed to trash note %s", note_id)
        return htmx_toast("Note could not be trashed. Please try again later")

    messages.success(
        request,
        f"Note added to trash successfully. You can recover it from the bin anytime for {TRASH_RETENTION_DAYS} days.",
    )
    response = HttpResponse(status=204)
    response["HX-Redirect"] = reverse("notes:dashboard")
    return response


@login_required()
def trash_list_view(request):
    trashed_notes = Note.objects.by_user(request.user).trashed().for_cards()
    return render(request, "notes/trash.html", {"trashed_notes": trashed_notes})


@login_required()
@require_http_methods(["POST"])
def empty_trash_view(request):
    try:
        with transaction.atomic():
            trash = Note.objects.by_user(request.user).trashed()
            ids = list(
                trash.select_for_update().order_by("pk").values_list("pk", flat=True)
            )
            _, deleted = trash.filter(pk__in=ids).delete()
        count = deleted.get(Note._meta.label, 0)
        logger.info("User %s emptied trash (%s notes deleted)", request.user.id, count)
    except Exception:
        logger.exception("Failed to empty trash for user %s", request.user.id)
        return htmx_toast("Could not empty the bin. Please try again later.")

    noun = "page" if count == 1 else "pages"
    messages.success(request, f"{count} {noun} permanently deleted.")
    response = HttpResponse(status=204)
    response["HX-Redirect"] = reverse("notes:note_trash_list_page")
    return response


@login_required()
@require_http_methods(["POST"])
def restore_note_view(request, note_id: str):
    note = get_object_or_404(
        Note.objects.by_user(request.user),
        id=note_id,
        status=Note.Status.TRASH,
    )
    try:
        note.restore()
        logger.info("User %s restored note (ID: %s)", request.user.id, note.id)
    except Exception:
        logger.exception("Failed to restore note %s", note_id)
        return htmx_toast("Note could not be restored. Please try again later.")

    messages.success(request, f"'{note.title}' restored successfully.")
    response = HttpResponse(status=204)
    response["HX-Redirect"] = reverse("notes:note_trash_list_page")
    return response


@login_required()
@require_http_methods(["GET"])
def note_tag_search_view(request, note_id: str):
    note = get_object_or_404(Note.objects.by_user(request.user).active(), id=note_id)
    query = request.GET.get("q", "").strip()

    existing_tag_ids = note.tags.values_list("id", flat=True)
    candidate_tags = Tag.objects.filter(created_by=request.user).exclude(
        id__in=existing_tag_ids
    )

    exact_match = False
    if query:
        candidate_tags = candidate_tags.filter(name__icontains=query)
        exact_match = Tag.objects.filter(
            created_by=request.user, name__iexact=query
        ).exists()

    context = {
        "note": note,
        "matching_tags": candidate_tags.order_by("name")[:TAG_SEARCH_LIMIT],
        "query": query,
        "exact_match": exact_match,
    }
    return render(request, "notes/partials/partial_tag_suggestions.html", context)


@login_required()
@require_http_methods(["POST"])
def note_tag_add_view(request, note_id: str):
    note = get_object_or_404(Note.objects.by_user(request.user).active(), id=note_id)

    tag_id = request.POST.get("tag_id", "").strip()
    tag_name = request.POST.get("tag_name", "").strip()

    tag = None
    if tag_id:
        try:
            tag_id = UUID(tag_id)
        except ValueError:
            return htmx_toast("Choose a valid tag.")
        tag = get_object_or_404(Tag, id=tag_id, created_by=request.user)
    elif tag_name:
        # case-insensitive dedup so "Chemistry" and "chemistry" don't split into two tags
        tag = Tag.objects.filter(created_by=request.user, name__iexact=tag_name).first()
        if tag is None:
            form = TagForm({"name": tag_name})
            if not form.is_valid():
                return htmx_toast(form.errors["name"][0])
            tag, _ = Tag.objects.get_or_create(
                name=form.cleaned_data["name"], created_by=request.user
            )

    if tag is not None:
        note.tags.add(tag)
        logger.info("User %s added tag %s to note %s", request.user.id, tag.id, note.id)

    context = {"note": note, "is_owner": True}
    return render(request, "notes/partials/partial_note_tags.html", context)


@login_required()
@require_http_methods(["DELETE"])
def note_tag_remove_view(request, note_id: str, tag_id: str):
    note = get_object_or_404(Note.objects.by_user(request.user).active(), id=note_id)
    tag = get_object_or_404(Tag, id=tag_id, created_by=request.user)

    note.tags.remove(tag)
    logger.info("User %s removed tag %s from note %s", request.user.id, tag.id, note.id)
    return HttpResponse("")  # empty body removes the chip from the DOM


def _tags_with_counts(user):
    return (
        Tag.objects.filter(created_by=user)
        .annotate(
            page_count=Count(
                "notes",
                filter=Q(notes__created_by=user, notes__status=Note.Status.ACTIVE),
            )
        )
        .order_by("name")
    )


@login_required()
def tag_list_view(request):
    tags = _tags_with_counts(request.user)
    context = {"tags": tags}
    return render(request, "notes/tags.html", context)


@login_required()
@require_http_methods(["POST"])
def tag_create_view(request):
    form = TagForm(request.POST)
    if not form.is_valid():
        error_msg = form.errors.get("name", ["Invalid tag name."])[0]
        logger.warning(
            "Tag creation failed for user %s: %s", request.user.id, error_msg
        )
        return htmx_toast(error_msg)
    try:
        tag = form.save(commit=False)
        tag.created_by = request.user
        tag.save()
        logger.info("User %s created tag %s", request.user.id, tag.id)
    except IntegrityError:
        return htmx_toast(f"A tag named '{form.cleaned_data['name']}' already exists.")
    except Exception:
        logger.exception("Failed to create tag")
        return htmx_toast("Could not create tag. Please try again.")

    context = {"tag": _tags_with_counts(request.user).get(pk=tag.pk)}
    return render(request, "notes/partials/partial_tag_item.html", context)


@login_required()
@require_http_methods(["POST"])
def tag_edit_view(request, tag_id: str):
    tag = get_object_or_404(Tag, id=tag_id, created_by=request.user)
    form = TagForm(request.POST, instance=tag)

    if not form.is_valid():
        error_msg = form.errors.get("name", ["Invalid tag name."])[0]
        logger.warning(
            "Tag edit failed for tag %s by user %s: %s",
            tag_id,
            request.user.id,
            error_msg,
        )
        return htmx_toast(error_msg)

    try:
        tag = form.save()
        logger.info("User %s updated tag %s", request.user.id, tag.id)
    except IntegrityError:
        return htmx_toast(f"A tag named '{form.cleaned_data['name']}' already exists.")
    except Exception:
        logger.exception("Failed to edit tag %s", tag_id)
        return htmx_toast("Could not update tag. Please try again.")

    context = {"tag": _tags_with_counts(request.user).get(pk=tag.pk)}
    return render(request, "notes/partials/partial_tag_item.html", context)


@login_required()
@require_http_methods(["DELETE"])
def tag_delete_view(request, tag_id: str):
    tag = get_object_or_404(Tag, id=tag_id, created_by=request.user)
    try:
        tag.delete()
        logger.info("User %s deleted tag (ID: %s)", request.user.id, tag_id)
    except Exception:
        logger.exception("Failed to delete tag %s", tag_id)
        return htmx_toast("Could not delete tag. Please try again.")

    return HttpResponse("")  # empty to remove element from DOM


@login_required()
@require_http_methods(["GET"])
def tag_search_view(request):
    query = request.GET.get("q", "").strip()
    tags = _tags_with_counts(request.user)
    if query:
        tags = tags.filter(name__icontains=query)
    context = {"tags": tags, "query": query}
    return render(request, "notes/partials/partial_tag_list.html", context)


@login_required()
@require_POST
def note_attachment_presign(request, note_id: str):
    note = get_object_or_404(Note.objects.by_user(request.user).active(), id=note_id)

    try:
        body = json.loads(request.body)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JsonResponse({"error": "invalidRequest"}, status=400)

    filename = body.get("filename")
    mime_type = body.get("mime_type")
    file_size = body.get("size")
    if (
        not isinstance(filename, str)
        or not filename
        or len(filename) > 255
        or "\x00" in filename
    ):
        return JsonResponse({"error": "noFileGiven"}, status=400)
    if not isinstance(mime_type, str) or mime_type not in ALLOWED_IMAGE_TYPES:
        return JsonResponse({"error": "typeNotAllowed"}, status=415)
    if Path(filename).suffix.lower() not in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
        return JsonResponse({"error": "typeNotAllowed"}, status=415)
    if type(file_size) is not int or file_size < 1:
        return JsonResponse({"error": "invalidFileSize"}, status=400)
    if file_size > MAX_IMAGE_SIZE:
        return JsonResponse({"error": "fileTooLarge"}, status=413)

    attachment = NoteAttachment(
        note=note,
        uploaded_by=request.user,
        original_filename=filename,
        file_size=file_size,
        mime_type=mime_type,
    )

    object_key: str = build_attachment_key(
        user_id=request.user.id,
        note_id=note.id,
        attachment_id=attachment.id,
        filename=filename,
    )

    attachment.file.name = object_key
    try:
        upload_url = get_r2_client().generate_presigned_url(
            "put_object",
            Params={
                "Bucket": settings.AWS_STORAGE_BUCKET_NAME,
                "Key": object_key,
                "ContentType": mime_type,
            },
            ExpiresIn=settings.AWS_ATTACHMENT_UPLOAD_EXPIRY,
        )
    except Exception:
        logger.error(
            "Failed to generate presigned URL for attachment %s (note %s, user %s)",
            attachment.id,
            note_id,
            request.user.id,
        )
        return JsonResponse({"error": "presignFailed"}, status=500)

    attachment.save(force_insert=True)
    logger.info(
        "Presigned PUT URL generated: attachment %s for note %s by user %s",
        attachment.id,
        note_id,
        request.user.id,
    )

    complete_url = reverse(
        "notes:note_attachment_complete", kwargs={"attachment_id": attachment.id}
    )

    return JsonResponse(
        {
            "attachment_id": str(attachment.id),
            "upload_url": upload_url,
            "public_url": attachment.file.url,
            "complete_url": complete_url,
        }
    )


@login_required()
@require_POST
def note_attachment_complete(request, attachment_id: str):
    attachment = get_object_or_404(
        NoteAttachment,
        pk=attachment_id,
        uploaded_by=request.user,
        note__created_by=request.user,
        note__status=Note.Status.ACTIVE,
    )
    if attachment.status == NoteAttachment.UploadStatus.PENDING:
        try:
            outcome = reconcile_pending(attachment)
        except (BotoCoreError, ClientError):
            logger.warning("Storage check failed for attachment %s", attachment_id)
            return JsonResponse({"error": "uploadCheckFailed"}, status=503)
        if outcome == "missing":
            return JsonResponse({"error": "uploadMissing"}, status=400)
        if outcome == "gone":
            raise Http404

    return JsonResponse({"url": attachment.file.url})
