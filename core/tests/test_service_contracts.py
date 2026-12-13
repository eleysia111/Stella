from __future__ import annotations

import asyncio
import logging
import unittest

from stella.media import MediaAttachment, MediaKind, NormalizedInbound
from stella.service import StellaService, StellaServiceConfig, _document_fingerprint, _document_recovery_signature, _recovery_signatures_compatible


class _RuntimeSink:
    def __init__(self) -> None:
        self.diagnostics: list[tuple[str, str, dict[str, object]]] = []

    def record_diagnostic(self, action: str, subject_id: str, detail: dict[str, object]) -> None:
        self.diagnostics.append((action, subject_id, detail))


class _Channel:
    def __init__(self, events: dict[str, NormalizedInbound]) -> None:
        self.events = events

    def normalize_sync_event(self, payload, *, scope_prefix: str):
        return (self.events[str(payload["event"])],)

    def hydrate_for_llm(self, inbound: NormalizedInbound) -> NormalizedInbound:
        return inbound


def _message(message_id: str, *, error: str = "", document_text: str = "hello", inbound_text: str = "", attach_id: str = "stable-attach", media_id: str = "stable-attach", size: int = 5) -> NormalizedInbound:
    metadata = {"file_download_context": {"file_name": "sample.txt"}}
    if attach_id:
        metadata["file_download_context"]["attach_id"] = attach_id
    if error:
        metadata["document_extraction_error"] = error
    else:
        metadata["document_text"] = document_text
        metadata["document_format"] = "txt"
    attachment = MediaAttachment(kind=MediaKind.FILE, media_id=media_id, filename="sample.txt", mime_type="text/plain", size=size, metadata=metadata)
    return NormalizedInbound(
        message_id=message_id,
        scope_id="wechatpadpro-private",
        entity_id="wxid-contact",
        text=inbound_text,
        attachments=(attachment,),
        received_at="2026-10-19T14:00:00Z",
        sender_id="wxid-contact",
        metadata={"conversation_id": "wxid-contact"},
    )


class ServiceContractsTest(unittest.TestCase):
    def test_document_fingerprint_ignores_provider_message_id(self) -> None:
        self.assertEqual(_document_fingerprint(_message("first")), _document_fingerprint(_message("second")))
        self.assertNotEqual(_document_fingerprint(_message("first", inbound_text="different")), _document_fingerprint(_message("second")))

    def test_document_fingerprint_distinguishes_same_named_files(self) -> None:
        first = _message("first")
        second = _message("second")
        second_attachment = MediaAttachment(
            kind=MediaKind.FILE,
            media_id="different-attach",
            filename="sample.txt",
            mime_type="text/plain",
            metadata={"file_download_context": {"file_name": "sample.txt"}},
        )
        second = NormalizedInbound(
            message_id=second.message_id,
            scope_id=second.scope_id,
            entity_id=second.entity_id,
            text=second.text,
            attachments=(second_attachment,),
            received_at=second.received_at,
            sender_id=second.sender_id,
            metadata=second.metadata,
        )
        self.assertNotEqual(_document_fingerprint(first), _document_fingerprint(second))

    def test_failed_document_waits_for_successful_duplicate_and_suppresses_repeat(self) -> None:
        failed = _message("failed", error="provider_document_request_failed", attach_id="", media_id="")
        recovered = _message("recovered")
        channel = _Channel({"failed": failed, "recovered": recovered})
        runtime = _RuntimeSink()
        service = object.__new__(StellaService)
        service.channel = channel
        service.runtime = runtime
        service.config = StellaServiceConfig(model="test", document_failure_grace_seconds=5, document_duplicate_window_seconds=10)
        service.logger = logging.getLogger("test.stella.service")
        service._queue = asyncio.Queue()
        service._pending_document_fallbacks = {}
        service._pending_document_recovery_signatures = {}
        service._document_fallback_message_fingerprints = {}
        service._suppressed_document_fallbacks = set()
        service._recent_document_fallback_recoveries = {}
        service._recent_document_fingerprints = {}

        async def exercise() -> None:
            await service._on_provider_event({"event": "failed"})
            self.assertEqual(service._queue.qsize(), 0)
            await service._on_provider_event({"event": "recovered"})
            self.assertEqual(service._queue.qsize(), 1)
            await service._on_provider_event({"event": "recovered"})
            self.assertEqual(service._queue.qsize(), 1)
            for task in service._pending_document_fallbacks.values():
                task.cancel()
            if service._pending_document_fallbacks:
                await asyncio.gather(*service._pending_document_fallbacks.values(), return_exceptions=True)

        asyncio.run(exercise())
        self.assertIn("inbound_document_retry_recovered", [item[0] for item in runtime.diagnostics])
        self.assertIn("inbound_document_duplicate_suppressed", [item[0] for item in runtime.diagnostics])

    def test_recovery_suppresses_fallback_already_queued(self) -> None:
        failed = _message("failed", error="provider_document_rejected", attach_id="", media_id="")
        recovered = _message("recovered")
        channel = _Channel({"failed": failed, "recovered": recovered})
        runtime = _RuntimeSink()
        service = object.__new__(StellaService)
        service.channel = channel
        service.runtime = runtime
        service.config = StellaServiceConfig(model="test", document_failure_grace_seconds=0, document_duplicate_window_seconds=10)
        service.logger = logging.getLogger("test.stella.service")
        service._queue = asyncio.Queue()
        service._pending_document_fallbacks = {}
        service._pending_document_recovery_signatures = {}
        service._document_fallback_message_fingerprints = {}
        service._suppressed_document_fallbacks = set()
        service._recent_document_fallback_recoveries = {}
        service._recent_document_fingerprints = {}

        async def exercise() -> None:
            await service._on_provider_event({"event": "failed"})
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(service._queue.qsize(), 1)
            await service._on_provider_event({"event": "recovered"})
            fallback = service._queue.get_nowait()
            complete = service._queue.get_nowait()
            self.assertEqual(fallback.message_id, "failed")
            self.assertEqual(complete.message_id, "recovered")
            self.assertTrue(service._suppress_document_fallback_if_recovered(fallback))
            self.assertFalse(service._suppress_document_fallback_if_recovered(complete))

        asyncio.run(exercise())
        self.assertIn("inbound_document_retry_recovered_after_queue", [item[0] for item in runtime.diagnostics])
        self.assertIn("inbound_document_fallback_suppressed", [item[0] for item in runtime.diagnostics])

    def test_duplicate_failed_document_events_share_one_fallback(self) -> None:
        failed_a = _message("failed-a", error="provider_document_response_too_large", attach_id="", media_id="")
        failed_b = _message("failed-b", error="provider_document_response_too_large", attach_id="", media_id="different")
        channel = _Channel({"failed-a": failed_a, "failed-b": failed_b})
        runtime = _RuntimeSink()
        service = object.__new__(StellaService)
        service.channel = channel
        service.runtime = runtime
        service.config = StellaServiceConfig(model="test", document_failure_grace_seconds=5, document_duplicate_window_seconds=10)
        service.logger = logging.getLogger("test.stella.service")
        service._queue = asyncio.Queue()
        service._pending_document_fallbacks = {}
        service._pending_document_recovery_signatures = {}
        service._document_fallback_message_fingerprints = {}
        service._suppressed_document_fallbacks = set()
        service._recent_document_fallback_recoveries = {}
        service._recent_document_fingerprints = {}

        async def exercise() -> None:
            await service._on_provider_event({"event": "failed-a"})
            await service._on_provider_event({"event": "failed-b"})
            self.assertEqual(len(service._pending_document_fallbacks), 1)
            self.assertIn("inbound_document_duplicate_deferred", [item[0] for item in runtime.diagnostics])
            for task in service._pending_document_fallbacks.values():
                task.cancel()
            await asyncio.gather(*service._pending_document_fallbacks.values(), return_exceptions=True)

        asyncio.run(exercise())

    def test_incomplete_document_context_recovers_from_complete_event(self) -> None:
        failed = _message("failed", error="provider_document_rejected", attach_id="", media_id="")
        recovered = _message("recovered")
        self.assertNotEqual(_document_fingerprint(failed), _document_fingerprint(recovered))
        self.assertEqual(_document_recovery_signature(failed), _document_recovery_signature(recovered))

    def test_document_recovery_rejects_same_name_with_different_size(self) -> None:
        first = _document_recovery_signature(_message("first", size=5))
        second = _document_recovery_signature(_message("second", size=6))
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertFalse(_recovery_signatures_compatible(first, second))


if __name__ == "__main__":
    unittest.main()
