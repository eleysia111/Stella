"""Safe YAML parsing with the bundled optional C accelerator."""
from __future__ import annotations

import yaml

_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
# The C composer recurses natively: deep input overflows the process stack
# instead of raising. Scan the flat event stream first so callers always get a
# catchable ValueError. World validation still rejects depth > 100 afterwards.
MAX_NESTING_DEPTH = 200
_OPEN_EVENTS = (yaml.SequenceStartEvent, yaml.MappingStartEvent)
_CLOSE_EVENTS = (yaml.SequenceEndEvent, yaml.MappingEndEvent)


def safe_load(content):
    depth = 0
    for event in yaml.parse(content, Loader=_LOADER):
        if isinstance(event, _OPEN_EVENTS):
            depth += 1
            if depth > MAX_NESTING_DEPTH:
                raise ValueError(f"yaml_nesting_too_deep:>{MAX_NESTING_DEPTH}")
        elif isinstance(event, _CLOSE_EVENTS):
            depth -= 1
    return yaml.load(content, Loader=_LOADER)
