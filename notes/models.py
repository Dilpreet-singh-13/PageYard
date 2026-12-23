import re
import uuid
from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.db import models, transaction
from django.db.models.functions import Substr
from django.utils import timezone
from pgvector.django import HnswIndex, VectorField

from .render import render_markdown

PLAIN_PREVIEW_MAX_LENGTH = 250

# Regex pipeline to strip common Markdown syntax for plain-text previews.
# Order matters: images/links first (so their alt/label text is kept),
# then inline markers, then block-level prefixes.
_STRIP_MD_PATTERNS: list[tuple[str, str]] = [
    (r"!\[([^\]]*)\]\([^)]*\)", r"\1"),  # images  → alt text
    (r"\[([^\]]*)\]\([^)]*\)", r"\1"),  # links   → label text
    (r"`{1,3}[^`]*`{1,3}", ""),  # inline code / fenced spans
    (r"^#{1,6}\s+", ""),  # headings
    (r"^>\s?", ""),  # blockquotes
    (r"^[-*+]\s+", ""),  # unordered list markers
    (r"^\d+\.\s+", ""),  # ordered list markers
    (r"[*_]{1,3}", ""),  # bold / italic markers
    (r"~{2}", ""),  # strikethrough markers
    (r"^---+$", ""),  # horizontal rules
]
_STRIP_MD_COMPILED = [(re.compile(p, re.MULTILINE), r) for p, r in _STRIP_MD_PATTERNS]


def _make_plain_preview(raw_content: str) -> str:
    """Return a plain-text preview of *raw_content*, capped at PLAIN_PREVIEW_MAX_LENGTH chars."""
    text = raw_content
    for pattern, replacement in _STRIP_MD_COMPILED:
        text = pattern.sub(replacement, text)
    # collapse whitespace
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > PLAIN_PREVIEW_MAX_LENGTH:
        return text[:PLAIN_PREVIEW_MAX_LENGTH] + "\u2026"
    return text


# Kept in sync with build_attachment_key() inside utils
# scans for public/images/<user_id>/<note_id>/<attachment_uuid>.<ext>
ATTACHMENT_ID_RE = re.compile(
    r"/public/images/[^/]+/[^/]+/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\."
)


class Tag(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=128)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="tags",
        editable=False,
    )

    @transaction.atomic
    def save(self, *args, **kwargs):
        return super().save(*args, **kwargs)

    class Meta:
        unique_together = ["name", "created_by"]
        ordering = ["name"]
        indexes = [
            models.Index(fields=["created_by", "name"]),
        ]

    def __str__(self):
        return self.name


class NoteQuerySet(models.QuerySet):
    def active(self):
        return self.filter(status=Note.Status.ACTIVE)

    def trashed(self):
        return self.filter(status=Note.Status.TRASH)

    def by_user(self, user):
        return self.filter(created_by=user)

    def for_cards(self):
        """Keep pagination stable and avoid fetching full bodies and search vectors."""
        return (
            self.defer("raw_content", "rendered_content", "search_vector")
            .annotate(
                preview_fallback=models.Case(
                    models.When(plain_preview="", then=Substr("raw_content", 1, 181)),
                    default=models.Value(""),
                    output_field=models.TextField(),
                )
            )
            .prefetch_related("tags")
            .order_by("-updated_at", "-pk")
        )


class Note(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        TRASH = "trash", "Trash"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=256, default="Untitled")
    raw_content = models.TextField(blank=True, default="")
    rendered_content = models.TextField(blank=True, default="")
    plain_preview = models.CharField(
        max_length=PLAIN_PREVIEW_MAX_LENGTH + 1, blank=True, default=""
    )
    is_starred = models.BooleanField(default=False, db_index=True)
    status = models.CharField(
        max_length=8, choices=Status, default=Status.ACTIVE, db_index=True
    )
    tags = models.ManyToManyField("Tag", blank=True, related_name="notes")

    # postgresql based search vector, updated via signals (post_save)
    search_vector = SearchVectorField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)
    # populated only when status=TRASH
    # celery auto purges any note with: trashed_at__lt=now()-TRASH_RETENTION_DAYS
    trashed_at = models.DateTimeField(null=True, blank=True, db_index=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        editable=False,
        related_name="notes",
    )

    objects = NoteQuerySet.as_manager()

    class Meta:
        indexes = [GinIndex(fields=["search_vector"])]
        ordering = ["-updated_at"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Reading the descriptor here would fetch deferred bodies one by one.
        self._original_raw_content = self.__dict__.get("raw_content")

    def update_render_markdown(self):
        """Rendering and sanitizing of the raw markdown content."""
        self.rendered_content = render_markdown(self.raw_content)
        self.plain_preview = _make_plain_preview(self.raw_content)

    @transaction.atomic
    def save(self, *args, **kwargs):
        fields = kwargs.get("update_fields")
        saving_body = "raw_content" in self.__dict__ and (
            fields is None or "raw_content" in fields
        )
        if saving_body and (
            self._state.adding or self.raw_content != self._original_raw_content
        ):
            self.update_render_markdown()
            if fields is not None:
                kwargs["update_fields"] = set(fields) | {
                    "rendered_content",
                    "plain_preview",
                }

        super().save(*args, **kwargs)

        if saving_body:
            self._original_raw_content = self.raw_content

    def trash(self) -> None:
        """Start the retention period without deleting attachments or tags."""
        self.status = self.Status.TRASH
        self.trashed_at = timezone.now()
        self.save(update_fields=["status", "trashed_at", "updated_at"])

    def restore(self) -> None:
        """Restore the note and let the save signal refresh its index."""
        self.status = self.Status.ACTIVE
        self.trashed_at = None
        self.save(update_fields=["status", "trashed_at", "updated_at"])

    def sync_attachments(self) -> None:
        """
        Reconciles NoteAttachments against raw_content.
        Marks attachments missing from the text as orphaned, and un-orphans any that have been re-added.
        """
        present_attachment_ids = set(ATTACHMENT_ID_RE.findall(self.raw_content))
        all_completed_attachments = self.attachments.filter(
            status=NoteAttachment.UploadStatus.COMPLETE
        )

        # Repeated saves must not restart the retention period.
        all_completed_attachments.exclude(id__in=present_attachment_ids).filter(
            orphaned_at__isnull=True
        ).update(orphaned_at=timezone.now())

        # Un-orphan if the user pasted the exact URL back into the note
        all_completed_attachments.filter(
            id__in=present_attachment_ids, orphaned_at__isnull=False
        ).update(orphaned_at=None)

    @property
    def is_trashed(self) -> bool:
        return self.status == self.Status.TRASH

    def __str__(self) -> str:
        return self.title


class AIArtifact(models.Model):
    """Stores the latest generated AI artifact of each type for a note."""

    class ArtifactType(models.TextChoices):
        SUMMARY = "summary", "Summary"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    note = models.ForeignKey(
        Note,
        on_delete=models.CASCADE,
        related_name="ai_artifacts",
    )
    artifact_type = models.CharField(max_length=32, choices=ArtifactType.choices)
    payload = models.JSONField(
        default=dict,
        help_text="Structured output; the payload shape depends on artifact type.",
    )
    provider_name = models.CharField(max_length=64)
    model_name = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    input_hash = models.CharField(
        max_length=64,
        help_text="SHA-256 of the full AI request plus provider and model.",
    )

    class Meta:
        ordering = ["-updated_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["note", "artifact_type"],
                name="notes_ai_artifact_note_type_uniq",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_artifact_type_display()} for note {self.note_id}"


class NoteAttachment(models.Model):
    class UploadStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        COMPLETE = "complete", "Complete"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    note = models.ForeignKey(Note, on_delete=models.CASCADE, related_name="attachments")
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        editable=False,
        related_name="attachments",
    )
    # upload_to is NOT actually used!
    # Its only kept bcz FileField expects it & keep django internals predictable
    # actual file uploads take place on client side to R2 (or other object storage)
    file = models.FileField(upload_to="attachments/")
    original_filename = models.CharField(max_length=255)
    file_size = models.PositiveIntegerField(help_text="File size in bytes.")
    mime_type = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)
    # tracks when an image was removed from the markdown text (used by the image removal & image sync pipeline)
    orphaned_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # Tracks the R2 upload lifecycle. New attachments are created as
    # PENDING before a presigned upload URL is issued, and marked COMPLETE once
    # the client successfully uploads the object.
    status = models.CharField(
        max_length=20,
        choices=UploadStatus.choices,
        default=UploadStatus.PENDING,
        db_index=True,
    )

    def __str__(self):
        return f"{self.original_filename} -> note: {self.note_id}"


class NoteIndexState(models.Model):
    """Tracks RAG chunking and embedding state for a note."""

    class IndexStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        INDEXED = "indexed", "Indexed"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    note = models.OneToOneField(
        Note,
        on_delete=models.CASCADE,
        related_name="index_state",
    )
    status = models.CharField(
        max_length=16,
        choices=IndexStatus.choices,
        default=IndexStatus.PENDING,
        db_index=True,
    )
    revision = models.UUIDField(default=uuid.uuid4, editable=False)
    index_version = models.CharField(max_length=32, blank=True)
    content_hash = models.CharField(max_length=64, blank=True, default="")
    embedding_provider = models.CharField(max_length=64, blank=True, default="")
    embedding_model = models.CharField(max_length=128, blank=True, default="")
    embedding_dimensions = models.PositiveIntegerField(null=True, blank=True)
    # Length-weighted normalized mean of chunk embeddings for future note-similarity features.
    note_centroid = VectorField(
        dimensions=settings.EMBEDDING_DIMENSIONS,
        null=True,
        blank=True,
    )
    last_error = models.TextField(blank=True, default="")
    indexed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"IndexState({self.note_id}: {self.status})"


class NoteChunk(models.Model):
    """Heading-aware Markdown chunk with vector and full-text search indexes."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    note = models.ForeignKey(
        Note,
        on_delete=models.CASCADE,
        related_name="chunks",
    )
    chunk_index = models.PositiveIntegerField()
    heading_path = models.CharField(max_length=512, blank=True, default="")
    heading_slug = models.CharField(max_length=256, blank=True, default="")
    content = models.TextField()
    contextual_text = models.TextField()
    char_count = models.PositiveIntegerField(default=0)
    embedding = VectorField(dimensions=settings.EMBEDDING_DIMENSIONS)
    search_vector = SearchVectorField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["note", "chunk_index"]
        constraints = [
            models.UniqueConstraint(
                fields=["note", "chunk_index"],
                name="notes_note_chunk_idx_uniq",
            ),
        ]
        indexes = [
            HnswIndex(
                name="notes_chunk_embedding_hnsw",
                fields=["embedding"],
                m=16,
                ef_construction=64,
                opclasses=["vector_cosine_ops"],
            ),
            GinIndex(
                fields=["search_vector"],
                name="notes_chunk_search_gin",
            ),
        ]

    def __str__(self) -> str:
        return f"Chunk {self.chunk_index} of note {self.note_id}"


class ChatSession(models.Model):
    """Persisted multi-note RAG conversation thread owned by a user."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="chat_sessions",
    )
    title = models.CharField(max_length=256, default="New chat")
    scope_config = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        ordering = ["-updated_at"]
        indexes = [
            models.Index(fields=["user", "-updated_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.title} ({self.user_id})"


class ChatMessage(models.Model):
    """Single message within a ChatSession, storing grounded citations."""

    class Status(models.TextChoices):
        QUEUED = "queued"
        RUNNING = "running"
        COMPLETE = "complete"
        FAILED = "failed"

    request_id = models.UUIDField()
    status = models.CharField(max_length=12, choices=Status, default=Status.COMPLETE)
    updated_at = models.DateTimeField(auto_now=True)

    class Role(models.TextChoices):
        USER = "user", "User"
        ASSISTANT = "assistant", "Assistant"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(
        ChatSession,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    role = models.CharField(max_length=16, choices=Role.choices)
    content = models.TextField()
    rendered_html = models.TextField(blank=True, default="")
    citations = models.JSONField(default=list, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["session", "request_id", "role"], name="chat_turn_role_unique"
            ),
            models.UniqueConstraint(
                fields=["session"],
                condition=models.Q(status__in=["queued", "running"]),
                name="chat_one_active_answer",
            ),
        ]
        indexes = [
            models.Index(fields=["session", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.role} message in session {self.session_id}"
