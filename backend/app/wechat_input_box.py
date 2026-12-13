"""Desktop K46b: find WeChat's chat input box for image and sticker sends.

The vendored bridge (``WeChatGUI.get_input_box``) finds the box by pixels: a white band at
least 150 px tall under a thin grey divider. On WeChat 4.2.0.53 the band is shorter (117 px
in an 880×896 window), the probe fails, and the bridge falls back to a box at fixed window
ratios whose top edge lies in the message area. The paste then lands nowhere and the send
ends as「已操作发送，但数据库未确认」.

This module replaces ``get_input_box`` on one GUI object (no change to the vendored files):

1. the chat input ``EditControl`` from UI Automation, converted to render coordinates, is
   used when it sits where an input box can be (lower part of the right pane);
2. otherwise the bridge's own pixel probe, a few tries;
3. otherwise ``None``: the send fails honestly instead of clicking a guessed spot.

Only the control's rectangle is read, never its name or value.
"""
from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger("stella.desktop.wechat_input_box")

MIN_WIDTH = 100
MIN_HEIGHT = 16
# The input box is in the lower part of the chat pane.
MIN_TOP_RATIO = 0.45
PIXEL_PROBE_TRIES = 3
PIXEL_PROBE_PAUSE_SECONDS = 0.5

Box = tuple[int, int, int, int]


def uia_input_box(gui: Any) -> Box | None:
    """The chat input control's rectangle relative to the render area, or None."""
    try:
        uia = gui._get_uia()
        control = uia._chat_input() if uia is not None else None
        if control is None:
            return None
        rect = control.BoundingRectangle
        left, top, right, bottom = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        origin_x, origin_y = int(gui.origin_x), int(gui.origin_y)
        width, height = int(gui.render_w), int(gui.render_h)
    except Exception as exc:  # UI Automation is best effort; the pixel probe still runs
        logger.debug("wechat_input_box_uia_failed error_type=%s", type(exc).__name__)
        return None
    box = (left - origin_x, top - origin_y, right - origin_x, bottom - origin_y)
    x0, y0, x1, y1 = box
    if (x1 - x0 < MIN_WIDTH or y1 - y0 < MIN_HEIGHT or x0 < 0 or y0 < int(height * MIN_TOP_RATIO)
            or x1 > width or y1 > height):
        return None
    return box


def locate_input_box(gui: Any, probe, *, sleep=time.sleep) -> Box | None:
    box = uia_input_box(gui)
    if box is not None:
        return box
    for attempt in range(PIXEL_PROBE_TRIES):
        box = probe()
        if box:
            return tuple(box)
        if attempt + 1 < PIXEL_PROBE_TRIES:
            sleep(PIXEL_PROBE_PAUSE_SECONDS)
            update = getattr(gui, "_update_render_rect", None)
            if callable(update):
                update()
    logger.warning("wechat_input_box_not_found tries=%s", PIXEL_PROBE_TRIES,
                   extra={"attempts": PIXEL_PROBE_TRIES})
    return None


def install_input_box_locator(gui: Any, *, sleep=time.sleep) -> Any:
    """Make ``gui.get_input_box`` use :func:`locate_input_box` (this object only)."""
    probe = gui._probe_input_box
    gui.get_input_box = lambda: locate_input_box(gui, probe, sleep=sleep)
    return gui


__all__ = ["install_input_box_locator", "locate_input_box", "uia_input_box"]
