from django import forms
from django.core.exceptions import ValidationError

from .constants import (
    MAX_CHAT_EXCHANGE_CHARS,
    MAX_CHAT_EXCHANGES,
    MAX_CUSTOM_INSTRUCTION_CHARS,
    MAX_NOTE_CHARS,
    MAX_QUESTION_CHARS,
    MAX_SELECTION_CHARS,
    MAX_SURROUNDING_CHARS,
    MAX_TITLE_CHARS,
)
from .prompts import TRANSFORM_OPERATIONS, ChatExchange


class AIForm(forms.Form):
    title = forms.CharField(max_length=MAX_TITLE_CHARS, required=False, strip=False)

    def __init__(self, data, *, note):
        super().__init__(data)
        self.note = note

    def clean_title(self):
        return self.cleaned_data["title"] or self.note.title


class NoteSourceForm(AIForm):
    # strip=False so Django doesn't trim the user's Markdown or selection
    markdown = forms.CharField(required=False, strip=False)

    def clean_markdown(self):
        # Client sends the editor draft; if omitted, fall back to the saved note.
        markdown = (
            self.cleaned_data["markdown"]
            if "markdown" in self.data
            else self.note.raw_content
        )
        if not markdown.strip():
            raise ValidationError("Add content to the note before using AI.")
        if len(markdown) > MAX_NOTE_CHARS:
            raise ValidationError(
                f"The note exceeds the {MAX_NOTE_CHARS:,}-character AI limit."
            )
        return markdown


class AskForm(NoteSourceForm):
    question = forms.CharField(max_length=MAX_QUESTION_CHARS)
    history = forms.JSONField(required=False)

    def clean_history(self):
        history = self.cleaned_data["history"] or []
        if not isinstance(history, list):
            raise ValidationError("'history' must be a list.")
        exchanges = []
        for item in history[-MAX_CHAT_EXCHANGES:]:
            if not isinstance(item, dict) or not all(
                isinstance(item.get(key), str) for key in ("question", "answer")
            ):
                raise ValidationError(
                    "Each history item needs 'question' and 'answer' text."
                )
            exchanges.append(
                ChatExchange(
                    item["question"][:MAX_CHAT_EXCHANGE_CHARS],
                    item["answer"][:MAX_CHAT_EXCHANGE_CHARS],
                )
            )
        return exchanges


# cleaned_data keys must match the keyword args of the matching build_*_prompt()
# in prompts.py, because views pass them straight through with **data.
# Adding a field here means adding the parameter there.
class TransformForm(AIForm):
    operation = forms.ChoiceField(choices=[(op, op) for op in TRANSFORM_OPERATIONS])
    selected_markdown = forms.CharField(max_length=MAX_SELECTION_CHARS, strip=False)
    nearest_heading = forms.CharField(required=False, strip=False)
    surrounding_markdown = forms.CharField(
        max_length=MAX_SURROUNDING_CHARS, required=False, strip=False
    )
    custom_instruction = forms.CharField(
        max_length=MAX_CUSTOM_INSTRUCTION_CHARS, required=False
    )

    def clean_selected_markdown(self):
        value = self.cleaned_data["selected_markdown"]
        if not value.strip():
            raise ValidationError("Select some Markdown to transform.")
        return value

    def clean_nearest_heading(self):
        return self.cleaned_data["nearest_heading"][:MAX_TITLE_CHARS]

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("operation") == "custom" and not cleaned.get(
            "custom_instruction"
        ):
            self.add_error(
                "custom_instruction", "Add an instruction for the custom action."
            )
        return cleaned
