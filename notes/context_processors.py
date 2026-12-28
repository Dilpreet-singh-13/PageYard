from django.conf import settings


def interface(request):
    """Shared appearance and feature availability for public and signed-in pages."""
    return {
        "theme_light": settings.PAGEYARD_THEME,
        "theme_dark": f"{settings.PAGEYARD_THEME}-dusk",
        "chat_available": settings.RAG_ENABLED,
        "rag_enabled": settings.RAG_ENABLED
        and request.user.is_authenticated
        and request.user.ai_enabled,
    }
