"""The ZOIA's first card session: the probe batch that turns the unverified rows of
zoia_modules into measured ones (the plan is notes/zoia-first-card-session-plan.md).

Five parts, none of which talks to the pedal or to REAPER:

- the probe table: per probe its description (compiled by zoia_design), the MIDI it is
  sent (program changes, CCs, notes, with times), and what is measured in which window
  on which jack, with the number the catalogue predicts and its tolerance;
- the card trips: backup() (the user's export copied, hashed, read back, every file
  through parse and build), saved_words() (what each MIDI CC In module saved) and
  compare_export() (the re-export after the session: the user's slots unchanged, and
  what the firmware rewrote in the probes);
- build_bank(): the three card folders (the full bank, the clear test, the restore
  copy), written through zoia_design.write_bank, checked by hash, with a manifest;
- timeline() and score(): the manifest's events as one MIDI item's worth of program
  changes, CCs, notes and a region per probe (and the short smoke pass);
- analyze(): the printed recording and the manifest in, a table of predicted against
  measured out, and proposals(): what that table says about the catalogue.

Every probe makes its own sound and the two output jacks are two measuring channels
(L = the pedal's left jack, the recording's first channel). Predictions are computed
from zoia_modules' curves, so they follow the catalogue as it is corrected.
"""

from __future__ import annotations

import hashlib
import math
import os
import shutil
import struct
import tempfile
from pathlib import Path
from typing import Any, Callable

import numpy as np
from scipy import signal

from . import analysis, sound_design, zoia
from . import zoia_design as zd
from . import zoia_modules as zm
from . import zoia_voice as zv

NOTE = 60                  # every probe note is middle C
VELOCITY = 100
BURST_S = 0.03             # a "burst": a 30 ms note opening a VCA on white noise
CC_GAP_S = 0.2             # after a CC, before anything is measured
SETTLE_S = 1.0             # after a Program Change, unless the smoke pass measured longer
SMOKE_SLOT_S = 1.5
SMOKE_NOTE_AT_S, SMOKE_NOTE_S = 1.0, 0.2
LEAD_S = 0.03              # a note's window opens this early: a print shifted a little too far still holds the onset
VOICE_SOUND = "acid bass"
SILENT_DBFS = -60.0
STOP_SHARE = 0.25          # more than this share of probes disagreeing: stop and read the files
GLIDE_MS = 500.0           # P22's Slew Limiter time
FM_RATIO = 2 ** 0.5        # P23: the modulator a tritone over the carrier, so no sideband lands on another
FM_DBS = (-6.0, 0.0, 6.0, 12.0)           # P23's connection strengths into fm_in: zoia_fm builds at 0 to +12 dB
FM_OPEN = 126              # P23 opens one path at a time to this CC value (127 waits for P03)
PEDAL_FS = 48000.0         # the ZOIA's own sample rate: its noise is white up to half of it
HIGH_Q_HZ = 1000.0         # P24's centre
HIGH_Q_BASE = 2 / 3        # P24's resonance knob with no CC: Q 100; CC 20 adds up to a third (Q 1000 at 127)
# P24's noise into the filter: its peak (full scale on the twin) times the most a resonance
# at Q 1000 can gain on any input (4/pi Q, a square wave at the centre) stays under full
# scale, so the filter cannot pass it whatever its band-pass gain (the plan's section 4).
HIGH_Q_IN_DB = -64.0
BACKUP_HASHES = "creaper-sha256.txt"      # the hash list backup() writes beside each copy's files

T_PITCH = {"cents": 5}
T_TIME = {"pct": 10, "abs": 2}          # ms
T_RT60 = {"pct": 15}
T_DB = {"db": 1}
T_HZ = {"pct": 10}
T_Q = {"pct": 20}
T_SAME = {"same": True}

KITCHENS = {
    "K1": ("noise", "ghostverb", "od_distortion", "chorus", "reverb_lite", "env_follower", "compressor", "diffuser",
           "sv_filter", "multi_filter", "aliaser", "bit_crusher", "buffer_delay", "midi_cc_in", "cv_filter", "trigger",
           "audio_output"),
    "K2": ("noise", "hall_reverb", "plate_reverb", "delay_w_mod", "cabinet_sim", "ring_modulator", "tone_control",
           "cv_delay", "audio_panner", "audio_balance", "audio_input", "vca", "multiplier", "audio_multiply",
           "midi_pitch_bend_in", "sample_and_hold", "adsr", "cv_invert", "audio_output"),
    "K3": ("noise", "room_reverb", "pitch_shifter", "fuzz", "oscillator", "vibrato", "delay_line", "stereo_spread",
           "quantizer", "bit_modulator", "lfo", "slew_limiter", "value", "midi_notes_in", "midi_clock_in", "random",
           "comparator", "audio_output"),
}

PROBE_KEYS = tuple(f"P{i:02d}" for i in range(25)) + tuple(KITCHENS)      # the pass order


class ProbeError(ValueError):
    """The probe batch can't be built, written or read: the message says what to change."""


# ----------------------------------------------------------------------- the probe table

def _hz(knob: float) -> float:
    return zm.CURVES["freq"].from_knob(knob)


def _curve(name: str, knob: float) -> float:
    return zm.CURVES[name].from_knob(knob)


def _option_name(module: str, option: str, byte: int) -> str | None:
    """What the catalogue says this option byte is."""
    for o in zm.module_type(module).options:
        if o.name == option:
            return o.values[byte] if byte < len(o.values) else None
    return None


class _Run:
    """One probe's MIDI and measurements on a running clock (seconds from its Program
    Change, which is the first event)."""

    def __init__(self, settle: float):
        self.events: list[dict] = [{"t": 0.0, "kind": "program"}]
        self.measures: list[dict] = []
        self.t = settle

    def wait(self, seconds: float) -> None:
        self.t += seconds

    def program(self, probe: str | None = None, settle: float = SETTLE_S) -> None:
        """A Program Change to another probe's slot (None: back to this one's)."""
        self.events.append({"t": round(self.t, 4), "kind": "program", **({"probe": probe} if probe else {})})
        self.t += settle

    def cc(self, cc: int, value: int) -> None:
        self.events.append({"t": round(self.t, 4), "kind": "cc", "cc": cc, "value": value})
        self.t += CC_GAP_S

    def note(self, length: float, then: float = 0.0, pitch: int | None = None) -> tuple[float, float]:
        """A note now (middle C unless pitch, a MIDI note number, says otherwise); the clock
        moves past it and the wait after. Returns its (start, end)."""
        at = self.t
        self.events.append({"t": round(at, 4), "kind": "note", "length": length, **({"pitch": pitch} if pitch is not None else {})})
        self.t += length + then
        return at, at + length

    def hold(self, seconds: float) -> tuple[float, float]:
        at = self.t
        self.t += seconds
        return at, self.t

    def measure(self, fact: str, kind: str, ch: str, window: tuple[float, float], predicted: Any = None,
                tol: dict | None = None, unit: str = "", fixes: str = "", **more: Any) -> None:
        self.measures.append({"fact": fact, "kind": kind, "ch": ch, "t0": round(window[0], 4), "t1": round(window[1], 4),
                              "predicted": (round(predicted, 4) if isinstance(predicted, float) else predicted),
                              "tol": tol, "unit": unit, "fixes": fixes, **more})


def _osc(mid: str, byte: int, pitch: str) -> dict:
    return {"id": mid, "type": "oscillator", "options": {"waveform": byte}, "params": {"frequency": pitch}}


def _burst_modules(channel: int) -> tuple[list[dict], list[list]]:
    """MIDI note gate -> VCA on white noise: the click every time probe uses."""
    return ([{"id": "keys", "type": "midi_notes_in", "options": {"midi_channel": str(channel)}},
             {"id": "noise", "type": "noise"}, {"id": "gate", "type": "vca"}],
            [["keys.gate_0", "gate.level"], ["noise.out", "gate.in"]])


def _kitchen_spec(key: str) -> dict:
    """One of every listed module type at default options: noise into the first audio
    input of each that has one, each first audio output to the left jack at -36 dB."""
    modules, connections = [], []
    for i, kind in enumerate(KITCHENS[key]):
        mid = {"noise": "noise", "audio_output": "out"}.get(kind, f"m{i}")
        modules.append({"id": mid, "type": kind})
        if kind in ("noise", "audio_output"):
            continue
        mt = zm.module_type(kind)
        blocks = mt.blocks(zm.option_bytes(mt, {}))
        ins = [b for b in blocks if b.kind == "audio_in"]
        outs = [b for b in blocks if b.kind == "audio_out"]
        if ins:
            connections.append(["noise.out", f"{mid}.{ins[0].name}", "-20 dB"])
        if outs:
            connections.append([f"{mid}.{outs[0].name}", "out.in_l", "-36 dB"])
    return {"name": f"{key} Kitchen", "modules": modules, "connections": connections}


def probe_table(channel: int = 1, settle: float = SETTLE_S) -> list[dict]:
    """The 28 probes in pass order: key, name, description, edits after compiling, events,
    measures and length. Times are seconds from the probe's own Program Change."""
    out: list[dict] = []
    a3, e4, a4 = _hz(zd.pitch_knob(57)), _hz(zd.pitch_knob(64)), _hz(zd.pitch_knob(69))
    output = {"id": "out", "type": "audio_output"}

    def add(key: str, spec: dict, run: _Run, drone: bool, edits: list[dict] | None = None) -> None:
        spec = {**spec, "midi_channel": channel}
        out.append({"key": key, "name": spec["name"], "spec": spec, "edits": edits or [], "drone": drone,
                    "events": run.events, "measures": run.measures, "length_s": round(run.t, 4)})

    # ---- plumbing
    r = _Run(settle)
    w = r.hold(2.0)
    r.measure("level", "level", "L", w, unit="dBFS", fixes="what a full-scale oscillator reads at this interface gain")
    r.measure("left minus right", "balance", "LR", w, 0.0, T_DB, "dB", "input 1's plug contact (the same signal on both jacks)")
    r.measure("pitch", "pitch", "L", w, a3, T_PITCH, "Hz", "oscillator frequency: knob 0.3 = A3 (curve freq)", lo=100, hi=1000)
    add("P00", {"name": "P00 Level", "modules": [_osc("osc", 0, "A3"), output],
                "connections": [["osc.out", "out.in_l"], ["osc.out", "out.in_r"]]}, r, True)

    for key, name, bytes_, pitch, hz in (("P01", "P01 Wave 0-1", (0, 1), "A3", a3), ("P02", "P02 Wave 2-3", (2, 3), "E4", e4)):
        r = _Run(settle)
        if key == "P01":
            r.measure("switch gap after P00", "switch", "L", (0.0, settle), unit="s",
                      fixes="Program Change switch time, and whether audio mutes between patches")
        w = r.hold(2.0)
        for ch, byte in zip("LR", bytes_):
            r.measure(f"waveform byte {byte}", "wave", ch, w, _option_name("oscillator", "waveform", byte), T_SAME,
                      fixes=f"oscillator.waveform byte {byte}", option=["oscillator", "waveform", byte], f0=hz)
            r.measure(f"pitch byte {byte}", "pitch", ch, w, hz, T_PITCH, "Hz", "oscillator frequency (curve freq)",
                      lo=hz / 1.5, hi=hz * 1.5)
        add(key, {"name": name, "modules": [_osc("wa", bytes_[0], pitch), _osc("wb", bytes_[1], pitch), output],
                  "connections": [["wa.out", "out.in_l", "-12 dB"], ["wb.out", "out.in_r", "-12 dB"]]}, r, True)

    up = lambda v: _hz(zd.pitch_knob(57) + 0.1 * v / 127)          # noqa: E731
    down = lambda v: _hz(zd.pitch_knob(69) - 0.1 * v / 127)        # noqa: E731
    band = {"lo": 150, "hi": 1000}
    r = _Run(settle)
    r.measure("start value, no CC sent", "pitch", "L", r.hold(1.0), a3, T_PITCH, "Hz",
              "a MIDI CC In module starts at 0 until a CC arrives", **band)
    for v in (0, 32, 64, 96, 126, 127):
        r.cc(20, v)
        r.measure(f"CC 20 = {v}", "pitch", "L", r.hold(0.5), up(v), T_PITCH, "Hz",
                  "CC value to CV is v/127; a CV adds to the knob; a macro's strength" + ("; CC 127" if v == 127 else ""), **band)
    for v in (0, 64, 127):
        r.cc(21, v)
        r.measure(f"CC 21 = {v}", "pitch", "R", r.hold(0.5), down(v), T_PITCH, "Hz", "CV Invert negates (downward macros)",
                  reads=[[down(v), "CV Invert negates: downward macros are right"],
                         [down(v) * 2, "CV Invert gives 1 - x: compile_patch's downward macros sit an octave-range too high"]],
                  **band)
    r.cc(20, 64)
    r.wait(0.5)
    r.program("P00", settle + 0.5)
    r.program(None, settle)
    states = [[a3, "CC state is reset when a patch loads"], [up(64), "CC state is kept across Program Change"],
              [up(96), "a CC heard while another patch was loaded is applied"]]
    r.measure("after leaving and coming back", "pitch", "L", r.hold(1.0), None, T_PITCH, "Hz",
              "CC state across Program Change", reads=states, **band)
    r.program("P00", settle)
    r.cc(20, 96)
    r.wait(0.3)
    r.program(None, settle)
    r.measure("after a CC sent while away", "pitch", "L", r.hold(1.0), None, T_PITCH, "Hz",
              "whether a CC heard while another patch was loaded is applied", reads=states, **band)
    add("P03", {"name": "P03 CC", "modules": [_osc("up", 0, "A3"), _osc("down", 0, "A4"), output],
                "connections": [["up.out", "out.in_l", "-12 dB"], ["down.out", "out.in_r", "-12 dB"]],
                "macros": [{"name": "Up", "cc": 20, "to": [{"target": "up.frequency", "from": "A3", "to": "A4"}]},
                           {"name": "Down", "cc": 21, "to": [{"target": "down.frequency", "from": "A4", "to": "A3"}]}]}, r, True)

    r = _Run(settle)
    w = r.hold(2.0)
    saved = "whether midi_cc_in's saved bytes hold a start value"
    r.measure("saved word 32", "pitch", "L", w, None, T_PITCH, "Hz", saved, **band, reads=[
        [up(32), "the saved word is a 0-127 value and sets the start"], [a3, "the saved word does not set the start (as 0-127)"]])
    r.measure("saved word 32768", "pitch", "R", w, None, T_PITCH, "Hz", saved, **band, reads=[
        [_hz(zd.pitch_knob(57) + 0.1 * 32768 / 65535), "the saved word is 16-bit and sets the start"],
        [a3, "the saved word does not set the start (as 16-bit)"]])
    add("P04", {"name": "P04 CC saved", "modules": [_osc("a", 0, "A3"), _osc("b", 0, "A3"), output],
                "connections": [["a.out", "out.in_l", "-12 dB"], ["b.out", "out.in_r", "-12 dB"]],
                "macros": [{"name": "Saved A", "cc": 22, "to": [{"target": "a.frequency", "from": "A3", "to": "A4"}]},
                           {"name": "Saved B", "cc": 23, "to": [{"target": "b.frequency", "from": "A3", "to": "A4"}]}]},
        r, True, edits=[{"module_name": "Saved A", "saved_word": 32}, {"module_name": "Saved B", "saved_word": 32768}])

    # ---- latency and headroom
    for key, name, reverse in (("P05", "P05 Chain fwd", False), ("P06", "P06 Chain rev", True)):
        mods, conns = _burst_modules(channel)
        mods += [{"id": f"v{i}", "type": "vca", "params": {"level": "0 dB"}} for i in (1, 2, 3, 4)] + [output]
        conns += [["gate.out", "out.in_l", "-12 dB"], ["gate.out", "v1.in"], ["v1.out", "v2.in"], ["v2.out", "v3.in"],
                  ["v3.out", "v4.in"], ["v4.out", "out.in_r", "-12 dB"]]
        r = _Run(settle)
        start = r.t
        notes = [r.note(BURST_S, 0.4 - BURST_S)[0] for _ in range(6)]
        w = (start - LEAD_S, r.t)
        r.measure("right behind left, four modules", "lag", "LR", w, None, None, "samples",
                  "latency per module" + (" with modules in the file from sink to source" if reverse else ""), per=4,
                  reads=[[0.0, "no latency per module in this file order"], [256.0, "64 samples (1.33 ms) per module"]],
                  read_tol=4)
        r.measure("note to sound", "onsets", "L", w, None, None, "ms", "MIDI-note-to-sound latency and its jitter",
                  notes=[round(n - w[0], 4) for n in notes])
        add(key, {"name": name, "modules": mods[::-1] if reverse else mods, "connections": conns}, r, False)

    r = _Run(settle)
    w = r.hold(2.0)
    for ch, what in (("L", "+12 dB then -24 dB"), ("R", "+12, +12 then -36 dB")):
        r.measure(f"level through {what}", "level", ch, w, None, T_DB, "dBFS", "headroom inside the grid: no clipping at "
                  + ("+12 dB" if ch == "L" else "+24 dB"), same_as="P01/pitch byte 0", same_field="rms_db")
        r.measure(f"waveform through {what}", "wave", ch, w, None, T_SAME, fixes="headroom inside the grid (a clipped "
                  "wave is squarer)", same_as="P01/waveform byte 0", f0=a3)
    vca = lambda mid: {"id": mid, "type": "vca", "params": {"level": "0 dB"}}      # noqa: E731
    add("P07", {"name": "P07 Headroom", "modules": [_osc("osc", 0, "A3"), vca("a"), vca("b"), vca("c"), output],
                "connections": [["osc.out", "a.in", "12 dB"], ["a.out", "out.in_l", "-24 dB"], ["osc.out", "b.in", "12 dB"],
                                ["b.out", "c.in", "12 dB"], ["c.out", "out.in_r", "-36 dB"]]}, r, True)

    # ---- envelopes and LFO
    keys = {"id": "keys", "type": "midi_notes_in", "options": {"midi_channel": str(channel)}}
    tone = _osc("osc", 0, "1 kHz")
    r = _Run(settle)
    meaning = "the TIME60 curve, and what an ADSR time means (full length, time to -20 dB, or a time constant)"
    for v, held in ((8, 0.3), (24, 0.3), (40, 0.5), (64, 1.2), (79, 2.5), (95, 6.0)):
        r.cc(20, v)
        knob = 0.1 + 0.8 * v / 127
        n = r.note(held, 0.3)
        r.measure(f"decay, CC 20 = {v}", "decay", "L", (n[0] - LEAD_S, n[1]), _curve("time60", knob), T_TIME, "ms", meaning,
                  curve="time60", knob=round(knob, 4))
    r.cc(20, 64)
    for v, held in ((40, 0.5), (64, 0.6), (79, 1.0), (95, 1.8), (111, 4.0)):
        r.cc(21, v)
        knob = 0.8 * v / 127
        n = r.note(held, 0.5)
        r.measure(f"attack, CC 21 = {v}", "attack", "L", (n[0] - LEAD_S, n[1] + 0.4), _curve("time60", knob), T_TIME, "ms",
                  meaning, curve="time60", knob=round(knob, 4))
    add("P08", {"name": "P08 ADSR curve", "modules": [
        keys, tone, {"id": "env", "type": "adsr", "params": {"attack": {"knob": 0}, "decay": {"knob": 0.1}, "sustain": 0,
                                                              "release": {"knob": 0}}}, {"id": "vca", "type": "vca"}, output],
        "connections": [["keys.gate_0", "env.gate"], ["env.cv_out", "vca.level"], ["osc.out", "vca.in"],
                        ["vca.out", "out.in_l", "-12 dB"], ["vca.out", "out.in_r", "-12 dB"]],
        "macros": [{"name": "Decay", "cc": 20, "to": [{"target": "env.decay", "from": {"knob": 0.1}, "to": {"knob": 0.9}}]},
                   {"name": "Attack", "cc": 21, "to": [{"target": "env.attack", "from": {"knob": 0.0}, "to": {"knob": 0.8}}]}]},
        r, False)

    r = _Run(settle)
    for rep in (1, 2):
        n = r.note(2.0, 2.0)
        for ch, byte in zip("LR", (0, 1)):
            tag = f"time_scale byte {byte}, take {rep}"
            r.measure(f"attack, {tag}", "attack", ch, (n[0] - LEAD_S, n[0] + 0.7), 100.0, T_TIME, "ms", "what an attack time means")
            r.measure(f"decay to sustain, {tag}", "decay_to_sustain", ch, (n[0] - LEAD_S, n[1]), 500.0, T_TIME, "ms",
                      "decay 'to sustain' against 'to -20 dB' with a real sustain level")
            r.measure(f"sustain, {tag}", "sustain", ch, (n[0] - LEAD_S, n[1]), 20 * math.log10(0.25), T_DB, "dB",
                      "sustain's scale (0.25 is -12 dB if it is linear amplitude)")
            r.measure(f"release, {tag}", "decay", ch, (n[1] - LEAD_S, n[1] + 2.0), 500.0, T_TIME, "ms", "what a release time means")
            r.measure(f"release shape, {tag}", "decay_shape", ch, (n[1] - LEAD_S, n[1] + 2.0),
                      _option_name("adsr", "time_scale", byte), T_SAME, fixes=f"adsr.time_scale byte {byte}",
                      option=["adsr", "time_scale", byte])
    env = lambda mid, byte: {"id": mid, "type": "adsr", "options": {"time_scale": byte},      # noqa: E731
                             "params": {"attack": "100 ms", "decay": "500 ms", "sustain": 0.25, "release": "500 ms"}}
    add("P09", {"name": "P09 ADSR shape", "modules": [keys, tone, env("envA", 0), env("envB", 1), {"id": "vcaA", "type": "vca"},
                                                     {"id": "vcaB", "type": "vca"}, output],
                "connections": [["keys.gate_0", "envA.gate"], ["keys.gate_0", "envB.gate"], ["envA.cv_out", "vcaA.level"],
                                ["envB.cv_out", "vcaB.level"], ["osc.out", "vcaA.in"], ["osc.out", "vcaB.in"],
                                ["vcaA.out", "out.in_l", "-12 dB"], ["vcaB.out", "out.in_r", "-12 dB"]]}, r, False)

    r = _Run(settle)
    for v, held in ((25, 8.0), (32, 4.0), (48, 3.0), (64, 2.0), (79, 2.0), (95, 2.0), (111, 2.0), (126, 2.0)):
        r.cc(20, v)
        r.measure(f"rate, CC 20 = {v}", "rate", "L", r.hold(held), _curve("rate40", v / 127), T_HZ, "Hz",
                  "the RATE40 curve (LFO, Chorus, Vibrato and Delay w/Mod rates share it)", curve="rate40", knob=round(v / 127, 4))
    add("P10", {"name": "P10 LFO rate", "modules": [
        tone, {"id": "lfo", "type": "lfo", "options": {"waveform": "square", "output": "0..1"}, "params": {"frequency": {"knob": 0}}},
        {"id": "vca", "type": "vca"}, output],
        "connections": [["lfo.cv_out", "vca.level"], ["osc.out", "vca.in"], ["vca.out", "out.in_l", "-12 dB"],
                        ["vca.out", "out.in_r", "-12 dB"]],
        "macros": [{"name": "Rate", "cc": 20, "to": [{"target": "lfo.frequency", "from": {"knob": 0.0}, "to": {"knob": 1.0}}]}]},
        r, True)

    # ---- filters
    noise = {"id": "noise", "type": "noise"}
    r = _Run(settle)
    for v in (0, 42, 85, 126):
        r.cc(20, v)
        knob = 0.3 + 0.6 * v / 127
        w = r.hold(3.0)            # three seconds of noise: the low corners need the averaging
        hz = _hz(knob)
        r.measure(f"lowpass corner, CC 20 = {v}", "corner", "L", w, hz, T_HZ, "Hz", "FREQ on a filter; SV Filter block 3 is lowpass",
                  side="lowpass", curve="freq", knob=round(knob, 4))
        r.measure(f"lowpass slope, CC 20 = {v}", "slope", "L", w, None, None, "dB/oct", "SV Filter slope", side="lowpass",
                  reads=[[6.0, "6 dB per octave"], [12.0, "12 dB per octave"]], read_tol=2.5)
        if hz < 5000:      # above that the highpass has no passband left to measure against
            r.measure(f"highpass corner, CC 20 = {v}", "corner", "R", w, hz, T_HZ, "Hz", "SV Filter block 4 is highpass",
                      side="highpass", curve="freq", knob=round(knob, 4))
        r.measure(f"left shape, CC 20 = {v}", "shape", "L", w, "lowpass", T_SAME, fixes="SV Filter block 3 is lowpass")
        r.measure(f"right shape, CC 20 = {v}", "shape", "R", w, "highpass", T_SAME, fixes="SV Filter block 4 is highpass")
    add("P11", {"name": "P11 SVF corner", "modules": [
        noise, {"id": "svf", "type": "sv_filter", "options": {"highpass_output": "on"},
                "params": {"frequency": {"knob": 0.3}, "resonance": {"knob": 0}}}, output],
        "connections": [["noise.out", "svf.in", "-20 dB"], ["svf.lowpass", "out.in_l"], ["svf.highpass", "out.in_r"]],
        "macros": [{"name": "Cutoff", "cc": 20, "to": [{"target": "svf.frequency", "from": {"knob": 0.3}, "to": {"knob": 0.9}}]}]},
        r, True)

    r = _Run(settle)
    for v in (0, 42, 85, 126):
        r.cc(20, v)
        knob = 0.5 * v / 127
        q = _curve("q1000", knob)
        w = r.hold(2.0)
        r.measure(f"bandpass Q, CC 20 = {v}", "q", "L", w, q, T_Q, "Q", "resonance to Q (Q = 1000^knob); the bandpass block",
                  curve="q1000", knob=round(knob, 4))
        height = 20 * math.log10(q / math.sqrt(1 - 1 / (4 * q * q))) if q > 0.71 else 0.0
        r.measure(f"lowpass peak, CC 20 = {v}", "peak_db", "R", w, height, {"db": 3}, "dB", "resonance to Q, as the peak's height")
    add("P12", {"name": "P12 SVF Q", "modules": [
        noise, {"id": "svf", "type": "sv_filter", "options": {"bandpass_output": "on"},
                "params": {"frequency": "1 kHz", "resonance": {"knob": 0}}}, output],
        "connections": [["noise.out", "svf.in", "-30 dB"], ["svf.bandpass", "out.in_l"], ["svf.lowpass", "out.in_r"]],
        "macros": [{"name": "Reso", "cc": 20, "to": [{"target": "svf.resonance", "from": {"knob": 0.0}, "to": {"knob": 0.5}}]}]},
        r, True)

    gain_shapes = {1, 2, 4}
    for key, pair in (("P13", (0, 1)), ("P14", (2, 3)), ("P15", (4, 5))):
        r = _Run(settle)
        w = r.hold(2.5)
        mods = [noise]
        for ch, mid, byte in zip("LR", ("fa", "fb"), pair):
            params: dict[str, Any] = {"frequency": "1 kHz", "q": {"knob": 0.33}}
            if byte in gain_shapes:
                params["gain"] = {"knob": 0.75}
            mods.append({"id": mid, "type": "multi_filter", "options": {"shape": byte}, "params": params})
            r.measure(f"shape byte {byte}", "shape", ch, w, _option_name("multi_filter", "shape", byte), T_SAME,
                      fixes=f"multi_filter.shape byte {byte}; its gain scale and what its Q knob means",
                      option=["multi_filter", "shape", byte])
        add(key, {"name": f"{key} MFilter {pair[0]}-{pair[1]}", "modules": mods + [output],
                  "connections": [["noise.out", "fa.in", "-30 dB"], ["noise.out", "fb.in", "-30 dB"], ["fa.out", "out.in_l"],
                                  ["fb.out", "out.in_r"]]}, r, True)

    # ---- delays and reverbs
    def burst_probe(key: str, name: str, extra: list[dict], conns: list[list], macros: list[dict], run: _Run) -> None:
        mods, base = _burst_modules(channel)
        add(key, {"name": name, "modules": mods + extra + [output], "connections": base + conns, "macros": macros}, run, False)

    r = _Run(settle)
    for v, wait in ((21, 0.5), (42, 0.5), (64, 0.6), (95, 1.2), (116, 3.0)):
        r.cc(20, v)
        knob = 0.3 + 0.6 * v / 127
        n = r.note(BURST_S, wait)
        w = (n[0] - LEAD_S, r.t)
        fact = f"delay byte 4, CC 20 = {v}"
        r.measure(fact, "delay", "L", w, _curve("delay16", knob), T_TIME, "ms",
                  "the Delay Line time curve; max_time byte 4 is the 16 s range", curve="delay16", knob=round(knob, 4))
        r.measure(f"delay byte 0, CC 20 = {v}", "delay", "R", w, None, None, "ms",
                  "what max_time byte 0's range is, and how time scales with max_time", ratio_to=f"P16/{fact}",
                  reads=[[1 / 16, "byte 0 is the 1 s range and time scales with max_time"], [1.0, "time does not scale with max_time"],
                         [0.1 / 16, "byte 0 is the 100 ms range"]], read_tol_pct=15)
    dl = lambda mid, byte: {"id": mid, "type": "delay_line", "options": {"max_time": byte},      # noqa: E731
                            "params": {"delay_time": {"knob": 0.3}}}
    burst_probe("P16", "P16 Delay Line", [dl("dlA", 4), dl("dlB", 0)],
                [["gate.out", "out.in_l", "-12 dB"], ["gate.out", "dlA.in"], ["dlA.out", "out.in_l", "-12 dB"],
                 ["gate.out", "out.in_r", "-12 dB"], ["gate.out", "dlB.in"], ["dlB.out", "out.in_r", "-12 dB"]],
                [{"name": "Time", "cc": 20, "to": [{"target": "dlA.delay_time", "from": {"knob": 0.3}, "to": {"knob": 0.9}},
                                                   {"target": "dlB.delay_time", "from": {"knob": 0.3}, "to": {"knob": 0.9}}]}], r)

    r = _Run(settle)
    for v, wait in ((0, 1.0), (32, 2.5), (64, 4.0), (126, 7.0)):
        r.cc(20, v)
        n = r.note(BURST_S, wait)
        w = (n[0] - LEAD_S, r.t)
        ms = _curve("delay2000", v / 127)
        r.measure(f"echo spacing, CC 20 = {v}", "delay", "L", w, ms, T_TIME, "ms",
                  "the Delay w/Mod time range; block 2 is time", curve="delay2000", knob=round(v / 127, 4))
        r.measure(f"level step per echo, CC 20 = {v}", "echo_step", "L", w, 20 * math.log10(0.5), T_DB, "dB",
                  "the feedback scale (knob 0.5 = -6 dB a repeat); block 3 is feedback; the mix law", spacing_ms=round(ms, 3))
    burst_probe("P17", "P17 Delay wMod", [{"id": "dly", "type": "delay_w_mod", "options": {"channels": 0, "type": 0},
                                           "params": {"delay_time": {"knob": 0}, "feedback": {"knob": 0.5},
                                                      "mod_depth": {"knob": 0}, "mix": {"knob": 0.5}}}],
                [["gate.out", "dly.in_l"], ["dly.out_l", "out.in_l", "-12 dB"], ["gate.out", "out.in_r", "-12 dB"]],
                [{"name": "Time", "cc": 20, "to": [{"target": "dly.delay_time", "from": {"knob": 0.0}, "to": {"knob": 1.0}}]}], r)

    r = _Run(settle)
    swapped = _curve("decay", 0.75)
    for v, wait in ((0, 5.0), (126, 6.0)):
        r.cc(20, v)
        n = r.note(BURST_S, wait)
        w = (n[0] - LEAD_S, r.t)
        knob = 0.25 + 0.25 * v / 127
        r.measure(f"RT60, CC 20 = {v}", "rt60", "L", w, _curve("decay", knob), T_RT60, "s",
                  "Plate Reverb: block 3 is decay and block 2 mix", curve="decay", knob=round(knob, 4), read_tol_pct=15,
                  reads=[[_curve("decay", knob), "block 3 is decay"], [swapped, "block 3 is mix (block 2 is the decay): swap the names"]])
        r.measure(f"tail against direct, CC 20 = {v}", "direct_tail", "L", w, None, None, "dB",
                  "Plate Reverb: the tail gets louder with CC 20 only if block 3 is mix")
    burst_probe("P18", "P18 Plate", [{"id": "rev", "type": "plate_reverb", "params": {"mix": {"knob": 0.75}, "decay": {"knob": 0.25}}}],
                [["gate.out", "rev.in_l"], ["rev.out_l", "out.in_l", "-12 dB"], ["rev.out_r", "out.in_r", "-12 dB"]],
                [{"name": "Block 3", "cc": 20, "to": [{"target": "rev.decay", "from": {"knob": 0.25}, "to": {"knob": 0.5}}]}], r)

    r = _Run(settle)
    for v, wait in ((0, 1.5), (64, 4.5), (126, 6.0)):
        r.cc(20, v)
        n = r.note(BURST_S, wait)
        knob = 0.5 * v / 127
        r.measure(f"RT60, CC 20 = {v}", "rt60", "L", (n[0] - LEAD_S, r.t), _curve("decay", knob), T_RT60, "s",
                  "the reverb decay curve, and what 'decay' measures", curve="decay", knob=round(knob, 4))
    burst_probe("P19", "P19 Hall", [{"id": "rev", "type": "hall_reverb", "params": {"decay": {"knob": 0.0}, "mix": {"knob": 1.0}}}],
                [["gate.out", "rev.in_l"], ["rev.out_l", "out.in_l", "-12 dB"], ["rev.out_r", "out.in_r", "-12 dB"]],
                [{"name": "Decay", "cc": 20, "to": [{"target": "rev.decay", "from": {"knob": 0.0}, "to": {"knob": 0.5}}]}], r)

    r = _Run(settle)
    r.cc(21, 0)
    for v, mix, wait in ((0, 0, 1.5), (64, 0, 4.5), (126, 0, 6.0), (64, 126, 4.5)):
        r.cc(20, v)
        if mix:
            r.cc(21, mix)
        n = r.note(BURST_S, wait)
        w = (n[0] - LEAD_S, r.t)
        knob = 0.5 * v / 127
        if not mix:
            r.measure(f"RT60, CC 20 = {v}", "rt60", "L", w, _curve("decay", knob), T_RT60, "s",
                      "whether Reverb Lite shares the big reverbs' decay curve", curve="decay (reverb_lite)", knob=round(knob, 4))
        else:
            r.measure("tail against direct at mix 0.5", "direct_tail", "L", w, None, None, "dB",
                      "Reverb Lite's mix law; a second downward macro")
        r.measure(f"reverb onset behind the dry burst, CC 20 = {v}" + (", mix 0.5" if mix else ""), "onset_gap", "LR", w,
                  None, None, "ms", "Reverb Lite's own delay before it sounds")
    burst_probe("P20", "P20 Reverb Lite", [{"id": "rev", "type": "reverb_lite", "options": {"channels": 0},
                                            "params": {"decay": {"knob": 0.0}, "mix": {"knob": 1.0}}}],
                [["gate.out", "rev.in_l"], ["rev.out_l", "out.in_l", "-12 dB"], ["gate.out", "out.in_r", "-12 dB"]],
                [{"name": "Decay", "cc": 20, "to": [{"target": "rev.decay", "from": {"knob": 0.0}, "to": {"knob": 0.5}}]},
                 {"name": "Dry", "cc": 21, "to": [{"target": "rev.mix", "from": {"knob": 1.0}, "to": {"knob": 0.5}}]}], r)

    r = _Run(settle)
    for v in (0, 32, 51, 64, 76, 95, 126):
        r.cc(20, v)
        r.wait(0.3)
        r.measure(f"shift, CC 20 = {v}", "interval", "LR", r.hold(0.5), None, None, "semitones",
                  "the Pitch Shifter knob scale (centre, range, linear in semitones or not)", curve="pitch_shift",
                  knob=round(v / 127, 4))
    add("P21", {"name": "P21 Pitch Shift", "modules": [_osc("osc", 0, "A3"), {"id": "ps", "type": "pitch_shifter",
                                                                              "params": {"pitch_shift": {"knob": 0}}}, output],
                "connections": [["osc.out", "out.in_l", "-12 dB"], ["osc.out", "ps.in"], ["ps.out", "out.in_r", "-12 dB"]],
                "macros": [{"name": "Shift", "cc": 20, "to": [{"target": "ps.pitch_shift", "from": {"knob": 0.0}, "to": {"knob": 1.0}}]}]},
        r, True)

    # ---- glide: the note's pitch through a Slew Limiter on L, straight to an oscillator on R (when the note arrived)
    slew = _curve("time60", zm.CURVES["time60"].to_knob(GLIDE_MS))
    r = _Run(settle)
    r.note(1.5, 0.0, pitch=45)          # A2: the glide up from where the note CV starts (A0) settles inside it either way
    n = r.note(1.5, 0.0, pitch=57)      # A3, straight after: no gap, so it does not matter what a released note's CV does
    r.measure("glide A2 to A3", "glide", "L", (n[0] - 0.25, n[1]), None, None, "ms",
              "what a Slew Limiter's time means (zoia_twin and zoia_voice's glide assume a full-scale move)", hi=330.0,
              reads=[[round(0.1 * slew, 2), "the time is for a full-scale move (ten octaves): a one-octave glide takes a tenth of it"],
                     [round(slew, 2), "the time is per octave"]], read_tol_pct=30)
    add("P22", {"name": "P22 Glide", "modules": [
        keys, {"id": "slew", "type": "slew_limiter", "params": {"slew_rate": f"{GLIDE_MS:g} ms"}},
        {"id": "glide", "type": "oscillator", "options": {"waveform": 0}, "params": {"frequency": {"knob": 0}}},
        {"id": "step", "type": "oscillator", "options": {"waveform": 0}, "params": {"frequency": {"knob": 0}}}, output],
        "connections": [["keys.note_0", "slew.cv_in"], ["slew.cv_out", "glide.frequency"], ["keys.note_0", "step.frequency"],
                        ["glide.out", "out.in_l", "-12 dB"], ["step.out", "out.in_r", "-12 dB"]]}, r, True)

    # ---- FM index: a sine modulator into the FM inputs of four sine carriers, one
    # connection strength each; a VCA after each carrier, opened by its own CC, lets one
    # through at a time (four connections into one fm_in would sum). A3 on L and two
    # octaves up on R, the modulator a tritone over the carrier on both. The twin takes a
    # full-scale input to swing the carrier by its own frequency (index 1, zoia_fm's unit)
    r = _Run(settle)
    for cc in (21, 22, 23):
        r.cc(cc, 0)                     # every other path closed, whatever CC state the last probe left
    notes = (("L", "A3", "D#4"), ("R", "A5", "D#6"))
    for k, db in enumerate(FM_DBS):
        if k:
            r.cc(19 + k, 0)
        r.cc(20 + k, FM_OPEN)
        w = r.hold(1.5)
        for ch, note, _ in notes:
            fact = f"index, {db:g} dB, {note}"
            more: dict[str, Any] = {}
            if ch == "R":
                more = {"ratio_to": f"P23/index, {db:g} dB, A3", "read_tol_pct": 20, "reads": [
                    [1.0, "the index holds across the keyboard: the swing follows the carrier's frequency"],
                    [0.25, "the swing is a fixed number of Hz: two octaves up the index is a quarter (zoia_fm needs key "
                           "tracking on its index)"]]}
            r.measure(fact, "fm_index", ch, w, 10 ** (db / 20), {"pct": 10}, "x carrier",
                      "the FM depth: the index a connection gives (zoia_fm's index scale), per dB, across the keyboard",
                      carrier=_hz(zd.pitch_knob(zd.note_number(note))), ratio=FM_RATIO, fm_db=db, fm_note=note, **more)
    mods = []
    conns = []
    for ch, note, mod_note in notes:
        side = "l" if ch == "L" else "r"
        mods.append(_osc(f"mod_{side}", 0, mod_note))
        for k, db in enumerate(FM_DBS):
            mods += [{"id": f"car_{side}{k}", "type": "oscillator", "options": {"waveform": 0, "fm_in": "on"},
                      "params": {"frequency": note}}, {"id": f"path_{side}{k}", "type": "vca"}]
            conns += [[f"mod_{side}.out", f"car_{side}{k}.fm_in", f"{db:g} dB"], [f"car_{side}{k}.out", f"path_{side}{k}.in"],
                      [f"path_{side}{k}.out", f"out.in_{side}", "-12 dB"]]
    add("P23", {"name": "P23 FM index", "modules": mods + [output], "connections": conns,
                "macros": [{"name": f"FM {db:g} dB", "cc": 20 + k, "to": [
                    {"target": f"path_{side}{k}.level", "from": {"knob": 0.0}, "to": {"knob": 1.0}} for side in "lr"]}
                    for k, db in enumerate(FM_DBS)]}, r, True)

    # ---- SV band-pass past Q 32: noise (very low, see HIGH_Q_IN_DB) through one SV Filter
    # at 1 kHz, band-pass on L and low-pass on R, a note opening the noise; CC 20 on
    # resonance. While the noise plays: the band-pass's level against the input (the
    # input read from the low-pass's pass band). After it stops: the ring, on the low-pass
    # (gain Q at the centre whether the band-pass is normalised or not), and whether it dies
    r = _Run(settle)
    # the level windows hold about ten degrees of freedom of narrow-band noise (2 x its
    # bandwidth x the time): a reading 6 dB off then comes about once in a hundred
    for v, noise_s, ring_s, steady_s in ((0, 1.2, 0.6, 0.3), (61, 1.6, 1.0, 0.6), (FM_OPEN, 4.0, 2.0, 1.0)):
        r.cc(20, v)
        knob = HIGH_Q_BASE + (1 - HIGH_Q_BASE) * v / 127
        q = _curve("q1000", knob)
        n = r.note(noise_s, ring_s)
        tag = f"Q {q:.0f}"
        over = 10 * math.log10(q * math.pi * HIGH_Q_HZ / PEDAL_FS)
        r.measure(f"band-pass over input, {tag}", "bp_gain", "LR", (n[0] + steady_s, n[1]), over, {"db": 6}, "dB",
                  "whether the SV band-pass is normalised (the twin: gain Q at its centre)", centre=HIGH_Q_HZ,
                  q=round(q, 2), read_tol=6, reads=[
                      [round(over, 2), "not normalised: gain Q at the centre, as the twin assumes"],
                      [round(10 * math.log10(math.pi * HIGH_Q_HZ / (q * PEDAL_FS)), 2), "normalised: gain 1 at the centre"]])
        ring = (n[1] - LEAD_S, n[1] + ring_s)
        r.measure(f"ring time, {tag}", "ring", "R", ring, math.log(1000) * q / (math.pi * HIGH_Q_HZ), {"pct": 15}, "s",
                  "how long an SV Filter at high Q rings on: the time to fall 60 dB after its input stops")
        r.measure(f"Q from the ring, {tag}", "ring_q", "R", ring, q, T_Q, "Q", "resonance to Q (Q = 1000^knob) past Q 32",
                  curve="q1000", knob=round(knob, 4))
        r.measure(f"stable, {tag}", "stable", "R", ring, "stable", T_SAME,
                  fixes="whether an SV Filter is stable at this Q (its ring dies once the input stops)")
    burst_probe("P24", "P24 SVF high Q", [{"id": "svf", "type": "sv_filter", "options": {"bandpass_output": "on"},
                                          "params": {"frequency": f"{HIGH_Q_HZ:g} Hz", "resonance": {"knob": HIGH_Q_BASE}}}],
                [["gate.out", "svf.in", f"{HIGH_Q_IN_DB:g} dB"], ["svf.bandpass", "out.in_l"], ["svf.lowpass", "out.in_r"]],
                [{"name": "Reso", "cc": 20, "to": [{"target": "svf.resonance", "from": {"knob": HIGH_Q_BASE},
                                                    "to": {"knob": 1.0}}]}], r)

    # ---- load tests
    for key in KITCHENS:
        r = _Run(settle)
        r.measure("makes sound, nothing clips", "sound", "LR", r.hold(2.0), "sound", T_SAME,
                  fixes="every catalogued module type in it loads as creaper writes it")
        if key == "K3":
            r.program("P00", settle)
            r.measure("P00 drones again", "pitch", "L", r.hold(1.0), a3, T_PITCH, "Hz", "the pedal survived the load tests",
                      lo=100, hi=1000)
        add(key, _kitchen_spec(key), r, True)
    return out


# ------------------------------------------------------------------------------ the bank

def _edit(patch: zoia.Patch, edit: dict) -> None:
    """A change the compiler has no words for: a module's saved word, by the module's name."""
    hits = [m for m in patch.modules if m.name == edit["module_name"]]
    if len(hits) != 1:
        raise ProbeError(f"edit {edit}: {len(hits)} modules are called {edit['module_name']!r}")
    hits[0].saved = struct.pack("<I", edit["saved_word"])


def compile_batch(channel: int = 1, voices: int = 4, settle: float = SETTLE_S) -> tuple[list[dict], list[dict]]:
    """(probes, voice copies), each row with its compiled 'patch' and the compiler's
    'warnings'. A voice copy is the acid bass with every oscillator's waveform byte set
    to 0, 1, 2 or 3: whichever byte the probes show to be the sawtooth is the one to play."""
    if not 1 <= channel <= 16:
        raise ProbeError(f"MIDI channel {channel}: 1-16")
    if not 1 <= voices <= 4:
        raise ProbeError("voices: 1 to 4 copies of the synth voice (one per oscillator waveform byte)")
    table = probe_table(channel, settle)
    for row in table:
        try:
            patch, report = zd.compile_patch(row["spec"])
        except zd.DesignError as e:
            raise ProbeError(f"{row['name']} no longer compiles: {e}") from None
        for edit in row["edits"]:
            _edit(patch, edit)
        row["patch"], row["warnings"], row["cpu"] = patch, report.warnings, round(report.cpu, 1)
    found = sound_design.find(VOICE_SOUND)
    if not found:
        raise ProbeError(f"sound_design has no {VOICE_SOUND!r} any more")
    copies = []
    for byte in range(voices):
        patch, report, notes = zv.design_voice(found[1]["blueprint"], f"Acid Bass W{byte}", None, channel)
        for m in patch.modules:
            if m.type_id == zm.module_type("oscillator").type_id:
                m.options[0] = byte
        copies.append({"key": f"V{byte}", "name": patch.name, "patch": patch, "waveform_byte": byte,
                       "cc_snapshot": {str(k): v for k, v in notes["cc_snapshot"].items()},
                       "macros": [{"cc": m["cc"], "name": m["name"]} for m in report.macros],
                       "warnings": report.warnings, "cpu": round(report.cpu, 1)})
    return table, copies


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def survey(base: str | Path) -> list[dict]:
    """What each slot of an exported folder holds: its name, how many modules, whether
    the file reads and writes back byte for byte, its hash. An empty slot has no modules
    (or no file)."""
    files = zd.base_slots(base)
    rows = []
    for slot in range(64):
        f = files.get(slot)
        if f is None:
            rows.append({"slot": slot, "empty": True, "file": None})
            continue
        row: dict[str, Any] = {"slot": slot, "file": f.name, "sha256": sha256(f)}
        data = f.read_bytes()
        try:
            patch = zoia.parse(data)
            row.update(name=patch.name, modules=len(patch.modules), empty=not patch.modules,
                       round_trips=zoia.build(patch) == data)
        except ValueError as e:
            row.update(empty=False, error=str(e))
        rows.append(row)
    return rows


def _slot_files(folder: Path) -> dict[int, Path]:
    out: dict[int, list[Path]] = {}
    for f in folder.glob("*.bin"):
        m = zoia.FILE_NAME.match(f.name)
        if m:
            out.setdefault(int(m.group(1)), []).append(f)
    twice = [s for s, fs in out.items() if len(fs) > 1]
    if twice:
        raise ProbeError(f"{folder} has two files for slot {twice[0]}")
    return {s: fs[0] for s, fs in out.items()}


def verify_bank(folder: str | Path, base: str | Path, expected: dict[int, bytes], absent: set[int] = frozenset(),
                protected: set[int] = frozenset()) -> list[str]:
    """What is wrong with a written card folder, read back from the card: every slot in
    expected holds exactly those bytes (and parses), every other slot's file is the base's
    byte for byte, the absent slots have no file, and the protected slots (slot 0 and the
    start patch) are the base's. An empty list: nothing."""
    problems: list[str] = []
    have, want = _slot_files(Path(folder)), zd.base_slots(base)
    for slot in sorted(set(have) | set(want) | set(expected)):
        if slot in absent:
            if slot in have:
                problems.append(f"slot {slot} should have no file and has {have[slot].name}")
            continue
        if slot not in have:
            problems.append(f"slot {slot} has no file")
            continue
        data = have[slot].read_bytes()
        if slot in expected:
            if slot in protected:
                problems.append(f"slot {slot} is protected (slot 0 or the start patch) and a probe is in it")
            if data != expected[slot]:
                problems.append(f"slot {slot} ({have[slot].name}) is not what was compiled")
            else:
                try:
                    if zoia.build(zoia.parse(data)) != data:
                        problems.append(f"slot {slot} does not survive parse and build")
                except ValueError as e:
                    problems.append(f"slot {slot} does not parse: {e}")
        elif slot not in want:
            problems.append(f"slot {slot} ({have[slot].name}) is in neither the base nor the batch")
        elif data != want[slot].read_bytes() or have[slot].name != want[slot].name:
            problems.append(f"slot {slot} ({have[slot].name}) differs from the backup")
    return problems


def plan_slots(first_slot: int, boot_slot: int, voices: int = 4) -> dict[str, int]:
    """Probe and voice keys to slots, in pass order from first_slot. Never slot 0 or the
    start patch."""
    keys = list(PROBE_KEYS) + [f"V{i}" for i in range(voices)]
    if not 0 <= boot_slot <= 63:
        raise ProbeError(f"boot slot {boot_slot}: the ZOIA has slots 0-63 (the patch it starts on)")
    last = first_slot + len(keys) - 1
    if first_slot < 1 or last > 63:
        raise ProbeError(f"{len(keys)} slots from {first_slot} run to {last}: they must lie within 1-63 "
                         f"(start at {64 - len(keys)} or lower" + (", or ask for one voice copy)" if voices > 1 else ")"))
    if first_slot <= boot_slot <= last:
        raise ProbeError(f"slot {boot_slot} is the patch the ZOIA starts on: no probe goes there. Choose a block of "
                         f"{len(keys)} slots that leaves it out")
    return {key: first_slot + i for i, key in enumerate(keys)}


def build_bank(base: str | Path, dest: str | Path, first_slot: int, boot_slot: int, channel: int = 1, voices: int = 4,
               settle: float = SETTLE_S, prefix: str = "cr", replace_used: bool = False) -> dict:
    """Writes the session's three card folders under dest (the card), each new:
    <prefix>_probes (the user's exported bank from base, byte for byte, with the probe and
    voice slots replaced), <prefix>_cleartest (the same without P00's file, and P02's
    patch in P01's slot) and <prefix>_restore (the export itself). Each is read back and
    checked against the backup's hashes. Returns the manifest (probe, slot, events,
    measures) and what was checked. Nothing is overwritten or deleted, on the card or off."""
    base, dest = Path(base), Path(dest)
    if not base.is_dir():
        raise ProbeError(f"{base} is not a folder: give the folder the ZOIA wrote with Config > Patches to SD "
                         f"(a copy of it off the card)")
    if not dest.is_dir():
        raise ProbeError(f"{dest} is not a folder: give the card's root (or a folder on it)")
    unchecked = backup_problems(base)
    if unchecked:
        raise ProbeError(f"{base} is not a checked backup ({unchecked}). Nothing goes to the card before the export is "
                         f"copied off it and hashed: run backup (zoia_probe action='backup') and give one of its copies "
                         f"as path")
    slots = plan_slots(first_slot, boot_slot, voices)
    rows = survey(base)
    if all(r["file"] is None for r in rows):
        raise ProbeError(f"{base} holds no exported patches (files like 012_zoia_Name.bin)")
    broken = [r["slot"] for r in rows if r.get("round_trips") is False]
    if broken:
        raise ProbeError(f"the exported files in slots {broken} do not come back byte for byte through creaper's reader: "
                         f"stop and look at them before any bank is written")
    used = [f"{r['slot']} ({zd._label(r.get('name') or r['file'])})" for r in rows
            if r["slot"] in slots.values() and not r["empty"]]
    if used and not replace_used:
        raise ProbeError(f"slots {', '.join(used)} hold patches: the probes go into empty slots. Choose another block, or, "
                         f"once the user has agreed those may step aside (they come back with the restore folder), "
                         f"replace_used=True")
    folders = {kind: dest / f"{prefix}_{kind}" for kind in ("probes", "cleartest", "restore")}
    for f in folders.values():
        if f.exists():
            raise ProbeError(f"{f} already exists: creaper never writes into an existing folder. Give another prefix")

    table, copies = compile_batch(channel, voices, settle)
    patches = {slots[row["key"]]: row["patch"] for row in table + copies}
    manifest: dict[str, Any] = {
        "version": 1, "midi_channel": channel, "first_slot": first_slot, "boot_slot": boot_slot, "settle_s": settle,
        "folders": {k: f.name for k, f in folders.items()},
        "probes": [{"key": r["key"], "name": r["name"], "slot": slots[r["key"]], "drone": r["drone"], "length_s": r["length_s"],
                    "cpu_estimate_percent": r["cpu"], "sha256": _bytes_sha256(zoia.build(r["patch"])), "events": r["events"],
                    "measures": r["measures"]} for r in table],
        "voices": [{"key": c["key"], "name": c["name"], "slot": slots[c["key"]], "waveform_byte": c["waveform_byte"],
                    "cc_snapshot": c["cc_snapshot"], "macros": c["macros"], "sha256": _bytes_sha256(zoia.build(c["patch"]))}
                   for c in copies],
        "backup_sha256": {str(r["slot"]): r["sha256"] for r in rows if r.get("sha256")},
    }
    protected = {0, boot_slot}
    expected = {slot: zoia.build(p) for slot, p in patches.items()}
    wrote = {"probes": zd.write_bank(folders["probes"], patches, base=base, manifest=manifest)}
    p00, p01, p02 = slots["P00"], slots["P01"], slots["P02"]
    clear = {slot: p for slot, p in patches.items() if slot != p00}
    clear[p01] = patches[p02]
    with tempfile.TemporaryDirectory(prefix="creaper-zoia-") as tmp:      # off the card: the export without P00's slot
        for slot, f in zd.base_slots(base).items():
            if slot != p00:
                shutil.copy2(f, Path(tmp) / f.name)
        wrote["cleartest"] = zd.write_bank(folders["cleartest"], clear, base=tmp)
    wrote["restore"] = zd.write_bank(folders["restore"], {}, base=base)

    problems = [f"{folders['probes'].name}: {p}" for p in verify_bank(folders["probes"], base, expected, protected=protected)]
    clear_expected = {slot: zoia.build(p) for slot, p in clear.items()}
    problems += [f"{folders['cleartest'].name}: {p}"
                 for p in verify_bank(folders["cleartest"], base, clear_expected, absent={p00}, protected=protected)]
    problems += [f"{folders['restore'].name}: {p}" for p in verify_bank(folders["restore"], base, {})]
    if problems:
        raise ProbeError("the folders were written but do not check out: DO NOT import them. " + "; ".join(problems[:6]))
    covered = wrote["probes"]["slots_covered"]
    warnings = [f"{r['name']}: {w}" for r in table + copies for w in r["warnings"]]
    if covered < 64:
        warnings.append(f"the bank covers {covered} of 64 slots: until the clear test says otherwise, assume the import "
                        f"clears a slot it has no file for")
    return {"manifest": manifest, "folders": {k: str(f) for k, f in folders.items()},
            "checked": {"files_in_bank": covered, "slots_replaced": len(patches),
                        "user_files_identical_to_backup": covered - len(patches), "slot_0_and_start_patch_untouched": True},
            "replaces": wrote["probes"].get("replaces", {}), "pass_seconds": round(timeline(manifest)["length_s"]),
            "smoke_seconds": round(timeline(manifest, smoke=True)["length_s"]), **({"warnings": warnings} if warnings else {})}


# ------------------------------------------------------------------- the card trips

def _disk(path: Path) -> int | None:
    """Which disk a path is on (its nearest existing folder's)."""
    for p in (path, *path.parents):
        if p.exists():
            return os.stat(p).st_dev
    return None


def _name(text: str) -> str:
    """A name from a file, fit to show: other people's text (zoia_design._label)."""
    return zd._label(text) if text else ""


def backup_problems(folder: str | Path) -> str:
    """Why folder is not a copy backup() made and checked: '' when it is (its hash list is
    there and every file still matches it, with nothing added)."""
    folder = Path(folder)
    listing = folder / BACKUP_HASHES
    if not listing.is_file():
        return f"no {BACKUP_HASHES}"
    kept = {}
    for line in listing.read_text(encoding="utf-8").splitlines():
        digest, _, rel = line.partition("  ")
        if rel:
            kept[rel] = digest
    if not kept:
        return f"{BACKUP_HASHES} is empty"
    for rel, digest in kept.items():
        f = folder / rel
        if not f.is_file():
            return f"{_name(rel)} is missing"
        if sha256(f) != digest:
            return f"{_name(rel)} no longer matches its hash"
    extra = [f for f in folder.rglob("*") if f.is_file() and f.relative_to(folder).as_posix() not in kept
             and f.name != BACKUP_HASHES]
    return f"{_name(extra[0].name)} was added after the backup" if extra else ""


def backup(export: str | Path, copies: str | Path | list) -> dict:
    """Stage 1, the backup: the folder the ZOIA exported (Config > Patches to SD), copied
    whole to each folder in copies, with a SHA-256 list (creaper-sha256.txt, in
    sha256sum's format) written in each and every copy read back against it. Every patch
    file is checked with zoia.build(zoia.parse(x)) == x. Returns the slot survey, the
    files that failed the round trip, and zoia.shapes for this firmware's module
    versions and saved sizes.

    Nothing is ever overwritten or deleted: the export is only read, and each copy must
    be a new folder, not inside the export; every refusal comes before anything is
    written. The plan keeps two copies off the card, one of them on another disk: a
    warning says when these don't."""
    export = Path(export)
    if not export.is_dir():
        raise ProbeError(f"{export} is not a folder: give the folder the ZOIA wrote with Config > Patches to SD")
    copies = [Path(c) for c in ([copies] if isinstance(copies, (str, Path)) else copies)]
    if not copies:
        raise ProbeError("copies: at least one new folder to copy the export into (the plan keeps two, one on another disk)")
    root, taken = export.resolve(), []
    for c in copies:
        full = c.resolve()
        if full == root or root in full.parents:
            raise ProbeError(f"{c} is inside the export: a backup goes outside the folder it backs up")
        if c.exists():
            raise ProbeError(f"{c} already exists: creaper never writes into an existing folder. Give a new one")
        if any(full == t or t in full.parents or full in t.parents for t in taken):
            raise ProbeError(f"{c} and another copy are the same folder or one holds the other: give separate folders")
        taken.append(full)
    files = sorted(f for f in export.rglob("*") if f.is_file())
    listing = {f.relative_to(export).as_posix(): f.read_bytes() for f in files}
    if BACKUP_HASHES in listing:
        raise ProbeError(f"the export already holds a {BACKUP_HASHES}: give the folder exactly as the ZOIA wrote it")
    patches_in = {rel: data for rel, data in listing.items() if rel.lower().endswith(".bin")}
    if not patches_in:
        raise ProbeError(f"{export} holds no exported patches (files like 012_zoia_Name.bin)")
    hashes = {rel: _bytes_sha256(data) for rel, data in listing.items()}

    failed, parsed = [], []
    for rel, data in patches_in.items():
        m = zoia.FILE_NAME.match(Path(rel).name)
        row = {"slot": int(m.group(1)) if m else None, "file": _name(rel)}
        try:
            patch = zoia.parse(data)
        except ValueError as e:
            failed.append({**row, "error": f"does not read as a patch: {e}"})
            continue
        parsed.append(patch)
        if zoia.build(patch) != data:
            failed.append({**row, "error": "does not come back byte for byte through creaper's reader and writer"})

    text = "".join(f"{hashes[rel]}  {rel}\n" for rel in sorted(hashes))
    made = []
    for c in copies:
        try:
            shutil.copytree(export, c)
            (c / BACKUP_HASHES).write_text(text, encoding="utf-8")
        except OSError as e:
            raise ProbeError(f"copying to {c} failed ({e}): what was written is left as it is. Look at it before going "
                             f"on, and give a new folder") from None
        made.append(c)

    checked = []
    for c in made:
        problems = []
        kept = {}
        for line in (c / BACKUP_HASHES).read_text(encoding="utf-8").splitlines():
            digest, _, rel = line.partition("  ")
            kept[rel] = digest
        if kept != hashes:
            problems.append(f"{BACKUP_HASHES} does not read back as written")
        for rel, digest in kept.items():
            f = c / rel
            if not f.is_file():
                problems.append(f"{_name(rel)} is missing")
            elif sha256(f) != digest:
                problems.append(f"{_name(rel)} differs from the export")
        extra = [f for f in c.rglob("*") if f.is_file() and f.relative_to(c).as_posix() not in kept and f.name != BACKUP_HASHES]
        problems += [f"{_name(f.name)} is in the copy and not in the export" for f in extra]
        checked.append({"folder": str(c), "files": len(kept), "verified": not problems, **({"problems": problems} if problems else {})})

    warnings = []
    if len(copies) < 2:
        warnings.append("one copy only: the plan keeps two off the card, one of them on another disk")
    disks = {_disk(t) for t in taken}
    if len(copies) >= 2 and len(disks) == 1:
        warnings.append("every copy is on one disk: the plan keeps one on another disk")
    if _disk(root) in disks:
        warnings.append("a copy is on the same disk as the export (the card?): the copies belong off the card")
    shapes = {str(k): [{**r, "options": [list(o) for o in r["options"]]} for r in rows]
              for k, rows in zoia.shapes(parsed).items()}
    survey_rows = [{**r, **({"name": _name(r["name"])} if r.get("name") else {}), **({"file": _name(r["file"])} if r.get("file") else {})}
                   for r in survey(export)]
    safe = all(c["verified"] for c in checked) and not failed
    return {"export": str(export), "files": len(listing), "patch_files": len(patches_in), "hash_list": BACKUP_HASHES,
            "copies": checked, "round_trip_failed": failed, "survey": survey_rows,
            "empty_slots": [r["slot"] for r in survey_rows if r["empty"]], "shapes": shapes,
            **({"warnings": warnings} if warnings else {}), "safe": safe,
            "next": ("the export is in every copy, hashed, and every patch reads and writes back byte for byte: the bank can be "
                     "built from a copy" if safe else
                     "stop: a copy did not verify or a file does not come back byte for byte. Nothing goes to the card "
                     "until that is understood")}


def saved_words(export: str | Path) -> list[dict]:
    """Every MIDI CC In module in an exported folder, with the word it saved: slot, patch
    and module names (through zoia_design._label: they are other people's text), its
    MIDI channel and CC number, and its saved data read as one little-endian 32-bit word,
    as P04's edits write it. A module whose saved data is not one word shows its bytes
    and no word."""
    cc_in = zm.module_type("midi_cc_in")
    rows = []
    for slot, f in sorted(_slot_files(Path(export)).items()):
        try:
            patch = zoia.parse(f.read_bytes())
        except ValueError:
            continue
        for i, m in enumerate(patch.modules):
            if m.type_id != cc_in.type_id:
                continue
            channel, cc = _option_name("midi_cc_in", "midi_channel", m.options[0]), _option_name("midi_cc_in", "controller", m.options[1])
            rows.append({"slot": slot, "patch": _name(patch.name), "module": _name(m.name), "index": i,
                         "midi_channel": int(channel) if channel else None, "cc": int(cc) if cc else m.options[1],
                         "word": struct.unpack("<I", m.saved)[0] if len(m.saved) == 4 else None,
                         "saved_hex": m.saved.hex(), "saved_size": m.saved_size})
    return rows


def _module_changes(a: zoia.Module, b: zoia.Module) -> dict:
    """What differs between a module as written and as saved."""
    ch: dict[str, Any] = {}
    for what in ("type_name", "version", "page", "position", "old_color", "saved_size"):
        if getattr(a, what) != getattr(b, what):
            ch["type" if what == "type_name" else what] = [getattr(a, what), getattr(b, what)]
    options = {str(k): [x, y] for k, (x, y) in enumerate(zip(a.options, b.options)) if x != y}
    if options:
        ch["options"] = options
    if len(a.params) != len(b.params):
        ch["param_count"] = [len(a.params), len(b.params)]
    knobs = {str(k): [round(x / zoia.PARAM_MAX, 4), round(y / zoia.PARAM_MAX, 4)]
             for k, (x, y) in enumerate(zip(a.params, b.params)) if x != y}
    if knobs:
        ch["knobs"] = knobs
    if a.saved != b.saved:
        ch["saved"] = [a.saved.hex(), b.saved.hex()]
        if len(a.saved) == len(b.saved) == 4:
            ch["saved_word"] = [struct.unpack("<I", a.saved)[0], struct.unpack("<I", b.saved)[0]]
    if a.name_raw != b.name_raw:
        ch["name"] = [_name(a.name), _name(b.name)]
    return ch


def _patch_changes(wrote: bytes, saved: bytes) -> dict:
    """What the pedal changed in a patch creaper wrote, module by module."""
    if wrote == saved:
        return {"same": True}
    try:
        a, b = zoia.parse(wrote), zoia.parse(saved)
    except ValueError as e:
        return {"same": False, "problem": f"does not read as a patch: {e}"}
    out: dict[str, Any] = {"same": False, "modules": []}
    if len(a.modules) != len(b.modules):
        out["module_count"] = [len(a.modules), len(b.modules)]
    for i, (ma, mb) in enumerate(zip(a.modules, b.modules)):
        ch = _module_changes(ma, mb)
        if ch:
            out["modules"].append({"index": i, "type": ma.type_name, "name": _name(ma.name), "changes": ch})
    for what in ("connections", "page_names", "starred", "colors", "extra", "tail", "name_raw"):
        x, y = getattr(a, what), getattr(b, what)
        if x != y:
            out.setdefault("patch", {})[what.replace("_raw", "")] = (
                {"before": len(x), "after": len(y)} if isinstance(x, list) and isinstance(y, list) else "rewritten")
    return out


def compare_export(before: str | Path, after: str | Path, manifest: dict, written: str | Path | None = None) -> dict:
    """Stage 6, the way home: the folder the ZOIA exported after the session against the
    backup from before it. Every user slot (each slot not in the manifest's probes and
    voices) must hash the same in both: the import and export lost nothing. For each
    probe and voice slot, what differs module by module between the file creaper wrote
    and the file the pedal saved (version, options, knob values, saved data, and the
    patch's connections, stars and colours): what the firmware rewrites.

    written: the bank folder creaper wrote (<prefix>_probes). Left out, the batch is
    compiled again from the manifest and each file checked against the hash it kept;
    one that no longer matches (the catalogue changed since) is named and not compared."""
    before_files, after_files = _slot_files(Path(before)), _slot_files(Path(after))
    rows = manifest["probes"] + manifest.get("voices", [])
    probe_slots = {r["slot"]: r for r in rows}
    if written is not None:
        files = _slot_files(Path(written))
        ours = {r["slot"]: files[r["slot"]].read_bytes() for r in rows if r["slot"] in files}
    else:
        table, copies = compile_batch(manifest["midi_channel"], max(len(manifest.get("voices", [])), 1),
                                      manifest.get("settle_s", SETTLE_S))
        by_key = {r["key"]: zoia.build(r["patch"]) for r in table + copies}
        ours = {r["slot"]: by_key[r["key"]] for r in rows if r["key"] in by_key
                and (not r.get("sha256") or _bytes_sha256(by_key[r["key"]]) == r["sha256"])}

    changed, same = [], 0
    for slot in range(64):
        if slot in probe_slots:
            continue
        a, b = before_files.get(slot), after_files.get(slot)
        if a is None and b is None:
            continue
        if a is None or b is None:
            changed.append({"slot": slot, "file": _name((a or b).name),
                            "why": "no file in the re-export" if b is None else "no file in the backup"})
        elif a.read_bytes() != b.read_bytes():
            changed.append({"slot": slot, "before": _name(a.name), "after": _name(b.name), "why": "differs from the backup"})
        else:
            same += 1

    probes, rewrites = [], {}
    for slot, r in sorted(probe_slots.items()):
        row: dict[str, Any] = {"slot": slot, "key": r["key"], "name": r["name"]}
        if slot not in ours:
            row["problem"] = ("not in the folder given as written" if written is not None else
                              "compiles differently from the bank that was written (the catalogue changed since): give "
                              "written= (the probes folder on the card)")
        elif slot not in after_files:
            row["problem"] = "no file in the re-export"
        else:
            row.update(_patch_changes(ours[slot], after_files[slot].read_bytes()))
            if not row.get("problem"):
                for m in zoia.parse(ours[slot]).modules:
                    rewrites.setdefault(m.type_name, {"modules": 0, "rewritten": {}})["modules"] += 1
            for m in row.get("modules", []):
                tally = rewrites[m["type"]]["rewritten"]
                for field_ in m["changes"]:
                    tally[field_] = tally.get(field_, 0) + 1
        probes.append(row)
    ok = not changed
    return {"user_slots_same": same, "user_slots_changed": changed, "user_slots_ok": ok, "probe_slots": probes,
            "firmware_rewrites": {k: v for k, v in sorted(rewrites.items()) if v["rewritten"]},
            "modules_kept_as_written": sorted(k for k, v in rewrites.items() if not v["rewritten"]),
            "next": ("every user slot is as it was backed up: import and export lost nothing" if ok else
                     f"{len(changed)} user slot(s) differ from the backup: read them before anything else; the restore "
                     f"folder puts the pedal back as it was")}


# -------------------------------------------------------------------- the pass, as MIDI

def timeline(manifest: dict, smoke: bool = False) -> dict:
    """The pass in absolute seconds: every event (program changes with their slot, CCs,
    notes), each probe's span with its measures, and the whole length. smoke: 1.5 s in
    each slot with one short note, P00 again at the end. Both end on a Program Change to
    the start patch, so the pedal is never left on a probe."""
    slots = {p["key"]: p["slot"] for p in manifest["probes"]}
    events: list[dict] = []
    spans: list[dict] = []
    t = 0.0
    for p in manifest["probes"]:
        if smoke:
            events.append({"t": t, "kind": "program", "slot": p["slot"]})
            events.append({"t": t + SMOKE_NOTE_AT_S, "kind": "note", "length": SMOKE_NOTE_S})
            length, measures = SMOKE_SLOT_S, [
                {"fact": "switch", "kind": "switch", "ch": "L", "t0": 0.0, "t1": SMOKE_NOTE_AT_S, "unit": "s", "predicted": None,
                 "tol": None, "fixes": "Program Change switch time"},
                {"fact": "makes sound, nothing clips", "kind": "sound", "ch": "LR", "t0": SMOKE_NOTE_AT_S, "t1": SMOKE_SLOT_S,
                 "predicted": "sound", "tol": T_SAME, "unit": "", "fixes": "the patch loads and plays"}]
        else:
            for e in p["events"]:
                row = {**e, "t": round(t + e["t"], 4)}
                if e["kind"] == "program":
                    row["slot"] = slots[row.pop("probe")] if "probe" in e else p["slot"]
                events.append(row)
            length, measures = p["length_s"], p["measures"]
        spans.append({"key": p["key"], "name": p["name"], "slot": p["slot"], "drone": p.get("drone", False),
                      "start_s": round(t, 4), "end_s": round(t + length, 4), "measures": measures})
        t += length
    if smoke:
        first = manifest["probes"][0]
        events.append({"t": t, "kind": "program", "slot": first["slot"]})
        spans.append({"key": "END", "name": f"{first['name']} again", "slot": first["slot"], "drone": True, "start_s": round(t, 4),
                      "end_s": round(t + SMOKE_SLOT_S, 4), "measures": [
                          {"fact": "the pedal still answers", "kind": "sound", "ch": "LR", "t0": SMOKE_NOTE_AT_S, "t1": SMOKE_SLOT_S,
                           "predicted": "sound", "tol": T_SAME, "unit": "", "fixes": "the pedal survived every slot"}]})
        t += SMOKE_SLOT_S
    events.append({"t": round(t, 4), "kind": "program", "slot": manifest["boot_slot"]})
    return {"events": sorted(events, key=lambda e: e["t"]), "probes": spans, "length_s": round(t + 0.5, 4)}


def score(manifest: dict, bpm: float = 120.0, smoke: bool = False, program_offset: int = 0) -> dict:
    """The pass as one MIDI item's contents at a steady tempo: controller events (program
    changes and CCs) and notes with positions in quarter notes from the item's start, and
    a region per probe in seconds from it. program_offset: added to every program number
    (1 if the pedal turned out to count its slots from 1 over MIDI)."""
    if not 20 < bpm < 400:
        raise ProbeError(f"tempo {bpm}: 20-400 BPM")
    line = timeline(manifest, smoke)
    qn = lambda seconds: round(seconds * bpm / 60.0, 5)      # noqa: E731
    channel = manifest["midi_channel"]
    ccs, notes = [], []
    for e in line["events"]:
        if e["kind"] == "program":
            number = e["slot"] + program_offset
            if not 0 <= number <= 127:
                raise ProbeError(f"slot {e['slot']} with program_offset {program_offset} is program {number}: 0-127")
            ccs.append({"position": qn(e["t"]), "cc": "program", "value": number})
        elif e["kind"] == "cc":
            ccs.append({"position": qn(e["t"]), "cc": e["cc"], "value": e["value"]})
        else:
            notes.append({"start": qn(e["t"]), "length": qn(e["length"]), "pitch": e.get("pitch", NOTE), "velocity": VELOCITY,
                          "channel": channel})
    return {"channel": channel, "cc_events": ccs, "notes": notes, "length_s": line["length_s"], "length_qn": qn(line["length_s"]),
            "regions": [{"name": p["name"], "start_s": p["start_s"], "end_s": p["end_s"]} for p in line["probes"]]}


def select_messages(channel: int, slot: int, program_offset: int = 0) -> list[str]:
    """The Program Change that selects a slot, as hex for the bridge's send_midi."""
    number = slot + program_offset
    if not 0 <= slot <= 63 or not 0 <= number <= 127:
        raise ProbeError(f"slot {slot}: the ZOIA has slots 0-63")
    return [f"{0xC0 | (channel - 1):02X} {number:02X}"]


def cc_messages(channel: int, ccs: dict) -> list[str]:
    """CCs as hex for send_midi. Keys may be numbers or their text (JSON)."""
    out = []
    for cc, value in ccs.items():
        try:
            cc, value = int(cc), int(value)
        except (TypeError, ValueError):
            raise ProbeError(f"CC {cc!r} = {value!r}: both are numbers") from None
        if not 0 <= cc <= 119 or not 0 <= value <= 127:
            raise ProbeError(f"CC {cc} = {value}: controllers 0-119, values 0-127")
        out.append(f"{0xB0 | (channel - 1):02X} {cc:02X} {value:02X}")
    return out


# -------------------------------------------------------------------------- the analyser

def _db(x: float) -> float:
    return 20 * math.log10(max(float(x), 1e-12))


def _rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x)))) if len(x) else 0.0


def envelope(x: np.ndarray, fs: float, ms: float = 2.0) -> np.ndarray:
    """The rectified signal, smoothed over ms."""
    n = max(1, int(round(ms / 1000 * fs)))
    return np.convolve(np.abs(x), np.ones(n) / n, mode="same")


def _spectrum(x: np.ndarray, fs: float) -> tuple[np.ndarray, np.ndarray]:
    n = 1 << max(16, int(math.ceil(math.log2(max(len(x), 2) * 4))))
    return np.fft.rfftfreq(n, 1 / fs), np.abs(np.fft.rfft((x - np.mean(x)) * np.hanning(len(x)), n))


def pitch_hz(x: np.ndarray, fs: float, lo: float = 30.0, hi: float = 5000.0) -> float | None:
    """The strongest tone between lo and hi, to well under a cent on a steady note: the
    peak of a zero-padded spectrum, placed between bins by a parabola through its top."""
    if len(x) < 256 or _rms(x) < 1e-5:
        return None
    f, spec = _spectrum(x, fs)
    band = np.flatnonzero((f >= lo) & (f <= min(hi, fs / 2 - 1)))
    if not len(band):
        return None
    i = int(band[np.argmax(spec[band])])
    if i < 1 or i >= len(spec) - 1:
        return None
    a, b, c = np.log(spec[i - 1:i + 2] + 1e-30)
    shift = 0.5 * (a - c) / (a - 2 * b + c) if a - 2 * b + c else 0.0
    return float((i + shift) * (f[1] - f[0]))


def harmonics(x: np.ndarray, fs: float, f0: float, count: int = 12) -> list[float]:
    """Harmonics 2..count against the fundamental, in dB (those under half the sample rate)."""
    f, spec = _spectrum(x, fs)
    step = f[1] - f[0]

    def level(hz: float) -> float:
        lo, hi = int(hz * 0.97 / step), int(hz * 1.03 / step) + 1
        return float(spec[lo:hi + 1].max())
    base = level(f0)
    return [round(_db(level(f0 * n) / base), 1) for n in range(2, count + 1) if f0 * n * 1.03 < fs / 2]


def wave_class(levels: list[float]) -> str:
    """sine, square, triangle or sawtooth from harmonics() (none; odd at 1/n; odd at 1/n^2;
    all at 1/n)."""
    def get(n: int) -> float:
        return levels[n - 2] if n - 2 < len(levels) else -120.0
    if max(get(n) for n in (2, 3, 4, 5)) < -36:
        return "sine"
    if get(2) > -16 and get(4) > -22:
        return "sawtooth"
    square = sum(abs(get(n) + 20 * math.log10(n)) for n in (3, 5, 7))
    triangle = sum(abs(get(n) + 40 * math.log10(n)) for n in (3, 5, 7))
    return "square" if square < triangle else "triangle"


def onset_index(x: np.ndarray, fs: float, share: float = 0.25) -> int | None:
    """Where the sound starts: the first moment its 1 ms envelope passes share of its peak."""
    env = envelope(x, fs, 1.0)
    top = float(env.max()) if len(env) else 0.0
    if top < 1e-5:
        return None
    return int(np.argmax(env >= share * top))


def rise(x: np.ndarray, fs: float) -> dict | None:
    """An attack's times in ms: 10 to 90 % of the peak, and from the first sound to the peak."""
    env = envelope(x, fs)
    p = int(np.argmax(env))
    top = float(env[p])
    if top < 1e-5 or p == 0:
        return None
    first = lambda share: int(np.argmax(env[:p + 1] >= share * top))      # noqa: E731
    return {"rise_10_90_ms": round((first(0.9) - first(0.1)) / fs * 1000, 2),
            "onset_to_peak_ms": round((p - first(0.02)) / fs * 1000, 2)}


def fall(x: np.ndarray, fs: float) -> dict | None:
    """A decay's times in ms from where the level leaves its top: to -20 dB, to -60 dB
    (the slope between -3 and -20 dB carried on), the time constant (to 1/e), and whether
    it is straight in dB ('exponential') or in amplitude ('linear'; then also where that
    line reaches zero)."""
    env = envelope(x, fs)
    top = float(env.max()) if len(env) else 0.0
    if top < 1e-5:
        return None
    start = int(np.flatnonzero(env >= 0.97 * top)[-1])
    amp = env[start:] / top
    db = 20 * np.log10(np.maximum(amp, 1e-9))
    t = np.arange(len(amp)) / fs
    under = lambda level: (int(np.argmax(db <= level)) if (db <= level).any() else None)      # noqa: E731
    a, b = under(-3.0), under(-20.0)
    if a is None or b is None or b - a < 8:
        return None
    slope = float(np.polyfit(t[a:b], db[a:b], 1)[0])
    line = np.polyfit(t[:b], amp[:b], 1)

    def r2(y: np.ndarray, fit: np.ndarray) -> float:
        rest = y - np.polyval(fit, t[:b])
        return 1 - float(np.sum(rest ** 2)) / max(float(np.sum((y - y.mean()) ** 2)), 1e-20)
    straight_db, straight_amp = r2(db[:b], np.polyfit(t[:b], db[:b], 1)), r2(amp[:b], line)
    shape = "exponential" if straight_db >= straight_amp else "linear"
    out = {"to_-20dB_ms": round(t[b] * 1000, 2), "to_-60dB_ms": round(-60 / slope * 1000, 2) if slope < 0 else None,
           "time_constant_ms": round(t[under(-8.686)] * 1000, 2), "shape": shape}
    if shape == "linear" and line[0] < 0:
        out["line_to_zero_ms"] = round(float(-1 / line[0]) * 1000, 2)      # the line's own length, top to zero
    return out


def decay_to_sustain(x: np.ndarray, fs: float) -> dict | None:
    """With a held note ending at the window's end: the sustain level against the peak
    (dB), and from the peak, the time for the level above sustain to fall 20 dB and the
    time to come within 1 dB of sustain (ms)."""
    env = envelope(x, fs)
    p = int(np.argmax(env))
    top = float(env[p])
    tail = env[-int(0.3 * fs):-int(0.01 * fs)]
    if top < 1e-5 or not len(tail):
        return None
    sus = float(np.median(tail))
    after = env[p:]
    low = after - sus <= 0.1 * (top - sus)
    near = after <= sus * 10 ** (1 / 20)
    return {"sustain_db": round(_db(sus / top), 2),
            "to_20dB_above_sustain_ms": round(int(np.argmax(low)) / fs * 1000, 2) if low.any() else None,
            "to_within_1dB_ms": round(int(np.argmax(near)) / fs * 1000, 2) if near.any() else None}


def rt60(x: np.ndarray, fs: float) -> float | None:
    """Reverberation time in seconds: the decay integrated backward from the end
    (Schroeder), a line fitted from -5 to -25 dB and carried to -60."""
    env = envelope(x, fs, 10.0)
    if not len(env) or env.max() < 1e-5:
        return None
    energy = np.square(x[int(np.argmax(env)):].astype(np.float64))
    left = np.cumsum(energy[::-1])[::-1]
    db = 10 * np.log10(left / left[0] + 1e-30)
    if not (db <= -25).any():
        return None
    a, b = int(np.argmax(db <= -5)), int(np.argmax(db <= -25))
    if b - a < 8:
        return None
    slope = float(np.polyfit(np.arange(a, b) / fs, db[a:b], 1)[0])
    return -60 / slope if slope < 0 else None


def echo_delay(x: np.ndarray, fs: float, min_samples: int = 4) -> float | None:
    """The delay in ms between a noise burst and its copy in the same channel: the lag of
    the autocorrelation's highest peak away from zero."""
    x = x - np.mean(x)
    if len(x) < 64 or _rms(x) < 1e-6:
        return None
    size = 1 << int(math.ceil(math.log2(2 * len(x))))
    ac = np.fft.irfft(np.abs(np.fft.rfft(x, size)) ** 2, size)[:len(x)]
    i = min_samples + int(np.argmax(ac[min_samples:]))
    return i / fs * 1000 if ac[i] > 0.2 * ac[0] else None


def echo_steps(x: np.ndarray, fs: float, spacing_ms: float, burst_s: float = BURST_S) -> dict | None:
    """The level of a burst and of each of its echoes spacing_ms apart (dB), the step from
    the dry burst to the first echo, and the middle step between later echoes."""
    start = onset_index(x, fs)
    if start is None:
        return None
    hop, width = spacing_ms / 1000 * fs, int(burst_s * fs)
    floor = _db(_rms(x[:max(start - int(0.005 * fs), 1)])) + 6 if start > int(0.01 * fs) else -120.0
    levels: list[float] = []
    k = 0
    while start + k * hop + width <= len(x):
        level = _db(_rms(x[int(start + k * hop):int(start + k * hop) + width]))
        if level < floor or (levels and level < levels[0] - 40):
            break
        levels.append(round(level, 2))
        k += 1
    if len(levels) < 2:
        return None
    steps = np.diff(levels)
    return {"levels_db": levels, "dry_to_first_db": round(float(steps[0]), 2),
            "step_db": round(float(np.median(steps[1:])), 2) if len(steps) > 1 else None}


def channel_lag(left: np.ndarray, right: np.ndarray, fs: float, max_lag_s: float = 0.05) -> int:
    """Samples the right channel lags the left (creaper's own cross-correlation)."""
    return analysis.align(left, right, fs, max_lag_s)


def gate_rate(x: np.ndarray, fs: float) -> float | None:
    """How often a tone switched on and off: the spacing of its rising edges, as Hz."""
    env = envelope(x, fs)
    lo, hi = np.percentile(env, 5), np.percentile(env, 95)
    if hi < 1e-5 or hi < 3 * lo:
        return None
    above = env > (lo + hi) / 2
    edges = np.flatnonzero(~above[:-1] & above[1:])
    return float((len(edges) - 1) / ((edges[-1] - edges[0]) / fs)) if len(edges) >= 2 else None


def response(x: np.ndarray, fs: float, per_octave: int = 6) -> tuple[np.ndarray, np.ndarray]:
    """The averaged spectrum of filtered white noise, in dB at points per_octave to the
    octave from 30 Hz: the filter's response, up to a constant."""
    f, power = signal.welch(x, fs, nperseg=min(8192, len(x)))
    top = min(20000.0, fs * 0.45)
    centres = 30.0 * 2 ** (np.arange(int(math.log2(top / 30.0) * per_octave) + 1) / per_octave)
    half = 2 ** (1 / (2 * per_octave))
    out = []
    for c in centres:
        inside = power[(f >= c / half) & (f < c * half)]
        out.append(float(inside.mean()) if len(inside) else float(np.interp(c, f, power)))
    return centres, 10 * np.log10(np.maximum(out, 1e-30))


def _band(f: np.ndarray, db: np.ndarray, lo: float, hi: float) -> float:
    return float(np.median(db[(f >= lo) & (f <= hi)]))


def filter_shape(f: np.ndarray, db: np.ndarray) -> tuple[str, dict]:
    """lowpass, highpass, bandpass, bell, low shelf, hi shelf or flat, from response(): by
    which end is lower, whether that end keeps falling (a pass filter) or levels off (a
    shelf), and whether a peak stands over both ends. A shelf here is named for a boost
    (a low shelf's low end is the higher one); the levels are in the detail."""
    top = float(f[-1])
    low, low2, high2, high = _band(f, db, 30, 60), _band(f, db, 60, 120), _band(f, db, top / 4, top / 2), _band(f, db, top / 2, top)
    i = int(np.argmax(db))
    detail = {"low_end_db": round(low, 1), "high_end_db": round(high, 1), "peak_hz": round(float(f[i]), 1),
              "peak_over_ends_db": round(float(db[i]) - max(low, high), 1)}
    if low - high > 6:
        return ("lowpass" if high2 - high > 3 else "low shelf"), detail
    if high - low > 6:
        return ("highpass" if low2 - low > 3 else "hi shelf"), detail
    if detail["peak_over_ends_db"] > 6:
        return ("bandpass" if low2 - low > 3 and high2 - high > 3 else "bell"), detail
    return "flat", detail


def corner_hz(f: np.ndarray, db: np.ndarray, side: str) -> float | None:
    """The -3 dB point of a lowpass or highpass response, against its passband's level."""
    top = float(f[-1])
    if side == "lowpass":
        ref, order = _band(f, db, 30, 110), range(len(f))
    else:
        ref, order = _band(f, db, top / 1.5, top), range(len(f) - 1, -1, -1)
    smooth = np.convolve(np.pad(db, 1, mode="edge"), np.ones(3) / 3, mode="valid")     # half an octave: noise is noisy
    order = list(order)
    for prev, i, after in zip(order, order[1:], order[2:] + [order[-1]]):
        if smooth[i] < ref - 3 and smooth[after] < ref - 3:        # and stays under: one low point is not the corner
            if smooth[prev] <= smooth[i]:
                return None
            part = (smooth[prev] - (ref - 3)) / (smooth[prev] - smooth[i])
            return float(f[prev] * (f[i] / f[prev]) ** min(max(part, 0.0), 1.0))
    return None


def slope_db_per_octave(f: np.ndarray, db: np.ndarray, corner: float, side: str) -> float | None:
    """How steeply the response falls two to three octaves past the corner (one to two
    when the recording's range ends sooner)."""
    for near, far in ((4, 8), (2, 4)):
        lo, hi = (corner * near, corner * far) if side == "lowpass" else (corner / far, corner / near)
        inside = (f >= lo) & (f <= hi)
        if lo >= f[0] and hi <= f[-1] and inside.sum() >= 3:
            return abs(float(np.polyfit(np.log2(f[inside]), db[inside], 1)[0]))
    return None


def bandpass_q(x: np.ndarray, fs: float) -> dict | None:
    """Centre, Q and bandwidth of noise through a resonant bandpass: the two-pole
    response 1 / (1 + Q^2 (f/f0 - f0/f)^2) fitted to the spectrum an octave either side."""
    f, power = signal.welch(x, fs, nperseg=min(8192, len(x)))
    ok = (f > 60) & (f < fs * 0.4)
    if not ok.any() or power[ok].max() <= 0:
        return None
    smooth = np.convolve(power, np.ones(9) / 9, mode="same")
    f0 = float(f[ok][np.argmax(smooth[ok])])
    sel = (f > f0 / 2) & (f < f0 * 2)
    fx, db = f[sel], 10 * np.log10(np.maximum(power[sel], 1e-30))
    best = (math.inf, f0, 1.0)
    for centre in f0 * np.linspace(0.92, 1.08, 17):
        ratio = (fx / centre - centre / fx) ** 2
        for q in np.geomspace(0.3, 120, 140):
            model = -10 * np.log10(1 + q * q * ratio)
            rest = db - model
            err = float(np.mean((rest - rest.mean()) ** 2))
            if err < best[0]:
                best = (err, float(centre), float(q))
    return {"centre_hz": round(best[1], 1), "q": round(best[2], 2), "bandwidth_hz": round(best[1] / best[2], 1)}


def resonance_peak_db(x: np.ndarray, fs: float) -> float | None:
    """How far a resonant lowpass's peak stands over its passband (40-200 Hz), in dB."""
    f, power = signal.welch(x, fs, nperseg=min(8192, len(x)))
    smooth = np.convolve(power, np.ones(5) / 5, mode="same")
    passband = (f >= 40) & (f <= 200)
    if not passband.any() or np.median(smooth[passband]) <= 0:
        return None
    return float(10 * np.log10(smooth[(f > 200) & (f < fs * 0.4)].max() / np.median(smooth[passband])))


def switch_gap(x: np.ndarray, fs: float) -> dict:
    """After a Program Change: the longest silence (40 dB under the window's loudest), and
    when sound came back after it."""
    env = envelope(x, fs, 5.0)
    top = float(env.max()) if len(env) else 0.0
    if top < 10 ** (SILENT_DBFS / 20):
        return {"gap_s": round(len(x) / fs, 3), "silent_throughout": True}
    quiet = np.concatenate([[0], (env < top * 0.01).astype(np.int8), [0]])
    edges = np.diff(quiet)
    starts, ends = np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)
    if not len(starts):
        return {"gap_s": 0.0, "sound_returns_at_s": 0.0}
    i = int(np.argmax(ends - starts))
    back = None if ends[i] >= len(env) else round(float(ends[i]) / fs, 3)
    return {"gap_s": round(float(ends[i] - starts[i]) / fs, 3), "starts_at_s": round(float(starts[i]) / fs, 3),
            "sound_returns_at_s": back}


def pitch_track(x: np.ndarray, fs: float, hi: float) -> tuple[np.ndarray, np.ndarray]:
    """A tone's pitch cycle by cycle: (times in s, Hz), from its upward zero crossings
    (placed between samples) after a low-pass at hi that leaves the fundamental. A classic
    waveform crosses zero upward once a cycle, so one reading per cycle."""
    if len(x) < 64 or _rms(x) < 1e-5:
        return np.zeros(0), np.zeros(0)
    y = signal.sosfiltfilt(signal.butter(4, min(hi, fs * 0.45), fs=fs, output="sos"), x - np.mean(x))
    i = np.flatnonzero((y[:-1] < 0) & (y[1:] >= 0))
    if len(i) < 3:
        return np.zeros(0), np.zeros(0)
    t = (i + y[i] / (y[i] - y[i + 1])) / fs
    return (t[:-1] + t[1:]) / 2, 1.0 / np.diff(t)


def glide(x: np.ndarray, fs: float, hi: float = 1000.0, ref: np.ndarray | None = None) -> dict | None:
    """A glide between two steady pitches: the window's first 100 ms and last 150 ms give
    the two; the times the pitch (in octaves) passes 10, 50 and 90 % of the way give the
    rest. glide_ms is the 10-90 % time over 0.8: the whole glide if it is a straight line
    in octaves. shape: 'linear' (the 50 % point halfway) or 'exponential' (a one-pole
    slew passes it a quarter of the way). ref: the same note with no slew, on the other
    jack: how long after the note the glide started."""
    t, hz = pitch_track(x, fs, hi)
    if len(t) < 8:
        return None
    f0, f1 = float(np.median(hz[t <= t[0] + 0.1])), float(np.median(hz[t >= t[-1] - 0.15]))
    span = math.log2(f1 / f0)
    if abs(span) < 0.25:
        return None
    share = np.log2(hz / f0) / span

    def when(level: float, share: np.ndarray = share, t: np.ndarray = t) -> float | None:
        k = np.flatnonzero(share >= level)
        if not len(k) or k[0] == 0:
            return None
        k = int(k[0])
        return float(t[k - 1] + (level - share[k - 1]) / (share[k] - share[k - 1]) * (t[k] - t[k - 1]))
    t10, t50, t90 = when(0.1), when(0.5), when(0.9)
    if t10 is None or t50 is None or t90 is None or t90 <= t10:
        return None
    whole = (t90 - t10) / 0.8
    out = {"glide_ms": round(whole * 1000, 2), "rise_10_90_ms": round((t90 - t10) * 1000, 2), "from_hz": round(f0, 2),
           "to_hz": round(f1, 2), "octaves": round(span, 3),
           "shape": "linear" if (t50 - t10) / (t90 - t10) > 0.38 else "exponential"}
    if ref is not None:
        rt, rhz = pitch_track(ref, fs, hi)
        if len(rt) >= 8:
            r0, r1 = float(np.median(rhz[rt <= rt[0] + 0.1])), float(np.median(rhz[rt >= rt[-1] - 0.15]))
            if abs(math.log2(r1 / r0)) >= 0.25:
                step = when(0.5, np.log2(rhz / r0) / math.log2(r1 / r0), rt)
                if step is not None:
                    out["starts_after_note_ms"] = round((t10 - 0.1 * whole - step) * 1000, 2)
    return out


def fm_index(x: np.ndarray, fs: float, carrier_hz: float, ratio: float, sidebands: int = 8) -> dict | None:
    """The index of a sine frequency-modulated by a sine at ratio times its frequency, in
    zoia_fm's units (the peak swing over the carrier's frequency: beta x ratio). Each
    component's level is read where it should be (|1 + k ratio| x carrier, folded about
    0 Hz) and Bessel levels |J_k(beta)| fitted to them. A ratio that is not a whole
    number keeps every component apart. None when no tone stands out."""
    from scipy.special import jv
    if len(x) < 1024 or _rms(x) < 1e-7:
        return None
    f, spec = _spectrum(x, fs)
    step = f[1] - f[0]
    ks, levels, found = [], [], {}
    for k in range(-sidebands, sidebands + 1):
        hz = abs(1 + k * ratio) * carrier_hz
        if not 20 <= hz <= 0.45 * fs:
            continue
        lo, hi = int(hz * 0.985 / step), int(hz * 1.015 / step) + 1
        i = lo + int(np.argmax(spec[lo:hi + 1]))
        ks.append(k)
        levels.append(float(spec[i]))
        found[k] = i * step
    a = np.array(levels)
    if a.max() < 30 * float(np.median(spec)):              # 30 dB over the spectrum's middle: a tone, not noise
        return None
    a = a / a.max()
    betas = np.geomspace(0.01, 12.0, 2400)
    bessel = np.abs(jv(np.array(ks)[:, None], betas[None, :]))
    fit = a @ bessel
    i = int(np.argmin(a @ a - fit ** 2 / np.sum(bessel ** 2, axis=0)))
    model = bessel[:, i] * fit[i] / float(np.sum(bessel[:, i] ** 2))
    heard = (a > 10 ** (-50 / 20)) & (model > 1e-9)
    error = float(np.sqrt(np.mean((20 * np.log10(a[heard] / model[heard])) ** 2))) if heard.any() else None
    level = dict(zip(ks, a))
    out = {"index": float(betas[i] * ratio), "beta": float(betas[i]), "fit_error_db": error,
           "carrier_hz": found.get(0)}
    if level.get(1) and level.get(-1):
        out["upper_over_lower_db"] = _db(level[1] / level[-1])       # 0 for linear FM; tilted for exponential
    return out


def ring_time(x: np.ndarray, fs: float) -> dict | None:
    """A resonance ringing on after its input stops: the time to fall 60 dB in seconds,
    from a line fitted to the level in dB between the last moments it stands 25 dB and
    45 dB under its top (the lower one at least 10 dB over the window's floor, the upper
    20 dB over that and no higher than -10 dB). Last moments, and well under the top: noise
    that drives a resonance can leave it in a dip when it stops, so the ring may start
    some way under the top, and the steady part before the stop can dip below the start
    of the decay; the decay itself only falls. The sound is first narrowed
    to a quarter of an octave either side of its strongest tone, so what stops at once (a
    low-pass's pass band) does not set the top. Also its pitch and the Q that ring gives
    (pi f T60 / ln 1000). None when it does not fall far enough to time."""
    centre = pitch_hz(x, fs, 30.0, 0.4 * fs)
    if centre is None:
        return None
    x = signal.sosfiltfilt(signal.butter(2, [centre / 1.2, centre * 1.2], btype="band", fs=fs, output="sos"), x)
    env = envelope(x, fs, 5.0)
    top = float(env.max()) if len(env) else 0.0
    if top < 1e-7:
        return None
    db = 20 * np.log10(np.maximum(env / top, 1e-12))
    floor = float(np.median(db[-max(int(0.05 * fs), 1):]))
    low = max(-45.0, floor + 10.0)
    if low > -20.0:
        return None
    a, b = int(np.flatnonzero(db >= min(-10.0, low + 20.0))[-1]), int(np.flatnonzero(db >= low)[-1])
    if b - a < 16:
        return None
    t = np.arange(len(db)) / fs
    slope = float(np.polyfit(t[a:b], db[a:b], 1)[0])
    if slope >= 0:
        return None
    out = {"ring_s": -60.0 / slope, "fell_db": -floor}
    hz = pitch_hz(x[a:b], fs, 30.0, 0.45 * fs)
    if hz:
        out.update(centre_hz=hz, q=math.pi * hz * out["ring_s"] / math.log(1000))
    return out


def dies_away(x: np.ndarray, fs: float) -> tuple[str | None, dict]:
    """Whether a sound dies once its input stops: 'stable' (its last 50 ms are 20 dB or
    more under its top), 'rings on' (they are not: a filter that oscillates by itself),
    'clipped' (it reaches full scale). None for silence."""
    env = envelope(x, fs, 5.0)
    top = float(env.max()) if len(env) else 0.0
    if top < 1e-7:
        return None, {}
    end = _db(float(np.median(env[-max(int(0.05 * fs), 1):])) / top)
    detail = {"fell_db": round(-end, 1), "peak_db": round(_db(np.max(np.abs(x))), 1)}
    if np.max(np.abs(x)) >= 0.999:
        return "clipped", detail
    return ("stable" if end <= -20.0 else "rings on"), detail


def bandpass_level(bp: np.ndarray, lp: np.ndarray, fs: float, centre_hz: float, q: float) -> dict | None:
    """Noise through one filter's band-pass and low-pass: the band-pass's power against the
    input's, in dB, the input read from the low-pass's pass band (60-150 Hz, gain 1 a
    decade under the centre) as white noise up to half the pedal's rate. Gain Q at the
    centre gives 10 log10(Q pi f0 / 48000); gain 1, the same less 20 log10(Q). Also the
    centre's gain itself, if the Q is as set, and the band-pass against the low-pass
    within a third of an octave of the centre (0 dB when both have gain Q there; the
    same noise drives both, so this one hardly varies from one take to the next)."""
    if _rms(bp) < 1e-9 or _rms(lp) < 1e-9:
        return None
    f, power = signal.welch(lp, fs, nperseg=min(8192, len(lp)))
    band = (f >= 60) & (f <= 150)
    if not band.any():
        return None
    density = float(np.mean(power[band]))
    if density <= 0:
        return None
    out_power = float(np.mean(np.square(bp)))
    _, bp_power = signal.welch(bp, fs, nperseg=min(8192, len(bp)))
    near = (f >= centre_hz / 1.26) & (f <= centre_hz * 1.26)
    out = {"over_input_db": 10 * math.log10(out_power / (density * PEDAL_FS / 2)),
           "centre_gain_db": 10 * math.log10(out_power / (density * math.pi * centre_hz / (2 * q))),
           "input_dbfs": 10 * math.log10(density * PEDAL_FS / 2)}
    if near.any() and power[near].sum() > 0 and bp_power[near].sum() > 0:
        out["over_low_pass_at_centre_db"] = 10 * math.log10(float(bp_power[near].sum()) / float(power[near].sum()))
    return out


# what each kind of measure reads from its window: (value, detail). L and R are the window's two channels.

def _m_pitch(x, _o, fs, m):
    return pitch_hz(x, fs, m.get("lo", 30.0), m.get("hi", 5000.0)), {"rms_db": round(_db(_rms(x)), 2)}


def _m_wave(x, _o, fs, m):
    f0 = pitch_hz(x, fs, m["f0"] / 1.5, m["f0"] * 1.5)
    if f0 is None:
        return None, {}
    levels = harmonics(x, fs, f0)
    return wave_class(levels), {"harmonics_db": levels, "rms_db": round(_db(_rms(x)), 2)}


def _m_level(x, _o, fs, m):
    return _db(_rms(x)), {"peak_db": round(_db(np.max(np.abs(x))), 2), "rms_db": round(_db(_rms(x)), 2)}


def _m_balance(left, right, fs, m):
    return _db(_rms(left)) - _db(_rms(right)), {"left_db": round(_db(_rms(left)), 2), "right_db": round(_db(_rms(right)), 2)}


def _m_switch(x, _o, fs, m):
    gap = switch_gap(x, fs)
    return gap["gap_s"], gap


def _m_lag(left, right, fs, m):
    if _rms(left) < 1e-5 or _rms(right) < 1e-5:
        return None, {}
    lag = channel_lag(left, right, fs)
    return float(lag), {"ms": round(lag / fs * 1000, 3), "per_module_samples": round(lag / m.get("per", 1), 2),
                        "per_module_ms": round(lag / m.get("per", 1) / fs * 1000, 3), "sample_rate": int(fs)}


def _m_onsets(x, _o, fs, m):
    env = envelope(x, fs, 1.0)
    top = float(env.max())
    if top < 1e-5:
        return None, {}
    late = []
    for at in m["notes"]:
        a = max(int((at - LEAD_S) * fs), 0)
        seg = env[a:int((at + 0.3) * fs)]
        if len(seg) and seg.max() >= 0.25 * top:
            late.append((a + int(np.argmax(seg >= 0.25 * top))) / fs - at)
    if not late:
        return None, {}
    return float(np.mean(late) * 1000), {"each_ms": [round(v * 1000, 2) for v in late],
                                         "spread_ms": round((max(late) - min(late)) * 1000, 2), "heard": len(late)}


def _m_decay(x, _o, fs, m):
    found = fall(x, fs)
    return ({k: v for k, v in found.items() if k != "shape" and v is not None}, {"shape": found["shape"]}) if found else (None, {})


def _m_decay_shape(x, _o, fs, m):
    found = fall(x, fs)
    return (found["shape"], found) if found else (None, {})


def _m_attack(x, _o, fs, m):
    return rise(x, fs), {}


def _m_decay_to_sustain(x, _o, fs, m):
    found = decay_to_sustain(x, fs)
    if not found:
        return None, {}
    return {k: v for k, v in found.items() if k != "sustain_db" and v is not None}, {"sustain_db": found["sustain_db"]}


def _m_sustain(x, _o, fs, m):
    found = decay_to_sustain(x, fs)
    return (found["sustain_db"], {}) if found else (None, {})


def _m_rate(x, _o, fs, m):
    return gate_rate(x, fs), {}


def _m_corner(x, _o, fs, m):
    f, db = response(x, fs)
    return corner_hz(f, db, m["side"]), {}


def _m_slope(x, _o, fs, m):
    f, db = response(x, fs)
    corner = corner_hz(f, db, m["side"])
    return (slope_db_per_octave(f, db, corner, m["side"]), {"corner_hz": round(corner, 1)}) if corner else (None, {})


def _m_shape(x, _o, fs, m):
    if _rms(x) < 1e-6:
        return None, {}
    return filter_shape(*response(x, fs))


def _m_q(x, _o, fs, m):
    found = bandpass_q(x, fs)
    return (found["q"], found) if found else (None, {})


def _m_peak_db(x, _o, fs, m):
    return resonance_peak_db(x, fs), {}


def _m_delay(x, _o, fs, m):
    return echo_delay(x, fs), {}


def _m_echo_step(x, _o, fs, m):
    spacing = echo_delay(x, fs) or m["spacing_ms"]
    found = echo_steps(x, fs, spacing)
    return (found["step_db"], {**found, "spacing_ms": round(spacing, 2)}) if found else (None, {})


def _m_rt60(x, _o, fs, m):
    return rt60(x, fs), {}


def _m_direct_tail(x, _o, fs, m):
    start = onset_index(x, fs)
    if start is None:
        return None, {}
    cut = start + int(0.05 * fs)
    direct, tail = float(np.sum(np.square(x[start:cut]))), float(np.sum(np.square(x[cut:])))
    return 10 * math.log10(max(tail, 1e-20) / max(direct, 1e-20)), {}


def _m_onset_gap(left, right, fs, m):
    a, b = onset_index(left, fs), onset_index(right, fs)
    return ((a - b) / fs * 1000, {}) if a is not None and b is not None else (None, {})


def _m_interval(left, right, fs, m):
    a, b = pitch_hz(left, fs, 50, 2000), pitch_hz(right, fs, 50, 4000)
    return (12 * math.log2(b / a), {"left_hz": round(a, 2), "right_hz": round(b, 2)}) if a and b else (None, {})


def _m_glide(x, other, fs, m):
    found = glide(x, fs, m.get("hi", 1000.0), other)
    return (found["glide_ms"], {k: v for k, v in found.items() if k != "glide_ms"}) if found else (None, {})


def _m_fm_index(x, _o, fs, m):
    found = fm_index(x, fs, m["carrier"], m["ratio"])
    return (found["index"], {k: v for k, v in found.items() if k != "index"}) if found else (None, {})


def _m_bp_gain(left, right, fs, m):
    found = bandpass_level(left, right, fs, m["centre"], m["q"])
    return (found["over_input_db"], {k: v for k, v in found.items() if k != "over_input_db"}) if found else (None, {})


def _m_ring(x, _o, fs, m):
    found = ring_time(x, fs)
    return (found["ring_s"], {k: v for k, v in found.items() if k != "ring_s"}) if found else (None, {})


def _m_ring_q(x, _o, fs, m):
    found = ring_time(x, fs)
    return (found["q"], {k: v for k, v in found.items() if k != "q"}) if found and "q" in found else (None, {})


def _m_stable(x, _o, fs, m):
    return dies_away(x, fs)


def _m_sound(left, right, fs, m):
    both = np.stack([left, right], axis=1)
    peak = float(np.max(np.abs(both))) if both.size else 0.0
    detail = {"peak_db": round(_db(peak), 1)}
    if peak < 10 ** (SILENT_DBFS / 20):
        return "silent", detail
    if peak >= 0.999 or analysis.clipped_runs(both):
        return "clipped", detail
    return "sound", detail


_MEASURES: dict[str, Callable] = {
    "pitch": _m_pitch, "wave": _m_wave, "level": _m_level, "balance": _m_balance, "switch": _m_switch, "lag": _m_lag,
    "onsets": _m_onsets, "decay": _m_decay, "decay_shape": _m_decay_shape, "attack": _m_attack,
    "decay_to_sustain": _m_decay_to_sustain, "sustain": _m_sustain, "rate": _m_rate, "corner": _m_corner, "slope": _m_slope,
    "shape": _m_shape, "q": _m_q, "peak_db": _m_peak_db, "delay": _m_delay, "echo_step": _m_echo_step, "rt60": _m_rt60,
    "direct_tail": _m_direct_tail, "onset_gap": _m_onset_gap, "interval": _m_interval, "glide": _m_glide, "sound": _m_sound,
    "fm_index": _m_fm_index, "bp_gain": _m_bp_gain, "ring": _m_ring, "ring_q": _m_ring_q, "stable": _m_stable,
}


def agrees(predicted: Any, measured: Any, tol: dict | None) -> bool | None:
    """Whether a measured value is the predicted one within its tolerance: cents, pct (with
    an absolute floor 'abs'), db or exact ('same'). None: nothing to compare."""
    if predicted is None or measured is None or not tol:
        return None
    if tol.get("same"):
        return predicted == measured
    if "cents" in tol:
        return measured > 0 and predicted > 0 and abs(1200 * math.log2(measured / predicted)) <= tol["cents"]
    if "db" in tol:
        return abs(measured - predicted) <= tol["db"]
    return abs(measured - predicted) <= max(abs(predicted) * tol.get("pct", 0) / 100.0, tol.get("abs", 0.0))


def _reading(m: dict, value: float) -> str | None:
    """Which of a measure's named outcomes the value is, if any."""
    for target, meaning in m.get("reads") or []:
        if "read_tol" in m:
            hit = abs(value - target) <= m["read_tol"]
        elif "read_tol_pct" in m:
            hit = abs(value - target) <= abs(target) * m["read_tol_pct"] / 100.0
        else:
            hit = bool(agrees(target, value, m.get("tol") or T_PITCH))
        if hit:
            return meaning
    return "none of the expected outcomes" if m.get("reads") else None


def _rounded(value: Any) -> Any:
    if isinstance(value, float):
        return round(value, 3)
    if isinstance(value, dict):
        return {k: _rounded(v) for k, v in value.items()}
    return value


def analyze(audio: np.ndarray, fs: float, manifest: dict, offset_s: float = 0.0, smoke: bool = False) -> dict:
    """The table of predicted against measured for a printed pass. audio: the recording,
    two channels (left jack first); offset_s: where the pass's time 0 lies in it. Works
    from times inside the recording: every note's window finds its own onset, and P05's
    bursts give the note-to-sound delay, so the latency stored for the device is not
    relied on. Returns the rows, the probes that disagree, whether the stop rule is met,
    and proposals for the catalogue."""
    audio = np.asarray(audio, dtype=np.float64)
    if audio.ndim != 2 or audio.shape[1] < 2:
        raise ProbeError("the recording has one channel: the probes use the two jacks as two measuring channels, so "
                         "record the ZOIA in stereo (left jack on the first input)")
    line = timeline(manifest, smoke)
    rows: list[dict] = []
    by_key: dict[str, dict] = {}
    for p in line["probes"]:
        for m in p["measures"]:
            a, b = int(round((offset_s + p["start_s"] + m["t0"]) * fs)), int(round((offset_s + p["start_s"] + m["t1"]) * fs))
            row: dict[str, Any] = {"probe": p["key"], "fact": m["fact"], "channel": m["ch"], "predicted": m["predicted"],
                                   "measured": None, "unit": m["unit"], "ok": None, "fixes": m["fixes"]}
            for extra in ("curve", "knob", "option", "fm_db", "fm_note"):
                if extra in m:
                    row[extra] = m[extra]
            rows.append(row)
            by_key[f"{p['key']}/{m['fact']}"] = row
            if a < 0 or b > len(audio) or b - a < 64:
                row["problem"] = "the recording does not cover this window (is offset_s right, and was the whole pass printed?)"
                continue
            left, right = audio[a:b, 0], audio[a:b, 1]
            first, other = (right, left) if m["ch"] == "R" else (left, right)
            try:
                value, detail = _MEASURES[m["kind"]](first, other, fs, m)
            except (ValueError, IndexError, FloatingPointError, np.linalg.LinAlgError) as e:
                row["problem"] = f"could not be measured: {e}"
                continue
            row["measured"], predicted = _rounded(value), m["predicted"]
            if detail:
                row["detail"] = _rounded(detail)
            if m.get("same_as"):
                ref = by_key.get(m["same_as"]) or {}
                predicted = (ref.get("detail") or {}).get(m["same_field"]) if m.get("same_field") else ref.get("measured")
                row["predicted"], row["predicted_from"] = predicted, m["same_as"]
            if value is None:
                row["problem"] = "nothing to measure in this window (silence, or no clear edge)"
                if predicted is not None:
                    row["ok"] = False
                continue
            if isinstance(value, dict):                      # several candidate times: which one is the knob's
                row["matches"] = [k for k, v in value.items() if agrees(predicted, v, m["tol"])]
                row["ok"] = bool(row["matches"]) if predicted is not None else None
            else:
                row["ok"] = agrees(predicted, value, m["tol"])
            read_value = value
            if m.get("ratio_to") and isinstance(value, float):
                ref = (by_key.get(m["ratio_to"]) or {}).get("measured")
                if isinstance(ref, (int, float)) and ref:
                    row["ratio"], read_value = round(value / ref, 4), value / ref
                else:
                    read_value = None
            if m.get("reads") and isinstance(read_value, (int, float)):
                row["reading"] = _reading(m, float(read_value))

    out: dict[str, Any] = {"pass": "smoke" if smoke else "full", "rows": rows, "sample_rate": int(fs)}
    wrong: dict[str, int] = {}
    for row in rows:
        if row["ok"] is False:
            wrong[row["probe"]] = wrong.get(row["probe"], 0) + 1
    probes = [p["key"] for p in line["probes"]]
    out["probes_disagreeing"] = [k for k in probes if k in wrong]
    out["agree"] = sum(1 for r in rows if r["ok"]), sum(1 for r in rows if r["ok"] is not None)
    out["agree"] = {"facts_agreeing": out["agree"][0], "facts_compared": out["agree"][1],
                    "facts_only_read": sum(1 for r in rows if r["ok"] is None and r["measured"] is not None),
                    "not_measured": sum(1 for r in rows if r["measured"] is None)}
    if smoke:
        returns = [(r.get("detail") or {}).get("sound_returns_at_s") for r, p in
                   ((by_key[f"{p['key']}/switch"], p) for p in line["probes"] if p["key"] != "END") if p["drone"]]
        slowest = max((v for v in returns if v), default=None)
        out["slowest_switch_s"] = slowest
        out["settle_s"] = max(SETTLE_S, round(slowest + 0.3, 1)) if slowest else SETTLE_S
        out["go"] = not wrong
        out["next"] = ("every slot sounds, nothing clips and the pedal still answers: print the full pass" if not wrong else
                       f"stop: {', '.join(out['probes_disagreeing'])} failed the smoke pass. Look at those rows before the full pass")
        return out
    sync = by_key.get("P05/note to sound") or {}
    if isinstance(sync.get("measured"), float):
        out["note_to_sound_ms"] = sync["measured"]
        if not -5 <= sync["measured"] <= 150:
            out["warning"] = (f"P05's bursts sound {sync['measured']:.0f} ms from their notes: the windows may be off. "
                              f"Give offset_s={offset_s + sync['measured'] / 1000:.3f} and analyse again")
    out["stop"] = len(wrong) > STOP_SHARE * len(probes)
    out["next"] = ((f"{len(wrong)} of {len(probes)} probes disagree with the catalogue, more than a quarter: stop and read "
                    f"the files before designing anything") if out["stop"] else
                   "under a quarter of the probes disagree: go on; the proposals are hand edits to review after the session")
    out["proposals"] = proposals(rows)
    return out


def proposals(rows: list[dict]) -> dict:
    """What the measured table says about the catalogue, as edits to review by hand: each
    option's byte order as heard, each curve's measured points beside its predictions,
    the named outcomes, and the facts that disagree."""
    options: dict[tuple[str, str], dict[int, set]] = {}
    curves: dict[str, list[dict]] = {}
    readings, differs, confirmed = [], [], []
    for r in rows:
        if "option" in r and isinstance(r["measured"], str):
            module, option, byte = r["option"]
            options.setdefault((module, option), {}).setdefault(byte, set()).add(r["measured"])
        if "curve" in r and r["measured"] is not None:
            curves.setdefault(r["curve"], []).append({"knob": r["knob"], "predicted": r["predicted"], "measured": r["measured"],
                                                      **({"matches": r["matches"]} if "matches" in r else {}), "ok": r["ok"]})
        if r.get("reading"):
            readings.append({"probe": r["probe"], "fact": r["fact"], "reading": r["reading"], "measured": r.get("ratio", r["measured"])})
        if r["ok"] is False:
            differs.append({"probe": r["probe"], "fact": r["fact"], "catalogue": r["fixes"], "predicted": r["predicted"],
                            "measured": r["measured"], "unit": r["unit"]})
        elif r["ok"]:
            confirmed.append(f"{r['probe']} {r['fact']}: {r['fixes']}")
    orders = []
    for (module, option), heard in sorted(options.items()):
        now = next(o.values for o in zm.module_type(module).options if o.name == option)
        measured = {str(b): (sorted(v)[0] if len(v) == 1 else f"unclear ({', '.join(sorted(v))})") for b, v in sorted(heard.items())}
        same = all(b < len(now) and v == {now[b]} for b, v in heard.items())
        orders.append({"option": f"{module}.{option}", "catalogue": list(now), "measured_by_byte": measured,
                       "edit": ("confirmed for these bytes: mark the option verified" if same else
                                "reorder the option's values to the measured order")})
    return {"option_orders": orders, "curve_points": {k: sorted(v, key=lambda p: p["knob"]) for k, v in sorted(curves.items())},
            "readings": readings, "differs": differs, "confirmed": confirmed, "fm_index": _fm_summary(rows)}


def _fm_summary(rows: list[dict]) -> dict:
    """P23 as one fact per note: the pedal's index over the twin's (the factor zoia_fm's
    indexes are off by), and how many dB of connection double the index (6.02 if the FM
    input is linear); then whether the factor holds two octaves up."""
    points: dict[str, list[tuple[float, float, float]]] = {}
    for r in rows:
        if "fm_db" in r and isinstance(r["measured"], (int, float)) and r["measured"] > 0 and r["predicted"]:
            points.setdefault(r["fm_note"], []).append((r["fm_db"], r["predicted"], float(r["measured"])))
    if not points:
        return {}
    notes = {}
    for note, pts in points.items():
        db = np.array([p[0] for p in pts])
        over = np.array([p[2] / p[1] for p in pts])
        row: dict[str, Any] = {"over_twin": round(float(np.exp(np.mean(np.log(over)))), 3),
                               "points": [{"db": d, "predicted": round(p, 3), "measured": round(m, 3)} for d, p, m in pts]}
        if len(pts) >= 2:
            slope = float(np.polyfit(db, np.log2([p[2] for p in pts]), 1)[0])
            row["db_per_doubling"] = round(1 / slope, 2) if slope > 0 else None
        notes[note] = row
    out: dict[str, Any] = {"by_note": notes, "twin_assumes": {"over_twin": 1.0, "db_per_doubling": 6.02}}
    if len(notes) == 2:
        low, high = (notes[k]["over_twin"] for k in sorted(notes, key=lambda n: zd.note_number(n)))
        out["high_over_low"] = round(high / low, 3)
    factor = notes[min(notes, key=lambda n: zd.note_number(n))]["over_twin"]
    out["edit"] = (f"zoia_fm: the pedal's index is {factor:g} x the twin's: turn each connection into fm_in "
                   f"{-_db(factor):+.1f} dB (and the twin's FM to match)" if abs(math.log(factor)) > math.log(1.1)
                   else "zoia_fm's index scale holds (within 10 %)")
    return out
