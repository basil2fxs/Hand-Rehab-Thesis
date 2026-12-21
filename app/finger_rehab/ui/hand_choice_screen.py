"""Which hand, once per session.

Shown straight after login. Every game in the session then uses that
hand without asking again, and calibration measures that hand only.
One board is one hand, so it offers right or left and never both; two
boards and a keyboard offer all three. Also reachable from the game
menu to change hands mid-session.

With two devices plugged in it is also where somebody new checks them:
pressing a finger on a device lights that hand's card, and Swap hands
changes them over when the app has them the wrong way round.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pygame

from .screens import MuteButton, Screen, SetupScreen, _draw_header
from .widgets import BUTTON_H, FONT_BODY, FONT_H2, Button, draw_text

if TYPE_CHECKING:
    from ..game.engine import GameEngine


class HandChoiceScreen(Screen):
    LABELS = {"right": "Right hand", "left": "Left hand",
              "both": "Both hands"}
    KEYS = {pygame.K_r: "right", pygame.K_l: "left", pygame.K_b: "both"}
    SCREEN_ORDER = {"left": 0, "both": 1, "right": 2}
    BUTTON_W = 290
    BUTTON_H = 220
    GAP = 32
    TOP = 300
    # A finger counts as pressed this many counts above its device's
    # resting reading. Real pads trigger 18 to 36 counts above rest, so
    # a deliberate press clears it and resting fingers never do.
    PRESS_COUNTS = 30
    # How long a card stays lit after a press, so a quick tap is seen.
    LIT_S = 0.6

    def __init__(self, engine: "GameEngine") -> None:
        super().__init__(engine)
        self.options: list[str] = []
        self.buttons: list[Button] = []
        self.back_btn = Button(
            pygame.Rect(40, engine.layout.height - 90, 200, BUTTON_H - 10),
            "Log out", self._back, self.theme, self.layout)
        self.mute_btn = MuteButton(
            engine, pygame.Rect(28, 26, MuteButton.W, MuteButton.H))
        self.swap_btn = Button(
            pygame.Rect(engine.layout.width - 280, engine.layout.height - 90,
                        240, BUTTON_H - 10),
            "Swap hands", self._swap, self.theme, self.layout)
        self._rest: list[float | None] = []
        self._lit: dict[str, float] = {}
        self._swap_note = ""
        self.enter()

    def enter(self) -> None:
        """Rebuilt each time it opens: the boards attached decide the
        choices, and they can change between visits."""
        options = getattr(self.engine, "session_hand_options", None)
        offered = (options() if callable(options)
                   else ["right", "left", "both"])
        # Laid out the way the hands sit: left on the left, right on
        # the right, both between them.
        self.options = sorted(offered, key=self.SCREEN_ORDER.get)
        n = len(self.options)
        total = n * self.BUTTON_W + (n - 1) * self.GAP
        x0 = self.layout.width // 2 - total // 2
        self.buttons = []
        for i, hand in enumerate(self.options):
            rect = pygame.Rect(x0 + i * (self.BUTTON_W + self.GAP), self.TOP,
                               self.BUTTON_W, self.BUTTON_H)
            self.buttons.append(Button(rect, "",
                                       lambda h=hand: self.pick(h),
                                       self.theme, self.layout,
                                       font_pt=FONT_H2))
        chosen = getattr(self.engine, "_session_hand", None)
        self.back_btn.label = "Back" if chosen else "Log out"
        self._rest = []
        self._lit = {}
        self._swap_note = ""

    def _two_devices(self) -> bool:
        check = getattr(self.engine, "two_boards_connected", None)
        return bool(callable(check) and check())

    def on_sample(self, values) -> None:
        """Every sample while this screen is up (the engine's pump calls
        it). Values 0 to 3 are the right device, 4 to 7 the left. Each
        finger's resting level follows its slow reading, so a press
        stands out whatever the pads read at rest."""
        if not self._two_devices() or len(values) < 8:
            return
        if len(self._rest) != len(values):
            self._rest = [None] * len(values)
        now = time.perf_counter()
        for i, v in enumerate(values):
            rest = self._rest[i]
            if rest is None:
                self._rest[i] = float(v)
                continue
            if v > rest + self.PRESS_COUNTS:
                self._lit["right" if i < 4 else "left"] = now
            else:
                self._rest[i] = rest + 0.02 * (v - rest)

    def lit(self, hand: str) -> bool:
        """True while a finger on this hand's device was pressed in the
        last LIT_S seconds."""
        t = self._lit.get(hand)
        return t is not None and time.perf_counter() - t < self.LIT_S

    def _swap(self) -> None:
        swap = getattr(self.engine, "swap_hand_boards", None)
        if callable(swap):
            self._swap_note = swap()
        self._rest = []
        self._lit = {}

    def pick(self, hand: str) -> None:
        self.engine.choose_session_hand(hand)

    def _back(self) -> None:
        if getattr(self.engine, "_session_hand", None):
            self.engine.show_mode_select()
        else:
            self.engine.end_session()
            self.engine.show_title()

    def handle_event(self, e: pygame.event.Event) -> None:
        if self.mute_btn.handle_event(e):
            return
        extra = [self.swap_btn] if self._two_devices() else []
        for b in self.buttons + [self.back_btn] + extra:
            b.handle_event(e)
        if e.type == pygame.KEYDOWN and self.KEYS.get(e.key) in self.options:
            self.pick(self.KEYS[e.key])

    def update(self, dt: float) -> None:
        pass

    def draw(self, surf: pygame.Surface) -> None:
        surf.fill(self.theme.background)
        name = getattr(self.engine.session, "participant", "") or ""
        greeting = f"Welcome, {name}. " if name not in ("", "NA") else ""
        _draw_header(surf, "Which hand today?",
                     f"{greeting}Every game this session uses it.",
                     self.theme, self.layout)
        two = self._two_devices()
        for b, hand in zip(self.buttons, self.options):
            lit = two and (self.lit(hand) or (hand == "both" and self.lit(
                "left") and self.lit("right")))
            b.primary = lit
            b.draw(surf)
            if lit:
                pygame.draw.rect(surf, self.theme.accent, b.rect.inflate(10, 10),
                                 4, border_radius=18)
            colour = self._glyph_colour(b)
            SetupScreen._draw_hand_glyph(surf, b.rect.centerx,
                                         b.rect.top + 78, hand, 120, colour)
            draw_text(surf, self.LABELS[hand],
                      (b.rect.centerx, b.rect.bottom - 28),
                      self.theme, self.layout, pt=FONT_H2, centre=True,
                      colour=colour)
        if len(self.options) == 2:
            draw_text(surf, "One board is plugged in: pick the hand it is on.",
                      (self.layout.width // 2,
                       self.TOP + self.BUTTON_H + 40),
                      self.theme, self.layout, pt=FONT_BODY, centre=True,
                      colour=self.theme.muted)
        elif two:
            line = (self._swap_note or
                    "Two devices are plugged in. Press a finger on each one "
                    "to check: its hand lights up.")
            draw_text(surf, line,
                      (self.layout.width // 2,
                       self.TOP + self.BUTTON_H + 40),
                      self.theme, self.layout, pt=FONT_BODY, centre=True,
                      colour=self.theme.muted)
            draw_text(surf, "The other hand lit up? Press Swap hands.",
                      (self.layout.width // 2,
                       self.TOP + self.BUTTON_H + 76),
                      self.theme, self.layout, pt=FONT_BODY, centre=True,
                      colour=self.theme.muted)
            self.swap_btn.draw(surf)
        self.back_btn.draw(surf)
        self.mute_btn.draw(surf, self.theme, self.layout)

    def _glyph_colour(self, b: Button) -> tuple[int, int, int]:
        base = (self.theme.accent if (b.primary or b.hover)
                else self.theme.muted)
        return (self.theme.background if sum(base) / 3 > 140
                else (255, 255, 255))
