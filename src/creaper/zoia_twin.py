"""A software twin of the ZOIA: plays a compiled patch (a zoia.Patch) in numpy, so a
design can be rendered and measured before it has been on the pedal, and compared with
the pedal's recording afterwards.

It reads what the file says, not the description it was compiled from: module types,
option bytes, stored knob values and connections, with the catalogue (zoia_modules) for
what each block is and how a knob maps to Hz, ms and dB. The rules it follows:

- Audio at 48 kHz, CV once per 64-sample block (750 Hz), as on the pedal.
- A CV into a knob adds to the knob's position (each connection times its strength, an
  amplitude: 10000 = 0 dB = x1) and the sum is held to the knob's range.
- Pitch is 0.1 of a knob per octave from A0 (27.5 Hz).
- Modules run in signal order; a feedback connection reads the block before.

    audio, report = render(patch, notes=[("A3", 100, 0.0, 0.5)], cc_snapshot={20: 64})
    audio, report, voice = render_voice("acid bass", [("C2", 100, 0.0, 0.3)])
    audio, report = render(fx_patch, audio_in=dry)     # an effect: dry plays into its Audio Input

audio is (samples, 2) at 48 kHz, the shape analysis.py and soundfile take
(soundfile.write(path, audio, zoia_twin.FS)). The report names every module the twin
doesn't model (and whether it passed audio through or gave silence), the crude models,
and every guess the result rests on: nothing here has been compared with a pedal yet.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

import numpy as np
from scipy.signal import lfilter

from . import zoia
from . import zoia_modules as zm

FS = 48000
BLOCK = 64                               # the pedal's buffer: one CV value per block
BLOCK_MS = BLOCK / FS * 1000.0
ZERO = np.zeros(BLOCK)                   # shared silence: never written to
_IDX = np.arange(BLOCK, dtype=float)
_RAMP = (np.arange(BLOCK) + 1.0) / BLOCK  # a gain's glide across one block
_TIME60 = zm.CURVES["time60"].from_knob
_RATE40 = zm.CURVES["rate40"].from_knob

GENERAL_ASSUMPTIONS = (
    "CV is one value per 64-sample block (750 Hz); MIDI notes and CCs land on the next block",
    "modules run in signal order with no latency of their own (the pedal adds about one block per module in series)",
    "nothing clips between modules: outputs that passed full scale are listed in over_full_scale",
)


def _amp(db: float) -> float:
    return 10.0 ** (db / 20.0)


def _db(amp: float) -> float | None:
    return round(20.0 * math.log10(amp), 2) if amp > 0 else None


# ------------------------------------------------------------------------- the report

@dataclass
class TwinReport:
    """What a render did and what it rests on. unsupported: modules with no model (each
    says whether it passed audio through or gave silence). crude: modules with a
    simple stand-in. assumptions: the guesses behind the modelled ones."""
    seconds: float = 0.0
    sample_rate: int = FS
    block: int = BLOCK
    modules: int = 0
    unsupported: list[dict] = field(default_factory=list)
    crude: list[dict] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    feedback: list[str] = field(default_factory=list)          # connections read one block late
    ignored: list[str] = field(default_factory=list)           # things in the file the twin left out
    peak_dbfs: float | None = None                             # of the output, before the converter's limit
    clipped_samples: int = 0
    over_full_scale: list[dict] = field(default_factory=list)  # modules whose output passed full scale
    cpu_seconds: float = 0.0
    traces: dict[str, np.ndarray] = field(default_factory=dict)  # probes: one value per block

    def as_dict(self) -> dict:
        out: dict[str, Any] = {"seconds": round(self.seconds, 3), "sample_rate": self.sample_rate, "modules": self.modules,
                               "peak_dbfs": self.peak_dbfs, "clipped_samples": self.clipped_samples,
                               "assumptions": self.assumptions, "render_seconds": round(self.cpu_seconds, 2)}
        for key in ("unsupported", "crude", "feedback", "ignored", "over_full_scale"):
            if getattr(self, key):
                out[key] = getattr(self, key)
        return out


# ---------------------------------------------------------------------- module models

class _Node:
    """One module of the patch. Inputs, outputs and knobs go by the catalogue's block
    names. step() runs one block: it reads cv() and audio() and sets self.out."""
    crude: str | None = None            # a simple stand-in: what it is
    assume: tuple[str, ...] = ()        # the guesses this model rests on
    supported = True

    def __init__(self, twin: "_Twin", index: int, module: zoia.Module, mt: zm.ModuleType | None):
        self.twin, self.index, self.module, self.mt = twin, index, module, mt
        self.opts = tuple(module.options) + (0,) * (8 - len(module.options))
        self.label = module.name or f"{module.type_name} {index}"
        blocks = mt.blocks(self.opts) if mt else []
        self.blocks = {b.name: b for b in blocks}
        self.by_id = {b.id: b for b in blocks}
        params = [b for b in blocks if b.kind == "param"]
        self.knob = {b.name: b.default for b in params}
        if len(module.params) == len(params):
            self.knob = {b.name: v / zoia.PARAM_MAX for b, v in zip(params, module.params)}
        elif mt:
            twin.report.ignored.append(f"{self.label}: the file has {len(module.params)} knob values and the catalogue "
                                       f"expects {len(params)}: the catalogue's defaults were used")
        self.ins: dict[str, list[tuple[_Node, str, float, bool]]] = {}
        self.out: dict[str, Any] = {b.name: (ZERO if b.kind == "audio_out" else 0.0)
                                    for b in blocks if b.kind in ("audio_out", "cv_out")}
        self.audio_outs = [b.name for b in blocks if b.kind == "audio_out"]
        self.peak = 0.0
        self.setup()

    def setup(self) -> None:
        pass

    def step(self) -> None:
        pass

    def cv(self, name: str, lo: float = 0.0, hi: float = 1.0) -> float:
        """A knob's position this block: the stored value plus every CV into it, held to lo..hi."""
        v = self.knob.get(name, 0.0)
        for node, block, amp, is_audio in self.ins.get(name, ()):
            x = node.out[block]
            v += amp * (float(x[-1]) if is_audio else x)
        return lo if v < lo else hi if v > hi else v

    def audio(self, name: str) -> np.ndarray | None:
        """The sum of the connections into an audio input, or None when nothing is connected."""
        total = None
        for node, block, amp, is_audio in self.ins.get(name, ()):
            x = node.out[block]
            if x is ZERO:
                continue
            x = x * amp if is_audio else np.full(BLOCK, x * amp)
            total = x if total is None else total + x
        return total

    def has(self, name: str) -> bool:
        return name in self.blocks


class _Unknown(_Node):
    """A type the catalogue doesn't have: its blocks are unknown, so it gives silence."""
    supported = False
    does = "silence"

    def setup(self) -> None:
        self.out = _Silence()


class _Silence(dict):
    def __missing__(self, key):
        return ZERO


class _Pass(_Node):
    """A catalogue type with no model here: audio goes through unchanged (left to left,
    right to right), a CV tool passes its input, anything else gives 0."""
    supported = False

    def setup(self) -> None:
        self.routes: list[tuple[str, str]] = []
        ins = [b.name for b in self.blocks.values() if b.kind == "audio_in"]
        for out in self.audio_outs:
            want = ("in_r", "in_l", "in", "in_1") if out.endswith("_r") else ("in_l", "in", "in_1")
            src = next((n for n in want if n in ins), None)
            if src:
                self.routes.append((src, out))
        self.cv_pass = "cv_in" in self.blocks and "cv_out" in self.out
        self.does = ("passes audio through" if self.routes else "passes its CV input through" if self.cv_pass
                     else "silence" if self.audio_outs else "sends 0")

    def step(self) -> None:
        for src, out in self.routes:
            x = self.audio(src)
            self.out[out] = ZERO if x is None else x
        if self.cv_pass:
            self.out["cv_out"] = self.cv("cv_in", -1.0, 1.0)


class _Keys(_Node):
    assume = ("MIDI Notes In: a new note takes a free output (the one idle longest), else steals by the priority "
              "option (newest: the oldest note is taken; oldest: the new note is dropped; highest/lowest: the "
              "note at the other end is taken); an output keeps its note CV after the key is released",
              "MIDI Notes In: a note that takes an output whose gate is high drops the gate for one block, so "
              "envelopes restart (legato is not modelled); greedy sends the newest note to every output")

    def setup(self) -> None:
        o = self.opts
        self.channel, self.n, self.priority, self.greedy = o[0] + 1, o[1] + 1, o[2], bool(o[3])
        self.low, self.high = o[5], 127 - o[6]
        self.voices = [{"note": None, "held": False, "cv": 0.0, "vel": 0.0, "t": -1, "wait": False, "fresh": False,
                        "gate": False} for _ in range(self.n)]
        self.clock = 0
        self.rr = 0
        self.stack: list[tuple[int, int]] = []       # greedy: the keys held, oldest first

    def _take(self, v: dict, note: int, vel: int, retrigger: bool = True) -> None:
        self.clock += 1
        v.update(note=note, cv=(note - 21) / 120.0, vel=vel / 127.0, held=True, t=self.clock)
        if retrigger:
            v.update(wait=v["gate"], fresh=True)

    def _on(self, note: int, vel: int) -> None:
        if self.greedy:
            self.stack.append((note, vel))
            for v in self.voices:
                self._take(v, note, vel)
            return
        free = [v for v in self.voices if not v["held"]]
        if self.priority == 4:                       # round robin
            v = self.voices[self.rr % self.n]
            self.rr += 1
        elif free:
            same = [v for v in free if v["note"] == note]
            v = same[0] if same else min(free, key=lambda v: v["t"])
        elif self.priority == 0:
            v = min(self.voices, key=lambda v: v["t"])
        elif self.priority == 1:
            return
        else:
            highest = self.priority == 2
            v = (min if highest else max)(self.voices, key=lambda v: v["note"])
            if (note < v["note"]) if highest else (note > v["note"]):
                return
        self._take(v, note, vel)

    def _off(self, note: int) -> None:
        if self.greedy:
            self.stack = [s for s in self.stack if s[0] != note]
            for v in self.voices:
                if self.stack:
                    if v["note"] == note:
                        self._take(v, *self.stack[-1], retrigger=False)
                else:
                    v["held"] = False
            return
        for v in self.voices:
            if v["held"] and v["note"] == note:
                v["held"] = False

    def step(self) -> None:
        for kind, ch, a, b in self.twin.events:
            if kind == "cc" or (ch is not None and ch != self.channel) or not self.low <= a <= self.high:
                continue
            if kind == "on":
                self._on(a, b)
            else:
                self._off(a)
        out = self.out
        for i, v in enumerate(self.voices):
            trig = 0.0
            if v["wait"]:
                v["wait"], v["gate"] = False, False
            else:
                v["gate"] = v["held"] or v["fresh"]      # a note shorter than the retrigger gap still sounds one block
                if v["fresh"]:
                    trig, v["fresh"] = 1.0, False
            out[f"note_{i}"] = v["cv"]
            out[f"gate_{i}"] = 1.0 if v["gate"] else 0.0
            if f"velocity_{i}" in out:
                out[f"velocity_{i}"] = v["vel"]
            if f"trigger_{i}" in out:
                out[f"trigger_{i}"] = trig


class _CcIn(_Node):
    assume = ("MIDI CC In sends value/127 (0..1), or 2 x value/127 - 1 on the -1..1 range, and 0 until its first CC arrives",)

    def setup(self) -> None:
        self.channel, self.controller, self.bipolar = self.opts[0] + 1, self.opts[1], self.opts[2] == 1
        self.value = 0.0

    def step(self) -> None:
        for kind, ch, a, b in self.twin.events:
            if kind == "cc" and a == self.controller and (ch is None or ch == self.channel):
                self.value = b / 127.0
        self.out["cv_out"] = 2 * self.value - 1 if self.bipolar else self.value


class _Value(_Node):
    def step(self) -> None:
        v = self.cv("value")
        self.out["cv_out"] = 2 * v - 1 if self.opts[0] == 1 else v


def _blep(p: np.ndarray, dt: Any) -> np.ndarray:
    """The polyBLEP correction for a step at phase 0: it rounds the jump over one sample
    either side, which takes most of the aliasing off a saw or a pulse."""
    out = np.zeros(BLOCK)
    dt = np.minimum(np.abs(dt), 0.5) + 1e-12
    lo = p < dt
    if lo.any():
        t = p[lo] / (dt[lo] if isinstance(dt, np.ndarray) and dt.ndim else dt)
        out[lo] = t + t - t * t - 1.0
    hi = p > 1.0 - dt
    if hi.any():
        t = (p[hi] - 1.0) / (dt[hi] if isinstance(dt, np.ndarray) and dt.ndim else dt)
        out[hi] = t * t + t + t + 1.0
    return out


def _saw(p: np.ndarray, dt: Any) -> np.ndarray:
    return 2.0 * p - 1.0 - _blep(p, dt)


class _Oscillator(_Node):
    assume = ("Oscillator: full scale is +-1; its frequency moves once per block (a pitch envelope is stepped at "
              "750 Hz); each starts at its own phase, drawn from the seed, as on a pedal that has been running "
              "(free_running=False starts them all at 0: the highest peaks stacked voices can make)",
              "Oscillator: band-limited saw and pulse (polyBLEP): the pedal's default oscillator aliases a little "
              "more, its 2x upsampling a little less")
    fm_assume = ("Oscillator FM: linear, an input at full scale swings the frequency by the oscillator's own "
                 "frequency (index 1), through zero; the pedal's index is not yet measured")

    def setup(self) -> None:
        self.wave, self.fm, self.duty = self.opts[0], self.opts[1] == 1, self.opts[2] == 1
        self.phase = float(np.random.default_rng([self.twin.seed, self.index]).random()) if self.twin.free_running else 0.0
        if self.fm:
            self.assume = self.assume + (self.fm_assume,)

    def step(self) -> None:
        f = min(27.5 * 2.0 ** (10.0 * self.cv("frequency", -1.0, 1.0)), zm.FREQ_TOP)
        fm = self.audio("fm_in") if self.fm else None
        if fm is None:
            dt: Any = f / FS
            raw = self.phase + dt * _IDX
            self.phase = (self.phase + dt * BLOCK) % 1.0
        else:
            dt = f * (1.0 + fm) / FS
            steps = np.cumsum(dt)
            raw = self.phase + steps - dt
            self.phase = float((self.phase + steps[-1]) % 1.0)
        duty = min(max(self.cv("duty_cycle"), 0.01), 0.99) if self.wave == 1 and self.duty else 0.5
        self.out["out"] = _shape(self.wave, raw % 1.0, dt, duty)


def _shape(wave: int, p: np.ndarray, dt: Any, duty: float = 0.5) -> np.ndarray:
    """One block of the Oscillator's waves (sine, square, triangle, saw) at phases p
    (0..1), dt the phase step per sample; the Ring Modulator's carrier uses them too."""
    if wave == 0:
        return np.sin(2.0 * math.pi * p)
    if wave == 1:
        return _saw((p - duty) % 1.0, dt) - _saw(p, dt) + (2.0 * duty - 1.0)
    if wave == 2:
        return 1.0 - 4.0 * np.abs(((p + 0.25) % 1.0) - 0.5)
    return _saw(p, dt)


class _Noise(_Node):
    assume = ("Noise: white, even between -1 and 1 (the pedal's level and spread are not yet measured)",)

    def setup(self) -> None:
        self.rng = np.random.default_rng([self.twin.seed, self.index])

    def step(self) -> None:
        self.out["out"] = self.rng.uniform(-1.0, 1.0, BLOCK)


class _Vca(_Node):
    assume = ("VCA: gain is the level knob 0..1, linear, and glides across each block (no 750 Hz steps in the level)",)

    def setup(self) -> None:
        self.level = self.cv("level")

    def step(self) -> None:
        level, was = self.cv("level"), self.level
        self.level = level
        gain: Any = level if level == was else was + (level - was) * _RAMP
        for src, out in (("in_l", "out_l"), ("in_r", "out_r")):
            if out in self.out:
                x = self.audio(src)
                self.out[out] = ZERO if x is None or (level == 0.0 and was == 0.0) else x * gain


class _AudioMultiply(_Node):
    def step(self) -> None:
        a, b = self.audio("in_1"), self.audio("in_2")
        self.out["out"] = ZERO if a is None or b is None else a * b


class _SvFilter(_Node):
    assume = ("SV Filter: a 12 dB/octave state-variable filter; the low-pass and high-pass have gain 1 in their "
              "pass band and a peak of Q at the cutoff; the band-pass is not normalised (gain Q at its centre)",
              "SV Filter: the cutoff moves once per block whatever freq_change says, and is held under 21.6 kHz")

    def setup(self) -> None:
        self.s1 = self.s2 = 0.0

    def step(self) -> None:
        x = self.audio("in")
        out = self.out
        if x is None:
            if abs(self.s1) + abs(self.s2) < 1e-10:
                self.s1 = self.s2 = 0.0
                for name in self.audio_outs:
                    out[name] = ZERO
                return
            x = ZERO
        f = min(27.5 * 2.0 ** (10.0 * self.cv("frequency", -1.0, 1.0)), 0.45 * FS)
        k = 1000.0 ** -self.cv("resonance")
        g = math.tan(math.pi * f / FS)
        # the first two samples by hand (a trapezoidal state-variable filter), which gives
        # the starting state for scipy's filter to run the rest of the block
        a1 = 1.0 / (1.0 + g * (g + k))
        a2 = g * a1
        a3 = g * a2
        s1, s2 = self.s1, self.s2
        x0, x1 = float(x[0]), float(x[1])
        v3 = x0 - s2
        bp0 = a1 * s1 + a2 * v3
        lp0 = s2 + a2 * s1 + a3 * v3
        s1, s2 = 2.0 * bp0 - s1, 2.0 * lp0 - s2
        v3 = x1 - s2
        bp1 = a1 * s1 + a2 * v3
        lp1 = s2 + a2 * s1 + a3 * v3
        a0 = 1.0 + k * g + g * g
        den = (1.0, (2.0 * g * g - 2.0) / a0, (1.0 - k * g + g * g) / a0)
        b = g * g / a0
        lp = lfilter((b, 2.0 * b, b), den, x, zi=(lp0 - b * x0, lp1 - b * x1 - 2.0 * b * x0 + den[1] * lp0))[0]
        b = g / a0
        bp = lfilter((b, 0.0, -b), den, x, zi=(bp0 - b * x0, bp1 - b * x1 + den[1] * bp0))[0]
        hp_last = float(x[-1]) - k * float(bp[-1]) - float(lp[-1])
        self.s1 = float(bp[-1]) + g * hp_last
        self.s2 = float(lp[-1]) + g * float(bp[-1])
        if "lowpass" in out:
            out["lowpass"] = lp
        if "bandpass" in out:
            out["bandpass"] = bp
        if "highpass" in out:
            out["highpass"] = x - k * bp - lp


class _Adsr(_Node):
    assume = ("ADSR: attack is a straight line to 1 in the attack time; decay and release are exponential and fall "
              "20 dB in their time (the voice builder's reading; linear with time_scale = linear); the curve and "
              "what the time means are not yet measured on a pedal",
              "ADSR: the gate is high at 0.5 or more; a retrigger starts the attack from the present level; "
              "an envelope ends when it is 80 dB down")

    def setup(self) -> None:
        o = self.opts
        self.has_retrigger, self.has_delay, self.has_hold_ad = o[0] == 1, o[1] == 1, o[2] == 1
        self.sustained, self.immediate = o[3] == 0, o[4] == 0
        self.has_hold_sr = o[5] == 1 and self.sustained
        self.linear = o[6] == 1
        self.stage, self.level, self.clock = "idle", 0.0, 0.0
        self.gate = self.retrigger = self.pending = False
        self.release_from = 1.0

    def _ms(self, name: str) -> float:
        return _TIME60(self.cv(name))

    def _release(self) -> None:
        if self.has_hold_sr and self.stage == "sustain":
            self.stage, self.clock = "hold_sr", 0.0
        else:
            self.stage, self.release_from = "release", self.level

    def step(self) -> None:
        gate = self.cv("gate") >= 0.5
        rose, fell = gate and not self.gate, self.gate and not gate
        self.gate = gate
        if self.has_retrigger:
            r = self.cv("retrigger") >= 0.5
            rose = rose or (r and not self.retrigger)
            self.retrigger = r
        if rose:
            self.stage, self.clock, self.pending = ("delay" if self.has_delay else "attack"), 0.0, False
        elif fell:
            if not self.sustained:
                if self.immediate and self.stage == "hold_ad":
                    self.stage = "decay"
            elif self.stage in ("sustain", "hold_sr") or (self.immediate and self.stage != "idle"):
                if self.stage != "hold_sr":
                    self._release()
            elif self.stage not in ("idle", "release"):
                self.pending = True                    # the attack and decay finish first

        stage = self.stage
        if stage == "delay":
            self.clock += BLOCK_MS
            if self.clock >= self._ms("delay"):
                self.stage = "attack"
        elif stage == "attack":
            self.level += BLOCK_MS / self._ms("attack")
            if self.level >= 1.0 - 1e-9:
                self.level, self.clock = 1.0, 0.0
                self.stage = "hold_ad" if self.has_hold_ad else "decay"
        elif stage == "hold_ad":
            self.clock += BLOCK_MS
            if self.clock >= self._ms("hold_attack_decay"):
                self.stage = "decay"
        elif stage == "decay":
            target = self.cv("sustain") if self.sustained else 0.0
            t = self._ms("decay")
            if self.linear:
                self.level -= (1.0 - target) * BLOCK_MS / t
                done = self.level <= target
            else:
                self.level = target + (self.level - target) * 10.0 ** (-BLOCK_MS / t)
                done = self.level - target < (1e-3 if self.sustained else 1e-4)
            if done:
                self.level = target
                if not self.sustained:
                    self.stage = "idle"
                else:
                    self.stage = "sustain"
                    if self.pending or not self.gate:
                        self.pending = False
                        self._release()
        elif stage == "sustain":
            self.level = self.cv("sustain")
        elif stage == "hold_sr":
            self.clock += BLOCK_MS
            if self.clock >= self._ms("hold_sustain_release"):
                self.stage, self.release_from = "release", self.level
        elif stage == "release":
            t = self._ms("release")
            if self.linear:
                self.level -= self.release_from * BLOCK_MS / t
            else:
                self.level *= 10.0 ** (-BLOCK_MS / t)
            if self.level < 1e-4:
                self.level, self.stage = 0.0, "idle"
        self.out["cv_out"] = self.level


class _Lfo(_Node):
    assume = ("LFO: starts at phase 0 when the render starts (sine and triangle rising from the middle, square "
              "high first); random is a new value each cycle; swing, the phase input and tap tempo are not modelled",)

    def setup(self) -> None:
        self.wave, self.bipolar = self.opts[0], self.opts[2] == 1
        self.phase, self.reset = 0.0, False
        self.rng = np.random.default_rng([self.twin.seed, self.index])
        self.held = float(self.rng.uniform(-1.0, 1.0))

    def step(self) -> None:
        hz = _RATE40(self.cv("frequency")) if self.has("frequency") else 1.0
        if self.has("phase_reset"):
            r = self.cv("phase_reset") >= 0.5
            if r and not self.reset:
                self.phase = 0.0
            self.reset = r
        p, w = self.phase, self.wave
        if w == 0:
            v = 1.0 if p < 0.5 else -1.0
        elif w == 1:
            v = math.sin(2.0 * math.pi * p)
        elif w == 2:
            v = 1.0 - 4.0 * abs(((p + 0.25) % 1.0) - 0.5)
        elif w == 3:
            v = 1.0 - 2.0 * p                          # sawtooth falls
        elif w == 4:
            v = 2.0 * p - 1.0                          # ramp rises
        else:
            v = self.held
        self.out["cv_out"] = v if self.bipolar else 0.5 * (v + 1.0)
        p += hz * BLOCK / FS
        if p >= 1.0:
            p %= 1.0
            self.held = float(self.rng.uniform(-1.0, 1.0))
        self.phase = p


class _CvInvert(_Node):
    assume = ("CV Invert sends -x (the Module Index: 'an input of 0.2 will output as -0.2'), not 1 - x; "
              "downward tunings and downward macros depend on this",)

    def step(self) -> None:
        self.out["cv_out"] = -self.cv("cv_in", -1.0, 1.0)


class _Multiplier(_Node):
    def setup(self) -> None:
        self.names = [b.name for b in self.blocks.values() if b.kind == "param"]

    def step(self) -> None:
        v = 1.0
        for name in self.names:
            v *= self.cv(name, -1.0, 1.0)
        self.out["cv_out"] = v


class _Slew(_Node):
    assume = ("Slew Limiter: a constant rate, its time being how long a full-scale move (0 to 1, ten octaves) "
              "takes: a one-octave glide lasts a tenth of the knob's time. If the pedal's time is per move, "
              "glides are longer than rendered here",)

    def setup(self) -> None:
        self.y = 0.0
        self.linked = self.opts[0] == 0

    def step(self) -> None:
        x = self.cv("cv_in", -1.0, 1.0)
        d = x - self.y
        t = _TIME60(self.cv("slew_rate" if self.linked else "rising" if d > 0 else "falling"))
        step = BLOCK_MS / t
        self.y = x if abs(d) <= step or t <= 1.34 else self.y + math.copysign(step, d)
        self.out["cv_out"] = self.y


class _CvFilter(_Node):
    assume = ("CV Filter: a one-pole lag whose time constant is the knob's time",)

    def setup(self) -> None:
        self.y = 0.0
        self.linked = self.opts[0] == 0

    def step(self) -> None:
        x = self.cv("cv_in", -1.0, 1.0)
        t = _TIME60(self.cv("time_constant" if self.linked else "rise" if x > self.y else "fall"))
        self.y += (x - self.y) * (1.0 - math.exp(-BLOCK_MS / t))
        self.out["cv_out"] = self.y


class _SampleHold(_Node):
    def setup(self) -> None:
        self.trigger, self.y = False, 0.0

    def step(self) -> None:
        t = self.cv("trigger") >= 0.5
        if (t and not self.trigger) or (t and self.opts[0] == 1):
            self.y = self.cv("cv_in", -1.0, 1.0)
        self.trigger = t
        self.out["cv_out"] = self.y


class _Random(_Node):
    assume = ("Random: even over its range; a new value each block without a trigger (the twin's values are "
              "its own: the pedal's differ on every take)",)

    def setup(self) -> None:
        self.rng = np.random.default_rng([self.twin.seed, self.index])
        self.trigger, self.y = False, 0.0

    def step(self) -> None:
        fire = True
        if self.has("trigger"):
            t = self.cv("trigger") >= 0.5
            fire, self.trigger = t and not self.trigger, t
        if fire:
            self.y = float(self.rng.uniform(-1.0 if self.opts[0] == 1 else 0.0, 1.0))
        self.out["cv_out"] = self.y


class _Comparator(_Node):
    def step(self) -> None:
        above = self.cv("positive", -1.0, 1.0) > self.cv("negative", -1.0, 1.0)
        self.out["cv_out"] = 1.0 if above else (-1.0 if self.opts[0] == 1 else 0.0)


class _Panner(_Node):
    assume = ("Audio Panner: equal power is cos/sin (-3 dB each at the centre); with two inputs each side keeps "
              "its own input",)

    def step(self) -> None:
        pan, law = self.cv("pan"), self.opts[1]
        if law == 0:
            gl, gr = math.cos(pan * math.pi / 2), math.sin(pan * math.pi / 2)
        elif law == 1:
            gl = math.sqrt((1 - pan) * math.cos(pan * math.pi / 2))
            gr = math.sqrt(pan * math.sin(pan * math.pi / 2))
        else:
            gl, gr = 1 - pan, pan
        left = self.audio("in_l")
        right = self.audio("in_r") if self.has("in_r") else left
        self.out["out_l"] = ZERO if left is None else left * gl
        self.out["out_r"] = ZERO if right is None else right * gr


class _Balance(_Node):
    assume = ("Audio Balance: a straight crossfade (each input at -6 dB in the middle)",)

    def step(self) -> None:
        mix = self.cv("mix")
        for a, b, out in (("in_1", "in_2", "out"), ("in_1_r", "in_2_r", "out_r")):
            if out in self.out:
                x, y = self.audio(a), self.audio(b)
                self.out[out] = (ZERO if x is None else x * (1 - mix)) + (ZERO if y is None else y * mix)


class _Drive(_Node):
    crude = "a tanh curve between the input and output gains: no amp model, no tone shaping, no oversampling"

    def step(self) -> None:
        x = self.audio("in")
        if x is None:
            self.out["out"] = ZERO
            return
        gain_in = _amp(zm.CURVES[self.blocks["input_gain"].curve].from_knob(self.cv("input_gain")))
        k = self.cv("output_gain")
        gain_out = _amp(zm.CURVES["outgain"].from_knob(k)) if k > 0 else 0.0
        self.out["out"] = np.tanh(x * gain_in) * gain_out


class _AudioInput(_Node):
    """The pedal's input jacks: render's audio_in, left jack to out_l and right jack to
    out_r, or silence when nothing was given."""
    audio_assume = ("Audio Input: the audio_in array's full scale is the pedal's full scale (the input pad and the "
                    "converters are not modelled); a mono array goes to both jacks",)

    def setup(self) -> None:
        self.feeds: list[tuple[str, np.ndarray]] = []
        jacks = self.twin.audio_in
        if jacks is None:
            return
        self.assume = self.audio_assume
        for name, jack in (("out_l", jacks[0]), ("out_r", jacks[1])):
            if name in self.out:
                self.feeds.append((name, jack))

    def step(self) -> None:
        at = self.twin.at
        for name, jack in self.feeds:
            self.out[name] = jack[at:at + BLOCK]


class _EnvFollower(_Node):
    assume = ("Env Follower: follows each block's peak (the input's largest absolute value); rise and fall are "
              "one-pole time constants (the CV goes 63 % of the way in that time); with the rise/fall option off "
              "they are the catalogue's defaults, about 4 ms and 33 ms",
              "Env Follower: the linear output is the peak as an amplitude (full scale = 1); the log output is 0 at "
              "-60 dBFS and 1 at full scale, a straight line in dB. The pedal's scales are not yet measured")

    def setup(self) -> None:
        self.controls, self.linear = self.opts[0] == 1, self.opts[1] == 1
        shown = {b.name: b.default for b in self.mt.blocks((1,) + self.opts[1:]) if b.kind == "param"}
        self.fixed = {"rise": _TIME60(shown["rise"]), "fall": _TIME60(shown["fall"])}
        self.y = 0.0

    def step(self) -> None:
        x = self.audio("in")
        level = 0.0 if x is None else float(np.abs(x).max())
        name = "rise" if level > self.y else "fall"
        t = _TIME60(self.cv(name)) if self.controls else self.fixed[name]
        self.y += (level - self.y) * (1.0 - math.exp(-BLOCK_MS / t))
        if self.linear:
            self.out["cv_out"] = self.y
        else:
            self.out["cv_out"] = max(1.0 + 20.0 * math.log10(self.y) / 60.0, 0.0) if self.y > 1e-3 else 0.0


class _RingMod(_Node):
    assume = ("Ring Modulator: the output is the input times the carrier (its own carrier is the Oscillator's wave "
              "at full scale +-1, an external one is used as it comes), crossfaded with the dry input by mix "
              "(1 = all ring, 0 = all dry); upsampling is not modelled",
              "Ring Modulator: blocks 2-4 (external carrier, duty cycle, mix) are in the Module Index's order and "
              "have not yet been seen in a real patch")

    def setup(self) -> None:
        self.wave, self.ext, self.duty = self.opts[0], self.opts[1] == 1, self.opts[2] == 1
        self.phase = (float(np.random.default_rng([self.twin.seed, self.index]).random())
                      if self.twin.free_running else 0.0)

    def step(self) -> None:
        x = self.audio("in")
        if self.ext:
            carrier = self.audio("carrier_in")
        else:
            f = min(27.5 * 2.0 ** (10.0 * self.cv("frequency", -1.0, 1.0)), zm.FREQ_TOP)
            dt = f / FS
            raw = self.phase + dt * _IDX
            self.phase = (self.phase + dt * BLOCK) % 1.0
            duty = min(max(self.cv("duty_cycle"), 0.01), 0.99) if self.wave == 1 and self.duty else 0.5
            carrier = _shape(self.wave, raw % 1.0, dt, duty) if x is not None else None
        if x is None:
            self.out["out"] = ZERO
            return
        mix = self.cv("mix") if self.has("mix") else 1.0
        ring = ZERO if carrier is None else x * carrier
        self.out["out"] = ring if mix >= 1.0 else x * (1.0 - mix) + ring * mix


class _MultiFilter(_Node):
    crude = ("an RBJ-cookbook biquad for each shape (the low-, high- and band-pass 12 dB an octave, the band-pass "
             "0 dB at its centre), new coefficients once per block: the right bands, not the pedal's exact curves")
    assume = ("Multi Filter: Q is 0.1 x 1000^knob (0.1 to 100), as creaper's notes read the Module Index (the "
              "catalogue lists the knob as a plain 0-1); the shelves and the bell take Q as their width and the "
              "gain knob as -40..+40 dB",)
    SHAPES = ("lowpass", "hi shelf", "bell", "highpass", "low shelf", "bandpass")

    def setup(self) -> None:
        self.shape = self.SHAPES[self.opts[0]] if self.opts[0] < len(self.SHAPES) else "lowpass"
        self.zi = np.zeros(2)
        self.key: tuple | None = None
        self.ba: tuple[np.ndarray, np.ndarray] = (np.ones(1), np.ones(1))

    def _coefficients(self, f: float, q: float, db: float) -> tuple[np.ndarray, np.ndarray]:
        w = 2.0 * math.pi * f / FS
        cw, alpha = math.cos(w), math.sin(w) / (2.0 * q)
        a = 10.0 ** (db / 40.0)
        s = self.shape
        if s == "lowpass":
            b, den = ((1 - cw) / 2, 1 - cw, (1 - cw) / 2), (1 + alpha, -2 * cw, 1 - alpha)
        elif s == "highpass":
            b, den = ((1 + cw) / 2, -(1 + cw), (1 + cw) / 2), (1 + alpha, -2 * cw, 1 - alpha)
        elif s == "bandpass":
            b, den = (alpha, 0.0, -alpha), (1 + alpha, -2 * cw, 1 - alpha)
        elif s == "bell":
            b, den = (1 + alpha * a, -2 * cw, 1 - alpha * a), (1 + alpha / a, -2 * cw, 1 - alpha / a)
        else:
            sq = 2.0 * math.sqrt(a) * alpha
            if s == "low shelf":
                b = (a * ((a + 1) - (a - 1) * cw + sq), 2 * a * ((a - 1) - (a + 1) * cw), a * ((a + 1) - (a - 1) * cw - sq))
                den = ((a + 1) + (a - 1) * cw + sq, -2 * ((a - 1) + (a + 1) * cw), (a + 1) + (a - 1) * cw - sq)
            else:
                b = (a * ((a + 1) + (a - 1) * cw + sq), -2 * a * ((a - 1) + (a + 1) * cw), a * ((a + 1) + (a - 1) * cw - sq))
                den = ((a + 1) - (a - 1) * cw + sq, 2 * ((a - 1) - (a + 1) * cw), (a + 1) - (a - 1) * cw - sq)
        return np.array(b) / den[0], np.array(den) / den[0]

    def step(self) -> None:
        x = self.audio("in")
        if x is None:
            if np.abs(self.zi).sum() < 1e-10:
                self.zi[:] = 0.0
                self.out["out"] = ZERO
                return
            x = ZERO
        f = min(27.5 * 2.0 ** (10.0 * self.cv("frequency", -1.0, 1.0)), 0.45 * FS)
        q = 0.1 * 1000.0 ** self.cv("q")
        db = zm.CURVES["pm40"].from_knob(self.cv("gain")) if self.has("gain") else 0.0
        key = (f, q, db)
        if key != self.key:
            self.key, self.ba = key, self._coefficients(f, q, db)
        y, self.zi = lfilter(self.ba[0], self.ba[1], x, zi=self.zi)
        self.out["out"] = y


class _Compressor(_Node):
    crude = ("a feed-forward peak compressor with a hard knee and no make-up gain: one gain for each block, set "
             "from that block's peak (the louder side, or the sidechain), smoothed by attack and release and "
             "glided across the block")
    assume = ("Compressor: attack 0-10 ms, release 10 ms-2 s and ratio 1:1-20:1 (infinite at the top) are taken as "
              "straight lines over their knobs, which nobody has measured; without their controls they are 5 ms, "
              "1.05 s and 10.5:1 (the manual); the threshold is in dB of the input's peak",)

    def setup(self) -> None:
        self.stereo, self.external = self.opts[3] == 1, self.opts[4] == 1
        self.reduction, self.gain = 0.0, 1.0

    def step(self) -> None:
        left = self.audio("in_l")
        right = self.audio("in_r") if self.stereo else None
        side = self.audio("sidechain_in") if self.external else None
        peak = 0.0
        for x in ((side,) if self.external else (left, right)):
            if x is not None:
                peak = max(peak, float(np.abs(x).max()))
        threshold = zm.CURVES["threshold80"].from_knob(self.cv("threshold"))
        k = self.cv("ratio") if self.has("ratio") else 0.5
        over = 20.0 * math.log10(peak) - threshold if peak > 0 else 0.0
        target = 0.0
        if over > 0:
            target = -over if k >= 0.999 else -over * (1.0 - 1.0 / (1.0 + 19.0 * k))
        if target < self.reduction:
            ms = 10.0 * self.cv("attack") if self.has("attack") else 5.0
        else:
            ms = 10.0 + 1990.0 * self.cv("release") if self.has("release") else 1050.0
        self.reduction += (target - self.reduction) * (1.0 - math.exp(-BLOCK_MS / ms) if ms > 0 else 1.0)
        gain, was = _amp(self.reduction), self.gain
        self.gain = gain
        glide: Any = gain if gain == was else was + (gain - was) * _RAMP
        self.out["out_l"] = ZERO if left is None else left * glide
        if "out_r" in self.out:
            self.out["out_r"] = ZERO if right is None else right * glide


class _BitCrusher(_Node):
    assume = ("Bit Crusher: the input (full scale +-1) is rounded to the nearest step of 2^(crushed bits - 31): "
              "crushing 31 bits leaves -1, 0 and 1, crushing 0 leaves the sound as it was; with fractions off the "
              "crushed bits are whole numbers (rounded down)",)

    def step(self) -> None:
        x = self.audio("in")
        if x is None:
            self.out["out"] = ZERO
            return
        bits = zm.CURVES["bits"].from_knob(self.cv("crushed_bits"))
        if self.opts[0] == 0:
            bits = math.floor(bits + 1e-9)
        step = 2.0 ** (bits - 31.0)
        self.out["out"] = np.round(x / step) * step


class _Aliaser(_Node):
    assume = ("Aliaser: a sample-and-hold with no filter before it, keeping one sample in every 1 + 99 x amount "
              "(1 to 100 samples, fractions allowed, a straight line over the knob); the Module Index gives the "
              "amount in samples and a decoder in Hz: neither the unit nor this range is checked",)

    def setup(self) -> None:
        self.held, self.t = 0.0, 0.0              # the sample held, and samples since it was taken

    def step(self) -> None:
        x = self.audio("in")
        if x is None:
            if self.held == 0.0:
                self.out["out"] = ZERO
                return
            x = np.zeros(BLOCK)
        n = 1.0 + 99.0 * self.cv("amount")
        seg = np.floor((self.t + 1.0 + _IDX) / n)
        take = seg != np.concatenate(([0.0], seg[:-1]))
        last = np.maximum.accumulate(np.where(take, np.arange(BLOCK), -1))
        y = np.where(last >= 0, x[np.maximum(last, 0)], self.held)
        self.held = float(y[-1])
        self.t = self.t + BLOCK - n * float(seg[-1])
        self.out["out"] = y


class _PitchShifter(_Node):
    crude = ("a phase vocoder (2048-sample frames every 512 samples, each partial's frequency read from its phase "
             "and scaled): the right pitch, with that method's smeared attacks, about 40 ms of delay and a level "
             "that can sit a few dB low after a shift, not the pedal's algorithm")
    assume = ("Pitch Shifter: the knob is 0.1 an octave from its middle (0.5 = no shift; 0 and 1 = five octaves down "
              "and up, the decoder's +-60 semitones) and a CV adds to it as pitch; the level is unchanged (version 1 "
              "is quieter than version 0 by an amount not known)",)
    N, HOP = 2048, 512

    def setup(self) -> None:
        n = self.N
        self.window = 0.5 - 0.5 * np.cos(2.0 * math.pi * np.arange(n) / n)
        self.bins = np.arange(n // 2 + 1)
        self.expect = 2.0 * math.pi * self.HOP / n * self.bins       # a bin's phase step over one hop
        self._clear()

    def _clear(self) -> None:
        n = self.N
        self.held, self.pending = np.zeros(n), np.zeros(n)            # the last n samples in; the overlap-add out
        self.was = np.zeros(n // 2 + 1)                               # each bin's phase in the last frame
        self.phase = np.zeros(n // 2 + 1)                             # each output bin's running phase
        self.since, self.quiet, self.idle = 0, 0, True

    def _frame(self) -> None:
        n, hop = self.N, self.HOP
        spectrum = np.fft.rfft(self.held * self.window)
        mag, ph = np.abs(spectrum), np.angle(spectrum)
        drift = ph - self.was - self.expect
        self.was = ph
        drift = (drift + math.pi) % (2.0 * math.pi) - math.pi
        true = self.bins + drift * n / (2.0 * math.pi * hop)          # each bin's frequency, in bins
        ratio = 2.0 ** (10.0 * (self.cv("pitch_shift") - 0.5))
        to = np.rint(self.bins * ratio).astype(np.int64)
        keep = to < len(self.bins)
        new_mag, new_freq = np.zeros(len(self.bins)), np.zeros(len(self.bins))
        np.add.at(new_mag, to[keep], mag[keep])
        new_freq[to[keep]] = true[keep] * ratio
        self.phase = (self.phase + 2.0 * math.pi * hop / n * new_freq) % (2.0 * math.pi)
        out = np.fft.irfft(new_mag * np.exp(1j * self.phase), n) * self.window
        self.pending += out / 1.5                                     # Hann in and out at a quarter-frame hop sum to 1.5

    def step(self) -> None:
        x = self.audio("in")
        if x is None:
            self.quiet += BLOCK
            if self.quiet > 2 * self.N:
                if not self.idle:
                    self._clear()
                self.out["out"] = ZERO
                return
            x = ZERO
        else:
            self.quiet, self.idle = 0, False
        self.held[:-BLOCK] = self.held[BLOCK:]
        self.held[-BLOCK:] = x
        self.since += BLOCK
        if self.since >= self.HOP:
            self.since = 0
            self._frame()
        y = self.pending[:BLOCK].copy()
        self.pending[:-BLOCK] = self.pending[BLOCK:]
        self.pending[-BLOCK:] = 0.0
        self.out["out"] = y


class _AudioOutput(_Node):
    assume = ("Audio Output: the gain knob is -100 to +20 dB in a straight line (0 dB at 0.833); several outputs sum",)

    def step(self) -> None:
        gain = _amp(-100.0 + 120.0 * self.cv("gain")) if self.has("gain") else 1.0
        for name, side in (("in_l", 0), ("in_r", 1)):
            x = self.audio(name) if name in self.blocks else None
            if x is not None:
                self.twin.mix[side] = self.twin.mix[side] + x * gain


class _Tape:
    """A delay memory: write a block, read it back any (fractional) number of samples later."""

    def __init__(self, samples: float):
        n = 1 << int(math.ceil(math.log2(samples + 2 * BLOCK + 4)))
        self.buf, self.mask, self.w = np.zeros(n), n - 1, 0

    def read(self, delay: Any, written: bool = False) -> np.ndarray:
        """The block `delay` samples back from the block about to be written (so delay is a
        block or more), or from the block just written (written=True: any delay from 0)."""
        pos = self.w - (BLOCK if written else 0) + _IDX - delay
        i = np.floor(pos)
        frac = pos - i
        i = i.astype(np.int64)
        return self.buf[i & self.mask] * (1.0 - frac) + self.buf[(i + 1) & self.mask] * frac

    def write(self, x: np.ndarray) -> None:
        self.buf[(self.w + np.arange(BLOCK)) & self.mask] = x
        self.w += BLOCK


class _Stereo(_Node):
    """Shared by the effects with one or two inputs and one or two outputs."""

    def sides(self) -> list[tuple[str, np.ndarray]]:
        left = self.audio("in_l")
        left = ZERO if left is None else left
        out = [("out_l", left)]
        if "out_r" in self.out:
            right = self.audio("in_r") if self.has("in_r") and self.ins.get("in_r") else None
            out.append(("out_r", left if right is None else right))
        return out


class _Chorus(_Stereo):
    crude = ("one delay tap per side swept by a sine around 12 ms (width sets the sweep, up to +-5 ms; the right "
             "side a quarter cycle behind), crossfaded with the dry by mix; tone tilt, tap and direct control ignored")

    def setup(self) -> None:
        self.tapes = {"out_l": _Tape(0.03 * FS), "out_r": _Tape(0.03 * FS)}
        self.phase = 0.0

    def step(self) -> None:
        hz = _RATE40(self.cv("rate")) if self.has("rate") else 0.5
        width, mix = self.cv("width"), self.cv("mix")
        phase = self.phase + hz / FS * _IDX
        self.phase = (self.phase + hz * BLOCK / FS) % 1.0
        for n, (name, x) in enumerate(self.sides()):
            tape = self.tapes[name]
            delay = (0.012 + 0.005 * width * np.sin(2 * math.pi * (phase + 0.25 * n))) * FS
            wet = tape.read(delay)
            tape.write(x)
            self.out[name] = x * (1.0 - mix) + wet * mix


class _DelayMod(_Stereo):
    crude = ("a clean delay with feedback, its time swept by a sine (depth 1 = +-3 ms), crossfaded with the dry "
             "by mix; the tape and BBD types, and what the pedal's mix and depth knobs really do, are not modelled")

    def setup(self) -> None:
        self.tapes = {"out_l": _Tape(2.1 * FS), "out_r": _Tape(2.1 * FS)}
        self.phase = 0.0
        self.delay = None

    def step(self) -> None:
        target = zm.CURVES["delay2000"].from_knob(self.cv("delay_time")) / 1000.0 * FS
        was = target if self.delay is None else self.delay
        self.delay = target
        feedback, mix, depth = self.cv("feedback"), self.cv("mix"), self.cv("mod_depth")
        hz = _RATE40(self.cv("mod_rate")) if self.has("mod_rate") else 0.5
        phase = self.phase + hz / FS * _IDX
        self.phase = (self.phase + hz * BLOCK / FS) % 1.0
        base = was + (target - was) * _RAMP
        for n, (name, x) in enumerate(self.sides()):
            tape = self.tapes[name]
            delay = np.maximum(base + depth * 0.003 * FS * np.sin(2 * math.pi * (phase + 0.25 * n)), BLOCK + 2.0)
            wet = tape.read(delay)
            tape.write(x + feedback * wet)
            self.out[name] = x * (1.0 - mix) + wet * mix


class _DelayLine(_Node):
    crude = ("a plain delay, wet only; its time is the 16 s curve at every max_time setting, held to that "
             "maximum; tap tempo and modulation inputs ignored")
    MAX_S = (1.0, 2.0, 4.0, 8.0, 16.0, 0.1)

    def setup(self) -> None:
        self.max = self.MAX_S[self.opts[0]] if self.opts[0] < 6 else 16.0
        self.tape = _Tape(self.max * FS)
        self.delay = None

    def step(self) -> None:
        x = self.audio("in")
        ms = zm.CURVES["delay16"].from_knob(self.cv("delay_time")) if self.has("delay_time") else 500.0
        target = min(ms / 1000.0, self.max) * FS
        was = target if self.delay is None else self.delay
        self.delay = target
        self.tape.write(ZERO if x is None else x)
        self.out["out"] = self.tape.read(was + (target - was) * _RAMP, written=True)


class _Reverb(_Stereo):
    crude = ("a small Schroeder reverb (four damped combs and two all-passes a side) whose decay follows the "
             "knob's time, level-matched to the dry and crossfaded by mix: the right length and wet/dry "
             "balance, not the pedal's sound; EQ, low-pass, rate and resonance knobs ignored")
    COMBS = (1693, 1811, 1949, 2083)
    ALLPASS = (241, 607)
    DAMP = 0.3

    def setup(self) -> None:
        self.sides_state = {}
        for name, shift in (("out_l", 0), ("out_r", 37)):
            self.sides_state[name] = {"combs": [(d + shift, _Tape(d + shift), np.zeros(1)) for d in self.COMBS],
                                      "allpass": [(d + shift, _Tape(d + shift)) for d in self.ALLPASS]}

    def _t60(self) -> float:
        k = self.cv("decay")
        if self.blocks["decay"].curve == "decay":
            return zm.CURVES["decay"].from_knob(k)
        return 0.3 + 12.0 * k * k                       # Ghostverb: its decay has no known scale

    def step(self) -> None:
        t60, mix = self._t60(), self.cv("mix")
        for name, x in self.sides():
            state = self.sides_state[name]
            wet = np.zeros(BLOCK)
            for d, tape, z in state["combs"]:
                g = 10.0 ** (-3.0 * d / (FS * t60))
                back, z[:] = lfilter((1.0 - self.DAMP,), (1.0, -self.DAMP), tape.read(d), zi=z)
                tape.write(x + g * back)
                wet += back * math.sqrt(1.0 - g * g)
            wet *= 0.5
            for d, tape in state["allpass"]:
                back = tape.read(d)
                v = wet + 0.5 * back
                tape.write(v)
                wet = back - 0.5 * v
            self.out[name] = x * (1.0 - mix) + wet * mix


class _Diffuser(_Node):
    crude = ("four all-pass filters in series (the longest `size` samples, the others 0.73, 0.53 and 0.37 of it, "
             "none under one block), each with the gain knob as its coefficient: it smears a sound over time and "
             "keeps its energy; mod width and mod rate are ignored")
    assume = ("Diffuser: size is 80 to 5000 samples in a straight line over the knob (creaper's notes give the "
              "range, not the curve); gain is each all-pass's coefficient, an amplitude held under 0.95",)
    RATIOS = (1.0, 0.73, 0.53, 0.37)

    def setup(self) -> None:
        self.tapes = [_Tape(5000) for _ in self.RATIOS]
        self.quiet = 0

    def step(self) -> None:
        x = self.audio("in")
        if x is None:
            self.quiet += BLOCK
            if self.quiet > 200 * 5000:               # long after the longest echo has died away
                self.out["out"] = ZERO
                return
            x = ZERO
        else:
            self.quiet = 0
        g = min(self.cv("gain"), 0.95)
        size = 80.0 + 4920.0 * self.cv("size")
        y = x
        for ratio, tape in zip(self.RATIOS, self.tapes):
            back = tape.read(float(max(round(size * ratio), BLOCK)))
            v = y + g * back
            tape.write(v)
            y = back - g * v
        self.out["out"] = y


MODELS: dict[str, type[_Node]] = {
    "midi_notes_in": _Keys, "midi_cc_in": _CcIn, "value": _Value, "oscillator": _Oscillator, "noise": _Noise,
    "vca": _Vca, "audio_multiply": _AudioMultiply, "sv_filter": _SvFilter, "adsr": _Adsr, "lfo": _Lfo,
    "cv_invert": _CvInvert, "multiplier": _Multiplier, "slew_limiter": _Slew, "cv_filter": _CvFilter,
    "sample_and_hold": _SampleHold, "random": _Random, "comparator": _Comparator, "audio_panner": _Panner,
    "audio_balance": _Balance, "od_distortion": _Drive, "fuzz": _Drive, "audio_input": _AudioInput,
    "audio_output": _AudioOutput, "chorus": _Chorus, "delay_w_mod": _DelayMod, "delay_line": _DelayLine,
    "reverb_lite": _Reverb, "plate_reverb": _Reverb, "hall_reverb": _Reverb, "room_reverb": _Reverb,
    "ghostverb": _Reverb, "env_follower": _EnvFollower, "ring_modulator": _RingMod, "multi_filter": _MultiFilter,
    "diffuser": _Diffuser, "compressor": _Compressor, "bit_crusher": _BitCrusher, "aliaser": _Aliaser,
    "pitch_shifter": _PitchShifter,
}


# -------------------------------------------------------------------------- the engine

class _Twin:
    def __init__(self, patch: zoia.Patch, seed: int = 0, free_running: bool = True,
                 audio_in: tuple[np.ndarray, np.ndarray] | None = None):
        self.patch, self.seed, self.free_running = patch, seed, free_running
        self.audio_in = audio_in                 # (left jack, right jack), each as long as the render
        self.at = 0                              # the first sample of the block being run
        self.report = TwinReport(modules=len(patch.modules))
        self.events: list[tuple] = []
        self.mix = [ZERO, ZERO]
        self.nodes: list[_Node] = []
        for i, m in enumerate(patch.modules):
            try:
                mt = zm.module_type(m.type_id)
            except ValueError:
                mt = None
            cls = _Unknown if mt is None else MODELS.get(mt.key, _Pass)
            self.nodes.append(cls(self, i, m, mt))
        self._link()
        self.order = self._order()
        self._describe()
        inputs = [n for n in self.nodes if isinstance(n, _AudioInput)]
        if audio_in is not None and not inputs:
            self.report.ignored.append("audio_in was given, but the patch has no Audio Input module to play it")
        elif audio_in is None and inputs:
            self.report.ignored.append("Audio Input: nothing was given to audio_in, so it played silence")

    def _link(self) -> None:
        self.edges: list[tuple[int, int, str]] = []
        for c in self.patch.connections:
            if not (0 <= c.source < len(self.nodes) and 0 <= c.dest < len(self.nodes)):
                self.report.ignored.append(f"a connection names module {max(c.source, c.dest)}: the patch has {len(self.nodes)}")
                continue
            src, dst = self.nodes[c.source], self.nodes[c.dest]
            if isinstance(dst, _Unknown):
                continue
            sb, db = src.by_id.get(c.source_block), dst.by_id.get(c.dest_block)
            text = f"{src.label} block {c.source_block} -> {dst.label} block {c.dest_block}"
            if isinstance(src, _Unknown):
                continue                                # silence either way
            if sb is None or db is None or sb.kind not in ("audio_out", "cv_out") or db.kind not in ("audio_in", "param"):
                self.report.ignored.append(f"connection {text}: not an output to an input the module's options show")
                continue
            dst.ins.setdefault(db.name, []).append((src, sb.name, _amp(c.db), sb.kind == "audio_out"))
            if src is not dst:
                self.edges.append((c.source, c.dest, f"{src.label}.{sb.name} -> {dst.label}.{db.name}"))
            else:
                self.report.feedback.append(f"{src.label}.{sb.name} -> {dst.label}.{db.name}")
        if any(zoia.Star.from_word(w).cc is not None for w in self.patch.starred):
            self.report.ignored.append("starred items with a MIDI CC: the twin moves knobs through MIDI CC In modules only")

    def _order(self) -> list[_Node]:
        """Signal order: a module after everything that feeds it. In a loop the module
        with the fewest inputs still waiting goes first, and reads those a block late."""
        waiting = {i: {s for s, d, _ in self.edges if d == i} for i in range(len(self.nodes))}
        order: list[int] = []
        done: set[int] = set()
        while waiting:
            pick = min(waiting, key=lambda i: (len(waiting[i] - done), i))
            late = waiting.pop(pick) - done
            if late:
                self.report.feedback += [text for s, d, text in self.edges if d == pick and s in late]
            order.append(pick)
            done.add(pick)
        return [self.nodes[i] for i in order]

    def _describe(self) -> None:
        r = self.report
        assumptions = list(GENERAL_ASSUMPTIONS)
        seen: set[str] = set()
        for node in self.nodes:
            what = {"module": node.label, "type": node.module.type_name}
            if not node.supported:
                r.unsupported.append({**what, "does": node.does})
                continue
            if node.crude:
                r.crude.append({**what, "model": node.crude})
            assumptions += node.assume
            if node.mt and node.mt.key not in seen:
                seen.add(node.mt.key)
                for opt, byte in zip(node.mt.options, node.opts):
                    if not opt.verified and len(opt.values) > 1:
                        assumptions.append(f"{node.mt.name}: the order of its {opt.name} choices is the catalogue's guess "
                                           f"({', '.join(opt.values[:6])}{'...' if len(opt.values) > 6 else ''}), "
                                           f"not yet checked on a pedal")
        r.assumptions = list(dict.fromkeys(assumptions))

    def run(self, events: dict[int, list[tuple]], blocks: int, probes: list[tuple[str, _Node, str]]) -> np.ndarray:
        out = np.zeros((blocks * BLOCK, 2))
        traces = {name: np.zeros(blocks) for name, _, _ in probes}
        order = [(n, n.audio_outs) for n in self.order if type(n) is not _Node]
        for b in range(blocks):
            self.events = events.get(b, ())
            self.mix = [ZERO, ZERO]
            self.at = b * BLOCK
            for node, audio_outs in order:
                node.step()
                for name in audio_outs:
                    a = node.out[name]
                    if a is not ZERO:
                        peak = max(a.max(), -a.min())
                        if peak > node.peak:
                            node.peak = peak
            at = b * BLOCK
            out[at:at + BLOCK, 0] = self.mix[0]
            out[at:at + BLOCK, 1] = self.mix[1]
            for name, node, block in probes:
                v = node.out[block]
                traces[name][b] = float(np.abs(v).max()) if isinstance(v, np.ndarray) else v
        self.report.traces = traces
        return out

    def probe(self, text: str) -> tuple[str, _Node, str]:
        """'module.block': a module by its name in the patch (or its number) and one of its outputs."""
        name, _, block = text.rpartition(".")
        hits = [n for n in self.nodes if n.label == name or str(n.index) == name]
        if len(hits) != 1 or block not in hits[0].out:
            names = ", ".join(f"{n.label}.{b}" for n in self.nodes for b in n.out)
            raise ValueError(f"probe {text!r}: 'module.output' from: {names}")
        return text, hits[0], block


# ---------------------------------------------------------------------------- the score

def _note_number(note: Any) -> int:
    if isinstance(note, str):
        from . import zoia_design
        return zoia_design.note_number(note)
    return int(note)


def _events(notes: Iterable, ccs: Iterable, cc_snapshot: dict | None) -> tuple[dict[int, list[tuple]], float]:
    """The score as events by block (within a block: the snapshot, CCs, note offs, note
    ons), and the time the last one ends."""
    rows: list[tuple[int, int, tuple]] = []
    end = 0.0
    for cc, value in (cc_snapshot or {}).items():
        rows.append((0, 0, ("cc", None, int(cc), _cc_value(value))))
    for c in ccs or ():
        channel, cc, value, at = (c[k] for k in ("channel", "cc", "value", "time")) if isinstance(c, dict) else c
        if at < 0:
            raise ValueError(f"CC {cc} at {at} s: times start at 0")
        rows.append((_block(at), 1, ("cc", channel, int(cc), _cc_value(value))))
        end = max(end, at)
    for n in notes or ():
        if isinstance(n, dict):
            note, vel, start, length, channel = n["note"], n.get("velocity", 100), n["start"], n["length"], n.get("channel")
        else:
            note, vel, start, length = n[:4]
            channel = n[4] if len(n) > 4 else None
        number = _note_number(note)
        if not 0 <= number <= 127 or not 1 <= int(vel) <= 127:
            raise ValueError(f"note {note!r} velocity {vel}: notes are 0-127 and velocities 1-127")
        if start < 0 or length <= 0:
            raise ValueError(f"note {note!r}: start {start} s, length {length} s")
        on = _block(start)
        off = max(_block(start + length), on + 2)
        rows.append((on, 3, ("on", channel, number, int(vel))))
        rows.append((off, 2, ("off", channel, number, 0)))
        end = max(end, start + length)
    by_block: dict[int, list[tuple]] = {}
    for block, _, event in sorted(rows, key=lambda r: (r[0], r[1])):
        by_block.setdefault(block, []).append(event)
    return by_block, end


def _block(seconds: float) -> int:
    return int(round(seconds * FS / BLOCK))


def _cc_value(value: Any) -> int:
    v = int(value)
    if not 0 <= v <= 127:
        raise ValueError(f"CC value {value}: 0-127")
    return v


def _jacks(audio_in: Any) -> np.ndarray:
    """audio_in as (samples, 2): a mono array goes to both jacks."""
    x = np.asarray(audio_in, dtype=float)
    if x.ndim == 1:
        x = np.stack([x, x], axis=1)
    elif x.ndim == 2 and x.shape[1] == 1:
        x = np.repeat(x, 2, axis=1)
    if x.ndim != 2 or x.shape[1] != 2 or not len(x):
        raise ValueError(f"audio_in of shape {x.shape}: give (samples,) or (samples, 2) at 48 kHz")
    if not np.isfinite(x).all():
        raise ValueError("audio_in holds values that are not numbers (NaN or infinite)")
    return x


def render(patch: zoia.Patch, notes: Iterable = (), ccs: Iterable = (), cc_snapshot: dict | None = None,
           seconds: float | None = None, tail: float = 1.0, seed: int = 0, probes: Iterable[str] = (),
           clip: bool = True, free_running: bool = True, audio_in: Any = None) -> tuple[np.ndarray, TwinReport]:
    """Play a patch: (audio, report). audio is (samples, 2) at 48 kHz.

    notes: (note, velocity, start s, length s) each, the note a MIDI number or a name
    ('A3'); a fifth item is the MIDI channel (left out: every MIDI Notes In hears it).
    ccs: (channel, cc, value, time s) each; channel None reaches every channel.
    cc_snapshot: {cc: value} sent at time 0 on every channel (a voice's designed sound:
    zoia_voice's notes['cc_snapshot']). Without it the macros sit at the bottom of
    their ranges, as on a pedal that was sent no CCs.
    seconds: the length; left out, the last event's end plus `tail`.
    seed: the noise, the random modules and the oscillators' starting phases; the same
    seed gives the same audio.
    free_running: oscillators start at phases drawn from the seed, as on a pedal whose
    oscillators have been running since the patch loaded. False starts them all at
    phase 0, where detuned and stacked voices add up to their highest peak.
    probes: 'module name.output' strings; report.traces then holds each one's value per
    block (a CV's value, an audio output's peak).
    clip: hold the result to +-1 as the pedal's converter would (the report counts the
    samples); off to see how far over a patch goes.
    audio_in: what is plugged into the pedal's inputs, an array at 48 kHz, (samples,) for
    both jacks or (samples, 2) for left and right; every Audio Input module plays it.
    Without seconds the render then lasts at least the input plus `tail`.
    """
    began = time.perf_counter()
    events, end = _events(notes, ccs, cc_snapshot)
    given = None if audio_in is None else _jacks(audio_in)
    if given is not None:
        end = max(end, len(given) / FS)
    length = float(seconds) if seconds is not None else end + tail
    if not 0 < length <= 600:
        raise ValueError(f"{length} s: a render is up to 600 s")
    blocks = max(int(math.ceil(length * FS / BLOCK)), 1)
    jacks = None
    if given is not None:
        padded = np.zeros((blocks * BLOCK, 2))
        n = min(len(given), blocks * BLOCK)
        padded[:n] = given[:n]
        jacks = (np.ascontiguousarray(padded[:, 0]), np.ascontiguousarray(padded[:, 1]))
        for jack in jacks:
            jack.flags.writeable = False                       # modules get views of it: none may write
    twin = _Twin(patch, seed, free_running, jacks)
    with np.errstate(over="ignore", invalid="ignore"):         # a runaway is reported below
        audio = twin.run(events, blocks, [twin.probe(p) for p in probes])
    report = twin.report
    report.seconds = blocks * BLOCK / FS
    if not np.isfinite(audio).all():
        report.ignored.append("the patch ran away (a feedback loop at or over 0 dB?): the output was not a number "
                              "and is silenced from there")
        audio = np.nan_to_num(audio, nan=0.0, posinf=0.0, neginf=0.0)
    peak = float(np.abs(audio).max()) if audio.size else 0.0
    report.peak_dbfs = _db(peak)
    report.clipped_samples = int((np.abs(audio) > 1.0).any(axis=1).sum())
    if clip:
        np.clip(audio, -1.0, 1.0, out=audio)
    report.over_full_scale = [{"module": n.label, "type": n.module.type_name, "peak_db": _db(float(n.peak))}
                              for n in twin.nodes if n.peak > 1.001]
    report.cpu_seconds = time.perf_counter() - began
    return audio, report


def render_voice(sound: str | dict, notes: Iterable, ccs: Iterable = (), voices: int | None = None,
                 midi_channel: int = 1, first_cc: int | None = None, bpm: float = 120.0, snapshot: bool = True,
                 **render_options: Any) -> tuple[np.ndarray, TwinReport, dict]:
    """Build a sound-design blueprint as a ZOIA voice (zoia_voice.design_voice) and play
    it: (audio, report, voice notes). sound is a blueprint's name ('acid bass') or a
    blueprint dict. snapshot: send the voice's CC snapshot at time 0, which is what
    makes the designed sound; False plays the patch as it loads, to see what a missed
    snapshot sounds like. The voice notes carry cc_snapshot and not_built."""
    from . import sound_design, zoia_voice
    if isinstance(sound, str):
        found = sound_design.find(sound)
        if found is None:
            raise ValueError(f"no sound {sound!r}; sound_design has {', '.join(sound_design.SOUNDS)}")
        name, blueprint = found[0], found[1]["blueprint"]
    else:
        name, blueprint = "voice", sound
    patch, design, voice = zoia_voice.design_voice(blueprint, name.title()[:16], voices, midi_channel,
                                                   zoia_voice.FIRST_CC if first_cc is None else first_cc, bpm)
    audio, report = render(patch, notes, ccs, voice["cc_snapshot"] if snapshot else None, **render_options)
    voice = {**voice, "cpu_estimate_percent": round(design.cpu, 1)}
    return audio, report, voice
