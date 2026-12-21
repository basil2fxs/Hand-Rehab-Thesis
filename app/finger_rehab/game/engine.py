"""Pygame main loop. Owns the screen registry, source pump, loggers, and
per-hand FSR detectors (Thread 3 bilateral)."""
from __future__ import annotations

import copy
import dataclasses
import json
import logging
import random
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple

import pygame

from ..audio.engine import AudioEngine
from ..data.logger import (RawLogger, SessionPaths, TrialLogger,
                           pack_waveform_params)
from ..data import pattern_file
from ..data.session import Session
from ..hardware import eeg_trigger
from ..hardware.fsr_detector import (
    Calibration, FSRDetector, PressEvent, ReleaseEvent,
)
from ..hardware.source import Source
from ..ui import feedback_bank
from ..ui.theme import get as get_theme
from ..ui.widgets import Layout
from .scoring import ScoreConfig, RhythmWindows, TrialResult


log = logging.getLogger(__name__)


class CueSettings(NamedTuple):
    """The sensory-cue switches in force for a trial.

    Four independent channels, read from the cue.* config block: a
    buzzer and a sound before the press, and the same two after a
    correct one. `show_target` is not one of the four; it is whether
    the screen highlights the finger, kept alongside them because the
    same menu sets it.
    """

    buzz_before: bool
    sound_before: bool
    sound_after: bool
    buzz_after: bool
    show_target: bool

    @property
    def code(self) -> str:
        """Compact per-trial code for the cue_flags CSV column.

        "<before>/<after>", each half being the buzzer then the sound
        channel: the letter when that channel fired, "-" when it was
        off. Everything on reads "BS/BS", a buzzer-only cue with no
        feedback reads "B-/--", and screen-only reads "--/--".
        """
        return (f"{'B' if self.buzz_before else '-'}"
                f"{'S' if self.sound_before else '-'}"
                f"/{'B' if self.buzz_after else '-'}"
                f"{'S' if self.sound_after else '-'}")


# Fallback for an engine with no config object at all, which only
# happens in a test that builds one through __new__ and never sets one
# up. Nothing fires: we cannot know what the therapist chose, so we do
# not drive the hardware. The screen stays on because it is not a cue
# channel and something has to be drawn.
NO_CUES = CueSettings(False, False, False, False, True)


class LatencySettings(NamedTuple):
    """The stimulus-path delays in force, read from the latency.*
    config block: how long after the software commands each stimulus
    the patient actually gets it. buzzer_ms is command to first felt
    motion, visual_ms flip return to a mid-screen pixel changing,
    tone_ms cue-tone dispatch to sound. `measured` says whether the
    numbers came from this rig's own bench or from datasheet-class
    estimates; metadata.json carries all four so an analyst can tell.
    """

    buzzer_ms: float
    visual_ms: float
    tone_ms: float
    measured: bool
    measured_on: str | None


# Mirrors the latency block in config/default.yaml; see the comments
# there for where each number comes from.
DEFAULT_LATENCY = LatencySettings(45.0, 20.0, 12.0, False, None)


class GameEngine:
    # Class-level defaults so an engine built with __new__ (several
    # tests do that to skip hardware setup) still answers the feedback
    # questions with the shipping behaviour.
    feedback_style = "encouraging"
    feedback_delay_ms = 0

    def __init__(self, cfg, source: Source) -> None:
        self.cfg = cfg
        self.source = source
        self.theme = get_theme(cfg.get("ui.theme", "clinical"))
        w, h = cfg.get("ui.resolution", [1280, 800])
        self.layout = Layout(w, h, float(cfg.get("ui.font_scale", 1.0)))

        # The press point (Settings, Setup): every calibrated threshold
        # and the EEG response byte use it.
        from ..hardware.calibration_profile import PRESS_FRACTION, set_press_fraction
        set_press_fraction(cfg.get("fsr.press_fraction", PRESS_FRACTION))

        # Bilateral: one detector per hand. Number of sensors per hand is fixed
        # at 4, so for "both" we have 8 total sensors split into two detectors.
        self.hand_mode = str(cfg.get("bilateral.hand", "right"))
        # One calibration profile per hand. Kept here rather than in the
        # config so the two hands never share a set of thresholds.
        self.calibration_profiles: dict = {}
        self.detectors: dict[str, FSRDetector] = {}
        self._build_detectors()

        self.session = Session(
            participant=str(cfg.get("session.participant") or "NA"),
            age=str(cfg.get("session.age") or ""),
            hand=self.hand_mode,
            source_name=getattr(source, "name", "?"),
            # Participant details, set in user_settings.yaml before the
            # session. Blank for an ordinary test run.
            affected_side=str(cfg.get("session.affected_side", "") or ""),
            dominant_hand=str(cfg.get("session.dominant_hand", "") or ""),
            impairment_score=str(cfg.get("session.impairment_score", "") or ""),
            hand_length_mm=str(cfg.get("session.hand_length_mm", "") or ""),
            hand_breadth_mm=str(cfg.get("session.hand_breadth_mm", "") or ""),
            # Intake fields. The login screen overwrites these through
            # begin_session; a config value is only ever a pre-fill.
            sex=str(cfg.get("session.sex", "") or ""),
            edinburgh_lq=str(cfg.get("session.edinburgh_lq", "") or ""),
            visit=str(cfg.get("session.visit", "") or ""),
            config_snapshot=copy.deepcopy(cfg.data),
        )
        # Fallbacks here MUST match config/default.yaml + ScoreConfig defaults.
        # In particular miss_points / early_penalty default to 0 so the score
        # never goes negative when a custom config omits these keys.
        # Default points (10/6/3/1) deliberately spread wider than the
        # original 3/2/1: a Perfect press is 10x a Late one so the
        # patient can FEEL the difference between a fast and a slow
        # press in the score readout.
        self.score_cfg = ScoreConfig(
            perfect_ms=int(cfg.get("scoring.perfect_ms", 100)),
            perfect_points=int(cfg.get("scoring.perfect_points", 10)),
            great_ms=int(cfg.get("scoring.great_ms", 200)),
            great_points=int(cfg.get("scoring.great_points", 6)),
            good_ms=int(cfg.get("scoring.good_ms", 500)),
            good_points=int(cfg.get("scoring.good_points", 3)),
            late_points=int(cfg.get("scoring.late_points", 1)),
            miss_points=int(cfg.get("scoring.miss_points", 0)),
            early_penalty=int(cfg.get("scoring.early_penalty", 0)),
        )

        # Feedback wording. The scoring labels stay as data; what the
        # patient reads comes from the phrase bank, drawn through a
        # shuffle deck so the same line never lands twice running. The
        # rng is reseeded per block (see _begin_block) so replaying a
        # seeded block shows the same words in the same order.
        self._phrases = feedback_bank.PhraseDeck()
        self._phrase_rng = random.Random()
        self.feedback_style = feedback_bank.style(cfg)
        self.feedback_delay_ms = feedback_bank.delay_ms(cfg)
        # Parked neutral-style glyphs waiting out feedback_delay_ms.
        # Each entry is (due_perf, screen_key, lane, glyph, colour,
        # eeg_code). Drained in update() on the first frame at or past
        # due_perf so the marker lands on the flip that draws it.
        self._pending_feedback: list[tuple] = []

        self.audio: AudioEngine | None = None
        # Built lazily on the first _tick_menu_music once self.audio
        # exists (audio itself is only built inside run()). The Force
        # Pilot background track has its own player, built the same way.
        self.menu_music = None
        self.block_music = None
        # The vs-last-time chip for the results screen: None (no chip)
        # or the dict data/history.chip_for returns. Set at
        # finish_block, cleared when a new block begins.
        self.vs_last: dict | None = None
        self.mode = None
        self.screen_obj = None
        self.running = True
        self.score = 0
        self.hits = 0
        self.misses = 0
        # Per-lane stats. Initialised here AND in _begin_block so the
        # Results screen can render even if it's somehow shown before
        # the first block fires (the dicts are empty -> charts just
        # render zero bars, no AttributeError).
        self._per_lane_rts: dict[int, list[float]] = {}
        self._per_lane_misses: dict[int, int] = {}
        self._per_lane_wrong: dict[int, int] = {}
        # Per-lane peak-force samples for the block summary's
        # peak_force_mean aggregate. Each entry is in the same unit
        # the trial CSV's peak_force_n column uses (newtons if a
        # calibration constant is set, raw ADC counts otherwise).
        self._per_lane_peak_force: dict[int, list[float]] = {}
        self._per_lane_impulse: dict[int, list[float]] = {}
        # Mirror's clean-hit |right - left| press gaps, reset per block
        # (see log_trial and the mirror block_summary section).
        self._mirror_gaps_ms: list[float] = []
        self._mirror_right_rts_ms: list[float] = []
        self._mirror_left_rts_ms: list[float] = []
        # Per-block mean RT + mean peak force, appended at finish_block,
        # used by the fatigue-slope computation in
        # metrics.fatigue_slope. Survives across blocks within a single
        # app session.
        self._across_blocks_mean_rt: list[float] = []
        self._across_blocks_mean_peak: list[float] = []
        # Same history split by mode. rt_ms is not one clock across the
        # battery: reaction's is a cue-to-press latency, pattern's,
        # chords' and syllables' is spawn-to-press on a visible
        # target, and buzz_hunt's is command-to-press on a buzz with
        # nothing visible. Pooling them makes the mode order look like
        # fatigue (a patient whose latency never moved still reported
        # +125 ms per block on pattern). The pooled list stays for the
        # Results screen; the per-mode one is what the summary's
        # same-mode slope is built from.
        self._across_blocks_mean_rt_by_mode: dict[str, list[float]] = {}
        # Per-sensor baseline drift samples. Key = (hand, sensor_idx),
        # value = list of (t_minutes_since_block_start, baseline_value)
        # tuples. The mainloop samples this every 30 s; finish_block
        # feeds it to drift_slope.
        self._drift_samples: dict[tuple[str, int], list[tuple[float, float]]] = {}
        # perf_counter timestamp of the last drift sample we took, so
        # the mainloop knows when 30 s has elapsed.
        self._last_drift_sample_t: float | None = None
        # Press timestamps + nearest-beat alignment for rhythm-mode
        # beat-offset stats. Populated in log_rhythm_hit; finish_block
        # feeds it through metrics.beat_offset_stats.
        self._rhythm_press_times_s: list[float] = []
        self._rhythm_beat_times_s: list[float] = []
        self._rhythm_signed_offsets_ms: list[float] = []
        # Pretest / main / aftertest protocol state. `_protocol_steps`
        # is the list parsed from cfg.protocol.blocks at session
        # start; `_protocol_index` is which step we're currently on.
        # `_protocol_active` is True only when finish_block should
        # auto-advance to the next step instead of going to Results.
        # The current phase ("pretest" / "main" / "aftertest" or
        # empty) is what gets written into the trial CSV's `phase`
        # column.
        self._protocol_steps: list[dict] = []
        self._protocol_index: int = 0
        self._protocol_active: bool = False
        self._current_phase: str = ""
        # The legacy protocol chains blocks back to back with no
        # results screen between them. The study battery runs on the
        # same steps but stops at results after every block, where
        # NEXT UP offers the next step: the participant gets the
        # breather and the RA the check that the design's run sheet
        # asks for. `_protocol_current` is the step whose block is
        # live (or just ended), so an abandon can offer it again.
        self._protocol_auto_advance: bool = True
        self._protocol_current: dict | None = None
        # Study battery state (game/battery.py): the plan, the config
        # snapshot the overrides replaced, and one row per step that
        # reached an end. None when no battery is running.
        self._battery: dict | None = None
        # The preset the hub's session runs: the study battery, or
        # the Trial Mode length picked at login (protocol.trials).
        self._session_preset = "study_battery"
        # Patterns sequence file (data/pattern_file.py): the last
        # import or sync result for the Settings status line, and the
        # refusal when a loaded file does not match the hand picked.
        # Both are display state; the file on disk is the truth.
        self.pattern_file_note: str = ""
        self.pattern_refusal: str = ""
        # `hit_streak` counts consecutive hits in a row. We fire an
        # encouragement popup when it hits one of the thresholds below.
        # `miss_streak` is the opposite - when it hits the recovery
        # threshold the adaptive mode kicks into recovery mode (slow + easy).
        self.hit_streak = 0
        self.miss_streak = 0
        self._streak_thresholds = (3, 5, 8, 12, 20, 30, 50)
        self._streak_fired: set[int] = set()
        # Three missed trials in a row drops the patient into recovery so
        # they get an easy hit to rebuild momentum.
        self._recovery_threshold = 3
        # Most recent points gained on a press. The HUD shows the current
        # multiplier so the patient sees why their score jumped.
        self._last_gained = 0
        self.current_block = "(none)"
        # ---- session model ------------------------------------------------
        # One login is one session. The participant enters their name
        # and age once on the login screen, then plays as many games as
        # they want from game select; only ending the session (or
        # quitting the app) closes it. This state drives the
        # End-session dialog's summary line and the EEG session
        # markers. Per-game data never depends on it: every game
        # finalises its own files the moment it ends.
        self._session_active = False
        self._session_started_perf: float | None = None
        self._session_games = 0
        # One row per game that reached an end this session (finished
        # or cut short), in the order they were played. This is what
        # the session strip on game select and the results screen read
        # from, so the chips and the points total can never disagree
        # with _session_games: both are written in the same place.
        self._session_log: list[dict] = []
        self.session_paths: SessionPaths | None = None
        self.last_session_root: str | None = None
        self.trial_logger: TrialLogger | None = None
        self.raw_logger: RawLogger | None = None
        self._screens: dict = {}
        self._show_fps = bool(cfg.get("ui.show_fps", False))
        self.paused = False
        self._pause_started_at: float | None = None
        # When the user paused a rhythm block we need to remember the song
        # path so we can resume it, since audio.stop() clears _song_path.
        self._paused_song_path: str | None = None
        self._paused_song_time: float = 0.0
        # Tracks whether the source was connected on the last frame, so
        # we only log a "disconnected" warning ONCE when the Arduino
        # drops out mid-block instead of spamming every frame.
        self._source_was_connected = True
        # ---- plug-in autoconnect -----------------------------------------
        # A board plugged in at ANY screen has to join on its own.
        # Before this the only way in was the Settings screen's Refresh
        # button, so a board plugged in at the login screen or between
        # two games stayed invisible and the session quietly ran with
        # one hand missing. port_watcher does the scanning on its own
        # thread (see hardware/discovery.PortWatcher); everything here
        # is the reaction, and all of it is cheap enough to sit on the
        # frame path.
        self.port_watcher = None
        self._port_watch_gen = 0
        # A wanted rebuild that has not happened yet because a block is
        # running. Swapping the source mid-trial would leave the trial
        # half recorded against a source that no longer exists, so the
        # rebuild waits for the block to end.
        self._pending_autoconnect = False
        self._autoconnect_said = False
        # {hand: port} for the boards in play, so a board unplugged and
        # plugged back in returns to the hand it already had instead of
        # whichever one plug order hands it. In memory only and for
        # this run only: the persistent version of this idea is the
        # saved serial.left_port / right_port override.
        self._hand_port_memory: dict[str, str] = {}
        for h in (getattr(source, "hands", None) or []):
            try:
                self._hand_port_memory[h.hand] = h.port
            except AttributeError:
                pass
        # Short-lived line at the bottom of the frame saying a board
        # joined (or is waiting for the block to end). Not a modal and
        # not a nag: it times itself out and never takes a click.
        self._autoconnect_toast: str = ""
        self._autoconnect_toast_until: float = 0.0
        # ---- Miss-force metric -------------------------------------------
        # For each trial, track every finger's peak reading above baseline
        # over a fixed window after the go stimulus. On a MISSED trial,
        # log_trial sums those peaks across all fingers into
        # _miss_force_total (and bumps _miss_force_count), so the Results
        # screen can show how much total force the patient was applying
        # across the whole hand when they failed the trial. Units are raw
        # sensor counts (no newton calibration); reads 0 in keyboard mode
        # (no FSR data). Reset per block in _begin_block, alongside misses.
        self._force_window_ms = float(
            self.cfg.get("metrics.miss_force_window_ms", 1000))
        self._force_window_start: float | None = None
        self._force_window_end: float | None = None
        self._force_window_peak: dict[int, float] = {}
        self._miss_force_total: float = 0.0
        self._miss_force_count: int = 0
        # ---- Programmatic loudness variation -----------------------------
        # A fraction of trials, spread evenly across the block, play the
        # cue + feedback slightly louder so the patient doesn't habituate
        # to a constant level. Deterministic (every Nth trial) so the loud
        # count is exact and the spacing uniform. _trials_fired counts
        # stims; the boost is applied via audio.set_trial_gain at on_stim
        # and reset to 1.0 at log_trial.
        self._loud_trial_fraction = float(
            self.cfg.get("audio.loud_trial.fraction", 0.10))
        self._loud_trial_boost = float(
            self.cfg.get("audio.loud_trial.boost", 1.35))
        self._trials_fired = 0
        # Which trial ids played loud, so the trial CSV can record the
        # flag exactly (the boost is a stimulus property and must be
        # controllable in analysis). Also a per-block loud counter for
        # the block summary, the response window of the latest stim
        # (the RT censoring limit, logged per trial), and whether any
        # FSR samples landed in the current force window (distinguishes
        # "no data" from "zero force" in the CSV).
        self._loud_trials_by_id: dict[int, bool] = {}
        self._block_loud_trials = 0
        self._last_stim_timeout_ms: float | None = None
        # BPM / recovery state as of the trial's own stim, snapshotted
        # in on_stim_multi -- see _trial_context for why a live read
        # would log the wrong trial's pace.
        self._last_stim_bpm: float | None = None
        self._last_stim_in_recovery: bool | None = None
        self._force_window_saw_samples = False
        self._force_window_trial_id: int | None = None
        # Whether the buzzer cue for the current trial reached the
        # hardware (None = motors disabled). Counted per block so the
        # summary can flag a session where cues silently stopped.
        self._last_stim_delivered: bool | None = None
        self._block_stim_failures = 0
        # Rhythm's leading buzz goes out before the beat it belongs
        # to, so its delivery flag is parked here by trial id until
        # the beat's on_stim picks it up for the trial row.
        self._lead_stim_delivered: dict[int, bool | None] = {}
        # Sensory-cue state for the current trial, logged per row: the
        # four-channel code and whether the screen named the finger.
        self._last_cue_code = self.cue_settings().code
        self._last_target_shown = True
        # Pause bookkeeping for the block summary: how many times the
        # block was paused and the total time spent paused, so an
        # analyst can subtract it from the block duration.
        self._block_pause_count = 0
        self._block_paused_s = 0.0
        # Skip bookkeeping for the shared GET READY prep. The modes
        # keep their own tally through the WaitSkip mixin; this pair
        # covers the one wait the engine owns.
        self._prep_skips = 0
        self._prep_skip_events = []
        self._prep_skipped_s = 0.0
        # Where the skip chip was last drawn, so a click can be tested
        # against the pill the patient is actually looking at. None
        # whenever nothing is waiting.
        self._skip_chip_rect = None
        # Set by the global handler when it swallows an event so the
        # same key or click cannot also reach the mode as game input.
        self._event_consumed = False
        # The app's one modal slot. Holds the live ConfirmDialog while
        # "End this session?" (game select -> login) is up, or the
        # uncalibrated-hand question a game start raises; None means no
        # dialog. One slot on purpose: the main loop routes every event
        # to whatever is in it and draws it over the frame, so a second
        # dialog stacked on top would be unreachable. Ending a session
        # throws away nothing that isn't already on disk, but it logs
        # the next player in fresh, so it keeps the full modal.
        self._exit_confirm = None
        # End-game Esc guard. Ending a game mid-block is light by
        # design (back to game select, session keeps going), so it gets
        # a double-press chip instead of a modal: the deadline below is
        # perf_counter time while the "Esc again to end this game" chip
        # is up, None otherwise. The was-paused flag remembers whether
        # the block was already paused (P key) when the chip raised, so
        # dismissing it does not silently un-pause a break the player
        # chose.
        self._exit_chip_until: float | None = None
        self._exit_chip_was_paused = False
        # Hands the quick calibration flow has covered this session
        # (finished or deliberately skipped). Session state on purpose,
        # never disk: calibration is a session event, so logging in
        # runs the flow over the attached boards and nothing later in
        # the session asks again. Cleared when the session ends.
        self._session_cal_hands: set[str] = set()
        # Hands the clinician chose to play uncalibrated after the
        # guard on the game start warned about them. Asks once per
        # session per hand instead of before every game.
        self._uncal_ack: set[str] = set()
        # Pending buzzer repeat-pulses as (lane, due_perf_counter).
        self._motor_queue: list[tuple[int, float]] = []
        # When the after-press confirmation buzz is due to end, and a
        # STOP deferred until then. See stop_all_motors.
        self._after_cue_until: float | None = None
        self._motor_stop_at: float | None = None
        # Scoped early stops for pulse_motor's timed buzzes, hand ->
        # due perf_counter. Separate from _motor_stop_at because that
        # one is a global deferred STOP; these cut ONE hand's pulse
        # short without touching the other hand's motor.
        self._pulse_stops: dict[str, float] = {}
        # ---- EEG trigger markers -----------------------------------------
        # Built even with eeg.enabled false so every call site can stay
        # unconditional: a disabled MarkerWriter no-ops at the cost of
        # one attribute test, zero rows. In lab mode (require_port
        # true) a missing or unopenable trigger box no longer exits:
        # the writer comes back needing a port, and run() opens the
        # window on the EEG port picker instead of the login screen.
        # Nothing past the picker is reachable until a port opens, so
        # a lab session still can never run unmarked; it just gets a
        # way to fix a wrong COM number without a text editor.
        # eeg.feedback_markers is true, false, or a list of the modes
        # that send FRN bytes. A list is resolved per block in
        # _begin_block; until a block starts nothing sends feedback.
        self._eeg_feedback_markers = self._feedback_markers_on(None)
        # Stimulus markers armed by on_stim_multi, wired by the frame
        # loop immediately after the flip that shows the stimulus.
        self._pending_eeg_stim: list[tuple[int, int]] = []
        # Whether a 240 session-start marker has been sent without its
        # matching 241 yet. Keeps the pair symmetric: ending a session
        # on game select sends 241 there, and the app-quit shutdown
        # then must not send a second one.
        self._eeg_session_open = False
        self.markers = eeg_trigger.writer_from_config(
            cfg.get, on_emit=self._on_eeg_emission, defer_missing=True)
        # False until run() starts the sample source. With the trigger
        # box missing at launch the source waits: it was chosen before
        # anyone knew which port was the box's, so it is chosen again
        # once the picker has settled that (see eeg_port_ready).
        self._hand_source_started = False

    # ---- bilateral plumbing ------------------------------------------------
    def _build_detectors(self) -> None:
        # FSR threshold defaults, one entry per finger in the order
        # [index, middle, ring, little]. Middle finger uses the higher
        # values (90 / 70 / 400 / 450) because the middle sensor pad
        # in the v1 chassis sits closer to the support arch and reads
        # more baseline pressure than the others; the elevated
        # thresholds keep its press / release detection consistent
        # with the other three. Numbers are in raw ADC counts.
        n = int(self.cfg.get("fsr.num_sensors_per_hand", 4))
        cal_kwargs = dict(
            num_sensors=n,
            baseline_alpha=float(self.cfg.get("fsr.baseline_alpha", 0.0005)),
            value_alpha=float(self.cfg.get("fsr.value_alpha", 0.35)),
            # delta thresholds (counts above baseline) to trigger a
            # press (on) and confirm a release (off). Hysteresis: on
            # > off so a finger sitting near the edge can't chatter.
            on_delta=list(self.cfg.get("fsr.on_delta", [45, 90, 45, 45])),
            off_delta=list(self.cfg.get("fsr.off_delta", [35, 70, 35, 35])),
            # Absolute floor / ceiling on the smoothed signal. Belt
            # and braces alongside the delta thresholds: a sensor
            # whose baseline drifted unusually low could otherwise
            # trip on_delta without a real press.
            abs_on_min=list(self.cfg.get("fsr.abs_on_min", [320, 400, 320, 320])),
            abs_off_max=list(self.cfg.get("fsr.abs_off_max", [350, 450, 350, 350])),
            debounce_ms=int(self.cfg.get("fsr.debounce_ms", 100)),
            release_frac=float(self.cfg.get("fsr.release_frac", 0.5)),
            rest_release_s=float(self.cfg.get("fsr.rest_release_s", 1.5)),
            hold_max_s=float(self.cfg.get("fsr.hold_max_s", 2.0)),
            baseline_down_alpha=float(self.cfg.get("fsr.baseline_down_alpha", 0.05)),
            baseline_hold=float(self.cfg.get("fsr.baseline_hold", 0.0)),
            baseline_hold_s=float(self.cfg.get("fsr.baseline_hold_s", 3.0)),
            count_on=str(self.cfg.get("fsr.count_on", "raw")),
            count_samples=int(self.cfg.get("fsr.count_samples", 2)),
        )
        if self.hand_mode == "both":
            self.detectors["right"] = FSRDetector(Calibration(**cal_kwargs), hand="right")
            self.detectors["left"] = FSRDetector(Calibration(**cal_kwargs), hand="left")
        else:
            self.detectors[self.hand_mode] = FSRDetector(
                Calibration(**cal_kwargs), hand=self.hand_mode,
            )
        for det in self.detectors.values():
            det.on_press = self._on_press
            det.on_release = self._on_release
        # A rebuilt detector comes back on the config's default
        # thresholds. Every rebuild site (the setup screen's hand pick,
        # mirror forcing both hands, engine start) must put the measured
        # per-hand calibration back, or the block silently runs on
        # defaults while the metadata still records the calibration as
        # active. Doing it here keeps the promise structural instead of
        # relying on each caller to remember.
        self.reapply_calibrations()

    def _off_hand(self, hand: str | None) -> bool:
        """True for a press or release from the hand a one-hand block
        is not playing. On a two-board rig both detectors stay built
        and fed (a change of hand between blocks keeps its baseline),
        so without this a twitch of the resting left ring finger
        reached a right-hand block as lane 2: a false start, a wrong
        press or even a hit, on the wrong hand."""
        return (self.hand_mode in ("left", "right")
                and hand in ("left", "right")
                and hand != self.hand_mode)

    def _on_press(self, ev: PressEvent) -> None:
        if self._off_hand(ev.hand):
            return
        # In bilateral mode we want the mode to see one big 0..7 lane space,
        # not two independent 0..3 spaces. Left-hand presses shift up by
        # num_sensors_per_hand so left index becomes lane 4, left little = 7.
        if self.hand_mode == "both" and ev.hand == "left":
            n_per_hand = int(self.cfg.get("fsr.num_sensors_per_hand", 4))
            ev = PressEvent(
                lane=ev.lane + n_per_hand,
                t_perf=ev.t_perf,
                value=ev.value,
                baseline=ev.baseline,
                hand=ev.hand,
            )
        if self.mode and hasattr(self.mode, "queue_press"):
            self.mode.queue_press(ev)
        if self.raw_logger:
            self.raw_logger.queue_event("press", lane=ev.lane,
                                         t_perf=ev.t_perf, hand=ev.hand)

    @property
    def total_lanes(self) -> int:
        """How many lanes the active mode addresses: 4 unilateral, 8 bilateral."""
        n = int(self.cfg.get("fsr.num_sensors_per_hand", 4))
        return n * 2 if self.hand_mode == "both" else n

    def _on_release(self, ev: ReleaseEvent) -> None:
        if self._off_hand(ev.hand):
            return
        if self.raw_logger:
            self.raw_logger.queue_event("release", lane=ev.lane,
                                         t_perf=ev.t_perf, hand=ev.hand,
                                         detail="" if ev.reason == "lift" else ev.reason)
        # A mode that reads a press's whole peak (Mirror's hand
        # comparison) takes it from the release, which carries it.
        cb = getattr(getattr(self, "mode", None), "on_release", None)
        if callable(cb):
            try:
                cb(ev)
            except Exception as e:
                log.warning("mode on_release raised: %s", e)

    def _feed_detectors(self, t_perf: float, vals: tuple[int, ...],
                        t_hands=None) -> None:
        """Feed the detectors one sample. `t_hands` comes with two
        boards: each hand's own board stamp, or None for a hand whose
        values are only held from its last sample, which that hand's
        detector then does not see again (Mirror review, 1 October
        2026: one stamp for both hands put up to 9 ms of bias between
        them)."""
        n = int(self.cfg.get("fsr.num_sensors_per_hand", 4))
        # An 8-value sample is right hand then left hand, always. A
        # 4-value sample is ONE board's values, and which hand that is
        # follows the session: a left-only session runs a single LEFT
        # board whose values must reach the left detector, not the
        # right one. Feeding them to the right slot (the old
        # behaviour) left the left detector reading zeros, so a
        # left-only session never saw a press. Every detector that
        # exists is fed, even when hand_mode is unilateral: the
        # Diagnostics screen builds both so Settings can live-read all
        # 8 sensors, and the off-session detector just gets zeros.
        if self.hand_mode == "left" and len(vals) < n * 2:
            right_vals: tuple[int, ...] = (0,) * n
            left_vals = tuple(vals[:n])
        else:
            right_vals = tuple(vals[:n])
            left_vals = (tuple(vals[n:n * 2])
                         if len(vals) >= n * 2 else (0,) * n)
        right_det = self.detectors.get("right")
        left_det = self.detectors.get("left")
        # A hand whose board is down gets NO samples, not zero-fill:
        # the merger zero-fills a silent board so the live hand keeps
        # playing, but feeding those zeros to the dead hand's detector
        # slides its baseline toward 0 and the reconnect then fires
        # phantom presses that latch permanently. Parking the detector
        # freezes its baseline at the last honest level instead.
        down = getattr(self, "_hands_down", None) or set()
        t_right = t_left = t_perf
        feed_right = feed_left = True
        if t_hands is not None:
            t_right, t_left = t_hands
            feed_right, feed_left = t_right is not None, t_left is not None
        if right_det is not None and "right" not in down and feed_right:
            right_det.feed(t_right, right_vals)
        if left_det is not None and "left" not in down and feed_left:
            left_det.feed(t_left, left_vals)
        # Old single-hand fallback: if a hand_mode is set that isn't
        # right or left (e.g. "both") the right/left covers it. The
        # legacy unilateral path only built one detector under the
        # hand_mode key, so this guards for that case too.
        if (self.hand_mode not in ("right", "left", "both")
                and self.hand_mode in self.detectors):
            self.detectors[self.hand_mode].feed(t_perf, right_vals)
        # Miss-force window: while a trial's window is open, update each
        # finger's running peak (reading minus baseline). log_trial sums
        # these across all fingers on a miss. A handful of max() per
        # sample. on_stim opens the window; log_trial closes + records it.
        # getattr-guarded: the Settings screen pumps samples through an
        # engine that may not have run a block yet, and test fixtures
        # build engines via __new__.
        start = getattr(self, "_force_window_start", None)
        end = getattr(self, "_force_window_end", None)
        # Paused samples stay out of the window: the trial is frozen
        # (its deadlines shift on resume, and so does the window), so
        # force applied while the exit chip is up is not part of the
        # trial's measurement.
        if (start is not None and end is not None
                and not getattr(self, "paused", False)
                and start <= t_perf <= end):
            self._track_force_peaks(right_det, right_vals,
                                     left_det, left_vals, n)

    # ---- miss-force + loudness helpers -------------------------------------
    def _track_force_peaks(self, right_det, right_vals,
                            left_det, left_vals, n: int) -> None:
        """Update the per-finger peak (reading minus baseline) for the
        fingers in play this hand_mode. Lane numbering matches the game:
        right hand 0..n-1, left hand 0..n-1 unilateral or n..2n-1 in
        bilateral. Negative deltas clamp to 0 (a finger sitting below its
        baseline isn't pressing).

        Peaks go through _to_force_unit, the same conversion
        peak_force_n and impulse_n use, so force_window_sum,
        force_window_peaks and block_summary.miss_force carry the unit
        block_summary.force_unit names instead of staying in counts
        beside newton siblings."""
        # Mark that real FSR data reached this window, so the trial CSV
        # can tell "no data" (keyboard mode / dropout -> empty cell)
        # apart from "data flowed but no finger rose" (-> 0.000).
        self._force_window_saw_samples = True
        peak = self._force_window_peak

        def _add(det, svals, lane_base):
            if det is None:
                return
            for i in range(n):
                base = det.baseline_value(i)
                base = 0.0 if base is None else float(base)
                delta = float(svals[i]) - base
                if delta < 0.0:
                    delta = 0.0
                delta = self._to_force_unit(delta)
                lane = lane_base + i
                if delta > peak.get(lane, 0.0):
                    peak[lane] = delta

        if self.hand_mode == "both":
            _add(right_det, right_vals, 0)
            _add(left_det, left_vals, n)
        elif self.hand_mode == "left":
            _add(left_det, left_vals, 0)
        else:  # "right" or a legacy single-hand mode
            _add(right_det, right_vals, 0)

    def _open_force_window(self, t_perf: float,
                            trial_id: int | None = None) -> None:
        """Start a fresh miss-force window at the go stimulus. Clears the
        previous trial's peaks and arms _feed_detectors to accumulate for
        _force_window_ms milliseconds, or until the current mode's own
        timeout (plus any post-timeout hold, e.g. chords' hold_s) if that
        is longer. Without this, a mode whose timeout allows a slower-
        but-still-valid press (chords.timeout_s = 3.0s against the
        1.0s default window) would close the window before a legitimate
        late press or its concurrent enslaving leak ever registered,
        making a partial-capture trial read as textbook-clean.
        `trial_id` tags the window so the rhythm path (where notes can
        overlap in flight) only banks a miss against the window that
        actually belongs to that note."""
        window_ms = self._force_window_ms
        mode_timeout_s = getattr(getattr(self, "mode", None),
                                  "current_timeout_s", None)
        if mode_timeout_s is not None:
            hold_s = float(getattr(self.mode, "hold_s", 0.0) or 0.0)
            window_ms = max(window_ms,
                             (float(mode_timeout_s) + hold_s) * 1000.0)
        self._force_window_start = t_perf
        self._force_window_end = t_perf + window_ms / 1000.0
        self._force_window_peak = {}
        self._force_window_saw_samples = False
        self._force_window_trial_id = trial_id

    def _close_force_window(self, was_miss: bool
                             ) -> tuple[float | None, dict[int, float]]:
        """Finish the current trial's window. On a miss, add the summed
        per-finger peak to the running total so the Results screen can
        report it. Returns (sum, per-lane peaks) for the trial CSV row;
        sum is None when no FSR samples reached the window (keyboard
        mode), so the CSV cell stays empty rather than lying with a 0.
        Then disarms the window until the next stim."""
        peaks = dict(self._force_window_peak)
        saw = self._force_window_saw_samples
        window_sum: float | None = sum(peaks.values()) if saw else None
        if was_miss and self._force_window_start is not None:
            self._miss_force_total += sum(peaks.values())
            self._miss_force_count += 1
        self._force_window_start = None
        self._force_window_end = None
        self._force_window_peak = {}
        self._force_window_saw_samples = False
        self._force_window_trial_id = None
        return window_sum, peaks

    @staticmethod
    def _format_force_window(window_sum: float | None,
                              peaks: dict[int, float]) -> tuple[str, str]:
        """CSV cells for the force-window columns: ("", "") when no data
        reached the window, else the sum plus a "lane:peak;..." breakdown
        (1-indexed lanes, only fingers that rose above baseline)."""
        if window_sum is None:
            return "", ""
        peaks_str = ";".join(
            f"{lane + 1}:{val:.3f}"
            for lane, val in sorted(peaks.items()) if val > 0.0)
        return f"{window_sum:.3f}", peaks_str

    def _ensure_metric_state(self) -> None:
        """Backfill miss-force + loud-trial state for engines built via
        __new__ in tests (which skip __init__). Mirrors the hasattr guards
        the per-lane logging already uses in log_trial."""
        if not hasattr(self, "_force_window_ms"):
            self._force_window_ms = 1000.0
        if not hasattr(self, "_force_window_start"):
            self._force_window_start = None
        if not hasattr(self, "_force_window_end"):
            self._force_window_end = None
        if not hasattr(self, "_force_window_peak"):
            self._force_window_peak = {}
        if not hasattr(self, "_miss_force_total"):
            self._miss_force_total = 0.0
        if not hasattr(self, "_miss_force_count"):
            self._miss_force_count = 0
        if not hasattr(self, "_loud_trial_fraction"):
            self._loud_trial_fraction = 0.0
        if not hasattr(self, "_loud_trial_boost"):
            self._loud_trial_boost = 1.0
        if not hasattr(self, "_trials_fired"):
            self._trials_fired = 0
        if not hasattr(self, "_loud_trials_by_id"):
            self._loud_trials_by_id = {}
        if not hasattr(self, "_block_loud_trials"):
            self._block_loud_trials = 0
        if not hasattr(self, "_last_stim_timeout_ms"):
            self._last_stim_timeout_ms = None
        if not hasattr(self, "_last_stim_bpm"):
            self._last_stim_bpm = None
        if not hasattr(self, "_last_stim_in_recovery"):
            self._last_stim_in_recovery = None
        if not hasattr(self, "_force_window_saw_samples"):
            self._force_window_saw_samples = False
        if not hasattr(self, "_force_window_trial_id"):
            self._force_window_trial_id = None
        if not hasattr(self, "_last_stim_delivered"):
            self._last_stim_delivered = None
        if not hasattr(self, "_block_stim_failures"):
            self._block_stim_failures = 0
        if not hasattr(self, "_lead_stim_delivered"):
            self._lead_stim_delivered = {}
        # Placeholders only: on_stim_multi stamps the real cue state on
        # every trial before any row is written.
        if not hasattr(self, "_last_cue_code"):
            self._last_cue_code = self.cue_settings().code
        if not hasattr(self, "_last_target_shown"):
            self._last_target_shown = bool(self.cue_settings().show_target)
        if not hasattr(self, "_block_pause_count"):
            self._block_pause_count = 0
        if not hasattr(self, "_block_paused_s"):
            self._block_paused_s = 0.0
        if not hasattr(self, "_motor_queue"):
            self._motor_queue = []
        if not hasattr(self, "_after_cue_until"):
            self._after_cue_until = None
        if not hasattr(self, "_motor_stop_at"):
            self._motor_stop_at = None
        if not hasattr(self, "_pulse_stops"):
            self._pulse_stops = {}

    def _is_loud_trial(self, trial_number: int) -> bool:
        """True if this 1-indexed trial should play louder. Loud trials
        are spread evenly at the configured fraction (0.10 = about 1 in
        10). Deterministic so the loud count is exact and the spacing
        uniform rather than clustered: trial n is loud when the running
        count of loud trials (floor(n x fraction)) ticks up from n-1."""
        frac = self._loud_trial_fraction
        if frac <= 0.0 or trial_number < 1:
            return False
        return int(trial_number * frac) > int((trial_number - 1) * frac)

    def _all_rts(self) -> list[float]:
        """Flatten the per-lane reaction-time lists into one list across
        all fingers. getattr-guarded so a __new__-built engine in tests
        doesn't blow up. Used by the Results screen for the overall
        average + best-press cards."""
        out: list[float] = []
        for vals in (getattr(self, "_per_lane_rts", {}) or {}).values():
            out.extend(vals)
        return out

    def overall_mean_rt(self) -> float:
        """Mean reaction time (ms) across every logged press this block,
        or 0.0 if none. In rhythm mode the per-lane lists hold signed
        beat offsets, so the absolute value is used there (mean distance
        off the beat, not a net early/late bias that cancels out)."""
        rts = self._all_rts()
        if not rts:
            return 0.0
        if getattr(self, "current_block", None) == "rhythm":
            rts = [abs(x) for x in rts]
        return sum(rts) / len(rts)

    def overall_best_rt(self) -> float:
        """The patient's best single press this block (ms), or 0.0 if
        none. In a cadence mode that's the fastest reaction; in rhythm
        it's the press landing tightest to the beat (smallest absolute
        offset). Shown game-style as a personal best."""
        rts = self._all_rts()
        if not rts:
            return 0.0
        if getattr(self, "current_block", None) == "rhythm":
            return min(abs(x) for x in rts)
        return min(rts)

    # ---- main loop ---------------------------------------------------------
    def run(self) -> int:
        try:
            pygame.init()
        except pygame.error as e:
            log.error("pygame.init failed: %s", e)
            return 3
        # pygame.init usually pulls in the font module, but on some odd
        # configs (stripped pygame-ce builds, headless CI) it doesn't, so
        # we call it explicitly and treat any pygame.error here as a fatal
        # startup problem rather than letting the screen-render crash later.
        try:
            pygame.font.init()
        except (pygame.error, NotImplementedError) as e:
            log.error("pygame.font failed to init: %s. "
                       "Install pygame-ce on Py 3.14.", e)
            pygame.quit()
            return 3
        # Boot fullscreen by default (the app runs as a kiosk-style
        # clinical tool). F10 toggles to a windowed view at runtime.
        self._fullscreen = bool(self.cfg.get("ui.fullscreen", True))
        screen = self._open_display(self._fullscreen)
        if screen is None:
            # Most common cause: no display available (headless / SSH session
            # without X). _open_display already logged the detail.
            pygame.quit()
            return 4
        self._screen = screen
        pygame.display.set_caption("Finger Rehab")
        # Window / dock icon. resolve_path routes into the PyInstaller
        # bundle when frozen. Purely cosmetic, so any failure (missing
        # file, headless SDL) is ignored.
        try:
            icon_path = self.cfg.resolve_path("assets/icons/app_icon_256.png")
            if Path(icon_path).exists():
                pygame.display.set_icon(pygame.image.load(str(icon_path)))
        except Exception as e:
            log.debug("window icon skipped: %s", e)
        clock = pygame.time.Clock()
        # Initialise self.audio BEFORE any startup step that could raise.
        # Without this, if _build_screens / show_title / source.start raised
        # below, the finally block's `if self.audio:` check would
        # AttributeError because self.audio was never assigned, masking the
        # original startup failure with a confusing secondary error.
        self.audio = None
        try:
            # _build_screens, show_title, source.start and _build_audio used
            # to live outside this try/finally. If any of them raised (e.g.
            # a missing font during ScreenInit, a port that vanished between
            # discover and open, a borked audio device), pygame would stay
            # initialised, the source could be left half-started, and we'd
            # leak handles back to the user's OS. Putting them inside the
            # try means the finally always tears everything back down.
            self._screens = self._build_screens()
            # Reuse the calibration taken last time so the device
            # behaves the same across restarts.
            try:
                self.load_saved_calibration()
            except Exception as e:
                log.warning("could not load saved calibration: %s", e)
            if self.eeg_needs_port():
                # Lab mode and the box did not open. The picker comes
                # first and the hand boards wait for it.
                self.show_eeg_port()
            else:
                self.show_title()
                self._start_hand_source()
            self.audio = self._build_audio()
            # No session marker here. 240 rides the login
            # (begin_session) and 241 the session end, so the EEG
            # record brackets the participant's games, not the app
            # process sitting on the login screen.
            last = time.perf_counter()
            while self.running:
                now = time.perf_counter()
                dt = now - last
                last = now
                # Cap dt so an alt-tab stall doesn't burst-fire timeouts on resume.
                if dt > 0.1:
                    dt = 0.1

                # The end-game chip times out on the wall clock here,
                # not in update(): update() is skipped while paused and
                # the chip only ever exists over a paused block.
                self._tick_exit_chip(now)
                # A board plugged in at any screen joins here. Reads a
                # counter the watcher thread publishes, so a frame with
                # no port change costs two attribute reads.
                self.maybe_autoconnect()

                if self.paused:
                    # Drain and discard samples so the queue doesn't pile up
                    # during a long pause (otherwise on resume we'd flood
                    # the detectors with stale data).
                    while self.source.get_sample(timeout=0) is not None:
                        pass
                else:
                    self._pump_source()
                # Buzzer cue repeat-pulses. Cheap no-op when nothing is
                # queued; runs outside the paused branch so a cue can't
                # keep firing while the block is frozen.
                self._drain_motor_queue()

                # Global events (Esc, P, F2, QUIT) always go through. Screen-
                # specific events (button clicks, key presses for lanes) are
                # gated on paused so the pause overlay truly blocks input.
                for e in pygame.event.get():
                    # The window may be larger than the logical surface
                    # (supersampling), so rewrite mouse positions into
                    # logical space before any screen hit-tests them.
                    if e.type in (pygame.MOUSEMOTION, pygame.MOUSEBUTTONDOWN,
                                  pygame.MOUSEBUTTONUP) and hasattr(e, "pos"):
                        e.dict["pos"] = self._to_logical(e.pos)
                    # The exit dialog is modal, and the end-game chip
                    # owns every event while it is up. Note whether
                    # either was up BEFORE the global handler runs: the
                    # Esc (or the any-key dismiss) that raises or
                    # clears them must not also leak into the screen
                    # underneath on the same frame.
                    exit_dialog_had_event = self._exit_confirm is not None
                    exit_chip_had_event = self._exit_chip_until is not None
                    # A Space or a click the skip took must not also
                    # reach the mode underneath as game input.
                    self._event_consumed = False
                    self._handle_global_event(e)
                    if self._event_consumed:
                        continue
                    if exit_dialog_had_event or self._exit_confirm is not None:
                        if self._exit_confirm is not None:
                            self._exit_confirm.handle_event(e)
                    elif exit_chip_had_event or \
                            self._exit_chip_until is not None:
                        # Chip events are already fully handled in the
                        # global handler (second Esc ended the game,
                        # any other key or click dismissed and
                        # resumed). The dismissing key must not double
                        # as a game input.
                        pass
                    elif self.screen_obj and not self.paused:
                        self.screen_obj.handle_event(e)
                    elif self.screen_obj and self.paused:
                        # Still let buttons on pause-friendly screens (results,
                        # menus) work. Only block the screens a block runs on,
                        # and read that off the same predicate the pause key
                        # and the Esc guard use: the list written out by hand
                        # here missed the three force modes, so a press during
                        # a pause still reached those modes' screens.
                        if not self._on_block_screen():
                            self.screen_obj.handle_event(e)

                # Menu playlist, every frame including paused ones: a
                # pause only exists over a block, where the player is
                # silent anyway, and skipping it here could park a
                # fade-out half-finished for the whole pause.
                self._tick_menu_music()
                self._tick_block_music()
                if not self.paused:
                    if self.audio:
                        self.audio.tick()
                    # Delayed feedback (lab style) is spawned here so
                    # the glyph lands on this frame's flip and the
                    # 140/141 marker goes out with it.
                    self._drain_feedback()
                    if self.screen_obj:
                        self.screen_obj.update(dt)
                if self.screen_obj:
                    # Draw always so the pause overlay shows. Read the
                    # surface off self each frame so an F10 fullscreen
                    # toggle (which re-opens the display) takes effect
                    # without a stale surface reference.
                    self.screen_obj.draw(self._screen)
                # Sensor-loss banner over any live block screen. The
                # per-frame check already logs the drop; this is the
                # therapist-facing half, without which the patient
                # just looks unable to press anything.
                self._draw_connection_banner(self._screen)
                # Board-joined line, under everything else on the frame.
                self._draw_autoconnect_note(self._screen)
                if self._exit_confirm is not None:
                    # Exit dialog over the frozen play field. Screens
                    # skip their own PAUSED overlay while it is up (see
                    # exit_overlay_active) so the dialog's dim is the
                    # only layer between card and lanes.
                    self._exit_confirm.draw(self._screen)
                if self._exit_chip_until is not None:
                    # End-game chip over the frozen play field. Same
                    # overlay rule: the chip is the only message on
                    # the frame, no PAUSED banner stacked under it.
                    self._draw_exit_chip(self._screen)
                self._draw_hud(self._screen, clock)
                # Scale the logical surface up onto the window and flip.
                self._present()
                # The flip clock: when this frame reached the screen,
                # and the running frame period. The SRT schedules its
                # flash on these, as the lab's script counted frames.
                t_flip = time.perf_counter()
                self._note_flip(t_flip)
                # Stimulus markers ride the frame's own flip: armed in
                # on_stim_multi, wired here so the byte follows the
                # photons, not the update order. tick() then runs the
                # pulse-and-gap protocol (reset after pulse_ms, release
                # one queued marker per gap).
                self._flush_eeg_stim(t_flip)
                self.markers.tick()
                clock.tick(120)
            return 0
        except KeyboardInterrupt:
            log.info("Interrupted by user (Ctrl+C)")
            return 130
        finally:
            # If we exited the loop while a block was running (Ctrl+C, window
            # close, crash), still save partial metadata so the data isn't lost.
            try:
                self._abandon_if_in_block()
            except Exception as e:
                log.warning("abandon-on-exit: %s", e)
            try:
                self.stop_port_watch()
            except Exception as e:
                log.warning("port watch stop: %s", e)
            try:
                self.source.stop()
            except Exception as e:
                log.warning("source.stop: %s", e)
            if self.audio:
                try:
                    self.audio.shutdown()
                except Exception as e:
                    log.warning("audio.shutdown: %s", e)
            try:
                self._eeg_shutdown()
            except Exception as e:
                log.warning("eeg shutdown: %s", e)
            try:
                self._close_loggers()
            except Exception as e:
                log.warning("close loggers: %s", e)
            try:
                pygame.quit()
            except Exception as e:
                log.warning("pygame.quit: %s", e)

    def request_quit(self) -> None:
        self.running = False

    # ---- pause / resume ----------------------------------------------------
    def _pause_now(self) -> None:
        """Freeze the active block. Drops queued presses, stops audio,
        remembers the song state so we can resume in the right place."""
        if self.paused:
            return
        self.paused = True
        self._pause_started_at = time.perf_counter()
        # Remember where the song was up to (only meaningful for rhythm mode).
        if self.audio and self.audio.is_playing:
            self._paused_song_path = getattr(self.audio, "_song_path", None)
            self._paused_song_time = self.audio.song_time()
        else:
            self._paused_song_path = None
            self._paused_song_time = 0.0
        # Tell the mode it's been paused. Rhythm mode uses this to snapshot
        # its song clock so the falling notes freeze on screen.
        if self.mode and hasattr(self.mode, "on_pause"):
            try:
                self.mode.on_pause()
            except Exception as e:
                log.warning("mode.on_pause failed: %s", e)
        if self.audio:
            self.audio.stop()
        # Drop any presses the mode queued up just before pause so we don't
        # process them on resume.
        if self.mode and hasattr(self.mode, "_presses"):
            self.mode._presses.clear()
        self.stop_all_motors()
        # Record the pause. Without it a long break mid-block is
        # invisible in the data: block duration looks inflated and
        # reaction times either side are not comparable.
        if self.raw_logger:
            self.raw_logger.queue_event("pause", detail=self.current_block,
                                         hand=self.hand_mode)
        # EEG pause marker: any epoch spanning a pause must be
        # rejected, and without the code the EEG record cannot know a
        # pause happened.
        self._eeg_send(eeg_trigger.CODES["pause"])
        self._block_pause_count += 1
        log.info("Block paused")

    def _resume_now(self) -> None:
        if not self.paused or self._pause_started_at is None:
            self.paused = False
            return
        pause_dur = time.perf_counter() - self._pause_started_at
        if self.raw_logger:
            self.raw_logger.queue_event(
                "resume", detail=f"paused_s={pause_dur:.3f}",
                hand=self.hand_mode)
        self._eeg_send(eeg_trigger.CODES["resume"])
        self._block_paused_s += pause_dur
        # An armed skippable wait carries an absolute deadline like the
        # mode's own timers, so it shifts with them: a rest paused
        # halfway must come back with the same seconds left on it, not
        # with the pause counted as rest. Shifted BEFORE on_resume: a
        # mode that restarts its trial there (Force Pilot, Buzz Hunt,
        # Syllables) arms a fresh wait from the current clock, and
        # shifting after that pushed the fresh card out by the whole
        # pause, so a skip on it booked the pause as skipped rest.
        if self.mode and hasattr(self.mode, "shift_wait"):
            try:
                self.mode.shift_wait(pause_dur)
            except Exception as e:
                log.warning("mode.shift_wait failed: %s", e)
        # Tell the mode to shift any in-flight timestamps forward so the
        # active trial doesn't instantly time out and the next-trigger
        # interval doesn't think it's overdue by an entire pause.
        if self.mode and hasattr(self.mode, "on_resume"):
            try:
                self.mode.on_resume(pause_dur)
            except Exception as e:
                log.warning("mode.on_resume failed: %s", e)
        # The engine's own per-trial force window must shift with the
        # mode's deadlines. Left at its original absolute end, every
        # press and leak after the resume fell OUTSIDE the window, so a
        # paused chords trial could classify 'hit' with full quiet
        # points on no force evidence and its probe silently dropped
        # out of the enslaving matrix.
        if getattr(self, "_force_window_start", None) is not None:
            self._force_window_start += pause_dur
        if getattr(self, "_force_window_end", None) is not None:
            self._force_window_end += pause_dur
        # Rhythm mode: try to resume the song roughly where we paused so the
        # visuals stay in sync. play_song(start_s=...) uses pygame's seek
        # which works for OGG/WAV; for MP3 it usually still works but may
        # snap to the nearest frame. Gated on the mode having actually
        # started audio before the pause: pausing during the countdown /
        # pre-song lead (before RhythmMode.update ever calls play_song)
        # used to fall back to `bm.song` with resume_at=0.0 here, playing
        # the track from 0 -- then the mode's own update() started it
        # AGAIN from 0 once song_time crossed pre_song_lead_s, so the
        # patient heard the track begin, cut, and restart. Skip resuming
        # audio here when the mode hasn't started it yet; the mode's own
        # update() will start it at the right moment as normal.
        if (self.audio and self.screen_obj is self._screens.get("rhythm")
                and getattr(self.mode, "_audio_started", False)):
            bm = getattr(self.mode, "beatmap", None)
            resume_at = self._paused_song_time
            song = self._paused_song_path or (bm.song if bm else None)
            # start_metronome resets the click phase, so a bare restart
            # here left the clicks up to half a period off the note
            # grid for the rest of the block (measured -143 ms constant
            # click-vs-note error after a 0.37 s pause at 120 bpm).
            # Phase-align: first click lands on the next note's grid
            # position. mode.on_resume already ran, so song_time is
            # live again.
            first_click = self._metronome_phase_after_resume(bm)
            if song:
                if not self.audio.play_song(song, start_s=resume_at):
                    if bm:
                        self.audio.start_metronome(
                            bm.bpm, first_click_in_s=first_click)
            elif bm:
                self.audio.start_metronome(
                    bm.bpm, first_click_in_s=first_click)
        self.paused = False
        self._pause_started_at = None
        log.info("Block resumed after %.2fs", pause_dur)

    def _metronome_phase_after_resume(self, bm) -> float | None:
        """Seconds from now until the click that lines up with the note
        grid, folded into one metronome period so the click stays
        steady even across a chart gap. None (caller falls back to one
        full period) when the mode or grid cannot answer."""
        mode = self.mode
        if mode is None or bm is None:
            return None
        try:
            period = 60.0 / max(float(bm.bpm), 1.0)
            now_song = float(mode.song_time)
            next_t = min((float(s.note.t)
                          for s in mode.scheduler.scheduled
                          if float(s.note.t) > now_song),
                         default=None)
        except (TypeError, ValueError, AttributeError):
            return None
        if next_t is None:
            return None
        first = (next_t - now_song) % period
        if first < 0.01:
            first += period
        return first

    # ---- EEG marker plumbing -----------------------------------------------
    def eeg_wrong_press(self, presses) -> None:
        """Mark a wrong finger the moment it lands.

        The modes that keep a trial open after a wrong press (classic,
        adaptive, mirror, pattern, chords, syllables: the cue stays lit
        until the right finger or the deadline) used to send the wrong
        byte only when the trial closed, up to the deadline later. The
        row in raw.csv kept the press time, but the byte in the EEG
        recording sat hundreds of ms after the error, and the ERN is
        locked to the error itself. Now the mode calls this right after
        appending to its incorrect_presses list; the first wrong press
        of a trial is the one that counts, as before, and log_trial
        does not send it again.
        """
        if not presses or len(presses) != 1:
            return
        lane, t_perf = presses[0]
        code = eeg_trigger.response_code("wrong", lane)
        if code is None:
            return
        sent = getattr(self, "_eeg_wrong_sent", None)
        if not isinstance(sent, set):
            sent = self._eeg_wrong_sent = set()
        sent.add((int(lane), float(t_perf)))
        self._eeg_send(code, lane=lane, t_event=t_perf)

    def eeg_hand_press(self, trial_id, lane: int, t_perf: float) -> None:
        """Mirror: one hand's right finger, marked when it lands.

        Mirror used to send both hands' bytes when the pair closed, so
        the first hand's byte trailed its press by up to the synchrony
        window, and mirror is the LRP mode: the analysis is locked to
        exactly those presses. log_trial skips a hand already sent.
        """
        code = eeg_trigger.response_code("correct", lane)
        if code is None:
            return
        sent = getattr(self, "_eeg_hand_sent", None)
        if not isinstance(sent, set):
            sent = self._eeg_hand_sent = set()
        sent.add((trial_id, int(lane)))
        self._eeg_send(code, lane=lane, t_event=t_perf)

    def _eeg_hand_already_sent(self, trial_id, lane) -> bool:
        sent = getattr(self, "_eeg_hand_sent", None)
        return isinstance(sent, set) and (trial_id, int(lane)) in sent

    def _eeg_wrong_already_sent(self, lane, t_perf) -> bool:
        sent = getattr(self, "_eeg_wrong_sent", None)
        return isinstance(sent, set) and (int(lane), float(t_perf)) in sent

    def _eeg_send(self, code: int | None, lane: int | None = None,
                  t_event: float | None = None) -> None:
        """One guarded doorway to the MarkerWriter. getattr-guarded so
        engines built via __new__ in tests can hit any call site
        without owning a writer; None codes (an unknown mode name in
        block_code) are swallowed rather than sent as a wrong byte."""
        markers = getattr(self, "markers", None)
        if markers is None or code is None or not markers.active:
            return
        markers.send(int(code), lane=lane, t_event=t_event)

    def _on_eeg_emission(self, rec) -> None:
        """Log one marker emission next to the sample stream. Every
        emission attempt lands as an "eeg" event row in raw.csv with
        the intended-event time AND the actual wire time, sharing the
        t_perf clock with the 200 Hz samples; that pair is what lets
        offline epoching correct a queued or failed marker. Outside a
        block there is no raw.csv, so session-level markers (240/241)
        go to the app log instead."""
        detail = eeg_trigger.format_detail(rec)
        raw = getattr(self, "raw_logger", None)
        if raw is not None:
            raw.queue_event("eeg", lane=rec.lane, t_perf=rec.t_event,
                            detail=detail,
                            hand=getattr(self, "hand_mode", "right"))
        else:
            log.info("eeg marker outside block: %s", detail)

    def _export_mode_files(self) -> None:
        """A mode's own files beside trials.csv, when it writes any:
        the SRT's copies of the lab script's three CSVs. Runs on the
        abandon path too, so a cut-short session keeps what it
        collected in the format the lab reads."""
        export = getattr(getattr(self, "mode", None), "export_files", None)
        paths = getattr(self, "session_paths", None)
        if not callable(export) or paths is None:
            return
        try:
            written = export(paths.root)
            for path in written or []:
                log.info("Wrote %s", path)
        except Exception as e:
            log.warning("mode export failed: %s", e)

    def _export_eeg_events(self) -> None:
        """Write events.tsv, events.json and markers_codes.csv beside
        trials.csv once the loggers have closed, for EEG blocks only
        (the dummy backend counts, so a box-less block still exports
        and the notebook can be checked without an amplifier). Built
        from raw.csv, so the file and the wire record cannot
        disagree; export_events() rebuilds it for any old folder."""
        markers = getattr(self, "markers", None)
        paths = getattr(self, "session_paths", None)
        if markers is None or not markers.active or paths is None:
            return
        try:
            rate = self.cfg.get("eeg.amplifier_rate_hz", None)
            eeg_trigger.export_events(Path(paths.root), sample_rate_hz=rate)
        except Exception as e:
            log.warning("EEG events export failed: %s", e)

    def _flush_eeg_stim(self, t_flip: float | None = None) -> None:
        """Wire the stimulus markers armed this frame. Called by the
        frame loop immediately after _present()'s flip, before
        anything else, so t_event is the flip return: the closest
        software timestamp to photons. Serial path adds ~1-2 ms; the
        monitor's own lag is a constant the photodiode run measures.
        The loop passes the flip time it recorded, so the byte and the
        flip clock the SRT reads share one timestamp."""
        pending = getattr(self, "_pending_eeg_stim", None)
        if not pending:
            return
        now = time.perf_counter() if t_flip is None else float(t_flip)
        for code, lane in pending:
            self._eeg_send(code, lane=lane, t_event=now)
        pending.clear()

    def eeg_session_start(self) -> None:
        """Session-start marker (240): one login, many games, one
        240/241 pair bracketing them all. Sent as the login session's
        first game starts (_begin_block), not at the login itself: the
        menu shows the recording's file name only once the participant
        is logged in, and the researcher starts ActiView after reading
        it, so a 240 sent at login would land before the recording.
        Factored out so the contract test can pin the sequence without
        driving the whole login flow."""
        self._eeg_session_pending = False
        self._eeg_send(eeg_trigger.CODES["session_start"])
        self._eeg_session_open = True

    # ---- the EEG recording's file -----------------------------------------
    # ActiView writes the BDF; the game only says what to call it and
    # where to put it, so one folder carries a lab day home: the game's
    # own folders and the recordings side by side in sessions/.
    EEG_RECORDING_SUFFIX = ".bdf"

    def eeg_recording_dir(self) -> Path:
        """sessions/eeg/ beside the game's own session folders."""
        root = self.cfg.resolve_path(
            self.cfg.get("session.data_dir", "sessions"))
        return Path(root) / "eeg"

    @staticmethod
    def _file_safe(text: str) -> str:
        out = "".join(c if (c.isalnum() or c in "-_") else "_"
                      for c in str(text or "").strip())
        return out.strip("_") or "NA"

    def _plan_eeg_recording(self) -> None:
        """At login, in the EEG build: the name ActiView's file should
        get. Participant and date, then _2, _3 for a second login the
        same day, so no recording is ever told to overwrite another."""
        self.eeg_recording = None
        self._eeg_recording_checked = (0.0, False)
        markers = getattr(self, "markers", None)
        if markers is None or not markers.enabled:
            return
        folder = self.eeg_recording_dir()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.warning("Could not make the EEG recording folder %s: %s",
                        folder, e)
        base = (f"{self._file_safe(self.session.participant)}_"
                f"{time.strftime('%Y-%m-%d')}")
        name, n = base, 2
        while self._recording_exists(folder, name):
            name, n = f"{base}_{n}", n + 1
        self.eeg_recording = name
        log.info("EEG recording for this session: %s%s in %s", name,
                 self.EEG_RECORDING_SUFFIX, folder)

    def _recording_exists(self, folder: Path, stem: str) -> bool:
        want = (stem + self.EEG_RECORDING_SUFFIX).lower()
        try:
            return any(p.name.lower() == want for p in folder.iterdir())
        except OSError:
            return False

    def eeg_recording_status(self) -> tuple[str | None, bool]:
        """(file name, whether it is in the folder yet). Looked up at
        most once a second: the menu asks every frame."""
        name = getattr(self, "eeg_recording", None)
        if not name:
            return None, False
        checked_at, found = getattr(self, "_eeg_recording_checked",
                                    (0.0, False))
        now = time.monotonic()
        if now - checked_at >= 1.0:
            found = self._recording_exists(self.eeg_recording_dir(), name)
            self._eeg_recording_checked = (now, found)
        return name + self.EEG_RECORDING_SUFFIX, found

    def eeg_session_end(self) -> None:
        """Session-end marker (241), at most once per 240. The open
        flag guards the pair: a session ended on game select must not
        fire a second 241 when the app later closes. Drains briefly so
        the byte reaches the wire before any port close."""
        if not getattr(self, "_eeg_session_open", False):
            return
        self._eeg_session_open = False
        self._eeg_send(eeg_trigger.CODES["session_end"])
        markers = getattr(self, "markers", None)
        if markers is not None and markers.active:
            markers.drain(0.25)

    def _eeg_shutdown(self) -> None:
        """Close the marker channel: session-end marker if a session
        is still open (an app quit mid-session), then reset the line
        and free the port. Runs in run()'s finally so every exit path
        (Esc, crash, Ctrl+C) leaves the trigger lines at 0 instead of
        latched on the last code."""
        markers = getattr(self, "markers", None)
        if markers is None or not markers.active:
            return
        self.eeg_session_end()
        markers.drain(0.1)
        markers.close()

    def _build_screens(self) -> dict:
        from ..ui.screens import (
            DiagnosticsScreen, TitleScreen, SetupScreen, GameplayScreen,
            RhythmScreen, RhythmSetupScreen, ResultsScreen,
            ModeSelectScreen,
        )
        from ..ui.buzz_hunt_screen import BuzzHuntScreen
        from ..ui.calibration_screen import CalibrationScreen
        from ..ui.eeg_port_screen import EegPortScreen
        from ..ui.hand_choice_screen import HandChoiceScreen
        from ..ui.force_pilot_screen import ForcePilotScreen
        from ..ui.quick_calibration_screen import QuickCalibrationScreen
        from ..ui.srt_screen import SRTScreen
        from ..ui.srt_setup_screen import SRTSetupScreen
        from ..ui.syllables_screen import SyllablesScreen
        return {
            "title": TitleScreen(self),
            "mode_select": ModeSelectScreen(self),
            "setup": SetupScreen(self),
            "rhythm_setup": RhythmSetupScreen(self),
            "gameplay": GameplayScreen(self),
            "rhythm": RhythmScreen(self),
            "syllables": SyllablesScreen(self),
            "force_pilot": ForcePilotScreen(self),
            "buzz_hunt": BuzzHuntScreen(self),
            "srt": SRTScreen(self),
            "srt_setup": SRTSetupScreen(self),
            "results": ResultsScreen(self),
            "diagnostics": DiagnosticsScreen(self),
            "calibration": CalibrationScreen(self),
            "quick_cal": QuickCalibrationScreen(self),
            "eeg_port": EegPortScreen(self),
            "hand_choice": HandChoiceScreen(self),
        }

    def _build_audio(self) -> AudioEngine | None:
        if not self.cfg.get("audio.enabled", True):
            return None
        a = AudioEngine(
            master_volume=float(self.cfg.get("audio.master_volume", 0.8)),
            cue_volume=float(self.cfg.get("audio.cue_volume", 1.0)),
            feedback_volume=float(self.cfg.get("audio.feedback_volume", 1.0)),
        )
        a.init()
        return a

    def current_screen_key(self) -> str | None:
        """The _screens key of the screen showing now, or None for a
        screen built outside that dict (quick calibration rebuilds,
        test doubles)."""
        screens = getattr(self, "_screens", None) or {}
        for key, sc in screens.items():
            if sc is self.screen_obj:
                return key
        return None

    def _tick_menu_music(self) -> None:
        """One frame of the menu playlist. Runs every loop pass; the
        player's own gate keeps it silent everywhere but the menu
        screens and during any block, and the logged-in person's own
        mute (data/prefs.py) keeps it silent for them."""
        if self.audio is None:
            return
        if self.menu_music is None:
            from ..audio.menu_music import MenuMusicPlayer
            self.menu_music = MenuMusicPlayer(self.audio, self.cfg)
        # Silent while Settings measures the audio delay: the
        # microphone is listening for the game's own sounds.
        self.menu_music.update(self.current_screen_key(),
                               self.block_is_running(),
                               muted=(self.menu_music_muted()
                                      or getattr(self, "_measuring_audio",
                                                 False)))

    # ---- per-participant preferences -------------------------------------
    @property
    def participant_prefs(self):
        """The prefs store (data/prefs.py), built on first use from
        session.prefs_file. getattr-safe for a bare test engine."""
        prefs = getattr(self, "_participant_prefs", None)
        if prefs is None:
            from ..data.prefs import prefs_from_config
            prefs = prefs_from_config(self.cfg)
            self._participant_prefs = prefs
        return prefs

    def pref_identity(self) -> str:
        """Whose preferences apply right now: the logged-in
        participant, or before login whoever is typed into the login
        field (so an RA can set P03's mute while entering P03), or NA
        for a blank field. The same identity rule the session folders
        and the vs-last-time chip use."""
        from ..data.prefs import identity_key
        if getattr(self, "_session_active", False):
            return identity_key(self.session.participant)
        title = (getattr(self, "_screens", None) or {}).get("title")
        typed = getattr(title, "pending_identity", None)
        if callable(typed):
            return identity_key(typed())
        return identity_key(None)

    def menu_music_muted(self) -> bool:
        try:
            return self.participant_prefs.menu_muted(self.pref_identity())
        except Exception:
            return False

    def toggle_menu_music_mute(self) -> bool:
        """Flip the current identity's menu mute, save it, and make
        OFF heard now rather than a fade later. Returns the new
        muted state."""
        who = self.pref_identity()
        muted = not self.menu_music_muted()
        self.participant_prefs.set_menu_muted(who, muted)
        player = getattr(self, "menu_music", None)
        if muted and player is not None:
            player.stop_now()
        log.info("Menu music %s for %s", "muted" if muted else "on", who)
        return muted

    def _tick_block_music(self) -> None:
        """One frame of the Force Pilot background track
        (audio/block_music.py). The player's own gate keeps it to that
        one mode and off until the menu playlist has faded."""
        if self.audio is None or not hasattr(self.audio, "block_music_play"):
            return
        if getattr(self, "block_music", None) is None:
            from ..audio.block_music import BlockMusicPlayer
            self.block_music = BlockMusicPlayer(self.audio, self.cfg)
        menu = getattr(self, "menu_music", None)
        self.block_music.update(
            str(self.current_block or "") if self.block_is_running() else None,
            paused=bool(self.paused),
            menu_state=(menu.state if menu is not None else "idle"))
        # Name the track in the block's raw log each time one starts,
        # so a block's music is a recorded condition, not a guess.
        starts = getattr(self.block_music, "starts", 0)
        if starts != getattr(self, "_block_music_logged", 0):
            self._block_music_logged = starts
            track = getattr(self.block_music, "current_track", None)
            raw = getattr(self, "raw_logger", None)
            if raw is not None and track is not None:
                raw.queue_event("block_music",
                                detail=f"track={Path(str(track)).name}",
                                hand=getattr(self, "hand_mode", "right"))

    # Supersample factor for the on-screen window. The whole UI is drawn
    # to a fixed 1280x800 logical surface, then scaled up to the window
    # for display. On a Retina/HiDPI panel a 1280-wide image left to the
    # OS gets stretched with a cheap blur, which is what made text and
    # edges look soft and jagged. Drawing the window itself at SS x the
    # logical size and doing one high-quality smoothscale per frame gives
    # native-sharp pixels instead. Mouse events are translated back to
    # logical coordinates in _to_logical(), so no layout or hit-testing
    # math changes. 2 -> a 2560x1600 backing (crisp on any modern panel);
    # 1 disables supersampling for a low-power host.
    SUPERSAMPLE = 2

    def _open_display(self, fullscreen: bool):
        """Open the window and return the surface every screen draws to.

        Uses pygame.SCALED, which is the whole point. SDL then owns the
        scaling: the surface handed back is always the logical 1280x800
        whatever size the window is, SDL stretches it to fit, and SDL
        translates mouse events back into that same logical space before
        pygame ever sees them.

        This replaces a hand-written version of the same thing, and the
        hand-written one is why clicks landed off the buttons. It opened
        a window bigger than the desktop, so the OS quietly shrank it
        while pygame kept reporting the size that was asked for, then
        divided mouse positions by that wrong size. Getting the draw
        transform and the hit-test transform to agree by hand is a bug
        waiting to come back every time either side is touched. Letting
        SDL do both means they cannot disagree.

        Returns None if the window cannot be opened.
        """
        lw, lh = self.layout.width, self.layout.height
        flags = pygame.SCALED
        if fullscreen:
            flags |= pygame.FULLSCREEN
        # Whether flips wait for the refresh; the SRT records it (a
        # 60 Hz panel without vsync reads about 120 Hz, the loop's cap).
        self.vsync = True
        try:
            window = pygame.display.set_mode((lw, lh), flags, vsync=1)
        except pygame.error as e:
            log.warning("set_mode %s failed (%s); retrying without vsync",
                         "fullscreen" if fullscreen else "windowed", e)
            self.vsync = False
            try:
                window = pygame.display.set_mode((lw, lh), flags)
            except pygame.error as e2:
                log.warning("SCALED failed (%s); falling back to plain", e2)
                try:
                    window = pygame.display.set_mode(
                        (lw, lh), pygame.FULLSCREEN if fullscreen else 0)
                except pygame.error as e3:
                    log.error("Could not open the game window: %s", e3)
                    return None
        self._window = window
        # With SCALED the window surface IS the logical surface, so
        # there is nothing to blit between and nothing to convert.
        self._render_surf = window
        return window

    def _present(self) -> None:
        """Put the frame on screen.

        SCALED means the surface screens drew into is already the one
        SDL presents, so this is just the flip.
        """
        pygame.display.flip()

    def _note_flip(self, t: float) -> None:
        """Record a flip. frame_period_s is the median of the last 61
        flip gaps, so one dropped frame does not stretch it; it stays
        None until there are ten gaps to go on."""
        prev = getattr(self, "last_flip_t", None)
        self.last_flip_t = t
        if prev is None:
            return
        gap = t - prev
        if not 0.002 < gap < 0.1:
            return
        gaps = getattr(self, "_flip_gaps", None)
        if gaps is None:
            from collections import deque
            gaps = self._flip_gaps = deque(maxlen=61)
        gaps.append(gap)
        if len(gaps) >= 10:
            ordered = sorted(gaps)
            self.frame_period_s = ordered[len(ordered) // 2]

    def _to_logical(self, pos: tuple[int, int]) -> tuple[int, int]:
        """Mouse position in logical coordinates.

        SDL already did this under SCALED, so the position arrives
        correct and is passed straight through. The method stays because
        the event loop calls it and because the plain-window fallback
        above, taken only when SCALED will not open at all, renders at
        the logical size anyway.
        """
        return pos

    def _toggle_fullscreen(self) -> None:
        """F10: flip between fullscreen and a windowed view. The logical
        render size stays 1280x800 either way (SCALED upscales), so the
        layout never shifts. On failure the flag is rolled back so the
        stored state matches what's actually on screen."""
        target = not getattr(self, "_fullscreen", True)
        surf = self._open_display(target)
        if surf is not None:
            self._screen = surf
            self._fullscreen = target
            log.info("Display switched to %s",
                      "fullscreen" if target else "windowed")
        else:
            log.warning("Fullscreen toggle to %s failed; staying as-is",
                         "fullscreen" if target else "windowed")

    def _handle_global_event(self, e: pygame.event.Event) -> None:
        if e.type == pygame.QUIT:
            self._abandon_if_in_block()
            self.running = False
        elif e.type == getattr(pygame, "DROPFILE", -1):
            # Dragging a sequence file onto the window is the shortest
            # route in. Ignored while a block is running: swapping the
            # material out from under a take would ruin it, and a file
            # dropped by accident mid-session must cost nothing.
            self._handle_dropped_file(getattr(e, "file", ""))
        elif e.type == pygame.MOUSEBUTTONDOWN:
            # A click is game input: it dismisses the chip and resumes,
            # same promise as "press any key to keep playing".
            if self._exit_chip_until is not None:
                self._dismiss_exit_chip()
            elif e.button == 1 and self._skip_chip_hit(e.pos):
                # The chip is the mouse half of the skip; the rect it
                # was drawn at is the rect that answers, so what the
                # patient aims at is what they hit. Consumed only when
                # a wait really was cut short: a rect left over from
                # the last block screen must never swallow a click on
                # a menu button sitting at the same coordinates.
                if self.skip_current_wait():
                    self._event_consumed = True
        elif e.type == pygame.KEYDOWN:
            if e.key == pygame.K_ESCAPE:
                self._handle_escape()
            elif (e.key == pygame.K_SPACE and not self.paused
                    and self._exit_confirm is None
                    and self._on_block_screen()):
                # Space is the keyboard half of the skip. No keymap
                # binds it to a lane, so it cannot double as a press,
                # and it does nothing at all when no wait is running.
                if self.skip_current_wait():
                    self._event_consumed = True
            elif self._exit_chip_until is not None:
                # Any key except Esc keeps playing, exactly as the
                # chip says. Handled before the function keys so P or
                # F10 under the chip reads as "keep playing", not as a
                # second state change on the same key press.
                self._dismiss_exit_chip()
            elif e.key == pygame.K_F2:
                self._show_fps = not self._show_fps
            elif e.key == pygame.K_F3:
                # Pointer check. Draws a crosshair wherever the app
                # thinks the cursor is, and outlines whatever control is
                # under it. If the crosshair sits on the real pointer
                # and the outline lands on the button you are pointing
                # at, the coordinates are right. There is no other way
                # to be sure from inside the app, and this went wrong
                # once already.
                self._show_pointer = not getattr(self, "_show_pointer", False)
                log.info("Pointer check %s",
                          "on" if self._show_pointer else "off")
            elif e.key == pygame.K_F10:
                self._toggle_fullscreen()
            elif e.key == pygame.K_p:
                if self._exit_confirm is not None:
                    # The dialog owns the keyboard while it is up. A P
                    # falling through here would resume the block
                    # UNDER the card and let trials tick away unseen.
                    return
                # Same predicate Esc uses, not a second hand-written
                # list. The hand-written one named gameplay, rhythm and
                # syllables only, so P did nothing at all in Force
                # Pilot and Buzz Hunt: modes whose screens each draw a
                # PAUSED overlay the patient could never reach. Those
                # are also among the longest holds in the app, which is
                # exactly when someone needs to stop for a moment.
                if self._on_block_screen():
                    if not self.paused:
                        self._pause_now()
                    else:
                        self._resume_now()

    # Screens a live block runs on. Esc from any of these while the
    # block's loggers are open must ask before anything is abandoned:
    # one stray key press ending a patient's session is exactly the
    # accident the exit dialog exists to stop.
    _BLOCK_SCREEN_KEYS = ("gameplay", "rhythm", "syllables",
                          "force_pilot", "buzz_hunt", "srt")

    # How long the end-game chip stays up waiting for the second Esc.
    # Long enough to read one short line, short enough that a stray
    # Esc costs about two seconds of pause and nothing else.
    EXIT_CHIP_S = 2.0

    @property
    def exit_confirm_active(self) -> bool:
        """True while the End-session dialog is up. getattr so an
        engine built bare via __new__ in a test reads False."""
        return getattr(self, "_exit_confirm", None) is not None

    @property
    def exit_chip_active(self) -> bool:
        """True while the end-game Esc chip is up mid-block."""
        return getattr(self, "_exit_chip_until", None) is not None

    @property
    def exit_overlay_active(self) -> bool:
        """True while either exit guard (session dialog or end-game
        chip) is up. Screens read this to skip their own PAUSED
        overlay, so the guard is the only message on the frozen
        frame."""
        return self.exit_confirm_active or self.exit_chip_active

    def _on_block_screen(self) -> bool:
        return any(
            self.screen_obj is sc
            for sc in (self._screens.get(k)
                       for k in self._BLOCK_SCREEN_KEYS)
            if sc is not None)

    # ---- skipping an enforced wait -------------------------------------
    # Space, or a click on the chip the screens draw, cuts short
    # whatever the block is currently waiting through. Two things can
    # be waiting: the shared GET READY prep, which every block screen
    # runs and the engine owns, and the mode's own rest, break or
    # announce card, which the mode owns through the WaitSkip mixin.
    # The prep is checked first because while it is up the mode's
    # update is held back, so the mode cannot be waiting through
    # anything of its own yet.

    def _skip_chip_hit(self, pos) -> bool:
        """Whether a click landed on the skip chip. The rect comes
        from the draw pass, so it is exactly the pill the patient
        can see; None (nothing waiting, or nothing drawn yet this
        frame) never claims a click."""
        rect = getattr(self, "_skip_chip_rect", None)
        if rect is None or self.paused:
            return False
        if getattr(self, "_exit_confirm", None) is not None:
            return False
        if self._block_screen_obj() is None:
            # The rect is only meaningful over the screen that drew
            # it. Off a block screen it is stale.
            return False
        try:
            return bool(rect.collidepoint(pos))
        except (TypeError, AttributeError):
            return False

    def _block_screen_obj(self):
        """The live block screen, or None when a menu is showing.
        getattr for engines built bare in tests."""
        if not getattr(self, "_screens", None):
            return None
        return self.screen_obj if self._on_block_screen() else None

    def current_wait_view(self) -> dict | None:
        """What the block is waiting through right now, or None. The
        screens draw this; nothing else depends on it."""
        sc = self._block_screen_obj()
        if sc is None:
            return None
        remaining = 0.0
        fn = getattr(sc, "_countdown_remaining", None)
        if callable(fn):
            try:
                remaining = float(fn())
            except (TypeError, ValueError):
                remaining = 0.0
        if remaining > 0:
            from .rest_skip import LABELS
            try:
                total = float(self.cfg.get("game.start_countdown_s", 3.0))
            except (TypeError, ValueError):
                total = 3.0
            return {"kind": "prep", "label": LABELS["prep"],
                    "remaining": remaining, "total": total,
                    "protects": None, "show": True}
        view_fn = getattr(self.mode, "wait_view", None) if self.mode else None
        if callable(view_fn):
            try:
                return view_fn()
            except Exception:
                log.debug("mode wait_view failed", exc_info=True)
        return None

    def skip_current_wait(self) -> bool:
        """Cut the current wait short. False when nothing was waiting,
        so Space on a live trial is a no-op rather than a surprise."""
        sc = self._block_screen_obj()
        if sc is None:
            return False
        fn = getattr(sc, "_countdown_remaining", None)
        remaining = 0.0
        if callable(fn):
            try:
                remaining = float(fn())
            except (TypeError, ValueError):
                remaining = 0.0
        if remaining > 0:
            now = time.perf_counter()
            sc._countdown_until = now
            self._prep_skips = getattr(self, "_prep_skips", 0) + 1
            self._prep_skipped_s = (
                getattr(self, "_prep_skipped_s", 0.0) + remaining)
            events = getattr(self, "_prep_skip_events", None)
            if events is None:
                events = []
                self._prep_skip_events = events
            events.append({"kind": "prep",
                           "saved_s": round(remaining, 2),
                           "planned_s": round(remaining, 2),
                           "protects": None})
            if self.raw_logger:
                self.raw_logger.queue_event(
                    "rest_skipped",
                    detail=(f"kind=prep;saved_s={remaining:.2f};"
                            f"planned_s={remaining:.2f};protects="),
                    t_perf=now, hand=self.hand_mode)
            log.info("prep countdown skipped with %.1f s left", remaining)
            return True
        skip_fn = getattr(self.mode, "skip_wait", None) if self.mode else None
        if callable(skip_fn):
            try:
                return bool(skip_fn())
            except Exception:
                log.exception("mode skip_wait failed")
        return False

    def skipped_wait_summary(self) -> dict:
        """Merged prep and mode skip tallies for the block summary."""
        out = {
            "skipped_rests": 0,
            "skipped_rest_s": 0.0,
            "skipped_rest_kinds": {},
            "skipped_rest_events": [],
        }
        stats_fn = getattr(self.mode, "wait_skip_stats", None) if self.mode \
            else None
        if callable(stats_fn):
            try:
                out.update(stats_fn())
            except Exception:
                log.debug("mode wait_skip_stats failed", exc_info=True)
        prep_n = getattr(self, "_prep_skips", 0)
        if prep_n:
            out["skipped_rests"] = int(out.get("skipped_rests", 0)) + prep_n
            out["skipped_rest_s"] = round(
                float(out.get("skipped_rest_s", 0.0))
                + getattr(self, "_prep_skipped_s", 0.0), 2)
            kinds = dict(out.get("skipped_rest_kinds") or {})
            kinds["prep"] = kinds.get("prep", 0) + prep_n
            out["skipped_rest_kinds"] = kinds
            # The events list must agree with the tallies: an analyst
            # reading events alone was undercounting by every prep skip.
            events = list(out.get("skipped_rest_events") or [])
            events.extend(getattr(self, "_prep_skip_events", []) or
                          [{"kind": "prep", "saved_s": None,
                            "planned_s": None, "protects": None}] * prep_n)
            out["skipped_rest_events"] = events
        return out

    def _raise_exit_chip(self) -> None:
        """Esc landed mid-block: freeze play through the normal pause
        path and put the double-press chip on screen instead of
        acting. The block stays fully intact underneath (no trial
        ticks away; the pause tests set that convention). No modal
        and no mouse target: the second Esc is the confirmation."""
        if self._exit_chip_until is not None:
            return
        self._exit_chip_was_paused = self.paused
        if not self.paused:
            self._pause_now()
        self._exit_chip_until = time.perf_counter() + self.EXIT_CHIP_S

    def _dismiss_exit_chip(self) -> None:
        """Keep playing: any non-Esc key, a click, or the timeout.
        Resume through the normal pause path so in-flight trial
        timestamps shift forward. A block the player had ALREADY
        paused before the chip stays paused; their break is not the
        chip's to end."""
        if self._exit_chip_until is None:
            return
        self._exit_chip_until = None
        if not self._exit_chip_was_paused:
            self._resume_now()

    def _tick_exit_chip(self, now: float | None = None) -> None:
        """Expire the chip once its window has passed, resuming play
        exactly as an any-key dismiss would."""
        if self._exit_chip_until is None:
            return
        if (time.perf_counter() if now is None else now) \
                >= self._exit_chip_until:
            self._dismiss_exit_chip()

    def _end_game_now(self) -> None:
        """End game, deliberately chosen: the second Esc inside the
        chip's window. Close the chip's pause bookkeeping first
        (matched pause/resume pair in the raw CSV, paused seconds into
        the block summary), then reuse the one existing abandon path
        so every completed trial is on disk and the metadata marks the
        block cut short. Lands on game select, never the login screen:
        the session keeps going."""
        self._exit_chip_until = None
        if self.paused and self._pause_started_at is not None:
            pause_dur = time.perf_counter() - self._pause_started_at
            self._block_paused_s += pause_dur
            if self.raw_logger:
                self.raw_logger.queue_event(
                    "resume", detail=f"paused_s={pause_dur:.3f}",
                    hand=self.hand_mode)
        self.paused = False
        self._pause_started_at = None
        self._abandon_if_in_block()
        self.show_mode_select()

    def connection_alert(self) -> str | None:
        """One line describing a live sensor problem during a block,
        None when everything is fine (or the session is keyboard-only,
        or no block is running). Central because every block screen
        needs it and none of them had it: a drop mid-block used to be
        invisible on screen, so the patient's inability to register
        presses read as impairment until someone opened the app log."""
        if self.trial_logger is None:
            return None
        src = self.source
        if not getattr(src, "provides_samples", True):
            return None
        if not src.is_connected:
            return "SENSOR CONNECTION LOST: presses are not registering"
        down = sorted(getattr(self, "_hands_down", None) or set())
        if down:
            return (f"{' and '.join(h.upper() for h in down)} HAND "
                    f"SENSORS LOST: that hand cannot register presses")
        has_data = getattr(src, "has_recent_data", None)
        if callable(has_data) and not has_data(1.5):
            return "NO SENSOR DATA ARRIVING: check the connection"
        return None

    def _draw_connection_banner(self, surf) -> None:
        """Red banner, top centre, whenever connection_alert says
        something is wrong mid-block. Deliberately plain and steady:
        it must be legible to a therapist at a glance without
        distracting a patient with flashing."""
        msg = None
        try:
            msg = self.connection_alert()
        except Exception:
            return
        if not msg:
            return
        from ..ui.widgets import draw_text, FONT_BODY
        w, h = min(760, self.layout.width - 40), 44
        x = (self.layout.width - w) // 2
        y = 8
        rect = pygame.Rect(x, y, w, h)
        pygame.draw.rect(surf, self.theme.error, rect, border_radius=10)
        draw_text(surf, msg, (self.layout.width // 2, y + h // 2 - 9),
                  self.theme, self.layout, pt=FONT_BODY, centre=True,
                  colour=self.theme.background)

    # Top of the end-game chip card. Below the score readout on the
    # lane screens (the big number is centred at y=96 and its glyph
    # box reaches about 120) and below the trial counter row the four
    # full-screen modes put at y=34..90. At the old y=56 the card
    # covered the score outright: the patient's own running total
    # vanished behind the question asking whether to stop.
    EXIT_CHIP_TOP = 132

    def _draw_exit_chip(self, surf) -> None:
        """The chip itself: one small card, top centre, over the
        frozen play field. A thin bar under the text drains with the
        remaining window so the timeout is visible, and the running
        mode's accent tops the card so the chip visibly belongs to
        the game it interrupted.

        Deliberately NOT a dimmed modal: any key resumes, so the frame
        underneath stays exactly as the frozen screen drew it.
        """
        from ..ui.screens import ModeSelectScreen
        from ..ui.widgets import draw_text, FONT_BODY, FONT_SMALL
        accent = ModeSelectScreen.MODE_ACCENTS.get(
            str(self.current_block).lower(), self.theme.accent)
        w, h = 560, 96
        x = (self.layout.width - w) // 2
        y = self.EXIT_CHIP_TOP
        rect = pygame.Rect(x, y, w, h)
        pygame.draw.rect(surf, self.theme.background, rect,
                         border_radius=14)
        pygame.draw.rect(surf, accent, rect, width=2, border_radius=14)
        pygame.draw.rect(surf, accent,
                         pygame.Rect(x, y, w, 6),
                         border_radius=3)
        cx = self.layout.width // 2
        draw_text(surf, "Esc again to end this game",
                  (cx, y + 30), self.theme, self.layout,
                  pt=FONT_BODY + 2, centre=True)
        draw_text(surf, "press any key to keep playing",
                  (cx, y + 58), self.theme, self.layout,
                  pt=FONT_SMALL + 2, centre=True,
                  colour=self.theme.muted)
        if self._exit_chip_until is not None:
            frac = max(0.0, min(1.0, (self._exit_chip_until
                                      - time.perf_counter())
                                / self.EXIT_CHIP_S))
            bar_w = int((w - 48) * frac)
            pygame.draw.rect(
                surf, self.theme.muted,
                pygame.Rect(x + 24, y + h - 16, w - 48, 4),
                border_radius=2)
            if bar_w > 0:
                pygame.draw.rect(
                    surf, accent,
                    pygame.Rect(x + 24, y + h - 16, bar_w, 4),
                    border_radius=2)

    def _handle_escape(self) -> None:
        """Escape walks one level out of the session flow.

        - Esc on the login screen (title) -> quit the app
        - Esc on game select -> the End-session dialog, the one place
          the session-ending warning lives; confirm finalises the
          session and returns to the login screen for the next player
        - Esc on setup / rhythm-setup / results -> back to game select
          (the logged-in identity persists)
        - Esc during a game (any screen a block runs on) -> the light
          double-press guard. The first Esc pauses the block and shows
          the chip; a second Esc inside its window ends the game (all
          completed trials already on disk) and lands on game select,
          never the login screen. Any other input, or the timeout,
          keeps playing.
        """
        # Esc with a modal up backs OUT of it, never through it, for
        # the end-session question and the uncalibrated-hand one
        # alike. Confirming takes a click on the danger button or an
        # explicit keyboard move onto it plus Enter.
        if self._exit_confirm is not None:
            self._dismiss_session_end_confirm()
            return
        # A live block never ends on a single bare Esc.
        if self._on_block_screen() and self.session_paths is not None:
            if self._exit_chip_until is not None:
                self._end_game_now()
            else:
                self._raise_exit_chip()
            return
        title = self._screens.get("title")
        mode_select = self._screens.get("mode_select")
        # Whatever screen we're on, clear pause + stop audio first so we
        # never land somewhere with a stale "PAUSED" overlay or music
        # still playing into a menu.
        self.paused = False
        self._pause_started_at = None
        if self.audio:
            try:
                self.audio.stop()
            except Exception as e:
                log.warning("audio.stop on Esc: %s", e)
        rs = self._screens.get("rhythm_setup")
        if rs and hasattr(rs, "_stop_preview"):
            try:
                rs._stop_preview()
            except Exception:
                pass

        if self.screen_obj is title:
            self.running = False
            return
        # The EEG port picker decides for itself: back to Settings when
        # it was opened from there, quit when it is holding the launch.
        eeg_port = self._screens.get("eeg_port")
        if eeg_port is not None and self.screen_obj is eeg_port:
            eeg_port.on_escape()
            return
        if self.screen_obj is mode_select:
            # Game select -> login screen ends the whole session, so
            # this is where the session warning lives. end_session
            # (behind the dialog's confirm) clears the name and age so
            # the login screen comes up blank for the next patient.
            self.request_end_session()
            return
        # The quick calibration guards its own exit: a stray Esc must
        # not throw away a half-measured run, so the screen raises a
        # confirm overlay and only a second Esc (or Stop) abandons.
        qc = self._screens.get("quick_cal")
        if qc is not None and self.screen_obj is qc:
            qc.on_escape()
            return
        # A firmware dialog on Settings gets first refusal on Esc, the
        # same way the quick calibration does above. Closing Settings
        # out from under a running flash would leave the port, the
        # source and the board in three different states.
        diag = self._screens.get("diagnostics")
        if diag is not None and self.screen_obj is diag:
            handler = getattr(diag, "on_escape", None)
            if callable(handler) and handler():
                return
        # Diagnostics returns straight to title without abandoning any
        # block (none could be in-flight on this screen).
        if self.screen_obj in (self._screens.get("diagnostics"),
                               self._screens.get("calibration")):
            self.stop_all_motors()
            self.show_title()
            return
        # Anything else (setup, rhythm_setup, gameplay, rhythm, results)
        # drops back to mode-select, abandoning any in-flight block.
        self._abandon_if_in_block()
        self.show_mode_select()

    def _check_source_connection(self) -> None:
        """Warn-once if a source that's meant to provide samples loses
        its connection mid-block. The mainloop keeps ticking either
        way (so Esc still works to abandon) but the therapist needs to
        see SOMETHING happened, otherwise the patient just looks unable
        to press anything."""
        if not self.source.provides_samples:
            return  # Keyboard fallback doesn't connect/disconnect.
        connected = self.source.is_connected
        if connected:
            self._source_ever_connected = True
        if self._source_was_connected and not connected:
            if not getattr(self, "_source_ever_connected", False):
                # Not a drop: opening the port resets the board, and
                # its boot self-test takes about three seconds before
                # the first sample. Every launch used to log this as
                # a mid-session disconnect.
                log.info("Source %s is starting up (board boot)",
                         getattr(self.source, "name", "?"))
            else:
                log.warning("Source %s disconnected mid-session. Presses "
                            "will stop registering until it reconnects.",
                            getattr(self.source, "name", "?"))
            if self.raw_logger:
                try:
                    self.raw_logger.queue_event(
                        "source_disconnected",
                        detail=getattr(self.source, "name", "?"),
                        hand=self.hand_mode,
                    )
                except Exception:
                    pass
            self._note_drop(self.hand_mode)
            # Clear each detector's pressed state instead of leaving it
            # latched at whatever it was the instant the samples
            # stopped. Without this, a drop that happens with a finger
            # down freezes that finger "pressed" forever (no more
            # samples means no falling edge ever arrives to clear it),
            # which chords.py's quiet gate reads as a hand that never
            # rests, so no chord fires again and the on-screen prompt
            # keeps saying "Relax your hand" for a problem relaxing
            # cannot fix. Baseline and calibration are left alone: a
            # brief drop should not force a recalibration on
            # reconnect, only the live press latch is stale.
            dets = getattr(self, "detectors", None)
            if isinstance(dets, dict):
                for det in dets.values():
                    pressed = getattr(det, "pressed", None)
                    if pressed:
                        det.pressed = [False] * len(pressed)
        elif (not self._source_was_connected) and connected:
            log.info("Source %s reconnected.",
                      getattr(self.source, "name", "?"))
            # The reconnect moment matters to the data: opening the
            # port resets the Arduino, whose boot self-test buzzes all
            # four motors on the patient's fingers. Without a marker
            # the trials that overlap that unmarked stimulation are
            # indistinguishable afterwards.
            if self.raw_logger:
                try:
                    self.raw_logger.queue_event(
                        "source_reconnected",
                        detail=getattr(self.source, "name", "?"),
                        hand=self.hand_mode,
                    )
                except Exception:
                    pass
            self._note_reconnect(self.hand_mode)
        self._source_was_connected = connected
        self._check_per_hand_connection()

    def _check_per_hand_connection(self) -> None:
        """Per-board drop handling for bilateral sources. is_connected
        is any-board-alive, so a one-board drop never trips the check
        above; meanwhile the merger keeps zero-filling the dead hand,
        which slides its detector baseline toward 0 and makes the
        reconnect fire phantom presses that latch every lane (the
        frozen off threshold sits below even an empty pad's reading,
        so no falling edge can ever clear them). Three duties per
        transition: say so in raw.csv, park the dead hand's detector
        (skip its zero-fill in _feed_detectors), and on reconnect
        clear the latches and re-prime the baseline from the applied
        calibration so play resumes on honest thresholds."""
        hands_now = getattr(self.source, "hands_connected", None)
        if not isinstance(hands_now, dict):
            return
        prev = getattr(self, "_hand_was_connected", None)
        if prev is None:
            prev = {}
        down = getattr(self, "_hands_down", None)
        if down is None:
            down = set()
            self._hands_down = down
        # A label the source no longer has cannot come back through
        # the loop below. Left in, it parked that hand's detector and
        # kept the SENSORS LOST banner up for the rest of the run.
        for gone in [h for h in down if h not in hands_now]:
            down.discard(gone)
        ever = getattr(self, "_hands_ever_connected", None)
        if ever is None:
            ever = self._hands_ever_connected = set()
        for hand, ok in hands_now.items():
            was = prev.get(hand, True)
            if ok:
                ever.add(hand)
            if was and not ok:
                if hand in ever:
                    log.warning("%s-hand board disconnected mid-session. "
                                "Its presses will stop registering until "
                                "it reconnects.", hand)
                else:
                    log.info("%s-hand board is starting up (board boot)",
                             hand)
                down.add(hand)
                if self.raw_logger:
                    try:
                        self.raw_logger.queue_event(
                            "source_disconnected",
                            detail=f"hand={hand}",
                            hand=hand,
                        )
                    except Exception:
                        pass
                # A whole-rig drop is already on the list under the
                # block's hand mode; a second entry per board would
                # count one unplug as three.
                if self.source.is_connected:
                    self._note_drop(hand)
                det = (getattr(self, "detectors", None) or {}).get(hand)
                pressed = getattr(det, "pressed", None)
                if pressed:
                    det.pressed = [False] * len(pressed)
            elif (not was) and ok:
                log.info("%s-hand board reconnected.", hand)
                down.discard(hand)
                if self.raw_logger:
                    try:
                        self.raw_logger.queue_event(
                            "source_reconnected",
                            detail=f"hand={hand}",
                            hand=hand,
                        )
                    except Exception:
                        pass
                self._note_reconnect(hand)
                det = (getattr(self, "detectors", None) or {}).get(hand)
                if det is not None:
                    pressed = getattr(det, "pressed", None)
                    if pressed:
                        det.pressed = [False] * len(pressed)
                    prof = (getattr(self, "calibration_profiles", None)
                            or {}).get(hand)
                    if prof is not None and getattr(prof, "resting", None):
                        try:
                            n = det.cal.num_sensors
                            for i in range(min(n, len(prof.resting))):
                                det.baseline[i] = float(prof.resting[i])
                                # The value EMA decayed toward zero on
                                # the zero-fill; left stale it reads as
                                # a huge instant rise on the first real
                                # sample.
                                det.val_ema[i] = float(prof.resting[i])
                        except (AttributeError, TypeError, ValueError) as e:
                            log.warning("could not re-prime %s baselines "
                                        "after reconnect: %s", hand, e)
        self._hand_was_connected = dict(hands_now)

    # -- dropout bookkeeping for the block record ----------------------
    #
    # raw.csv has carried source_disconnected / source_reconnected rows
    # for a long time, but nothing reached metadata.json or the trial
    # rows: a trial whose response window overlapped a drop was written
    # as an honest timeout and pooled with the real ones. These keep a
    # per-block list of (hand, t_down, t_up) so the block summary can
    # say the drop happened and log_trial can void the trials it ate.

    def _note_drop(self, hand: str) -> None:
        drops = getattr(self, "_block_drops", None)
        if drops is None:
            drops = []
            self._block_drops = drops
        # One open interval per hand at a time; a repeat while already
        # down is the per-hand check echoing the whole-rig one.
        for d in drops:
            if d["hand"] == hand and d["t_up"] is None:
                return
        drops.append({"hand": hand, "t_down": time.perf_counter(),
                      "t_up": None})

    def _note_reconnect(self, hand: str) -> None:
        for d in getattr(self, "_block_drops", None) or []:
            if d["hand"] == hand and d["t_up"] is None:
                d["t_up"] = time.perf_counter()

    def _reset_block_drops(self) -> None:
        """Fresh list per block. A board that is still away when the
        block starts opens an interval at t0, so the trials it eats
        are voided the same as a mid-block drop."""
        self._block_drops = []
        self._block_drop_voided = 0
        # getattr on source: test fixtures build engines via __new__.
        src = getattr(self, "source", None)
        if not getattr(src, "provides_samples", False):
            return
        if getattr(self, "_source_was_connected", True) is False:
            self._note_drop(self.hand_mode)
            return
        for hand in sorted(getattr(self, "_hands_down", None) or ()):
            self._note_drop(hand)

    @staticmethod
    def _hands_touch(a: str | None, b: str | None) -> bool:
        return a == b or "both" in (a, b) or None in (a, b)

    def _drop_overlaps(self, hand: str | None, t_from: float | None,
                       t_to: float) -> bool:
        """True when any drop on `hand` overlaps [t_from, t_to]. A
        drop still open counts to the end of time; a trial with no
        known stim time is judged on its close alone."""
        for d in getattr(self, "_block_drops", None) or []:
            if not self._hands_touch(hand, d["hand"]):
                continue
            up = d["t_up"]
            if d["t_down"] > t_to:
                continue
            if up is None or t_from is None or up >= t_from:
                return True
        return False

    def _connection_summary(self) -> dict:
        drops = getattr(self, "_block_drops", None) or []
        now = time.perf_counter()
        t0 = getattr(self, "_block_t0", None)
        spans = sorted((d["t_down"], now if d["t_up"] is None else d["t_up"])
                       for d in drops)
        # Union of the intervals, so a whole-rig drop that also shows
        # up per hand is not counted twice in seconds_down.
        merged: list[list[float]] = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        seconds_down = sum(b - a for a, b in merged)

        def rel(t):
            if t is None or t0 is None:
                return None
            return round(t - t0, 3)

        return {
            "drops": len(drops),
            "seconds_down": round(seconds_down, 3),
            "hands": sorted({d["hand"] for d in drops}),
            "still_down_at_end": any(d["t_up"] is None for d in drops),
            "voided_trials": getattr(self, "_block_drop_voided", 0),
            # Block-relative seconds, the same clock as trials.csv's
            # block_t_s, so an analyst can line a drop up with rows.
            "intervals": [{"hand": d["hand"], "from_s": rel(d["t_down"]),
                           "to_s": rel(d["t_up"])} for d in drops],
        }

    def _pump_source(self) -> None:
        self._check_source_connection()
        # Per-block drift sampler. Cheap enough to call every frame -
        # the interval check inside short-circuits when 30 s hasn't
        # elapsed yet. Sits at the top of pump so even a frame with
        # no new FSR samples still ticks the timer.
        if self.current_block != "(none)":
            self._maybe_sample_drift()
        while True:
            s = self.source.get_sample(timeout=0)
            if s is None:
                break
            t_hands = getattr(s, "t_hands", None)
            self._feed_detectors(s.t_perf, s.values, t_hands)
            if self.raw_logger:
                # In "both" mode the first 4 values are right, next 4 are left.
                # We log them all in the raw row, the hand column is "both".
                # With two boards each row is one board's own sample at
                # its own stamp, the other hand's values held, and the
                # detail names the board (multi_serial.py).
                board = ""
                if t_hands is not None:
                    board = ("board=right" if t_hands[0] is not None
                             else "board=left")
                self.raw_logger.queue_sample(s.t_perf, s.values,
                                             hand=self.hand_mode,
                                             detail=board)
            # Push to lane strips for live readout.
            # "diagnostics" is included so the Settings screen shows a
            # live readout when the hardware is plugged in. This pump
            # drains the sample queue every frame, so a screen that
            # tried to call get_sample() itself would almost always get
            # nothing: the values have to be pushed from here.
            # Calibration needs every sample, not the once-per-frame
            # slice the lane strips get: it averages a whole step. The
            # quick flow has the same appetite for the same reason.
            for cal_key in ("calibration", "quick_cal"):
                cal_sc = self._screens.get(cal_key)
                if cal_sc is not None and self.screen_obj is cal_sc:
                    cal_sc.on_sample(s.t_perf, s.values)
            # The hand picker lights a hand's card when a finger on its
            # device is pressed, so two devices can be checked there.
            hc = self._screens.get("hand_choice")
            if hc is not None and self.screen_obj is hc:
                hc.on_sample(s.values)
            for key in ("gameplay", "rhythm", "diagnostics"):
                sc = self._screens.get(key)
                if sc and hasattr(sc, "lanes"):
                    n_per_hand = int(self.cfg.get("fsr.num_sensors_per_hand", 4))
                    for i, ls in enumerate(sc.lanes):
                        # Lane strip may belong to either hand. We just walk the
                        # full sample vector left-to-right.
                        if i < len(s.values):
                            ls.value = s.values[i]
                            hand = ls.hand
                            det = self.detectors.get(hand)
                            if det:
                                # Lane index within this hand wraps every n_per_hand.
                                local = i % n_per_hand
                                b = det.baseline[local]
                                ls.baseline = b if b is not None else 0.0
                                # Drive the lane-strip press visual
                                # from the detector's live pressed[]
                                # state. set_pressed latches a short
                                # minimum-visible window so a quick
                                # press-release still flashes the tile
                                # rather than blinking for a single
                                # frame.
                                ls.set_pressed(bool(det.pressed[local]),
                                                s.t_perf)

    def _draw_hud(self, screen, clock) -> None:
        if getattr(self, "_show_pointer", False):
            self._draw_pointer_check(screen)
        # Degraded EEG channel banner. The behavioural session stays
        # valid, but the researcher must see live that markers stopped
        # reaching the amplifier; the log records exactly which trials
        # are affected.
        markers = getattr(self, "markers", None)
        if markers is not None and markers.degraded:
            from ..ui.widgets import draw_text
            draw_text(screen, "EEG markers lost. Reconnect the box in "
                      "Settings after this game", (12, 10), self.theme,
                      self.layout, pt=14, colour=(220, 38, 38))
        if not self._show_fps:
            return
        from ..ui.widgets import draw_text
        fps = clock.get_fps()
        draw_text(screen, f"FPS {fps:.0f}",
                  (self.layout.width - 10, self.layout.height - 10),
                  self.theme, self.layout, pt=12, colour=self.theme.muted)

    def _draw_pointer_check(self, screen) -> None:
        """F3 overlay: where the app thinks the pointer is.

        A crosshair at the reported position, the coordinates next to
        it, and a box round any control under it. Point at a button: if
        the crosshair is on your cursor and the box is on the button,
        clicks will land. If the crosshair sits below your cursor, the
        window and the surface disagree about scale and that is the bug
        to chase.
        """
        from ..ui.widgets import draw_text
        try:
            pos = self._to_logical(pygame.mouse.get_pos())
        except Exception:
            return
        x, y = pos
        red = (220, 38, 38)
        pygame.draw.line(screen, red, (x - 22, y), (x + 22, y), 1)
        pygame.draw.line(screen, red, (x, y - 22), (x, y + 22), 1)
        pygame.draw.circle(screen, red, (x, y), 4, 1)
        draw_text(screen, f"{x},{y}", (x + 10, y + 10),
                  self.theme, self.layout, pt=12, colour=red)
        # Outline whatever the screen would hit-test here.
        sc = self.screen_obj
        for rect in self._clickable_rects(sc):
            if rect.collidepoint(pos):
                pygame.draw.rect(screen, (34, 197, 94), rect, 2)

    def _clickable_rects(self, screen_obj) -> list:
        """Every rect the given screen would hit-test. Used only by the
        pointer check, so it is deliberately forgiving about shape."""
        out = []
        if screen_obj is None:
            return out
        for name in dir(screen_obj):
            if name.startswith("__"):
                continue
            try:
                v = getattr(screen_obj, name)
            except Exception:
                continue
            if isinstance(v, pygame.Rect):
                out.append(v)
            elif isinstance(v, (list, tuple)):
                for item in v:
                    r = getattr(item, "rect", None)
                    if isinstance(r, pygame.Rect):
                        out.append(r)
            else:
                r = getattr(v, "rect", None)
                if isinstance(r, pygame.Rect):
                    out.append(r)
        return out

    # ---- Patterns sequence file -------------------------------------------
    def _handle_dropped_file(self, path: str) -> str:
        """A file dropped on the window. Only .yaml and .yml are ours,
        and only outside a block; anything else is ignored in silence
        so a stray drag never interrupts a session."""
        if not path or self.block_is_running():
            return ""
        if Path(path).suffix.lower() not in (".yaml", ".yml"):
            return ""
        note = self.import_pattern_sequence_file(path)
        screen = getattr(self, "screen_obj", None)
        setter = getattr(screen, "set_status", None)
        if callable(setter):
            setter(note)
        return note

    def _pattern_plan(self):
        """The sequence file a Patterns block should run, or (None,
        reason). One place, because the setup screen, the hub card and
        begin_pattern_block must all agree about what is loaded."""
        if not pattern_file.is_enabled(self.cfg):
            return None, ""
        try:
            return pattern_file.load_active_plan(self.cfg)
        except Exception as e:
            # A sequence file must never be able to stop a session.
            # Worst case the built-in riff runs and the reason is
            # stamped in the block summary.
            log.warning("pattern sequence file could not be read: %s", e)
            return None, f"sequence file could not be read: {e}"

    def sync_pattern_sequence_file(self) -> str:
        """Import config/pattern_sequences/current.yaml when it differs
        from what is already active, and return a status line (empty
        when nothing changed). Called on the menu screens so a file
        saved into the folder is picked up without a restart and
        without a click."""
        if not pattern_file.is_enabled(self.cfg):
            return ""
        try:
            res = pattern_file.sync_drop_folder(self.cfg)
        except Exception as e:
            log.warning("pattern sequence drop folder not synced: %s", e)
            return ""
        if res is None:
            return ""
        self.pattern_file_note = res.message()
        return self.pattern_file_note

    def import_pattern_sequence_file(self, path) -> str:
        """Load a file the researcher pointed at (Settings button, or
        dropped on the window). Returns the status line."""
        try:
            res = pattern_file.import_file(Path(path), self.cfg)
        except Exception as e:
            log.warning("pattern sequence file import failed: %s", e)
            return f"{Path(path).name} not loaded: {e}"
        self.pattern_file_note = res.message()
        return self.pattern_file_note

    def pattern_plan_headline(self) -> str:
        """One line naming the active file for the hub card and the
        setup screen, or "" when the built-in riff is running."""
        plan, _reason = self._pattern_plan()
        return plan.headline() if plan is not None else ""

    # ---- screen helpers ----------------------------------------------------
    def show_title(self) -> None:
        ts = self._screens["title"]
        # Refresh the name input so a cleared participant (after a
        # session ends) actually shows up blank, instead of the stale
        # text from whatever the previous patient typed.
        if hasattr(ts, "refresh"):
            ts.refresh()
        self.screen_obj = ts

    # ---- session lifecycle -------------------------------------------------
    def _clear_session_carry(self) -> None:
        """Forget every piece of state a mode parks on the engine for
        the length of a login session: difficulty levels, personal
        bests and across-block fatigue baselines. These are session
        memories in the same sense as calibration, so they die with
        the session. Left in place, the next patient on the same app
        run inherits the previous patient's response window, level-up
        credit, bests and fatigue slopes (observed: patient B's first
        reaction block opened at patient A's level with A's best RT as
        the on-screen target). Called from begin_session as well as
        end_session so a login always starts clean even if the
        previous session ended abnormally."""
        for attr in ("_reaction_level", "_reaction_clean_blocks",
                     "_reaction_best_ms", "_force_pilot_levels",
                     "_buzz_hunt_start_ms",
                     "_buzz_hunt_window_level", "_rhythm_buzz_lead_ms",
                     "_srt_musical_experience"):
            if hasattr(self, attr):
                try:
                    delattr(self, attr)
                except AttributeError:
                    pass
        # The fatigue-slope baselines compare each block with the same
        # patient's earlier blocks; across patients the slope is
        # meaningless (observed: patient B's first block reported a
        # slope computed entirely from patient A's blocks).
        self._across_blocks_mean_rt = []
        self._across_blocks_mean_peak = []
        self._across_blocks_mean_rt_by_mode = {}

    # Intake fields the login commits alongside name and age. Each is
    # a Session attribute and a session.* config key with the same
    # name, so begin_session can write both in one loop.
    INTAKE_FIELDS = ("sex", "dominant_hand", "edinburgh_lq", "visit",
                     "hand_length_mm", "hand_breadth_mm")

    def begin_session(self, name: str, age: str, *,
                      sex: str | None = None,
                      dominant_hand: str | None = None,
                      edinburgh_lq: str | None = None,
                      visit: str | None = None,
                      hand_length_mm: str | None = None,
                      hand_breadth_mm: str | None = None,
                      trial: str | None = None) -> None:
        """Log in: the login screen's commit. One session spans every
        game played from here until end_session (or an app quit), so
        the identity typed once tags every block's files and no game
        ever re-asks for it. Age is free text, same rule as the input
        field: empty means not provided.

        The intake keywords follow the same rule: a string (empty
        included) is what the screen collected and lands in the
        session and the config; None means the caller had no field
        for it and whatever the config already holds stands, so a
        per-participant yaml that sets session.dominant_hand still
        works for a login that never showed the toggle.
        """
        name = name or "NA"
        self.cfg.data.setdefault("session", {})["participant"] = name
        self.cfg.data["session"]["age"] = age
        self.session.participant = name
        self.session.age = age
        given = {"sex": sex, "dominant_hand": dominant_hand,
                 "edinburgh_lq": edinburgh_lq, "visit": visit,
                 "hand_length_mm": hand_length_mm,
                 "hand_breadth_mm": hand_breadth_mm}
        for key in self.INTAKE_FIELDS:
            value = given.get(key)
            if value is None:
                # Not offered by the caller: the config's value (a
                # per-participant yaml, or nothing) is the answer, and
                # it is re-read here because the Session was built at
                # boot, before any config edit this run.
                value = self.cfg.get(f"session.{key}")
                setattr(self.session, key,
                        "" if value is None else str(value).strip())
                continue
            value = str(value).strip()
            self.cfg.data["session"][key] = value or None
            setattr(self.session, key, value)
        # A battery left over from an abnormal end must not carry its
        # overrides or its position into the next person's session.
        self._cancel_battery()
        self._session_active = True
        self._session_started_perf = time.perf_counter()
        # Login-session token, stamped onto any max press probed this
        # session. Anonymous logins all read participant "NA", so the
        # token is what stops the NEXT anonymous patient inheriting
        # this one's strength as the denominator of every percent
        # target (the probe gate requires the token to match for NA).
        self._session_token = (time.strftime("%Y%m%dT%H%M%S")
                               + f"-{random.randrange(16 ** 6):06x}")
        self._session_games = 0
        self._session_log = []
        # A new session starts with no hands calibrated, whatever the
        # previous session did.
        self._session_cal_hands = set()
        # Hands the clinician chose to play uncalibrated, so the guard
        # on the game start asks once per session rather than before
        # every game. Dies with the session like the rest of this.
        self._uncal_ack = set()
        self._clear_session_carry()
        # 240 waits for the first game (see eeg_session_start); the
        # recording's name is settled now, for the menu to show.
        self._eeg_session_pending = True
        self._plan_eeg_recording()
        log.info("Session started: participant=%s age=%s visit=%s "
                 "dominant=%s",
                 name, age or "(not given)",
                 self.session.visit or "(not given)",
                 self.session.dominant_hand or "(not given)")
        # The hand comes first, once for the whole session: every game
        # after it uses that hand without asking again. Calibration
        # follows for the chosen hand or hands only, then the hub.
        # Doing it at the first GAME instead put a measuring step
        # between "I picked a game" and playing it. A keyboard login
        # still picks its hand (the keys differ per hand) and has
        # nothing to measure.
        self._session_hand = None
        # Trial Mode: a length picked at login is the session's preset for
        # the whole session, and it starts now. The plan names its own
        # hand and runs the quick calibration for it, so the hand
        # screen is not needed. Should the plan not start (no preset,
        # no main hand), the session carries on as free play and the
        # hub's session line says why.
        self._session_preset = str(trial or "study_battery")
        self._login_length_refused = None
        if trial and self.start_battery(self._session_preset):
            return
        if trial:
            # The hub opens with this length picked and Start greyed,
            # so its row says why it could not start.
            self._login_length_refused = str(trial)
        self.show_hand_choice()

    @property
    def battery_preset(self) -> str:
        """The preset the session's timed run plays: the length picked
        at login or on the hub, else the study battery."""
        return getattr(self, "_session_preset", None) or "study_battery"

    def start_session_length(self, preset: str) -> bool:
        """Start a timed session from the hub's SESSION picker: the
        same run a length picked at login starts, so the session
        records the length it is playing."""
        if not preset:
            return False
        if self._battery is not None:
            return self.continue_protocol()
        previous = getattr(self, "_session_preset", None)
        self._session_preset = str(preset)
        if self.start_battery(self._session_preset):
            return True
        self._session_preset = previous
        return False

    def session_minutes(self) -> float:
        """Minutes since login, for the End-session summary line.
        0.0 when no session is open."""
        t0 = getattr(self, "_session_started_perf", None)
        if t0 is None:
            return 0.0
        return (time.perf_counter() - t0) / 60.0

    # Star bands for one finished game, from the same hit rate the
    # results grade reads. The cuts are the A / B / C boundaries of
    # ResultsScreen._grade_for, repeated here rather than imported so
    # the engine never depends on the UI package; a test pins the two
    # tables together so they cannot drift apart.
    SESSION_STAR_BANDS = (0.85, 0.70, 0.50)

    def _session_stars_for_block(self) -> int:
        """0 to 3 stars for the game that just ended.

        Deliberately the same quantity the grade ring already shows,
        not a new score: the strip is a light session-wide tally, and
        a second, differently-derived number would invite the patient
        to compare two ratings of the same run.
        """
        hits = int(getattr(self, "hits", 0) or 0)
        misses = int(getattr(self, "misses", 0) or 0)
        total = hits + misses
        if total <= 0:
            return 0
        rate = hits / total
        for i, cut in enumerate(self.SESSION_STAR_BANDS):
            if rate >= cut:
                return 3 - i
        return 0

    def _record_session_game(self, status: str) -> None:
        """Add the game that just ended to this session's log.

        Called from the same two places that bump _session_games
        (finish_block and the abandon path), so the strip's chip count
        always equals the End-session dialog's game count. A cut-short
        game is on the strip too: it produced data and took the
        participant's time, which is exactly what _session_games
        already counts.
        """
        # Battery position (1-based) when this game fulfilled a battery
        # step, else 0, so the strip can tell the two apart without
        # reading metadata. Guarded: test doubles hand in a bare or
        # mocked session.
        battery_pos = 0
        stamp = getattr(getattr(self, "session", None), "battery", None)
        if isinstance(stamp, dict):
            try:
                battery_pos = int(stamp.get("position", 0) or 0)
            except (TypeError, ValueError):
                battery_pos = 0
        # The block's own summary rides along so the results screen can
        # show this session's first go against its latest one without
        # going back to the disk (game/battery.progress_rows). It is
        # the same dict metadata.json holds, not a copy, so this costs
        # a reference per block.
        summary = getattr(getattr(self, "session", None),
                          "block_summary", None)
        entry = {
            "mode": str(getattr(self, "current_block", "") or ""),
            "hand": str(getattr(self, "hand_mode", "") or ""),
            "score": int(getattr(self, "score", 0) or 0),
            "stars": self._session_stars_for_block(),
            "status": status,
            "battery_pos": battery_pos,
            "phase": (str(stamp.get("phase") or "")
                      if isinstance(stamp, dict) else ""),
            "summary": summary if isinstance(summary, dict) else None,
        }
        rows = getattr(self, "_session_log", None)
        if rows is None:
            rows = self._session_log = []
        rows.append(entry)

    def session_games_log(self) -> list[dict]:
        """This session's games, oldest first. A copy, so a screen
        cannot edit the engine's record while drawing it."""
        return list(getattr(self, "_session_log", []) or [])

    def session_modes_played(self) -> list[str]:
        """Mode keys played this session, in order, no repeats."""
        seen: list[str] = []
        for row in self.session_games_log():
            mode = row.get("mode") or ""
            if mode and mode not in seen:
                seen.append(mode)
        return seen

    def session_points(self) -> int:
        """Points scored across every game this session."""
        return sum(int(r.get("score") or 0)
                   for r in self.session_games_log())

    def session_stars(self) -> int:
        """Stars earned across every game this session."""
        return sum(int(r.get("stars") or 0)
                   for r in self.session_games_log())

    def request_end_session(self) -> None:
        """Leaving game select for the login screen. This is the one
        place the session-ending warning lives: a mid-game quit only
        ends that game, and by the time game select is back every
        game's files are closed. With no session open (a bare menu
        walk in tests, or a future logged-out path) it just
        navigates."""
        if not getattr(self, "_session_active", False):
            self.show_title()
            return
        if self._exit_confirm is not None:
            return
        from ..ui.widgets import ConfirmDialog
        games = int(getattr(self, "_session_games", 0))
        played = ("No games finished yet" if games == 0
                  else f"{games} game{'s' if games != 1 else ''} played")
        detail = (f"{played}, {self.session_minutes():.0f} min. "
                  "All data is saved.")
        # Nothing is paused under this dialog: no block is live on
        # game select, so dismissing it never walks the resume path.
        self._exit_confirm = ConfirmDialog(
            question="End this session?",
            detail=detail,
            safe_label="Stay",
            danger_label="End session",
            on_safe=self._dismiss_session_end_confirm,
            on_danger=self._confirm_end_session,
            theme=self.theme, layout=self.layout)

    def _dismiss_session_end_confirm(self) -> None:
        self._exit_confirm = None

    def _confirm_end_session(self) -> None:
        self._exit_confirm = None
        self.end_session()

    def end_session(self) -> None:
        """Close the session, deliberately chosen on game select.
        Every game already finalised its own trials/raw/metadata when
        it ended or was abandoned, so the session-level work is the
        241 marker, the summary line in the app log, and clearing the
        identity so the next player logs in fresh. The abandon call is
        belt and braces: no block can normally be live here, but if
        one ever is, its data lands on disk before the identity
        resets."""
        self._abandon_if_in_block()
        log.info("Session ended: participant=%s games=%d minutes=%.1f",
                 self.session.participant,
                 int(getattr(self, "_session_games", 0)),
                 self.session_minutes())
        self.eeg_session_end()
        self._eeg_session_pending = False
        name, found = self.eeg_recording_status()
        if name:
            self._eeg_recording_checked = (0.0, False)
            name, found = self.eeg_recording_status()
            (log.info if found else log.warning)(
                "EEG recording %s %s in %s", name,
                "is" if found else "is NOT", self.eeg_recording_dir())
        self.eeg_recording = None
        # A battery that did not finish ends with the session: its
        # overrides come off the config here, so the next login plays
        # standard-length blocks again.
        self._cancel_battery()
        self.session.participant = "NA"
        self.session.age = ""
        self.cfg.data.setdefault("session", {})["participant"] = None
        self.cfg.data["session"]["age"] = None
        # The intake fields are this person's, not the machine's.
        for key in self.INTAKE_FIELDS:
            setattr(self.session, key, "")
            self.cfg.data["session"][key] = None
        self.session.battery = {}
        self._session_active = False
        self._session_preset = "study_battery"
        self._session_hand = None
        self._session_started_perf = None
        self._session_games = 0
        self._session_log = []
        # Calibration is a session event, so its memory dies with the
        # session: the next player's login runs the flow again.
        self._session_cal_hands = set()
        self._uncal_ack = set()
        # The applied profiles go too: leaving them in memory would let
        # the next player's force normalisation (chords ER, leak bands,
        # percent-of-max targets) silently reference this player's
        # light-press gaps if they skip the quick flow. The quick-cal
        # gate can still re-apply a saved on-disk profile, but that is
        # a deliberate, stamped step, not a leftover.
        self.calibration_profiles = {}
        self.calibration_profile = None
        self._clear_session_carry()
        self.show_title()

    def _pattern_is_configured(self) -> bool:
        """Whether game.pattern was actually set by someone, as opposed to
        falling back to the built-in default."""
        try:
            game = (self.cfg.data or {}).get("game") or {}
            return bool(game.get("pattern"))
        except (AttributeError, TypeError):
            return False

    def lanes_by_hand(self) -> dict:
        """Which lane numbers belong to which hand. Lanes are global, so in
        bilateral mode the right hand owns 0..3 and the left owns 4..7."""
        n = int(self.cfg.get("fsr.num_sensors_per_hand", 4))
        if self.hand_mode == "both":
            return {"right": list(range(n)), "left": list(range(n, 2 * n))}
        return {self.hand_mode: list(range(n))}

    def build_balanced_sequence(self, n_trials: int,
                                lanes: list[int] | None = None) -> list[int]:
        """A trial order that cues every finger the same number of times,
        and in bilateral mode every hand too, without being predictable.

        Every cross-finger comparison in the analysis assumes the fingers got
        a comparable number of attempts. A finger cued half as often has an
        average built from half the samples, so the difference between
        fingers reports how often each was asked rather than anything about
        the hand.

        Returns an empty list when balancing is switched off, which leaves
        the caller on its previous behaviour.
        """
        if not bool(self.cfg.get("game.balance_targets", True)):
            return []
        from .scheduling import BalancedScheduler, PairedBalancedScheduler
        by_hand = self.lanes_by_hand()
        if lanes:
            # Keep only the requested lanes, grouped by the hand they belong
            # to, so a narrowed pattern still balances hands when it spans
            # both.
            want = set(lanes)
            by_hand = {h: [ln for ln in v if ln in want]
                       for h, v in by_hand.items()}
            by_hand = {h: v for h, v in by_hand.items() if v}
            if not by_hand:
                return []
        rng = random.Random()
        if len(by_hand) > 1:
            sched = PairedBalancedScheduler(by_hand, rng)
            return [sched.next()[1] for _ in range(max(0, n_trials))]
        only = next(iter(by_hand.values()))
        return BalancedScheduler(only, rng).sequence(max(0, n_trials))

    def reconnect_source(self) -> str:
        """Rebuild the sample source from the current config, live.

        Changing a port used to mean restarting the whole app, which the
        Settings screen said out loud. That is a rotten thing to hit
        between two blocks of a session, and it also meant a board that
        had been unplugged and plugged back in on a different port
        needed a restart even though the hardware was fine.

        Refuses while a block is running: swapping the source mid-block
        would leave the trial half recorded against a source that no
        longer exists. Returns a line for the screen to show.
        """
        if self.block_is_running():
            return "Not while a block is running. Finish or abandon first."
        old = getattr(self, "source", None)
        try:
            from ..hardware.discovery import build_source_from_config
        except ImportError:
            build_source_from_config = None
        if build_source_from_config is None:
            return "Cannot rebuild the connection on this build."
        try:
            new_source = build_source_from_config(
                self.cfg,
                remembered=dict(getattr(self, "_hand_port_memory", None)
                                or {}))
        except Exception as e:
            log.warning("Could not build a new source: %s", e)
            return f"Could not open that port: {e}"
        if new_source is None:
            return "No Arduino found on the chosen ports."
        try:
            new_source.start()
        except Exception as e:
            log.warning("Could not start the new source: %s", e)
            return f"Could not start that port: {e}"
        self.source = new_source
        # Remember the new hand-to-port map BEFORE anything else can
        # fail, so a replugged board still comes back to the same hand
        # next time round.
        self._remember_hand_ports(new_source)
        # Detectors hold no reference to the source, but their baselines
        # were learned from the old board's readings and mean nothing
        # for a different one.
        for det in (self.detectors or {}).values():
            try:
                det.reset()
            except Exception:
                pass
        self._prime_baselines()
        if old is not None and old is not new_source:
            try:
                old.stop()
            except Exception as e:
                log.debug("Stopping the old source raised: %s", e)
        log.info("Sample source rebuilt from config")
        # Say which port went to which hand, so the therapist can see
        # the assignment (and any ignored stale port) without digging
        # through logs.
        note = getattr(new_source, "assignment_note", "")
        if note:
            return f"Connected: {note}."
        return "Connected. No restart needed."

    def two_boards_connected(self) -> bool:
        """True when a board is open for each hand."""
        hands = getattr(getattr(self, "source", None), "hands", None) or []
        return (getattr(self.source, "provides_samples", False)
                and {getattr(h, "hand", None) for h in hands}
                == {"left", "right"})

    def swap_hand_boards(self) -> str:
        """Swap which board is the left hand and which the right.

        The boards are assigned by plug order, which nobody setting up
        for the first time can see. Pressing a finger shows which side
        the app thinks each device is; when it is the wrong way round
        this swaps them in one press, pins each port to its new hand in
        user_settings.yaml so the next start keeps it, and reconnects.
        Returns a line for the screen to show."""
        if self.block_is_running():
            return "Not while a block is running. Finish or abandon first."
        if not self.two_boards_connected():
            return "Swap needs two devices plugged in."
        ports = {h.hand: h.port for h in self.source.hands}
        try:
            self.cfg.save_user_overrides({
                "serial.right_port": ports["left"],
                "serial.left_port": ports["right"],
            })
        except Exception as e:
            log.warning("Could not save the swapped ports: %s", e)
            return f"Could not save the swap: {e}"
        # The run's own memory of which port was which hand has to
        # follow, or a replug would put the boards back the old way.
        memory = getattr(self, "_hand_port_memory", None)
        if isinstance(memory, dict):
            memory.clear()
        result = self.reconnect_source()
        if result.startswith("Connected"):
            return "Swapped: the left and right devices changed over."
        return result

    # ---- firmware flashing ----------------------------------------------
    # Settings can write the Arduino's firmware and change a sensor's
    # I2C address. Both need avrdude to own the serial port for a few
    # seconds, which means the app's own reader has to let go of it
    # first: on Windows a COM port is exclusive and the second open
    # fails, and on macOS both processes can open it and then split the
    # incoming bytes so the bootloader handshake breaks in confusing
    # ways. These three sit next to reconnect_source because they are
    # the same teardown and rebuild, with a subprocess in the middle.

    def firmware_job_allowed(self) -> str | None:
        """None when a flash may start, else the reason it may not."""
        if self.block_is_running():
            return "Not while a block is running. Finish or abandon first."
        return None

    def begin_firmware_job(self) -> None:
        """Hand the serial port over to avrdude.

        The port watcher stops first: with it running, the board
        disappearing and reappearing across a flash would look like a
        plug event and autoconnect would reopen the port halfway
        through the write.
        """
        self.stop_port_watch()
        self._firmware_job_active = True
        src = getattr(self, "source", None)
        # No stop_all_motors first: the port is about to close, so a
        # STOP would be a write into a stream nobody is reading, and the
        # board is about to be reset by the flash anyway.
        if src is not None and getattr(src, "provides_samples", False):
            try:
                src.stop()
            except Exception as e:
                log.warning("Stopping the source for a flash raised: %s", e)

    def begin_audio_measurement(self) -> None:
        """Settings, Setup, Audio delay: silence the menu music at once (no
        fade into the recording) and hand the board's port to the
        measurement, as a flash does."""
        self._measuring_audio = True
        player = getattr(self, "menu_music", None)
        if player is not None:
            try:
                player.stop_now()
            except Exception as e:
                log.warning("Stopping menu music to measure raised: %s", e)
        self.begin_firmware_job()

    def end_audio_measurement(self) -> str:
        """Take the port back and let the menu music return."""
        self._measuring_audio = False
        return self.end_firmware_job()

    def end_firmware_job(self) -> str:
        """Take the port back. Returns a line for the screen."""
        self._firmware_job_active = False
        self.start_port_watch()
        try:
            return self.reconnect_source()
        except Exception as e:
            log.warning("Reconnect after a flash failed: %s", e)
            return f"Could not reconnect after the flash: {e}"

    def _remember_hand_ports(self, source) -> None:
        """Record {hand: port} for the boards now in play, so the next
        rebuild can put a replugged board back on the hand it had."""
        mem = getattr(self, "_hand_port_memory", None)
        if mem is None:
            mem = {}
            self._hand_port_memory = mem
        for h in (getattr(source, "hands", None) or []):
            try:
                mem[h.hand] = h.port
            except AttributeError:
                continue

    # ---- plug-in autoconnect -------------------------------------------

    def block_is_running(self) -> bool:
        """True while a block owns the loggers and the session folder.

        reconnect_source used to read an `in_block` attribute that
        nothing on the engine ever set, so its mid-block guard could
        never fire. The signal that actually tracks a live block is the
        open session folder, which _begin_block opens and both
        finish_block and _abandon_if_in_block clear. `in_block` is
        still honoured because tests set it by hand to stand in for a
        running block.
        """
        if getattr(self, "in_block", False):
            return True
        return getattr(self, "session_paths", None) is not None

    def start_port_watch(self, scan=None) -> None:
        """Begin watching the OS port list for boards appearing.

        Off when serial.autoconnect is false, which is the escape
        hatch for a rig where scanning the USB bus is unwelcome.
        """
        if getattr(self, "port_watcher", None) is not None:
            return
        try:
            on = bool(self.cfg.get("serial.autoconnect", True))
        except Exception:
            on = True
        if not on:
            log.info("Arduino autoconnect is off "
                     "(serial.autoconnect: false)")
            return
        from ..hardware.discovery import PortWatcher
        w = PortWatcher(self.cfg, scan=scan)
        self.port_watcher = w
        self._port_watch_gen = w.generation
        w.start()
        log.info("Watching for Arduinos every %.1f s", w.interval_s)

    def stop_port_watch(self) -> None:
        w = getattr(self, "port_watcher", None)
        if w is None:
            return
        self.port_watcher = None
        try:
            w.stop()
        except Exception as e:
            log.debug("Stopping the port watcher raised: %s", e)

    def maybe_autoconnect(self) -> None:
        """One frame's worth of autoconnect. Cheap: two attribute reads
        unless the port set actually changed.

        Called every frame from the main loop, paused or not, so a
        board plugged in on the title screen, the hub, Settings or
        between two games all take the same path.
        """
        w = getattr(self, "port_watcher", None)
        if w is None:
            return
        gen = w.generation
        if gen != self._port_watch_gen:
            self._port_watch_gen = gen
            if self._autoconnect_wanted(w.ports):
                self._pending_autoconnect = True
                self._autoconnect_said = False
        if not self._pending_autoconnect:
            return
        # Queued, not dropped, while something is mid-capture. Say so
        # once so a therapist who just plugged a board in is not left
        # wondering.
        if self.block_is_running():
            if not self._autoconnect_said:
                self._autoconnect_said = True
                self._show_autoconnect_note(
                    "Arduino found. It joins at the end of this game.")
            return
        if self.screen_obj is not None \
                and self.screen_obj is self._screens.get("quick_cal"):
            # A calibration run is reading live samples off the source
            # this would swap out, and its captures are half taken.
            # Waiting costs a few seconds and the new hand gets its own
            # pass the moment this one hands over.
            if not self._autoconnect_said:
                self._autoconnect_said = True
                self._show_autoconnect_note(
                    "Arduino found. It joins after this calibration.")
            return
        self._pending_autoconnect = False
        self._apply_autoconnect()

    def _autoconnect_wanted(self, ports) -> bool:
        """Would rebuilding on this port list put a board on a hand that
        does not have one, or move a hand onto a different board?

        Answering no to a shrinking port list is the point: an unplug
        is already handled by the connection banner and the underlying
        source's own reopen loop, and tearing the source down over it
        would drop the OTHER hand's board for no reason.
        """
        if not ports:
            return False
        try:
            from ..hardware.discovery import resolve_assignment
            want = resolve_assignment(
                self.cfg, ports,
                remembered=dict(getattr(self, "_hand_port_memory", None)
                                or {}))
        except Exception as e:
            log.debug("Could not resolve the new port list: %s", e)
            return False
        if not want.ports:
            return False
        have = {}
        for h in (getattr(self.source, "hands", None) or []):
            have[getattr(h, "hand", None)] = getattr(h, "port", None)
        return any(have.get(hand) != port for hand, port in want.pairs())

    def _apply_autoconnect(self) -> None:
        """Rebuild through the ordinary reconnect path and say what
        changed. Same code the Settings Save button runs, so an
        automatic connection and a manual one cannot behave
        differently."""
        before = {getattr(h, "hand", None)
                  for h in (getattr(self.source, "hands", None) or [])}
        msg = self.reconnect_source()
        hands_now = getattr(self.source, "hands", None) or []
        # A lone board back on a new port name loses the hand it was
        # given at login (the remembered port no longer exists, so plug
        # order names it right). The session's hand is what it is.
        chosen = getattr(self, "_session_hand", None)
        if (len(hands_now) == 1 and chosen in ("left", "right")
                and getattr(hands_now[0], "hand", None) != chosen):
            relabel = getattr(self.source, "relabel_single", None)
            if callable(relabel) and relabel(chosen):
                self._hand_port_memory = {}
        self._remember_hand_ports(self.source)
        gained = [h.hand for h in hands_now if h.hand not in before]
        if gained:
            names = " and ".join(h.capitalize() for h in sorted(gained))
            self._show_autoconnect_note(
                f"{names} hand connected" if len(gained) == 1
                else f"{names} hands connected")
            self._calibrate_joined_hands(sorted(gained))
        elif hands_now:
            self._show_autoconnect_note("Arduino reconnected")
        else:
            # The rebuild did not produce a board. Show the reason
            # rather than a cheerful line that is not true.
            self._show_autoconnect_note(msg)

    def _calibrate_joined_hands(self, hands) -> None:
        """A board that arrived mid-session calibrates now.

        The login pass covers every hand the rig had at the time. A
        hand that joins afterwards could not have been in it, so it
        gets the same flow the moment it connects, one hand only, and
        lands back on whatever screen the therapist was looking at.
        The trigger is the connection, never a game.

        Nothing happens outside a session: with no one logged in the
        login screen's own pass is a few seconds away and will cover
        it. Nothing happens mid-block either, because the rebuild
        itself waits for the block to end (see maybe_autoconnect).
        """
        if not getattr(self, "_session_active", False):
            return
        back = self.screen_obj

        def done():
            # Back where they were, unless that was the flow itself
            # (nothing else can put it there, but a stale reference
            # would strand the session on a finished screen).
            if back is not None and back is not self._screens.get("quick_cal"):
                self.screen_obj = back
            else:
                self.show_mode_select()

        self.maybe_start_quick_calibration(done, hands=list(hands))

    # How long the autoconnect line stays up. Long enough to read one
    # short sentence while looking somewhere else on the screen.
    AUTOCONNECT_NOTE_S = 4.0

    def _show_autoconnect_note(self, text: str) -> None:
        self._autoconnect_toast = str(text or "")
        self._autoconnect_toast_until = (time.perf_counter()
                                         + self.AUTOCONNECT_NOTE_S)

    def autoconnect_notice(self) -> str:
        """The live autoconnect line, or empty once it has timed out.
        The Settings screen reads this too so its status line and the
        on-screen note always say the same thing."""
        if not getattr(self, "_autoconnect_toast", ""):
            return ""
        if time.perf_counter() >= self._autoconnect_toast_until:
            return ""
        return self._autoconnect_toast

    def _draw_autoconnect_note(self, surf) -> None:
        """The note itself: one quiet pill, top centre.

        Top centre, BELOW the connection banner's slot: at the bottom
        it painted over the title screen's credit line and button row.
        Good news still never covers the warning: the banner owns
        y 0-60 and this pill starts under it.
        """
        msg = self.autoconnect_notice()
        if not msg:
            return
        from ..ui.widgets import draw_text, FONT_SMALL
        w = min(680, self.layout.width - 40)
        h = 38
        x = (self.layout.width - w) // 2
        y = 66 if self.connection_alert() else 16
        rect = pygame.Rect(x, y, w, h)
        pygame.draw.rect(surf, self.theme.background, rect,
                         border_radius=10)
        pygame.draw.rect(surf, self.theme.success, rect, width=2,
                         border_radius=10)
        draw_text(surf, msg, (self.layout.width // 2, y + h // 2 - 8),
                  self.theme, self.layout, pt=FONT_SMALL + 4, centre=True)

    def show_calibration(self) -> None:
        """Open the guided calibration. Reachable from the menu before a
        session so a therapist never has to touch a config file."""
        self._ensure_both_detectors()
        self.reapply_calibrations()
        cs = self._screens.get("calibration")
        if cs is None:
            return
        # The screen is built once and reused, so without this the next
        # participant opens straight onto the previous participant's review
        # table, where the only buttons are Done and Back and there is no way
        # to start a fresh measurement.
        if hasattr(cs, "reset"):
            cs.reset()
        self.screen_obj = cs

    def _usable_saved_profile(self, hand: str):
        """The usable profile saved on disk for one hand, or None.

        Same file candidates and same legacy-file rule as
        load_saved_calibration; kept separate because the quick-cal
        trigger needs a per-hand answer without re-applying every hand.
        """
        from ..hardware.calibration_profile import CalibrationProfile
        for name in (f"current_{hand}.json", "current.json"):
            try:
                path = self.cfg.calibration_path(name)
            except Exception:
                continue
            prof = CalibrationProfile.load(path)
            if prof is None:
                continue
            # current.json is the older single-file layout; only take it
            # for the hand it says it was measured on.
            if name == "current.json" and \
                    (getattr(prof, "hand", "right") or "right") != hand:
                continue
            if prof.usable()[0]:
                return prof
        return None

    def quick_cal_hands_needed(self, hands=None) -> list[str]:
        """Which hands still need the quick flow. Empty means there is
        nothing to run.

        Calibration is a session event and it happens when the session
        starts, not when a game does: logging in puts every hand the
        rig can serve through the flow once, and a board that arrives
        later in the session runs it the moment it connects. Games
        never call this. The memory lives in _session_cal_hands on the
        engine, cleared at session end, never on disk: the next
        session calibrates again.

        With no hands given the answer covers whatever boards are
        attached right now, which is the login question. The hotplug
        path passes the single hand that just joined.

        A keyboard session never needs one: there is no force signal to
        calibrate and the thresholds do not matter for keys, so showing
        the flow (or any hardware nag) would only be noise. A usable
        profile saved on disk is applied here so the check leaves the
        rig ready to play, but it does not skip the session's own
        visual pass.
        """
        if not getattr(self.source, "provides_samples", True):
            return []
        if not bool(self.cfg.get("quick_cal.enabled", True)):
            return []
        if hands is None:
            hands = self.calibratable_hands()
        hands = [h for h in hands if h in ("left", "right")]
        session_done = getattr(self, "_session_cal_hands", set())
        needed = []
        for hand in hands:
            prof = (self.calibration_profiles or {}).get(hand)
            usable = prof is not None and prof.usable()[0]
            if not usable:
                saved = self._usable_saved_profile(hand)
                if saved is not None:
                    self.apply_calibration(saved)
                    usable = True
            # Skip only when the session has already covered this hand
            # AND a usable profile is behind it. A hand skipped without
            # any profile keeps triggering: there is nothing to run on.
            if usable and hand in session_done:
                continue
            needed.append(hand)
        return needed

    def maybe_start_quick_calibration(self, continue_cb, hands=None) -> bool:
        """Run the quick flow over every hand that still needs it, then
        continue. Returns True when the flow took the screen
        (continue_cb runs when it finishes or is skipped), False when
        there was nothing to measure and the caller should carry on
        itself.

        Two callers: the login, which passes nothing and so covers
        whatever boards are attached, and the hotplug path, which
        passes the hand that just joined. The hands are marked as this
        session's the moment the flow hands over (finish or skip
        both), and never on an Esc abandon, which discards the run.
        """
        hands = self.quick_cal_hands_needed(hands)
        if not hands:
            return False

        def mark_and_go():
            # The flow drops a hand that was never put on the pads, so
            # only the hands it really measured count as covered.
            sc = (self._screens or {}).get("quick_cal")
            covered = getattr(sc, "covered_hands", None)
            self._session_cal_hands.update(
                covered if covered is not None else hands)
            continue_cb()

        return self.show_quick_calibration(hands, mark_and_go)

    def show_quick_calibration(self, hands=None, continue_cb=None) -> bool:
        """Open the quick flow directly. With no hands given it covers
        every hand this rig can serve, profiles or not, which is what
        the deliberate menu entry wants. False when there is no screen
        to open, so a caller that has to go somewhere afterwards can
        still get there."""
        sc = self._screens.get("quick_cal")
        if sc is None:
            return False
        if hands is None:
            hands = self.calibratable_hands() or ["right"]
        # The flow reads live values off each hand's detector, so a
        # menu launch outside a bilateral session may need the second
        # detector built first.
        if any(h not in (self.detectors or {}) for h in hands):
            self._ensure_both_detectors()
            self.reapply_calibrations()
        sc.begin(list(hands), continue_cb)
        self.screen_obj = sc
        return True

    def load_saved_calibration(self) -> bool:
        """Pick up the calibration taken last time, if there is one, so
        the device behaves the same across restarts without anyone
        having to redo it."""
        from ..hardware.calibration_profile import CalibrationProfile
        loaded = False
        for hand in ("right", "left"):
            for name in (f"current_{hand}.json", "current.json"):
                try:
                    path = self.cfg.calibration_path(name)
                except Exception:
                    continue
                prof = CalibrationProfile.load(path)
                if prof is None:
                    continue
                # current.json is the older single-file layout; only take it
                # for the hand it says it was measured on.
                if name == "current.json" and \
                        (getattr(prof, "hand", "right") or "right") != hand:
                    continue
                ok, problems = prof.usable()
                if not ok:
                    log.warning("saved %s calibration looks wrong, ignoring "
                                "it: %s", hand, "; ".join(problems))
                    break
                self.apply_calibration(prof)
                log.info("loaded %s calibration taken %s", hand,
                         prof.created_at)
                loaded = True
                break
        return loaded

    def apply_calibration(self, profile) -> None:
        """Take a freshly measured profile into use.

        Two things happen. The detectors get the new thresholds, and
        their baselines are primed to the measured resting level so
        there is no settling window at the start of a block where a
        hand simply resting on the pads could trip the trigger. That
        priming is what lets the thresholds be set from the
        resting-to-press gap instead of from absolute counts, which is
        what keeps a heavily preloaded pad (the pinky on this build)
        usable by a weak finger.

        The profile is also held so every session recorded from now on
        writes down which calibration it ran under.
        """
        self.calibration_profile = profile
        if not hasattr(self, "calibration_profiles"):
            self.calibration_profiles = {}
        on_d = profile.on_delta()
        off_d = profile.off_delta()
        # A profile describes ONE hand's pads. Writing it onto both
        # detectors would push the calibrated hand's thresholds onto the
        # other hand's differently-placed sensors, where the same numbers
        # mean a different fraction of that hand's travel. Each hand is
        # calibrated in its own run.
        hand = getattr(profile, "hand", "right") or "right"
        det = (self.detectors or {}).get(hand)
        targets = [det] if det is not None else list(
            (self.detectors or {}).values())
        for det in targets:
            cal = getattr(det, "cal", None)
            if cal is None:
                continue
            n = cal.num_sensors
            for i in range(min(n, len(on_d))):
                cal.on_delta[i] = on_d[i]
                cal.off_delta[i] = off_d[i]
        # Deliberately NOT written into cfg.fsr. Detectors get rebuilt from
        # the config (mirror mode forces hand_mode to "both" and rebuilds
        # both sides), so writing one hand's thresholds there would hand them
        # to the other hand as well. On a bilateral rig that means the
        # affected hand runs on the unaffected hand's numbers, which it
        # cannot reach, and every one of its trials is scored a miss.
        #
        # Instead each hand's profile is kept here and re-applied after any
        # rebuild, so the two hands stay independent.
        self.calibration_profiles[hand] = profile
        self._prime_baselines()

    def _prime_baselines(self) -> None:
        """Seed each detector's baseline from the calibrated resting level.

        This is what lets thresholds be set from the resting-to-press gap
        instead of from absolute counts, because there is no window where a
        hand simply resting on the pads sits above an untared baseline.
        Called after apply_calibration and again after every block-start
        reset, since reset() clears the baseline.
        """
        for hand, prof in (getattr(self, "calibration_profiles", None) or {}).items():
            if prof is None or not getattr(prof, "resting", None):
                continue
            det = (self.detectors or {}).get(hand)
            if det is None:
                continue
            try:
                n = det.cal.num_sensors
                for i in range(min(n, len(prof.resting))):
                    det.baseline[i] = float(prof.resting[i])
            except (AttributeError, TypeError, ValueError) as e:
                log.warning("could not prime baselines for %s: %s", hand, e)

    def reapply_calibrations(self) -> None:
        """Push every stored per-hand profile back onto its detector.

        Detectors are rebuilt from the config in several places, and a
        rebuilt detector comes back with the config's default thresholds.
        Calling this after any rebuild keeps each hand on the calibration
        that was actually measured for it, without the two hands sharing a
        single set of numbers through the config.
        """
        for hand, prof in list(
                (getattr(self, "calibration_profiles", None) or {}).items()):
            # Only reapply onto the hand's own detector. apply_calibration
            # falls back to every detector when the named hand has none,
            # which is right for a legacy single-hand profile applied by
            # hand, but here it would write the LEFT hand's thresholds
            # onto the right detector whenever a unilateral rebuild
            # dropped the left one.
            if prof is not None and hand in (self.detectors or {}):
                self.apply_calibration(prof)

    def record_max_press(self, hand: str,
                          finger_maxes: list[float]) -> None:
        """Store one hand's probed session max presses, counts above
        resting, indexed [index, middle, ring, pinky].

        Called by a mode after its MaxPressProbe flow finishes. Three
        things happen so the value behaves like the calibration it
        rides on:

          - the hand's CalibrationProfile takes the values, so every
            later block in this session reads the same max and the
            session metadata records what each percent target meant;
          - the profile is re-saved to its usual per-hand file, so an
            app restart mid-session does not force a re-probe (the
            stored timestamp lets needs_max_press_probe refuse a max
            that is too old to trust);
          - the raw log gets a max_press event, so the probe presses
            themselves stay traceable in the sample stream.

        A hand with no calibration profile gets a bare one holding
        only the max. That keeps percent targets available on an
        uncalibrated bench rig, but the resting reference is then
        whatever ForceView froze from the live baseline, so it is
        logged as a warning rather than passed silently.
        """
        from ..hardware.calibration_profile import CalibrationProfile
        hand = (hand or "right").lower()
        if not hasattr(self, "calibration_profiles"):
            self.calibration_profiles = {}
        prof = self.calibration_profiles.get(hand)
        if prof is None:
            prof = CalibrationProfile(hand=hand)
            self.calibration_profiles[hand] = prof
            log.warning("max press recorded for %s hand with no "
                         "calibration profile; percent targets will "
                         "reference a live-captured baseline, not a "
                         "measured resting level", hand)
        prof.set_max_press(finger_maxes)
        # Stamp whose strength this is. The probe gate refuses a max
        # whose profile names a different participant, so without this
        # stamp a max probed onto an inherited or bare profile would
        # force a pointless re-probe next block, and with a stale stamp
        # it would wrongly pass as the previous patient's. Anonymous
        # sessions stamp "NA": reuse then works within that session and
        # any named session refuses it.
        who = str(getattr(getattr(self, "session", None),
                          "participant", "") or "").strip()
        prof.participant = who or "NA"
        # The login token rides along so two anonymous sessions can
        # never share a max through the matching "NA" name alone.
        prof.session_token = str(getattr(self, "_session_token", "")
                                 or "")
        # Keep the legacy single-profile pointer coherent for
        # _stamp_calibration when nothing was applied yet this run.
        if getattr(self, "calibration_profile", None) is None:
            self.calibration_profile = prof
        try:
            path = self.cfg.calibration_path(
                f"current_{hand}.json")
            prof.save(path)
        except Exception as e:
            # A failed save costs a re-probe after a restart, not the
            # session; say so and carry on.
            log.warning("could not persist max press for %s: %s", hand, e)
        if self.raw_logger:
            detail = ";".join(
                f"{i + 1}:{float(v):.1f}"
                for i, v in enumerate(finger_maxes))
            self.raw_logger.queue_event("max_press", detail=detail,
                                         hand=hand)

    # ---- EEG trigger box port ---------------------------------------------
    def eeg_needs_port(self) -> bool:
        markers = getattr(self, "markers", None)
        return bool(markers is not None and markers.needs_port)

    def show_eeg_port(self, back=None) -> None:
        """The trigger box port picker. `back` is where its Back
        button goes (Settings passes its own screen); None means the
        launch case, where the only ways out are a port that opens or
        quitting."""
        screen = self._screens.get("eeg_port")
        if screen is None:
            return
        screen.enter(back)
        self.screen_obj = screen

    def eeg_port_ready(self) -> None:
        """The picker opened a port. At launch that is the moment the
        hand boards can be chosen and started; from Settings it is
        just a new port and nothing else moves."""
        if not getattr(self, "_hand_source_started", True):
            self.restart_hand_source()

    def restart_hand_source(self) -> None:
        """Choose the hand boards again from the ports left and start
        them."""
        self._rechoose_hand_source()
        self._start_hand_source()

    def release_hand_port(self, device: str) -> str | None:
        """Take `device` off the hand boards so the trigger writer can
        open it.

        A marker box that is itself an Arduino looks like a hand board
        to discovery, and a launch without the lab settings, or a wrong
        pick saved in eeg_lab.yaml, lets the start-up scan take it for
        one. The EEG box picker calls this before opening such a port.
        The port is reserved as eeg.port first, so the hand boards
        chosen again afterwards leave it alone, then the hand source
        stops, which closes every port it held: Windows lets only one
        program have a port. Returns None once released, or why not.
        """
        if self.block_is_running():
            return ("Not while a game is running. Finish or end it "
                    "first.")
        self.cfg.data.setdefault("eeg", {})["port"] = device
        try:
            self.source.stop()
        except Exception as e:
            log.debug("Stopping the hand boards raised: %s", e)
        self._hand_source_started = False
        # A stop asked for is not a drop: the boards chosen next boot
        # up fresh, so no SENSORS LOST and no "disconnected" line.
        self._source_was_connected = False
        self._hand_was_connected = {}
        self._hands_ever_connected = set()
        self._hands_down = set()
        log.info("%s taken off the hand boards for the EEG markers",
                 device)
        return None

    def _start_hand_source(self) -> None:
        self.source.start()
        self._hand_source_started = True
        # Watch for boards arriving from here on. Started after the
        # first source is up so the watcher's first scan compares
        # against a rig that is already assigned, not an empty one.
        self.start_port_watch()

    def _rechoose_hand_source(self) -> None:
        """Pick the hand boards again now the box's port is known.

        main.py chose them before the engine existed, when a trigger
        box on the wrong COM number looked like any other USB serial
        device. The source has not been started, so nothing is open
        yet and swapping it costs nothing. A keyboard source (chosen
        with --source keyboard, or because no board was found) stays
        as it is.
        """
        if not getattr(self.source, "hands", None):
            return
        try:
            from ..hardware.discovery import build_source_from_config
            # --port on the command line still names the board.
            fresh = build_source_from_config(
                self.cfg, forced_port=getattr(self, "cli_forced_port", None))
        except Exception as e:
            log.warning("Could not choose the hand boards again: %s", e)
            return
        if fresh is None:
            from ..hardware.keyboard_source import KeyboardOnlySource
            fresh = KeyboardOnlySource()
            log.info("No hand board besides the trigger box; "
                     "keyboard mode")
        self.source = fresh
        # What the session files say the input was, and which port each
        # hand had, must describe this source, not the one it replaced.
        self._hand_port_memory = {}
        self._remember_hand_ports(fresh)
        if getattr(self, "session", None) is not None:
            self.session.source_name = getattr(fresh, "name", "?")

    def show_diagnostics(self) -> None:
        # Settings always shows 8 sensors, so make sure both
        # detectors exist even when the game-time hand_mode is
        # unilateral. _feed_detectors picks up the new detector on
        # the next sample without any further wiring. Done BEFORE
        # the screen-existence check so a partially-built engine
        # (in some test paths) still gets the detectors created.
        self._ensure_both_detectors()
        ds = self._screens.get("diagnostics")
        if ds is None:
            return
        # Rebuild lanes so they match the currently configured hand
        # mode (which the user might have changed since the screens
        # were first built).
        if hasattr(ds, "rebuild_lanes"):
            ds.rebuild_lanes()
        # The boards may have changed since Settings was last open (a
        # swap from the hand picker, a replug): show them as they are
        # now, unless a change is waiting to be saved.
        if not getattr(ds, "_has_unsaved", False):
            ds._pending_ports = {}
            if hasattr(ds, "refresh_ports") and hasattr(ds, "rebuild_panel"):
                ds.refresh_ports()
                ds.rebuild_panel()
            note = getattr(self.source, "assignment_note", "")
            if note:
                ds._port_status = note
        self.screen_obj = ds

    def _ensure_both_detectors(self) -> None:
        """Build whichever of the right / left FSRDetectors is
        missing. Used by show_diagnostics so the Settings screen can
        live-read all 8 sensors regardless of the active session's
        hand_mode. Cheap to call repeatedly; existing detectors are
        left as they are so any in-flight baseline state isn't
        clobbered."""
        if not hasattr(self, "detectors") or self.detectors is None:
            self.detectors = {}
        n = int(self.cfg.get("fsr.num_sensors_per_hand", 4))
        cal_kwargs = dict(
            num_sensors=n,
            baseline_alpha=float(self.cfg.get("fsr.baseline_alpha", 0.0005)),
            value_alpha=float(self.cfg.get("fsr.value_alpha", 0.35)),
            on_delta=list(self.cfg.get("fsr.on_delta",
                                          [45, 90, 45, 45])),
            off_delta=list(self.cfg.get("fsr.off_delta",
                                           [35, 70, 35, 35])),
            abs_on_min=list(self.cfg.get("fsr.abs_on_min",
                                            [320, 400, 320, 320])),
            abs_off_max=list(self.cfg.get("fsr.abs_off_max",
                                             [350, 450, 350, 350])),
            debounce_ms=int(self.cfg.get("fsr.debounce_ms", 100)),
            release_frac=float(self.cfg.get("fsr.release_frac", 0.5)),
            rest_release_s=float(self.cfg.get("fsr.rest_release_s", 1.5)),
            hold_max_s=float(self.cfg.get("fsr.hold_max_s", 2.0)),
            baseline_down_alpha=float(self.cfg.get("fsr.baseline_down_alpha", 0.05)),
            baseline_hold=float(self.cfg.get("fsr.baseline_hold", 0.0)),
            baseline_hold_s=float(self.cfg.get("fsr.baseline_hold_s", 3.0)),
            count_on=str(self.cfg.get("fsr.count_on", "raw")),
            count_samples=int(self.cfg.get("fsr.count_samples", 2)),
        )
        for hand in ("right", "left"):
            if hand in self.detectors:
                continue
            det = FSRDetector(Calibration(**cal_kwargs), hand=hand)
            det.on_press = self._on_press
            det.on_release = self._on_release
            self.detectors[hand] = det

    def show_mode_select(self) -> None:
        # Pick up a sequence file saved into the drop folder since the
        # last time a menu was open, so the no-click route works
        # without a restart.
        self.sync_pattern_sequence_file()
        hub = self._screens["mode_select"]
        sync = getattr(hub, "sync_session_picker", None)
        if callable(sync):
            sync()
        self.screen_obj = hub

    def show_setup(self) -> None:
        self.screen_obj = self._screens["setup"]

    def show_rhythm_setup(self) -> None:
        rs = self._screens["rhythm_setup"]
        # Rescan the music folder every time we land on this screen so
        # files dropped in mid-session show up without restarting.
        if hasattr(rs, "refresh"):
            rs.refresh()
        self.screen_obj = rs

    def show_srt_setup(self) -> None:
        """The SRT's setup screen: one view, the timing group and the
        musical experience question, read fresh from the setups file.
        The hands are the session's."""
        sc = (self._screens or {}).get("srt_setup")
        if sc is None:
            # A trimmed test engine: run the current setup directly.
            self.begin_srt_block()
            return
        if hasattr(sc, "enter"):
            sc.enter()
        self.screen_obj = sc

    def show_results(self) -> None:
        rs = self._screens["results"]
        # When the between-blocks card went up. A scheduled rest is
        # measured from here, so the battery log can say what the
        # participant really took.
        self._step_card_t = time.perf_counter()
        # Let the screen restart its entry animation (grade-ring sweep,
        # stat count-up) each time a block lands here.
        if hasattr(rs, "on_show"):
            rs.on_show()
        self.screen_obj = rs

    # ---- one game, start to finish -----------------------------------------
    # Mode key -> the method that starts that mode's block. One table,
    # used by the hand picker, by mirror's skip-the-picker path and by
    # the results screen's NEXT UP button, so no start path can drift
    # away from the others (the block markers and the GET READY
    # countdown both hang off these, and a fourth hand-rolled copy
    # would eventually miss one).
    _BLOCK_STARTERS = {
        "classic": "begin_classic_block",
        "adaptive": "begin_adaptive_block",
        "mirror": "begin_mirror_block",
        "reaction": "begin_reaction_block",
        "pattern": "begin_pattern_block",
        "chords": "begin_chords_block",
        "syllables": "begin_syllables_block",
        "force_pilot": "begin_force_pilot_block",
        "buzz_hunt": "begin_buzz_hunt_block",
        "echo": "begin_echo_block",
        # Rhythm needs a track picked before there is a block to
        # start, so its "starter" is the song screen. One press still
        # lands on rhythm's own prep, same as every other mode.
        "rhythm": "show_rhythm_setup",
        # The SRT opens on its setup screen from the menu and from a
        # session alike: the timing group is the lab's between-group
        # condition, so it is confirmed for every participant.
        "srt": "show_srt_setup",
    }

    def block_starter(self, mode_key: str):
        """The callable that starts one mode, or adaptive's as the
        fallback for an unknown key (which is what the hand picker
        already did)."""
        name = self._BLOCK_STARTERS.get(mode_key, "begin_adaptive_block")
        return getattr(self, name)

    def second_board_missing(self) -> bool:
        """True when a hardware source cannot serve both hands.

        With one board the second hand's lanes can never fire from the
        sensors: every trial on that hand misses and the block records
        as an honest-looking bimanual failure of the patient. Keyboard
        sources play bilateral fine (both hands live on the keys).
        Lives on the engine because three screens and the NEXT UP
        button all need the same answer.
        """
        src = getattr(self, "source", None)
        if not getattr(src, "provides_samples", True):
            return False
        avail = getattr(src, "hand_modes_available", None)
        return isinstance(avail, set) and "both" not in avail

    # ---- the session's hand ----------------------------------------------
    def session_hand_options(self) -> list[str]:
        """The hands the login screen offers. One board is one hand, so
        it offers right or left and never both; two boards and a
        keyboard offer all three."""
        src = getattr(self, "source", None)
        if not getattr(src, "provides_samples", True):
            return ["right", "left", "both"]
        boards = getattr(src, "hands", None) or []
        if len(boards) == 1:
            return ["right", "left"]
        return ["right", "left", "both"]

    def session_hand(self) -> str:
        """The hand chosen at login, which every game uses. Falls back
        to the current hand mode before anyone has chosen."""
        return (getattr(self, "_session_hand", None)
                or getattr(self, "hand_mode", "right") or "right")

    def show_hand_choice(self) -> None:
        sc = (self._screens or {}).get("hand_choice")
        if sc is None:
            # Headless engines with a trimmed screen table: keep the
            # old behaviour, calibrate what is attached, then the hub.
            if not self.maybe_start_quick_calibration(self.show_mode_select):
                self.show_mode_select()
            return
        if hasattr(sc, "enter"):
            sc.enter()
        self.screen_obj = sc

    def choose_session_hand(self, hand: str) -> bool:
        """Set the hand for the rest of the session, then calibrate it.

        With one board the board IS the hand picked: it is labelled so,
        which routes its buzz commands and its connection checks to
        that hand, so a left-hand device plugged in on its own is the
        left hand rather than whatever plug order called it. Only the
        chosen hand or hands are calibrated.
        """
        if hand not in ("right", "left", "both"):
            return False
        if hand not in self.session_hand_options():
            return False
        src = getattr(self, "source", None)
        boards = getattr(src, "hands", None) or []
        if len(boards) == 1 and hand in ("right", "left"):
            relabel = getattr(src, "relabel_single", None)
            if callable(relabel) and relabel(hand):
                self._hand_port_memory = {}
                self._remember_hand_ports(src)
                if getattr(self, "session", None) is not None:
                    self.session.source_name = getattr(src, "name", "?")
        self._session_hand = hand
        self.set_hand_mode(hand)
        hands = ["left", "right"] if hand == "both" else [hand]
        if not self.maybe_start_quick_calibration(self.show_mode_select,
                                                  hands=hands):
            self.show_mode_select()
        return True

    def set_hand_mode(self, hand: str) -> None:
        """Switch the session to left / right / both and bring the
        detectors and lane strips with it."""
        self.cfg.data.setdefault("bilateral", {})["hand"] = hand
        self.hand_mode = hand
        self.session.hand = hand
        self._build_detectors()
        for key in ("gameplay", "rhythm"):
            sc = (self._screens or {}).get(key)
            if sc is not None and hasattr(sc, "rebuild_lanes"):
                sc.rebuild_lanes()

    def begin_game(self, mode_key: str, hand: str | None = None) -> bool:
        """Start one game: set the mode, set the hand, then the mode's
        own starter.

        This IS the normal setup path, factored out of the hand
        picker so the picker, mirror's skip-the-picker pick and the
        results screen's NEXT UP button all take the identical route.
        NEXT UP in particular must not shortcut it: the block markers
        and the GET READY countdown hang off the starter this calls.

        No calibration flow lives here any more. It runs at login, and
        again when a board joins mid-session, so by the time a game
        starts every attached hand has already been offered it. What
        is left is the guard below, for the one case that can still
        arrive uncalibrated.

        Returns False when the pick is refused: bilateral asked for on
        a one-board rig, or a mode that needs the sensor hardware asked
        for on a keyboard rig. Those are the same two refusals the
        cards' NEEDS SECOND BOARD and NEEDS SENSOR HARDWARE badges
        explain up front.
        """
        from .battery import HARDWARE_MODES
        src = getattr(self, "source", None)
        if (mode_key in HARDWARE_MODES
                and not getattr(src, "provides_samples", True)):
            # Force Pilot needs a continuous force trace and Buzz Hunt
            # needs the motors; a keyboard can produce neither, so both
            # refuse at their first tick. Without this guard the badge
            # on the card was only advice: picking one anyway walked
            # through the hand picker into a block that opened a
            # session folder, wrote metadata.json and raw.csv, and then
            # could never record a single trial. Refuse before the
            # folder exists instead. The guard sits here rather than on
            # the card because this is the one route every entry point
            # takes (the hand picker, mirror's skip-the-picker pick and
            # the results screen's NEXT UP button).
            log.info("Refused %s: no sensor hardware attached", mode_key)
            return False
        self.cfg.data.setdefault("game", {})["mode"] = mode_key
        if mode_key == "mirror":
            # Bilateral-only by design, so it never asks which hand.
            hand = "both"
        if hand is None:
            hand = self.session_hand()
        if hand == "both" and self.second_board_missing():
            return False
        self.set_hand_mode(hand)
        start = self.block_starter(mode_key)
        if self._warn_uncalibrated(hand, start):
            return True
        start()
        return True

    def uncalibrated_hands(self, hand: str | None = None) -> list[str]:
        """Hands this game would score force on with no measured
        calibration behind them at all.

        Not the session-coverage question. This one asks whether ANY
        usable profile exists for the hand, in memory or on disk, and
        a saved one found here is applied on the way past. The only
        way to answer yes after the login pass is to have skipped that
        pass on a hand with no saved file: skip writes nothing on
        purpose. Playing on regardless means every force number in the
        block is measured against config defaults taken from somebody
        else's hand, which is not a thing to do quietly.

        Hands with no board attached are not included: there is
        nothing to measure and nothing to record.
        """
        if not getattr(self.source, "provides_samples", True):
            return []
        hand = hand or self.hand_mode
        if hand == "both":
            wanted = ["left", "right"]
        elif hand in ("left", "right"):
            wanted = [hand]
        else:
            wanted = ["right"]
        serves = self.calibratable_hands()
        out = []
        for h in wanted:
            if serves and h not in serves:
                continue
            prof = (self.calibration_profiles or {}).get(h)
            if prof is not None and prof.usable()[0]:
                continue
            saved = self._usable_saved_profile(h)
            if saved is not None:
                self.apply_calibration(saved)
                continue
            out.append(h)
        return out

    def _warn_uncalibrated(self, hand, start) -> bool:
        """Stop a game that would score force against nothing, and let
        the clinician decide what to do about it. True when the
        question is on screen and the caller must not start anything.

        Calibrate now runs the same quick flow the login runs, over
        just the offending hands, and starts the game when it lands.
        Play anyway starts the game on the default thresholds and
        remembers the choice for the rest of the session, so this asks
        once per hand rather than before every game. Esc backs out of
        the question and starts nothing.
        """
        if not getattr(self, "_session_active", False):
            return False
        if self._exit_confirm is not None:
            # One modal at a time. Nothing else can be up on the hand
            # picker, but a stacked dialog would be unreachable.
            return False
        acked = getattr(self, "_uncal_ack", None)
        if acked is None:
            acked = self._uncal_ack = set()
        bad = [h for h in self.uncalibrated_hands(hand) if h not in acked]
        if not bad:
            return False
        # Asked over the hub rather than over a calibration screen that
        # has already handed over (a skipped quick pass leads straight
        # here): Esc then leaves the RA somewhere with buttons that work.
        self._land_between_steps()
        from ..ui.widgets import ConfirmDialog
        names = " and ".join(h.capitalize() for h in bad)
        subject = "hand has" if len(bad) == 1 else "hands have"

        def calibrate_now():
            self._exit_confirm = None

            def then():
                self._session_cal_hands.update(bad)
                start()

            # Straight to the screen rather than through the automatic
            # trigger: this is a click asking for the flow, so it runs
            # even on a rig with the automatic pass switched off, the
            # same as the hub's Calibrate button.
            if not self.show_quick_calibration(bad, then):
                start()

        def play_anyway():
            self._exit_confirm = None
            acked.update(bad)
            log.warning("starting %s with %s uncalibrated: force "
                        "readings are scored against config defaults",
                        self.cfg.get("game.mode", "?"), ", ".join(bad))
            start()

        self._exit_confirm = ConfirmDialog(
            question=f"{names} {subject} no calibration",
            # One short line: ConfirmDialog splits on newlines only and
            # a 640-wide card holds about 65 body-font characters.
            detail="Presses would be scored on defaults.",
            safe_label="Calibrate now",
            danger_label="Play anyway",
            on_safe=calibrate_now,
            on_danger=play_anyway,
            theme=self.theme, layout=self.layout)
        return True

    def calibratable_hands(self) -> list[str]:
        """Hands the deliberate Calibrate button can measure right
        now: both on a two-board rig, the attached one on a single
        board, none at all on a keyboard source (there is no force
        signal to measure, so the button says so instead of opening a
        flow that can only be skipped)."""
        src = getattr(self, "source", None)
        if not getattr(src, "provides_samples", True):
            return []
        avail = getattr(src, "hand_modes_available", None)
        if isinstance(avail, set) and "both" not in avail:
            return [h for h in ("right", "left") if h in avail]
        return ["left", "right"]

    def start_manual_calibration(self) -> bool:
        """Re-run the quick flow from game select, on demand.

        Same screen, same capture, same threshold maths and same
        per-hand save as the login pass: this only changes WHEN it
        runs. Unconditional on purpose, unlike the login pass: the
        therapist pressing this has already decided the hand needs
        measuring again (strap moved, a press stopped registering).
        Finishing (or skipping) marks those hands as covered for the
        session.
        """
        hands = self.calibratable_hands()
        chosen = getattr(self, "_session_hand", None)
        if chosen in ("left", "right"):
            hands = [h for h in hands if h == chosen] or hands
        if not hands:
            return False

        def done():
            covered = getattr(self, "_session_cal_hands", None)
            if covered is None:
                covered = self._session_cal_hands = set()
            covered.update(hands)
            self.show_mode_select()

        self.show_quick_calibration(hands, done)
        return True

    # ---- block lifecycle ---------------------------------------------------
    def _test_mode_trials(self) -> int | None:
        """Return the trial cap when Test Mode is on, else None.
        Test Mode is a supervisor-demo shortcut: a normal classic / adaptive
        block is 40-48 trials (~2 minutes of play), which is too long to
        walk through during a 10-minute meeting. With Test Mode on every
        mode is capped at ~6 trials so the full pipeline (mode select ->
        setup -> gameplay -> results screen) fits a 60-second demo.
        Researcher mode (Test Mode OFF) keeps the normal counts so a real
        session still produces statistically useful data.
        """
        if bool(self.cfg.get("game.test_mode_enabled", False)):
            return max(2, int(self.cfg.get("game.test_mode_trials", 6)))
        return None

    def begin_classic_block(self) -> None:
        from .modes.classic import ClassicMode
        pattern = self._parse_pattern(
            self.cfg.get("game.pattern", "2,1,3,2,4,1"),
            self.total_lanes,
        )
        repeat_count = int(self.cfg.get("game.repeat_count", 8))
        # Test Mode caps repeat_count so the total trials (= repeats x
        # pattern length) lands at roughly the demo target. Ceil so a
        # demo never runs SHORTER than asked - a researcher who set 6
        # trials and got 4 would think the build was broken.
        cap = self._test_mode_trials()
        if cap is not None and pattern:
            from math import ceil
            repeat_count = max(1, ceil(cap / len(pattern)))
        # Restrict to the pattern's fingers ONLY when someone actually set
        # game.pattern. A narrowed pattern is a deliberate drill (index and
        # middle only, say) and balancing over every lane would quietly put
        # back the fingers it excluded.
        #
        # The fallback "2,1,3,2,4,1" is not a choice, it is a leftover from
        # the old fixed-order code. Honouring it would name lanes 1 to 4
        # only, which in bilateral mode is the right hand, and the left hand
        # would never be cued: exactly the bug the balancing exists to fix.
        explicit = self._pattern_is_configured()
        sequence = self.build_balanced_sequence(
            len(pattern) * repeat_count,
            lanes=pattern if explicit else None)
        self.mode = ClassicMode(
            engine=self,
            pattern=pattern,
            repeat_count=repeat_count,
            sequence=sequence,
            trigger_interval_s=float(self.cfg.get("game.trigger_interval_s", 0.6)),
            timeout_s=float(self.cfg.get("game.timeout_s", 1.0)),
            early_window_s=float(self.cfg.get("game.early_window_s", 0.1)),
            score_cfg=self.score_cfg,
        )
        self._begin_block("classic")
        self.screen_obj = self._screens["gameplay"]

    def begin_reaction_block(self) -> None:
        """Reaction block: press as fast as you can after a randomised
        wait. The baseline measure that replaced Classic; the research
        case lives in the mode file's docstring.

        Reads the reaction.* config block, honours the Test Mode demo
        cap, and carries two pieces of state across blocks within one
        login session as engine attributes: `_reaction_level` (which
        response window is in force) and `_reaction_best_ms` (session
        personal bests, shown in the per-trial feedback). Both reset on
        restart and at end_session (via _clear_session_carry), which
        fails in the safe direction (widest window).
        """
        from .modes.reaction import ReactionMode
        scorable = int(self.cfg.get("reaction.block_trials", 25))
        attempt_cap = int(self.cfg.get("reaction.attempt_cap", 35))
        cap = self._test_mode_trials()
        if cap is not None:
            scorable = cap
            # Same headroom the real block gets (25 -> 35), so a demo
            # with a couple of false starts still reaches Results.
            attempt_cap = cap + 10
        windows = [float(w) for w in (self.cfg.get(
            "reaction.response_windows_s", None) or [2.0, 1.5, 1.2])]
        level = getattr(self, "_reaction_level", 1)
        if not isinstance(level, int) or level < 1:
            level = 1
        level = min(level, len(windows))
        # Seed for the block's foreperiod / catch / lane order. A fixed
        # reaction.seed reproduces a block exactly; the default draws a
        # fresh one and records it (raw.csv event below plus the block
        # summary) so any block stays reproducible after the fact.
        seed_cfg = self.cfg.get("reaction.seed", None)
        try:
            seed = (int(seed_cfg) if seed_cfg is not None
                    else random.randrange(2 ** 32))
        except (TypeError, ValueError):
            seed = random.randrange(2 ** 32)
        sub_mode = str(self.cfg.get("reaction.sub_mode", "choice")).lower()
        # Fixed-foreperiod EEG variant. The shipped exponential draw
        # keeps the stimulus hazard flat ON PURPOSE, and a flat hazard
        # suppresses exactly the expectancy ramp the CNV analysis
        # needs, so EEG blocks swap in a constant wait via this flag
        # (set in config/eeg_lab.yaml, null everywhere else).
        fp_fixed_cfg = self.cfg.get("reaction.fp_eeg_fixed_s", None)
        try:
            fp_fixed = float(fp_fixed_cfg) if fp_fixed_cfg else None
        except (TypeError, ValueError):
            fp_fixed = None
        self.mode = ReactionMode(
            engine=self,
            lanes_by_hand=self.lanes_by_hand(),
            sub_mode=sub_mode,
            # Config is 1-indexed like game.pattern; the mode wants the
            # within-hand finger index.
            srt_finger=int(self.cfg.get("reaction.srt_finger", 1)) - 1,
            scorable_trials=scorable,
            attempt_cap=attempt_cap,
            fp_min_s=float(self.cfg.get("reaction.fp_min_s", 1.5)),
            fp_mean_extra_s=float(
                self.cfg.get("reaction.fp_mean_extra_s", 2.5)),
            fp_max_s=float(self.cfg.get("reaction.fp_max_s", 9.0)),
            fp_mode=str(self.cfg.get("reaction.fp_mode", "exponential")),
            catch_rate=float(self.cfg.get("reaction.catch_rate", 0.10)),
            catch_wait_s=float(self.cfg.get("reaction.catch_wait_s", 8.0)),
            anticipation_cut_ms=float(
                self.cfg.get("reaction.anticipation_cut_ms", 100)),
            lapse_ms=float(self.cfg.get("reaction.lapse_ms", 500)),
            response_window_s=windows[level - 1],
            level=level,
            max_level=len(windows),
            level_up_lapse_rate=float(
                self.cfg.get("reaction.level_up_lapse_rate", 0.10)),
            level_down_lapse_rate=float(
                self.cfg.get("reaction.level_down_lapse_rate", 0.30)),
            rest_gate_s=float(self.cfg.get("reaction.rest_gate_s", 0.3)),
            feedback_s=float(self.cfg.get("reaction.feedback_s", 1.2)),
            false_start_feedback_s=float(
                self.cfg.get("reaction.false_start_feedback_s", 1.5)),
            inter_trial_gap_s=float(
                self.cfg.get("reaction.inter_trial_gap_s", 0.5)),
            score_cfg=self.score_cfg,
            seed=seed,
            fp_fixed_s=fp_fixed,
        )
        self._begin_block("reaction")
        # The seed shaped every wait in this block, so it has to live
        # next to the data it shaped, not only in the app log.
        if self.raw_logger:
            self.raw_logger.queue_event(
                "reaction_config",
                detail=(f"seed={seed} sub_mode={sub_mode} level={level} "
                        f"window_s={windows[level - 1]}"),
                hand=self.hand_mode)
        self.screen_obj = self._screens["gameplay"]

    def begin_srt_block(self) -> None:
        """SRT block: the lab's serial reaction time task, Welber
        Marinovic's PsychoPy script replicated trial for trial. The
        research case and every timing rule live in modes/srt.py.

        The setup (timing group, learning interval, sequence) is the
        current one in the setups file the setup screen writes, kept
        once per computer (game/srt_setup.py), so the group last picked
        carries to every later participant and session until someone
        picks another. The hands are not the setup's: they
        are the session's, picked at login (both hands runs the lab's
        two-hand layout, one hand that hand's four fingers), so the task
        never asks again. The protocol counts come from the srt block
        of the config. Musical experience is asked on the setup screen
        and belongs to this login only.

        Renders on its own black screen, and has no GET READY card:
        the script opens on its own SPACE screens, and a countdown in
        front of them would be a screen the lab's task never had.
        """
        from .modes.srt import SRTMode
        from .srt_setup import SetupStore, protocol_counts, store_path
        setup = SetupStore(store_path(self.cfg)).current
        setup = dataclasses.replace(
            setup, hands=("two" if self.hand_mode == "both" else "one"))
        counts = protocol_counts(self.cfg)
        seed_cfg = self.cfg.get("srt.seed", None)
        try:
            seed = (int(seed_cfg) if seed_cfg is not None
                    else random.randrange(2 ** 32))
        except (TypeError, ValueError):
            seed = random.randrange(2 ** 32)
        tone_dir = self.cfg.resolve_path(
            self.cfg.get("srt.tone_dir", "assets/srt"))
        names = (self.cfg.get("srt.tone_files", None)
                 or ["V.wav", "B.wav", "N.wav", "M.wav"])
        labels = self.cfg.get("srt.labels", None)
        self.mode = SRTMode(
            engine=self,
            setup=setup,
            random_trials=counts["random_trials"],
            learning_blocks=counts["learning_blocks"],
            learning_reps=counts["learning_reps"],
            random_isi_ms=counts["random_isi_ms"],
            first_wait_ms=counts["first_wait_ms"],
            flash_ms=int(self.cfg.get("srt.flash_ms", 100)),
            deadline_ms=int(self.cfg.get("srt.deadline_ms", 2500)),
            anticipation_ms=int(self.cfg.get("srt.anticipation_ms", 100)),
            miss_pause_ms=int(self.cfg.get("srt.miss_pause_ms", 200)),
            feedback_ms=counts["feedback_ms"],
            recall_select_ms=int(self.cfg.get("srt.recall_select_ms", 150)),
            saved_hold_s=float(self.cfg.get("srt.saved_hold_s", 1.5)),
            stim_code=int(self.cfg.get("srt.stim_code", 30)),
            response_markers=bool(
                self.cfg.get("srt.response_markers", False)),
            tone_files=[Path(tone_dir) / str(n) for n in names],
            tone_volume=float(self.cfg.get("srt.tone_volume", 1.0)),
            tone_lead_ms=float(self.cfg.get("srt.tone_lead_ms", 0.0)),
            labels=(list(labels) if isinstance(labels, (list, tuple))
                    else None),
            musical_experience=getattr(self, "_srt_musical_experience",
                                       None),
            seed=seed,
            demo_trials=self._test_mode_trials(),
        )
        self._begin_block("srt")
        # The seed drew the random blocks and the random group's
        # intervals, so it lives next to the data it shaped.
        if self.raw_logger:
            self.raw_logger.queue_event(
                "srt_config",
                detail=(f"seed={seed} group={setup.group} "
                        f"isi_ms={int(setup.isi_ms)} "
                        f"seq={'-'.join(str(q) for q in setup.sequence)} "
                        f"setup={setup.name}"),
                hand=self.hand_mode)
        sc = (self._screens or {}).get("srt")
        if sc is not None and hasattr(sc, "on_block_start"):
            sc.on_block_start()
        self.screen_obj = sc or (self._screens or {}).get("gameplay")

    def begin_pattern_block(self) -> None:
        """Patterns block: SRTT motor sequence learning, one engine
        block = one session of "takes". The research case lives in the
        mode file's docstring. One hand plays a 12-item four-finger
        sequence; Both hands plays a 24-item sequence over all eight
        fingers, hand-balanced every cycle.

        The trained sequence comes from a seed derived from the
        participant name, so it is identical every session with no
        state file; the block seed is fresh per block (unless
        pattern.seed pins it) and drives the random-material orders
        plus which probe sequences this session uses. Both seeds are
        logged so any block is reproducible afterwards.
        """
        from .modes.pattern import PatternMode, participant_seed
        # One hand selected: the classic 12-item SOC over that hand's
        # four fingers. Both hands selected: the trained sequence spans
        # all EIGHT fingers (right lanes then left lanes, the global
        # numbering), so both hands are in the game on every take. The
        # bimanual design lives in the mode file's docstring.
        hands = self.lanes_by_hand()
        if self.hand_mode == "both":
            hand = "both"
            lanes = (hands.get("right") or []) + (hands.get("left") or [])
        else:
            hand = self.hand_mode
            lanes = hands.get(hand) or [0, 1, 2, 3]
        # A researcher's sequence file, if one is loaded, replaces the
        # generated riff and the ten-take layout. Re-read at every
        # block start, never cached: someone can edit the active file
        # between blocks, and a block must run what is on disk now or
        # say plainly that it fell back.
        plan, plan_reason = self._pattern_plan()
        refusal = pattern_file.hand_mismatch(plan, self.hand_mode)
        if refusal:
            # Refused, never remapped: a both-hands riff squeezed onto
            # four lanes is different material, and quietly changing
            # the task under a participant is how a cohort ends up
            # unusable. No block opens and no session folder is made.
            log.warning("pattern: %s", refusal)
            self.pattern_refusal = refusal
            self.show_setup()
            return
        self.pattern_refusal = ""
        p_seed = participant_seed(str(self.session.participant or ""))
        seed_cfg = self.cfg.get("pattern.seed", None)
        try:
            block_seed = (int(seed_cfg) if seed_cfg is not None
                          else random.randrange(2 ** 32))
        except (TypeError, ValueError):
            block_seed = random.randrange(2 ** 32)
        self.mode = PatternMode(
            engine=self,
            lanes=lanes,
            p_seed=p_seed,
            block_seed=block_seed,
            soc_cycles_per_block=int(
                self.cfg.get("pattern.soc_cycles_per_block", 4)),
            warmup_trials=int(self.cfg.get("pattern.warmup_trials", 12)),
            random_block_trials=int(
                self.cfg.get("pattern.random_block_trials", 48)),
            probe_pool_size=int(
                self.cfg.get("pattern.probe_pool_size", 4)),
            rsi_s=float(self.cfg.get("pattern.rsi_ms", 500)) / 1000.0,
            timeout_s=float(
                self.cfg.get("pattern.timeout_ms", 2000)) / 1000.0,
            rest_min_s=float(self.cfg.get("pattern.rest_min_s", 10)),
            long_rest_s=float(self.cfg.get("pattern.long_rest_s", 30)),
            fatigue_rest_s=float(
                self.cfg.get("pattern.fatigue_rest_s", 45)),
            fatigue_timeout_run=int(
                self.cfg.get("pattern.fatigue_timeout_run", 5)),
            session_cap_min=float(
                self.cfg.get("pattern.session_cap_min", 30)),
            short_session=bool(
                self.cfg.get("pattern.short_session", False)),
            # Flat tier points for this mode only: every correct press
            # pays Good's points whatever its speed. The mode's guard
            # rail (Boyd and Winstein; Abe 2011) is reward accuracy and
            # completion, never speed, or the speed-accuracy trade-off
            # contaminates the RT outcome. Capping only Perfect (audit
            # finding #11) left Great 6 vs Good 3 vs Late 1 on the
            # patient-visible SCORE, which still paid a 450 ms press
            # half of what a 150 ms press earned. The tier labels and
            # timing thresholds are unchanged; only the payout is
            # flattened.
            score_cfg=dataclasses.replace(
                self.score_cfg,
                perfect_points=self.score_cfg.good_points,
                great_points=self.score_cfg.good_points,
                late_points=self.score_cfg.good_points),
            demo_trials=self._test_mode_trials(),
            plan=plan,
            # A reason only when a file was there to fail: no file at
            # all is the shipped state and the study's state, and
            # labelled it "builtin_fallback" with an error, which
            # every study block then carried and the notebook warned
            # about.
            sequence_file_error=(plan_reason if plan is None
                                 and plan_reason
                                 and pattern_file.active_path(self.cfg).exists()
                                 else None),
            battery_overrides_ignored=(plan is not None
                                       and self._battery is not None),
            # The pass picks the probe riffs, so the 60 minute
            # sitting's second block plays the ones the first did not.
            battery_phase=(getattr(self, "_current_phase", "") or ""
                           if self._battery is not None else ""),
        )
        self._begin_block("pattern")
        # Both seeds shaped this block's material, so they live next to
        # the data they shaped, not only in the app log. So does the
        # schedule: which file ran is as much a property of the block
        # as the seeds are.
        if self.raw_logger:
            self.raw_logger.queue_event(
                "pattern_config",
                detail=(f"participant_seed={p_seed} "
                        f"block_seed={block_seed} hand={hand} "
                        f"short={self.mode.short_session} "
                        f"material={self.mode.block_material()} "
                        f"schedule={self.mode.schedule_id()} "
                        f"file={plan.file_name if plan else ''}"),
                hand=self.hand_mode)
        self.screen_obj = self._screens["gameplay"]

    def begin_chords_block(self) -> None:
        """Chords block: two to four fingers pressed together, quiet
        fingers scored on staying quiet, with a few single fingers
        dealt among them as the baseline (chords.size_mix). One
        engine block is a full session (five sub-blocks of 20 with
        enforced rests). The research case lives in the mode
        file's docstring; chords.* in the config says what the
        patient experiences.

        A within-hand chord stays inside one hand (cross-talk is a
        within-hand quantity); with Both selected the hands alternate
        under the paired balance rules, and the third and fifth
        sub-blocks deal CROSS-hand chords spanning both hands, which
        measure bimanual coordination on their own ladder and
        staircase. One hand selected runs exactly as before.
        """
        from .modes.chords import ChordsMode
        hands = self.lanes_by_hand()
        if self.hand_mode == "both":
            hand = "both"
            lanes = hands.get("right") or [0, 1, 2, 3]
        else:
            hand = self.hand_mode
            lanes = hands.get(hand) or [0, 1, 2, 3]
        # Fresh seed per block unless chords.seed pins one, recorded
        # below so any block's chord order and jitter stay
        # reproducible after the fact.
        seed_cfg = self.cfg.get("chords.seed", None)
        try:
            seed = (int(seed_cfg) if seed_cfg is not None
                    else random.randrange(2 ** 32))
        except (TypeError, ValueError):
            seed = random.randrange(2 ** 32)
        windows = [float(w) for w in (self.cfg.get(
            "chords.sync_windows_ms", None) or [250, 200, 150, 100])]
        self.mode = ChordsMode(
            engine=self,
            hand="right" if hand == "both" else hand,
            lanes=lanes,
            lanes_by_hand=hands if self.hand_mode == "both" else None,
            timeout_s=float(self.cfg.get("chords.timeout_s", 3.0)),
            sync_windows_ms=windows,
            hold_ms=float(self.cfg.get("chords.hold_ms", 200)),
            baseline_quiet_ms=float(
                self.cfg.get("chords.baseline_quiet_ms", 500)),
            settle_prompt_s=float(
                self.cfg.get("chords.settle_prompt_s", 5.0)),
            iti_min_s=float(self.cfg.get("chords.iti_min_s", 1.5)),
            iti_max_s=float(self.cfg.get("chords.iti_max_s", 2.5)),
            trials_per_subblock=int(
                self.cfg.get("chords.trials_per_subblock", 20)),
            subblocks=int(self.cfg.get("chords.subblocks", 5)),
            rest_between_s=float(
                self.cfg.get("chords.rest_between_s", 30)),
            fatigue_rest_s=float(
                self.cfg.get("chords.fatigue_rest_s", 120)),
            session_cap_min=float(
                self.cfg.get("chords.session_cap_min", 30)),
            score_cfg=self.score_cfg,
            seed=seed,
            demo_trials=self._test_mode_trials(),
            size_mix=self.cfg.get("chords.size_mix", None),
        )
        self._begin_block("chords")
        # The seed shaped every chord draw and jitter in this block, so
        # it lives next to the data it shaped, not only in the app log.
        if self.raw_logger:
            self.raw_logger.queue_event(
                "chords_config",
                detail=f"seed={seed} hand={hand} windows={windows}",
                hand=self.hand_mode)
        self.screen_obj = self._screens["gameplay"]

    def begin_syllables_block(self) -> None:
        """Syllables block: a syllable-matching game for children.
        One engine block is a full session (rounds of words with
        breaks, hard time cap). The research case
        lives in the mode file's docstring; syllables.* in the config
        says what the child experiences. This mode renders on its own
        screen: a word strip and falling tiles are not a lane strip.

        The word is heard and seen, then for each syllable in turn
        four written options fall down four lanes over the four
        fingers of the playing hand and the child presses the finger
        under the right one. With Both selected the hands alternate
        per WORD, so neither hand idles through a round and no word
        ever asks for both.
        """
        from .modes.syllables import SyllablesMode
        hands = self.lanes_by_hand()
        if self.hand_mode == "both":
            hand = "both"
            lanes = hands.get("right") or [0, 1, 2, 3]
        else:
            hand = self.hand_mode
            lanes = hands.get(hand) or [0, 1, 2, 3]
        # Fresh seed per block unless syllables.seed pins one, recorded
        # below so any block's word order stays reproducible.
        seed_cfg = self.cfg.get("syllables.seed", None)
        try:
            seed = (int(seed_cfg) if seed_cfg is not None
                    else random.randrange(2 ** 32))
        except (TypeError, ValueError):
            seed = random.randrange(2 ** 32)
        self.mode = SyllablesMode(
            engine=self,
            lanes=lanes,
            lanes_by_hand=hands if self.hand_mode == "both" else None,
            band=str(self.cfg.get("syllables.band", "A")),
            ioi_ms=float(self.cfg.get("syllables.beat_ioi_ms", 800)),
            words_total=int(self.cfg.get("syllables.words_per_block", 30)),
            round_size=int(self.cfg.get("syllables.round_size", 10)),
            break_s=float(self.cfg.get("syllables.break_s", 30)),
            warmup_taps=0,
            prompt=bool(self.cfg.get("syllables.prompt", True)),
            prompt_steps=tuple(
                float(x) for x in (self.cfg.get("syllables.prompt_steps")
                                   or (0.6, 0.75, 0.9))),
            prompt_floor_margin_ms=float(
                self.cfg.get("syllables.prompt_floor_margin_ms", 300)),
            attend_s=float(self.cfg.get("syllables.attend_s", 3.0)),
            tap_debounce_ms=float(
                self.cfg.get("syllables.tap_debounce_ms", 150)),
            inter_trial_gap_ms=float(
                self.cfg.get("syllables.inter_trial_gap_ms", 1300)),
            session_cap_min=float(
                self.cfg.get("syllables.session_cap_min", 20)),
            rung=int(self.cfg.get("syllables.rung", 1)),
            rung_min=int(self.cfg.get("syllables.rung_min", 1)),
            rung_max=int(self.cfg.get("syllables.rung_max", 8)),
            fall_s=list(self.cfg.get("syllables.fall_s", None) or []) or None,
            set_gap_s=float(self.cfg.get("syllables.set_gap_s", 0.8)),
            spawn_lockout_s=float(
                self.cfg.get("syllables.spawn_lockout_s", 0.25)),
            respeak_rungs=list(
                self.cfg.get("syllables.respeak_rungs", None) or []) or None,
            return_after=list(
                self.cfg.get("syllables.return_after", None) or []) or None,
            complete_s=float(self.cfg.get("syllables.complete_s", 2.8)),
            homophone_foils=bool(
                self.cfg.get("syllables.homophone_foils", False)),
            alternate_hands=bool(
                self.cfg.get("syllables.alternate_hands", True)),
            supervised=bool(self.cfg.get("syllables.supervised", True)),
            speech=dict(self.cfg.get("syllables.speech", {}) or {}),
            score_cfg=self.score_cfg,
            seed=seed,
            demo_trials=self._test_mode_trials(),
            # Who the block is for: auto reads the intake age;
            # classic is the design the study pre-registered.
            age_band=str(self.cfg.get("syllables.age_band", "auto")
                         or "auto"),
            age=getattr(self.session, "age", ""),
            sections=bool(self.cfg.get("syllables.sections", True)),
            # The fixed probe (the reading check) opens a case reader's
            # sitting only (syllables.py, PROBE; syllables_probe_on).
            probe=self.syllables_probe_on(),
            probe_only=bool(self.cfg.get("syllables.probe_only", False)),
        )
        self._begin_block("syllables")
        # The seed shaped this block's word order, so it lives next to
        # the data it shaped, not only in the app log.
        if self.raw_logger:
            self.raw_logger.queue_event(
                "syllables_config",
                detail=(f"seed={seed} hand={hand} "
                        f"band={self.mode.band} rung={self.mode.rung} "
                        f"supervised={1 if self.mode.supervised else 0} "
                        f"ioi_ms={self.mode.ioi_s * 1000.0:.0f} "
                        f"sections={1 if self.mode.sectioned else 0}"),
                hand=self.hand_mode)
        sc = self._screens.get("syllables")
        if sc is not None and hasattr(sc, "on_block_start"):
            sc.on_block_start()
        self.screen_obj = self._screens["syllables"]

    def syllables_probe_on(self) -> bool:
        """Whether this Syllables sitting opens with the reading check
        (the fixed probe). syllables.probe: case runs it for the
        dyslexia case readers only, whose codes are D01 upward (FINAL
        TRIAL RESULTS/4 Syllables case), so anyone else goes straight to
        the game instead of meeting an unexplained check with no
        feedback (Basil, 2 October 2026). true or false force it either
        way; probe_only always plays it."""
        if bool(self.cfg.get("syllables.probe_only", False)):
            return True
        setting = self.cfg.get("syllables.probe", "case")
        if isinstance(setting, str):
            word = setting.strip().lower()
            if word == "case":
                code = str(getattr(self.session, "participant", "") or "")
                return re.match(r"^[dD]\d+", code.strip()) is not None
            return word in ("true", "yes", "on", "always")
        return bool(setting)

    def begin_force_pilot_block(self) -> None:
        """Force Pilot block: visuomotor force tracking, one finger's
        continuous force flying a corridor. One engine block is a full
        session (max-press probes where needed, then runs across the
        selected hands' fingers). The research case lives in the mode
        file's docstring; force_pilot.* in the config says what the
        patient experiences. Renders on its own screen: a corridor is
        not a lane strip.

        Nothing adapts and nothing carries between blocks: the mode
        flies a fixed ladder of twelve named waves in the same order
        every time, which is what makes a second play comparable with
        the first. `_force_pilot_levels` is left empty for the same
        reason (the mode clears it), and the block seed only feeds the
        one deliberately novel level.
        """
        from .modes.force_pilot import ForcePilotMode
        hands = self.lanes_by_hand()
        seed_cfg = self.cfg.get("force_pilot.seed", None)
        try:
            seed = (int(seed_cfg) if seed_cfg is not None
                    else random.randrange(2 ** 32))
        except (TypeError, ValueError):
            seed = random.randrange(2 ** 32)
        gain = float(self.cfg.get("force_pilot.visual_gain", 1.0))
        demo_levels = [int(n) for n in (self.cfg.get(
            "force_pilot.demo_levels", None) or [1, 4, 7, 12])]
        self.mode = ForcePilotMode(
            engine=self,
            lanes_by_hand=hands,
            span_pct=float(self.cfg.get("force_pilot.span_pct", 40.0)),
            base_pct=float(self.cfg.get("force_pilot.base_pct", 8.0)),
            visual_gain=gain,
            ring_interval_s=float(
                self.cfg.get("force_pilot.ring_interval_s", 1.5)),
            ring_points=int(self.cfg.get("force_pilot.ring_points", 2)),
            exit_buzz_ms=float(
                self.cfg.get("force_pilot.exit_buzz_ms", 80.0)),
            exit_buzz_cooldown_s=float(
                self.cfg.get("force_pilot.exit_buzz_cooldown_s", 1.0)),
            probe_presses=int(
                self.cfg.get("force_pilot.probe_presses", 3)),
            probe_floor_counts=float(
                self.cfg.get("force_pilot.probe_floor_counts", 30.0)),
            probe_max_age_s=float(
                self.cfg.get("force_pilot.probe_max_age_s", 6 * 3600.0)),
            announce_s=float(
                self.cfg.get("force_pilot.announce_s", 1.8)),
            mid_rest_s=float(
                self.cfg.get("force_pilot.mid_rest_s", 15.0)),
            step_grace_s=float(
                self.cfg.get("force_pilot.step_grace_s", 0.6)),
            passes=int(self.cfg.get("force_pilot.passes", 1)),
            score_cfg=self.score_cfg,
            seed=seed,
            demo_trials=self._test_mode_trials(),
            demo_levels=demo_levels,
            short_ladder=bool(self.cfg.get("force_pilot.short_ladder",
                                           False)),
        )
        self._begin_block("force_pilot")
        # The ladder identity, the hand order and the seed that drew
        # the one novel level all live next to the data they shaped,
        # not only in the app log.
        if self.raw_logger:
            mode = self.mode
            self.raw_logger.queue_event(
                "force_pilot_config",
                detail=(f"seed={seed} ladder={mode.ladder_id} "
                        f"levels={len(mode.levels)} passes={mode.passes} "
                        f"gain={gain} hand={self.hand_mode} "
                        f"hand_order={'/'.join(mode.hand_order)}"),
                hand=self.hand_mode)
        sc = self._screens.get("force_pilot")
        if sc is not None and hasattr(sc, "on_block_start"):
            sc.on_block_start()
        self.screen_obj = self._screens["force_pilot"]

    def begin_buzz_hunt_block(self) -> None:
        """Buzz Hunt block: the vibrotactile perception suite, where
        the motors are the stimulus rather than a cue channel. One
        engine block runs the whole stage ladder (localisation at a
        fixed 150 ms pulse with catch trials and a response-window
        ladder, cross-hand distractors in bilateral play, sequence
        span with the hidden Hebb repeat, gap detection; the study's
        short form plays localisation and span). The research case
        lives in the mode file's docstring; buzz_hunt.* in the config
        says what the patient experiences. Renders on its own
        near-empty screen: a focus point is not a lane strip, and
        nothing on screen may name the target finger.

        The stimuli go out through pulse_motor and BYPASS the cue.*
        switches by design (the buzz is the stimulus, not a cue);
        after-press feedback still respects them. The window ladder's
        level (or, under the legacy buzz_hunt.duration_staircase flag,
        the staircase level) carries across blocks within one app
        session as `_buzz_hunt_window_level` / `_buzz_hunt_start_ms`
        after a COMPLETED block only, so a second block resumes where
        the first ended; a block a fault or the cap ended, and a
        restart, start at the longest window, the easy direction.
        The Hebb material comes from the participant name, so it is
        stable across sessions the way pattern mode's sequence is.
        """
        from .modes.buzz_hunt import BuzzHuntMode, participant_hebb_seed
        hands = self.lanes_by_hand()
        seed_cfg = self.cfg.get("buzz_hunt.seed", None)
        try:
            seed = (int(seed_cfg) if seed_cfg is not None
                    else random.randrange(2 ** 32))
        except (TypeError, ValueError):
            seed = random.randrange(2 ** 32)
        p_seed = participant_hebb_seed(
            str(self.session.participant or ""))
        self.mode = BuzzHuntMode(
            engine=self,
            lanes_by_hand=hands,
            participant_seed=p_seed,
            loc_trials_per_hand=int(
                self.cfg.get("buzz_hunt.loc_trials_per_hand", 32)),
            catch_rate=float(self.cfg.get("buzz_hunt.catch_rate", 0.1)),
            start_ms=float(self.cfg.get("buzz_hunt.start_ms", 300.0)),
            step_ms=float(self.cfg.get("buzz_hunt.step_ms", 40.0)),
            floor_ms=float(self.cfg.get("buzz_hunt.floor_ms", 40.0)),
            ceil_ms=float(self.cfg.get("buzz_hunt.ceil_ms", 500.0)),
            threshold_reversals=int(
                self.cfg.get("buzz_hunt.threshold_reversals", 6)),
            distractor_trials_per_hand=int(
                self.cfg.get("buzz_hunt.distractor_trials_per_hand", 8)),
            distractor_lead_ms=float(
                self.cfg.get("buzz_hunt.distractor_lead_ms", 150.0)),
            span_trials=int(self.cfg.get("buzz_hunt.span_trials", 10)),
            span_start=int(self.cfg.get("buzz_hunt.span_start", 2)),
            span_pulse_ms=float(
                self.cfg.get("buzz_hunt.span_pulse_ms", 150.0)),
            span_ioi_ms=float(
                self.cfg.get("buzz_hunt.span_ioi_ms", 400.0)),
            hebb_every=int(self.cfg.get("buzz_hunt.hebb_every", 3)),
            gap_trials_per_hand=int(
                self.cfg.get("buzz_hunt.gap_trials_per_hand", 20)),
            gap_start_ms=float(
                self.cfg.get("buzz_hunt.gap_start_ms", 200.0)),
            gap_step_ms=float(
                self.cfg.get("buzz_hunt.gap_step_ms", 25.0)),
            gap_floor_ms=float(
                self.cfg.get("buzz_hunt.gap_floor_ms", 35.0)),
            gap_short_ms=float(
                self.cfg.get("buzz_hunt.gap_short_ms", 80.0)),
            wait_lo_s=float(self.cfg.get("buzz_hunt.wait_lo_s", 0.8)),
            wait_hi_s=float(self.cfg.get("buzz_hunt.wait_hi_s", 2.2)),
            response_window_s=float(
                self.cfg.get("buzz_hunt.response_window_s", 3.0)),
            replay_item_s=float(
                self.cfg.get("buzz_hunt.replay_item_s", 1.5)),
            announce_s=float(self.cfg.get("buzz_hunt.announce_s", 2.0)),
            rest_s=float(self.cfg.get("buzz_hunt.rest_s", 3.0)),
            stage_intro_s=float(
                self.cfg.get("buzz_hunt.stage_intro_s", 5.0)),
            score_cfg=self.score_cfg,
            seed=seed,
            demo_trials=self._test_mode_trials(),
            session_cap_min=float(
                self.cfg.get("buzz_hunt.session_cap_min", 15.0)),
            loc_pulse_ms=float(
                self.cfg.get("buzz_hunt.loc_pulse_ms", 150.0)),
            window_levels_s=self._float_list(
                self.cfg.get("buzz_hunt.window_levels_s",
                             [3.0, 2.0, 1.5, 1.2])),
            window_promote=self._int_pair(
                self.cfg.get("buzz_hunt.window_promote", [6, 8]),
                (6, 8)),
            window_demote=self._int_pair(
                self.cfg.get("buzz_hunt.window_demote", [2, 4]),
                (2, 4)),
            duration_staircase=bool(
                self.cfg.get("buzz_hunt.duration_staircase", False)),
        )
        self._begin_block("buzz_hunt")
        # Both seeds shaped this block's stimuli (the block seed drew
        # the trial plans, the participant seed the Hebb material), so
        # they live next to the data they shaped.
        if self.raw_logger:
            self.raw_logger.queue_event(
                "buzz_hunt_config",
                detail=(f"seed={seed} participant_seed={p_seed} "
                        f"hand={self.hand_mode}"),
                hand=self.hand_mode)
        sc = self._screens.get("buzz_hunt")
        if sc is not None and hasattr(sc, "on_block_start"):
            sc.on_block_start()
        self.screen_obj = self._screens["buzz_hunt"]

    @staticmethod
    def _float_list(raw) -> list[float]:
        """A yaml list of numbers as floats, dropping anything that
        is not one; a scalar becomes a one-item list. Empty means
        "use the mode's own default"."""
        if raw is None:
            return []
        if not isinstance(raw, (list, tuple)):
            raw = [raw]
        out: list[float] = []
        for v in raw:
            try:
                out.append(float(v))
            except (TypeError, ValueError):
                continue
        return out

    @staticmethod
    def _int_pair(raw, default: tuple[int, int]) -> tuple[int, int]:
        """A yaml two-item list as an int pair, or the default when
        it is anything else."""
        try:
            a, b = raw
            return (int(a), int(b))
        except (TypeError, ValueError):
            return default

    def begin_echo_block(self) -> None:
        """Echo block: the explicit visuospatial span game (Simon
        says on the finger lanes). The rig plays one sequence that
        grows by an item every time the patient replays it right,
        tile light plus buzz per item, starting at one item and
        ending on the second miss (the first miss spends the game's
        spare life and replays the same length once). echo.rule
        'ladder' runs the legacy Kessels 2000 Corsi climb with its
        hidden Hebb sequence instead. The research case lives in the
        mode file's docstring; echo.* in the config says what the
        patient experiences. One hand plays its four lanes; Both
        plays sequences over all eight (a distinct bimanual construct
        the analysis never pools with unilateral spans). Keyboard
        play is a full equal: the stimulus is on screen, so nothing
        here needs the sensors.
        """
        from .modes.echo import (EchoMode, count_prior_echo_games,
                                 participant_echo_seed)
        hands = self.lanes_by_hand()
        if self.hand_mode == "both":
            lanes = (hands.get("right") or []) + (hands.get("left") or [])
        else:
            lanes = hands.get(self.hand_mode) or [0, 1, 2, 3]
        participant = str(self.session.participant or "")
        p_seed = participant_echo_seed(participant)
        seed_cfg = self.cfg.get("echo.seed", None)
        try:
            forced_seed = int(seed_cfg) if seed_cfg is not None else None
        except (TypeError, ValueError):
            forced_seed = None
        block_seed = (forced_seed if forced_seed is not None
                      else random.randrange(2 ** 32))
        rule = str(self.cfg.get("echo.rule", "simon") or "simon").lower()
        # Where this block's Simon games sit in the participant's
        # history, so the next game draws material they have not seen
        # rather than replaying game one forever. The session folder
        # this block is about to write is excluded: metadata lands at
        # block start, so without that it would count itself.
        game_index_base = 0
        if rule == "simon" and self._test_mode_trials() is None:
            game_index_base = count_prior_echo_games(
                self.cfg.resolve_path(
                    self.cfg.get("session.data_dir", "sessions")),
                participant,
                exclude_root=(self.session_paths.root
                              if self.session_paths else None))
        self.mode = EchoMode(
            engine=self,
            lanes=lanes,
            p_seed=p_seed,
            block_seed=block_seed,
            # Fallbacks mirror config/default.yaml, which now ships the
            # Simon rule: one item to start, a ceiling nobody reaches.
            # A ladder config carries its own 2 and 9.
            start_len=int(self.cfg.get("echo.start_len", 1)),
            trials_per_len=int(self.cfg.get("echo.trials_per_len", 2)),
            max_len=int(self.cfg.get("echo.max_len", 20)),
            runs=int(self.cfg.get("echo.runs", 1)),
            item_on_ms=float(self.cfg.get("echo.item_on_ms", 400)),
            ioi_ms=float(self.cfg.get("echo.ioi_ms", 800)),
            ioi_step_ms=float(self.cfg.get("echo.ioi_step_ms", 50)),
            ioi_floor_ms=float(self.cfg.get("echo.ioi_floor_ms", 600)),
            hebb_every=int(self.cfg.get("echo.hebb_every", 3)),
            idle_timeout_s=float(
                self.cfg.get("echo.idle_timeout_s", 10.0)),
            rest_s=float(self.cfg.get("echo.rest_s", 2.0)),
            fatigue_timeout_run=int(
                self.cfg.get("echo.fatigue_timeout_run", 2)),
            fatigue_rest_s=float(
                self.cfg.get("echo.fatigue_rest_s", 20.0)),
            session_cap_min=float(
                self.cfg.get("echo.session_cap_min", 10.0)),
            cumulative=bool(self.cfg.get("echo.cumulative", False)),
            score_cfg=self.score_cfg,
            demo_trials=self._test_mode_trials(),
            rule=rule,
            games=int(self.cfg.get("echo.games", 1)),
            lives=int(self.cfg.get("echo.lives", 1)),
            participant=participant,
            game_index_base=game_index_base,
            forced_seed=forced_seed,
            ioi_anchor_len=int(self.cfg.get("echo.ioi_anchor_len", 2)),
            seed_follows_game_count=bool(
                self.cfg.get("echo.seed_follows_game_count", False)),
        )
        self._begin_block("echo")
        # What shaped this block's material, next to the data it
        # shaped: the rule, the block seed (the ladder's novel draws),
        # the participant seed (the ladder's hidden stream), and the
        # game count the Simon seeds carry on from. Each game logs its
        # own index and seed as it starts (raw event echo_game).
        if self.raw_logger:
            self.raw_logger.queue_event(
                "echo_config",
                detail=(f"rule={self.mode.rule} "
                        f"games={self.mode.games} "
                        f"lives={self.mode.lives} "
                        f"game_index_base={game_index_base} "
                        f"block_seed={block_seed} "
                        f"participant_seed={p_seed} "
                        f"hand={self.hand_mode}"),
                hand=self.hand_mode)
        self.screen_obj = self._screens["gameplay"]

    def begin_adaptive_block(self) -> None:
        from .modes.adaptive import AdaptiveMode
        from ..analytics.adaptive import AdaptiveConfig
        # Fallbacks must mirror config/default.yaml so a stripped-down user
        # config inherits the same behaviour the YAML claims it does.
        ac = AdaptiveConfig(
            target_low=float(self.cfg.get("adaptive.target_low", 0.65)),
            target_high=float(self.cfg.get("adaptive.target_high", 0.80)),
            bpm_min=float(self.cfg.get("adaptive.bpm_min", 10.0)),
            bpm_max=float(self.cfg.get("adaptive.bpm_max", 240.0)),
            bpm_step=float(self.cfg.get("adaptive.bpm_step", 10.0)),
            weakness_bias=float(self.cfg.get("adaptive.weakness_bias", 2.5)),
            min_trials=int(self.cfg.get("adaptive.min_trials", 2)),
            timeout_factor=float(
                self.cfg.get("adaptive.timeout_factor", 0.90)),
            fast_start_gain=float(
                self.cfg.get("adaptive.fast_start_gain", 1.2)),
        )
        # Test Mode overrides total_trials to the demo cap. block_size
        # is left alone (4 trials per adapter re-tune is fine even in a
        # short demo - shows the BPM adjusting at least once).
        total_trials = int(self.cfg.get("game.total_trials", 40))
        cap = self._test_mode_trials()
        if cap is not None:
            total_trials = cap
        # Fresh seed per block unless adaptive.seed pins one. Without
        # this the mode always ran random.Random(0): every patient,
        # every session, every block replayed the identical cue
        # stream, so a returning patient could anticipate the opening
        # lanes and cross-session RT gains could be sequence learning
        # (the stim TIMING is periodic by design, so lane order is the
        # only unpredictable part). Same pattern as reaction/chords.
        seed_cfg = self.cfg.get("adaptive.seed", None)
        try:
            seed = (int(seed_cfg) if seed_cfg is not None
                    else random.randrange(2 ** 32))
        except (TypeError, ValueError):
            seed = random.randrange(2 ** 32)
        self.mode = AdaptiveMode(
            engine=self,
            num_lanes=self.total_lanes,
            # Floor under every finger so the weighting cannot starve a
            # strong one down to a handful of trials. Weak fingers still get
            # the most practice; every finger still ends up analysable.
            min_finger_share=float(
                self.cfg.get("adaptive.min_finger_share", 0.15)),
            total_trials=total_trials,
            block_size=int(self.cfg.get("adaptive.block_size", 4)),
            score_cfg=self.score_cfg,
            timeout_s=float(self.cfg.get("game.timeout_s", 1.0)),
            early_window_s=float(self.cfg.get("game.early_window_s", 0.1)),
            # Default mirrors config/default.yaml: 30 BPM = 2 s
            # between stimuli, a comfortable opener for impaired
            # patients. The adapter will speed up if the hit rate
            # holds above target_high (0.80).
            start_bpm=float(self.cfg.get("adaptive.start_bpm", 30)),
            adaptive_cfg=ac,
            seed=seed,
            carry_ms=float(self.cfg.get("adaptive.carry_ms", 150.0)),
        )
        self._begin_block("adaptive")
        # The seed shaped the whole cue stream, so it lives next to
        # the data it shaped (same rule as reaction and chords).
        if self.raw_logger:
            self.raw_logger.queue_event(
                "adaptive_config",
                detail=(f"seed={seed} total_trials={total_trials} "
                        f"start_bpm={self.cfg.get('adaptive.start_bpm', 30)}"),
                hand=self.hand_mode)
        self.screen_obj = self._screens["gameplay"]

    def begin_mirror_block(self) -> None:
        """Mirror, bilateral synchronous pressing (not mirror therapy:
        no mirror is involved; mirror.py says why). Both hands' same
        finger fire at once; the player has to land both presses in
        the timing window, and within mirror.max_async_ms of each
        other, for the trial to count. Forces hand_mode="both" because
        a one-hand Mirror block does not exist.

        Cadence + finger order are driven by the challenge-point
        adaptive engine just like AdaptiveMode: weakness-weighted
        random picks, BPM speeds up or down based on hit rate +
        press quality + RT utilisation. Starts slower than the
        unimanual modes because synchronised bilateral movement is
        harder to sustain.
        """
        from .modes.mirror import MirrorMode
        from ..analytics.adaptive import AdaptiveConfig
        # Force bilateral. If the patient came in with a unilateral
        # config we override and rebuild the detectors + lane strips
        # so the gameplay screen shows all 8 tiles.
        if self.hand_mode != "both":
            self.hand_mode = "both"
            self.cfg.data.setdefault("bilateral", {})["hand"] = "both"
            self.session.hand = "both"
            self._build_detectors()
            for key in ("gameplay", "rhythm"):
                sc = self._screens.get(key)
                if sc and hasattr(sc, "rebuild_lanes"):
                    sc.rebuild_lanes()
        # Pattern reuses game.pattern (a list of within-hand finger
        # indices). For mirror this acts as the eligible-finger pool
        # the adapter draws from. A therapist who narrows the pattern
        # to [0, 1] gets random index-or-middle trials instead of all
        # four fingers. max_lanes=4 because mirror addresses fingers
        # on a single hand (the same finger fires on BOTH hands), not
        # the full bilateral 0..7 lane space.
        finger_pattern = self._parse_pattern(
            self.cfg.get("game.pattern", "1,2,3,4"),
            max_lanes=4,
        )
        if not finger_pattern:
            finger_pattern = [0, 1, 2, 3]
        repeat_count = int(self.cfg.get("game.repeat_count", 8))
        cap = self._test_mode_trials()
        if cap is not None and finger_pattern:
            from math import ceil
            repeat_count = max(1, ceil(cap / len(finger_pattern)))
        # Mirror reads the adaptive.* keys for the controller, the
        # same values Adaptive plays, and its own mirror.start_bpm,
        # mirror.max_async_ms and mirror.seed. (A comment here once
        # promised separate mirror.* controller keys; the code never
        # read any.)
        ac = AdaptiveConfig(
            target_low=float(self.cfg.get("adaptive.target_low", 0.65)),
            target_high=float(self.cfg.get("adaptive.target_high", 0.80)),
            bpm_min=float(self.cfg.get("adaptive.bpm_min", 10.0)),
            bpm_max=float(self.cfg.get("adaptive.bpm_max", 240.0)),
            bpm_step=float(self.cfg.get("adaptive.bpm_step", 10.0)),
            weakness_bias=float(self.cfg.get("adaptive.weakness_bias", 2.5)),
            min_trials=int(self.cfg.get("adaptive.min_trials", 2)),
            timeout_factor=float(self.cfg.get("adaptive.timeout_factor",
                                              0.90)),
            fast_start_gain=float(
                self.cfg.get("adaptive.fast_start_gain", 1.2)),
        )
        # Mirror starts slower than Adaptive: 24 BPM gives a 2.25 s
        # window against Adaptive's 1.8 s at 30 BPM, since both hands
        # must land. Cues come about 1.5 s apart all the same, because
        # the rest after a trial is capped at 1 s from its close
        # (MirrorMode.MAX_REST_S): here the pace sets the window more
        # than the cue rate.
        start_bpm = float(self.cfg.get("mirror.start_bpm", 24.0))
        # Fallback timing knobs for the rare case where the adapter
        # path can't be used (math safety net only - the live mode
        # always reads from the adapter).
        trigger = float(self.cfg.get("game.trigger_interval_s", 1.2)) + 0.3
        timeout = float(self.cfg.get("game.timeout_s", 1.0)) + 0.3
        # mirror.seed reproduces a block's finger order exactly; the
        # default draws a fresh one and records it (raw.csv event
        # below plus the block summary), the reaction convention.
        # With one fixed seed every block a participant played
        # without a miss replayed the same finger order.
        seed_cfg = self.cfg.get("mirror.seed", None)
        try:
            seed = (int(seed_cfg) if seed_cfg is not None
                    else random.randrange(2 ** 32))
        except (TypeError, ValueError):
            seed = random.randrange(2 ** 32)
        self.mode = MirrorMode(
            engine=self,
            min_finger_share=float(
                self.cfg.get("adaptive.min_finger_share", 0.15)),
            pattern=finger_pattern,
            repeat_count=repeat_count,
            trigger_interval_s=trigger,
            timeout_s=timeout,
            early_window_s=float(self.cfg.get("game.early_window_s", 0.1)),
            score_cfg=self.score_cfg,
            adaptive_cfg=ac,
            start_bpm=start_bpm,
            max_async_ms=float(self.cfg.get("mirror.max_async_ms", 350.0)),
            seed=seed,
        )
        self._begin_block("mirror")
        if self.raw_logger:
            self.raw_logger.queue_event(
                "mirror_config", detail=f"seed={seed}",
                hand=self.hand_mode)
        self.screen_obj = self._screens["gameplay"]

    def begin_rhythm_block(self, beatmap) -> None:
        from .modes.rhythm import RhythmMode
        rw = RhythmWindows(
            perfect_ms=float(self.cfg.get("rhythm.perfect_ms", 50)),
            great_ms=float(self.cfg.get("rhythm.great_ms", 100)),
            good_ms=float(self.cfg.get("rhythm.good_ms", 175)),
            miss_ms=float(self.cfg.get("rhythm.miss_ms", 300)),
        )
        # Test Mode trims the beatmap to its first N notes so the song
        # demo finishes quickly. The audio still plays the full track,
        # but the rhythm trial loop ends after the last beat in the
        # trimmed beatmap - so the supervisor sees the full pipeline
        # (countdown -> falling notes -> hits -> results) in under
        # a minute without sitting through a 3-minute song.
        cap = self._test_mode_trials()
        if (cap is not None and getattr(beatmap, "notes", None)
                and len(beatmap.notes) > cap):
            beatmap.notes = beatmap.notes[:cap]
        # Pre-shift snapshot for Retry on a songless chart (metronome
        # click track, librosa fallback or a procedural map): there is
        # no file to re-extract from, so the chart itself is the only
        # way to rebuild the block. Taken BEFORE RhythmMode applies
        # the pre_song_lead shift, so a retry does not compound it.
        try:
            self._last_rhythm_bpm = float(getattr(beatmap, "bpm", 0.0))
            self._last_rhythm_notes = [
                (float(n.t), int(n.lane), str(getattr(n, "kind", "tap")))
                for n in (beatmap.notes or [])]
        except (TypeError, AttributeError, ValueError):
            self._last_rhythm_bpm = 0.0
            self._last_rhythm_notes = []
        self.mode = RhythmMode(
            engine=self, beatmap=beatmap, windows=rw, score_cfg=self.score_cfg,
        )
        # Same test-mode trim the GET READY card gets, applied to the
        # in-timeline countdown so a demo song starts as fast as a demo
        # block does.
        if self._test_mode_trials() is not None:
            self.mode._countdown_s = min(self.mode._countdown_s, 1.5)
        self._begin_block("rhythm")
        # Snapshot the full note grid (post pre-song-lead shift, so the
        # times match what log_rhythm_hit records). finish_block uses
        # it to stamp the chart's own spacing variability next to the
        # patient's, so a tap-variability number can be read against
        # the chart it was played on instead of conflating the two.
        try:
            self._rhythm_chart_note_times_s = sorted(
                float(n.t) for n in (beatmap.notes or []))
        except (TypeError, AttributeError):
            self._rhythm_chart_note_times_s = []
        self.screen_obj = self._screens["rhythm"]
        # Remember the beatmap so the Retry button on results can
        # rebuild this exact session. Storing the source song path +
        # difficulty rather than the mutated beatmap object so the
        # pre_song_lead time-shift doesn't compound on each retry.
        self._last_rhythm_song = beatmap.song
        self._last_rhythm_difficulty = beatmap.difficulty
        self._last_rhythm_title = beatmap.title

    def retry_last_block(self) -> None:
        """Re-run the most recent block (same mode, same config, same
        rhythm track if applicable). Called from the Retry button on
        the results screen. Falls through to mode select if we can't
        figure out what to re-run."""
        kind = getattr(self, "current_block", None)
        if kind == "classic":
            self.begin_classic_block()
            return
        if kind == "adaptive":
            self.begin_adaptive_block()
            return
        if kind == "mirror":
            self.begin_mirror_block()
            return
        if kind == "reaction":
            self.begin_reaction_block()
            return
        if kind == "srt":
            self.begin_srt_block()
            return
        if kind == "pattern":
            self.begin_pattern_block()
            return
        if kind == "chords":
            self.begin_chords_block()
            return
        if kind == "syllables":
            self.begin_syllables_block()
            return
        if kind == "force_pilot":
            self.begin_force_pilot_block()
            return
        if kind == "buzz_hunt":
            self.begin_buzz_hunt_block()
            return
        if kind == "echo":
            self.begin_echo_block()
            return
        if kind == "rhythm":
            song = getattr(self, "_last_rhythm_song", None)
            difficulty = getattr(self, "_last_rhythm_difficulty", "medium")
            if song:
                # Rebuild the beatmap fresh so the pre_song_lead shift
                # applies to clean note times. extract_beatmap falls
                # back to a procedural metronome map if librosa can't
                # parse the file, so this is safe even if the audio
                # file is gone.
                from ..audio.beatmap import extract_beatmap
                bm = extract_beatmap(
                    song,
                    difficulty=difficulty,
                    num_lanes=self.total_lanes,
                )
                self.begin_rhythm_block(bm)
                return
            notes = getattr(self, "_last_rhythm_notes", None)
            if notes:
                # No song file (metronome click track or procedural
                # map): rebuild the exact chart from the pre-shift
                # snapshot. Falling through to game select here used
                # to make Retry silently do nothing for click-track
                # blocks although the chart is fully reproducible.
                from ..audio.beatmap import Beatmap, Note
                bm = Beatmap(
                    title=str(getattr(self, "_last_rhythm_title",
                                      "Procedural")),
                    bpm=float(getattr(self, "_last_rhythm_bpm", 0.0)
                              or 60.0),
                    song=None,
                    difficulty=difficulty,
                    notes=[Note(t=t, lane=lane, kind=k)
                           for t, lane, k in notes],
                )
                self.begin_rhythm_block(bm)
                return
        # Unknown / no prior block. Drop back to mode select so the
        # user can pick something concretely.
        self.show_mode_select()

    def _feedback_markers_on(self, mode: str | None) -> bool:
        """Whether blocks of `mode` send the 140/141/142 bytes.

        The lab names the modes where the feedback stands on its own.
        Every byte holds the line for pulse plus gap (20 ms), and a
        feedback byte 800 ms after a press lands among the next
        trial's stimulus and press in the fast modes: syllables' 800
        ms trial gap puts it on the next stimulus exactly. There it
        would push those bytes late in the recording, which costs the
        stimulus- and response-locked analyses more than FRN gains.
        """
        value = self.cfg.get("eeg.feedback_markers", False)
        if isinstance(value, (list, tuple, set)):
            return mode is not None and mode in {str(m) for m in value}
        return bool(value)

    def _begin_block(self, name: str) -> None:
        # The login session's first game opens the session on the
        # recording. Sent before this block's loggers open, so it stays
        # out of raw.csv as a session-level byte always has.
        if getattr(self, "_eeg_session_pending", False):
            self.eeg_session_start()
        self.current_block = name
        self._eeg_feedback_markers = self._feedback_markers_on(name)
        self._eeg_wrong_sent = set()
        self._eeg_hand_sent = set()
        # Fresh phrase deck per block, seeded from who is playing and
        # which block this is, so the same participant replaying the
        # same block sees the same wording in the same order. A
        # session that is analysed later can therefore be reproduced
        # down to the words that were on the screen.
        self._phrase_block_n = getattr(self, "_phrase_block_n", 0) + 1
        self._phrases = feedback_bank.PhraseDeck()
        self._phrase_rng = random.Random(
            f"{self.session.participant}|{name}|{self._phrase_block_n}")
        self._pending_feedback = []
        # ONE pre-play prep, every mode: a single 3-second GET READY
        # countdown between pressing start and the game beginning.
        # Gameplay-screen modes (classic / adaptive / mirror /
        # reaction / pattern / chords) show it on the gameplay screen;
        # syllables shows the same card on its own screen. Rhythm runs
        # the same 3 seconds inside its own mode (the countdown there
        # is welded to the note-fall timeline), reading the same
        # config key. Research gating rides INSIDE the prep rather
        # than stacking on it: chords accumulates its baseline-quiet
        # clock during the countdown (mode.prep_tick), so a hand that
        # settled during the prep fires its first chord at zero. Test
        # mode trims the countdown so quick demos stay quick.
        countdown_t: float | None = None
        if name in ("classic", "adaptive", "mirror", "reaction",
                    "pattern", "chords", "syllables", "force_pilot",
                    "buzz_hunt", "echo"):
            secs = float(self.cfg.get("game.start_countdown_s", 3.0))
            # The sitting's first game waits longer before its first
            # trial: the one player who ran a sitting alone asked for a
            # pause there (3 November 2026).
            if int(getattr(self, "_session_games", 0)) == 0:
                secs = max(secs, float(self.cfg.get("game.first_countdown_s", 8.0)))
            # The instruction said aloud as the card opens, with the card
            # held until it has been said (instructions.spoken).
            spoken_text = None
            if self.cfg.get("instructions.spoken", False):
                from ..audio import spoken
                spoken_text = spoken.lines_for(name)
                if spoken_text:
                    secs = max(secs, spoken.seconds_for(spoken_text) + 1.5)
            if self._test_mode_trials() is not None:
                secs = min(secs, 1.5)
            key = {"syllables": "syllables",
                   "force_pilot": "force_pilot",
                   "buzz_hunt": "buzz_hunt"}.get(name, "gameplay")
            sc = self._screens.get(key)
            if sc is not None and hasattr(sc, "start_countdown"):
                sc.start_countdown(secs)
                if spoken_text:
                    from ..audio import spoken
                    if getattr(self, "_speaker", None) is None:
                        self._speaker = spoken.Speaker()
                    self._speaker.speak(spoken_text)
                # Captured for the GET READY marker below: the loggers
                # are not open yet, so the marker itself has to wait,
                # but its t_event must be the real countdown onset.
                countdown_t = time.perf_counter()
        self.session.started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        # Which battery step this block fulfils, if any. Stamped here,
        # in the one path every starter takes, so NEXT UP, the hub and
        # Retry all record the same thing. A battery block also
        # refreshes the config snapshot: the short-form keys are on
        # the live config and the block's own metadata must show
        # them, not the standard counts the engine booted with.
        try:
            self.session.battery = self._battery_stamp()
        except Exception:
            self.session.battery = {}
        if getattr(self, "_protocol_launch_idx", None) is not None:
            if self.session.battery:
                self._protocol_launch_idx = None
            else:
                # A different game opened while a step was launched
                # (a pick from the hand picker after a refusal): that
                # step never ran, so it is pending again.
                self._rewind_protocol_launch()
        if getattr(self, "_battery", None) is not None \
                and not self.session.battery:
            # A free pick while a battery is on is not a battery block,
            # and its trials.csv phase column must not say it is. The
            # phase used to stay at the last step's value until the
            # battery ended.
            self._current_phase = ""
        # Every block records the config it actually ran with. It was
        # only refreshed for battery blocks, so a Settings change after
        # launch (the cue switches, which change the stimulus codes) or
        # a port picked in the EEG picker never reached an ordinary
        # block's metadata.json. The input source is refreshed for the
        # same reason: a reconnect replaces it.
        self.session.config_snapshot = copy.deepcopy(self.cfg.data)
        self.session.source_name = getattr(getattr(self, "source", None),
                                           "name", "?")
        self.score = 0
        self.hits = 0
        self.misses = 0
        # The vs-last chip belongs to a FINISHED game; a stale one
        # from the previous block must not survive into this one's
        # results if the lookup there fails.
        self.vs_last = None
        # Fresh streak per block so encouragement popups fire again and a
        # leftover miss streak from the previous block doesn't trigger
        # recovery mode on the first trial.
        self.hit_streak = 0
        self.miss_streak = 0
        self._streak_fired.clear()
        # Performance-counter anchor so log_trial can compute the
        # block-relative time for each trial without re-parsing
        # started_at (which is wall-clock and resolution-limited).
        self._block_t0 = time.perf_counter()
        # Block-summary aggregates that get written into metadata.json
        # at finish_block so the analyst has a quick read of the block
        # alongside the raw trial / sample CSVs.
        self._block_peak_streak = 0
        self._block_rt_sum = 0.0
        self._block_rt_count = 0
        self._block_bpm_min: float | None = None
        self._block_bpm_max: float | None = None
        # Wrong-finger press counters. classic / adaptive count any trial
        # whose `had_incorrect_press` is TRUE. Rhythm counts every
        # spurious press logged by log_rhythm_unmatched (presses on a
        # lane that had no scheduled note in the press window).
        self._block_wrong_press_trials = 0
        self._block_rhythm_spurious_presses = 0
        # Idle-press counter: presses that landed in classic / adaptive
        # while NO trial was active (between stims). Counts only when
        # an idle penalty actually applied. Useful for the thesis stats:
        # a high number alongside a low hit rate signals the patient
        # was trying to game the system.
        self._block_idle_presses = 0
        # Per-lane stats accumulated over the current block, surfaced
        # on the Results screen as two bar charts (mean RT per lane,
        # miss + wrong-press count per lane). The Results screen
        # reads these directly so the engine is the single source of
        # truth and the screen doesn't have to re-parse the trial CSV.
        # Keys are lane indices (0..3 unilateral, 0..7 bilateral).
        self._per_lane_rts: dict[int, list[float]] = {}
        self._per_lane_misses: dict[int, int] = {}
        # `wrong` here means "this lane was the target but the patient
        # missed OR pressed a wrong finger first". Sum of per-trial
        # wrong-press events plus timeout misses gives a clean "how
        # often did THIS finger let the patient down" count.
        self._per_lane_wrong: dict[int, int] = {}
        # Per-lane peak-force samples for the block summary. Same keys
        # as the other per-lane dicts.
        self._per_lane_peak_force: dict[int, list[float]] = {}
        self._per_lane_impulse: dict[int, list[float]] = {}
        # Mirror's clean-hit |right - left| press gaps, reset per block
        # (see log_trial and the mirror block_summary section).
        self._mirror_gaps_ms: list[float] = []
        self._mirror_right_rts_ms: list[float] = []
        self._mirror_left_rts_ms: list[float] = []
        # Miss-force + loud-trial counters reset per block so the Results
        # screen reports THIS block, matching how hits / misses reset
        # above. The audio gain is forced back to normal in case the
        # previous block ended mid-loud-trial.
        self._force_window_start = None
        self._force_window_end = None
        self._force_window_peak = {}
        self._force_window_saw_samples = False
        self._force_window_trial_id = None
        self._miss_force_total = 0.0
        self._miss_force_count = 0
        self._trials_fired = 0
        self._block_stim_failures = 0
        self._last_stim_delivered = None
        self._last_stim_t_perf = None
        self._reset_block_drops()
        self._block_pause_count = 0
        self._block_paused_s = 0.0
        # Prep skips reset per block like the pause counters, so the
        # summary reports THIS block's skips.
        self._prep_skips = 0
        self._prep_skip_events = []
        self._prep_skipped_s = 0.0
        self._skip_chip_rect = None
        self._loud_trials_by_id = {}
        self._block_loud_trials = 0
        self._last_stim_timeout_ms = None
        self._last_stim_bpm = None
        self._last_stim_in_recovery = None
        if self.audio is not None:
            self.audio.set_trial_gain(1.0)
        # Drift-sampler bookkeeping. Across-block lists stay populated
        # for the lifetime of the session (so fatigue_slope can run on
        # block N looking back at blocks 1..N-1). The drift-samples
        # dict is per-block so each block reports its own drift slope.
        self._drift_samples: dict[tuple[str, int], list[tuple[float, float]]] = {}
        self._last_drift_sample_t = None
        self._rhythm_press_times_s = []
        self._rhythm_beat_times_s = []
        self._rhythm_signed_offsets_ms = []
        self._open_loggers()
        # Block-boundary and GET READY markers, sent after the loggers
        # open so their raw.csv rows land in this block's file.
        # t_event still carries the real onsets captured above. Rhythm
        # has no countdown card here (it welds the same seconds into
        # its note-fall lead-in), so its GET READY marker anchors to
        # the block start, which is when that lead-in begins.
        self._eeg_send(eeg_trigger.block_code(name, "start"),
                       t_event=self._block_t0)
        # The SRT has no GET READY card (it opens on the lab script's
        # own SPACE screens), so no byte 20 for it: that would name a
        # card that was never shown.
        if name != "srt":
            self._eeg_send(eeg_trigger.CODES["prep_countdown"],
                           t_event=(countdown_t if countdown_t is not None
                                    else self._block_t0))
        # Reset detectors at block start so old baselines don't leak in.
        for d in self.detectors.values():
            d.reset()
        # reset() clears the baseline to None, which would undo the priming
        # apply_calibration did and hand back the settling window it exists
        # to remove. Without this, a block that starts with the hand off the
        # pads seeds the baseline from the empty device; the hand landing
        # then reads as a rise, and until the EMA catches up (about 10 s at
        # the shipped alpha) the effective trigger is the resting load lower
        # than intended. The first trials of the block would run under a
        # different threshold from the rest.
        self._prime_baselines()

    def _open_loggers(self) -> None:
        data_dir = self.cfg.resolve_path(self.cfg.get("session.data_dir", "sessions"))
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        self.session_paths = SessionPaths.for_session(
            Path(data_dir), self.session.participant,
            mode=self.current_block,
        )
        self.trial_logger = TrialLogger(self.session_paths.trials_csv)
        n_total = (8 if self.hand_mode == "both"
                   else int(self.cfg.get("fsr.num_sensors_per_hand", 4)))
        self.raw_logger = RawLogger(self.session_paths.raw_csv, num_sensors=n_total)
        self.raw_logger.start()
        self.raw_logger.queue_event("block_start", detail=self.current_block,
                                     hand=self.hand_mode)
        # Make last_session_root available immediately so a crash mid-
        # block still leaves a recoverable path. Note that this also
        # means the results screen has a path to show even when the
        # save itself failed downstream.
        self.last_session_root = str(self.session_paths.root)
        # Write an initial metadata.json so a hard kill mid-block still
        # leaves a recoverable record. The file is rewritten at
        # finish_block or _abandon_if_in_block. notes describes the
        # current state so a researcher reading the folder knows whether
        # the session was abandoned, crashed, or completed.
        self.session.notes = "block in progress (auto-save)"
        self.session.finished_at = ""
        # The auto-save must only ever describe THIS block. Without
        # the reset it carried the PREVIOUS block's block_summary,
        # calibration and eeg snapshot (even across two patients), so
        # a hard kill left a wrong but plausible forensic record: a
        # crashed reaction block whose metadata read status
        # 'completed' with another block's aggregates next to
        # notes='block in progress'.
        self.session.block_summary = {"block": self.current_block,
                                      "status": "in_progress"}
        self._stamp_calibration()
        try:
            self.session.save(self.session_paths.metadata_json)
        except Exception as e:
            log.warning("Could not write initial metadata: %s", e)
        log.info("Saving session to: %s", self.session_paths.root)

    def _close_loggers(self) -> None:
        if self.raw_logger:
            try:
                self.raw_logger.stop()
            except Exception:
                pass
            self.raw_logger = None
        if self.trial_logger:
            try:
                self.trial_logger.close()
            except Exception:
                pass
            self.trial_logger = None

    def _stamp_calibration(self) -> None:
        """Record which calibration this block ran under. Written into
        metadata.json so the analysis can convert counts to force and
        state the thresholds without guessing."""
        # EEG marker-channel health for this block: backend, pulse and
        # gap widths, code-map version, failure counts. An analyst can
        # judge from metadata.json alone whether the block's marker
        # record is trustworthy or degraded, and from when.
        markers = getattr(self, "markers", None)
        self.session.eeg = markers.status() if markers is not None else {}
        # Which ActiView recording this game belongs to, and whether the
        # file was in sessions/eeg/ yet: the pairing the analysis needs,
        # written where it cannot get separated from the game.
        recording, found = (self.eeg_recording_status()
                            if hasattr(self, "session") else (None, False))
        if recording:
            self.session.eeg["recording_file"] = recording
            self.session.eeg["recording_folder"] = "eeg"
            self.session.eeg["recording_present"] = bool(found)
        # The stimulus-path delays and the marker-to-stimulus offset
        # per event class, so an epoch locked to a byte can be shifted
        # to the stimulus the patient got. Recorded for every block,
        # EEG or not: the same constants say when the buzz was felt.
        lat = self.latency_settings()
        self.session.eeg["latency"] = {
            "buzzer_ms": lat.buzzer_ms,
            "visual_ms": lat.visual_ms,
            "tone_ms": lat.tone_ms,
            "measured": lat.measured,
            "measured_on": lat.measured_on,
        }
        self.session.eeg["marker_offsets_ms"] = eeg_trigger.marker_offsets(
            lat.buzzer_ms, lat.visual_ms, lat.tone_ms)
        prof = getattr(self, "calibration_profile", None)
        if prof is None:
            self.session.calibration = {}
        else:
            try:
                self.session.calibration = prof.summary()
            except Exception as e:
                log.warning("could not summarise calibration: %s", e)
                self.session.calibration = {}
        # The summary above is the last-applied profile, which in a
        # bilateral session is only one hand. Session max presses are
        # per hand and the force targets of a continuous block depend
        # on them, so both hands' values are stamped explicitly.
        by_hand = {}
        for hand, p in (getattr(self, "calibration_profiles", None)
                        or {}).items():
            if p is not None and getattr(p, "has_max_press", None) \
                    and p.has_max_press():
                by_hand[hand] = {
                    "max_press": [round(v, 1) for v in p.max_press],
                    "measured_at": p.max_press_measured_at,
                }
        if by_hand:
            if not isinstance(self.session.calibration, dict):
                self.session.calibration = {}
            self.session.calibration["max_press_by_hand"] = by_hand
        # Same reasoning, carried the rest of the way. The flat keys
        # above (empty, resting, press, gap, on_delta, off_delta) are
        # also one hand's, and the quick calibration screen always runs
        # left then right, so the stamp was always the right hand and
        # the left hand's profile never reached metadata.json at all.
        # Every bilateral block then lost one hand to the analysis:
        # force normalisation, the cross-talk matrix and the inter-hand
        # comparison all fall back to uncalibrated for the missing
        # side. Both profiles go under "by_hand"; the flat keys stay
        # where they are so saves written before this change and the
        # readers that expect them keep working.
        profiles_by_hand = {}
        for hand, p in (getattr(self, "calibration_profiles", None)
                        or {}).items():
            if p is None:
                continue
            try:
                profiles_by_hand[hand] = p.summary()
            except Exception as e:
                log.warning("could not summarise %s calibration: %s",
                            hand, e)
        if profiles_by_hand:
            if not isinstance(self.session.calibration, dict):
                self.session.calibration = {}
            self.session.calibration["by_hand"] = profiles_by_hand

    def _build_block_summary(self, status: str) -> dict:
        """Aggregates that go into metadata.json so an analyst can grok
        a block at a glance without loading trials.csv. `status` is
        "completed" or "abandoned"."""
        n = self.hits + self.misses
        hit_rate = (self.hits / n) if n > 0 else 0.0
        duration_s = None
        t0 = getattr(self, "_block_t0", None)
        if t0 is not None:
            duration_s = round(time.perf_counter() - t0, 3)
        rt_count = getattr(self, "_block_rt_count", 0)
        avg_rt_ms = None
        if rt_count > 0:
            avg_rt_ms = round(self._block_rt_sum / rt_count, 1)
        summary: dict = {
            "block": self.current_block,
            "status": status,
            "trials": n,
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": round(hit_rate, 3),
            "final_score": self.score,
            # The peak is taken from the streak BEFORE each trial, so a
            # best run still going when the block ends is one short
            # there; the live count finishes it.
            "peak_streak": max(getattr(self, "_block_peak_streak", 0),
                               getattr(self, "hit_streak", 0)),
            "avg_rt_ms": avg_rt_ms,
            "duration_s": duration_s,
            # Wrong-finger activity. classic / adaptive: trials where a
            # non-target lane was pressed. rhythm: total spurious
            # presses (presses with no nearby scheduled note). Both
            # zero is the "no wrong-finger errors" outcome.
            "wrong_press_trials": getattr(
                self, "_block_wrong_press_trials", 0),
            "rhythm_spurious_presses": getattr(
                self, "_block_rhythm_spurious_presses", 0),
            # Idle / between-trial presses in classic / adaptive that
            # cost the patient points. Provides a quick "did the
            # patient try to game the scoring" signal for the thesis.
            "idle_presses": getattr(self, "_block_idle_presses", 0),
        }
        # Miss-force capture, persisted so the analysis never depends
        # on someone photographing the results screen. Same unit
        # context as peak_force_n (see force_unit below).
        mf_total = getattr(self, "_miss_force_total", 0.0)
        mf_count = getattr(self, "_miss_force_count", 0)
        summary["miss_force"] = {
            "window_ms": getattr(self, "_force_window_ms", None),
            "total": round(mf_total, 3),
            "n_misses": mf_count,
            "mean_per_miss": (round(mf_total / mf_count, 3)
                               if mf_count > 0 else None),
        }
        # Loudness-variation bookkeeping: how many trials actually
        # played boosted this block, next to the configured schedule,
        # so an analyst can verify the manipulation ran as intended.
        # Buzzer cue delivery. Non-zero means the hardware stopped
        # accepting stim commands mid-block, so some trials had no
        # vibration cue and must not be read as ordinary misses.
        summary["stim_cue_failures"] = getattr(
            self, "_block_stim_failures", 0)
        # Sensor dropouts. drops > 0 means part of this block was
        # played with a board away; the trials it ate carry
        # error_type device_drop and are out of hits and misses.
        summary["connection"] = self._connection_summary()
        # Pauses. duration_s above is wall-clock including any pause,
        # so subtract paused_total_s for actual time on task.
        summary["pauses"] = getattr(self, "_block_pause_count", 0)
        summary["paused_total_s"] = round(
            getattr(self, "_block_paused_s", 0.0), 3)
        # Waits somebody cut short: the shared GET READY prep plus
        # whatever the mode itself was waiting through. A rest that
        # protects a measurement can be skipped like any other, so
        # the count has to be here in every block summary, not only
        # in the modes that happen to report it.
        summary["skipped_waits"] = self.skipped_wait_summary()
        summary["loud_trials"] = {
            "n": getattr(self, "_block_loud_trials", 0),
            "configured_fraction": getattr(
                self, "_loud_trial_fraction", None),
            "boost": getattr(self, "_loud_trial_boost", None),
        }
        # Which track a rhythm block actually played. Config records
        # the difficulty default but not the runtime song choice.
        if self.current_block == "rhythm":
            bm = getattr(self.mode, "beatmap", None) if self.mode else None
            n_notes = None
            bpm_val = None
            if bm is not None:
                try:
                    n_notes = len(getattr(bm, "notes", []) or [])
                    raw_bpm = getattr(bm, "bpm", None)
                    bpm_val = (round(float(raw_bpm), 1)
                               if raw_bpm is not None else None)
                except (TypeError, ValueError):
                    pass
            summary["song"] = {
                "title": (getattr(bm, "title", None)
                           or getattr(self, "_last_rhythm_title", None)),
                "difficulty": (getattr(bm, "difficulty", None)
                                or getattr(self,
                                           "_last_rhythm_difficulty",
                                           None)),
                "bpm": bpm_val,
                "n_notes": n_notes,
                "song_path": (str(getattr(bm, "song", "") or "")
                               or None),
                # Which chart: the frozen study file or one built from
                # the audio, with a hash of its notes either way, so two
                # blocks can be shown to have played the same chart.
                "chart": self._rhythm_chart_record(bm),
            }
            # Where the buzz sat relative to the beat this block, and
            # where the adaptive lead started and ended, so the
            # notebook can recover the real buzz-to-beat offset per
            # note without re-deriving it from config.
            tactile = getattr(self.mode, "tactile_summary", None) \
                if self.mode else None
            if callable(tactile):
                try:
                    summary["tactile_cue"] = tactile()
                except Exception as e:
                    log.warning("rhythm tactile summary failed: %s", e)
            # What the audio actually was and the offset every score
            # was corrected by, so the analysis reads what happened
            # rather than the configured constant.
            audio_fn = getattr(self.mode, "audio_summary", None) \
                if self.mode else None
            if callable(audio_fn):
                try:
                    summary["song"].update(audio_fn())
                except Exception as e:
                    log.warning("rhythm audio summary failed: %s", e)
        # Reaction-only context: the mode's own outcome tallies and
        # distribution stats (median, anticipation diagnostic, seed).
        # These cannot be rebuilt from hits / misses because false
        # starts and catch trials deliberately bypass those counters.
        if self.current_block == "reaction" and self.mode is not None:
            stats_fn = getattr(self.mode, "block_stats", None)
            if callable(stats_fn):
                try:
                    summary["reaction"] = stats_fn()
                except Exception as e:
                    log.warning("reaction block stats failed: %s", e)
        # Mirror-only context: the coordination measure the mode
        # exists to train. Neither hits/misses nor the per-lane RT
        # histogram (lanes 0-3 only, since both hands' copies of a
        # finger collapse onto one row) can show whether the two
        # hands were IN SYNC, only whether the later press was fast.
        # gaps_ms is the |right - left| press-latency gap on every
        # CLEAN BOTH-PRESSED PAIR this block (see log_trial): pairs
        # the synchrony gate downgraded to Miss are included, because
        # excluding them would censor every gap over max_async_ms and
        # bias the measure. That means n_clean_pairs can exceed hits,
        # which is correct and must be labelled as pairs, not "synced
        # hits" (the old name claimed a subset of hits and confused
        # every consumer that compared the two).
        if self.current_block == "mirror":
            gaps = getattr(self, "_mirror_gaps_ms", [])
            r_rts = getattr(self, "_mirror_right_rts_ms", [])
            l_rts = getattr(self, "_mirror_left_rts_ms", [])
            srt = sorted(gaps)
            mid = len(srt) // 2
            median = (None if not srt else srt[mid] if len(srt) % 2
                      else (srt[mid - 1] + srt[mid]) / 2.0)
            summary["mirror"] = {
                "seed": getattr(self.mode, "seed", None),
                # The mean includes gated pairs and is moved by one
                # ungrouped pair; the median is the steadier summary
                # (Mirror review, 1 October 2026: block-to-block ICC
                # 0.74 against 0.59 in simulation).
                "mean_gap_ms": (round(sum(gaps) / len(gaps), 1)
                                 if gaps else None),
                "median_gap_ms": (round(median, 1)
                                  if median is not None else None),
                "n_clean_pairs": len(gaps),
                # Legacy alias kept so anything reading the old key
                # from fresh metadata keeps working; same number.
                "n_synced_hits": len(gaps),
                "right_hand_mean_rt_ms": (
                    round(sum(r_rts) / len(r_rts), 1) if r_rts else None),
                "left_hand_mean_rt_ms": (
                    round(sum(l_rts) / len(l_rts), 1) if l_rts else None),
            }
            stats_fn = getattr(self.mode, "block_stats", None)
            if callable(stats_fn):
                try:
                    summary["mirror"].update(stats_fn())
                except Exception as e:
                    log.warning("mirror block stats failed: %s", e)
        # Patterns-only context: the sequences actually used, per-take
        # aggregates and the probe learning scores. These cannot be
        # rebuilt from hits / misses because the trained/probe split
        # and the trimmed-RT hygiene live in the mode.
        if self.current_block == "pattern" and self.mode is not None:
            stats_fn = getattr(self.mode, "block_stats", None)
            if callable(stats_fn):
                try:
                    summary["pattern"] = stats_fn()
                except Exception as e:
                    log.warning("pattern block stats failed: %s", e)
        # Chords-only context: ladder position, per-chord difficulty
        # validation, cross-talk aggregates and the probe enslaving
        # matrices. These cannot be rebuilt from the CSV because span,
        # ER and the outcome classes live on per-trial onset times and
        # normalised force peaks the fixed schema does not carry.
        if self.current_block == "chords" and self.mode is not None:
            stats_fn = getattr(self.mode, "block_stats", None)
            if callable(stats_fn):
                try:
                    summary["chords"] = stats_fn()
                except Exception as e:
                    log.warning("chords block stats failed: %s", e)
        # Syllables-only context: level, band trace, accuracy by
        # syllable count, pooled asynchronies and the warm-up probe.
        # These cannot be rebuilt from hits / misses because the
        # per-word detail lives in packed stimulus strings.
        if self.current_block == "syllables" and self.mode is not None:
            stats_fn = getattr(self.mode, "block_stats", None)
            if callable(stats_fn):
                try:
                    summary["syllables"] = stats_fn()
                except Exception as e:
                    log.warning("syllables block stats failed: %s", e)
        # Force Pilot context: per-finger tracking error and corridor
        # time, section errors, level trace. These cannot be rebuilt
        # from hits / misses because the tracking scores live in the
        # mode's per-run records, and the results screen reads this
        # section for its per-finger charts.
        if self.current_block == "force_pilot" and self.mode is not None:
            stats_fn = getattr(self.mode, "block_stats", None)
            if callable(stats_fn):
                try:
                    summary["force_pilot"] = stats_fn()
                except Exception as e:
                    log.warning("force pilot block stats failed: %s", e)
        # Buzz Hunt context: the confusion matrix, staircase reversals
        # and thresholds, catch-trial false alarms, span and Hebb
        # splits. These cannot be rebuilt from hits / misses because
        # the staircase states and the matrix live in the mode's
        # per-trial records, and the results screen reads this section
        # for its cards and charts.
        if self.current_block == "buzz_hunt" and self.mode is not None:
            stats_fn = getattr(self.mode, "block_stats", None)
            if callable(stats_fn):
                try:
                    summary["buzz_hunt"] = stats_fn()
                except Exception as e:
                    log.warning("buzz hunt block stats failed: %s", e)
        # Echo context: the span ladder's Kessels numbers, per-length
        # outcomes, hidden-trial indices and the presentation
        # parameters actually used. These cannot be rebuilt from
        # hits / misses because the ladder position and the trial
        # kinds live in the mode's per-trial records, and the results
        # screen and the vs-last chip read this section.
        if self.current_block == "echo" and self.mode is not None:
            stats_fn = getattr(self.mode, "block_stats", None)
            if callable(stats_fn):
                try:
                    summary["echo"] = stats_fn()
                except Exception as e:
                    log.warning("echo block stats failed: %s", e)
        # SRT context: the setup, each phase and learning block, the
        # learning measures and the recall. The phases live in the
        # mode's own rows, so hits and misses cannot rebuild them.
        if self.current_block == "srt" and self.mode is not None:
            stats_fn = getattr(self.mode, "block_stats", None)
            if callable(stats_fn):
                try:
                    summary["srt"] = stats_fn()
                except Exception as e:
                    log.warning("srt block stats failed: %s", e)
        # Adaptive-only context.
        bpm_min = getattr(self, "_block_bpm_min", None)
        bpm_max = getattr(self, "_block_bpm_max", None)
        if bpm_min is not None or bpm_max is not None:
            summary["bpm_min"] = (round(bpm_min, 1)
                                    if bpm_min is not None else None)
            summary["bpm_max"] = (round(bpm_max, 1)
                                    if bpm_max is not None else None)
            adapter = getattr(self.mode, "adapter", None) if self.mode else None
            if adapter is not None:
                # bpm_final is the pace of the last trial, as the
                # notebook reads it; bpm_next is the controller's value
                # after its last update, the pace a next trial would
                # have had (one name used to carry both).
                summary["bpm_next"] = round(float(adapter.bpm), 1)
                summary["bpm_final"] = summary["bpm_next"]
        if self.current_block == "adaptive" and self.mode is not None:
            stats_fn = getattr(self.mode, "block_stats", None)
            if callable(stats_fn):
                try:
                    summary["adaptive"] = stats_fn()
                    last = summary["adaptive"].get("bpm_last_cue")
                    if last is not None:
                        summary["bpm_final"] = last
                except Exception as e:
                    log.warning("adaptive block stats failed: %s", e)
        # Research aggregates (per-lane stats, peak force, fatigue,
        # beat offset, asymmetry, drift, startup latency). Build them
        # defensively so a None from an early-abandoned block or a
        # half-built test engine doesn't lose the rest of the summary.
        self._populate_research_summary(summary)
        return summary

    # ---- block-end research summary --------------------------------------
    def _populate_research_summary(self, summary: dict) -> None:
        """Add the per-block research aggregates onto the summary dict
        in place. Pure read of the per-lane state accumulated during
        the block. The metrics import sits inside the function because
        it pulls in numpy and scipy, and the headless test path runs
        a lot faster if those don't get imported until the moment a
        block actually finishes."""
        from ..analytics import metrics
        # Per-lane RT stats, outcome rates, and peak-force means.
        per_lane: dict[str, dict] = {}
        all_lanes = sorted(set(
            list(self._per_lane_rts.keys())
            + list(self._per_lane_misses.keys())
            + list(self._per_lane_wrong.keys())
            + list(self._per_lane_peak_force.keys())
        ))
        for lane in all_lanes:
            rts = self._per_lane_rts.get(lane, [])
            stats = metrics.rt_stats(rts)
            # Hit count comes from the RT list because only hit trials
            # log a reaction time. Wrong-press trials reclassify as
            # Miss earlier in the pipeline, so they show up under
            # timeouts here. The misclick counter is kept separately
            # because it counts events (not trials) and is useful as
            # an event rate per trial.
            hits = len(rts)
            timeouts = self._per_lane_misses.get(lane, 0)
            misclicks = self._per_lane_wrong.get(lane, 0)
            n_total = hits + timeouts
            rates = {
                "hit_rate": (hits / n_total) if n_total > 0 else 0.0,
                "timeout_rate": (timeouts / n_total) if n_total > 0 else 0.0,
                # Misclicks are events not unique trials; expose them
                # as a normalised count alongside hit/timeout.
                "misclick_rate": (misclicks / n_total) if n_total > 0 else 0.0,
            }
            peaks = self._per_lane_peak_force.get(lane, [])
            peak_mean = (sum(peaks) / len(peaks)) if peaks else None
            impulses = getattr(self, "_per_lane_impulse",
                                 {}).get(lane, [])
            impulse_mean = ((sum(impulses) / len(impulses))
                              if impulses else None)
            per_lane[str(lane)] = {
                "rt_mean_ms": (round(stats["rt_mean"], 2)
                                if stats["rt_mean"] is not None else None),
                "rt_std_ms": (round(stats["rt_std"], 2)
                                if stats["rt_std"] is not None else None),
                "rt_cv": (round(stats["rt_cv"], 4)
                            if stats["rt_cv"] is not None else None),
                "hit_rate": round(rates["hit_rate"], 3),
                "timeout_rate": round(rates["timeout_rate"], 3),
                "misclick_rate": round(rates["misclick_rate"], 3),
                "peak_force_mean": (round(peak_mean, 3)
                                      if peak_mean is not None else None),
                # Impulse units are the same as peak (newton-seconds
                # when a calibration is set, ADC-count-seconds
                # otherwise). force_unit in the summary records which.
                "impulse_mean": (round(impulse_mean, 4)
                                   if impulse_mean is not None else None),
                "n_trials": n_total,
            }
        summary["per_lane"] = per_lane
        summary["force_unit"] = self._force_unit()
        # Across-block fatigue slopes. Need at least 2 blocks of
        # history; the current block's mean is appended FIRST so the
        # slope returned includes this block.
        rt_count = getattr(self, "_block_rt_count", 0)
        mode_key = str(self.current_block or "(none)")
        if rt_count > 0:
            self._across_blocks_mean_rt.append(
                self._block_rt_sum / rt_count)
            if not hasattr(self, "_across_blocks_mean_rt_by_mode"):
                self._across_blocks_mean_rt_by_mode = {}
            self._across_blocks_mean_rt_by_mode.setdefault(
                mode_key, []).append(self._block_rt_sum / rt_count)
        all_peaks = [p for lane_peaks in self._per_lane_peak_force.values()
                      for p in lane_peaks]
        if all_peaks:
            self._across_blocks_mean_peak.append(
                sum(all_peaks) / len(all_peaks))
        summary["fatigue_slope_rt_ms_per_block"] = metrics.fatigue_slope(
            self._across_blocks_mean_rt)
        # The pooled slope above mixes modes whose rt_ms is a different
        # measurement, so it reads the battery order as fatigue. The
        # same-mode slope only compares this mode with itself, which is
        # the comparison the word fatigue means; it is None until the
        # patient has played this mode twice. modes_seen says how much
        # of the pooled number is mode mix.
        by_mode = getattr(self, "_across_blocks_mean_rt_by_mode", None) or {}
        summary["fatigue_slope_rt_ms_per_block_same_mode"] = (
            metrics.fatigue_slope(by_mode.get(mode_key, [])))
        summary["fatigue_slope_rt_modes_seen"] = len(by_mode)
        summary["fatigue_slope_force_per_block"] = metrics.fatigue_slope(
            self._across_blocks_mean_peak)
        # Beat-offset stats for rhythm mode only. Computed straight
        # from the per-note signed offsets the game already matched
        # (lane-aware, one press per note), NOT by re-matching press
        # times to the nearest beat across all lanes: nearest-beat
        # re-matching attributed a Late press to a neighbouring lane's
        # closer beat whenever cross-lane gaps were under about twice
        # the miss window, so the summary disagreed with the true
        # logged offsets in trials.csv.
        if self.current_block == "rhythm" and self._rhythm_press_times_s:
            offs = [float(o) for o in
                    getattr(self, "_rhythm_signed_offsets_ms", [])]
            if not offs:
                # The three per-hit arrays are appended together in
                # log_rhythm_hit, so a missing offsets list (older
                # fixture) still has the matched pairs to difference.
                offs = [(p - b) * 1000.0
                        for p, b in zip(self._rhythm_press_times_s,
                                        self._rhythm_beat_times_s)]
            bo = metrics.signed_offset_stats(offs)
            summary["beat_offset_stats"] = {
                k: (round(v, 3) if v is not None else None)
                for k, v in bo.items()
            }
            # The chart's own spacing variability (IOI CV over the full
            # note grid), stored beside the patient numbers so a
            # non-isochronous chart cannot be misread as an
            # inconsistent patient.
            chart_cv = metrics.tap_variability_cv(
                getattr(self, "_rhythm_chart_note_times_s", []) or [])
            summary["beat_offset_stats"]["chart_ioi_cv"] = (
                round(chart_cv, 4) if chart_cv is not None else None)
            # Lag-1 autocorrelation of the signed offsets. Under the
            # linear phase-correction model (Vorberg and Wing 1996;
            # Repp 2005) a tapper who corrects only PART of each error,
            # which healthy tappers do, leaves consecutive asynchronies
            # positively correlated; full correction gives about zero.
            # A positive number here is the normal signature, not
            # drift. (The comment that used to sit here had the sign
            # the other way round, from reading Wing and Kristofferson
            # 1973's prediction for INTERVALS as one for asynchronies.)
            offsets = getattr(self, "_rhythm_signed_offsets_ms", [])
            if len(offsets) >= 3:
                entr = metrics.tempo_entrainment_index(
                    offsets[1:], offsets[:-1])
                summary["beat_offset_stats"]["entrainment_lag1_r"] = (
                    round(entr, 4) if entr is not None else None)
            # The series Wing and Kristofferson's prediction is about:
            # the interval residual (press interval minus note
            # interval), negative at lag 1, between -0.5 and 0.
            resid_r = metrics.interval_residual_lag1(
                self._rhythm_press_times_s, self._rhythm_beat_times_s)
            summary["beat_offset_stats"]["interval_resid_lag1_r"] = (
                round(resid_r, 4) if resid_r is not None else None)
            # Tap variability CV (rhythm mode only). Inter-tap-interval
            # consistency, distinct from RT CV. Standard metric in
            # rhythmic-tapping studies (tremor, Parkinson's, stroke).
            # Only meaningful when the patient is meant to tap to a
            # beat; in random-cadence modes it would conflate patient
            # inconsistency with stimulus inconsistency.
            #
            # Caveat kept in the raw number: it runs over hits only, so
            # a missed note doubles one interval and a strong-beat
            # chart is non-isochronous by design. The relative figure
            # below and chart_ioi_cv above exist to read it against.
            tap_cv = metrics.tap_variability_cv(self._rhythm_press_times_s)
            summary["tap_variability_cv"] = (
                round(tap_cv, 4) if tap_cv is not None else None)
            # Patient-only variability: sd of (press ITI minus matched
            # note IOI) over consecutive hits, normalised by the mean
            # matched IOI. A skipped note doubles ITI and IOI together
            # so the difference cancels chart spacing and misses,
            # leaving the patient's own interval consistency.
            rel_cv = metrics.relative_tap_variability(
                self._rhythm_press_times_s, self._rhythm_beat_times_s)
            summary["tap_variability_rel_cv"] = (
                round(rel_cv, 4) if rel_cv is not None else None)
        # Session-level outcome rates (rolled up from the per-lane
        # counts above). Mirrors metrics.outcome_rates on a flat trial
        # list, but built from cached counts so the rollup matches the
        # per-lane totals exactly.
        total_hits = sum(len(rts) for rts
                          in self._per_lane_rts.values())
        total_timeouts = sum(self._per_lane_misses.values())
        total_misclicks = sum(self._per_lane_wrong.values())
        denom = total_hits + total_timeouts
        if denom > 0:
            summary["outcome_rates_overall"] = {
                "hit_rate": round(total_hits / denom, 4),
                "timeout_rate": round(total_timeouts / denom, 4),
                "misclick_rate": round(total_misclicks / denom, 4),
                "n_trials": denom,
            }
        else:
            summary["outcome_rates_overall"] = {
                "hit_rate": 0.0,
                "timeout_rate": 0.0,
                "misclick_rate": 0.0,
                "n_trials": 0,
            }
        # Bilateral asymmetry + cross-correlation. Only meaningful in
        # both-hand mode. Cross-correlation is computed on resampled
        # force series; we don't keep the raw streams in memory so
        # this falls back to None unless an external resampler has
        # populated `self._block_force_resampled` (placeholder for a
        # future hook - see ThesisBChanges if it ever lands).
        if self.hand_mode == "both":
            n_per_hand = int(self.cfg.get("fsr.num_sensors_per_hand", 4))
            right_peaks = [
                p for lane in range(n_per_hand)
                for p in self._per_lane_peak_force.get(lane, [])
            ]
            left_peaks = [
                p for lane in range(n_per_hand, 2 * n_per_hand)
                for p in self._per_lane_peak_force.get(lane, [])
            ]
            right_mean = (sum(right_peaks) / len(right_peaks)
                            if right_peaks else None)
            left_mean = (sum(left_peaks) / len(left_peaks)
                            if left_peaks else None)
            right_rts = [rt for lane in range(n_per_hand)
                         for rt in self._per_lane_rts.get(lane, [])]
            left_rts = [rt for lane in range(n_per_hand, 2 * n_per_hand)
                        for rt in self._per_lane_rts.get(lane, [])]
            right_rt_mean = (sum(right_rts) / len(right_rts)
                              if right_rts else None)
            left_rt_mean = (sum(left_rts) / len(left_rts)
                              if left_rts else None)
            if self.current_block == "mirror":
                # Mirror's rows are keyed on the right-hand lane, so
                # the per-lane lists above hold no left hand: each
                # hand's own RT and peak come from the mode instead.
                r_rts = getattr(self, "_mirror_right_rts_ms", []) or []
                l_rts = getattr(self, "_mirror_left_rts_ms", []) or []
                right_rt_mean = sum(r_rts) / len(r_rts) if r_rts else None
                left_rt_mean = sum(l_rts) / len(l_rts) if l_rts else None
                stats = (summary.get("mirror") or {})
                right_mean = stats.get("peak_force_right_mean")
                left_mean = stats.get("peak_force_left_mean")
            asym = {
                "peak_force": metrics.asymmetry_index(
                    left_mean, right_mean),
                "rt_mean": metrics.asymmetry_index(
                    left_rt_mean, right_rt_mean),
            }
            summary["asymmetry_index"] = {
                k: (round(v, 4) if v is not None else None)
                for k, v in asym.items()
            }
            # Inter-hand correlation needs time-aligned streams; not
            # available from per-trial peak lists. Placeholder for a
            # future force-stream capture hook - reported as None so
            # the schema is stable.
            summary["inter_hand_correlation"] = None
        # Per-sensor drift slope.
        drift: dict[str, float | None] = {}
        for (hand, idx), samples in self._drift_samples.items():
            xs = [t for t, _ in samples]
            ys = [v for _, v in samples]
            slope = metrics.drift_slope(xs, ys)
            drift[f"{hand}_{idx}"] = (round(slope, 4)
                                       if slope is not None else None)
        summary["drift_units_per_min"] = drift
        # Per-sensor baseline at block end. Complements the drift slope
        # (rate of change) with the absolute level, so a sensor that
        # started weird - not just drifted - is visible without
        # re-processing raw.csv.
        baseline_end: dict[str, float | None] = {}
        for hand, det in (getattr(self, "detectors", {}) or {}).items():
            n_sensors = len(getattr(det, "last_value", []) or [])
            for i in range(n_sensors):
                try:
                    b = det.baseline_value(i)
                except Exception:
                    b = None
                baseline_end[f"{hand}_{i}"] = (
                    round(float(b), 2) if b is not None else None)
        summary["baseline_end"] = baseline_end
        # Startup latency per port. Read from the source every time
        # the summary builds (rather than caching at block start),
        # because the source might learn the first-sample timestamp
        # after the block has already started.
        get_lat = getattr(self.source, "get_startup_latency", None)
        if callable(get_lat):
            try:
                summary["startup_latency_ms"] = get_lat()
            except Exception:
                summary["startup_latency_ms"] = None

    def start_protocol(self) -> bool:
        """Kick off the pretest / main / aftertest sequence defined by
        cfg.protocol.blocks. Returns True if a protocol started, False
        if no protocol is configured (caller falls back to single-
        block flow). Each step is a mapping with `mode` and `phase`
        (or a (mode, phase) pair); mode picks which begin_*_block to
        call, phase becomes the trial CSV's `phase` column for that
        block. A step may also name a `hand` (left / right / both);
        without one the block runs on whatever hand is set, as it
        always did. Rhythm needs a `track` (a file in the music dir)
        or it opens the song screen instead."""
        steps_raw = self.cfg.get("protocol.blocks") or []
        if not steps_raw:
            return False
        parsed: list[dict] = []
        for entry in steps_raw:
            step = self._parse_protocol_step(entry)
            if step is not None:
                parsed.append(step)
        if not parsed:
            return False
        self._protocol_steps = parsed
        self._protocol_index = 0
        self._protocol_active = True
        self._protocol_auto_advance = True
        self._protocol_current = None
        self._begin_next_protocol_step()
        return True

    def _parse_protocol_step(self, entry) -> dict | None:
        """One protocol step as a dict, or None for an entry that
        names no mode this engine can start (dropped, so the rest of
        the protocol still runs)."""
        hand = None
        extra: dict = {}
        if isinstance(entry, dict):
            mode = str(entry.get("mode") or "").lower()
            phase = str(entry.get("phase") or "").lower()
            if entry.get("hand"):
                hand = str(entry["hand"]).lower()
            for key in ("track", "difficulty", "stretch_s", "position",
                        "hand_requested", "rest_s", "rest_min_s"):
                if entry.get(key) is not None:
                    extra[key] = entry[key]
        elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
            mode = str(entry[0]).lower()
            phase = str(entry[1]).lower()
        else:
            return None
        if mode not in self._BLOCK_STARTERS:
            return None
        if hand is not None and hand not in ("left", "right", "both"):
            return None
        return {"mode": mode, "phase": phase, "hand": hand, **extra}

    def _begin_next_protocol_step(self) -> bool:
        """Start the protocol step at `_protocol_index`. Called from
        start_protocol for the first block, from finish_block when the
        previous block ends (auto-advance) and from continue_protocol
        when NEXT UP or the hub takes the next battery step. Falls
        back to results / mode-select when the protocol has run out of
        steps. A battery step this rig can never run is skipped here
        and recorded as such, rather than opened and abandoned.

        A battery step waits, and is not used up, when a board it
        needs is not live, and it runs the quick calibration first
        for a hand it plays that this battery has not yet offered.
        Returns True when a block is starting (or a calibration that
        leads into one has the screen), False when nothing started.
        """
        while True:
            if (not self._protocol_active
                    or self._protocol_index >= len(self._protocol_steps)):
                self._protocol_active = False
                self._current_phase = ""
                self._protocol_current = None
                if self._battery is not None:
                    self._finish_battery()
                return False
            step = self._protocol_steps[self._protocol_index]
            reason = self._protocol_step_refusal(step)
            if reason:
                self._protocol_index += 1
                self._log_battery_step(step, "skipped", reason)
                continue
            break
        if self._battery is not None:
            hand = str(step.get("hand") or self.hand_mode)
            missing = self.hands_not_live(hand)
            self._battery_wait = missing
            if missing:
                # Waiting, not skipping. A board dropped between blocks
                # used to start the step anyway, and every trial on the
                # dead hand was voided; a board that was gone for good
                # skipped every two-hand step that followed. The step
                # stays pending until the board is back or the RA skips
                # it on purpose.
                log.warning("battery step %s waits: %s board not live",
                            step.get("mode"), " and ".join(missing))
                self._land_between_steps()
                return False
            if self._battery_calibrate(self._step_hands(hand),
                                       self._begin_next_protocol_step):
                return True
        self._current_phase = str(step.get("phase") or "")
        if self._battery is not None:
            # Held until the block really opens: a question dismissed,
            # a calibration abandoned or a refusal in between hands the
            # step back (see _settle_protocol_launch).
            self._protocol_launch_idx = self._protocol_index
        self._protocol_index += 1
        self._protocol_current = step
        # How long the participant actually rested before this step.
        # The rest is the time the NEXT UP card was on screen, which
        # the results screen stamps in show_results. A rest cut to its
        # floor and a rest taken in full mean different things for the
        # block that follows, so the number is logged rather than
        # assumed (design doc Section 2.5).
        self._rest_taken_s = 0.0
        if float(step.get("rest_s") or 0.0) > 0:
            carry = getattr(self, "_rest_carry", None)
            if carry and carry[0] == int(step.get("position") or 0):
                # A redo after an abandon: the rest the participant
                # took was before the first attempt, and the abandoned
                # block and the hub since are not rest.
                self._rest_taken_s = float(carry[1])
                self._rest_carry = None
            else:
                shown = float(getattr(self, "_step_card_t", 0.0) or 0.0)
                if shown > 0:
                    self._rest_taken_s = max(0.0,
                                             time.perf_counter() - shown)
        mode = step["mode"]
        hand = step.get("hand")
        if hand is None:
            # The legacy path: no hand named, so the block runs on the
            # session's hand (mirror sets both for itself), through the
            # starter directly.
            if mode != "mirror" and self.hand_mode != self.session_hand():
                self.set_hand_mode(self.session_hand())
            self.block_starter(mode)()
            return True
        if mode == "rhythm":
            self._begin_protocol_rhythm(step)
            return True
        if not self.begin_game(mode, hand):
            if self._battery is None:
                # The legacy protocol moves on to its next step, as
                # it always did.
                self._protocol_current = None
                return self._begin_next_protocol_step()
            # Refused at the last moment. The battery step goes back
            # to pending rather than being used up.
            log.warning("battery step %s on %s refused by the rig",
                        mode, hand)
            self._rewind_protocol_launch()
            self._land_between_steps()
            return False
        return True

    @staticmethod
    def _step_hands(hand: str | None) -> list[str]:
        if hand == "both":
            return ["left", "right"]
        return [hand] if hand in ("left", "right") else []

    def hands_not_live(self, hand: str | None) -> list[str]:
        """The hands `hand` needs whose board is not delivering right
        now: not attached at all, or attached and dropped. Empty on a
        keyboard source, which has no boards to lose."""
        src = getattr(self, "source", None)
        if not getattr(src, "provides_samples", True):
            return []
        want = self._step_hands(hand)
        if not want:
            return []
        if not getattr(src, "is_connected", True):
            return want
        avail = getattr(src, "hand_modes_available", None)
        down = getattr(self, "_hands_down", None) or set()
        out = []
        for h in want:
            if (isinstance(avail, set) and "both" not in avail
                    and h not in avail):
                out.append(h)
            elif h in down:
                out.append(h)
        return out

    def battery_wait_line(self) -> str:
        """What the hub and the NEXT UP card say while the pending
        step waits for a board, or ''."""
        step = self.pending_protocol_step()
        if step is None:
            return ""
        missing = self.hands_not_live(str(step.get("hand")
                                          or self.hand_mode))
        if not missing:
            return ""
        names = " and ".join(h.capitalize() for h in missing)
        board = "board" if len(missing) == 1 else "boards"
        return f"{names} {board} not connected: plug in, or skip (S)"

    def battery_step_note(self) -> str:
        """A line for the RA on the NEXT UP card before a step that
        would run on something unmeasured, or ''. Rhythm scores every
        press against this computer's measured sound delay; on the
        estimates the whole block shifts by tens of ms (a pygame-class
        Windows machine plays about 107 ms late, Bridges et al 2020,
        against the 40 ms default), so the delay is measured first."""
        step = self.pending_protocol_step()
        if step is None or str(step.get("mode") or "") != "rhythm":
            return ""
        if bool(self.cfg.get("latency.measured", False)):
            return ""
        return ("Audio delay not measured on this computer: "
                "Settings, Setup, Audio delay first")

    def _land_between_steps(self) -> None:
        """Somewhere sensible to stand when a step did not start. A
        step started from the calibration flow's callback would
        otherwise leave its finished screen up, with nothing behind
        its Continue button."""
        screens = getattr(self, "_screens", None) or {}
        quick = screens.get("quick_cal")
        if quick is not None and getattr(self, "screen_obj", None) is quick:
            self.show_mode_select()

    def _battery_calibrate(self, hands, then) -> bool:
        """Offer the quick calibration for each of `hands` this
        battery has not offered yet, then run `then`. True when the
        flow took the screen.

        A hand counts as offered once the flow hands over (finished
        or skipped), never on an Esc abandon: an abandoned run leaves
        the saved file from the last person who sat here applied, so
        the next step offers it again rather than playing on it. A
        hand the RA chose to play uncalibrated ("Play anyway") is not
        asked about again.
        """
        offered = getattr(self, "_battery_cal_offered", None)
        if offered is None:
            offered = self._battery_cal_offered = set()
        acked = set(getattr(self, "_uncal_ack", None) or ())
        try:
            attached = set(self.calibratable_hands())
        except Exception:
            attached = set()
        todo = sorted((set(hands) & attached) - acked - offered)
        if not todo:
            return False

        def after():
            offered.update(todo)
            then()

        if self.maybe_start_quick_calibration(after, hands=todo):
            return True
        offered.update(todo)
        return False

    def _rewind_protocol_launch(self) -> None:
        """Hand a launched battery step back to pending."""
        idx = getattr(self, "_protocol_launch_idx", None)
        self._protocol_launch_idx = None
        if idx is None or self._battery is None:
            return
        step = (self._protocol_steps[idx]
                if 0 <= idx < len(self._protocol_steps) else {})
        log.info("battery step %s did not start; it is pending again",
                 step.get("mode"))
        self._protocol_index = idx
        self._protocol_current = None
        self._current_phase = ""

    def _settle_protocol_launch(self) -> None:
        """A launched step that never opened a block goes back to
        pending once the app is back between blocks.

        The step is launched before the block exists, and several
        things can stand between the two: the uncalibrated-hand
        question dismissed with Esc, its Calibrate now flow abandoned,
        Muscle Memory refusing a sequence file, a rhythm step whose
        track is missing and whose song screen is left with Esc. Each
        of those used to use the step up without a word, and NEXT UP
        moved on to the one after. Checked lazily here rather than on
        each of those exits, so a new exit cannot forget it: while a
        dialog, a calibration or a song screen is up the launch is
        still in flight, and it only settles once the hub or the
        results screen is showing with no block open.
        """
        if getattr(self, "_protocol_launch_idx", None) is None:
            return
        if self.block_is_running():
            return
        if getattr(self, "_exit_confirm", None) is not None:
            return
        screens = getattr(self, "_screens", None) or {}
        between = [screens.get(k) for k in ("mode_select", "results")]
        here = getattr(self, "screen_obj", None)
        if here is None or here not in between:
            return
        self._rewind_protocol_launch()

    def _protocol_step_refusal(self, step: dict) -> str:
        """Why this rig can never run the step, or ''. Only battery
        steps are screened: the legacy protocol never named a hand and
        is left to its own behaviour. A board that is missing is not
        a refusal: the step waits for it (hands_not_live), because a
        board can come back and a skipped step cannot."""
        if self._battery is None:
            return ""
        from .battery import BatteryStep, unplayable_reason
        probe = BatteryStep(mode=step["mode"], hand=step.get("hand")
                            or self.hand_mode,
                            hand_requested=str(step.get("hand_requested")
                                               or ""))
        return unplayable_reason(probe, getattr(self, "source", None),
                                 False)

    def _begin_protocol_rhythm(self, step: dict) -> None:
        """Rhythm inside a protocol: the pinned track, the pinned
        difficulty, straight into the block. Without a findable track
        the song screen opens so the RA can pick, and the step still
        counts as this one when the block starts from there."""
        from .battery import find_track
        hand = step.get("hand") or self.hand_mode
        self.set_hand_mode(hand)
        track = find_track(self.cfg, step.get("track"))
        difficulty = str(step.get("difficulty")
                         or self.cfg.get("rhythm.difficulty", "medium"))
        if track is None:
            log.warning("protocol rhythm track %r not found; opening "
                        "the song screen", step.get("track"))
            self.show_rhythm_setup()
            return
        from ..audio.beatmap import extract_beatmap, study_chart
        # The study plays the frozen chart, notes on the music's
        # attacks (scripts/build_study_chart.py); a track without one
        # is built from the audio as before.
        bm = (study_chart(track, difficulty, self.total_lanes)
              or extract_beatmap(str(track), difficulty=difficulty,
                                 num_lanes=self.total_lanes))
        self.cfg.data.setdefault("rhythm", {})["difficulty"] = difficulty
        self.begin_rhythm_block(bm)

    def continue_protocol(self) -> bool:
        """Take the next pending step of a protocol that stops at
        results between blocks (the battery). False when nothing is
        pending or the step is waiting for a board, so a caller can
        say why (battery_wait_line) or fall back to the ordinary
        flow."""
        if self.pending_protocol_step() is None:
            return False
        return self._begin_next_protocol_step()

    def pending_protocol_step(self) -> dict | None:
        """The step NEXT UP should offer, or None. Only a protocol
        that waits at results has a pending step to show; the legacy
        chain never lands on results mid-way."""
        self._settle_protocol_launch()
        if (not self._protocol_active or self._protocol_auto_advance
                or self._protocol_index >= len(self._protocol_steps)):
            return None
        if self.block_is_running():
            return None
        return dict(self._protocol_steps[self._protocol_index])

    def battery_rest_hold(self) -> tuple[bool, float]:
        """(held, seconds of the scheduled rest still to run) for the
        pending step. The results screen holds NEXT UP for the rest's
        floor; the hub's Continue asks this so it cannot walk round
        the floor by going to the menu first."""
        step = self.pending_protocol_step()
        if not isinstance(step, dict):
            return False, 0.0
        try:
            rest_s = float(step.get("rest_s") or 0.0)
            floor_s = float(step.get("rest_min_s") or 0.0)
        except (TypeError, ValueError):
            return False, 0.0
        shown = float(getattr(self, "_step_card_t", 0.0) or 0.0)
        if rest_s <= 0 or shown <= 0:
            return False, 0.0
        elapsed = time.perf_counter() - shown
        return elapsed < floor_s, max(0.0, rest_s - elapsed)

    def ask_skip_protocol_step(self) -> bool:
        """The researcher's skip, behind one question. S sits next to
        A on the keyboard and the skip used to go through on the key
        alone, dropping a step from the sitting for good."""
        step = self.pending_protocol_step()
        if step is None or getattr(self, "_exit_confirm", None) is not None:
            return False
        from ..ui.screens import mode_title
        from ..ui.widgets import ConfirmDialog
        hand = str(step.get("hand") or self.hand_mode)
        where = {"both": "both hands"}.get(hand, f"{hand} hand")

        def skip():
            self._exit_confirm = None
            self.skip_protocol_step()

        self._exit_confirm = ConfirmDialog(
            question=f"Skip {mode_title(str(step['mode']))}, {where}?",
            detail="The skip is recorded.",
            safe_label="Keep it",
            danger_label="Skip it",
            on_safe=self._dismiss_session_end_confirm,
            on_danger=skip,
            theme=self.theme, layout=self.layout)
        return True

    def skip_protocol_step(self) -> bool:
        """Drop the pending step (a board that will not come back, a
        participant who declines a block) and move on. Recorded in the
        battery log so the notebook sees a skip, not a silence."""
        step = self.pending_protocol_step()
        if step is None:
            return False
        self._protocol_index += 1
        self._log_battery_step(step, "skipped", "skipped by researcher")
        if self._protocol_index >= len(self._protocol_steps):
            self._protocol_active = False
            self._current_phase = ""
            self._protocol_current = None
            if self._battery is not None:
                self._finish_battery()
        return True

    # ---- study battery ------------------------------------------------------
    def battery_available(self, preset: str | None = None
                          ) -> tuple[bool, str]:
        """Whether the hub may start the battery, and if not, the one
        line that says why. The preset defaults to this session's
        (battery_preset)."""
        from .battery import build_plan, BatteryError, load_preset
        preset = preset or self.battery_preset
        if load_preset(self.cfg, preset) is None:
            return False, "No session preset in the config"
        if not getattr(self, "_session_active", False):
            return False, "Log in first"
        if self._battery is not None:
            # One timed sitting per login: a second would share its
            # session folder, and the analysis reads one sitting there.
            if self._battery.get("done"):
                return False, "Session done. Log in again for another."
            return True, ""
        try:
            plan = build_plan(self.cfg, self.session.participant,
                              self.session.dominant_hand, preset)
        except BatteryError as e:
            return False, str(e)
        # The study plays both hands. On one board every two-hand step
        # was skipped without a word and the other hand's steps ran on
        # the board that was there, recorded as the wrong hand, so the
        # sitting could only produce mislabelled data. A missing board
        # is said up front instead.
        need: set[str] = set()
        for st in plan.steps:
            need.update(self._step_hands(st.hand))
        src = getattr(self, "source", None)
        avail = getattr(src, "hand_modes_available", None)
        if (getattr(src, "provides_samples", True)
                and isinstance(avail, set) and "both" not in avail):
            absent = sorted(need - avail)
            if absent and self._lone_board_can_become(need):
                # A one-hand plan on the one board: start_battery puts
                # the board on the plan's hand, whatever hand was
                # picked at login.
                absent = []
            if absent:
                names = " and ".join(h for h in absent)
                return False, (f"This session needs the {names} board "
                               "too: plug it in")
        return True, ""

    def start_battery(self, preset: str | None = None) -> bool:
        """Start the study battery for the logged-in participant.

        The plan comes from game/battery.build_plan: the cell from the
        code, the hands from the dominant hand entered at login, the
        block order from the preset. The preset's overrides go onto
        the live config now and come off when the battery ends (last
        block, skip past the end, or the session ending), so a free
        pick after the battery plays a standard-length block again.
        Returns False, with the reason logged, when no plan can be
        built; the hub asks battery_available first so this is only
        a guard.
        """
        from .battery import build_plan, BatteryError, apply_overrides
        if self._battery is not None:
            return self.continue_protocol()
        preset = preset or self.battery_preset
        ok, why = self.battery_available(preset)
        if not ok:
            log.warning("battery not started: %s", why)
            return False
        try:
            plan = build_plan(self.cfg, self.session.participant,
                              self.session.dominant_hand, preset)
        except BatteryError as e:
            log.warning("battery not started: %s", e)
            return False
        overrides = dict(plan.overrides)
        # Test Mode caps every block at a handful of trials and marks
        # it a demo, and the analysis drops demo blocks, so a study
        # code played with it left on loses the whole sitting. A study
        # code's battery always plays the full counts; Test Mode comes
        # back when the battery ends. A demo under a plain name keeps
        # the short blocks Test Mode is for.
        from ..data.intake import is_study_code
        if (bool(self.cfg.get("game.test_mode_enabled", False))
                and is_study_code(self.session.participant)):
            overrides = {**overrides,
                         "game": {**dict(overrides.get("game") or {}),
                                  "test_mode_enabled": False}}
            log.warning("Test Mode is on; switched off for %s's battery "
                        "so every block plays its full count",
                        self.session.participant)
        snapshot = apply_overrides(self.cfg.data, overrides)
        steps = []
        for st in plan.steps:
            steps.append({
                "mode": st.mode, "phase": st.phase, "hand": st.hand,
                "hand_requested": st.hand_requested,
                "track": st.track, "difficulty": st.difficulty,
                "stretch_s": st.stretch_before_s,
                "rest_s": st.rest_before_s,
                "rest_min_s": st.rest_min_s,
                "position": st.position,
            })
        self._battery = {
            "id": plan.id,
            "preset": plan.preset,
            "family": plan.family,
            "cell": dict(plan.cell),
            "dominant_hand": plan.dominant_hand,
            "of": len(steps),
            "budget_min": plan.budget_min,
            "hard_stop_min": plan.hard_stop_min,
            "overrides_snapshot": snapshot,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            # The sitting's clock, for the strip's minutes and its
            # amber and red: from LOG IN, where the design's budget
            # and hard stop are counted from (Section 5.2, CLOCK
            # STARTS at the login step; Section 2.3's first row is the
            # login and the calibration), not from the hub's Start, which
            # read about five minutes early.
            "started_perf": (getattr(self, "_session_started_perf", None)
                             or time.perf_counter()),
            "log": [],
            "done": False,
        }
        # Steps this code already finished today, before the app was
        # closed or crashed, are not played again. Progress used to
        # live only in memory, so a relaunch restarted at step 1: the
        # RA skipped the done steps one by one, or re-ran them and the
        # notebook averaged two blocks for one position.
        earlier = self._battery_done_earlier(plan.id, steps)
        for st in steps:
            folder = earlier.get(int(st["position"] or 0))
            if folder:
                self._battery["log"].append({
                    "position": int(st["position"] or 0),
                    "mode": st["mode"], "hand": st["hand"],
                    "status": "completed", "reason": "earlier today",
                    "rest_s": 0.0, "rest_taken_s": 0.0,
                    "folder": folder})
        self._protocol_steps = [st for st in steps
                                if int(st["position"] or 0) not in earlier]
        self._protocol_index = 0
        self._protocol_active = True
        self._protocol_auto_advance = False
        self._protocol_current = None
        self._protocol_launch_idx = None
        self._battery_cal_offered = set()
        self._battery_wait = []
        self._rest_carry = None
        if earlier:
            # Across a relaunch the clock carries on from the earliest
            # block completed today rather than restarting at zero.
            first_perf = self._earliest_block_perf(earlier)
            if first_perf is not None:
                self._battery["started_perf"] = min(
                    self._battery["started_perf"], first_perf)
        log.info("Battery %s started for %s: cell %s%s, %d steps%s",
                 plan.id, self.session.participant,
                 plan.cell.get("mode_order"),
                 (" non-dominant first"
                  if plan.cell.get("hand_first") == "non_dominant"
                  else ""), len(steps),
                 f", {len(earlier)} already done today" if earlier else "")
        if not self._protocol_steps:
            self._finish_battery()
            return True
        # Every hand the plan plays is calibrated before its first
        # block. The login only calibrates the hand picked there, and
        # the study plays both, so without this a one-hand pick sent
        # the sitting into its first other-hand block uncalibrated.
        need: set[str] = set()
        for st in steps:
            h = str(st.get("hand") or "")
            if h == "both":
                need.update(("left", "right"))
            elif h in ("left", "right"):
                need.add(h)
        if need == {"left", "right"} and not self.second_board_missing():
            self._session_hand = "both"
        elif len(need) == 1:
            only = next(iter(need))
            if self._lone_board_can_become(need):
                src = self.source
                if src.hands[0].hand != only and src.relabel_single(only):
                    log.info("The session put the one board on the %s "
                             "hand", only)
                    self._hand_port_memory = {}
                    self._remember_hand_ports(src)
                    if getattr(self, "session", None) is not None:
                        self.session.source_name = getattr(src, "name",
                                                           "?")
            self._session_hand = only
            if self.hand_mode != only:
                # The detectors and the lane strips follow the hand.
                # With the board renamed but hand_mode still left, the
                # one board's samples fed the left detector while the
                # quick calibration read the right one: the flow could
                # not capture a press, and Skip left the block on the
                # last saved right-hand profile, the previous
                # participant's.
                self.set_hand_mode(only)
        # A relaunch inside the rest between the passes: the rest is
        # owed from the last block's end, not from now, so the step
        # waits on the hub under the hold with the clock seeded from
        # that block's metadata, instead of starting at once with a
        # rest_before_s of zero (design Section 2.2: the rest holds
        # the button for its first minute and its length is logged).
        then = self._begin_next_protocol_step
        if earlier and self._seed_rest_clock_from_earlier(earlier):
            then = self._resume_at_rest
        if self._battery_calibrate(sorted(need), then):
            return True
        return then()

    @staticmethod
    def _wall_to_perf(stamp) -> float | None:
        """A metadata wall-clock stamp (%Y-%m-%dT%H:%M:%S) as a time
        on the performance clock, or None when it does not parse."""
        try:
            wall = time.mktime(time.strptime(str(stamp),
                                             "%Y-%m-%dT%H:%M:%S"))
        except (TypeError, ValueError, OverflowError):
            return None
        return time.perf_counter() - (time.time() - wall)

    def _earlier_metas(self, earlier: dict) -> list[dict]:
        out = []
        for folder in earlier.values():
            try:
                out.append(json.loads(
                    (Path(folder) / "metadata.json").read_text(
                        encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return out

    def _earliest_block_perf(self, earlier: dict) -> float | None:
        starts = [self._wall_to_perf(m.get("started_at"))
                  for m in self._earlier_metas(earlier)]
        starts = [t for t in starts if t is not None]
        return min(starts) if starts else None

    def _seed_rest_clock_from_earlier(self, earlier: dict) -> bool:
        """After a relaunch, measure a pending rest from the end of
        the last block completed today. True when the first pending
        step carries a rest and that end could be read."""
        steps = self._protocol_steps
        if not steps or float(steps[0].get("rest_s") or 0.0) <= 0:
            return False
        ends = [self._wall_to_perf(m.get("finished_at"))
                for m in self._earlier_metas(earlier)]
        ends = [t for t in ends if t is not None]
        if not ends:
            return False
        self._step_card_t = max(ends)
        return True

    def _resume_at_rest(self) -> bool:
        """The hub, with the rest step pending under its hold."""
        self.show_mode_select()
        return True

    def _lone_board_can_become(self, need: set[str]) -> bool:
        """True when a one-hand plan meets exactly one board that can
        be named for that hand. The study device is the right-hand
        chassis, so a board picked as Left at login is still the
        right-hand device and is renamed rather than refused."""
        src = getattr(self, "source", None)
        boards = getattr(src, "hands", None) or []
        return (len(need) == 1 and len(boards) == 1
                and callable(getattr(src, "relabel_single", None)))

    def _battery_done_earlier(self, battery_id: str,
                              steps: list[dict]) -> dict[int, str]:
        """{position: folder} for the steps of this battery the
        logged-in code completed today. A block counts only when its
        metadata names this battery, the same position and the same
        step (mode and hand), and says it completed."""
        code = str(getattr(self.session, "participant", "") or "")
        if not code:
            return {}
        try:
            data_dir = Path(self.cfg.resolve_path(
                self.cfg.get("session.data_dir", "sessions")))
        except Exception:
            return {}
        day = data_dir / time.strftime("%Y-%m-%d")
        if not day.is_dir():
            return {}
        wanted = {int(st.get("position") or 0):
                  f"{st['mode']}_{st.get('hand')}" for st in steps}
        out: dict[int, str] = {}
        for meta_path in sorted(day.glob("*/metadata.json")):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if str(meta.get("participant") or "") != code:
                continue
            summary = meta.get("block_summary") or {}
            if summary.get("status") != "completed":
                continue
            bat = meta.get("battery") or {}
            if not isinstance(bat, dict) or bat.get("id") != battery_id:
                continue
            try:
                pos = int(bat.get("position") or 0)
            except (TypeError, ValueError):
                continue
            if pos in wanted and wanted[pos] == bat.get("step"):
                out.setdefault(pos, str(meta_path.parent))
        return out

    def _battery_stamp(self) -> dict:
        """What metadata.json records for the block that is starting:
        {} for a free pick, else the battery id, cell and position.
        A block matches a step when it is the step's mode on the
        step's hand, so a Retry after an abandon and a NEXT UP start
        stamp the same position."""
        bat = self._battery
        step = self._protocol_current
        if bat is None or step is None:
            return {}
        # The SRT picks its hands from its own setup (one hand, or both
        # for the two-hand layout), so its step matches on the mode.
        hand_ok = (str(step.get("hand") or self.hand_mode)
                   == str(self.hand_mode)
                   or str(self.current_block) == "srt")
        if str(step.get("mode")) != str(self.current_block) or not hand_ok:
            return {}
        return {
            "id": bat["id"],
            "preset": bat["preset"],
            "family": str(bat.get("family") or "full"),
            "cell": dict(bat["cell"]),
            "position": int(step.get("position") or 0),
            "of": int(bat["of"]),
            "step": f"{step['mode']}_{step.get('hand') or self.hand_mode}",
            "hand_requested": str(step.get("hand_requested") or ""),
            "phase": str(step.get("phase") or ""),
            **({"rest_before_s":
                round(float(getattr(self, "_rest_taken_s", 0.0)), 2)}
               if float(step.get("rest_s") or 0.0) > 0 else {}),
        }

    def _log_battery_step(self, step: dict, status: str,
                          reason: str = "") -> None:
        if self._battery is None:
            return
        rest_s = float(step.get("rest_s") or 0.0)
        self._battery["log"].append({
            "position": int(step.get("position") or 0),
            "mode": step.get("mode"),
            "hand": step.get("hand"),
            "status": status,
            "reason": reason,
            "rest_s": rest_s,
            "rest_taken_s": (round(float(getattr(self, "_rest_taken_s",
                                                 0.0)), 2)
                             if rest_s > 0 and status != "skipped" else 0.0),
            "folder": (str(self.last_session_root)
                       if status in ("completed", "abandoned") else ""),
        })

    def battery_progress(self) -> dict | None:
        """The one line the session strip and the cards read: which
        battery, how far along, what comes next. None when no battery
        is running or has just finished this session."""
        bat = self._battery
        if bat is None:
            return None
        done = sum(1 for r in bat["log"] if r["status"] != "abandoned")
        pending = self.pending_protocol_step()
        current = self._protocol_current if self.block_is_running() else None
        return {
            "id": bat["id"],
            "cell": dict(bat["cell"]),
            "done": min(done, bat["of"]),
            "of": bat["of"],
            "finished": bool(bat.get("done")),
            "next": pending,
            "current": current,
            "minutes": ((time.perf_counter() - bat["started_perf"]) / 60.0
                        if bat.get("started_perf") else 0.0),
            "budget_min": bat.get("budget_min", 0.0),
            "hard_stop_min": bat.get("hard_stop_min", 0.0),
            "log": list(bat["log"]),
        }

    def _finish_battery(self) -> None:
        """The last step ended: put the config back and keep the
        record for the results card. The record stays until the next
        login so the hub can say the battery is done."""
        from .battery import restore_overrides
        bat = self._battery
        if bat is None:
            return
        if not bat.get("done"):
            restore_overrides(self.cfg.data, bat.get("overrides_snapshot")
                              or {})
            bat["overrides_snapshot"] = {}
            bat["done"] = True
            bat["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            log.info("Battery %s finished: %d of %d steps completed, "
                     "%.1f min", bat["id"],
                     sum(1 for r in bat["log"]
                         if r["status"] == "completed"),
                     bat["of"],
                     (time.perf_counter() - bat["started_perf"]) / 60.0)
        self._protocol_active = False
        self._protocol_auto_advance = True
        self._protocol_current = None
        self._current_phase = ""

    def _cancel_battery(self) -> None:
        """Forget the battery entirely (session end, a new login),
        restoring the config if the overrides are still on."""
        bat = getattr(self, "_battery", None)
        if bat is None:
            return
        from .battery import restore_overrides
        if not bat.get("done"):
            restore_overrides(self.cfg.data, bat.get("overrides_snapshot")
                              or {})
        self._battery = None
        self._protocol_steps = []
        self._protocol_index = 0
        self._protocol_active = False
        self._protocol_auto_advance = True
        self._protocol_current = None
        self._current_phase = ""
        self._protocol_launch_idx = None
        self._battery_cal_offered = set()
        self._battery_wait = []

    def _generate_session_report(self) -> None:
        """Build the researcher outputs (report.html, summary.csv,
        charts/) inside the finished session folder and append this
        block to sessions_index.csv. Runs AFTER the loggers close so
        the report reads complete CSVs. Fully guarded: the raw data is
        already safe on disk, so a report failure only logs a warning."""
        if not self.session_paths:
            return
        from ..analytics import report
        root = self.session_paths.root
        # report.enabled switches off HTML/chart generation only. The
        # sessions_index row is the researcher's table of contents and
        # must record every block that produced a folder, so it is
        # written regardless: turning reports off used to silently
        # drop blocks from the index while their folders existed.
        if bool(self.cfg.get("report.enabled", True)):
            try:
                report.generate(root)
            except Exception as e:
                log.warning("Session report generation failed: %s", e)
        try:
            summary = self.session.block_summary or {}
            data_dir = Path(self.cfg.resolve_path(
                self.cfg.get("session.data_dir", "sessions")))
            # Day-relative path (e.g. 2026-07-02/Pat_143005_adaptive)
            # so the index row points straight at the folder from the
            # sessions/ root. Falls back to the bare name for a root
            # that isn't under data_dir (tests, odd configs).
            try:
                folder_rel = str(root.relative_to(data_dir))
            except ValueError:
                folder_rel = root.name
            finished = self.session.finished_at or ""
            report.append_index(data_dir, {
                "date": finished[:10],
                "finished_at": finished,
                "participant": self.session.participant,
                "age": self.session.age,
                "mode": summary.get("block", self.current_block),
                "hand": self.hand_mode,
                "status": summary.get("status", ""),
                "trials": summary.get("trials", ""),
                "hit_rate": summary.get("hit_rate", ""),
                "avg_rt_ms": summary.get("avg_rt_ms", ""),
                "final_score": summary.get("final_score", ""),
                "folder": folder_rel,
            })
        except Exception as e:
            log.warning("sessions_index.csv update failed: %s", e)

    # ---- sensory cues ------------------------------------------------------
    def cue_settings(self) -> CueSettings:
        """The four cue switches plus the screen reveal, read live.

        Read fresh rather than cached at block start so a change made
        on the Settings screen applies to the next block without a
        restart.

        The per-key fallbacks below mirror config/default.yaml exactly,
        so a config that is missing a key behaves the same as one that
        spells out what we ship. Config.load always merges default.yaml
        underneath, so the fallbacks only come into play for a config
        built by hand. Keep the two in step if the shipped values ever
        change.
        """
        cfg = getattr(self, "cfg", None)
        if cfg is None:
            return NO_CUES
        g = cfg.get
        return CueSettings(
            buzz_before=bool(g("cue.buzz_before", True)),
            sound_before=bool(g("cue.sound_before", True)),
            sound_after=bool(g("cue.sound_after", False)),
            buzz_after=bool(g("cue.buzz_after", False)),
            show_target=bool(g("cue.show_target", True)),
        )

    def latency_settings(self) -> LatencySettings:
        """The latency.* block as one tuple, with the shipped defaults
        for a config that lacks it (a hand-built test config). Read
        at use, not cached, so the Settings screen could change it."""
        cfg = getattr(self, "cfg", None)
        if cfg is None:
            return DEFAULT_LATENCY
        g = cfg.get

        def num(key: str, default: float) -> float:
            try:
                return float(g(key, default))
            except (TypeError, ValueError):
                return float(default)

        measured_on = g("latency.measured_on", None)
        return LatencySettings(
            buzzer_ms=num("latency.buzzer_ms", DEFAULT_LATENCY.buzzer_ms),
            visual_ms=num("latency.visual_ms", DEFAULT_LATENCY.visual_ms),
            tone_ms=num("latency.tone_ms", DEFAULT_LATENCY.tone_ms),
            measured=bool(g("latency.measured", False)),
            measured_on=(str(measured_on) if measured_on else None),
        )

    # ---- buzzer cue -------------------------------------------------------
    # The firmware holds a motor on for a fixed 150 ms per STIM command
    # and its drive strength is a compile-time constant, so the only
    # dimension the host can vary is how long the buzz lasts. Sending
    # another STIM before the previous one expires re-arms the motor,
    # which is how a cue_ms longer than 150 ms is produced.
    FIRMWARE_STIM_MS = 150

    def _stim_channel(self, lane: int) -> int:
        """Which STIM channel actually reaches this finger.

        The firmware maps STIM:1..4 onto fixed pins, so a motor wired
        elsewhere would buzz the wrong finger. motor.channel_map holds
        the real correspondence, discovered by the buzzer calibration,
        so the sketch never has to change. Falls back to
        straight-through if the map is missing or malformed.
        """
        n_per_hand = int(self.cfg.get("fsr.num_sensors_per_hand", 4))
        finger = lane % n_per_hand           # 0..3 within the hand
        # Lane numbers stay GLOBAL (1..8 in bilateral mode). multi_serial
        # is what splits them across the two boards, so the hand offset
        # has to be preserved here or the left hand gets sent to the
        # right board. Only the finger part is remapped.
        hand_offset = lane - finger
        try:
            cmap = list(self.cfg.get("motor.channel_map") or [])
            ch = int(cmap[finger])
            if 1 <= ch <= n_per_hand:
                return hand_offset + ch
        except (TypeError, ValueError, IndexError):
            pass
        return lane + 1

    @staticmethod
    def _busy_lanes(busy) -> frozenset:
        """The lanes a _motor_busy entry holds on: one finger for a
        single cue, every finger of a chord buzzed together."""
        lanes = busy[0]
        if isinstance(lanes, (set, frozenset)):
            return frozenset(lanes)
        return frozenset((lanes,))

    def _send_stim(self, lane: int, together: bool = False) -> bool:
        """Fire one STIM pulse for the finger on `lane` (0-indexed).
        Returns whether the hardware accepted it.

        Normally one motor per board runs at a time. The firmware turns
        each motor off on its own timer, so two fingers cued inside the
        same 150 ms hold would both be driven, and the firmware's own
        source says all four together draw more than the shared
        darlington driver supplies well. So a pulse aimed at a
        different finger on the same board stops that board first. The
        stop is hand-prefixed so the other hand, which has its own
        board and its own driver, keeps buzzing.

        together=True is the exception a chord asks for
        (motor.chord_buzz: together): the finger joins the ones already
        running on that board instead of cutting them off, and their
        re-arms keep the whole chord on for the cue length.
        """
        now = time.perf_counter()
        resolved = self._resolve_lane_to_detector(lane)
        hand = resolved[0] if resolved else (self.hand_mode or "right")
        if not hasattr(self, "_motor_busy"):
            self._motor_busy: dict[str, tuple[frozenset, float]] = {}
        busy = self._motor_busy.get(hand)
        group: frozenset = frozenset((lane,))
        if busy is not None:
            busy_lanes, busy_until = self._busy_lanes(busy), busy[1]
            if now < busy_until and (lane in busy_lanes or together):
                # A re-arm of a running finger, or a chord finger
                # joining the ones already on: nothing is cut.
                group = busy_lanes | {lane}
            elif now < busy_until:
                try:
                    self.source.send_command(self._hand_command("STOP",
                                                                hand))
                except Exception as e:
                    log.warning("motor stop before switching finger: %s", e)
                # Anything still queued for the fingers we just cut off
                # would restart them behind the new one.
                self._motor_queue = [
                    (ln, due) for (ln, due) in getattr(self, "_motor_queue", [])
                    if ln not in busy_lanes]
        ch = self._stim_channel(lane)
        # Bilateral lanes are global (5..8 is the left hand) and the
        # board splitter routes them. A one-hand block numbers its lanes
        # 1..4 whichever hand it is, and the splitter sends 1..4 to the
        # right board, so with two boards attached a left-hand block
        # buzzed the resting right hand. Name the board instead.
        cmd = (f"STIM:{ch}" if self.hand_mode == "both"
               else self._hand_command(f"STIM:{ch}", hand))
        try:
            ok = bool(self.source.send_command(cmd))
        except Exception as e:
            log.warning("STIM send failed on lane %d: %s", lane, e)
            return False
        if ok:
            self._motor_busy[hand] = (
                group, now + self.FIRMWARE_STIM_MS / 1000.0)
        return ok

    def _schedule_cue_pulses(self, lane: int) -> None:
        """Queue the repeat pulses needed to stretch this lane's cue out
        to motor.cue_ms. The caller has already sent the first pulse, so
        this only schedules the follow-ups."""
        if not hasattr(self, "_motor_queue"):
            self._motor_queue = []
        cue_ms = self.cue_ms_for_lane(lane)
        if cue_ms <= self.FIRMWARE_STIM_MS:
            return
        gap_ms = float(self.cfg.get("motor.pulse_interval_ms", 120))
        # Keep the gap under the firmware hold or the motor stutters.
        gap_ms = max(20.0, min(gap_ms, self.FIRMWARE_STIM_MS - 10))
        now = time.perf_counter()
        due = gap_ms
        # Re-arm until the final pulse's own 150 ms tail carries the
        # buzz past cue_ms.
        while due + self.FIRMWARE_STIM_MS < cue_ms + gap_ms:
            self._motor_queue.append((lane, now + due / 1000.0))
            due += gap_ms
            if len(self._motor_queue) > 64:      # runaway guard
                break

    def cue_ms_for_lane(self, lane: int) -> float:
        """How long this finger's buzz should run.

        motor.cue_ms for every finger, which is the point: the analysis
        compares reaction time between fingers, so a finger cued for
        longer than its neighbours would read as different for a reason
        that has nothing to do with the patient.

        motor.cue_ms_per_finger can override it per finger and ships
        empty. It is there for a rig with a genuinely dead motor, not
        for tuning. A weak motor belongs in the firmware's PWM, which
        already drives the pinky harder than the other three.

        A cue that runs longer than the gap to the next trial would
        still be buzzing when the next one starts, so the value is
        clamped to the trigger interval.
        """
        base = float(self.cfg.get("motor.cue_ms", self.FIRMWARE_STIM_MS))
        try:
            n_per_hand = int(self.cfg.get("fsr.num_sensors_per_hand", 4))
            per = self.cfg.get("motor.cue_ms_per_finger") or []
            finger = lane % n_per_hand
            if per and finger < len(per) and per[finger]:
                base = float(per[finger])
        except (TypeError, ValueError, IndexError):
            pass
        try:
            gap_ms = float(self.cfg.get("game.trigger_interval_s", 1.2)) * 1000
            base = min(base, max(self.FIRMWARE_STIM_MS, gap_ms * 0.8))
        except (TypeError, ValueError):
            pass
        return base

    # Shortest pulse worth requesting through pulse_motor, in ms.
    #
    # The number is honest, not aspirational, and it is host-side
    # only. The early STOP that ends a short pulse is sent by
    # _drain_motor_queue, which runs once per display frame, so the
    # requested duration is quantised UP to the next drain tick.
    # Measured on this machine with a fake source timestamping every
    # command write and the queue drained at the display's 60 Hz
    # cadence (30 repetitions per level; tests/test_force_foundation.py
    # re-runs a compact version of the measurement):
    #
    #   requested 10 ms  -> 16.7 to 20.9 ms STIM-to-STOP, mean 19.6
    #   requested 20 ms  -> 20.0 to 40.7 ms, mean 27.7
    #   requested 35+ ms -> the request plus 0 to 21 ms (one frame of
    #                       quantisation plus sleep overhead)
    #
    # So the host cannot end a buzz sooner than about one frame after
    # it starts, whatever is asked: 20 ms is the floor, and every
    # delivered duration is the request stretched by up to about 21
    # ms. Requests below the floor are clamped to it rather than
    # recorded as levels the hardware never produced. On real
    # hardware the USB serial write adds a few ms each way, and the
    # ERM motor itself takes about 40 ms to start moving, 87 ms to
    # reach half amplitude and 115 ms to stop after current off (10 mm
    # coin ERM datasheet class, Precision Microdrives 310-103; see the
    # latency block in default.yaml), which the host cannot see at
    # all. Buzz Hunt's duration staircases must
    # therefore keep their step size at or above one frame (17 ms),
    # treat levels under about 40 ms as a single terminal level, and
    # not compare thresholds against published norms until the
    # motors' mechanical rise and stop times have been characterised
    # with an accelerometer.
    MIN_PULSE_MS = 20

    def _lane_hand(self, lane: int) -> str | None:
        """Which hand's board drives this lane's motor, or None when
        the lane cannot be resolved."""
        resolved = self._resolve_lane_to_detector(lane)
        return resolved[0] if resolved else None

    def _scoped_stop(self, hand: str) -> None:
        """STOP one hand's board. Hand-prefixed whenever two boards
        are attached, so the other hand's motor, which has its own
        board and driver, keeps running; plain STOP when only one
        board exists."""
        try:
            self.source.send_command(self._hand_command("STOP", hand))
        except Exception as e:
            log.warning("scoped motor stop failed for %s: %s", hand, e)

    def _hand_command(self, cmd: str, hand: str) -> str:
        """cmd for one hand's board: prefixed whenever two boards are
        attached or the block is bilateral, plain on a single board,
        whose firmware knows no prefix."""
        boards = getattr(getattr(self, "source", None), "hands", None) or []
        if self.hand_mode == "both" or len(boards) >= 2:
            return f"{hand.upper()}:{cmd}"
        return cmd

    def pulse_motor(self, lane: int, duration_ms: float) -> bool:
        """One buzz of a requested length on one finger's motor.

        This is the stimulus path for modes where the buzz IS the
        stimulus (Buzz Hunt), as opposed to the cue path above where
        the buzz announces a target. The firmware holds every STIM
        for a fixed 150 ms, so the two directions are built
        differently:

          shorter  send the STIM now, then cut it with a scoped STOP
                   at the requested time. The STOP goes out from the
                   per-frame queue drain, so the achieved length is
                   quantised up to the next frame; see MIN_PULSE_MS
                   for the measured floor and its limits.
          longer   re-arm the motor before each 150 ms hold expires
                   (the existing repeat-pulse queue), then trim the
                   final hold's tail with the same scoped STOP so the
                   total matches the request instead of rounding up
                   to a multiple of the hold.

        Requests below MIN_PULSE_MS are clamped to it rather than
        pretending: a staircase that asks for 5 ms would otherwise
        record a level the hardware never produced. A new pulse on a
        hand supersedes whatever was still scheduled there, both the
        previous pulse's early stop (which would cut the new pulse
        short) and its queued re-arms (which would restart the old
        finger behind it). One motor per hand at an instant, as ever;
        cross-hand pulses coexist because each hand is its own board.

        Returns whether the hardware accepted the initial STIM. The
        raw log gets a pulse_motor event carrying the requested
        length so the analysis can pair every stimulus with what was
        asked of the hardware.
        """
        self._ensure_metric_state()
        duration_ms = max(float(duration_ms), float(self.MIN_PULSE_MS))
        hand = self._lane_hand(lane) or (self.hand_mode or "right")
        self._pulse_stops.pop(hand, None)
        # A global STOP held back for a previous trial's confirmation
        # buzz (stop_all_motors with allow_after_cue parks it in
        # _motor_stop_at) would fire in the middle of this pulse and
        # cut it to a blip. Both cue paths clear it before they fire;
        # the stimulus path needs it more, because here the buzz IS
        # the trial and a clipped one is a different stimulus.
        self._motor_stop_at = None
        self._after_cue_until = None
        self._motor_queue = [
            (ln, due) for (ln, due) in self._motor_queue
            if self._lane_hand(ln) != hand]
        ok = self._send_stim(lane)
        now = time.perf_counter()
        if self.raw_logger:
            self.raw_logger.queue_event(
                "pulse_motor", lane=lane, t_perf=now,
                detail=(f"requested_ms={duration_ms:.0f};"
                        f"delivered={'yes' if ok else 'NO'}"),
                hand=self.hand_mode)
        if not ok:
            return False
        if duration_ms > self.FIRMWARE_STIM_MS:
            gap_ms = float(self.cfg.get("motor.pulse_interval_ms", 120))
            # Keep the gap under the firmware hold or the motor
            # stutters mid-pulse, same rule as the cue stretch.
            gap_ms = max(20.0, min(gap_ms, self.FIRMWARE_STIM_MS - 10))
            due = gap_ms
            while due < duration_ms:
                self._motor_queue.append((lane, now + due / 1000.0))
                due += gap_ms
                if len(self._motor_queue) > 64:      # runaway guard
                    break
        self._pulse_stops[hand] = now + duration_ms / 1000.0
        return True

    def _fire_after_press_cue(self, lanes: list[int]) -> None:
        """Buzz the finger the patient just pressed correctly.

        Only reached from the correct-press branch of the trial log, so
        a timeout or a wrong finger never gets here. Mirror mode passes
        both pressed lanes because the movement is bimanual.

        Pulses still queued for those lanes from the pre-press cue are
        dropped first. Without that, a patient who presses in 80 ms
        against a 250 ms cue would get one continuous buzz of unknown
        length instead of a cue and then a confirmation.
        """
        targets = sorted({int(l) for l in lanes})
        if not targets:
            return
        q = getattr(self, "_motor_queue", None) or []
        self._motor_queue = [(l, due) for l, due in q if l not in targets]
        self._motor_stop_at = None
        # A leftover timed-pulse stop would cut this confirmation buzz
        # short; the pulse it belonged to is over either way.
        self._pulse_stops = {}
        for lane in targets:
            ok = self._send_stim(lane)
            if self.raw_logger:
                self.raw_logger.queue_event(
                    "press_motor", lane=lane,
                    detail=f"delivered={'yes' if ok else 'NO'}",
                    hand=self.hand_mode)
            self._schedule_cue_pulses(lane)
        cue_ms = float(self.cfg.get("motor.cue_ms", self.FIRMWARE_STIM_MS))
        self._after_cue_until = time.perf_counter() + cue_ms / 1000.0

    def _drain_motor_queue(self) -> None:
        """Send any cue repeat-pulses that have come due, and any STOP
        that was held back for an after-press buzz. Called once per
        frame from the main loop, including on the results screen.

        A re-arm only continues a buzz if it lands INSIDE the previous
        firmware hold. A pulse longer than FIRMWARE_STIM_MS is built
        out of re-arms spaced under the 150 ms hold, so one frame
        longer than motor.pulse_interval_ms skips a re-arm, the
        firmware's own auto-off runs, and the motor falls silent
        mid-buzz. Sending the stale re-arms on the next frame restarts
        it: the finger feels TWO buzzes where one was asked for, or,
        if the pulse's own stop is due in the same drain, a 0 ms blip.
        Measured on a replayed wire: a 940 ms request with one 250 ms
        frame came out as buzzes of 400 ms and 383 ms. In Buzz Hunt's
        gap stage that is the wrong answer to "one buzz or two", and
        nothing reported it, because a one-long-buzz plan has a single
        entry and the mode's late-pulse guard only inspects pulses
        after the first.

        A buzz with a hole in it cannot be un-broken, so the drain
        gives up on it rather than restarting the motor: drop the
        remaining re-arms for that hand, stop it now, and report the
        delivery as failed so the mode voids the trial through the
        path it already has for a dropped STIM.
        """
        now = time.perf_counter()
        q = getattr(self, "_motor_queue", None)
        if q:
            still = []
            broken: set[str] = set()
            for lane, due in q:
                if now < due:
                    still.append((lane, due))
                    continue
                hand = self._lane_hand(lane) or (self.hand_mode or "right")
                busy = getattr(self, "_motor_busy", {}).get(hand)
                if (busy is not None and lane in self._busy_lanes(busy)
                        and now >= busy[1]):
                    broken.add(hand)
                    continue
                # A re-arm of a finger in the running group (one finger,
                # or every finger of a chord) never cuts the others.
                self._send_stim(lane)
            self._motor_queue = [
                (ln, due) for (ln, due) in still
                if (self._lane_hand(ln)
                    or (self.hand_mode or "right")) not in broken]
            for hand in broken:
                (getattr(self, "_pulse_stops", None) or {}).pop(hand, None)
                self._scoped_stop(hand)
                self._last_stim_delivered = False
                raw = getattr(self, "raw_logger", None)
                if raw:
                    raw.queue_event(
                        "pulse_broken", detail=f"hand={hand}",
                        hand=self.hand_mode)
        # Timed-pulse early stops, per hand. Deleted before sending so
        # a send that raises cannot loop the same stop every frame.
        stops = getattr(self, "_pulse_stops", None)
        if stops:
            for hand, due in list(stops.items()):
                if now >= due:
                    del stops[hand]
                    self._scoped_stop(hand)
        stop_at = getattr(self, "_motor_stop_at", None)
        if stop_at is not None and now >= stop_at:
            self.stop_all_motors()

    def stop_all_motors(self, allow_after_cue: bool = False) -> None:
        """Drop pending cue pulses and tell the hardware to stop, so a
        queued pulse cannot buzz after the block has ended.

        finish_block runs in the same frame as the last trial's result,
        so an unconditional STOP there would leave the final trial as
        the only one without its confirmation buzz. allow_after_cue
        holds the STOP back until that burst has run its length; the
        main loop keeps draining the queue on the results screen, so it
        still goes out a fraction of a second later. Everything else
        (pause, Esc, abandon) stops the motors on the spot.
        """
        until = getattr(self, "_after_cue_until", None)
        if (allow_after_cue and until is not None
                and time.perf_counter() < until):
            self._motor_stop_at = until
            return
        self._motor_queue = []
        self._motor_stop_at = None
        self._after_cue_until = None
        self._pulse_stops = {}
        try:
            self.source.send_command("STOP")
        except Exception:
            pass

    def open_sessions_folder(self) -> bool:
        """Open the TOP-LEVEL sessions folder (the one holding every
        day directory and sessions_index.csv) in Finder / Explorer.
        Wired to the Settings screen so the researcher can reach all
        recorded data at any time, not just after a block."""
        try:
            data_dir = Path(self.cfg.resolve_path(
                self.cfg.get("session.data_dir", "sessions")))
            data_dir.mkdir(parents=True, exist_ok=True)
            return self._reveal_in_file_manager(str(data_dir))
        except Exception as e:
            log.warning("Could not open sessions folder: %s", e)
            return False

    @staticmethod
    def _reveal_in_file_manager(path: str) -> bool:
        """Show a folder in the OS file manager. Shared by the Settings
        and Results buttons."""
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", path])
            elif os.name == "nt":
                os.startfile(path)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", path])
            return True
        except Exception as e:
            log.warning("Could not open %s: %s", path, e)
            return False

    def open_last_session_folder(self) -> bool:
        """Open the most recent session folder in Finder / Explorer /
        the Linux file manager. Wired to the results screen's Open
        data folder button so a researcher can reach the CSVs and the
        report without hunting through the filesystem."""
        path = self.last_session_root
        if not path or not Path(path).exists():
            log.warning("No session folder to open")
            return False
        try:
            if sys.platform == "darwin":
                subprocess.Popen(["open", path])
            elif os.name == "nt":
                os.startfile(path)  # type: ignore[attr-defined]
            else:
                subprocess.Popen(["xdg-open", path])
            return True
        except Exception as e:
            log.warning("Could not open session folder: %s", e)
            return False

    def finish_block(self) -> None:
        # Kill any queued cue pulse so the device cannot buzz after the
        # block is over. The last trial's after-press confirmation is
        # let through first: it fired microseconds ago, in this same
        # frame, and cutting it would make the final trial the only one
        # the patient gets no confirmation on.
        self.stop_all_motors(allow_after_cue=True)
        # The lab style parks the last trial's glyph for
        # feedback_delay_ms; a block that closes inside that delay
        # used to draw nothing and drop its 140/141. Draw it on this
        # closing frame and mark it, so the last trial is fed back
        # like every other and the marker record stays complete. The
        # code table flags a feedback byte this close to the block-end
        # byte as one to leave out of FRN averages.
        self._drain_feedback(force=True)
        # The last trial has had its feedback, at its own gain. A block
        # that ends on a loud trial must not leave the boost behind:
        # every sound in the menus after it would play louder.
        if self.audio is not None:
            self.audio.set_trial_gain(1.0)
        # Pump the last trial's bytes out before the block-end byte is
        # sent. The writer sheds the lowest-priority marker when more
        # than three queue at once, and a response byte, a parked
        # feedback byte or two and the boundary all land in this one
        # frame: the boundary, lowest priority of the lot, was the one
        # shed.
        markers = getattr(self, "markers", None)
        if markers is not None and markers.active:
            markers.drain(0.25)
        if self.raw_logger:
            self.raw_logger.queue_event("block_end", detail=self.current_block,
                                         hand=self.hand_mode)
        # Block-end marker, then pump the writer off the frame path so
        # anything still queued (a response marker from the final
        # trial, this boundary) lands in raw.csv before the loggers
        # close below.
        self._eeg_send(eeg_trigger.block_code(self.current_block, "end"))
        markers = getattr(self, "markers", None)
        if markers is not None and markers.active:
            markers.drain(0.25)
        # Silence music / metronome / stim sounds before showing results.
        # Otherwise a track that didn't naturally end keeps playing into
        # the results screen, and the last click of the metronome tail
        # can still be queued in a channel.
        if self.audio:
            try:
                self.audio.stop()
            except Exception as e:
                log.warning("audio.stop on finish_block: %s", e)
        self.session.finished_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._stamp_calibration()
        self.session.block_summary = self._build_block_summary("completed")
        self.session.notes = "block completed"
        # Vs-last-time chip for the results screen: this game against
        # the same participant's previous COMPLETED game of the same
        # mode and hand, read back from the sessions tree. Computed
        # before the metadata save on purpose: the current game's own
        # folder is excluded by path, and everything already on disk
        # (including an earlier game this session) is fair history.
        self.vs_last = None
        try:
            from ..data import history
            data_dir = self.cfg.resolve_path(
                self.cfg.get("session.data_dir", "sessions"))
            prev = history.previous_block_summary(
                data_dir,
                participant=self.session.participant,
                mode=str(self.current_block),
                hand=str(self.hand_mode),
                exclude_root=(self.session_paths.root
                              if self.session_paths else None),
                current=self.session.block_summary,
            )
            if prev is not None:
                self.vs_last = history.chip_for(
                    str(self.current_block),
                    self.session.block_summary, prev)
        except Exception as e:
            log.warning("vs-last lookup failed: %s", e)
        # Wrap the metadata save: if the JSON write fails (disk full,
        # permission denied, weird path) we still need to drop the
        # loggers so the raw-CSV thread + open file handle don't leak.
        if self.session_paths:
            self.last_session_root = str(self.session_paths.root)
            try:
                self.session.save(self.session_paths.metadata_json)
            except Exception as e:
                log.warning("Could not save metadata on finish: %s", e)
        self._close_loggers()
        self._export_mode_files()
        # EEG blocks: events.tsv and the code table, from the closed
        # raw.csv, before the report reads the folder.
        self._export_eeg_events()
        # Researcher outputs: report.html + summary.csv + charts in the
        # session folder, plus a line in sessions_index.csv. After the
        # loggers close so the CSVs are complete.
        self._generate_session_report()
        self.session_paths = None
        # One more game recorded for this session's End-session
        # summary. getattr-safe for engines built bare in tests.
        self._session_games = getattr(self, "_session_games", 0) + 1
        self._record_session_game("completed")
        stamp = getattr(self.session, "battery", None)
        current_step = getattr(self, "_protocol_current", None)
        if isinstance(stamp, dict) and stamp and current_step is not None:
            self._log_battery_step(current_step, "completed")
            self._protocol_current = None
        # If a protocol is running, auto-advance to the next step
        # instead of bouncing to the Results screen between blocks.
        # The final Results screen still shows after the LAST step
        # finishes (no more entries -> _protocol_active flips False).
        # A battery stops at results between steps instead: NEXT UP
        # carries the next one.
        if (self._protocol_active
                and self._protocol_index < len(self._protocol_steps)):
            if getattr(self, "_protocol_auto_advance", True):
                self._begin_next_protocol_step()
                return
            self.show_results()
            return
        # Protocol just finished its final step -> clear the phase
        # so subsequent free-play blocks aren't labelled "aftertest".
        if self._protocol_active:
            self._protocol_active = False
            self._current_phase = ""
            self._protocol_current = None
            if getattr(self, "_battery", None) is not None:
                self._finish_battery()
        self.show_results()

    def _abandon_if_in_block(self) -> None:
        """Esc / QUIT mid-block. Marks the metadata as abandoned so we still
        keep the partial CSV and a record of what happened."""
        if not self.session_paths:
            return
        log.info("Abandoning in-progress block")
        self.stop_all_motors()
        if self.audio:
            try:
                self.audio.stop()
                self.audio.set_trial_gain(1.0)
            except Exception:
                pass
        if self.raw_logger:
            try:
                self.raw_logger.queue_event(
                    "block_abandoned", detail=self.current_block,
                    hand=self.hand_mode,
                )
            except Exception:
                pass
        # Same rule as finish_block: pump the queue before the boundary
        # byte so it is never the marker the writer sheds.
        markers = getattr(self, "markers", None)
        if markers is not None and markers.active:
            markers.drain(0.25)
        self._eeg_send(eeg_trigger.block_code(self.current_block,
                                              "abandoned"))
        if markers is not None and markers.active:
            markers.drain(0.25)
        self.session.finished_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.session.notes = f"abandoned mid-block ({self.current_block})"
        # Capture whatever we have on the abandon path so a partial
        # block still has aggregates a researcher can use.
        self._stamp_calibration()
        self.session.block_summary = self._build_block_summary("abandoned")
        # Record the path before attempting save so the CSV root is
        # still recoverable even if the JSON write blows up.
        self.last_session_root = str(self.session_paths.root)
        try:
            self.session.save(self.session_paths.metadata_json)
        except Exception as e:
            log.warning("Could not save abandoned metadata: %s", e)
        self._close_loggers()
        self._export_mode_files()
        self._export_eeg_events()
        # Partial blocks still get the researcher outputs; the report's
        # status field says "abandoned" so nobody mistakes it for a
        # complete block.
        self._generate_session_report()
        self.session_paths = None
        self.mode = None
        # A cut-short game still counts in the session summary: it
        # produced data and took the participant's time.
        self._session_games = getattr(self, "_session_games", 0) + 1
        self._record_session_game("abandoned")
        # A battery step cut short is offered again: the index steps
        # back so NEXT UP and the hub show the same step, and the
        # abandoned folder is in the log for the record. The RA can
        # skip it deliberately from the hub if it cannot be redone.
        stamp = getattr(self.session, "battery", None)
        current_step = getattr(self, "_protocol_current", None)
        if (isinstance(stamp, dict) and stamp and current_step is not None
                and getattr(self, "_battery", None) is not None):
            self._log_battery_step(current_step, "abandoned")
            self._protocol_index = max(0, self._protocol_index - 1)
            self._protocol_current = None
            if float(current_step.get("rest_s") or 0.0) > 0:
                # The rest clock stops here: the redo logs the rest the
                # first attempt was given, not the old card's time plus
                # the abandoned block and the hub.
                self._rest_carry = (int(current_step.get("position") or 0),
                                    float(getattr(self, "_rest_taken_s",
                                                  0.0)))
                self._step_card_t = 0.0
        if isinstance(stamp, dict):
            self.session.battery = {}

    # ---- per-outcome colour --------------------------------------------------
    # Nothing on screen reads as a telling-off, so there is no red and
    # no amber for an outcome:
    #   grey  = no hit (Miss, or a press before the cue). Neutral: the
    #           player can still see it did not land, which keeps the
    #           error information without a verdict.
    #   green = the press landed (Great, Good, and a Late or rhythm
    #           Early that still scored)
    #   gold  = Perfect
    _GOLD = (255, 196, 0)

    def _hit_mark(self, colour) -> str | None:
        """The mark a press's tile flash carries: a tick on every hit,
        none on the grey of a miss or an early press."""
        return None if tuple(colour) == tuple(self.theme.muted) else "tick"

    def _outcome_colour(self, label: str,
                        mode_hint: str | None = None) -> tuple[int, int, int]:
        """Colour for the lane / ring flash on a trial outcome."""
        key = label.lower() if label else ""
        if mode_hint is None:
            mode_hint = getattr(self, "current_block", None)
        if key == "miss":
            return self.theme.muted
        if key == "early" and mode_hint != "rhythm":
            # A press before the cue scored nothing. Rhythm's Early is
            # a scored press just ahead of the beat, so it stays green.
            return self.theme.muted
        if key == "perfect":
            # Gold flash makes a Perfect feel distinctly bigger than a
            # Great. Same gold the Results screen uses for an S grade,
            # so the visual reward language is consistent.
            return self._GOLD
        # Great / Good fall through to the normal hit green.
        return self.theme.lane_hit           # green

    # ---- score multipliers ---------------------------------------------------
    # Hits should be worth more when the patient is working at a faster pace
    # AND when they're on a streak. Encourages effort + consistency without
    # punishing slower modes (pace_mult clamped at 1.0 for slow tempos).
    def _pace_multiplier(self) -> float:
        bpm = None
        if self.mode is not None and hasattr(self.mode, "adapter"):
            # The pace the trial was PRESENTED at, not the adapter's
            # live value: adaptive calls record()+next_bpm() before
            # log_trial, so the live bpm is already the NEXT trial's
            # pace. Paying the reward off it made the points disagree
            # with the row's own bpm_at_trial (a hit at 60 BPM that
            # nudged the pace to 66 was paid at 1.1x while the log
            # said 60), so the on-screen score could not be rebuilt
            # from trials.csv. The stim-time snapshot is the honest
            # basis; the live value stays as fallback for a mode that
            # never stamps one.
            bpm = getattr(self, "_last_stim_bpm", None)
            if bpm is None:
                bpm = getattr(self.mode.adapter, "bpm", None)
        elif self.mode is not None:
            bm = getattr(self.mode, "beatmap", None)
            if bm is not None:
                bpm = getattr(bm, "bpm", None)
        if not bpm or bpm <= 0:
            return 1.0
        # Normalised against 60 BPM. At 120 BPM hits are worth 2x.
        return max(1.0, bpm / 60.0)

    def _streak_multiplier(self) -> float:
        # Combo bonus tuned to reward consistency without distorting
        # the per-block totals: +0.1x per hit on the streak, capped
        # at +0.5x once the streak reaches 5. The cap keeps a single
        # exceptional run from dominating the comparison between
        # patients or between visits - a session's max possible
        # score is bounded at 1.5x the unboosted total.
        return 1.0 + min(self.hit_streak * 0.1, 0.5)

    def _score_for(self, base_points: int, label: str) -> int:
        # Misses skip the bonus path entirely so we don't accidentally
        # multiply a negative.
        if label == "Miss" or base_points <= 0:
            return base_points
        boost = self._pace_multiplier() * self._streak_multiplier()
        return int(round(base_points * boost))

    def apply_wrong_press_penalty(self) -> int:
        """Subtract the configured wrong-press penalty from the score.
        Called by mode handlers on every wrong-finger press during a
        trial (classic / adaptive) AND per unmatched press in rhythm.
        Applying it every wrong press (not just the first) is what
        makes finger-spamming a net-negative strategy for the patient
        rather than a free side bet on top of the correct press.
        Floors the result at zero so the score never displays negative.
        Returns the amount actually subtracted, useful for UI feedback.
        """
        penalty = int(self.cfg.get("scoring.wrong_press_penalty", 0))
        if penalty <= 0:
            return 0
        new_score = max(0, self.score - penalty)
        actually = self.score - new_score
        self.score = new_score
        # Mirror via _last_gained so the HUD popup reads as a deduction.
        if actually > 0:
            self._last_gained = -actually
        return actually

    def apply_idle_press_penalty(self) -> int:
        """Subtract a (typically smaller) penalty for presses that
        happen OUTSIDE any active trial in classic / adaptive. Without
        this, a patient could machine-gun the keys between stims with
        zero cost, since the trial handler short-circuits when no
        trial is pending. The detector's debounce_ms (defaults to
        100 ms) already rate-limits these at the hardware level, so
        we don't need our own cooldown here.

        Returns the points actually subtracted.
        """
        # EEG artifact bookkeeping: a press with no trial active is
        # code 131, marked whether or not a score penalty applies (the
        # press happened either way).
        self._eeg_send(eeg_trigger.CODES["resp_idle"])
        # Count EVERY idle press, whether or not a point came off:
        # the counter is the "did the patient press between stims"
        # signal, and gating it on an actual deduction hid exactly
        # the patient most likely to be doing it (mashing at score 0,
        # or with the penalty configured 0 - max(0, 0-1) deducts
        # nothing, so the old counter stayed at zero).
        self._block_idle_presses = getattr(
            self, "_block_idle_presses", 0) + 1
        penalty = int(self.cfg.get("scoring.idle_press_penalty", 0))
        if penalty <= 0:
            return 0
        new_score = max(0, self.score - penalty)
        actually = self.score - new_score
        self.score = new_score
        if actually > 0:
            self._last_gained = -actually
        return actually

    # ---- force + drift helpers --------------------------------------------
    def _resolve_lane_to_detector(self, lane: int
                                    ) -> tuple[str, int] | None:
        """Map an engine-global lane index (0..3 unilateral, 0..7
        bilateral) to a (hand, sensor_idx) pair the detector dict
        understands. Returns None if the mapping can't be resolved
        (no detector for that hand, or lane out of range, or a
        __new__-built test engine without cfg)."""
        if not hasattr(self, "cfg") or self.cfg is None:
            return None
        try:
            n_per_hand = int(self.cfg.get("fsr.num_sensors_per_hand", 4))
        except (AttributeError, TypeError, ValueError):
            return None
        if self.hand_mode == "both":
            if 0 <= lane < n_per_hand:
                return ("right", lane)
            if n_per_hand <= lane < 2 * n_per_hand:
                return ("left", lane - n_per_hand)
            return None
        # Unilateral: the lane is the within-hand sensor index.
        if 0 <= lane < n_per_hand:
            return (self.hand_mode, lane)
        return None

    def _peak_force_for_lane(self, lane: int) -> float | None:
        """Live peak force on a lane's target sensor, calibrated to
        newtons if `fsr.force_calibration_n_per_count` is configured.
        Returns None when the sensor isn't currently pressed (a Miss
        trial, or a fake source that never produced an FSR press).

        Live means the peak so far at the moment log_trial runs. A mode
        that ends its trial on the press logs it as the press registers,
        so peak_force_n there is near the trigger force, not the press's
        own peak; the analysis reads the peak off raw.csv instead
        (true_press_force in the notebook)."""
        mapped = self._resolve_lane_to_detector(lane)
        if mapped is None:
            return None
        hand, idx = mapped
        det = self.detectors.get(hand)
        if det is None:
            return None
        peak = det.current_peak(idx)
        if peak is None:
            return None
        _peak_raw, peak_minus_baseline = peak
        return self._to_force_unit(peak_minus_baseline)

    def _impulse_for_lane(self, lane: int) -> float | None:
        """Live force-time integral on a lane's target sensor. Same
        unit conventions as _peak_force_for_lane: newton-seconds if
        a force calibration is configured, otherwise ADC-count-
        seconds. Returns None when the sensor isn't currently
        pressed."""
        mapped = self._resolve_lane_to_detector(lane)
        if mapped is None:
            return None
        hand, idx = mapped
        det = self.detectors.get(hand)
        if det is None:
            return None
        imp = det.current_impulse(idx)
        if imp is None:
            return None
        _raw, minus_baseline = imp
        return self._to_force_unit(minus_baseline)

    def _force_unit(self) -> str:
        """Return 'N' if a calibration constant is present, else
        'counts'. Stored in block_summary so the trial CSV's
        peak_force_n column is interpretable downstream.

        Goes through _force_cal_n_per_count so the label and the
        numbers cannot disagree: a zero or unparseable constant is not
        a calibration, and a block carrying one reports counts."""
        return "N" if self._force_cal_n_per_count() is not None else "counts"

    def _to_force_unit(self, value: float) -> float:
        """Counts above baseline -> whatever `_force_unit` says the
        block is in.

        One conversion for every force number a block publishes. It
        used to live inline in _peak_force_for_lane and
        _impulse_for_lane only, so the miss-force window columns
        (force_window_sum, force_window_peaks, block_summary.miss_force)
        stayed in raw counts while peak_force_n and impulse_n went to
        newtons, under a single force_unit label of "N". On a 10 N part
        with 0.01953 N per count that made mean_per_miss read 99.79 "N",
        51 times the real figure. Every caller now goes through here.

        getattr-guarded on cfg: _track_force_peaks is reachable from
        test fixtures that build an engine via __new__, and from the
        Settings screen pumping samples through an engine that has not
        run a block yet."""
        cal = self._force_cal_n_per_count()
        if cal is None:
            # Raw ADC counts. session.json records this fact under
            # block_summary.force_unit so the analyst knows the column
            # isn't in newtons.
            return float(value)
        return float(value) * cal

    def _force_cal_n_per_count(self) -> float | None:
        """The newtons-per-count constant, or None when there isn't a
        usable one.

        Zero, negative and unparseable values count as absent. A
        constant of zero would silently multiply every force number to
        nothing while _force_unit still labelled the column "N", which
        is worse than reporting counts and saying so."""
        cfg = getattr(self, "cfg", None)
        if cfg is None:
            return None
        try:
            cal = cfg.get("fsr.force_calibration_n_per_count", None)
        except Exception:
            return None
        if cal is None:
            return None
        try:
            cal = float(cal)
        except (TypeError, ValueError):
            return None
        return cal if cal > 0.0 else None

    # Cadence for the per-block drift sampler. Set to 30 s as a
    # compromise: long enough that the baseline-tracking EMA has
    # settled between samples (alpha=0.02 has roughly a 50-sample
    # half-life at 200 Hz, so well under 30 s), short enough that a
    # 5-block session still gives ~10 samples per sensor for the
    # `drift_units_per_min` slope.
    DRIFT_SAMPLE_INTERVAL_S = 30.0

    def _maybe_sample_drift(self) -> None:
        """Sample each sensor's live baseline every 30 s during the
        block. Called once per mainloop frame; the interval check
        keeps it cheap. finish_block feeds the accumulated samples
        to metrics.drift_slope to compute units-per-minute drift per
        sensor."""
        now = time.perf_counter()
        if self._last_drift_sample_t is None:
            self._last_drift_sample_t = now
            return
        if (now - self._last_drift_sample_t) < self.DRIFT_SAMPLE_INTERVAL_S:
            return
        self._last_drift_sample_t = now
        t_min = (now - self._block_t0) / 60.0
        n_per_hand = int(self.cfg.get("fsr.num_sensors_per_hand", 4))
        for hand, det in self.detectors.items():
            for idx in range(n_per_hand):
                base = det.baseline_value(idx)
                if base is None:
                    continue
                self._drift_samples.setdefault(
                    (hand, idx), []).append((t_min, float(base)))

    # ---- feedback wording -------------------------------------------------
    def feedback_phrase(self, situation: str, form: str = "line",
                        mode: str | None = None, **slots) -> str:
        """One phrase from the bank for `situation`.

        Everything patient-facing goes through here so the wording is
        checkable in one place (tests/test_feedback_wording.py) and so
        the block seed makes a replayed block show the same words.
        """
        # Built lazily as well as in __init__: several tests build an
        # engine with __new__ to skip hardware setup and still drive a
        # mode through it.
        if getattr(self, "_phrases", None) is None:
            self._phrases = feedback_bank.PhraseDeck()
            self._phrase_rng = random.Random()
        return feedback_bank.phrase(
            self._phrases, situation, form, self._phrase_rng, mode,
            **slots)

    def _feedback_popup(self, situation: str, lane: int,
                        pressed_lane: int | None = None) -> dict:
        """flash_lane kwargs for one outcome.

        Encouraging style hands back words; neutral style hands back a
        ring glyph instead, identical in size, colour and lifetime for
        every outcome so the only thing that differs between a hit and
        a miss in the EEG record is the fill.
        """
        if self.feedback_style == "neutral":
            glyph = feedback_bank.NEUTRAL_GLYPH.get(situation, "open")
            return {"popup_glyph": glyph}
        # Encouraging style shows no words per press. The tile flash
        # already says hit or not, and a word over the lanes on every
        # press was the clutter players asked to lose. Words come only
        # with a long streak (_update_streak).
        return {}

    def _park_feedback(self, screen_key: str, lane: int, popup: dict,
                       colour, label: str, marker: bool = True) -> None:
        """Hold a feedback glyph until feedback_delay_ms has passed.

        The lab style puts a fixed gap between the press and the
        feedback so the feedback ERP is not smeared into the
        response-locked activity. The 140/141 marker rides with the
        glyph, not with log_trial, so the marker marks the moment the
        participant actually saw something. marker False parks the
        glyph alone: continuous rows (force_pilot runs) get no
        feedback byte from the trial close, only from the mode's own
        corridor-exit buzz.
        """
        due = time.perf_counter() + self.feedback_delay_ms / 1000.0
        code = None
        if marker and getattr(self, "_eeg_feedback_markers", False):
            # The byte says what was drawn. In the lab style that is
            # one of three rings, and the half ring (Late, Early, near)
            # is neither a win nor a loss: sending it as 140 put those
            # trials in the positive FRN average. 142 keeps them apart.
            glyph = (popup or {}).get("popup_glyph")
            key = {"full": "feedback_positive",
                   "half": "feedback_neutral",
                   "open": "feedback_negative"}.get(glyph)
            if key is None:
                key = ("feedback_positive" if label != "Miss"
                       else "feedback_negative")
            code = eeg_trigger.CODES[key]
        if not isinstance(getattr(self, "_pending_feedback", None), list):
            self._pending_feedback = []
        self._pending_feedback.append(
            (due, screen_key, lane, dict(popup), colour, code))

    def end_outcome_flashes(self) -> None:
        """A new cue ends the last press's feedback on the tiles.

        Cues can come faster than a flash lasts. Adaptive fires on a
        beat counted from the previous cue, so at a quick pace the next
        cue landed as little as 27 ms after a correct press with that
        press's 0.4 s green still up beside it, or over it on the same
        finger, since a tile draws a flash over its cue colour. So every
        cue stops every flash and halo on the tiles, and a lab feedback
        ring still waiting out its delay is dropped with its byte: it
        would appear during this trial.
        """
        screens = getattr(self, "_screens", None) or {}
        gp = screens.get("gameplay")
        for ls in getattr(gp, "lanes", None) or []:
            end = getattr(ls, "end_flash", None)
            if callable(end):
                end()
        pending = getattr(self, "_pending_feedback", None)
        if pending:
            self._pending_feedback = [e for e in pending
                                      if e[1] != "gameplay"]

    def _drain_feedback(self, force: bool = False) -> None:
        """Spawn every parked glyph whose delay has expired.

        Called once per frame from the main loop, so the glyph appears
        on the first flip at or after its due time and the marker goes
        out on that same flip. force spawns the lot whatever the
        clock says: finish_block uses it so a block closing inside the
        delay still shows its last glyph. That glyph gets no byte: it
        appears early, and the results screen lands on top of it, so
        it is no FRN trial, and a lab epoching the BDF alone could not
        tell it from a good one. (It used to be sent and left for the
        notebook to flag; a real-time run showed the flag missing it.)
        """
        if not getattr(self, "_pending_feedback", None):
            return
        now_perf = time.perf_counter()
        still: list[tuple] = []
        for entry in self._pending_feedback:
            due, screen_key, lane, popup, colour, code = entry
            if now_perf < due and not force:
                still.append(entry)
                continue
            sc = self._screens.get(screen_key)
            if sc and hasattr(sc, "flash_lane"):
                # The ring alone. The tile flashed at the press, and
                # flashing it again here put a second green (or grey)
                # on screen 800 ms later, after the next cue, at the
                # very moment the feedback ERP is measured on. Newest
                # keywords first; a screen without them gets the call
                # it knows.
                for kwargs in ({**popup, "flash": False}, popup, {}):
                    try:
                        sc.flash_lane(lane, colour, 0.4, now_perf, **kwargs)
                        break
                    except TypeError:
                        continue
            if code is not None and now_perf >= due:
                self._eeg_send(code, t_event=now_perf)
        self._pending_feedback = still

    # ---- encouragement popups ---------------------------------------------
    # Process praise with the count in it: what the patient did, not
    # what the patient is. Trait praise ("Unstoppable!") reads as a
    # verdict on the person and makes people give up sooner after a
    # setback (Mueller and Dweck 1998, J Pers Soc Psychol).
    #
    # Big streaks only, so a message is an occasion rather than
    # something on every few presses. Ten apart at the least keeps it
    # to one message per ten trials or fewer. Reading text while
    # playing is a second task, and a second task slows responses and
    # can stop sequence learning (Bao et al 2019; Schwarb and
    # Schumacher 2012), so the measured modes in _QUIET_STREAK_MODES
    # get none at all.
    _ENCOURAGEMENT = {
        10:  "10 in a row",
        20:  "20 in a row",
        30:  "30 in a row",
        50:  "50 in a row",
        75:  "75 in a row",
        100: "100 in a row",
    }
    _QUIET_STREAK_MODES = ("reaction", "pattern")

    def _update_streak(self, was_hit: bool, screen_key: str) -> None:
        # Misses break the streak. The thresholds we already fired for this
        # block stay locked in so we don't keep popping the same message.
        adapter = getattr(self.mode, "adapter", None) if self.mode else None
        if not was_hit:
            self.hit_streak = 0
            self.miss_streak += 1
            # Three misses in a row drops the adaptive engine into recovery
            # (slower BPM + easy lane bias).
            if (adapter is not None
                    and hasattr(adapter, "enter_recovery")
                    and self.miss_streak >= self._recovery_threshold):
                adapter.enter_recovery()
            return
        # Hit: any in-progress recovery is over. Adapter can resume its
        # normal lane weighting + speed up if the patient keeps cruising.
        self.miss_streak = 0
        if adapter is not None and hasattr(adapter, "exit_recovery"):
            adapter.exit_recovery()
        self.hit_streak += 1
        if self.hit_streak not in self._ENCOURAGEMENT:
            return
        if self.hit_streak in self._streak_fired:
            return
        self._streak_fired.add(self.hit_streak)
        if self.feedback_style == "neutral":
            # No banners in the lab: a streak banner is an unscheduled
            # visual event in the middle of a trial sequence.
            return
        if getattr(self, "current_block", None) in self._QUIET_STREAK_MODES:
            return
        if (getattr(self, "current_block", None) == "rhythm"
                and getattr(self, "_protocol_active", False)):
            # The study's Rhythm block is a timing measurement, and a
            # banner is an unscheduled event on the screen whose falling
            # notes pace the presses (Iversen et al 2015). Free play
            # keeps them.
            return
        text = self._ENCOURAGEMENT[self.hit_streak]
        sc = self._screens.get(screen_key)
        if sc and hasattr(sc, "add_encouragement"):
            sc.add_encouragement(text)

    # ---- mode callbacks ----------------------------------------------------
    def on_stim(self, lane: int, trial_id: int, t_perf: float,
                buzz: bool = True, tone: bool = True) -> None:
        # Single-lane wrapper for the multi-lane path. Mirror mode
        # uses on_stim_multi to light up both hands at once; classic,
        # adaptive, and rhythm all hit one finger at a time and go
        # through this convenience wrapper.
        self.on_stim_multi([lane], trial_id, t_perf, buzz=buzz, tone=tone)

    def on_tone_lead(self, lane: int, trial_id: int,
                     t_perf: float) -> None:
        """The cue tone, sent AHEAD of the beat by latency.tone_ms so
        the sound is heard on the scored zero. Rhythm calls this on
        its tone cursor and the beat then dispatches with tone=False;
        the stimulus byte still codes the tone bit at the flip, as
        before. `t_perf` is the scheduled moment, logged on a raw row
        like the lead buzz. A loud trial's gain is set here as well,
        since the tone now plays before on_stim_multi raises it."""
        self._ensure_metric_state()
        cues = self.cue_settings()
        silent = bool(getattr(self.mode, "silent_stim", False))
        if self.audio is not None and cues.sound_before and not silent:
            try:
                is_loud = (self._is_loud_trial(self._trials_fired + 1)
                           and self.current_block != "syllables")
                self.audio.set_trial_gain(
                    self._loud_trial_boost if is_loud else 1.0)
                self.audio.play_stim(lane)
            except Exception:
                pass
        if self.raw_logger:
            self.raw_logger.queue_event(
                "stim_tone", lane=lane, t_perf=t_perf,
                detail=f"lead;trial_id={trial_id}",
                hand=self.hand_mode)

    def on_tactile_lead(self, lane: int, trial_id: int,
                        t_perf: float) -> None:
        """The tactile half of a beat cue, sent AHEAD of the beat.

        Rhythm calls this when its buzz leads the beat (a reaction
        allowance, the motor's rise, or both): the STIM goes out now,
        stretched to motor.cue_ms like any pre-press cue, and the beat
        itself follows through on_stim with buzz=False so the tone,
        the screen and the stimulus marker still sit on the scored
        zero. The EEG marker for the buzz is 22, written at the STIM
        command itself (there is no flip to anchor to), so the felt
        vibration follows the byte by latency.buzzer_ms.

        `t_perf` is the scheduled buzz moment, logged on the raw row
        the way on_stim logs the scheduled cue moment. Delivery is
        parked by trial id for the beat's trial row: the row is
        written when the note resolves, long after this call.
        """
        self._ensure_metric_state()
        cues = self.cue_settings()
        delivered: bool | None = None
        if cues.buzz_before and self.source.provides_samples:
            # Same housekeeping as a beat cue: a held-back STOP or a
            # timed-pulse stop from the previous note would cut this
            # pulse short.
            self._motor_stop_at = None
            self._after_cue_until = None
            self._pulse_stops = {}
            ok = self._send_stim(lane)
            if self.raw_logger:
                self.raw_logger.queue_event(
                    "stim_motor", lane=lane, t_perf=t_perf,
                    detail=(f"lead;delivered={'yes' if ok else 'NO'};"
                            f"trial_id={trial_id}"),
                    hand=self.hand_mode)
            self._schedule_cue_pulses(lane)
            delivered = ok
            if not ok:
                self._block_stim_failures += 1
                log.warning("Leading buzz not delivered for note %s. "
                            "Check the Arduino connection.", trial_id)
            # The command is the physical event here; the felt buzz is
            # latency.buzzer_ms later and metadata says so.
            self._eeg_send(eeg_trigger.CODES["prep_buzz_lead"],
                           lane=lane, t_event=time.perf_counter())
        self._lead_stim_delivered[trial_id] = delivered

    def on_prompt_buzz(self, lane: int, trial_id: int,
                       t_perf: float) -> bool | None:
        """One buzz on `lane` as a prompt, in the middle of a trial.

        Syllables calls this when a set is still unanswered late in its
        fall: the right finger buzzes and nothing on screen changes.
        Held under cue.buzz_before like every buzz that comes before a
        press, and only on a rig with motors. The EEG byte is 52, sent
        at the STIM command (no flip to anchor to), so the felt buzz
        follows it by latency.buzzer_ms. Returns whether the STIM went
        out, or None when no buzz was due at all.
        """
        self._ensure_metric_state()
        cues = self.cue_settings()
        if not (cues.buzz_before and self.source.provides_samples):
            if self.raw_logger:
                self.raw_logger.queue_event(
                    "prompt_buzz", lane=lane, t_perf=t_perf,
                    detail=f"delivered=off;trial_id={trial_id}",
                    hand=self.hand_mode)
            return None
        # Same housekeeping as a lead buzz: a held-back STOP or a timed
        # stop from earlier must not cut this pulse short.
        self._motor_stop_at = None
        self._after_cue_until = None
        self._pulse_stops = {}
        ok = self._send_stim(lane)
        if self.raw_logger:
            self.raw_logger.queue_event(
                "prompt_buzz", lane=lane, t_perf=t_perf,
                detail=(f"delivered={'yes' if ok else 'NO'};"
                        f"trial_id={trial_id}"),
                hand=self.hand_mode)
        self._schedule_cue_pulses(lane)
        if not ok:
            self._block_stim_failures += 1
            log.warning("Prompt buzz not delivered for trial %s. "
                        "Check the Arduino connection.", trial_id)
        self._eeg_send(eeg_trigger.CODES["stim_choice_prompt"],
                       lane=lane, t_event=time.perf_counter())
        return ok

    def on_stim_multi(self, lanes: list[int], trial_id: int,
                       t_perf: float, buzz: bool = True,
                       tone: bool = True) -> None:
        # Light up every lane in `lanes` and arm timing bars on the
        # gameplay screen. Mirror mode passes two same-finger lanes
        # (e.g. right index + left index) so the patient sees both
        # tiles go active at the same moment. In bilateral mode the
        # lane numbering is global (0..7) and each strip's enumerate
        # index matches that.
        #
        # `buzz` is whether the buzzer channel fires WITH this
        # stimulus. Rhythm passes False when its buzz already went out
        # ahead of the beat through on_tactile_lead, or never fires
        # before the beat (feedback mode): the tone and the screen
        # still announce the beat, the stimulus byte drops the buzzer
        # bit, and the trial row's delivery flag comes from the lead.
        # `tone` likewise: False when the cue tone already went out
        # ahead of the beat through on_tone_lead.
        targets = set(int(l) for l in lanes)
        # Which cue channels the patient gets before the press, and
        # whether the screen is allowed to name the finger. Both halves
        # are recorded on the trial row so a block run under one
        # combination can be told apart from another later.
        cues = self.cue_settings()
        self._last_cue_code = cues.code
        self._last_target_shown = cues.show_target
        # A SILENT stimulus: the mode wants the bookkeeping half of
        # this call (force window, timeout, raw row, EEG marker) with
        # none of the cue half. Syllables' option sets need it, because
        # the four falling tiles ARE the stimulus and any tone, screen
        # highlight or buzz here would name the finger that answers
        # them, which is the one thing that mode promises never
        # happens. Read per call so the flag can never stick on.
        silent = bool(getattr(self.mode, "silent_stim", False))
        show_on_screen = cues.show_target and not silent
        # A stim cancels any STOP held back for the previous trial's
        # after-press buzz, or it would fire mid-cue. Timed-pulse stops
        # go too: a cue firing means the pulse they belonged to is
        # done, and left pending they would cut this cue short.
        self._motor_stop_at = None
        self._after_cue_until = None
        self._pulse_stops = {}
        # Loudness variation + miss-force window both key off the stimulus.
        # Bump the trial counter, raise the audio gain on a loud trial (so
        # the cue played just below AND the feedback chime at log_trial are
        # louder), and open the force window so _feed_detectors starts
        # tracking each finger's peak from this instant.
        self._ensure_metric_state()
        self._trials_fired += 1
        self._last_stim_t_perf = float(t_perf)
        # Syllables fires on_stim once per model SYLLABLE, not once per
        # trial, so the loud-trial fraction would land on an arbitrary
        # syllable inside a word whose stress the mode teaches (and, at
        # level 4, scores): a random loudness accent the child cannot
        # tell apart from the deliberate stress cue. Suppressed here
        # rather than in the mode so the trial-CSV flag stays accurate
        # (never loud) instead of merely unheard.
        is_loud = (self._is_loud_trial(self._trials_fired)
                   and self.current_block != "syllables")
        if self.audio is not None:
            self.audio.set_trial_gain(
                self._loud_trial_boost if is_loud else 1.0)
        else:
            # No audio engine -> no boost was actually heard, so the
            # trial CSV must not claim this trial played loud.
            is_loud = False
        # Record the flag by trial id so the CSV row (written at trial
        # close, possibly after the NEXT stim fired in rhythm) still
        # reports the right trial's loudness.
        self._loud_trials_by_id[trial_id] = is_loud
        if is_loud:
            self._block_loud_trials += 1
        self._open_force_window(t_perf, trial_id)
        # Rhythm mode has its own timeout window logic; the others
        # share game.timeout_s with a current_timeout_s hook for
        # adaptive's slow-down branch.
        if self.mode is not None and hasattr(self.mode, "current_timeout_s"):
            timeout_s = float(self.mode.current_timeout_s)
        else:
            timeout_s = float(self.cfg.get("game.timeout_s", 1.0))
        # The trial's response window is the RT censoring limit; the CSV
        # logs it per trial because adaptive varies it with the cadence.
        self._last_stim_timeout_ms = timeout_s * 1000.0
        # bpm_at_trial / in_recovery must describe the pace THIS trial
        # was actually presented at, not whatever the adapter has
        # become by the time the row gets written. AdaptiveMode calls
        # adapter.record()+next_bpm() (and mirror does the same)
        # before log_trial, and a miss on this trial can also push the
        # adapter into recovery mid-log via _update_streak -- both run
        # before _trial_context would otherwise read adapter.bpm live.
        # Snapshotting here, at stim time, is the only point where
        # "the BPM this trial fired at" is unambiguous.
        adapter = getattr(self.mode, "adapter", None) if self.mode else None
        if adapter is not None:
            self._last_stim_bpm = getattr(adapter, "bpm", None)
            self._last_stim_in_recovery = getattr(
                adapter, "in_recovery", None)
        else:
            self._last_stim_bpm = None
            self._last_stim_in_recovery = None
        self.end_outcome_flashes()
        for key in ("gameplay", "rhythm"):
            sc = self._screens.get(key)
            if sc and hasattr(sc, "lanes"):
                for i, ls in enumerate(sc.lanes):
                    if key == "gameplay":
                        # Target lanes get the active fill + timing
                        # bar so the patient sees which fingers to
                        # press. Everyone else clears.
                        # With cue.show_target off the countdown must
                        # stay useful without naming the finger. A bar
                        # armed only on the target lane IS a visual
                        # cue (the tactile-only screenshots showed the
                        # target instantly), so in that condition
                        # every lane runs the identical bar and the
                        # frame carries no lane information.
                        ls.active = (i in targets) and show_on_screen
                        if (i in targets) or not show_on_screen:
                            ls.arm_timing(t_perf, timeout_s)
                        else:
                            ls.clear_timing()
                    else:
                        # Rhythm uses falling notes + target rings
                        # for "press this" cues, so lane tiles never
                        # go to their active colour mid-stream.
                        ls.active = False
        # Buzzer / vibration cue. Record whether each command was
        # actually accepted by the hardware: if the Arduino drops out
        # mid-block the patient stops feeling the cue, and without this
        # the trials would look like ordinary misses instead of a
        # hardware failure. None = motors disabled for this session, OR
        # the active source has no motors to fail (keyboard fallback).
        # Skipping the attempt entirely on a keyboard-only source keeps
        # stim_delivered=None distinct from a real delivery failure on
        # real hardware, so a keyboard session does not fabricate a
        # hardware-cue-failure signal for every trial.
        self._last_stim_delivered = None
        if not buzz:
            lead_flags = getattr(self, "_lead_stim_delivered", None)
            if lead_flags:
                self._last_stim_delivered = lead_flags.pop(trial_id, None)
        if (buzz and cues.buzz_before and self.source.provides_samples
                and not silent):
            # Buzz the TARGET fingers so the patient feels which to
            # press. The targets are grouped by board first. A board
            # asked for ONE finger gets the normal held cue: first
            # pulse now, re-armed out to motor.cue_ms. A board asked
            # for SEVERAL fingers, which only chords mode does, follows
            # motor.chord_buzz:
            #   together  every finger of the chord starts at once and
            #             is held out to motor.cue_ms, so the chord is
            #             felt as one shape, the way it is shown. A
            #             board asked for more than
            #             motor.chord_max_together fingers (3) takes
            #             the arpeggio for that chord: the firmware's
            #             source says all four motors on one board draw
            #             more than its darlington driver supplies.
            #   arpeggio  one firmware pulse per finger in fixed
            #             low-to-high lane order, onsets spaced a full
            #             pulse plus motor.arpeggio_gap_ms apart, for a
            #             rig whose driver cannot run several motors
            #             well. The follow-up pulses ride the motor
            #             queue the main loop already drains.
            # Mirror's two hands are two boards, so they buzz together
            # either way.
            by_board: dict[str, list[int]] = {}
            for lane in sorted(targets):
                resolved = self._resolve_lane_to_detector(lane)
                # An unresolvable lane gets its own group: with no way
                # to know it shares a driver, chopping the cue up on a
                # guess would be worse than the current behaviour.
                board = resolved[0] if resolved else f"?{lane}"
                by_board.setdefault(board, []).append(lane)
            try:
                gap_ms = float(self.cfg.get("motor.arpeggio_gap_ms", 40))
            except (TypeError, ValueError):
                gap_ms = 40.0
            spacing_s = (self.FIRMWARE_STIM_MS + max(0.0, gap_ms)) / 1000.0
            together = str(self.cfg.get("motor.chord_buzz", "together")
                           or "together").lower() != "arpeggio"
            try:
                max_together = int(self.cfg.get("motor.chord_max_together",
                                                3))
            except (TypeError, ValueError):
                max_together = 3
            delivered = True
            for lanes_on_board in by_board.values():
                if (together and 1 < len(lanes_on_board)
                        <= max(1, max_together)):
                    for lane in lanes_on_board:
                        ok = self._send_stim(lane, together=True)
                        if not ok:
                            delivered = False
                        if self.raw_logger:
                            self.raw_logger.queue_event(
                                "stim_motor", lane=lane, t_perf=t_perf,
                                detail=("delivered="
                                        f"{'yes' if ok else 'NO'};"
                                        "chord=together"),
                                hand=self.hand_mode)
                    for lane in lanes_on_board:
                        self._schedule_cue_pulses(lane)
                    continue
                first = lanes_on_board[0]
                ok = self._send_stim(first)
                if not ok:
                    delivered = False
                if self.raw_logger:
                    self.raw_logger.queue_event(
                        "stim_motor", lane=first, t_perf=t_perf,
                        detail=(f"delivered={'yes' if ok else 'NO'}"
                                + (";chord=arpeggio"
                                   if len(lanes_on_board) > 1 else "")),
                        hand=self.hand_mode)
                if len(lanes_on_board) == 1:
                    # Hold the motor on for the configured cue length.
                    # The firmware runs a fixed 150 ms per command, so
                    # anything longer is built by re-arming it before
                    # it expires.
                    self._schedule_cue_pulses(first)
                    continue
                if not hasattr(self, "_motor_queue"):
                    self._motor_queue = []
                base = time.perf_counter()
                for k, lane in enumerate(lanes_on_board[1:], start=1):
                    self._motor_queue.append((lane, base + k * spacing_s))
                    if self.raw_logger:
                        # Queued pulses go out via _drain_motor_queue,
                        # which does not log, so the schedule is
                        # recorded here. stim_delivered on the trial
                        # row reflects the first pulse per board only.
                        self.raw_logger.queue_event(
                            "stim_motor", lane=lane, t_perf=t_perf,
                            detail=("arpeggio_offset_ms="
                                    f"{k * spacing_s * 1000.0:.0f}"),
                            hand=self.hand_mode)
            self._last_stim_delivered = delivered
            if not delivered:
                self._block_stim_failures += 1
                log.warning("Buzzer cue not delivered for trial %s. "
                             "Check the Arduino connection.", trial_id)
        # Pre-press cue tone, in every mode including rhythm. It used
        # to be skipped in rhythm so it could not fight the music, but
        # that left rhythm as the one mode where a cue switch did
        # nothing. cue.sound_before is how it gets turned off now, per
        # block, for whatever reason the researcher has. play_stim only
        # fires for the lowest target lane in a multi-lane stim so two
        # finger tones don't pile into one beat in mirror mode.
        if (self.audio is not None and cues.sound_before and not silent
                and tone):
            try:
                self.audio.play_stim(min(targets))
            except Exception:
                pass
        if self.raw_logger:
            # One raw-log line per lane so an analyst running the
            # mirror-mode raw CSV doesn't lose the second-hand stim.
            for lane in sorted(targets):
                self.raw_logger.queue_event("stim", lane=lane,
                                             t_perf=t_perf,
                                             detail=f"trial_id={trial_id}",
                                             hand=self.hand_mode)
        # EEG stimulus marker. Armed here, wired by the frame loop
        # straight after the flip that shows this stimulus, so the
        # byte tracks photons rather than update order. The byte codes
        # the cue condition (visual, tone, buzzer mixes produce
        # different ERPs and must never be pooled); lane identity
        # rides the raw.csv marker row instead, because 8 lanes x 8
        # cue conditions does not fit one band. Pattern mode overrides
        # the band with its sequence-status codes via eeg_stim_code.
        markers = getattr(self, "markers", None)
        if markers is not None and markers.active:
            eeg_code = None
            hook = getattr(self.mode, "eeg_stim_code", None)
            if callable(hook):
                try:
                    eeg_code = hook()
                except Exception as e:
                    log.warning("mode eeg_stim_code failed: %s", e)
            if eeg_code is None:
                eeg_code = eeg_trigger.stim_code(cues.sound_before,
                                                 cues.buzz_before,
                                                 cues.show_target,
                                                 buzz_now=buzz)
            pending = getattr(self, "_pending_eeg_stim", None)
            if pending is None:
                pending = self._pending_eeg_stim = []
            pending.append((int(eeg_code), min(targets)))

    def log_segment_start(self, name: str, trial_id: int,
                           lane: int | None, t_perf: float) -> None:
        """Mark the start of a scored segment in the raw stream.

        The continuous modes score windows of the 200 Hz trace (a lit
        hold, a blind hold, the release half of a ramp), and the
        notebook must cut those windows out of raw.csv exactly. The
        trial row's segment_times column carries the bounds, and these
        event rows bracket the same windows inside the stream itself,
        so a cut can be verified against the file it is cutting.
        """
        if self.raw_logger:
            self.raw_logger.queue_event(
                "segment_start", lane=lane, t_perf=t_perf,
                detail=f"trial_id={trial_id};segment={name}",
                hand=self.hand_mode)

    def log_segment_end(self, name: str, trial_id: int,
                         lane: int | None, t_perf: float) -> None:
        """Mark the end of a scored segment; pairs with
        log_segment_start by trial_id and name."""
        if self.raw_logger:
            self.raw_logger.queue_event(
                "segment_end", lane=lane, t_perf=t_perf,
                detail=f"trial_id={trial_id};segment={name}",
                hand=self.hand_mode)

    def log_trial(self, trial, outcome: TrialResult, now: float,
                   cue_lanes: list[int] | None = None,
                   stimulus: str = "",
                   pattern_trial: bool | None = None,
                   correct_lanes: list[int] | None = None,
                   continuous=None,
                   hand: str | None = None,
                   mirror_hand_rts: tuple[float | None, float | None]
                   | None = None,
                   error_type: str | None = None,
                   response_t_perf: float | None = None,
                   after_press_cue: bool = True) -> None:
        """Close out one cadence-style trial.

        `cue_lanes` is which finger(s) the after-press cue should fire
        on, defaulting to the single target lane. Mirror mode passes
        both hands' copies because the patient pressed both.
        `after_press_cue` False declines the confirmation buzz for
        this row whatever cue.buzz_after says: echo's motors are
        show-phase only by design, so a buzz on the finger that just
        finished the reproduction is exactly what that mode promises
        never happens. The chime is not affected.

        `stimulus` is anything shown beyond a lane highlight: the word
        in syllables mode, the chord in chords mode. `pattern_trial`
        marks whether the lane came from pattern mode's repeating
        sequence (True) or a random probe (False); None leaves the
        column empty, which is every other mode.

        `correct_lanes` is every lane the trial required, for the CSV's
        correct_keys column. Chords passes the whole target set so the
        row says which fingers the chord asked for, not just the one
        the row is keyed on; None keeps the single-lane default.

        `continuous` is a ContinuousTrialLog (finger_rehab.data.logger) for
        trials whose stimulus is a trajectory or a timed pulse rather
        than a lane highlight. It fills the waveform, waveform_params,
        waveform_seed and segment_times columns; None leaves all four
        empty, which is every threshold mode.

        `hand` overrides the row's hand column with a per-trial value
        (right/left) instead of the block-level self.hand_mode. A
        both-hands block plays every lane with a single hand_mode of
        "both", which is correct at the block level but wrong at the
        row level: a bilateral reaction block's trial rows all said
        hand="both" even though each single trial only ever cued one
        board, so the trial-level side was unrecoverable from
        trials.csv alone. None keeps the old block-level behaviour for
        every other caller; widening those to a per-trial hand too is
        out of scope for this fix and each has its own trial-hand
        story (mirror always plays both hands on one trial, so "both"
        is the right row-level answer there, not a bug to fix).

        `mirror_hand_rts` is (right_rt_ms, left_rt_ms): each hand's OWN
        press latency in ms from stim to press, independent of
        `time_difference_ms`, which mirror scores on the LATER of the
        two presses so the outcome reflects synchronisation, not
        per-hand speed. Without this a mirror trial's row could never
        say how fast either hand actually was, only how in-sync the
        pair was, so no analysis could split mirror performance by
        hand even though synchronised bilateral movement is the whole
        point of the mode. None in a slot means that side never
        pressed on this trial (a Miss on that side); None passed
        wholesale is every other mode, where both columns stay empty.

        `error_type` overrides the had_incorrect_press-derived value
        below (wrong_finger / timeout) with the caller's own error
        code. Syllables passes its own taxonomy (timeout / extra_tap /
        missing_tap) here: a Miss caused by a wrong COUNT of taps is
        not a wrong finger and not necessarily a timeout, and the
        derived logic has no way to tell an extra tap from silence.
        None keeps the derived value, which is every other caller.

        `response_t_perf` is the perf_counter time of the physical
        press the trial's EEG response marker should lock to. It
        exists for modes whose outcome.rt_ms is NOT stim-to-press
        (syllables: first-tap RT from RESPOND start free-paced, mean
        signed asynchrony paced), where stim_t_perf + rt_ms lands
        seconds before the actual press. None keeps the stim + rt
        reconstruction, which is exact for the classic-style modes. A
        caller who passes it on a Miss is also asserting a press
        happened, so no resp_timeout (130, deadline expired with no
        press) is fabricated for that trial.
        """
        self._ensure_metric_state()
        gp = self._screens.get("gameplay")
        if gp and hasattr(gp, "set_message"):
            # Flash colour matches the outcome: green for a hit (gold for
            # a Perfect), grey for a miss or a press before the cue. A
            # hit's flash also carries a tick, so it reads without colour.
            colour = self._outcome_colour(outcome.label)
            # The outcome label rides on the lane popup, not the
            # centred message line. Passing it straight to flash_lane
            # means the popup can never pick up a stale message from
            # the previous trial, and the message line stays free for
            # mode-authored text (reaction's RT readout, level-ups)
            # so the same words are never on screen twice.
            # The raw label is data, not words for a patient: "Miss"
            # in 42 pt above the lane is exactly the feedback a
            # rehabilitation tool should never give. feedback_bank
            # turns the label plus the trial's shape (pressed at all?
            # a different finger?) into wording that keeps the
            # information and drops the verdict.
            situation = feedback_bank.situation_for(
                outcome.label,
                pressed=bool(trial.keys_pressed),
                incorrect=bool(trial.incorrect_presses),
                rt_ms=outcome.rt_ms,
                mode=self.current_block)
            popup = self._feedback_popup(
                situation, trial.lane,
                trial.incorrect_presses[0][0]
                if trial.incorrect_presses else None)
            if self.feedback_delay_ms > 0:
                # Neutral (lab) style: nothing appears until the fixed
                # delay is up, so the glyph is not a response-locked
                # visual event. Park it and let update() spawn it.
                gp.flash_lane(trial.lane, colour, 0.4, now)
                self._park_feedback("gameplay", trial.lane, popup,
                                     colour, outcome.label,
                                     marker=continuous is None)
            else:
                gp.flash_lane(trial.lane, colour, 0.4, now, **popup,
                              mark=self._hit_mark(colour))
            # Clear the timing bar + deactivate every strip now that the
            # trial is done. The next stim will re-arm the right lane.
            for ls in gp.lanes:
                ls.clear_timing()
                ls.active = False
        # After-press cues. A correct press is any non-Miss outcome:
        # the patient hit the cued finger inside the window, and a
        # trial spoiled by a wrong finger has already been downgraded
        # to Miss by the mode, so neither a timeout nor a fumble
        # reaches the cue.
        cues = self.cue_settings()
        correct_press = outcome.label != "Miss"
        # Syllables promises "no punishment sound" and config/default.
        # yaml's own comment on cue.sound_after says the same
        # ("No error sound plays anywhere in this mode"), but the
        # generic rule above chimes on any non-Miss outcome, so a
        # wrong_order/off_beat/wrong_stress "Good" trial (screen text
        # "SO CLOSE!") played the success chime, and a Miss that broke
        # a streak still thunked. Syllables only chimes on a genuinely
        # clean word (Great) and never thunks.
        is_syllables = self.current_block == "syllables"
        chime_on = correct_press and (
            outcome.label == "Great" if is_syllables else True)
        # No sound for a press that did not land: the streak-break
        # thunk was the one negative cue left, and nothing in the game
        # tells the player off.
        if self.audio:
            try:
                if chime_on and cues.sound_after:
                    self.audio.play_hit(combo=self.hit_streak)
            except Exception:
                pass
            # A loud trial has now played its feedback at the boosted
            # gain; drop it back so the next non-loud trial is normal.
            self.audio.set_trial_gain(1.0)
        if correct_press and cues.buzz_after and after_press_cue:
            self._fire_after_press_cue(
                list(cue_lanes) if cue_lanes else [trial.lane])
        # Capture streak BEFORE _update_streak runs so the trial row
        # records what the patient came IN with, not what they leave
        # with. Used by motor-learning analysis.
        streak_before = self.hit_streak
        # Score uses pace + streak multipliers. Multipliers are computed
        # BEFORE _update_streak so the first hit of a run gets 1.0x and
        # subsequent hits earn the combo bonus.
        gained = self._score_for(outcome.points, outcome.label)
        self.score += gained
        self._last_gained = gained         # used by the HUD popup
        # A hardware-voided close (sensor gone mid-trial, or a run
        # with no usable signal) is not patient behaviour: it must not
        # break the streak (three of them would push the adaptive
        # controller into recovery), and it must not count as a miss
        # in the block tallies or per-lane charts. The row itself
        # still logs, carrying its own error_type.
        if (error_type is None and outcome.label == "Miss"
                and not trial.incorrect_presses
                and self._drop_overlaps(
                    hand or self.hand_mode,
                    getattr(trial, "stim_t_perf", None)
                    or getattr(self, "_last_stim_t_perf", None),
                    now)):
            # No press, and a board was away somewhere between the
            # stimulus and the deadline: the patient may well have
            # pressed a pad nobody was reading. Same treatment adaptive
            # and chords already give their own detected drops.
            error_type = "device_drop"
        hardware_void = error_type in ("device_drop", "no_signal")
        if hardware_void:
            # Count every hardware-voided close, not only the subset
            # the engine detected for itself just above. adaptive and
            # chords pass device_drop in, and force_pilot passes
            # no_signal, and those rows were being voided out of hits
            # and misses while connection.voided_trials stayed at the
            # engine-detected count. On an eight-second drop that read
            # 1 against five voided rows in trials.csv.
            self._block_drop_voided = getattr(
                self, "_block_drop_voided", 0) + 1
        if not hardware_void:
            self._update_streak(outcome.label != "Miss", "gameplay")
            if outcome.label == "Miss":
                self.misses += 1
            else:
                self.hits += 1
        # Close the miss-force window: on a miss, bank the summed
        # per-finger peak into the running total; either way disarm the
        # window and keep the snapshot for this trial's CSV row.
        fw_sum, fw_peaks = self._close_force_window(
            outcome.label == "Miss")
        # Block-summary aggregates: RT + wrong-press trial count. A
        # Miss can still carry an rt_ms (mirror's async-gap downgrade
        # and the wrong-finger-then-correct downgrade both keep it for
        # the CSV row's time_difference_ms), so gate on the label too
        # -- otherwise a Miss trial double-counts as both a hit (via
        # this RT) and a miss (via _per_lane_misses below), inflating
        # hit_rate, n_trials and avg_rt_ms.
        if outcome.rt_ms is not None and outcome.label != "Miss":
            self._block_rt_sum += float(outcome.rt_ms)
            self._block_rt_count += 1
        if trial.incorrect_presses:
            self._block_wrong_press_trials += 1
        # Per-lane stats for the Results-screen histograms. Each
        # trial's RT goes onto the TARGET lane's list (so the mean
        # answers "how fast does the patient press finger N when it's
        # the target"). Misses + wrong presses against the target are
        # counted separately so the misclick chart shows where the
        # patient struggled. setdefault-on-self lets test fixtures
        # that build the engine via __new__ (skipping __init__) still
        # call log_trial without an AttributeError.
        if not hasattr(self, "_per_lane_rts"):
            self._per_lane_rts = {}
        if not hasattr(self, "_per_lane_misses"):
            self._per_lane_misses = {}
        if not hasattr(self, "_per_lane_wrong"):
            self._per_lane_wrong = {}
        if not hasattr(self, "_per_lane_peak_force"):
            self._per_lane_peak_force = {}
        if outcome.rt_ms is not None and outcome.label != "Miss":
            self._per_lane_rts.setdefault(trial.lane, []).append(
                float(outcome.rt_ms))
        if outcome.label == "Miss" and not hardware_void:
            self._per_lane_misses[trial.lane] = (
                self._per_lane_misses.get(trial.lane, 0) + 1)
        # Each wrong-finger press on this trial counts against the
        # target lane (it's the lane that didn't get hit on time, the
        # patient hit a neighbour by mistake).
        for _wrong_lane, _t in trial.incorrect_presses:
            self._per_lane_wrong[trial.lane] = (
                self._per_lane_wrong.get(trial.lane, 0) + 1)
        # Mirror's own trained quantity: the |right - left| press gap.
        # Only banked on a clean pair (no wrong-finger press on this
        # trial) so a fumble's error-recovery time doesn't get counted
        # as coordination -- same rule the notebook's asynchrony
        # section applies. Feeds the mirror block_summary section and
        # the per-trial popup below.
        if mirror_hand_rts is not None and not trial.incorrect_presses:
            r_rt, l_rt = mirror_hand_rts
            if r_rt is not None and l_rt is not None:
                if not hasattr(self, "_mirror_gaps_ms"):
                    self._mirror_gaps_ms = []
                    self._mirror_right_rts_ms = []
                    self._mirror_left_rts_ms = []
                self._mirror_gaps_ms.append(abs(r_rt - l_rt))
                self._mirror_right_rts_ms.append(r_rt)
                self._mirror_left_rts_ms.append(l_rt)
        # Capture peak force + impulse for the trial. Both are live
        # (finger still down at log_trial time) so we sample the
        # detector's running values. None on a Miss because there's
        # no rising edge.
        peak_force_n_value = self._peak_force_for_lane(trial.lane)
        if peak_force_n_value is not None:
            self._per_lane_peak_force.setdefault(
                trial.lane, []).append(peak_force_n_value)
        impulse_n_value = self._impulse_for_lane(trial.lane)
        if impulse_n_value is not None:
            if not hasattr(self, "_per_lane_impulse"):
                self._per_lane_impulse = {}
            self._per_lane_impulse.setdefault(
                trial.lane, []).append(impulse_n_value)
        keys = ",".join(str(k + 1) for k in trial.keys_pressed)
        had_incorrect = bool(trial.incorrect_presses)
        first_inc_ms = ""
        first_inc_lane = ""
        if had_incorrect:
            first_inc_ms = f"{(trial.incorrect_presses[0][1] - trial.stim_t_perf) * 1000.0:.1f}"
            # First wrong-finger lane (1-indexed) so the analyst can see
            # exactly which finger fired instead of the target. Adjacent-
            # finger errors (e.g. ring instead of middle) are common in
            # rehab patients and worth analysing separately from
            # "completely wrong hand" errors.
            first_inc_lane = str(trial.incorrect_presses[0][0] + 1)
        # EEG response marker, correctness in the byte. One marker per
        # trial, for the trial's FIRST classified response: the correct
        # press, the first wrong-finger press of a downgraded trial, or
        # the deadline of a genuine timeout (130 is bookkeeping only, a
        # miss has no response onset). t_event carries the press's own
        # detector timestamp, so the wire byte may trail it by the
        # frame-loop queue latency (and, for a wrong-press trial that
        # ran on to its timeout, by up to the response window); offline
        # epoching corrects from the logged t_event. Mirror trials get
        # one marker per hand because hand identity is what the LRP is
        # made of.
        if continuous is not None:
            # Continuous rows (force_pilot runs) get
            # NO response or feedback markers: there is no press onset
            # to lock 100+lane to (the spec defines the response band
            # as response-locked press markers for LRP/MRCP averaging)
            # and a low-tracking Miss is not an expired deadline, so
            # 130 would lie too. force_pilot's corridor-exit buzz
            # emits its own 141 from the mode instead.
            pass
        else:
            sent_response = False
            if mirror_hand_rts is not None:
                # One marker per hand, whatever the trial's label:
                # hand identity is what the LRP is made of, and a pair
                # downgraded to Miss by the synchrony gate still has
                # two real presses at known times to lock to.
                r_rt, l_rt = mirror_hand_rts
                tid = getattr(trial, "trial_id", None)
                if r_rt is not None:
                    if not self._eeg_hand_already_sent(tid, trial.lane):
                        self._eeg_send(
                            eeg_trigger.response_code("correct",
                                                      trial.lane),
                            lane=trial.lane,
                            t_event=trial.stim_t_perf + r_rt / 1000.0)
                    sent_response = True
                if l_rt is not None:
                    left_lane = trial.lane + 4
                    if not self._eeg_hand_already_sent(tid, left_lane):
                        self._eeg_send(
                            eeg_trigger.response_code("correct", left_lane),
                            lane=left_lane,
                            t_event=trial.stim_t_perf + l_rt / 1000.0)
                    sent_response = True
            first_was_wrong = bool(
                had_incorrect and self._eeg_wrong_already_sent(
                    *trial.incorrect_presses[0]))
            if not sent_response:
                if outcome.label != "Miss" and first_was_wrong:
                    # A wrong finger came first and is already on the
                    # wire as this trial's response byte. Syllables
                    # scores such a set Good, and a correct byte here
                    # would be a second response byte for one press,
                    # stamped with the wrong press's time.
                    pass
                elif outcome.label != "Miss":
                    self._eeg_send(
                        eeg_trigger.response_code("correct", trial.lane),
                        lane=trial.lane,
                        t_event=(response_t_perf
                                 if response_t_perf is not None
                                 else (trial.stim_t_perf
                                       + outcome.rt_ms / 1000.0
                                       if outcome.rt_ms is not None
                                       else now)))
                elif had_incorrect:
                    wrong_lane, wrong_t = trial.incorrect_presses[0]
                    # Normally already on the wire from the press itself
                    # (eeg_wrong_press); only a mode that never called
                    # it gets the byte here, late but with the press
                    # time in t_event.
                    if not self._eeg_wrong_already_sent(wrong_lane, wrong_t):
                        self._eeg_send(
                            eeg_trigger.response_code("wrong", wrong_lane),
                            lane=wrong_lane, t_event=wrong_t)
                elif response_t_perf is None:
                    self._eeg_send(eeg_trigger.CODES["resp_timeout"],
                                   t_event=now)
                # else: the caller told us a press happened (syllables
                # extra/missing-tap Miss), so no marker at all beats a
                # fabricated deadline-expired code.
            # Feedback markers are optional (FRN work only): the
            # discrete moment the outcome flash and chime appear is
            # right here.
            # With a feedback delay set (lab style) the marker rides
            # with the glyph instead, on the flip the participant
            # actually saw it: see _park_feedback / _drain_feedback.
            if (getattr(self, "_eeg_feedback_markers", False)
                    and self.feedback_delay_ms <= 0):
                self._eeg_send(eeg_trigger.CODES[
                    "feedback_positive" if outcome.label != "Miss"
                    else "feedback_negative"], t_event=now)
        if self.trial_logger:
            row = {
                "participant": self.session.participant,
                "age": self.session.age,
                "hand": hand or self.hand_mode,
                "block": self.current_block,
                "trial": trial.trial_id,
                "lane": trial.lane + 1,
                "time_difference_ms": "" if outcome.rt_ms is None else f"{outcome.rt_ms:.1f}",
                "early_late": outcome.label,
                "points": outcome.points,
                "feedback": outcome.label,
                # A Miss caused by an incorrect press (the mode's
                # wrong-press-downgrades-to-Miss rule) is not a timeout:
                # the trial finished promptly, on the wrong finger. Only
                # a Miss with no incorrect press at all is a genuine
                # timeout. Without this split, filtering trials.csv on
                # error_type=="timeout" silently pulls in every wrong-
                # finger-caused Miss too.
                "error_type": (error_type if error_type is not None
                               else ("" if outcome.label != "Miss"
                                     else ("wrong_finger" if had_incorrect
                                           else "timeout"))),
                "keys_pressed": keys,
                # Comma-joined 1-indexed lanes, matching keys_pressed,
                # so a chord row parses the same way a press list does.
                "correct_keys": ",".join(
                    str(l + 1) for l in (sorted(correct_lanes)
                                          if correct_lanes
                                          else [trial.lane])),
                "num_presses": len(trial.keys_pressed),
                "had_incorrect_press": "TRUE" if had_incorrect else "FALSE",
                "first_incorrect_ms": first_inc_ms,
                "first_incorrect_lane": first_inc_lane,
                "mirror_right_rt_ms": (
                    "" if mirror_hand_rts is None or mirror_hand_rts[0] is None
                    else f"{mirror_hand_rts[0]:.1f}"),
                "mirror_left_rt_ms": (
                    "" if mirror_hand_rts is None or mirror_hand_rts[1] is None
                    else f"{mirror_hand_rts[1]:.1f}"),
                "peak_force_n": (
                    f"{peak_force_n_value:.3f}"
                    if peak_force_n_value is not None else ""
                ),
                "impulse_n": (
                    f"{impulse_n_value:.4f}"
                    if impulse_n_value is not None else ""
                ),
                # Protocol phase (pretest/main/aftertest) or empty
                # when no protocol is running. Empty rows don't break
                # parsers that ignore unknown columns.
                "phase": getattr(self, "_current_phase", "") or "",
            }
            # Capture-completeness fields: loudness flag (stimulus
            # property), response window (RT censoring limit), and the
            # all-finger force window for this trial.
            fw_sum_str, fw_peaks_str = self._format_force_window(
                fw_sum, fw_peaks)
            loud = self._loud_trials_by_id.get(trial.trial_id)
            row["loud_trial"] = ("" if loud is None
                                  else ("TRUE" if loud else "FALSE"))
            row["timeout_ms"] = (
                f"{self._last_stim_timeout_ms:.0f}"
                if self._last_stim_timeout_ms is not None else "")
            row["force_window_sum"] = fw_sum_str
            row["force_window_peaks"] = fw_peaks_str
            row["cue_flags"] = self._last_cue_code
            row["stimulus"] = stimulus or ""
            row["pattern_trial"] = ("" if pattern_trial is None
                                     else ("TRUE" if pattern_trial
                                           else "FALSE"))
            row["cue_target_shown"] = ("TRUE" if self._last_target_shown
                                        else "FALSE")
            sd = getattr(self, "_last_stim_delivered", None)
            row["stim_delivered"] = ("" if sd is None
                                      else ("TRUE" if sd else "FALSE"))
            # Continuous-trial description: enough to regenerate the
            # target trajectory and cut the raw trace, or four empty
            # cells for every threshold mode.
            if continuous is not None:
                from ..data.logger import (pack_segments,
                                            pack_waveform_params)
                row["waveform"] = continuous.waveform
                row["waveform_params"] = pack_waveform_params(
                    continuous.params or {})
                row["waveform_seed"] = (
                    "" if continuous.seed is None
                    else str(continuous.seed))
                row["segment_times"] = pack_segments(
                    continuous.segments or [])
            row.update(self._trial_context(streak_before))
            self.trial_logger.write(row)
        self._maybe_resave_metadata()

    def _trial_context(self, streak_before: int,
                        song_time_s: float | None = None) -> dict:
        """Per-trial research-context fields. Block-relative time, engine
        BPM if adaptive, hit streak entering the trial, recovery flag,
        song position for rhythm. Empty strings for fields that don't
        apply to the current mode so the CSV stays self-describing."""
        bpm = ""
        in_recovery = ""
        adapter = getattr(self.mode, "adapter", None) if self.mode else None
        if adapter is not None:
            # bpm_at_trial/in_recovery must say what this trial was
            # PRESENTED at, snapshotted in on_stim_multi. record() +
            # next_bpm() (called by the mode before log_trial) and
            # _update_streak's recovery entry (called above, still
            # before this point) both mutate adapter.bpm/in_recovery
            # for the NEXT trial; reading them live here would log the
            # next trial's pace onto this trial's row. Fall back to a
            # live read only if a stim snapshot was never taken (e.g.
            # a test fixture that calls log_trial without on_stim).
            bpm_val = getattr(self, "_last_stim_bpm", None)
            if bpm_val is None:
                bpm_val = getattr(adapter, "bpm", None)
            if bpm_val is not None:
                bpm = f"{float(bpm_val):.1f}"
                # Track BPM range for the block summary.
                if (self._block_bpm_min is None
                        or float(bpm_val) < self._block_bpm_min):
                    self._block_bpm_min = float(bpm_val)
                if (self._block_bpm_max is None
                        or float(bpm_val) > self._block_bpm_max):
                    self._block_bpm_max = float(bpm_val)
            ir = getattr(self, "_last_stim_in_recovery", None)
            if ir is None:
                ir = getattr(adapter, "in_recovery", None)
            if ir is not None:
                in_recovery = "TRUE" if ir else "FALSE"
        # Block-relative time from the perf_counter anchor.
        t0 = getattr(self, "_block_t0", None)
        block_t = f"{time.perf_counter() - t0:.3f}" if t0 else ""
        # Update running block summary aggregates.
        if streak_before > self._block_peak_streak:
            self._block_peak_streak = streak_before
        st = f"{song_time_s:.3f}" if song_time_s is not None else ""
        return {
            "iso_ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "block_t_s": block_t,
            "bpm_at_trial": bpm,
            "streak_at_trial": str(streak_before),
            "in_recovery": in_recovery,
            "song_time_s": st,
        }

    def _maybe_resave_metadata(self) -> None:
        """Periodically re-write metadata.json with up-to-date score /
        hits / misses so a hard crash mid-block leaves something
        useful behind, not just the initial in-progress marker. Runs
        every 10 trials so the IO cost stays negligible."""
        if not self.session_paths:
            return
        n = self.hits + self.misses
        if n <= 0 or n % 10 != 0:
            return
        try:
            self.session.notes = (
                f"block in progress: trial {n}, "
                f"score {self.score}, hits {self.hits}/{n}"
            )
            self.session.save(self.session_paths.metadata_json)
        except Exception as e:
            log.warning("periodic metadata save failed: %s", e)

    def log_srt_trial(self, row: dict, hit: bool,
                      void: bool = False) -> None:
        """One SRT trial in trials.csv, under the same context columns
        as every other mode. Counts toward hits and misses for the
        results ring and nothing else: no score, no streak, no cue and
        no feedback word, because the SRT draws its practice feedback
        itself, exactly as the lab's script did, and nothing at all in
        the learning and post-test blocks. `void` is a silent trial
        the board was away for: the rig's, counted with the other
        modes' device_drop rows and in neither tally."""
        if void:
            self._block_drop_voided = getattr(
                self, "_block_drop_voided", 0) + 1
        elif hit:
            self.hits += 1
        else:
            self.misses += 1
        if not self.trial_logger:
            return
        out = {
            "participant": self.session.participant,
            "age": self.session.age,
            "hand": self.hand_mode,
            "block": self.current_block,
            "phase": getattr(self, "_current_phase", "") or "",
        }
        out.update(self._trial_context(self.hit_streak))
        out.update(row)
        self.trial_logger.write(out)

    def log_reaction_event(self, trial_id: int, lane: int | None,
                            label: str, error_type: str,
                            rt_ms: float | None = None,
                            pressed_lane: int | None = None,
                            press_offset_ms: float | None = None,
                            points: int = 0,
                            stimulus: str = "",
                            target_shown: bool | None = None,
                            hand: str | None = None,
                            press_t_perf: float | None = None) -> None:
        """Write a trial row for a reaction-mode event that never
        became a scorable trial: foreperiod false starts, sub-cut
        anticipations, wrong fingers in the simple sub-mode, and catch
        outcomes.

        `hand` is the same per-trial override log_trial takes: None
        falls back to the block-level hand_mode. `lane` being None (a
        foreperiod or catch false start fires before any board is
        cued) does not by itself mean there is no side to derive: the
        caller can still resolve one from `pressed_lane`, the board
        the false-start press actually landed on.

        log_trial is deliberately NOT reused for these. It counts
        every non-Miss row as a hit, extends the streak, and fires the
        after-press confirmation cues, all of which would reward a
        press the reaction protocol says gets neutral feedback (and a
        survived catch trial has no press at all). This path writes
        the same CSV schema and per-trial context, and leaves the
        score, the streak and the cue channels alone; the mode owns
        the on-screen message for these events.

        `lane` is the cued target when one existed (anticipation /
        wrong finger), None when no stimulus ever fired (foreperiod
        false starts, catch trials). `error_type` lands in the CSV's
        error_type column: false_start / anticipation / wrong_finger /
        catch_false_start, or "" for a survived catch.

        `press_t_perf` is the pressing event's own detector timestamp,
        used as the EEG marker's t_event so the marker rides the 200 Hz
        crossing clock, not the frame the row was written on. None (a
        survived catch, or an old caller) falls back to send time.
        """
        self._ensure_metric_state()
        # EEG response markers for events that never became scorable
        # trials. Every anticipatory press (foreperiod, catch, sub-cut)
        # shares the 120 band so guesses never pollute the reaction
        # averages; a wrong finger in simple mode is a real wrong-
        # finger response (110 band). A survived catch has no press
        # and gets nothing here; its virtual onset (25) is the mode's.
        if pressed_lane is not None:
            if error_type in ("false_start", "anticipation",
                              "catch_false_start"):
                self._eeg_send(
                    eeg_trigger.response_code("anticipation", pressed_lane),
                    lane=pressed_lane, t_event=press_t_perf)
            elif error_type == "wrong_finger":
                self._eeg_send(
                    eeg_trigger.response_code("wrong", pressed_lane),
                    lane=pressed_lane, t_event=press_t_perf)
        # Whether a stimulus had fired for this attempt decides which
        # per-stim fields (loudness, response window, delivery flag,
        # force window) genuinely apply to the row.
        stim_fired = error_type in ("anticipation", "wrong_finger")
        fw_sum: float | None = None
        fw_peaks: dict[int, float] = {}
        if stim_fired and self._force_window_trial_id == trial_id:
            fw_sum, fw_peaks = self._close_force_window(False)
        if not self.trial_logger:
            return
        row = {
            "participant": self.session.participant,
            "age": self.session.age,
            "hand": hand or self.hand_mode,
            "block": self.current_block,
            "trial": trial_id,
            "lane": "" if lane is None else lane + 1,
            "time_difference_ms": ("" if rt_ms is None
                                    else f"{rt_ms:.1f}"),
            "early_late": label,
            "points": points,
            "feedback": label,
            "error_type": error_type,
            "keys_pressed": ("" if pressed_lane is None
                              else str(pressed_lane + 1)),
            "correct_keys": "" if lane is None else str(lane + 1),
            "num_presses": 0 if pressed_lane is None else 1,
            "had_incorrect_press": ("TRUE" if error_type == "wrong_finger"
                                     else "FALSE"),
            "first_incorrect_ms": ("" if press_offset_ms is None
                                    else f"{press_offset_ms:.1f}"),
            "first_incorrect_lane": (
                str(pressed_lane + 1)
                if error_type == "wrong_finger" and pressed_lane is not None
                else ""),
            "phase": getattr(self, "_current_phase", "") or "",
            "stimulus": stimulus or "",
        }
        loud = (self._loud_trials_by_id.get(trial_id)
                if stim_fired else None)
        row["loud_trial"] = ("" if loud is None
                              else ("TRUE" if loud else "FALSE"))
        row["timeout_ms"] = (
            f"{self._last_stim_timeout_ms:.0f}"
            if stim_fired and self._last_stim_timeout_ms is not None
            else "")
        fw_sum_str, fw_peaks_str = self._format_force_window(
            fw_sum, fw_peaks)
        row["force_window_sum"] = fw_sum_str
        row["force_window_peaks"] = fw_peaks_str
        # Cue state read live rather than from the last stim: for a
        # no-stim event (false start, catch) the last stim belongs to
        # an earlier attempt and would mislabel this row. A mode whose
        # screen never names the target (Buzz Hunt) passes
        # target_shown=False explicitly: the live show_target toggle
        # describes what THAT mode's screen would show, and Buzz Hunt
        # shows nothing whatever the toggle says.
        cues = self.cue_settings()
        row["cue_flags"] = cues.code
        shown = cues.show_target if target_shown is None else target_shown
        row["cue_target_shown"] = "TRUE" if shown else "FALSE"
        sd = self._last_stim_delivered if stim_fired else None
        row["stim_delivered"] = ("" if sd is None
                                  else ("TRUE" if sd else "FALSE"))
        row.update(self._trial_context(self.hit_streak))
        self.trial_logger.write(row)

    @staticmethod
    def _rhythm_chart_record(bm) -> dict | None:
        """The block summary's chart record: the frozen file's, or a
        hash of a chart built from the audio."""
        if bm is None:
            return None
        from ..audio.beatmap import chart_sha
        chart = getattr(bm, "chart", None)
        rec = (dict(chart) if isinstance(chart, dict)
               else {"source": "extracted"})
        if "sha" not in rec:
            try:
                rec["sha"] = chart_sha(getattr(bm, "notes", []) or [])
            except (AttributeError, KeyError, TypeError, ValueError):
                rec["sha"] = None
        return rec

    def log_rhythm_hit(self, sched_note, offset_ms: float, label: str,
                       points: int, now: float,
                       was_pressed: bool = True,
                       t_press_perf: float | None = None) -> None:
        """Log a rhythm trial row.

        `t_press_perf` is the press's own perf_counter timestamp
        (PressEvent.t_perf). It exists because `now` here is SONG time
        (seconds since countdown end) while every EEG marker's t_event
        is defined on the perf_counter clock the 200 Hz samples share;
        passing `now` to _eeg_send put rhythm response markers seconds
        of clock-origin away from the sample stream. None (the expiry
        path, or an old caller) falls back to perf_counter at log
        time.

        `was_pressed` distinguishes the two ways a note can end up as
        a "Miss":
          - True (default): the patient pressed something. The press
            might have landed within the hit/late/early window (a real
            hit or near-miss), or it might have been further than
            miss_ms away (label='Miss' from classify_offset).
          - False: the note scrolled past its miss window without ANY
            press from the patient. This call comes from rhythm.py's
            window-expiry path; keys_pressed must be empty and
            num_presses must be 0 to stay consistent with how classic
            and adaptive log a real no-press miss.
        """
        self._ensure_metric_state()
        # Snapshot the streak going INTO this trial before _update_streak
        # mutates it. Used by the trial context for motor-learning analysis.
        streak_before = self.hit_streak
        # A note that scrolled past unpressed while a board was away
        # is hardware loss, not a miss: the same rule log_trial applies
        # to every other mode. Voided out of the score, the streak,
        # the tallies and the per-lane charts; the row still logs,
        # as device_drop. Before this, three notes lost to a 2.5 s
        # drop read as three misses and a broken streak.
        voided = (not was_pressed and self._drop_overlaps(
            self.hand_mode, getattr(sched_note, "stim_t_perf", None),
            time.perf_counter()))
        if voided:
            self._block_drop_voided = getattr(
                self, "_block_drop_voided", 0) + 1
        gained = 0 if voided else self._score_for(points, label)
        self.score += gained
        self._last_gained = gained
        # Update streak + maybe spawn an encouragement popup. Rhythm misses
        # come through here too so we can reset the streak in one place.
        if not voided:
            self._update_streak(label != "Miss", "rhythm")
        rs = self._screens.get("rhythm")
        if rs and hasattr(rs, "flash_lane") and not voided:
            # Any press on the note's own finger flashes as a hit,
            # gold for a Perfect, whatever its timing tier: a press
            # scored Miss for landing past miss_ms read as "you missed"
            # to players who had pressed the right finger on what felt
            # like the beat (Basil, 5 October 2026). Only a note nobody
            # pressed shows grey. Label, points and offset are unchanged.
            if was_pressed:
                colour = (self._GOLD if label == "Perfect"
                          else self.theme.lane_hit)
            else:
                colour = self._outcome_colour(label)
            # Same rule as the cadence modes: the label is data, the
            # patient reads the bank's wording. RhythmScreen floats
            # whatever is in self.message above the strike ring, so the
            # popup form goes there and nothing else changes.
            situation = feedback_bank.situation_for(
                label, pressed=was_pressed, incorrect=False,
                rt_ms=offset_ms, mode="rhythm")
            lane = sched_note.note.lane
            popup = self._feedback_popup(situation, lane)
            # Bolder flash for rhythm: 0.6 s so the green / orange / red
            # has time to register against fast falling notes. On the
            # perf_counter clock the screen compares against: `now` is
            # song time, and a flash stamped with it ended before the
            # screen's clock ever reached it, so no outcome flash was
            # ever drawn in this mode.
            now_perf = time.perf_counter()
            if self.feedback_delay_ms > 0:
                rs.set_message("", 0.0)
                rs.flash_lane(lane, colour, 0.6, now_perf)
                self._park_feedback("rhythm", lane, popup, colour, label)
            else:
                rs.flash_lane(lane, colour, 0.6, now_perf, **popup,
                              mark=self._hit_mark(colour))
        # After-press cues, same rule as the cadence modes. A note the
        # patient actually pressed and landed inside the window is a
        # correct press; a note that scrolled past unpressed arrives
        # here as a Miss with was_pressed False and gets nothing.
        #
        # Both branches read streak_before, not self.hit_streak.
        # _update_streak has already run by this point (log_trial calls
        # it after the audio, this path calls it before), so on a miss
        # self.hit_streak is always 0 and the streak-break thunk could
        # never fire in rhythm. The chime had the mirror-image problem:
        # combo came out one higher than the same hit in classic.
        cues = self.cue_settings()
        correct_press = was_pressed and label != "Miss"
        if self.audio:
            try:
                if correct_press and cues.sound_after:
                    self.audio.play_hit(combo=streak_before)
            except Exception:
                pass
        # rhythm.tactile_mode feedback owns the after-press buzz
        # regardless of cue.buzz_after: no buzz announces the beat, so
        # the confirmation IS the tactile channel. Hit tiers only
        # (Perfect, Great, Good): the buzz says "that was on the beat",
        # and an Early or Late press was not.
        tactile_mode = (getattr(self.mode, "tactile_mode", None)
                        if self.mode else None)
        feedback_buzz = (tactile_mode == "feedback" and was_pressed
                         and label in ("Perfect", "Great", "Good"))
        if (correct_press and cues.buzz_after) or feedback_buzz:
            self._fire_after_press_cue([sched_note.note.lane])
        if voided:
            pass
        elif label in ("Miss",):
            self.misses += 1
        else:
            self.hits += 1
        # Per-lane stats for the Results-screen histograms. In rhythm
        # mode `offset_ms` is the signed offset from the beat; we take
        # its absolute value as the "RT" sample since the chart shows
        # press accuracy, not press direction. Misses (note scrolled
        # past without a hit) count against the lane that was meant
        # to be pressed. hasattr guard so __new__-built test engines
        # don't crash here.
        if not hasattr(self, "_per_lane_rts"):
            self._per_lane_rts = {}
        if not hasattr(self, "_per_lane_misses"):
            self._per_lane_misses = {}
        lane = sched_note.note.lane
        # EEG response marker for the note. Any press on the note's
        # lane is a correct-finger response whatever its timing tier
        # (the row's early_late column carries the timing); a note
        # that scrolled past unpressed is a timeout. t_event must be on
        # the perf_counter clock the raw samples share; `now` here is
        # SONG time, so it must never reach _eeg_send. The press path
        # gets the press's own detector timestamp; the expiry and
        # feedback paths get perf_counter at log time (frame
        # granularity, which is fine for bookkeeping codes).
        t_wall = (t_press_perf if t_press_perf is not None
                  else time.perf_counter())
        if was_pressed:
            self._eeg_send(eeg_trigger.response_code("correct", lane),
                           lane=lane, t_event=t_wall)
        else:
            self._eeg_send(eeg_trigger.CODES["resp_timeout"],
                           t_event=time.perf_counter())
        if (getattr(self, "_eeg_feedback_markers", False)
                and self.feedback_delay_ms <= 0):
            self._eeg_send(eeg_trigger.CODES[
                "feedback_positive" if label != "Miss"
                else "feedback_negative"], t_event=time.perf_counter())
        if label != "Miss":
            self._per_lane_rts.setdefault(lane, []).append(abs(float(offset_ms)))
            # Capture press time + nearest beat time for the
            # beat_offset_stats summary at finish_block. press_t_s is
            # reconstructed from the note time + offset (offset is
            # press - note, so press = note + offset/1000).
            if not hasattr(self, "_rhythm_press_times_s"):
                self._rhythm_press_times_s = []
                self._rhythm_beat_times_s = []
                self._rhythm_signed_offsets_ms = []
            note_t = float(sched_note.note.t)
            press_t = note_t + (float(offset_ms) / 1000.0)
            self._rhythm_press_times_s.append(press_t)
            self._rhythm_beat_times_s.append(note_t)
            # Signed offset (negative = before the beat, positive =
            # after). Used by the lag-1 autocorrelation that drives
            # the rhythm-mode tempo entrainment index in the summary.
            self._rhythm_signed_offsets_ms.append(float(offset_ms))
        elif not voided:
            self._per_lane_misses[lane] = (
                self._per_lane_misses.get(lane, 0) + 1)
        # Close this note's force window and, on a miss, bank the
        # all-finger peak sum (same metric as classic / adaptive). The
        # trial-id guard matters here: at fast tempos the NEXT note's
        # stim may already have re-armed the window by the time this
        # note resolves, in which case the window isn't ours - leave it
        # for the newer note and log empty force cells for this row.
        fw_sum: float | None = None
        fw_peaks: dict[int, float] = {}
        if self._force_window_trial_id == sched_note.index:
            fw_sum, fw_peaks = self._close_force_window(label == "Miss")
        if self.trial_logger:
            # Song position is critical for RAS (Rhythmic Auditory
            # Stimulation) analysis - the researcher needs to see WHEN
            # in the music a hit / miss occurred (e.g. did the patient
            # align better during the chorus than the verse?).
            song_time = None
            mode = self.mode
            if mode is not None:
                st = getattr(mode, "song_time", None)
                if st is not None:
                    try:
                        song_time = float(st)
                    except (TypeError, ValueError):
                        song_time = None
            # The note's own time on the track. song_time_s is the
            # clock when this row is written (a press's drain, or the
            # note's expiry), so the analysis rebuilds note and press
            # times from this and the signed offset instead.
            lead = float(getattr(mode, "_pre_song_lead_s", 0.0) or 0.0)
            row = {
                "participant": self.session.participant,
                "age": self.session.age,
                "hand": self.hand_mode,
                "block": self.current_block,
                "trial": sched_note.index + 1,
                "lane": sched_note.note.lane + 1,
                "stimulus": f"note;t={float(sched_note.note.t) - lead:.3f}",
                "time_difference_ms": f"{offset_ms:.1f}",
                "early_late": label,
                "points": points,
                "feedback": label,
                "error_type": ("device_drop" if voided
                               else "" if label != "Miss" else "missed_note"),
                # keys_pressed reflects what the patient ACTUALLY did.
                # On a no-press miss it must stay empty - logging the
                # expected lane would tell a researcher the patient
                # pressed it when they didn't.
                "keys_pressed": (str(sched_note.note.lane + 1)
                                  if was_pressed else ""),
                "correct_keys": str(sched_note.note.lane + 1),
                "num_presses": 1 if was_pressed else 0,
                "had_incorrect_press": "FALSE",
                "first_incorrect_ms": "",
                "first_incorrect_lane": "",
                # Peak force on the lane's sensor during the press.
                # None on a no-press Miss (was_pressed=False).
                "peak_force_n": (
                    f"{self._peak_force_for_lane(lane):.3f}"
                    if was_pressed and
                    self._peak_force_for_lane(lane) is not None
                    else ""
                ),
                # Force-time integral over the press window.
                "impulse_n": (
                    f"{self._impulse_for_lane(lane):.4f}"
                    if was_pressed and
                    self._impulse_for_lane(lane) is not None
                    else ""
                ),
                # Protocol phase, matching the classic / adaptive log
                # path. Rhythm typically isn't in a protocol but the
                # column lives in the same trial CSV either way.
                "phase": getattr(self, "_current_phase", "") or "",
            }
            # Capture-completeness fields, mirroring log_trial. The
            # response window in rhythm is the miss_ms classify
            # boundary (offsets beyond it grade as Miss).
            loud = self._loud_trials_by_id.get(sched_note.index)
            row["loud_trial"] = ("" if loud is None
                                  else ("TRUE" if loud else "FALSE"))
            w = getattr(self.mode, "windows", None) if self.mode else None
            miss_ms = getattr(w, "miss_ms", None) if w is not None else None
            row["timeout_ms"] = (f"{float(miss_ms):.0f}"
                                  if miss_ms is not None else "")
            fw_sum_str, fw_peaks_str = self._format_force_window(
                fw_sum, fw_peaks)
            row["force_window_sum"] = fw_sum_str
            row["force_window_peaks"] = fw_peaks_str
            row["cue_flags"] = self._last_cue_code
            row["cue_target_shown"] = ("TRUE" if self._last_target_shown
                                        else "FALSE")
            sd = getattr(self, "_last_stim_delivered", None)
            row["stim_delivered"] = ("" if sd is None
                                      else ("TRUE" if sd else "FALSE"))
            # Where the buzz sat for THIS note: the tactile mode and
            # the lead in force when the note was cued. The lead
            # adapts within the block, so a per-row record is the only
            # way to recover the real buzz-to-beat offset per note.
            params = (getattr(self.mode, "tactile_params", None)
                      if self.mode else None)
            if callable(params):
                try:
                    row["waveform_params"] = pack_waveform_params(
                        params(sched_note.index))
                except Exception as e:
                    log.warning("rhythm tactile params failed: %s", e)
            row.update(self._trial_context(streak_before,
                                            song_time_s=song_time))
            self.trial_logger.write(row)
        # Per-lane peak-force + impulse series for the rhythm block
        # summary's force aggregates.
        if was_pressed and label != "Miss":
            if not hasattr(self, "_per_lane_peak_force"):
                self._per_lane_peak_force = {}
            if not hasattr(self, "_per_lane_impulse"):
                self._per_lane_impulse = {}
            imp = self._impulse_for_lane(lane)
            if imp is not None:
                self._per_lane_impulse.setdefault(lane, []).append(imp)
            p = self._peak_force_for_lane(lane)
            if p is not None:
                self._per_lane_peak_force.setdefault(lane, []).append(p)
        self._maybe_resave_metadata()

    def log_rhythm_unmatched(self, lane: int, now: float,
                             t_press_perf: float | None = None,
                             wrong_finger: bool = False) -> None:
        # Block-summary counter so the analyst sees wrong-finger
        # activity without scanning raw.csv.
        self._block_rhythm_spurious_presses += 1
        # Per-lane misclick chart counts unmatched presses against
        # the lane the patient pressed. So if they keep pressing
        # the middle finger when there's no note for it, the chart
        # will show a big spike on middle. hasattr guard same as
        # log_trial's, for __new__-built test fixtures.
        if not hasattr(self, "_per_lane_wrong"):
            self._per_lane_wrong = {}
        self._per_lane_wrong[lane] = (
            self._per_lane_wrong.get(lane, 0) + 1)
        if self.raw_logger:
            # raw.csv's t_perf column shares the sample clock, so the
            # event must carry the press's perf timestamp, not song
            # time.
            self.raw_logger.queue_event(
                "rhythm_spurious_press", lane=lane,
                t_perf=(t_press_perf if t_press_perf is not None
                        else time.perf_counter()),
                hand=self.hand_mode)
        # EEG. A press on the wrong finger while another finger's
        # note was due is a commission error and goes out as the
        # wrong-press band (110 + the lane pressed), so rhythm can
        # supply the ERN it is listed for. A press with nothing due
        # at all is idle (131, artifact bookkeeping). The score and
        # the spurious-press counter treat both the same; only the
        # marker tells them apart. `now` is song time and the marker
        # clock is perf_counter, so use the press's own timestamp.
        t_marker = (t_press_perf if t_press_perf is not None
                    else time.perf_counter())
        if wrong_finger:
            self._eeg_send(eeg_trigger.response_code("wrong", lane),
                           lane=lane, t_event=t_marker)
        else:
            self._eeg_send(eeg_trigger.CODES["resp_idle"],
                           t_event=t_marker)
        # Score penalty for the wrong-lane press in rhythm mode. Each
        # unmatched press costs `scoring.wrong_press_penalty` (floored
        # at zero so the score never goes negative).
        self.apply_wrong_press_penalty()
        # A quiet grey flash on the lane that fired, so the player can
        # see which finger it was. No sound and no red.
        rs = self._screens.get("rhythm")
        if rs and hasattr(rs, "flash_lane"):
            try:
                rs.flash_lane(lane, self.theme.muted, 0.5,
                              time.perf_counter())
            except Exception:
                pass

    @staticmethod
    def _parse_pattern(s: str, max_lanes: int) -> list[int]:
        # Accept comma-separated lane numbers 1..max_lanes. In bilateral mode
        # this means 1..8 are all valid; in unilateral only 1..4. Anything
        # out of range is dropped silently.
        out: list[int] = []
        for tok in s.split(","):
            tok = tok.strip()
            if not tok:
                continue
            try:
                n = int(tok)
            except ValueError:
                continue
            if 1 <= n <= max_lanes:
                out.append(n - 1)
        return out or list(range(max_lanes))
