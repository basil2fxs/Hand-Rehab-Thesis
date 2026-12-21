"""Every game on two boards, end to end, through real serial ports.

Two hand boards are emulated on pseudo-terminals (macOS and Linux), each
sending the firmware's own "FSR: a,b,c,d" lines at 200 Hz. The app finds
them the way it finds real boards (port discovery, first board right,
second left), opens them with pyserial and merges them in the two-board
reader, so everything from the serial bytes onward is the shipping code.
The simulated player from scripts/measure_battery.py plays each block,
pressing on the board of the hand the game asks for.

A protocol plays every mode on both hands, then on the left hand alone,
then on the right hand alone. For each block the check reads back what
was saved: the hand in metadata.json, trial rows, presses on the right
board's columns and the left board's columns of raw.csv, and which
board the vibration commands went to.

    cd analysis
    python3 two_board_check.py [--json out.json] [--keep]
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import shutil
import sys
import tempfile
import threading
import time as _time
from pathlib import Path

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "scripts"))
import measure_battery as mb  # noqa: E402

MODES = ("reaction", "srt", "adaptive", "pattern", "chords", "rhythm",
         "syllables", "mirror", "force_pilot", "buzz_hunt", "echo")


class EmulatedBoard:
    """One hand board on a pseudo-terminal: the app opens `path`, this
    side writes FSR lines and keeps every command the app sends."""

    def __init__(self) -> None:
        import tty
        self.master, self.slave = os.openpty()
        tty.setraw(self.slave)
        self.path = os.ttyname(self.slave)
        self.received = bytearray()
        self._stop = threading.Event()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        import select
        while not self._stop.is_set():
            r, _, _ = select.select([self.master], [], [], 0.05)
            if r:
                try:
                    self.received += os.read(self.master, 4096)
                except OSError:
                    return

    def send(self, values) -> None:
        line = "FSR: " + ",".join(str(int(v)) for v in values) + "\n"
        os.write(self.master, line.encode("ascii"))

    def commands(self) -> list[str]:
        return [c.strip() for c in self.received.decode(
            "ascii", "replace").splitlines() if c.strip()]

    def close(self) -> None:
        self._stop.set()
        self._reader.join(timeout=1.0)
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass


class SerialRig:
    """The engine's source: the app's own two-board reader on the
    emulated boards. push() is what the simulated hand does at each
    sample; it is written to the boards and read back through pyserial
    before the clock moves on, so every sample carries the stepped
    clock's time exactly as the in-memory rig's would."""

    def __init__(self, boards: list[EmulatedBoard], cfg) -> None:
        from finger_rehab.hardware import serial_source
        from finger_rehab.hardware.discovery import build_source_from_config
        self.boards = boards
        fake = [serial_source.PortInfo(device=b.path,
                                       description="Arduino Uno",
                                       vid=0x2341, pid=0x0043,
                                       serial_number=f"SIM{k}")
                for k, b in enumerate(boards)]
        serial_source.list_available_ports = lambda: list(fake)
        self.src = build_source_from_config(cfg)
        if self.src is None:
            raise SystemExit("the app did not open the emulated boards")
        self.board_for = {h.hand: boards[[b.path for b in boards]
                                         .index(h.port)]
                          for h in self.src.hands}
        self.src.start()
        self._buf: list = []
        self.lost = 0
        deadline = _time.monotonic() + 10.0
        while (not all(getattr(h.source, "_ser", True)
                       for h in self.src.hands)
               and _time.monotonic() < deadline):
            _time.sleep(0.05)

    def __getattr__(self, name):
        return getattr(self.src, name)

    def start(self) -> None:
        pass

    def stop(self) -> None:
        self.src.stop()

    def push(self, t_perf: float, values, hand_mode: str) -> None:
        rest = (int(mb.RESTING),) * 4
        if hand_mode == "both":
            right, left = values[0:4], values[4:8]
        elif hand_mode == "left":
            right, left = rest, values[0:4]
        else:
            right, left = values[0:4], rest
        self.board_for["right"].send(right)
        self.board_for["left"].send(left)
        want = 2
        got = 0
        deadline = _time.monotonic() + 0.25
        while got < want and _time.monotonic() < deadline:
            s = self.src.get_sample(timeout=0.05)
            if s is not None:
                self._buf.append(s)
                got += 1
        self.lost += want - got

    def get_sample(self, timeout: float = 0.0):
        if self._buf:
            return self._buf.pop(0)
        return None


HANDS = ("both", "left", "right")


def protocol(modes=MODES, overrides=None, hands=HANDS) -> dict:
    steps = []
    for hand in hands:
        for mode in modes:
            if mode == "mirror" and hand != "both":
                continue
            step = {"mode": mode, "hand": hand, "phase": f"check_{hand}"}
            if mode == "rhythm":
                step.update(track="Easy_Lemon.mp3", difficulty="medium")
            steps.append(step)
    return {"id": "two_board_check", "family": "full",
            "budget_min": 600, "hard_stop_min": 0,
            "orders": {"A": steps}, "overrides": dict(overrides or {}),
            "cells": {0: {"order": "A"}, 1: {"order": "A"},
                      2: {"order": "A"}, 3: {"order": "A"}}}


def read_block(folder: Path) -> dict:
    meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
    pressed = {"right": 0, "left": 0}
    trials = 0
    for name in ("trials.csv",):
        f = folder / name
        if f.exists():
            with f.open(encoding="utf-8") as fh:
                trials = sum(1 for _ in csv.DictReader(fh))
    with (folder / "raw.csv").open(encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if r.get("event") or not r.get("sample_idx"):
                continue
            try:
                vals = [float(r.get(f"fsr{k}") or 0) for k in range(1, 9)]
            except ValueError:
                continue
            if max(vals[0:4]) > mb.RESTING + 40:
                pressed["right"] += 1
            if max(vals[4:8]) > mb.RESTING + 40:
                pressed["left"] += 1
    return {"saved_hand": meta.get("hand_mode") or meta.get("hand"),
            "trials_rows": trials, "pressed_samples": pressed}


def run(modes=MODES, overrides=None, keep: bool = False,
        json_path: Path | None = None, hands=HANDS):
    """Play the protocol on two emulated boards. Returns (blocks,
    failures, samples lost): one dict per block, and (mode, hand,
    problems) for each block that did not check out."""
    boards = [EmulatedBoard(), EmulatedBoard()]
    tmp = Path(tempfile.mkdtemp(prefix="two_board_check_"))
    real_perf = _time.perf_counter
    clock = mb.SimClock(real_perf())
    _time.perf_counter = lambda: clock.t
    rows, failures = [], []
    used: set = set()
    rig = None
    try:
        from finger_rehab.config import Config
        cfg = Config.load()
        cfg.data.setdefault("serial", {})["watch_ports"] = False
        rig = SerialRig(boards, cfg)
        print(f"boards: right {rig.board_for['right'].path}, "
              f"left {rig.board_for['left'].path}; "
              f"hand modes {sorted(rig.hand_modes_available)}", flush=True)
        eng = mb.build_engine("P01", "right", tmp / "sessions", rig)
        eng.cfg.data.setdefault("protocol", {}).setdefault(
            "presets", {})["two_board_check"] = protocol(modes, overrides, hands)
        hand = mb.HandModel(rng=random.Random(5))
        who = mb.Participant(hand, random.Random(6))
        ok, reason = eng.battery_available("two_board_check")
        if not ok or not eng.start_battery("two_board_check"):
            raise SystemExit(f"protocol did not start: {reason}")
        mb.confirm_srt_setup(eng, clock)
        while eng.block_is_running():
            mode, hand_mode = str(eng.current_block), str(eng.hand_mode)
            cmds0 = {h: len(rig.board_for[h].commands())
                     for h in ("right", "left")}
            # Buzz Hunt on both hands runs about 15 minutes, twice the
            # localisation trials and a distractor stage, so the cap is 30.
            secs = mb.run_block(eng, rig, hand, who, clock, 120.0, 1800.0)
            _time.sleep(0.1)
            summary = eng.session.block_summary or {}
            cmds = {h: len(rig.board_for[h].commands()) - cmds0[h]
                    for h in ("right", "left")}
            new = sorted(set((tmp / "sessions").rglob("raw.csv")) - used)
            used.update(new)
            saved = read_block(new[-1].parent) if new else {}
            row = {"mode": mode, "hand": hand_mode,
                   "status": summary.get("status"),
                   "trials": summary.get("trials"),
                   "minutes": round(secs / 60.0, 2),
                   "commands_to": cmds, **saved}
            rows.append(row)
            want = {"both": ("right", "left"), "left": ("left",),
                    "right": ("right",)}[hand_mode]
            other = [h for h in ("right", "left") if h not in want]
            problems = []
            if saved.get("saved_hand") != hand_mode:
                problems.append(f"saved as {saved.get('saved_hand')}")
            if row["status"] not in ("complete", "completed", "ok"):
                problems.append(f"status {row['status']}")
            if not row["trials"]:
                problems.append("no trials")
            for h in want:
                if not saved.get("pressed_samples", {}).get(h):
                    problems.append(f"no presses saved on the {h} board")
            for h in other:
                if (saved.get("pressed_samples", {}).get(h) or 0) > 10:
                    problems.append(f"presses saved on the idle {h} board")
            if problems:
                failures.append((mode, hand_mode, problems))
            print(f"  {mode:12s} {hand_mode:5s} {row['status']!s:9s} "
                  f"trials={row['trials']!s:4s} saved={saved.get('saved_hand')} "
                  f"pressed={saved.get('pressed_samples')} "
                  f"buzz={cmds} {'OK' if not problems else problems}",
                  flush=True)
            nxt = eng.pending_protocol_step()
            if nxt is None:
                break
            clock.t += mb.TRANSITION_S
            eng.continue_protocol()
            mb.confirm_srt_setup(eng, clock)
        eng.end_session()
        print(f"samples lost between the boards and the app: {rig.lost}")
    finally:
        _time.perf_counter = real_perf
        if rig is not None:
            try:
                rig.stop()
            except Exception:
                pass
        for b in boards:
            b.close()
        if json_path:
            json_path.write_text(json.dumps(
                {"blocks": rows, "failures": failures}, indent=1,
                default=str), encoding="utf-8")
        if keep:
            print(f"sessions kept at {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    return rows, failures, (rig.lost if rig is not None else None)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", type=Path)
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--modes", nargs="*", default=None)
    ap.add_argument("--hands", nargs="*", default=None,
                    choices=list(HANDS))
    args = ap.parse_args(argv)
    if os.name != "posix":
        print("needs pseudo-terminals (macOS or Linux)")
        return 2
    rows, failures, _lost = run(tuple(args.modes) if args.modes else MODES,
                                keep=args.keep, json_path=args.json,
                                hands=tuple(args.hands) if args.hands
                                else HANDS)
    print(f"{len(rows)} blocks, {len(failures)} with problems")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
