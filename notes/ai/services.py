import logging

from notes.models import AIArtifact, Note

from .prompts import build_summary_prompt
from .providers import get_ai_model

logger = logging.getLogger(__name__)


def get_or_create_summary(*, note: Note, title: str, markdown: str) -> tuple[str, bool]:
    """Return (summary, is_saved). Only the saved version of a note is cached."""
    model = get_ai_model()
    request = build_summary_prompt(title=title, markdown=markdown)
    input_hash = request.fingerprint(
        provider=model.provider_name, model=model.model_name
    )
    is_saved_version = title == note.title and markdown == note.raw_content

    if is_saved_version:
        artifact = AIArtifact.objects.filter(
            note=note, artifact_type=AIArtifact.ArtifactType.SUMMARY
        ).first()
        cached = (
            artifact.payload.get("summary")
            if artifact and artifact.input_hash == input_hash
            else None
        )
        if cached:
            logger.info("AI summary cache hit for note %s", note.id)
            return cached, True

    summary = model.generate_text(request)

    if is_saved_version:
        AIArtifact.objects.update_or_create(
            note=note,
            artifact_type=AIArtifact.ArtifactType.SUMMARY,
            defaults={
                "payload": {"summary": summary},
                "input_hash": input_hash,
                "provider_name": model.provider_name,
                "model_name": model.model_name,
            },
        )
    return summary, is_saved_version
