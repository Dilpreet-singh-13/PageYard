from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from notes.models import Note


@override_settings(RAG_ENABLED=False)
class ProfileTests(TestCase):
    def test_profile_count_matches_active_pages(self):
        owner = get_user_model().objects.create_user("reader@example.org")
        other = get_user_model().objects.create_user("other@example.org")
        Note.objects.create(created_by=other)
        Note.objects.create(created_by=owner)
        Note.objects.create(created_by=owner).trash()
        self.client.force_login(owner)
        response = self.client.get(reverse("accounts:profile"))
        self.assertEqual(response.context["note_count"], 1)
        self.assertContains(response, owner.email)
        self.assertNotContains(response, other.email)
