from __future__ import annotations

import json
import os
import socket
import ssl
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from stella.__main__ import _consolidation_narrative_settings, _runtime_config
from stella.providers import OpenAICompatibleEmbeddingProvider, OpenAICompatibleProvider, TextGenerationRequest


class _Response:
    status = 200

    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit: int) -> bytes:
        return self.payload


def _request() -> TextGenerationRequest:
    return TextGenerationRequest(messages=({"role": "user", "content": "ping"},), model="test-model")


class ProviderContractsTest(unittest.TestCase):
    def test_default_budget_reserves_reasoning_room(self) -> None:
        self.assertEqual(_request().max_tokens, 4096)

    def test_truncated_response_regenerates_same_request_without_returning_prefix(self) -> None:
        partial = _Response(json.dumps({"choices": [{"finish_reason": "length", "message": {"content": "partial [sticker:shiroha-"}}],
            "usage": {"prompt_tokens": 8000, "completion_tokens": 512, "completion_tokens_details": {"reasoning_tokens": 487}}}).encode())
        complete = _Response(json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": "whole reply"}}]}).encode())
        with patch("stella.providers.urlopen", side_effect=[partial, complete]) as open_url:
            provider = OpenAICompatibleProvider("https://example.test/v1", "private-key", retry_attempts=1, retry_backoff_seconds=0)
            with self.assertLogs("stella.providers", level="INFO") as logs:
                self.assertEqual(provider.complete(_request()), "whole reply")
        self.assertEqual(open_url.call_count, 2)
        self.assertEqual(open_url.call_args_list[0].args[0].data, open_url.call_args_list[1].args[0].data)
        rendered = "\n".join(logs.output)
        self.assertIn("finish_reason=length", rendered)
        self.assertIn("reasoning_tokens=487", rendered)
        self.assertIn("max_tokens=4096", rendered)
        self.assertNotIn("private-key", rendered)
        self.assertNotIn("partial [sticker", rendered)

    def test_exhausted_truncation_never_becomes_a_success(self) -> None:
        response = _Response(json.dumps({"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]}).encode())
        with patch("stella.providers.urlopen", return_value=response) as open_url:
            provider = OpenAICompatibleProvider("https://example.test/v1", retry_attempts=1, retry_backoff_seconds=0)
            with self.assertRaisesRegex(RuntimeError, "^llm_response_truncated$"):
                provider.complete(_request())
        self.assertEqual(open_url.call_count, 2)

    def test_empty_length_response_is_truncation_not_empty_success(self) -> None:
        response = json.dumps({"choices": [{"finish_reason": "MAX_TOKENS", "message": {"content": ""}}]}).encode()
        with self.assertRaisesRegex(RuntimeError, "llm_response_truncated"):
            OpenAICompatibleProvider._decode_completion(response)

    def test_final_response_logs_usage_but_not_content(self) -> None:
        response = _Response(json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": "PRIVATE_REPLY"}}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 620, "completion_tokens_details": {"reasoning_tokens": 570}}}).encode())
        with patch("stella.providers.urlopen", return_value=response):
            with self.assertLogs("stella.providers", level="INFO") as logs:
                OpenAICompatibleProvider("https://example.test/v1").complete(_request())
        rendered = "\n".join(logs.output)
        self.assertIn("finish_reason=stop", rendered)
        self.assertIn("prompt_tokens=30", rendered)
        self.assertIn("completion_tokens=620", rendered)
        self.assertNotIn("PRIVATE_REPLY", rendered)

    def test_health_and_service_runtime_config_share_embedding_environment(self) -> None:
        values = {
            "STELLA_EMBEDDING_API_URL": "https://embed.example/v1",
            "STELLA_EMBEDDING_API_KEY": "secret",
            "STELLA_EMBEDDING_MODEL": "bge-m3",
            "STELLA_EMBEDDING_VERSION": "1",
            "STELLA_EMBEDDING_RETRY_ATTEMPTS": "4",
            "STELLA_EMBEDDING_RETRY_BACKOFF_SECONDS": "0.5",
        }
        with patch.dict(os.environ, values, clear=False):
            config = _runtime_config()
        self.assertEqual(config.embedding_api_url, "https://embed.example/v1")
        self.assertEqual(config.embedding_api_key, "secret")
        self.assertEqual(config.embedding_model, "bge-m3")
        self.assertEqual(config.embedding_retry_attempts, 4)
        self.assertEqual(config.embedding_retry_backoff_seconds, 0.5)

    def test_embedding_tls_failure_is_retried_then_succeeds(self) -> None:
        response = _Response(json.dumps({"data": [{"embedding": [0.1, 0.2, 0.3]}]}).encode())
        with patch("stella.providers.urlopen", side_effect=[ssl.SSLError("unexpected eof"), response]) as open_url:
            provider = OpenAICompatibleEmbeddingProvider("https://example.test/v1", "key", model="bge-m3", retry_attempts=1, retry_backoff_seconds=0)
            self.assertEqual(tuple(provider.embed("hello")), (0.1, 0.2, 0.3))
        self.assertEqual(open_url.call_count, 2)

    def test_embedding_transient_http_failure_is_retried(self) -> None:
        error = HTTPError("https://example.test/v1/embeddings", 503, "unavailable", {}, None)
        response = _Response(json.dumps({"data": [{"embedding": [1.0, 2.0]}]}).encode())
        with patch("stella.providers.urlopen", side_effect=[error, response]) as open_url:
            provider = OpenAICompatibleEmbeddingProvider("https://example.test/v1", "key", model="bge-m3", retry_attempts=1, retry_backoff_seconds=0)
            self.assertEqual(tuple(provider.embed("hello")), (1.0, 2.0))
        self.assertEqual(open_url.call_count, 2)

    def test_embedding_permanent_http_failure_stops(self) -> None:
        error = HTTPError("https://example.test/v1/embeddings", 401, "unauthorized", {}, None)
        with patch("stella.providers.urlopen", side_effect=error) as open_url:
            provider = OpenAICompatibleEmbeddingProvider("https://example.test/v1", "key", model="bge-m3", retry_attempts=3, retry_backoff_seconds=0)
            with self.assertRaisesRegex(RuntimeError, "embedding_http_401"):
                provider.embed("hello")
        self.assertEqual(open_url.call_count, 1)

    def test_tls_failure_is_retried_then_succeeds(self) -> None:
        response = _Response(json.dumps({"choices": [{"message": {"content": "pong"}}]}).encode())
        with patch("stella.providers.urlopen", side_effect=[ssl.SSLError("bad record mac"), response]) as open_url:
            provider = OpenAICompatibleProvider("https://example.test/v1", retry_attempts=1, retry_backoff_seconds=0)
            self.assertEqual(provider.complete(_request()), "pong")
        self.assertEqual(open_url.call_count, 2)

    def test_timeout_is_retried_then_raises_safe_category(self) -> None:
        with patch("stella.providers.urlopen", side_effect=socket.timeout("timed out")) as open_url:
            provider = OpenAICompatibleProvider("https://example.test/v1", retry_attempts=1, retry_backoff_seconds=0)
            with self.assertRaisesRegex(RuntimeError, "llm_tls_or_timeout"):
                provider.complete(_request())
        self.assertEqual(open_url.call_count, 2)

    def test_permanent_http_error_is_not_retried(self) -> None:
        error = HTTPError("https://example.test/v1/chat/completions", 401, "unauthorized", {}, None)
        with patch("stella.providers.urlopen", side_effect=error) as open_url:
            provider = OpenAICompatibleProvider("https://example.test/v1", retry_attempts=3, retry_backoff_seconds=0)
            with self.assertRaisesRegex(RuntimeError, "llm_http_401"):
                provider.complete(_request())
        self.assertEqual(open_url.call_count, 1)

    def test_invalid_response_is_not_retried(self) -> None:
        with patch("stella.providers.urlopen", return_value=_Response(b"not-json")) as open_url:
            provider = OpenAICompatibleProvider("https://example.test/v1", retry_attempts=3, retry_backoff_seconds=0)
            with self.assertRaisesRegex(RuntimeError, "llm_response_invalid_json"):
                provider.complete(_request())
        self.assertEqual(open_url.call_count, 1)

    def test_request_timeout_overrides_provider_default(self) -> None:
        response = _Response(json.dumps({"choices": [{"message": {"content": "pong"}}]}).encode())
        request = TextGenerationRequest(
            messages=({"role": "user", "content": "ping"},),
            model="test-model",
            timeout_seconds=0.25,
        )
        with patch("stella.providers.urlopen", return_value=response) as open_url:
            provider = OpenAICompatibleProvider("https://example.test/v1", timeout_seconds=90)
            self.assertEqual(provider.complete(request), "pong")
        self.assertEqual(open_url.call_args.kwargs["timeout"], 0.25)

    def test_request_timeout_cannot_relax_provider_default(self) -> None:
        response = _Response(json.dumps({"choices": [{"message": {"content": "pong"}}]}).encode())
        request = TextGenerationRequest(
            messages=({"role": "user", "content": "ping"},),
            model="test-model",
            timeout_seconds=30,
        )
        with patch("stella.providers.urlopen", return_value=response) as open_url:
            provider = OpenAICompatibleProvider("https://example.test/v1", timeout_seconds=2)
            self.assertEqual(provider.complete(request), "pong")
        self.assertEqual(open_url.call_args.kwargs["timeout"], 2.0)

    def test_consolidation_narrative_environment_mapping_defaults_and_overrides(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_consolidation_narrative_settings(), {
                "consolidation_narrative_enabled": True,
                "consolidation_narrative_timeout_seconds": 30.0,
                "consolidation_narrative_max_chars": 800,
            })
        with patch.dict(os.environ, {
            "STELLA_CONSOLIDATION_NARRATIVE_ENABLED": "false",
            "STELLA_CONSOLIDATION_NARRATIVE_TIMEOUT_SECONDS": "1.5",
            "STELLA_CONSOLIDATION_NARRATIVE_MAX_CHARS": "1200",
        }, clear=True):
            self.assertEqual(_consolidation_narrative_settings(), {
                "consolidation_narrative_enabled": False,
                "consolidation_narrative_timeout_seconds": 1.5,
                "consolidation_narrative_max_chars": 1200,
            })


if __name__ == "__main__":
    unittest.main()
