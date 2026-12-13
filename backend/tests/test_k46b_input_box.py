"""Desktop K46b: the input box for image / sticker sends comes from UI Automation, then the
bridge's pixel probe, and never from a guessed fallback. Fake GUI only."""
from __future__ import annotations

from types import SimpleNamespace

from app.wechat_input_box import PIXEL_PROBE_TRIES, install_input_box_locator, locate_input_box, uia_input_box


class FakeGui:
    origin_x, origin_y, render_w, render_h = -445, 161, 880, 896

    def __init__(self, rect=None, probe=None, uia_error=False):
        self._rect, self._probe, self._uia_error = rect, probe, uia_error
        self.probes = 0
        self.updates = 0

    def _get_uia(self):
        if self._uia_error:
            raise RuntimeError("uia gone")
        control = None if self._rect is None else SimpleNamespace(
            BoundingRectangle=SimpleNamespace(left=self._rect[0], top=self._rect[1], right=self._rect[2],
                                              bottom=self._rect[3]),
            Name="must not be read", GetValuePattern=lambda: (_ for _ in ()).throw(AssertionError("read value")))
        return SimpleNamespace(_chat_input=lambda: control)

    def _probe_input_box(self):
        self.probes += 1
        return self._probe

    def _update_render_rect(self):
        self.updates += 1

    def get_input_box(self):  # the bridge's own: falls back to a guessed box
        return (193, 705, 880, 823)


REAL_4_2_0_53 = (-125, 922, 415, 1001)  # measured 2026-12-10, screen coordinates


def test_the_uia_rectangle_is_used_in_render_coordinates():
    gui = install_input_box_locator(FakeGui(rect=REAL_4_2_0_53), sleep=lambda s: None)
    assert gui.get_input_box() == (320, 761, 860, 840)
    assert gui.probes == 0


def test_without_uia_the_pixel_probe_is_tried():
    gui = install_input_box_locator(FakeGui(probe=(193, 754, 880, 870)), sleep=lambda s: None)
    assert gui.get_input_box() == (193, 754, 880, 870) and gui.probes == 1
    broken = install_input_box_locator(FakeGui(uia_error=True, probe=(193, 754, 880, 870)), sleep=lambda s: None)
    assert broken.get_input_box() == (193, 754, 880, 870)


def test_nothing_found_means_no_box_instead_of_a_guess():
    pauses = []
    gui = install_input_box_locator(FakeGui(), sleep=pauses.append)
    assert gui.get_input_box() is None  # never the bridge's (193, 705, 880, 823)
    assert gui.probes == PIXEL_PROBE_TRIES and len(pauses) == PIXEL_PROBE_TRIES - 1
    assert gui.updates == PIXEL_PROBE_TRIES - 1


def test_an_implausible_uia_rectangle_is_ignored():
    for rect in ((-445, 200, 435, 260),        # upper half: the search box or a header
                 (-125, 922, -100, 1001),       # too narrow
                 (-125, 922, 415, 930),         # too flat
                 (-500, 922, 415, 1001),        # left of the render area
                 (-125, 922, 500, 1001),        # beyond the right edge
                 (-125, 922, 415, 1100)):       # below the window
        assert uia_input_box(FakeGui(rect=rect)) is None, rect
    gui = FakeGui(rect=(-445, 200, 435, 260), probe=None)
    assert locate_input_box(gui, gui._probe_input_box, sleep=lambda s: None) is None


def test_the_bridge_methods_resolve_to_the_installed_locator():
    """``focus_input`` and the draft checks call ``self.get_input_box()``; an instance attribute wins."""
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / "vendor" / "wechatauto" / "wechatauto" / "guia.py").read_text(
        encoding="utf-8")
    assert "self.get_input_box()" in source
    assert "self._probe_input_box()" in source
