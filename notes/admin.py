from django.contrib import admin

from .models import (
    ChatMessage,
    ChatSession,
    Note,
    NoteAttachment,
    NoteChunk,
    NoteIndexState,
    Tag,
)


@admin.register(Note)
class NoteAdmin(admin.ModelAdmin):
    list_display = ("title", "created_by", "updated_at")
    readonly_fields = ("created_by", "id")

    # so creating notes will work directly from the admin dashbaord
    def save_model(self, request, obj: Note, form, change):
        # only add on first creation (it will have no ID)
        if not change:
            obj.created_by = request.user
        super().save_model(request, obj, form, change)


@admin.register(NoteAttachment)
class NoteAttachmentAdmin(admin.ModelAdmin):
    list_display = ("original_filename", "note", "status", "orphaned_at", "created_at")
    list_filter = ("status", "orphaned_at")
    search_fields = ("original_filename", "note__title")
    readonly_fields = ("id", "created_at", "file_size", "mime_type")


admin.site.register(Tag)


@admin.register(NoteIndexState)
class NoteIndexStateAdmin(admin.ModelAdmin):
    list_display = (
        "note",
        "status",
        "embedding_provider",
        "embedding_model",
        "indexed_at",
    )
    list_filter = ("status", "embedding_provider")
    search_fields = ("note__title", "embedding_model")
    readonly_fields = ("id", "content_hash", "indexed_at", "updated_at")


@admin.register(NoteChunk)
class NoteChunkAdmin(admin.ModelAdmin):
    list_display = ("note", "chunk_index", "heading_path", "char_count", "created_at")
    search_fields = ("note__title", "heading_path", "content")
    readonly_fields = ("id", "created_at")

    @admin.display(description="Char count")
    def char_count(self, chunk):
        return len(chunk.content)


@admin.register(ChatSession)
class ChatSessionAdmin(admin.ModelAdmin):
    list_display = ("title", "user", "updated_at", "created_at")
    search_fields = ("title", "user__email")
    readonly_fields = ("id", "created_at", "updated_at")


@admin.register(ChatMessage)
class ChatMessageAdmin(admin.ModelAdmin):
    list_display = ("session", "role", "created_at")
    list_filter = ("role",)
    search_fields = ("session__title", "content")
    readonly_fields = ("id", "created_at")
