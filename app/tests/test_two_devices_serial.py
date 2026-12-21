"""Two devices end to end, through real serial ports.

analysis/two_board_check.py emulates two hand boards on
pseudo-terminals, sending the firmware's own FSR lines, and the app
finds, opens and merges them with its shipping code. Here it plays a
short Reaction block on both hands, on the left alone and on the right
alone, then a Mirror block, and every block has to save its presses on
the hands it asked for and none on an idle one. The full run, every
game on every hand choice, is `python3 two_board_check.py` in
analysis/.
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "analysis"))


@unittest.skipUnless(os.name == "posix", "needs pseudo-terminals")
class TwoDevicesThroughSerialTests(unittest.TestCase):
    def test_reaction_on_each_hand_choice_and_mirror(self) -> None:
        try:
            import serial  # noqa: F401
        except ImportError:
            self.skipTest("pyserial is not installed")
        import two_board_check as tb
        rows, failures, lost = tb.run(
            ("reaction", "mirror"),
            overrides={"reaction": {"block_trials": 8}})
        played = [(r["mode"], r["hand"]) for r in rows]
        self.assertEqual(played, [("reaction", "both"), ("mirror", "both"),
                                  ("reaction", "left"),
                                  ("reaction", "right")])
        self.assertEqual(failures, [])
        for r in rows:
            self.assertEqual(r["saved_hand"], r["hand"])
        both = rows[0]["pressed_samples"]
        self.assertGreater(both["right"], 0)
        self.assertGreater(both["left"], 0)
        # Vibration cues went to the board of the hand being played.
        self.assertGreater(rows[2]["commands_to"]["left"],
                           rows[2]["commands_to"]["right"])
        self.assertGreater(rows[3]["commands_to"]["right"],
                           rows[3]["commands_to"]["left"])
        self.assertLess(lost, 20)


if __name__ == "__main__":
    unittest.main()
