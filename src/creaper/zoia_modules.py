"""creaper's catalogue of ZOIA module types: for each, its options (one byte each in the
patch file), its blocks (the grid buttons: audio and CV inputs and outputs, and knobs),
which options show which blocks, and how a knob's 0..1 maps to real units.

Sources: Empress's Module Index (what each block and option is), and creaper's own
parse of about 310 real patches (the Empress factory set for firmware 5 and public
PatchStorage patches): which block numbers appear in connections, and how many stored
knob values each option combination has. Those checks are what "verified" means here.
The GPL patch decoders were read for facts only; nothing here is copied from them.

Facts the parse established, and the compiler relies on:
- A block number counts every block the type has, hidden ones included: a hidden block
  keeps its number.
- A module stores one value per SHOWN knob block (kind "param"), in ascending block number.
- Pitch is 0.1 a knob unit per octave from A0 (27.5 Hz): a MIDI note n is (n - 21) / 120,
  which is also what MIDI Notes In sends. A CV into a knob adds to the knob's position.
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field
from typing import Callable, Literal

Kind = Literal["audio_in", "audio_out", "param", "cv_out"]


# ------------------------------------------------------------------------------ curves

@dataclass(frozen=True)
class Curve:
    unit: str
    to_knob: Callable[[float], float]       # value in units -> 0..1
    from_knob: Callable[[float], float]     # 0..1 -> value in units


def _clamp(k: float) -> float:
    return min(max(k, 0.0), 1.0)


def _log_or_below(v: float, lo: float) -> float:
    return math.log(v / lo) if v > 0 else -math.inf


def _exp_curve(unit: str, lo: float, hi: float) -> Curve:
    """lo * (hi/lo)^k."""
    r = math.log(hi / lo)
    return Curve(unit, lambda v: _log_or_below(v, lo) / r, lambda k: lo * math.exp(r * k))


def _lin_curve(unit: str, lo: float, hi: float) -> Curve:
    return Curve(unit, lambda v: (v - lo) / (hi - lo), lambda k: lo + (hi - lo) * k)


def _anchor_curve(unit: str, values: list[float], log: bool) -> Curve:
    """Through five values at knob 0, 0.25, 0.5, 0.75, 1 (the display read at those
    points), interpolated linearly or in log between them."""
    ks = [0.0, 0.25, 0.5, 0.75, 1.0]
    f = (lambda v: math.log(v)) if log else (lambda v: v)
    g = (lambda v: math.exp(v)) if log else (lambda v: v)
    fv = [f(max(v, 1e-9)) for v in values]

    def from_knob(k: float) -> float:
        k = _clamp(k)
        i = min(int(k / 0.25), 3)
        t = (k - ks[i]) / 0.25
        return g(fv[i] + (fv[i + 1] - fv[i]) * t)

    def to_knob(v: float) -> float:
        if v < values[0] * (1 - 1e-9):
            return -1.0                      # below the knob's range
        if v > values[-1] * (1 + 1e-9):
            return 2.0                       # above it
        x = f(max(v, 1e-9))
        if x <= fv[0]:
            return 0.0
        if x >= fv[-1]:
            return 1.0
        i = max(bisect.bisect_right(fv, x) - 1, 0)
        i = min(i, 3)
        return ks[i] + 0.25 * (x - fv[i]) / (fv[i + 1] - fv[i])
    return Curve(unit, to_knob, from_knob)


FREQ_TOP = 23999.0
CURVES: dict[str, Curve] = {
    # 27.5 Hz x 2^(10k): the knob is the pitch CV (0.1 an octave from A0); the top is 24 kHz.
    "freq": Curve("Hz", lambda hz: math.log2(hz / 27.5) / 10.0 if hz > 0 else -math.inf,
                  lambda k: min(27.5 * 2 ** (10 * k), FREQ_TOP)),
    # filter resonance: Q = 1000^k (Empress: "1000^CV")
    "q1000": Curve("Q", lambda q: math.log(q) / math.log(1000.0) if q > 0 else -math.inf, lambda k: 1000.0 ** k),
    # Multi Filter Q: 0.1 x 1000^k, 0.1 to 100 (Module Index; the default 0.33 is about Q 1)
    "q01": Curve("Q", lambda q: math.log(q / 0.1) / math.log(1000.0) if q > 0 else -math.inf, lambda k: 0.1 * 1000.0 ** k),
    # envelope and lag times: 1.33 ms to 60 s, exponential (display read at five points; within ~4 %)
    "time60": _exp_curve("ms", 1.33, 60000.0),
    # VCA level, feedback: linear amplitude; 0 = silence, 1 = 0 dB
    "amp": Curve("dB", lambda db: 10 ** (db / 20.0), lambda k: 20 * math.log10(k) if k > 0 else -math.inf),
    # Audio Output and mixer gains: -100 dB to +20 dB, linear in dB (0 dB at 0.8333)
    "gain120": _lin_curve("dB", -100.0, 20.0),
    # OD and Fuzz output gain: dB = 20 ln k
    "outgain": Curve("dB", lambda db: math.exp(db / 20.0), lambda k: 20 * math.log(k) if k > 0 else -math.inf),
    "od_gain": _lin_curve("dB", 0.0, 32.0),
    "fuzz_gain": _lin_curve("dB", 0.0, 40.0),
    # LFO and modulation rates (display at five points)
    "rate40": _anchor_curve("Hz", [0.01, 1.53, 5.4, 15.2, 40.0], log=True),
    # reverb decay (display at five points; the top is infinite)
    "decay": _anchor_curve("s", [0.1, 2.62, 4.12, 8.6, 60.0], log=True),
    # Delay Line time at the 16 s maximum (display at five points)
    "delay16": _anchor_curve("ms", [0.02, 0.6, 18.0, 540.0, 16000.0], log=True),
    "delay2000": _lin_curve("ms", 62.5, 2000.0),
    "percent": _lin_curve("%", 0.0, 100.0),
    "bits": _lin_curve("bits", 0.0, 31.0),
    "pm40": _lin_curve("dB", -40.0, 40.0),
    "pm18": _lin_curve("dB", -18.0, 18.0),
    "pm8": _lin_curve("dB", -8.0, 8.0),
    "threshold80": _lin_curve("dB", -80.0, 0.0),
    "haas": _lin_curve("ms", 2.0, 35.0),
    "lin01": _lin_curve("", 0.0, 1.0),
}


def knob(curve: str, value: float) -> float:
    """value (in the curve's unit) as a knob position, held to the knob's range: for
    builders that limit on purpose. A user's out-of-range value is an error instead."""
    return _clamp(CURVES[curve].to_knob(value))


# ---------------------------------------------------------------------- the data types

@dataclass(frozen=True)
class Block:
    id: int
    name: str
    kind: Kind
    curve: str | None = None
    default: float = 0.0


@dataclass(frozen=True)
class Option:
    name: str
    values: tuple[str, ...]
    default: int = 0
    verified: bool = True


Opts = tuple[int, ...]
Layout = Callable[[Opts], list[Block]]


@dataclass(frozen=True)
class ModuleType:
    key: str
    type_id: int
    name: str
    version: int
    cpu: float
    options: tuple[Option, ...]
    layout: Layout
    saved: Callable[[Opts], bytes] = field(default=lambda o: b"")
    verified: str = "F"
    note: str = ""
    saved_used: int | None = None   # the header's saved-data size when it is less than the stored word (real files: 1)

    def blocks(self, options: Opts) -> list[Block]:
        return self.layout(tuple(options))

    def saved_size(self, options: Opts) -> int:
        return len(self.saved(tuple(options))) if self.saved_used is None else self.saved_used

    def params(self, options: Opts) -> list[Block]:
        return [b for b in self.blocks(options) if b.kind == "param"]

    def block(self, options: Opts, name: str) -> Block:
        shown = self.blocks(options)
        for b in shown:
            if b.name == name:
                return b
        # 'in' and 'out' for a module whose pair is 'in_l'/'in_r'
        alias = {"in": "in_l", "out": "out_l", "in_l": "in", "out_l": "out"}.get(name)
        for b in shown:
            if b.name == alias:
                return b
        raise ValueError(f"{self.name} has no block {name!r} with these options; its blocks: "
                         f"{', '.join(f'{b.name} ({b.kind})' for b in shown)}")


def _row(id: int, name: str, kind: Kind, curve: str | None = None, default: float = 0.0,
         when: Callable[[Opts], bool] | None = None) -> tuple[Block, Callable[[Opts], bool] | None]:
    return Block(id, name, kind, curve, default), when


def _fixed(*rows: tuple[Block, Callable[[Opts], bool] | None]) -> Layout:
    def layout(o: Opts) -> list[Block]:
        return [b for b, when in rows if when is None or when(o)]
    return layout


def _words(*values: int) -> bytes:
    import struct
    return struct.pack(f"<{len(values)}I", *values)


OFF_ON = ("off", "on")
CHANNELS_1_2 = ("mono", "stereo")
CHANNELS_3 = ("1in->1out", "1in->2out", "stereo")
MIDI_CHANNELS = tuple(str(i) for i in range(1, 17))

stereo_in = lambda i: (lambda o: o[i] == 2)               # noqa: E731  (a 3-way channels option: only "stereo" has the second input)
stereo_out = lambda i: (lambda o: o[i] >= 1)              # noqa: E731  (1in->2out and stereo have the second output)
on = lambda i: (lambda o: o[i] == 1)                      # noqa: E731
off = lambda i: (lambda o: o[i] == 0)                     # noqa: E731


def _midi_notes_in(o: Opts) -> list[Block]:
    voices = o[1] + 1
    out = []
    for v in range(voices):
        out.append(Block(4 * v, f"note_{v}", "cv_out"))
        out.append(Block(4 * v + 1, f"gate_{v}", "cv_out"))
        if o[4]:
            out.append(Block(4 * v + 2, f"velocity_{v}", "cv_out"))
        if o[7]:
            out.append(Block(4 * v + 3, f"trigger_{v}", "cv_out"))
    return sorted(out, key=lambda b: b.id)


def _multiplier(o: Opts) -> list[Block]:
    return [Block(i, f"in_{i + 1}", "param", "lin01", 1.0) for i in range(o[0] + 2)] + [Block(8, "cv_out", "cv_out")]


def _adsr_saved(o: Opts) -> bytes:
    # which stages are shown: delay, attack, hold A/D, decay, sustain, hold S/R, release (firmware 5 saves this)
    sustain = 1 if o[3] == 0 else 0
    return _words(o[1], 1, o[2], 1, sustain, o[5] if sustain else 0, sustain)


_LIST: list[ModuleType] = [
    # ------------------------------------------------------------------- interface
    ModuleType("audio_input", 1, "Audio Input", 0, 0.3,
               (Option("channels", ("stereo", "left", "right")),),
               _fixed(_row(0, "out_l", "audio_out", when=lambda o: o[0] in (0, 1)),
                      _row(1, "out_r", "audio_out", when=lambda o: o[0] in (0, 2))),
               note="The pedal's input jacks. From an interface at line level, set the ZOIA's input pad to -12 dB."),
    ModuleType("audio_output", 2, "Audio Output", 0, 1.0,
               (Option("gain_control", OFF_ON, 1), Option("channels", ("stereo", "left", "right"))),
               _fixed(_row(0, "in_l", "audio_in", when=lambda o: o[1] in (0, 1)),
                      _row(1, "in_r", "audio_in", when=lambda o: o[1] in (0, 2)),
                      _row(2, "gain", "param", "gain120", 100 / 120, when=on(0))),
               note="The output jacks. Keep gain control on: it is the patch's master level (0 dB at 0.833)."),
    ModuleType("midi_notes_in", 20, "MIDI Notes In", 0, 0.1,
               (Option("midi_channel", MIDI_CHANNELS), Option("outputs", tuple(str(i) for i in range(1, 9))),
                Option("priority", ("newest", "oldest", "highest", "lowest", "round robin"), verified=False),
                Option("greedy", ("no", "yes")), Option("velocity_output", OFF_ON),
                Option("low_note", tuple(str(i) for i in range(128))),
                Option("high_note", tuple(str(127 - i) for i in range(128)), verified=False),
                Option("trigger_pulse", OFF_ON)),
               _midi_notes_in,
               note="One note/gate pair per voice (note_0, gate_0, ...); note is the pitch CV (0.1 an octave), "
                    "gate is 1 while the key is down. velocity_v and trigger_v with their options."),
    ModuleType("midi_cc_in", 21, "MIDI CC In", 0, 0.1,
               (Option("midi_channel", MIDI_CHANNELS), Option("controller", tuple(str(i) for i in range(128))),
                Option("output_range", ("0..1", "-1..1"), verified=False)),
               _fixed(_row(0, "cv_out", "cv_out")),
               saved=lambda o: _words(0), saved_used=1),
    ModuleType("midi_pitch_bend_in", 86, "MIDI Pitch Bend In", 0, 0.1,
               (Option("midi_channel", MIDI_CHANNELS),),
               _fixed(_row(0, "cv_out", "cv_out")), saved=lambda o: _words(0x2000)),
    ModuleType("midi_clock_in", 82, "MIDI Clock In", 0, 0.1,
               (Option("clock_out", OFF_ON), Option("reset_out", OFF_ON), Option("run_out", OFF_ON),
                Option("beat_modifier", ("1", "2", "3", "4", "6", "12", "1/12", "1/6", "1/4", "1/3", "1/2"), verified=False)),
               _fixed(_row(0, "quarter_out", "cv_out"), _row(1, "clock_out", "cv_out", when=on(0)),
                      _row(2, "reset_out", "cv_out", when=on(1)), _row(3, "run_out", "cv_out", when=on(2))),
               note="Tempo from REAPER's MIDI clock (REAPER must send clock to the ZOIA's port): quarter_out into "
                    "an LFO's or delay's tap input."),
    ModuleType("value", 45, "Value", 0, 0.15,
               (Option("output", ("0..1", "-1..1")),),
               _fixed(_row(0, "value", "param", "lin01", 0.0), _row(1, "cv_out", "cv_out")),
               saved=lambda o: _words(0), note="A constant, or one knob fanned out to many places.", saved_used=1),
    # ------------------------------------------------------------------- sources
    ModuleType("oscillator", 14, "Oscillator", 0, 6.0,
               (Option("waveform", ("sine", "square", "triangle", "sawtooth"), verified=False),
                Option("fm_in", OFF_ON), Option("duty_cycle", OFF_ON), Option("upsampling", ("none", "2x"))),
               _fixed(_row(0, "frequency", "param", "freq", 0.5),
                      _row(1, "fm_in", "audio_in", when=on(1)),
                      _row(2, "duty_cycle", "param", "percent", 0.5, when=on(2)),
                      _row(3, "out", "audio_out")),
               saved=lambda o: _words(0),
               note="6% CPU each: budget voices. A MIDI note into frequency plays it; the knob then transposes "
                    "(0.1 an octave). Upsampling 2x for bright high notes (more CPU).", saved_used=1),
    ModuleType("noise", 38, "Noise", 0, 0.4, (), _fixed(_row(0, "out", "audio_out")),
               note="White noise. One is enough for a patch: fan it out."),
    # ------------------------------------------------------------------- filters, amplitude, mixing
    ModuleType("vca", 7, "VCA", 0, 0.3,
               (Option("channels", CHANNELS_1_2),),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in", when=on(0)),
                      _row(2, "level", "param", "amp", 0.0),
                      _row(3, "out_l", "audio_out"), _row(4, "out_r", "audio_out", when=on(0))),
               note="level is linear amplitude: 0 silent, 1 unity. Leave it at 0 and connect an envelope."),
    ModuleType("sv_filter", 0, "SV Filter", 0, 1.0,
               (Option("lowpass_output", ("on", "off")), Option("highpass_output", OFF_ON),
                Option("bandpass_output", OFF_ON), Option("freq_change", ("smooth", "instant"))),
               _fixed(_row(0, "in", "audio_in"), _row(1, "frequency", "param", "freq", 0.5),
                      _row(2, "resonance", "param", "q1000", 0.0),
                      _row(3, "lowpass", "audio_out", when=off(0)), _row(4, "highpass", "audio_out", when=on(1)),
                      _row(5, "bandpass", "audio_out", when=on(2))),
               note="Cheap to sweep. Frequency takes the pitch CV (0.1 an octave) for envelopes and key tracking. "
                    "freq_change instant for snappy envelopes."),
    ModuleType("multi_filter", 24, "Multi Filter", 0, 0.8,
               (Option("shape", ("lowpass", "hi shelf", "bell", "highpass", "low shelf", "bandpass"), verified=False),),
               _fixed(_row(0, "in", "audio_in"), _row(1, "gain", "param", "pm40", 0.5, when=lambda o: o[0] in (1, 2, 4)),
                      _row(2, "frequency", "param", "freq", 0.5), _row(3, "q", "param", "q01", 0.33),
                      _row(4, "out", "audio_out")),
               note="Static EQ only: it costs a lot of CPU while it moves. Which of shapes 0/3/5 is low-, high- "
                    "or band-pass is not yet checked on a unit (1, 2, 4 are the ones with gain)."),
    ModuleType("audio_panner", 57, "Audio Panner", 0, 1.0,
               (Option("channels", ("1in->2out", "2in->2out")), Option("pan_type", ("equal power", "-4.5 dB", "linear"), verified=False)),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in", when=on(0)),
                      _row(2, "pan", "param", "lin01", 0.5), _row(3, "out_l", "audio_out"), _row(4, "out_r", "audio_out"))),
    ModuleType("audio_balance", 64, "Audio Balance", 0, 0.8,
               (Option("stereo", CHANNELS_1_2),),
               _fixed(_row(0, "in_1", "audio_in"), _row(1, "in_2", "audio_in"), _row(2, "mix", "param", "lin01", 0.5),
                      _row(3, "out", "audio_out"), _row(4, "in_1_r", "audio_in", when=on(0)),
                      _row(5, "in_2_r", "audio_in", when=on(0)), _row(6, "out_r", "audio_out", when=on(0))),
               note="Dry/wet blender: mix 0 = all in_1, 1 = all in_2."),
    # ------------------------------------------------------------------- envelopes, modulation, CV
    ModuleType("adsr", 6, "ADSR", 1, 0.07,
               (Option("retrigger_input", OFF_ON), Option("initial_delay", OFF_ON), Option("hold_attack_decay", OFF_ON),
                Option("sustain_release", ("on", "off")), Option("immediate_release", ("on", "off")),
                Option("hold_sustain_release", OFF_ON), Option("time_scale", ("exponential", "linear"), verified=False)),
               _fixed(_row(0, "gate", "param", "lin01", 0.0), _row(1, "retrigger", "param", "lin01", when=on(0)),
                      _row(2, "delay", "param", "time60", 0.0, when=on(1)),
                      _row(3, "attack", "param", "time60", 0.2),
                      _row(4, "hold_attack_decay", "param", "time60", 0.0, when=on(2)),
                      _row(5, "decay", "param", "time60", 0.5),
                      _row(6, "sustain", "param", "lin01", 0.7, when=off(3)),
                      _row(7, "hold_sustain_release", "param", "time60", 0.0, when=lambda o: o[5] == 1 and o[3] == 0),
                      _row(8, "release", "param", "time60", 0.5, when=off(3)),
                      _row(9, "cv_out", "cv_out")),
               saved=_adsr_saved,
               note="Gate in, 0..1 envelope out. sustain_release off = an attack/decay one-shot that runs to the end "
                    "on any trigger: the shape for sound effects."),
    ModuleType("lfo", 5, "LFO", 0, 0.3,
               (Option("waveform", ("square", "sine", "triangle", "sawtooth", "ramp", "random")),
                Option("swing_control", OFF_ON), Option("output", ("0..1", "-1..1")),
                Option("input", ("cv", "tap", "linear cv")), Option("phase_input", OFF_ON), Option("phase_reset", OFF_ON)),
               _fixed(_row(0, "frequency", "param", "rate40", 0.3, when=lambda o: o[3] in (0, 2)),
                      _row(1, "tap", "param", "lin01", when=lambda o: o[3] == 1),
                      _row(2, "swing", "param", "lin01", 0.5, when=on(1)),
                      _row(3, "cv_out", "cv_out"),
                      _row(4, "phase", "param", "lin01", when=on(4)),
                      _row(5, "phase_reset", "param", "lin01", when=on(5))),
               saved=lambda o: bytes.fromhex("0000000068058d3f"),
               note="output -1..1 for vibrato and other sweeps around the knob's position; 0..1 sweeps upward from it. "
                    "Ramp rises, sawtooth falls."),
    ModuleType("cv_invert", 17, "CV Invert", 0, 0.02, (),
               _fixed(_row(0, "cv_in", "param", "lin01", 0.0), _row(1, "cv_out", "cv_out"))),
    ModuleType("multiplier", 22, "Multiplier", 0, 0.2,
               (Option("inputs", tuple(str(i) for i in range(2, 9))),), _multiplier,
               note="Multiplies CVs: an envelope times velocity, a macro times an LFO (depth control)."),
    ModuleType("slew_limiter", 19, "Slew Limiter", 0, 0.2,
               (Option("control", ("linked", "separate")),),
               _fixed(_row(0, "cv_in", "param", "lin01"), _row(1, "slew_rate", "param", "time60", 0.0, when=off(0)),
                      _row(2, "rising", "param", "time60", 0.0, when=on(0)), _row(3, "falling", "param", "time60", 0.0, when=on(0)),
                      _row(4, "cv_out", "cv_out")),
               note="Linear glide: the note CV through it is portamento."),
    ModuleType("cv_filter", 48, "CV Filter", 0, 0.1,
               (Option("control", ("linked", "separate")),),
               _fixed(_row(0, "cv_in", "param", "lin01"), _row(1, "time_constant", "param", "time60", 0.0, when=off(0)),
                      _row(2, "cv_out", "cv_out"),
                      _row(3, "rise", "param", "time60", 0.0, when=on(0)), _row(4, "fall", "param", "time60", 0.0, when=on(0))),
               verified="F", note="Exponential glide (smoother than Slew Limiter)."),
    ModuleType("sample_and_hold", 10, "Sample and Hold", 0, 0.1,
               (Option("track_and_hold", OFF_ON),),
               _fixed(_row(0, "cv_in", "param", "lin01"), _row(1, "trigger", "param", "lin01"), _row(2, "cv_out", "cv_out")),
               saved=lambda o: _words(0)),
    ModuleType("random", 39, "Random", 0, 0.1,
               (Option("output", ("0..1", "-1..1")), Option("new_value_on_trigger", OFF_ON)),
               _fixed(_row(0, "trigger", "param", "lin01", when=on(1)), _row(1, "cv_out", "cv_out")),
               note="With a trigger: a new random value each time (no two hits alike)."),
    ModuleType("trigger", 52, "Trigger", 0, 0.1, (),
               _fixed(_row(0, "cv_in", "param", "lin01"), _row(1, "cv_out", "cv_out"))),
    ModuleType("cv_delay", 46, "CV Delay", 0, 1.5, (Option("unknown_0", ("0", "1"), verified=False),),
               _fixed(_row(0, "cv_in", "param", "lin01"), _row(1, "delay_time", "param", "time60", 0.3),
                      _row(2, "cv_out", "cv_out"))),
    ModuleType("comparator", 50, "Comparator", 0, 0.04, (Option("output", ("0..1", "-1..1")),),
               _fixed(_row(0, "positive", "param", "lin01"), _row(1, "negative", "param", "lin01"), _row(2, "cv_out", "cv_out"))),
    ModuleType("quantizer", 28, "Quantizer", 0, 1.0, (Option("key_scale_jacks", OFF_ON),),
               _fixed(_row(0, "cv_in", "param", "lin01"), _row(1, "cv_out", "cv_out"),
                      _row(2, "key", "param", "lin01", when=on(0)), _row(3, "scale", "param", "lin01", when=on(0))),
               saved=lambda o: _words(1), saved_used=1),
    ModuleType("env_follower", 12, "Env Follower", 0, 2.5,
               (Option("rise_fall_time", OFF_ON), Option("output_scale", ("log", "linear"), verified=False)),
               _fixed(_row(0, "in", "audio_in"), _row(1, "rise", "param", "time60", 0.1, when=on(0)),
                      _row(2, "fall", "param", "time60", 0.3, when=on(0)), _row(3, "cv_out", "cv_out"))),
    # ------------------------------------------------------------------- delays
    ModuleType("delay_line", 13, "Delay Line", 0, 2.0,
               (Option("max_time", ("1s", "2s", "4s", "8s", "16s", "100ms"), verified=False), Option("tap_tempo_in", ("no", "yes")),
                Option("interpolation", ("on", "off")), Option("cv_input", ("exponential", "linear"), verified=False)),
               _fixed(_row(0, "in", "audio_in"), _row(1, "delay_time", "param", "delay16", 0.5, when=off(1)),
                      _row(2, "modulation", "param", "lin01", when=on(1)), _row(3, "tap", "param", "lin01", when=on(1)),
                      _row(4, "out", "audio_out")),
               saved=lambda o: _words(0xFFFFFFFF),
               note="Wet only, no feedback of its own: connect out back to in for repeats (below 0 dB). The time "
                    "curve is known for max_time 16s only."),
    ModuleType("delay_w_mod", 43, "Delay w/Mod", 0, 10.0,
               (Option("channels", CHANNELS_3), Option("control", ("rate",)),
                Option("type", ("clean", "tape", "old tape", "bbd"), verified=False),
                Option("tap_ratio", ("1:1", "2:3", "1:2", "1:3", "3:8", "1:4", "3:16", "1:8", "1:16", "1:32"), verified=False)),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in", when=stereo_in(0)),
                      _row(2, "delay_time", "param", "delay2000", 0.2),     # in tap mode the tap input (Module Index)
                      _row(3, "feedback", "param", "amp", 0.5), _row(4, "mod_rate", "param", "rate40", 0.2, when=off(1)),
                      _row(5, "tap_mode_5", "param", "lin01", when=on(1)), _row(6, "mod_depth", "param", "lin01", 0.1),
                      _row(7, "mix", "param", "lin01", 0.3),
                      _row(8, "out_l", "audio_out"), _row(9, "out_r", "audio_out", when=stereo_out(0))),
               saved=lambda o: bytes.fromhex("b80b000001000000"),
               note="Dry and wet together (mix). feedback at 0 dB self-oscillates. The delay_time range is from a "
                    "decoder, not yet checked on a unit. Tap mode isn't offered: real patches show its block 5 "
                    "but no unit has said what it is."),
    # ------------------------------------------------------------------- reverbs
    ModuleType("reverb_lite", 79, "Reverb Lite", 0, 6.5,
               (Option("channels", CHANNELS_3),),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in", when=stereo_in(0)),
                      _row(2, "decay", "param", "decay", 0.3), _row(3, "mix", "param", "lin01", 0.3),
                      _row(4, "out_l", "audio_out"), _row(5, "out_r", "audio_out", when=stereo_out(0))),
               note="The cheap reverb: use it unless the reverb is the point. Its decay curve is assumed from the big reverbs'."),
    ModuleType("plate_reverb", 25, "Plate Reverb", 0, 16.7, (),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in"),
                      _row(2, "mix", "param", "lin01", 0.3), _row(3, "decay", "param", "decay", 0.3),
                      _row(4, "out_l", "audio_out"), _row(5, "out_r", "audio_out"),
                      _row(6, "low_eq", "param", "pm8", 0.5), _row(7, "high_eq", "param", "pm8", 0.5)),
               note="Freezes cleanly at full decay. Which of blocks 2 and 3 is mix and which decay is not yet "
                    "checked on a unit."),
    ModuleType("hall_reverb", 74, "Hall Reverb", 0, 17.0, (),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in"),
                      _row(2, "decay", "param", "decay", 0.3), _row(3, "mix", "param", "lin01", 0.3),
                      _row(4, "out_l", "audio_out"), _row(5, "out_r", "audio_out"),
                      _row(6, "low_eq", "param", "pm8", 0.5), _row(7, "lpf", "param", "lin01", 0.7)),
               verified="F"),
    ModuleType("room_reverb", 80, "Room Reverb", 0, 17.0, (),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in"),
                      _row(2, "decay", "param", "decay", 0.2), _row(3, "low_eq", "param", "pm8", 0.5),
                      _row(4, "lpf", "param", "lin01", 0.7), _row(5, "mix", "param", "lin01", 0.3),
                      _row(6, "out_l", "audio_out"), _row(7, "out_r", "audio_out"))),
    ModuleType("ghostverb", 67, "Ghostverb", 0, 24.0,
               (Option("channels", CHANNELS_3),),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in", when=stereo_in(0)),
                      _row(2, "decay", "param", "lin01", 0.5), _row(3, "rate", "param", "lin01", 0.3),
                      _row(4, "resonance", "param", "lin01", 0.3), _row(5, "mix", "param", "lin01", 0.4),
                      _row(6, "out_l", "audio_out"), _row(7, "out_r", "audio_out", when=stereo_out(0))),
               note="Modulated, resonant, eerie: 18-31% CPU, one per patch."),
    ModuleType("diffuser", 78, "Diffuser", 0, 1.7, (),
               _fixed(_row(0, "in", "audio_in"), _row(1, "gain", "param", "amp", 0.7), _row(2, "size", "param", "lin01", 0.3),
                      _row(3, "mod_width", "param", "lin01", 0.2), _row(4, "mod_rate", "param", "lin01", 0.3),
                      _row(5, "out", "audio_out")),
               note="Wet only. Three in a delay's feedback loop smear repeats into a reverb."),
    # ------------------------------------------------------------------- modulation effects
    ModuleType("chorus", 70, "Chorus", 0, 8.0,
               (Option("channels", CHANNELS_3), Option("control", ("rate", "tap", "cv direct")),
                Option("type", ("classic",), verified=False)),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in", when=stereo_in(0)),
                      _row(2, "rate", "param", "rate40", 0.15, when=lambda o: o[1] == 0),
                      _row(3, "tap", "param", "lin01", when=lambda o: o[1] == 1),
                      _row(4, "direct", "param", "lin01", when=lambda o: o[1] == 2),
                      _row(5, "width", "param", "lin01", 0.5), _row(6, "tone_tilt", "param", "pm8", 0.5),
                      _row(7, "mix", "param", "lin01", 0.5),
                      _row(8, "out_l", "audio_out"), _row(9, "out_r", "audio_out", when=stereo_out(0))),
               saved=lambda o: _words(0, 0)),
    ModuleType("vibrato", 71, "Vibrato", 0, 4.0,
               (Option("channels", CHANNELS_3), Option("control", ("rate", "tap", "cv direct")),
                Option("waveform", ("sine", "triangle", "swung sine", "swung"), verified=False)),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in", when=stereo_in(0)),
                      _row(2, "rate", "param", "rate40", 0.2, when=lambda o: o[1] == 0),
                      _row(3, "tap", "param", "lin01", when=lambda o: o[1] == 1),
                      _row(4, "direct", "param", "lin01", when=lambda o: o[1] == 2),
                      _row(5, "width", "param", "lin01", 0.3),
                      _row(6, "out_l", "audio_out"), _row(7, "out_r", "audio_out", when=stereo_out(0))),
               saved=lambda o: _words(0, 0), note="Wet only (pitch wobble)."),
    # ------------------------------------------------------------------- dirt and colour
    ModuleType("bit_crusher", 9, "Bit Crusher", 0, 0.3, (Option("fractions", OFF_ON),),
               _fixed(_row(0, "in", "audio_in"), _row(1, "crushed_bits", "param", "bits", 0.0), _row(2, "out", "audio_out")),
               note="Audible from about 20 bits crushed: the 8-bit grit."),
    ModuleType("aliaser", 3, "Aliaser", 0, 0.6, (),
               _fixed(_row(0, "in", "audio_in"), _row(1, "amount", "param", "lin01", 0.0), _row(2, "out", "audio_out")),
               note="Sample-rate reduction; wants a hot input."),
    ModuleType("od_distortion", 11, "OD & Distortion", 0, 14.2,
               (Option("model", ("plexi", "germ", "classic", "pushed", "edgy"), verified=False),),
               _fixed(_row(0, "in", "audio_in"), _row(1, "input_gain", "param", "od_gain", 0.3),
                      _row(2, "out", "audio_out"), _row(3, "output_gain", "param", "outgain", 0.5)),
               note="Its output is block 2 and output gain block 3 (Fuzz has them the other way round)."),
    ModuleType("fuzz", 66, "Fuzz", 0, 14.1,
               (Option("model", ("efuzzy", "burly", "scoopy", "ugly"), verified=False),),
               _fixed(_row(0, "in", "audio_in"), _row(1, "input_gain", "param", "fuzz_gain", 0.3),
                      _row(2, "output_gain", "param", "outgain", 0.5), _row(3, "out", "audio_out"))),
    ModuleType("ring_modulator", 73, "Ring Modulator", 0, 5.0,
               (Option("waveform", ("sine", "square", "triangle", "sawtooth"), verified=False), Option("ext_audio_in", OFF_ON),
                Option("duty_cycle", OFF_ON), Option("upsampling", ("none", "2x"))),
               _fixed(_row(0, "in", "audio_in"), _row(1, "frequency", "param", "freq", 0.5, when=off(1)),
                      _row(2, "carrier_in", "audio_in", when=on(1)), _row(3, "duty_cycle", "param", "percent", 0.5, when=on(2)),
                      _row(4, "mix", "param", "lin01", 1.0), _row(5, "out", "audio_out")),
               saved=lambda o: _words(0), note="Robots and metal. Blocks 2-4 are from the Module Index order, not yet "
                                               "seen in a real patch.", saved_used=1),
    ModuleType("compressor", 23, "Compressor", 0, 2.4,
               (Option("attack_control", OFF_ON), Option("release_control", OFF_ON), Option("ratio_control", OFF_ON),
                Option("channels", CHANNELS_1_2), Option("sidechain", ("internal", "external"))),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in", when=on(3)),
                      _row(2, "threshold", "param", "threshold80", 0.75),
                      _row(3, "attack", "param", "lin01", 0.3, when=on(0)), _row(4, "release", "param", "lin01", 0.3, when=on(1)),
                      _row(5, "ratio", "param", "lin01", 0.3, when=on(2)),
                      _row(6, "out_l", "audio_out"), _row(7, "out_r", "audio_out", when=on(3)),
                      _row(8, "sidechain_in", "audio_in", when=on(4)))),
    ModuleType("pitch_shifter", 59, "Pitch Shifter", 1, 15.1, (),
               _fixed(_row(0, "in", "audio_in"), _row(1, "pitch_shift", "param", "lin01", 0.5), _row(2, "out", "audio_out")),
               saved=lambda o: _words(1),
               note="15% CPU. The knob's scale (0.1 an octave either side of the middle?) is not yet checked on a unit."),
    ModuleType("tone_control", 42, "Tone Control", 0, 2.2,
               (Option("channels", CHANNELS_1_2), Option("mid_bands", ("1", "2"))),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in", when=on(0)),
                      _row(2, "low_shelf", "param", "pm18", 0.5), _row(3, "mid_gain_1", "param", "pm18", 0.5),
                      _row(4, "mid_freq_1", "param", "freq", 0.5),
                      _row(5, "mid_gain_2", "param", "pm18", 0.5, when=on(1)), _row(6, "mid_freq_2", "param", "freq", 0.6, when=on(1)),
                      _row(7, "high_shelf", "param", "pm18", 0.5),
                      _row(8, "out_l", "audio_out"), _row(9, "out_r", "audio_out", when=on(0)))),
    ModuleType("cabinet_sim", 68, "Cabinet Sim", 0, 7.0,
               (Option("channels", CHANNELS_1_2),
                Option("type", ("4x12 full", "2x12 dark", "2x12 modern", "1x12", "1x8 lofi", "1x12 vintage", "4x12 hifi"), verified=False)),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in", when=on(0)),
                      _row(2, "out_l", "audio_out"), _row(3, "out_r", "audio_out", when=on(0))),
               note="1x8 lofi is a small-speaker band limit for lo-fi sounds."),
    ModuleType("stereo_spread", 53, "Stereo Spread", 0, 1.5,
               (Option("method", ("mid-side", "haas")),),
               _fixed(_row(0, "in_l", "audio_in"), _row(1, "in_r", "audio_in", when=off(0)),
                      _row(2, "side_gain", "param", "lin01", 0.5, when=off(0)),
                      _row(3, "delay_time", "param", "haas", 0.3, when=on(0)),
                      _row(4, "out_l", "audio_out"), _row(5, "out_r", "audio_out"))),
    ModuleType("buffer_delay", 26, "Buffer Delay", 0, 0.2,
               (Option("buffers", tuple(str(i) for i in range(1, 17))),),
               _fixed(_row(0, "in", "audio_in"), _row(1, "out", "audio_out")),
               note="Lines a dry path up with a processed one (one buffer per module on the wet side)."),
    ModuleType("audio_multiply", 8, "Audio Multiply", 0, 0.2, (),
               _fixed(_row(0, "in_1", "audio_in"), _row(1, "in_2", "audio_in"), _row(2, "out", "audio_out"))),
    ModuleType("bit_modulator", 63, "Bit Modulator", 0, 0.8,
               (Option("type", ("xor", "and", "or"), verified=False),),
               _fixed(_row(0, "in_1", "audio_in"), _row(1, "in_2", "audio_in"), _row(2, "out", "audio_out"))),
]

MODULES: dict[str, ModuleType] = {m.key: m for m in _LIST}
_BY_ID = {m.type_id: m for m in _LIST}


def _norm(text: str) -> str:
    return "".join(c for c in text.lower().replace("&", "and").replace("/", "_").replace(" ", "_") if c.isalnum() or c == "_")


_BY_NAME = {_norm(m.name): m for m in _LIST} | {_norm(m.key): m for m in _LIST}
_BY_NAME["od_and_distortion"] = MODULES["od_distortion"]
_BY_NAME["delay_wmod"] = MODULES["delay_w_mod"]


def module_type(ref: str | int) -> ModuleType:
    """A module type by key ('sv_filter'), ZOIA name ('SV Filter') or type number (0)."""
    if isinstance(ref, int):
        if ref in _BY_ID:
            return _BY_ID[ref]
        raise ValueError(f"module type {ref}: creaper's catalogue doesn't have it yet")
    key = _norm(str(ref))
    if key in _BY_NAME:
        return _BY_NAME[key]
    import difflib
    close = difflib.get_close_matches(key, list(MODULES), n=4, cutoff=0.5)
    raise ValueError(f"no module type {ref!r}" + (f": did you mean {', '.join(close)}?" if close
                                                   else f"; the catalogue has {', '.join(MODULES)}"))


def option_bytes(mt: ModuleType, given: dict | None) -> tuple[int, ...]:
    """The 8 option bytes for named options (a label, a byte value, or True/False for an
    off/on option); options left out take their defaults."""
    out = [o.default for o in mt.options] + [0] * (8 - len(mt.options))
    for name, value in (given or {}).items():
        idx = next((i for i, o in enumerate(mt.options) if o.name == name), None)
        if idx is None:
            raise ValueError(f"{mt.name} has no option {name!r}; its options: "
                             f"{', '.join(o.name for o in mt.options) or 'none'}")
        opt = mt.options[idx]
        if isinstance(value, bool):
            label = ("on", "yes") if value else ("off", "no")
            hit = next((i for i, v in enumerate(opt.values) if v in label), None)
            if hit is None:
                raise ValueError(f"{mt.name} option {name}: say one of {', '.join(opt.values)}")
            out[idx] = hit
        elif str(value) in opt.values:
            out[idx] = opt.values.index(str(value))
        elif isinstance(value, int) and 0 <= value < len(opt.values):
            out[idx] = value
        else:
            raise ValueError(f"{mt.name} option {name} = {value!r}: one of {', '.join(opt.values)}")
    return tuple(out)


def catalogue(key: str | None = None) -> dict:
    """What the catalogue holds: every type in brief, or one type in full."""
    if key is None:
        return {m.key: {"name": m.name, "cpu_percent": m.cpu, "verified": m.verified, **({"note": m.note} if m.note else {})}
                for m in _LIST}
    mt = module_type(key)
    defaults = option_bytes(mt, None)
    return {"key": mt.key, "name": mt.name, "cpu_percent": mt.cpu, "verified": mt.verified, "note": mt.note,
            "options": [{"name": o.name, "choices": list(o.values) if len(o.values) <= 16 else f"{o.values[0]}..{o.values[-1]}",
                         "default": o.values[o.default], **({} if o.verified else {"order_unconfirmed": True})}
                        for o in mt.options],
            "blocks_with_default_options": [{"name": b.name, "kind": b.kind, **({"unit": CURVES[b.curve].unit} if b.curve else {})}
                                            for b in mt.blocks(defaults)]}
