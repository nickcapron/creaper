"""A ZOIA patch from a description: modules by role, connections by block name, values
in real units, MIDI CC macros. compile_patch() checks it (CPU, signal paths, feedback,
levels) and returns a zoia.Patch ready to write to the card, with a report of what the
patch does and which CC moves what.

A description is plain data (JSON-able):

    {"name": "Zap Synth",
     "modules": [
       {"id": "keys", "type": "midi_notes_in", "options": {"midi_channel": 1, "trigger_pulse": "on"}},
       {"id": "osc", "type": "oscillator", "options": {"waveform": "square"}},
       {"id": "env", "type": "adsr", "params": {"attack": "2 ms", "decay": "180 ms", "sustain": 0, "release": "60 ms"}},
       {"id": "vca", "type": "vca"},
       {"id": "out", "type": "audio_output"}],
     "connections": [
       ["keys.note_0", "osc.frequency"],
       ["keys.gate_0", "env.gate"],
       ["env.cv_out", "vca.level"],
       ["osc.out", "vca.in"],
       ["vca.out", "out.in_l", "-6 dB"],
       ["vca.out", "out.in_r", "-6 dB"]],
     "macros": [
       {"name": "Pitch drop", "cc": 20, "to": [{"target": "osc.frequency", "from": "+0 st", "to": "+24 st"}]}]}

Block names come from zoia_modules (each module type lists its shown blocks). Values
for a parameter: a number in the block's own unit (Hz, ms, dB, % ...), a string with a
unit ("1.2 kHz", "300 ms", "-6 dB", "40%", "300 Q"), a note name for a pitch ("A2"), a
transposition from the played note ("+12 st": for a frequency a MIDI note also drives),
or {"knob": 0.3} for the raw 0..1 position. Connection strength: "-6 dB", "50%", or a
number of dB; 0 dB (100 %) when left out.

A macro is a MIDI CC In module joined to each target: the target's knob sits at "from"
and the CC (0..127) moves it to "to". The CC In module sends 0..1, so a downward macro
goes through a CV Invert. creaper then shapes a sound with CCs alone, no card trip. A
macro with "smooth": "20 ms" runs the CC through a CV Filter first: a 7-bit CC moves a
5-octave cutoff half a semitone a step, and a resonant filter swept by it stair-steps.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import zoia
from . import zoia_modules as zm

GRID_ROWS, GRID_COLS = 5, 8
CPU_WARN = 75.0           # % estimated: past this, check DSP Usage on the unit
CPU_MAX = 95.0            # % estimated: refused
RESERVED_CCS = range(60, 64)   # the ZOIA's own: bypass/engage (60) and the next three, on its config channel
DB_MIN, DB_MAX = -100.0, 12.0

COLOR_IDS = {name: i for i, name in zoia.COLORS.items()}

_UNITS = {
    "hz": ("Hz", 1.0), "khz": ("Hz", 1000.0),
    "ms": ("ms", 1.0), "s": ("s", 1.0), "sec": ("s", 1.0),
    "db": ("dB", 1.0), "%": ("%", 1.0), "x": ("x", 1.0),
    "q": ("Q", 1.0),                    # filter resonance: '300 Q'
}
_NOTE = re.compile(r"^([A-Ga-g])([#b]?)(-?\d+)$")
_SEMI = {"c": 0, "d": 2, "e": 4, "f": 5, "g": 7, "a": 9, "b": 11}
_QUANTITY = re.compile(r"^([+-]?\d+(?:\.\d+)?)\s*([a-zA-Z%]*)$")
_TRANSPOSE = re.compile(r"^([+-]\d+(?:\.\d+)?)\s*(st|semitones?|oct|octaves?)$", re.I)


class DesignError(ValueError):
    """The description can't become a patch: the message says what to change."""


def note_number(text: str) -> int:
    """'C4' = 60, 'A0' = 21, 'F#3', 'Bb2'."""
    m = _NOTE.match(text.strip())
    if not m:
        raise DesignError(f"{text!r} is not a note name (like A2, C#4, Bb1)")
    letter, accidental, octave = m.groups()
    n = 12 * (int(octave) + 1) + _SEMI[letter.lower()] + {"#": 1, "b": -1, "": 0}[accidental]
    if not 0 <= n <= 127:
        raise DesignError(f"{text}: outside MIDI notes 0-127")
    return n


def pitch_knob(note: int | float) -> float:
    """The knob (and CV) the ZOIA uses for a MIDI note: 0 = A0 (27.5 Hz), 0.1 an octave."""
    return (note - 21) / 120.0


def strength_word(value: Any) -> int:
    """A connection strength as stored: 10000 = 0 dB (100 %), 100 steps a dB."""
    if value is None:
        db = 0.0
    elif isinstance(value, bool):
        raise DesignError(f"connection strength {value!r}: say '-6 dB' or '50%'")
    elif isinstance(value, (int, float)):
        db = float(value)
    else:
        text = str(value).strip().lower().replace(" ", "")
        if text.endswith("%"):
            try:
                pct = float(text[:-1])
            except ValueError:
                raise DesignError(f"connection strength {value!r}: say '-6 dB' or '50%'") from None
            if pct <= 0:
                raise DesignError(f"connection strength {value!r}: a connection is more than 0 % (remove it instead)")
            db = 20 * math.log10(pct / 100.0)
        elif text.endswith("db"):
            try:
                db = float(text[:-2])
            except ValueError:
                raise DesignError(f"connection strength {value!r}: say '-6 dB' or '50%'") from None
        else:
            raise DesignError(f"connection strength {value!r}: say '-6 dB' or '50%'")
    if not DB_MIN <= db <= DB_MAX:
        raise DesignError(f"connection strength {value!r} is {db:.1f} dB: the ZOIA takes {DB_MIN:.0f} to +{DB_MAX:.0f} dB")
    return round(zoia.STRENGTH_MAX + db * 100)


def _db_text(amplitude: float) -> str:
    """An amplitude (1 = unity) as a connection strength."""
    return f"{20 * math.log10(max(amplitude, 1e-5)):.2f} dB"


def _db(word: int) -> float:
    return (word - zoia.STRENGTH_MAX) / 100.0


def _in_unit(number: float, unit: str, curve: zm.Curve, what: str) -> float:
    """number+unit converted to the curve's own unit."""
    if not unit:
        return number
    key = unit.lower()
    if key not in _UNITS:
        raise DesignError(f"{what}: unknown unit {unit!r}")
    base, scale = _UNITS[key]
    value = number * scale
    if base == curve.unit:
        return value
    if base == "s" and curve.unit == "ms":
        return value * 1000.0
    if base == "ms" and curve.unit == "s":
        return value / 1000.0
    raise DesignError(f"{what} is set in {curve.unit or 'a 0-1 knob'}, not {base}")


def knob_value(block: zm.Block, value: Any, what: str, played: bool = False) -> float:
    """A parameter value (see the module docstring) as the knob position 0..1.
    played: a MIDI note also drives this block, so '+12 st' is an offset from it."""
    curve = zm.CURVES.get(block.curve) if block.curve else None
    if curve is not None and curve.unit == "":
        curve = None                      # a plain 0-1 knob: numbers are positions, '40%' too
    pitch = block.curve == "freq"
    number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if played and pitch and number:
        raise DesignError(f"{what}: a MIDI note drives this pitch, so a number would add to it; give an offset "
                          f"like '+12 st' or {{'knob': 0}}")
    if number and block.curve in AMPLITUDE_CURVES:
        raise DesignError(f"{what}: say '-6 dB' (or '0 dB' for unity) or {{'knob': 0}} for closed; a bare {value!r} "
                          f"is ambiguous here (0 would be 0 dB, full open)")
    if isinstance(value, dict):
        if set(value) != {"knob"}:
            raise DesignError(f"{what}: a dict value is {{'knob': 0..1}}")
        try:
            k = float(value["knob"])
        except (TypeError, ValueError):
            raise DesignError(f"{what}: {{'knob': ...}} takes a number 0..1") from None
    elif isinstance(value, bool):
        k = 1.0 if value else 0.0
    elif isinstance(value, (int, float)):
        k = curve.to_knob(float(value)) if curve else float(value)
    else:
        text = str(value).strip()
        t = _TRANSPOSE.match(text)
        if t:
            amount, unit = float(t.group(1)), t.group(2).lower()
            semis = amount * (12 if unit.startswith("oct") else 1)
            if not played:
                raise DesignError(f"{what}: {text} is an offset from a played note, and no MIDI note drives this knob "
                                  f"at full strength; give a note name (A2) or a frequency")
            if semis < 0:
                raise DesignError(f"{what}: {text} is below the played note, and the knob starts at it. Add a "
                                  f"cv_invert with params {{'cv_in': {{'knob': {-semis / 120:.4f}}}}} (0.1 an octave) "
                                  f"and connect its cv_out to this block: it sends the negative of its knob")
            k = semis / 120.0          # with a note on the input the knob adds to it: 0.1 an octave
        elif _NOTE.match(text):
            if not pitch:
                raise DesignError(f"{what} is not a pitch: {text} means nothing there")
            k = pitch_knob(note_number(text))
            if played:
                raise DesignError(f"{what}: a MIDI note drives this pitch; give an offset like '+12 st', not {text}")
        else:
            q = _QUANTITY.match(text.replace(",", ""))
            if not q:
                raise DesignError(f"{what}: can't read {value!r} (a number, '300 ms', '1.2 kHz', '-6 dB', '300 Q', 'A2', '+12 st' or {{'knob': 0.4}})")
            number, unit = float(q.group(1)), q.group(2)
            if curve is None:
                if unit not in ("", "%"):
                    raise DesignError(f"{what} is a plain 0-1 control; {value!r} has a unit")
                k = number / 100.0 if unit == "%" else number
            else:
                if played and pitch:
                    raise DesignError(f"{what}: a MIDI note drives this pitch, so {value!r} would add to it; give an "
                                      f"offset like '+12 st'")
                k = curve.to_knob(_in_unit(number, unit, curve, what))
    if not -1e-9 <= k <= 1.0 + 1e-9:
        span = f" ({describe_knob(block, 0.0)} to {describe_knob(block, 1.0)})" if curve is not None else " (0 to 1)"
        raise DesignError(f"{what}: {value!r} is outside the knob's range{span}")
    return min(max(k, 0.0), 1.0)


def describe_knob(block: zm.Block, k: float) -> str:
    curve = zm.CURVES.get(block.curve) if block.curve else None
    if curve is None:
        return f"{k:.3f}"
    v = curve.from_knob(k)
    if curve.unit == "Hz" and v >= 1000:
        return f"{v / 1000:.2f} kHz"
    if curve.unit == "ms" and v >= 1000:
        return f"{v / 1000:.2f} s"
    return f"{v:.3g} {curve.unit}".strip()


# ------------------------------------------------------------------------ the compiler

AMPLITUDE_CURVES = {"amp", "outgain"}       # a bare 0 here would read as 0 dB: full open
PASS_THROUGH = {"slew_limiter", "cv_filter", "cv_delay", "sample_and_hold", "quantizer"}   # CV in -> same CV out
SOURCES = {"oscillator", "noise", "audio_input"}       # make sound whatever their inputs


def _label(text: Any) -> str:
    """A module or macro name the ZOIA can show: its characters only, 16 of them."""
    clean = re.sub(r"[^A-Za-z0-9 .-]+", " ", str(text)).strip()
    return re.sub(r" +", " ", clean)[: zoia.NAME_BYTES].rstrip() or "creaper"


def _add_connection(conns: list, c: tuple, what: str) -> None:
    src, sb, dst, db_, _ = c
    for o in conns:
        if o[0] is src and o[1].id == sb.id and o[2] is dst and o[3].id == db_.id:
            raise DesignError(f"{what}: {src.id}.{sb.name} to {dst.id}.{db_.name} is already connected "
                              f"(the ZOIA holds one connection per pair: set its strength instead)")
    conns.append(c)


def _played(conns: list) -> set[tuple[str, int]]:
    """Knobs a MIDI note drives at full strength, directly or through glide and the like:
    their value is an offset from the note."""
    out: set[tuple[str, int]] = set()
    carriers = {(s.id, sb.id) for s, sb, _, _, _ in conns if s.mt.key == "midi_notes_in" and sb.name.startswith("note")}
    changed = True
    while changed:
        changed = False
        for s, sb, d, db_, w in conns:
            if (s.id, sb.id) in carriers and w == zoia.STRENGTH_MAX and (d.id, db_.id) not in out:
                out.add((d.id, db_.id))
                changed = True
                if d.mt.key in PASS_THROUGH and db_.name == "cv_in":
                    for b in d.mt.blocks(d.options):
                        if b.kind == "cv_out":
                            carriers.add((d.id, b.id))
    return out


@dataclass
class _Placed:
    id: str
    mt: zm.ModuleType
    options: tuple[int, ...]
    knobs: dict[int, float]           # block id -> 0..1
    name: str
    color: int
    page: int = 0
    position: int = 0
    index: int = 0

    @property
    def width(self) -> int:
        return len(self.mt.blocks(self.options))


@dataclass
class Report:
    name: str
    modules: list[dict] = field(default_factory=list)
    connections: list[dict] = field(default_factory=list)
    macros: list[dict] = field(default_factory=list)
    cpu: float = 0.0
    pages: int = 1
    warnings: list[str] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        out = {"name": self.name, "cpu_estimate_percent": round(self.cpu, 1), "pages": self.pages,
               "modules": self.modules, "connections": self.connections}
        if self.macros:
            out["macros"] = self.macros
        if self.warnings:
            out["warnings"] = self.warnings
        if self.unverified:
            out["unverified"] = self.unverified
        return out


def _default_color(mt: zm.ModuleType, options: tuple[int, ...]) -> int:
    kinds = {b.kind for b in mt.blocks(options)}
    if mt.key in ("audio_output", "audio_input"):
        return COLOR_IDS["red"]
    if mt.key.startswith("midi_") or mt.key in ("pushbutton", "stompswitch"):
        return COLOR_IDS["white"]
    if "audio_in" in kinds and "audio_out" in kinds:
        return COLOR_IDS["aqua"] if mt.key in ("vca", "audio_mixer", "audio_panner", "audio_balance") else COLOR_IDS["magenta"]
    if "audio_out" in kinds:
        return COLOR_IDS["blue"]
    return COLOR_IDS["yellow"]


def _ref(text: str, placed: dict[str, _Placed], what: str) -> tuple[_Placed, zm.Block]:
    if not isinstance(text, str) or "." not in text:
        raise DesignError(f"{what} {text!r}: write module.block, like 'osc.audio_out'")
    mid, bname = text.split(".", 1)
    if mid not in placed:
        raise DesignError(f"{what} {text!r}: no module {mid!r} (modules: {', '.join(placed)})")
    p = placed[mid]
    try:
        return p, p.mt.block(p.options, bname)
    except ValueError as e:
        raise DesignError(f"{what} {text!r}: {e}") from None


def _layout(mods: list[_Placed], pinned_pages: dict[str, int]) -> int:
    """Grid positions, page by page, left to right; a module of 8 buttons or fewer stays
    on one row (the ZOIA wraps a wider one onto the next rows). Returns the page count."""
    page, cursor = 0, 0
    used: dict[int, int] = {}
    for p in mods:
        w = p.width
        if w > GRID_ROWS * GRID_COLS:
            raise DesignError(f"module {p.id} has {w} buttons: a page holds {GRID_ROWS * GRID_COLS}")
        want = pinned_pages.get(p.id)
        if want is not None and want != page:
            if want < page:
                raise DesignError(f"module {p.id} is pinned to page {want}, but earlier modules already filled it: order the modules by page")
            page, cursor = want, used.get(want, 0)
        col = cursor % GRID_COLS
        if w <= GRID_COLS and col + w > GRID_COLS:
            cursor += GRID_COLS - col            # next row
        elif w > GRID_COLS and col:
            cursor += GRID_COLS - col            # a wide module starts a row
        if cursor + w > GRID_ROWS * GRID_COLS:
            page, cursor = page + 1, 0
        if page >= zoia.PAGES:
            raise DesignError(f"the patch needs more than {zoia.PAGES} pages")
        p.page, p.position = page, cursor
        cursor += w
        used[page] = cursor
    return page + 1


SMOOTH_DEFAULT = "20 ms"      # a macro's "smooth": True: long enough to hide 7-bit steps, short enough to play


def _smoother(mac: dict, ccmod: _Placed, out_block: zm.Block, placed: dict[str, _Placed], mods: list[_Placed],
              conns: list, mname: str) -> tuple[_Placed, zm.Block, str | None]:
    """A macro's "smooth": a CV Filter (0.1 % CPU) after its MIDI CC In, so the targets
    glide between the CC's 128 steps. Returns what the targets connect from (the filter,
    or the CC In itself when the macro is not smoothed) and the smoothing time as text."""
    value = mac.get("smooth")
    if value is None or value is False:
        return ccmod, out_block, None
    if value is True:
        value = SMOOTH_DEFAULT
    f_mt = zm.module_type("cv_filter")
    f_opts = zm.option_bytes(f_mt, None)
    tc, cv_in = f_mt.block(f_opts, "time_constant"), f_mt.block(f_opts, "cv_in")
    out = [b for b in f_mt.blocks(f_opts) if b.kind == "cv_out"][0]
    knobs = {b.id: b.default for b in f_mt.params(f_opts)}
    knobs[tc.id] = knob_value(tc, value, f"macro {mname} smooth")
    knobs[cv_in.id] = 0.0                                   # the CC alone sets where it goes
    fkey = ccmod.id + "_smooth"
    while fkey in placed:
        fkey += "_"
    filt = _Placed(fkey, f_mt, f_opts, knobs, _label(mname[:9] + " smooth"), COLOR_IDS["white"])
    placed[fkey] = filt
    mods.append(filt)
    _add_connection(conns, (ccmod, out_block, filt, cv_in, zoia.STRENGTH_MAX), f"macro {mname}")
    return filt, out, describe_knob(tc, knobs[tc.id])


def compile_patch(spec: dict) -> tuple[zoia.Patch, Report]:
    """The description as a patch, and what it does. DesignError for anything the ZOIA
    can't load or that would be a broken sound."""
    if not isinstance(spec, dict):
        raise DesignError("the description is a dict with name, modules, connections, macros")
    name = str(spec.get("name") or "creaper")
    report = Report(name=name)
    patch = zoia.Patch()
    try:
        patch.name = name
    except ValueError as e:
        raise DesignError(str(e)) from None

    placed: dict[str, _Placed] = {}
    pinned: dict[str, int] = {}
    for i, m in enumerate(spec.get("modules") or []):
        if not isinstance(m, dict) or "id" not in m or "type" not in m:
            raise DesignError(f"module {i}: give id and type, like {{'id': 'osc', 'type': 'oscillator'}}")
        mid = str(m["id"])
        if mid in placed:
            raise DesignError(f"two modules are called {mid!r}")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", mid):
            raise DesignError(f"module id {mid!r}: letters, digits and _ (it is used as id.block)")
        try:
            mt = zm.module_type(m["type"])
            if m.get("options") is not None and not isinstance(m.get("options"), dict):
                raise ValueError("options is a dict of option names and values")
            options = zm.option_bytes(mt, m.get("options") or {})
        except ValueError as e:
            raise DesignError(f"module {mid}: {e}") from None
        color = m.get("color")
        if color is None:
            color = _default_color(mt, options)
        elif isinstance(color, str):
            if color not in COLOR_IDS:
                raise DesignError(f"module {mid}: colour {color!r} (one of {', '.join(COLOR_IDS)})")
            color = COLOR_IDS[color]
        elif isinstance(color, bool) or not isinstance(color, int) or color not in zoia.COLORS:
            raise DesignError(f"module {mid}: colour {color!r} (1-15, or one of {', '.join(COLOR_IDS)})")
        label = _label(m.get("name") or mid.replace("_", " "))
        knobs = {b.id: b.default for b in mt.params(options)}
        placed[mid] = _Placed(mid, mt, options, knobs, label, int(color))
        if "page" in m:
            if isinstance(m["page"], bool) or not isinstance(m["page"], int) or not 0 <= m["page"] <= 63:
                raise DesignError(f"module {mid}: page {m['page']!r} (a number 0-63)")
            pinned[mid] = m["page"]
        if mt.verified != "F":
            report.unverified.append(f"{mid}: {mt.name} is not yet checked against real patches ({mt.verified})")
        for opt, byte in zip(mt.options, options):
            if not opt.verified and (m.get("options") or {}).get(opt.name) is not None:
                report.unverified.append(f"{mid}: option {opt.name}={opt.values[byte] if byte < len(opt.values) else byte} "
                                         f"may be a different choice on the unit (its order isn't confirmed)")
    if not placed:
        raise DesignError("the patch has no modules")

    # connections
    conns: list[tuple[_Placed, zm.Block, _Placed, zm.Block, int]] = []
    for i, c in enumerate(spec.get("connections") or []):
        if not isinstance(c, (list, tuple)) or len(c) not in (2, 3):
            raise DesignError(f"connection {i}: [from, to] or [from, to, strength]")
        src, sb = _ref(c[0], placed, f"connection {i} from")
        dst, db_ = _ref(c[1], placed, f"connection {i} to")
        if sb.kind not in ("audio_out", "cv_out"):
            raise DesignError(f"connection {i}: {c[0]} is an input ({sb.kind}); a connection starts at an output")
        if db_.kind not in ("audio_in", "param"):
            raise DesignError(f"connection {i}: {c[1]} is an output; a connection ends at an input or a knob")
        if (sb.kind == "audio_out") != (db_.kind == "audio_in"):
            raise DesignError(f"connection {i}: {c[0]} is {'audio' if sb.kind == 'audio_out' else 'a control (CV)'} and "
                              f"{c[1]} takes {'audio' if db_.kind == 'audio_in' else 'a control (CV)'}: the ZOIA joins audio "
                              f"to audio and CV to knobs only (audio drives a knob through an Env Follower)")
        word = strength_word(c[2] if len(c) == 3 else None)
        _add_connection(conns, (src, sb, dst, db_, word), f"connection {i}")
    played = _played(conns)

    # parameters (after connections: a pitch a note drives takes '+12 st')
    driven = {(d.id, db_.id) for _, _, d, db_, _ in conns}
    set_by_user: set[tuple[str, int]] = set()
    for m in spec.get("modules") or []:
        p = placed[str(m["id"])]
        params = m.get("params") or {}
        if not isinstance(params, dict):
            raise DesignError(f"module {p.id}: params is a dict of block names and values")
        for bname, value in params.items():
            try:
                b = p.mt.block(p.options, bname)
            except ValueError as e:
                raise DesignError(f"module {p.id}: {e}") from None
            if b.kind != "param":
                raise DesignError(f"module {p.id}: {bname} is an {b.kind.replace('_', ' ')}, not a knob")
            p.knobs[b.id] = knob_value(b, value, f"{p.id}.{bname}", played=(p.id, b.id) in played)
            set_by_user.add((p.id, b.id))
    # a knob a note or an envelope drives starts at 0 unless set: its default would add to the CV
    # (an oscillator's 0.5 is five octaves over the note; a Multiplier's 1.0 hides the envelope)
    for (mid, bid) in driven - set_by_user:
        p = placed[mid]
        if (mid, bid) in played or p.mt.key == "multiplier":
            p.knobs[bid] = 0.0
        elif p.mt.key == "oscillator" and p.mt.block(p.options, "frequency").id == bid:
            report.warnings.append(f"{mid}.frequency gets a control but no value: its default "
                                   f"({describe_knob(p.mt.block(p.options, 'frequency'), p.knobs[bid])}) adds to it. "
                                   f"A note at full strength starts it at the note; otherwise set it")

    # macros: MIDI CC In -> targets
    mods = list(placed.values())
    used_ccs: dict[tuple[int, int], str] = {}
    for i, mac in enumerate(spec.get("macros") or []):
        if not isinstance(mac, dict) or "cc" not in mac or not isinstance(mac.get("to"), list) or not mac["to"]:
            raise DesignError(f"macro {i}: give name, cc and to=[{{target, from, to}}]")
        try:
            cc, channel = int(mac["cc"]), int(mac.get("channel", spec.get("midi_channel", 1)))
        except (TypeError, ValueError):
            raise DesignError(f"macro {i}: cc and channel are numbers") from None
        mname = _label(mac.get("name") or f"CC {cc}")
        if not 0 <= cc <= 119:
            raise DesignError(f"macro {mname}: CC {cc}: 0-119 (120-127 are MIDI's channel messages: all notes off and the like)")
        if not 1 <= channel <= 16:
            raise DesignError(f"macro {mname}: MIDI channel {channel} (1-16)")
        if (channel, cc) in used_ccs:
            raise DesignError(f"macros {used_ccs[(channel, cc)]!r} and {mname!r} both use CC {cc} on channel {channel}")
        used_ccs[(channel, cc)] = mname
        if cc in RESERVED_CCS:
            report.warnings.append(f"macro {mname}: CC {cc} is one the ZOIA keeps for itself on its config channel "
                                   f"(60 engages/bypasses it); pick another unless that channel differs")
        key = f"cc{cc}"
        while key in placed:
            key += "_"
        try:
            cc_mt = zm.module_type("midi_cc_in")
            cc_opts = zm.option_bytes(cc_mt, {"midi_channel": channel, "controller": cc})
        except ValueError as e:
            raise DesignError(f"macro {mname}: {e}") from None
        ccmod = _Placed(key, cc_mt, cc_opts, {b.id: b.default for b in cc_mt.params(cc_opts)}, mname, COLOR_IDS["white"])
        placed[key] = ccmod
        mods.append(ccmod)
        out_block = [b for b in cc_mt.blocks(cc_opts) if b.kind == "cv_out"][0]
        feed, feed_block, smooth = _smoother(mac, ccmod, out_block, placed, mods, conns, mname)   # the CC, or its CV Filter
        inverter: tuple[_Placed, zm.Block, zm.Block] | None = None
        targets = []
        seen_targets: set[str] = set()
        for t in mac["to"]:
            if not isinstance(t, dict) or not isinstance(t.get("target"), str) or "to" not in t:
                raise DesignError(f"macro {mname}: each target is {{'target': 'id.block', 'from': v, 'to': v}}")
            if t["target"] in seen_targets:
                raise DesignError(f"macro {mname} names {t['target']} twice")
            seen_targets.add(t["target"])
            tp, tb = _ref(t["target"], placed, f"macro {mname} target")
            if tb.kind != "param":
                raise DesignError(f"macro {mname}: {t.get('target')} is not a knob")
            is_played = (tp.id, tb.id) in played
            lo = knob_value(tb, t.get("from"), f"macro {mname} from", played=is_played) if "from" in t else tp.knobs[tb.id]
            hi = knob_value(tb, t["to"], f"macro {mname} to", played=is_played)
            span = hi - lo
            if abs(span) < 1e-4:
                raise DesignError(f"macro {mname}: from and to are the same on {t.get('target')}")
            tp.knobs[tb.id] = lo
            source, sblock = feed, feed_block
            if span < 0:
                if inverter is None:
                    inv_mt = zm.module_type("cv_invert")
                    inv_opts = zm.option_bytes(inv_mt, None)
                    ikey = key + "_inv"
                    while ikey in placed:
                        ikey += "_"
                    inv = _Placed(ikey, inv_mt, inv_opts, {b.id: b.default for b in inv_mt.params(inv_opts)},
                                  _label(mname[:12] + " inv"), COLOR_IDS["white"])
                    placed[ikey] = inv
                    mods.append(inv)
                    ib = [b for b in inv_mt.blocks(inv_opts) if b.kind == "param"][0]
                    ob = [b for b in inv_mt.blocks(inv_opts) if b.kind == "cv_out"][0]
                    _add_connection(conns, (feed, feed_block, inv, ib, zoia.STRENGTH_MAX), f"macro {mname}")
                    inverter = (inv, ib, ob)
                source, sblock = inverter[0], inverter[2]
            _add_connection(conns, (source, sblock, tp, tb, strength_word(f"{abs(span) * 100:.4f}%")), f"macro {mname}")
            targets.append({"target": t["target"], "from": describe_knob(tb, lo), "to": describe_knob(tb, hi)})
        entry: dict[str, Any] = {"name": mname, "cc": cc, "channel": channel, "targets": targets}
        if smooth:
            entry["smooth"] = smooth
        report.macros.append(entry)

    # placement, then the file's own records
    report.pages = _layout(mods, pinned)
    for i, p in enumerate(mods):
        p.index = i
    colors = []
    for p in mods:
        saved = p.mt.saved(p.options)
        params = [round(p.knobs[b.id] * zoia.PARAM_MAX) for b in p.mt.params(p.options)]
        mod = zoia.Module(type_id=p.mt.type_id, version=p.mt.version, page=p.page,
                          old_color=zoia.OLD_COLOR.get(p.color, p.color), position=p.position,
                          saved_size=p.mt.saved_size(p.options), options=list(p.options), params=params, saved=saved)
        try:
            mod.name = p.name
        except ValueError as e:
            raise DesignError(f"module {p.id}: {e}") from None
        patch.modules.append(mod)
        colors.append(p.color)
        report.modules.append({"id": p.id, "type": p.mt.name, "page": p.page, "position": p.position, "buttons": p.width,
                               **{"knobs": {b.name: describe_knob(b, p.knobs[b.id]) for b in p.mt.params(p.options)}}})
    patch.colors = colors
    for src, sb, dst, db_, word in conns:
        patch.connections.append(zoia.Connection(src.index, sb.id, dst.index, db_.id, word))
        report.connections.append({"from": f"{src.id}.{sb.name}", "to": f"{dst.id}.{db_.name}", "db": round(_db(word), 2)})
    names = spec.get("page_names") or []
    for i in range(report.pages):
        text = str(names[i]) if i < len(names) else ""
        try:
            patch.page_names.append(zoia._raw_text(text, "page name"))
        except ValueError as e:
            raise DesignError(str(e)) from None

    report.cpu = sum(p.mt.cpu for p in mods)
    _check(mods, conns, report)
    try:
        zoia.build(patch)
    except ValueError as e:
        raise DesignError(str(e)) from None
    return patch, report


def _check(mods: list[_Placed], conns: list, report: Report) -> None:
    """Problems a listener would hear, or the unit would refuse."""
    if report.cpu > CPU_MAX:
        raise DesignError(f"estimated CPU {report.cpu:.0f}%: the ZOIA stops at 100% (and the connections cost some too). "
                          f"Use cheaper modules (Reverb Lite for Plate/Hall, fewer voices, one shared effects chain)")
    if report.cpu > CPU_WARN:
        report.warnings.append(f"estimated CPU {report.cpu:.0f}%: check Config > DSP Usage on the unit before trusting it")

    audio_edges: dict[str, list[tuple[str, int]]] = {}
    into: dict[tuple[str, int], list[int]] = {}
    for src, sb, dst, db_, word in conns:
        if sb.kind == "audio_out" and db_.kind == "audio_in":
            audio_edges.setdefault(src.id, []).append((dst.id, word))
            into.setdefault((dst.id, db_.id), []).append(word)

    outputs = [p.id for p in mods if p.mt.key == "audio_output"]
    if not outputs:
        report.warnings.append("no Audio Output module: the patch is silent")
    sources = [p.id for p in mods
               if p.mt.key in SOURCES or (any(b.kind == "audio_out" for b in p.mt.blocks(p.options))
                                          and not any(b.kind == "audio_in" for b in p.mt.blocks(p.options)))]
    reached: set[str] = set()
    stack = list(sources)
    while stack:
        m = stack.pop()
        if m in reached:
            continue
        reached.add(m)
        stack.extend(d for d, _ in audio_edges.get(m, []))
    if outputs and not any(o in reached for o in outputs):
        report.warnings.append("no sound source reaches an Audio Output: the patch is silent")
    for p in mods:
        blocks = p.mt.blocks(p.options)
        has_in = any(b.kind == "audio_in" for b in blocks)
        has_out = any(b.kind == "audio_out" for b in blocks)
        if has_in and has_out and p.id not in reached and p.mt.key not in SOURCES:
            report.warnings.append(f"{p.id} ({p.mt.name}) gets no sound: connect its input or remove it (it still costs {p.mt.cpu}% CPU)")
        if has_out and p.mt.key != "audio_output" and p.id in reached and not audio_edges.get(p.id):
            report.warnings.append(f"{p.id} ({p.mt.name}) makes sound that goes nowhere")

    for (mid, bid), words in into.items():
        amp = sum(10 ** (_db(w) / 20) for w in words)
        if len(words) > 1 and amp > 1.01:
            report.warnings.append(f"{len(words)} sounds sum into {mid} at up to {20 * math.log10(amp):+.1f} dB: "
                                   f"lower each connection (about {-20 * math.log10(len(words)):.0f} dB each) or it clips")

    # feedback: a loop of audio connections whose gains multiply to 0 dB or more grows until it clips
    order = {p.id: i for i, p in enumerate(mods)}
    loops = sorted(_loud_loops(audio_edges, order), key=lambda x: -x[0])
    for gain, path in loops[:LOOP_WARNINGS]:
        report.warnings.append(f"feedback loop {path} at {gain:+.1f} dB of connections: below 0 dB, with a filter "
                               f"in it, or it runs away (module gains add to this)")
    if len(loops) > LOOP_WARNINGS:
        report.warnings.append(f"and {len(loops) - LOOP_WARNINGS} more feedback loops at 0 dB or more: lower the "
                               f"connections between these modules, then compile again")


LOOP_WARNINGS = 12       # the loudest loops named one by one; past that, a count
LOOP_ROUNDS = 4          # searches again after taking out the loops found: for a loud loop a louder one hid


def _loud_loops(audio_edges: dict[str, list[tuple[str, int]]], order: dict[str, int]) -> list[tuple[float, str]]:
    """Every loop of audio connections whose strengths add to 0 dB or more, once per set of
    modules at its loudest: (dB, 'a > b > c > a'), each loop written from its first module.

    Gains are the stored words less 0 dB, whole hundredths of a dB, so 'at or over 0 dB'
    is exact. A module into itself and two modules into each other come from one pass over
    the connections. Longer loops come from a best-gain search from each module that sits
    in a tangle of three or more (Bellman-Ford's relaxation, step by step): the loudest
    walk of k connections from the module back to it, for k up to the tangle's size. A
    closed walk at 0 dB or more holds at least one loop at 0 dB or more, so each such walk
    is split into its loops and the loud ones kept. The search costs modules x modules x
    connections, with no budget: a dense patch is checked whole. Then the connections of
    the loops found are taken out and the search runs again, LOOP_ROUNDS times at most, for
    a loud loop that a louder one in the same tangle hid. A patch with a loud loop always
    gets at least one warning."""
    gain: dict[tuple[str, str], int] = {}
    for src, outs in audio_edges.items():
        for dst, word in outs:
            g = word - zoia.STRENGTH_MAX
            if (src, dst) not in gain or g > gain[(src, dst)]:
                gain[(src, dst)] = g             # two connections between a pair: the louder one
    loudest: dict[frozenset, tuple[int, list[str]]] = {}

    def keep(cycle: list[str]) -> bool:
        """A loop (its modules in order, the first not repeated): kept if loud and new or louder."""
        g = sum(gain[(cycle[i], cycle[(i + 1) % len(cycle)])] for i in range(len(cycle)))
        if g < 0:
            return False
        first = min(range(len(cycle)), key=lambda i: order.get(cycle[i], 0))
        cycle = cycle[first:] + cycle[:first]
        key = frozenset(cycle)
        if key in loudest and loudest[key][0] >= g:
            return False
        loudest[key] = (g, cycle)
        return True

    for (a, b), g in gain.items():               # one pass: self-loops and pairs
        if a == b:
            keep([a])
        elif order.get(a, 0) < order.get(b, 0) and (b, a) in gain:
            keep([a, b])

    edges = {e: g for e, g in gain.items() if e[0] != e[1]}
    for _ in range(LOOP_ROUNDS):
        found: list[list[str]] = []
        for group in _tangles(edges):
            inner = [(a, b, g) for (a, b), g in edges.items() if a in group and b in group]
            for start in sorted(group, key=lambda m: order.get(m, 0)):
                for walk in _loud_returns(start, inner, len(group)):
                    found += [c for c in _split(walk) if keep(c)]
        if not found:
            break
        for cycle in found:
            for i in range(len(cycle)):
                edges.pop((cycle[i], cycle[(i + 1) % len(cycle)]), None)
    return [(g / 100.0, " > ".join(cycle + [cycle[0]])) for g, cycle in loudest.values()]


def _tangles(edges: dict[tuple[str, str], int]) -> list[set[str]]:
    """Groups of three or more modules that each reach every other (where loops longer
    than two live)."""
    nxt: dict[str, set[str]] = {}
    for a, b in edges:
        nxt.setdefault(a, set()).add(b)
    reach: dict[str, set[str]] = {}
    for a in nxt:
        seen, stack = set(), [a]
        while stack:
            for b in nxt.get(stack.pop(), ()):
                if b not in seen:
                    seen.add(b)
                    stack.append(b)
        reach[a] = seen
    groups, done = [], set()
    for a in nxt:
        if a in done or a not in reach[a]:
            continue
        group = {a} | {b for b in reach[a] if a in reach.get(b, ())}
        done |= group
        if len(group) >= 3:
            groups.append(group)
    return groups


def _loud_returns(start: str, inner: list[tuple[str, str, int]], size: int) -> list[list[str]]:
    """The loudest walk of k connections from start back to it, for each k up to size
    whose walk adds to 0 dB or more: each as its modules, start first and last."""
    layers: list[dict[str, tuple[int, str | None]]] = [{start: (0, None)}]
    walks = []
    for k in range(1, size + 1):
        prev, cur = layers[-1], {}
        for a, b, g in inner:
            if a in prev:
                total = prev[a][0] + g
                if b not in cur or total > cur[b][0]:
                    cur[b] = (total, a)
        layers.append(cur)
        if not cur:
            break
        if start in cur and cur[start][0] >= 0:
            walk, v = [start], start
            for j in range(k, 0, -1):
                v = layers[j][v][1]
                walk.append(v)
            walks.append(walk[::-1])
    return walks


def _split(walk: list[str]) -> list[list[str]]:
    """A closed walk (first module = last) as the loops it is made of, each without its
    first module repeated."""
    stack: list[str] = []
    at: dict[str, int] = {}
    loops = []
    for v in walk:
        if v in at:
            i = at[v]
            loops.append(stack[i:])
            for u in stack[i:]:
                del at[u]
            del stack[i:]
        at[v] = len(stack)
        stack.append(v)
    return loops


# ------------------------------------------------------------------------ the card

def base_slots(base: str | Path, ignored: list[str] | None = None) -> dict[int, Path]:
    """The patch files in a folder the ZOIA exported, by slot (an empty slot's file too).
    Files for slots past 63, or not 32 KB, are left out (named in ignored)."""
    out: dict[int, Path] = {}
    for f in sorted(Path(base).glob("*.bin")):
        m = zoia.FILE_NAME.match(f.name)
        if m:
            slot = int(m.group(1))
            if slot > 63 or f.stat().st_size != zoia.PATCH_BYTES:
                if ignored is not None:
                    ignored.append(_label(f.name))
                continue
            if slot in out:
                raise DesignError(f"{base} has two files for slot {slot} ({out[slot].name}, {f.name}): export again "
                                  f"into an empty folder")
            out[slot] = f
    return out


def write_bank(dest: str | Path, patches: dict[int, zoia.Patch], base: str | Path | None = None,
               manifest: dict | None = None) -> dict:
    """A NEW folder for the ZOIA's 'Patches from SD': the user's own exported patches
    from base (copied byte for byte, empty slots too) with the given slots replaced. The
    ZOIA imports a whole folder, so a folder without the other slots risks losing them.
    Nothing is ever deleted or overwritten: dest must not exist yet (and is never base);
    the folder is built beside it and renamed into place, so a failure leaves nothing
    half-made to import. manifest (what each new slot is, its CCs) goes in creaper.json."""
    import json
    import shutil
    import tempfile
    dest = Path(dest)
    for slot in patches:
        if not isinstance(slot, int) or not 0 <= slot <= 63:
            raise DesignError(f"slot {slot}: the ZOIA has slots 0-63")
    if dest.exists():
        raise DesignError(f"{dest} already exists: give a new folder name (creaper never writes into an existing "
                          f"folder, so nothing in it can be lost)")
    replaced: dict[int, str] = {}
    copies: dict[int, Path] = {}
    if base is not None:
        base = Path(base)
        if not base.is_dir():
            raise DesignError(f"{base} is not a folder")
        if base.resolve() == dest.resolve() or base.resolve() in dest.resolve().parents:
            raise DesignError("dest is inside the base folder: write the new folder somewhere else (the card's root)")
        ignored: list[str] = []
        copies = base_slots(base, ignored)
        if not copies:
            raise DesignError(f"{base} holds no exported patches (files like 012_zoia_Name.bin): it should be the "
                              f"folder the ZOIA wrote with Config > Patches to SD")
        for slot in patches:
            if slot in copies:
                m = zoia.FILE_NAME.match(copies[slot].name)
                replaced[slot] = _label(m.group(2) if m else copies[slot].stem) if (m and m.group(2)) else "(empty)"
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=f".{dest.name}-", dir=dest.parent))
    except OSError as e:
        raise DesignError(f"can't write in {dest.parent}: {e.strerror or e} (is the card in?)") from None
    try:
        for slot, f in copies.items():
            if slot not in patches:
                shutil.copy2(f, work / f.name)
        written = []
        for slot, patch in sorted(patches.items()):
            fname = zoia.file_name(slot, patch.name or "creaper")
            (work / fname).write_bytes(zoia.build(patch))
            written.append(fname)
        if manifest is not None:
            (work / "creaper.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        work.rename(dest)
    except OSError as e:
        shutil.rmtree(work, ignore_errors=True)
        raise DesignError(f"writing {dest} failed, nothing was left behind: {e.strerror or e}") from None
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    out: dict[str, Any] = {"folder": str(dest), "written": written, "copied": len(copies) - len(replaced),
                           "slots_covered": len(set(copies) | set(patches))}
    if replaced:
        out["replaces"] = {str(k): v for k, v in sorted(replaced.items())}
    if base is not None and ignored:
        out["left_out"] = f"{len(ignored)} file(s) not for slots 0-63 or not 32 KB: " + ", ".join(ignored[:5])
    if base is None:
        out["warning"] = ("only the new patches are in this folder: the ZOIA imports a whole folder, and may clear "
                          "slots it has no file for. Export the unit's patches first and pass that folder as base")
    elif len(copies) < 64:
        out["warning"] = f"the base folder covers {len(copies)} of 64 slots: the rest may be cleared by the import"
    return out
