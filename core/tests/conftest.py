"""Core test isolation: the K41 model cooldown is process-wide, so every test starts clean."""
from __future__ import annotations

import pytest

from stella.rate_limit import SHARED_COOLDOWN


@pytest.fixture(autouse=True)
def _fresh_model_cooldown():
    SHARED_COOLDOWN.reset()
    yield
    SHARED_COOLDOWN.reset()
