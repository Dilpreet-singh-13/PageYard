from django import forms
from django.forms import ModelForm

from .models import Note, Tag


class SearchFilters(forms.Form):
    """Invalid filters must never silently broaden the search."""

    tag = forms.UUIDField(required=False)
    start_date = forms.DateField(required=False, input_formats=["%Y-%m-%d"])
    end_date = forms.DateField(required=False, input_formats=["%Y-%m-%d"])

    def clean(self):
        data = super().clean()
        start, end = data.get("start_date"), data.get("end_date")
        if start and end and start > end:
            raise forms.ValidationError("Start date must be on or before end date.")
        return data


class NoteForm(ModelForm):
    # Leading indentation and trailing spaces can be Markdown syntax.
    raw_content = forms.CharField(required=False, strip=False, widget=forms.Textarea)

    class Meta:
        model = Note
        fields = ["title", "raw_content"]


class TagForm(ModelForm):
    class Meta:
        model = Tag
        fields = ["name"]

    def clean_name(self):
        name = self.cleaned_data.get("name", "").strip()
        if not name:
            raise forms.ValidationError("Tag name cannot be empty.")
        return name
