"""v1.1.6 K27 #2: the provider used for replies never has a deadline below 60 seconds."""
from __future__ import annotations

from types import SimpleNamespace

from app.api.v1.routes.settings import REPLY_TIMEOUT_FLOOR_SECONDS, apply_active_provider_config


class Service:
    def __init__(self, current):
        self.current = current
        self.activated = None

    def text_provider_snapshot(self):
        return SimpleNamespace(provider=self.current)

    def set_active_text_provider(self, provider, model, provider_id):
        self.activated = provider


def test_reply_provider_timeout_has_a_60_second_floor():
    store = SimpleNamespace(cipher=SimpleNamespace(decrypt=lambda value: "k"))
    config = {"id": "p", "endpoint": "https://relay.invalid/v1", "apiKey": "x", "selected_model": "gemini"}
    for current, expected in ((SimpleNamespace(timeout_seconds=10.0, retry_attempts=2, retry_backoff_seconds=1.0), 60.0),
                              (SimpleNamespace(timeout_seconds=120.0, retry_attempts=2, retry_backoff_seconds=1.0), 120.0),
                              (object(), 90.0)):
        service = Service(current)
        apply_active_provider_config(service, store, config)
        assert service.activated.timeout_seconds == expected
    assert REPLY_TIMEOUT_FLOOR_SECONDS == 60.0
