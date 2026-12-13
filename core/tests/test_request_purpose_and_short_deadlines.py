"""Desktop v1.1.6 K27 #2: a timed-out LLM request names its call chain; short background
requests fail fast instead of retrying the same short wait; replies keep full retries."""
from __future__ import annotations

import socket
import unittest
from unittest.mock import patch

from stella.providers import OpenAICompatibleProvider, TextGenerationRequest


def request(**kwargs):
    return TextGenerationRequest(messages=({"role": "user", "content": "hi"},), model="m", **kwargs)


class PurposeTest(unittest.TestCase):
    def provider(self):
        return OpenAICompatibleProvider("https://example.test/v1", timeout_seconds=90, retry_attempts=2,
                                        retry_backoff_seconds=0)

    def test_short_background_request_is_not_retried_and_names_its_chain(self):
        with patch("stella.providers.urlopen", side_effect=socket.timeout("timed out")) as opened, \
                self.assertLogs("stella.providers", level="WARNING") as logs:
            with self.assertRaisesRegex(RuntimeError, "llm_tls_or_timeout"):
                self.provider().complete(request(timeout_seconds=8.0, purpose="mood_expression"))
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(opened.call_args.kwargs["timeout"], 8.0)
        self.assertIn("step=mood_expression", "\n".join(logs.output))

    def test_reply_keeps_its_retries_and_the_provider_deadline(self):
        with patch("stella.providers.urlopen", side_effect=socket.timeout("timed out")) as opened, \
                self.assertLogs("stella.providers", level="WARNING") as logs:
            with self.assertRaises(RuntimeError):
                self.provider().complete(request(purpose="reply"))
        self.assertEqual(opened.call_count, 3)
        self.assertEqual(opened.call_args.kwargs["timeout"], 90.0)
        self.assertIn("step=reply", "\n".join(logs.output))

    def test_purpose_is_a_code(self):
        with self.assertRaises(ValueError):
            request(purpose="Reply with text")
        self.assertEqual(request().purpose, "")

    def test_reply_requests_are_tagged(self):
        from stella.conversation_context import ConversationContextBuilder, ContextConfig
        import inspect
        source = inspect.getsource(ConversationContextBuilder.build)
        self.assertIn('purpose="reply"', source)
        self.assertIsNotNone(ContextConfig)


if __name__ == "__main__":
    unittest.main()
