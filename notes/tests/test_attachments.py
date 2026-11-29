import uuid

from django.test import SimpleTestCase

from notes.models import ATTACHMENT_ID_RE
from notes.utils import build_attachment_key


class AttachmentKeyTests(SimpleTestCase):
    def test_regex_stays_in_sync_with_builder(self):
        test_uuid = str(uuid.uuid4())
        generated_key = build_attachment_key(
            user_id="user_123",
            note_id="note_456",
            attachment_id=test_uuid,
            filename="my_cool_screenshot.png",
        )
        markdown_url = (
            f"https://my-bucket.r2.cloudflarestorage.com/{generated_key}"
        )

        matches = ATTACHMENT_ID_RE.findall(markdown_url)

        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0], test_uuid)
