"""Checking two devices: which one the app has as each hand.

With two devices the boards go to the hands by plug order, which
somebody setting up for the first time cannot see. The hand picker
lights a hand's card when a finger on its device is pressed, and Swap
hands changes the devices over (saved, then reconnected live). Settings
has the same button. These tests pin:

  - a press on the left device's values (4 to 7) lights Left, on the
    right device's (0 to 3) lights Right, and resting values light
    nothing, whatever the pads read at rest;
  - nothing lights, and no Swap button shows, with one device;
  - the swap pins each port to the other hand and reconnects, and
    refuses during a block or with one device;
  - the login line names the devices in plain words.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

from tests.test_hand_support import make_engine  # noqa: E402


def setUpModule() -> None:
    import pygame
    pygame.init()
    pygame.display.set_mode((1280, 800))


class _Engine:
    def __init__(self, hand_mode: str) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.eng = make_engine(hand_mode, self._td.name)

    def close(self) -> None:
        try:
            self.eng._close_loggers()
        except Exception:
            pass
        self._td.cleanup()


class HandScreenCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rig = _Engine("both")
        self.eng = self.rig.eng
        self.eng.show_hand_choice()
        self.sc = self.eng._screens["hand_choice"]

    def tearDown(self) -> None:
        self.rig.close()

    def _rest(self, base: int = 410, n: int = 20) -> None:
        for _ in range(n):
            self.sc.on_sample((base,) * 8)

    def test_two_devices_are_seen(self) -> None:
        self.assertTrue(self.eng.two_boards_connected())

    def test_left_device_lights_left(self) -> None:
        self._rest()
        self.sc.on_sample((410,) * 4 + (410, 520, 410, 410))
        self.assertTrue(self.sc.lit("left"))
        self.assertFalse(self.sc.lit("right"))

    def test_right_device_lights_right(self) -> None:
        self._rest()
        self.sc.on_sample((530, 410, 410, 410) + (410,) * 4)
        self.assertTrue(self.sc.lit("right"))
        self.assertFalse(self.sc.lit("left"))

    def test_resting_values_light_nothing_at_any_level(self) -> None:
        for base in (40, 265, 900):
            self.sc.enter()
            self._rest(base)
            self.sc.on_sample((base + 10,) * 8)
            self.assertFalse(self.sc.lit("left"))
            self.assertFalse(self.sc.lit("right"))

    def test_the_engine_pump_feeds_the_screen(self) -> None:
        from finger_rehab.hardware.source import Sample
        queue = [Sample(t_perf=1.0, values=(410,) * 8)] * 5 + [
            Sample(t_perf=1.1, values=(410,) * 4 + (600, 410, 410, 410))]
        with patch.object(self.eng.source, "get_sample",
                          side_effect=queue + [None]):
            self.eng._pump_source()
        self.assertTrue(self.sc.lit("left"))

    def test_swap_button_draws_with_two_devices(self) -> None:
        import pygame
        surf = pygame.Surface((1280, 800))
        self.sc.draw(surf)
        self.assertEqual(self.sc.swap_btn.label, "Swap hands")


class OneDeviceTests(unittest.TestCase):
    def test_one_device_lights_nothing_and_cannot_swap(self) -> None:
        rig = _Engine("right")
        try:
            eng = rig.eng
            self.assertFalse(eng.two_boards_connected())
            eng.show_hand_choice()
            sc = eng._screens["hand_choice"]
            for _ in range(10):
                sc.on_sample((410,) * 4)
            sc.on_sample((600,) * 4)
            self.assertFalse(sc.lit("right"))
            self.assertIn("two devices", eng.swap_hand_boards())
        finally:
            rig.close()


class SwapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rig = _Engine("both")
        self.eng = self.rig.eng
        for h in self.eng.source.hands:
            h.port = "/dev/cu.usbmodemR" if h.hand == "right" \
                else "/dev/cu.usbmodemL"

    def tearDown(self) -> None:
        self.rig.close()

    def test_swap_pins_each_port_to_the_other_hand_and_reconnects(self):
        saved = {}
        with patch.object(self.eng.cfg, "save_user_overrides",
                          side_effect=lambda d: saved.update(d)), \
                patch.object(self.eng, "reconnect_source",
                             return_value="Connected: swapped.") as rc:
            msg = self.eng.swap_hand_boards()
        self.assertEqual(saved, {"serial.right_port": "/dev/cu.usbmodemL",
                                 "serial.left_port": "/dev/cu.usbmodemR"})
        rc.assert_called_once()
        self.assertTrue(msg.startswith("Swapped"))

    def test_swap_clears_the_runs_port_memory(self) -> None:
        self.eng._hand_port_memory = {"right": "/dev/cu.usbmodemR",
                                      "left": "/dev/cu.usbmodemL"}
        with patch.object(self.eng.cfg, "save_user_overrides"), \
                patch.object(self.eng, "reconnect_source",
                             return_value="Connected."):
            self.eng.swap_hand_boards()
        self.assertEqual(self.eng._hand_port_memory, {})

    def test_swap_refuses_during_a_block(self) -> None:
        with patch.object(self.eng, "block_is_running", return_value=True), \
                patch.object(self.eng.cfg, "save_user_overrides") as save:
            msg = self.eng.swap_hand_boards()
        save.assert_not_called()
        self.assertIn("Not while a block", msg)

    def test_settings_shows_swap_with_two_devices_only(self) -> None:
        self.eng.show_diagnostics()
        ds = self.eng._screens["diagnostics"]
        labels = [b.label for b in ds._panel_buttons]
        self.assertIn("Swap hands", labels)
        with patch.object(self.eng, "two_boards_connected",
                          return_value=False):
            ds.rebuild_panel()
        self.assertNotIn("Swap hands", [b.label for b in ds._panel_buttons])


class LoginLineTests(unittest.TestCase):
    def test_login_line_names_the_devices(self) -> None:
        from finger_rehab.ui.screens import TitleScreen
        theme = SimpleNamespace(muted=(1, 1, 1), warning=(2, 2, 2))
        two = SimpleNamespace(provides_samples=True, assignment_note="",
                              hands=[SimpleNamespace(hand="right",
                                                     port="/dev/cu.A"),
                                     SimpleNamespace(hand="left",
                                                     port="/dev/cu.B")])
        one = SimpleNamespace(provides_samples=True, assignment_note="",
                              hands=[SimpleNamespace(hand="right",
                                                     port="/dev/cu.A")])
        for src, want in ((two, "Both hand devices: "),
                          (one, "Hand device: ")):
            fake = SimpleNamespace(engine=SimpleNamespace(source=src),
                                   theme=theme)
            text, _c = TitleScreen._hardware_status(fake)
            self.assertTrue(text.startswith(want), text)


if __name__ == "__main__":
    unittest.main()
