import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase, override_settings
from httpx2 import HTTPStatusError, ReadTimeout, Request, Response

from notes.ai.constants import MAX_TITLE_CHARS
from notes.ai.forms import AskForm, NoteSourceForm, TransformForm
from notes.ai.prompts import (
    AIRequest,
    ChatExchange,
    build_chat_prompt,
    build_summary_prompt,
    build_transform_prompt,
)
from notes.ai.providers import AIConfigurationError, AIProviderError, get_ai_model
from notes.ai.providers.base import BaseAIProvider
from notes.ai.providers.gemini import GeminiProvider
from notes.ai.providers.openrouter import OpenRouterProvider
from notes.ai.services import get_or_create_summary
from notes.ai.views import (
    note_ai_ask_view,
    note_ai_summarize_view,
    note_ai_transform_view,
)


class AIPromptTests(SimpleTestCase):
    def test_chat_prompt_includes_recent_history(self):
        request = build_chat_prompt(
            title="Study notes",
            markdown="A note",
            history=[
                ChatExchange(question=f"Question {index}", answer=f"Answer {index}")
                for index in range(4)
            ],
            question="Follow-up",
        )

        payload = json.loads(request.input_text)
        self.assertEqual(
            [turn["user"] for turn in payload["recent_conversation"]],
            ["Question 0", "Question 1", "Question 2", "Question 3"],
        )

    def test_transform_prompt_identifies_only_selected_markdown_as_editable(self):
        request = build_transform_prompt(
            operation="rephrase",
            title="Note",
            selected_markdown="Selected words",
            nearest_heading="A heading",
            surrounding_markdown="Other words",
            custom_instruction="",
        )

        payload = json.loads(request.input_text)
        self.assertEqual(payload["selected_markdown_to_replace"], "Selected words")
        self.assertEqual(payload["surrounding_markdown"], "Other words")


class TestProvider(BaseAIProvider):
    provider_name = "test"

    def __init__(self, result=" generated text ", error=None):
        super().__init__(model="test-model", timeout=1)
        self.result = result
        self.error = error

    def _generate(self, request: AIRequest) -> str:
        if self.error:
            raise self.error
        return self.result


class AIProviderTests(SimpleTestCase):
    def test_provider_trims_output(self):
        request = build_summary_prompt(title="Title", markdown="Body")
        self.assertEqual(TestProvider().generate_text(request), "generated text")

    def test_provider_rejects_empty_output(self):
        request = build_summary_prompt(title="Title", markdown="Body")
        with self.assertRaises(AIProviderError):
            TestProvider(result="  ").generate_text(request)

    def test_provider_preserves_configuration_errors(self):
        request = build_summary_prompt(title="Title", markdown="Body")
        with self.assertRaises(AIConfigurationError):
            TestProvider(error=AIConfigurationError("missing config")).generate_text(
                request
            )

    @override_settings(
        GEMINI_API_KEY="test-key",
        AI_MODEL="gemini-test",
        AI_TIMEOUT_SECONDS=45,
    )
    @patch("notes.ai.providers.gemini.genai.Client")
    def test_gemini_uses_sync_client_and_one_attempt(self, client_class):
        interaction = SimpleNamespace(output_text=" Generated text ")
        client = Mock()
        client.interactions.create.return_value = interaction
        client_class.return_value.__enter__.return_value = client
        request = build_summary_prompt(title="Title", markdown="Body")

        result = GeminiProvider(model="gemini-test", timeout=45).generate_text(request)

        self.assertEqual(result, "Generated text")
        client_class.assert_called_once()
        options = client_class.call_args.kwargs["http_options"]
        self.assertEqual(options.retry_options.attempts, 1)
        client.interactions.create.assert_called_once_with(
            model="gemini-test",
            system_instruction=request.system_instruction,
            input=request.input_text,
            generation_config={
                "thinking_level": request.reasoning_effort,
                "max_output_tokens": request.max_output_tokens,
            },
            store=False,
            stream=False,
            timeout=45,
        )

    @override_settings(GEMINI_API_KEY="")
    @patch("notes.ai.providers.gemini.genai.Client")
    def test_gemini_requires_an_api_key(self, client_class):
        request = build_summary_prompt(title="Title", markdown="Body")
        with self.assertRaises(AIConfigurationError):
            GeminiProvider(model="gemini-test", timeout=45).generate_text(request)
        client_class.assert_not_called()

    @override_settings(GEMINI_API_KEY="test-key")
    @patch("notes.ai.providers.gemini.genai.Client")
    def test_gemini_maps_http_timeout_to_gateway_timeout(self, client_class):
        client = Mock()
        client.interactions.create.side_effect = ReadTimeout("upstream timed out")
        client_class.return_value.__enter__.return_value = client
        request = build_summary_prompt(title="Title", markdown="Body")

        with self.assertRaises(AIProviderError) as error:
            GeminiProvider(model="gemini-test", timeout=45).generate_text(request)

        self.assertEqual(error.exception.status_code, 504)

    @override_settings(GEMINI_API_KEY="test-key")
    @patch("notes.ai.providers.gemini.genai.Client")
    def test_gemini_surfaces_upstream_service_unavailable(self, client_class):
        upstream_error = RuntimeError("unavailable")
        upstream_error.response = SimpleNamespace(status_code=503)
        client = Mock()
        client.interactions.create.side_effect = upstream_error
        client_class.return_value.__enter__.return_value = client
        request = build_summary_prompt(title="Title", markdown="Body")

        with self.assertRaises(AIProviderError) as error:
            GeminiProvider(model="gemini-test", timeout=45).generate_text(request)

        self.assertEqual(error.exception.status_code, 503)
        self.assertIn("temporarily unavailable", str(error.exception))

    @override_settings(OPENROUTER_API_KEY="test-key")
    @patch("notes.ai.providers.openrouter.httpx2.Client")
    def test_openrouter_sends_chat_completion_request(self, client_class):
        response = Mock()
        response.json.return_value = {
            "choices": [{"message": {"content": " Generated text "}}]
        }
        client = Mock()
        client.post.return_value = response
        client_class.return_value.__enter__.return_value = client
        request = build_summary_prompt(title="Title", markdown="Body")

        result = OpenRouterProvider(
            model="baidu/ernie-5.5-flash-preview:free", timeout=45
        ).generate_text(request)

        self.assertEqual(result, "Generated text")
        client_class.assert_called_once_with(timeout=45)
        client.post.assert_called_once_with(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": "Bearer test-key",
                "Content-Type": "application/json",
            },
            json={
                "model": "baidu/ernie-5.5-flash-preview:free",
                "messages": [
                    {"role": "system", "content": request.system_instruction},
                    {"role": "user", "content": request.input_text},
                ],
                "max_tokens": request.max_output_tokens,
                "reasoning_effort": request.reasoning_effort,
            },
        )
        response.raise_for_status.assert_called_once_with()

    @override_settings(OPENROUTER_API_KEY="")
    @patch("notes.ai.providers.openrouter.httpx2.Client")
    def test_openrouter_requires_an_api_key(self, client_class):
        request = build_summary_prompt(title="Title", markdown="Body")
        with self.assertRaises(AIConfigurationError):
            OpenRouterProvider(model="test-model", timeout=45).generate_text(request)
        client_class.assert_not_called()

    @override_settings(OPENROUTER_API_KEY="test-key")
    @patch("notes.ai.providers.openrouter.httpx2.Client")
    def test_openrouter_maps_timeout_to_gateway_timeout(self, client_class):
        client = Mock()
        client.post.side_effect = ReadTimeout("upstream timed out")
        client_class.return_value.__enter__.return_value = client
        request = build_summary_prompt(title="Title", markdown="Body")

        with self.assertRaises(AIProviderError) as error:
            OpenRouterProvider(model="test-model", timeout=45).generate_text(request)

        self.assertEqual(error.exception.status_code, 504)

    @override_settings(OPENROUTER_API_KEY="test-key")
    @patch("notes.ai.providers.openrouter.httpx2.Client")
    def test_openrouter_explains_unavailable_model_endpoint(self, client_class):
        request = Request("POST", OpenRouterProvider.api_url)
        response = Response(404, request=request)
        client = Mock()
        client.post.return_value.raise_for_status.side_effect = HTTPStatusError(
            "Not Found", request=request, response=response
        )
        client_class.return_value.__enter__.return_value = client
        ai_request = build_summary_prompt(title="Title", markdown="Body")

        with self.assertRaises(AIProviderError) as error:
            OpenRouterProvider(
                model="baidu/ernie-5.5-flash-preview:free", timeout=45
            ).generate_text(ai_request)

        self.assertEqual(error.exception.status_code, 503)
        self.assertIn("no available endpoint", str(error.exception))

    @override_settings(
        AI_PROVIDER="gemini",
        AI_MODEL="configured-model",
        AI_TIMEOUT_SECONDS=50,
    )
    @patch("notes.ai.providers.import_string")
    def test_provider_factory_injects_configured_model_and_timeout(self, import_string):
        get_ai_model()
        import_string.assert_called_once_with(
            "notes.ai.providers.gemini.GeminiProvider"
        )
        import_string.return_value.assert_called_once_with(
            model="configured-model", timeout=50
        )

    @override_settings(
        AI_PROVIDER="openrouter",
        AI_MODEL="baidu/ernie-5.5-flash-preview:free",
        AI_TIMEOUT_SECONDS=50,
    )
    @patch("notes.ai.providers.import_string")
    def test_provider_factory_selects_openrouter(self, import_string):
        get_ai_model()

        import_string.assert_called_once_with(
            "notes.ai.providers.openrouter.OpenRouterProvider"
        )
        import_string.return_value.assert_called_once_with(
            model="baidu/ernie-5.5-flash-preview:free", timeout=50
        )


class AISummaryServiceTests(SimpleTestCase):
    @patch("notes.ai.services.AIArtifact.objects.update_or_create")
    @patch("notes.ai.services.AIArtifact.objects.filter")
    @patch("notes.ai.services.get_ai_model")
    def test_generates_and_caches_summary_for_saved_note(
        self, get_model, artifact_filter, update_or_create
    ):
        note = SimpleNamespace(
            id=uuid4(), title="Study notes", raw_content="Saved body"
        )
        model = SimpleNamespace(
            provider_name="gemini",
            model_name="gemini-test",
            generate_text=Mock(return_value="Concise summary"),
        )
        get_model.return_value = model
        artifact_filter.return_value.first.return_value = None

        summary, saved = get_or_create_summary(
            note=note,
            title=note.title,
            markdown=note.raw_content,
        )

        self.assertEqual(summary, "Concise summary")
        self.assertTrue(saved)
        update_or_create.assert_called_once()
        self.assertEqual(
            update_or_create.call_args.kwargs["defaults"]["input_hash"],
            model.generate_text.call_args.args[0].fingerprint(
                provider=model.provider_name,
                model=model.model_name,
            ),
        )

    @patch("notes.ai.services.AIArtifact.objects.filter")
    @patch("notes.ai.services.get_ai_model")
    def test_reuses_cached_summary(self, get_model, artifact_filter):
        note = SimpleNamespace(
            id=uuid4(), title="Study notes", raw_content="Saved body"
        )
        model = SimpleNamespace(
            provider_name="gemini",
            model_name="gemini-test",
            generate_text=Mock(),
        )
        get_model.return_value = model
        request = build_summary_prompt(title=note.title, markdown=note.raw_content)
        artifact_filter.return_value.first.return_value = SimpleNamespace(
            input_hash=request.fingerprint(
                provider=model.provider_name, model=model.model_name
            ),
            payload={"summary": "Existing summary"},
        )

        summary, saved = get_or_create_summary(
            note=note,
            title=note.title,
            markdown=note.raw_content,
        )

        self.assertEqual((summary, saved), ("Existing summary", True))
        model.generate_text.assert_not_called()

    @patch("notes.ai.services.AIArtifact.objects.update_or_create")
    @patch("notes.ai.services.get_ai_model")
    def test_does_not_cache_unsaved_draft(self, get_model, update_or_create):
        note = SimpleNamespace(
            id=uuid4(), title="Study notes", raw_content="Saved body"
        )
        model = SimpleNamespace(
            provider_name="gemini",
            model_name="gemini-test",
            generate_text=Mock(return_value="Draft summary"),
        )
        get_model.return_value = model

        summary, saved = get_or_create_summary(
            note=note,
            title=note.title,
            markdown="Unsaved draft",
        )

        self.assertEqual((summary, saved), ("Draft summary", False))
        update_or_create.assert_not_called()


class AINoteViewTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.note_id = uuid4()
        self.note = SimpleNamespace(
            id=self.note_id,
            title="Study notes",
            raw_content="Persisted note content",
        )
        self.user = get_user_model()(pk=42)

    def make_request(self, path, payload, *, authenticated=True):
        request = self.factory.post(
            path,
            data=json.dumps(payload),
            content_type="application/json",
        )
        request.user = (
            self.user if authenticated else SimpleNamespace(is_authenticated=False)
        )
        return request

    @patch("notes.ai.views.get_object_or_404")
    @patch("notes.ai.views.get_usage")
    @patch("notes.ai.views.get_or_create_summary")
    def test_summary_endpoint_returns_summary_and_rendered_html(
        self, get_summary, get_usage, get_note
    ):
        get_note.return_value = self.note
        get_usage.return_value = {"should_limit": False}
        get_summary.return_value = ("- Key point", True)

        response = note_ai_summarize_view(
            self.make_request("/ai/summarize/", {}),
            self.note_id,
        )

        body = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["result"], "- Key point")
        self.assertTrue(body["saved"])
        self.assertIn("<li>Key point</li>", body["rendered_html"])
        get_usage.assert_called_once()

    @patch("notes.ai.views.get_object_or_404")
    @patch("notes.ai.views.get_usage")
    @patch("notes.ai.views.get_ai_model")
    def test_ask_endpoint_passes_bounded_history(self, get_model, get_usage, get_note):
        get_note.return_value = self.note
        get_usage.return_value = {"should_limit": False}
        model = SimpleNamespace(generate_text=Mock(return_value="**Answer**"))
        get_model.return_value = model
        history = [
            {"question": f"Question {index}", "answer": f"Answer {index}"}
            for index in range(4)
        ]

        response = note_ai_ask_view(
            self.make_request(
                "/ai/ask/",
                {"question": "Follow-up?", "history": history},
            ),
            self.note_id,
        )

        body = json.loads(response.content)
        request = model.generate_text.call_args.args[0]
        payload = json.loads(request.input_text)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["result"], "**Answer**")
        self.assertIn("<strong>Answer</strong>", body["rendered_html"])
        self.assertEqual(
            [exchange["user"] for exchange in payload["recent_conversation"]],
            ["Question 1", "Question 2", "Question 3"],
        )

    @patch("notes.ai.views.get_object_or_404")
    @patch("notes.ai.views.get_usage")
    @patch("notes.ai.views.get_ai_model")
    def test_transform_endpoint_returns_markdown(self, get_model, get_usage, get_note):
        get_note.return_value = self.note
        get_usage.return_value = {"should_limit": False}
        model = SimpleNamespace(generate_text=Mock(return_value="Revised Markdown"))
        get_model.return_value = model

        response = note_ai_transform_view(
            self.make_request(
                "/ai/transform/",
                {
                    "operation": "rephrase",
                    "selected_markdown": "Selected text",
                    "nearest_heading": "Heading",
                    "surrounding_markdown": "Nearby context",
                },
            ),
            self.note_id,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {"result": "Revised Markdown"})

    def test_unauthenticated_request_returns_json_401(self):
        response = note_ai_summarize_view(
            self.make_request("/ai/summarize/", {}, authenticated=False),
            self.note_id,
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            json.loads(response.content)["error"]["code"], "unauthenticated"
        )

    @patch("notes.ai.views.get_object_or_404")
    def test_oversized_note_is_rejected(self, get_note):
        get_note.return_value = self.note

        response = note_ai_summarize_view(
            self.make_request("/ai/summarize/", {"markdown": "x" * 30_001}),
            self.note_id,
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content)["error"]["code"], "invalid_request"
        )

    @patch("notes.ai.views.get_object_or_404")
    @patch("notes.ai.views.get_usage")
    @patch("notes.ai.views.get_ai_model")
    def test_rate_limited_request_does_not_call_provider(
        self, get_model, get_usage, get_note
    ):
        get_note.return_value = self.note
        get_usage.return_value = {"should_limit": True, "time_left": 12.2}

        response = note_ai_summarize_view(
            self.make_request("/ai/summarize/", {}),
            self.note_id,
        )

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["Retry-After"], "13")
        get_model.assert_not_called()

    @patch("notes.ai.views.get_object_or_404")
    def test_post_only_endpoint_rejects_get(self, get_note):
        response = note_ai_summarize_view(
            self.factory.get("/ai/summarize/"),
            self.note_id,
        )

        self.assertEqual(response.status_code, 405)
        get_note.assert_not_called()


class AIFormTests(SimpleTestCase):
    def setUp(self):
        self.note = SimpleNamespace(title="Study notes", raw_content="Saved content")

    def test_note_source_form_uses_saved_content_when_markdown_is_omitted(self):
        form = NoteSourceForm({}, note=self.note)
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["markdown"], "Saved content")

    def test_transform_form_requires_custom_instruction_for_custom_operation(self):
        form = TransformForm(
            {
                "operation": "custom",
                "selected_markdown": "Some text",
            },
            note=self.note,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("custom_instruction", form.errors)

    def test_ask_form_rejects_invalid_history(self):
        form = AskForm(
            {
                "question": "Question?",
                "history": json.dumps(["not an exchange"]),
            },
            note=self.note,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("history", form.errors)

    def test_ask_form_trims_long_history_context(self):
        long_question = "q" * 6_000
        long_answer = "a" * 8_000
        form = AskForm(
            {
                "question": "Follow-up?",
                "history": json.dumps(
                    [{"question": long_question, "answer": long_answer}]
                ),
            },
            note=self.note,
        )

        self.assertTrue(form.is_valid(), form.errors)
        exchange = form.cleaned_data["history"][0]
        self.assertEqual(len(exchange.question), 5_000)
        self.assertEqual(len(exchange.answer), 5_000)

    def test_transform_form_trims_long_heading_context(self):
        form = TransformForm(
            {
                "operation": "fix_grammar",
                "selected_markdown": "Selected text",
                "nearest_heading": "H" * 300,
            },
            note=self.note,
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            len(form.cleaned_data["nearest_heading"]), min(300, MAX_TITLE_CHARS)
        )
