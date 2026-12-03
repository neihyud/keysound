"""Build settings and how they shape each keystroke. Pure functions, no audio I/O."""

from __future__ import annotations

from dataclasses import dataclass, field, replace

SWITCHES: dict[str, tuple[str, str]] = {
    # id: (pack directory, description)
    "mxBlue": ("cherrymx-blue-pbt", "Cherry MX Blue, clicky"),
    "mxBrown": ("cherrymx-brown-pbt", "Cherry MX Brown, tactile"),
    "mxBlack": ("cherrymx-black-pbt", "Cherry MX Black, linear heavy"),
    "mxRed": ("cherrymx-red-abs", "Cherry MX Red, linear light"),
    "oreo": ("eg-oreo", "EG Oreo, creamy"),
    "crystal": ("eg-crystal-purple", "EG Crystal Purple, crisp click"),
    "topre": ("topre-purple-hybrid-pbt", "Topre Purple, thocky dome"),
    "brownAbs": ("cherrymx-brown-abs", "Cherry MX Brown ABS, soft tactile"),
    "blackAbs": ("cherrymx-black-abs", "Cherry MX Black ABS, muted linear"),
    "moss": ("velvet-moss", "Velvet Moss, creamy lubed linear"),
}
BUILTIN_SWITCHES = frozenset(SWITCHES)

CASES = ("aluminum", "plastic", "wood", "brass")
FOAMS = ("none", "case", "full")
MOUSE_SOUND, MOUSE_GAIN = "KeyA", 0.6  # default mouse click: the pack's KeyA press, a bit softer
MOUSE_SOUNDS = ("KeyA", "Space", "Enter", "Backspace", "Tab", "Escape", "ShiftLeft", "CapsLock")


@dataclass(frozen=True)
class Tone:
    rate: float = 1.0  # playback rate, 1 = original pitch
    gain_db: float = 0.0
    low_shelf_db: float = 0.0
    high_shelf_db: float = 0.0
    low_pass_hz: float = 18000.0
    damp: float = 0.0  # 0..1, how hard the tail is cut

    def stack(self, rate: float = 1.0, gain_db: float = 0.0, low_shelf_db: float = 0.0,
              high_shelf_db: float = 0.0, low_pass_hz: float | None = None, damp: float = 0.0) -> Tone:
        return Tone(
            rate=self.rate * rate,
            gain_db=self.gain_db + gain_db,
            low_shelf_db=self.low_shelf_db + low_shelf_db,
            high_shelf_db=self.high_shelf_db + high_shelf_db,
            low_pass_hz=min(self.low_pass_hz, low_pass_hz) if low_pass_hz else self.low_pass_hz,
            damp=min(1.0, self.damp + damp),
        )


@dataclass(frozen=True)
class Sculpt:
    pitch: float = 0.0  # -1..1 → ±2 semitones
    brightness: float = 0.0  # -1..1 → ±6 dB high shelf
    depth: float = 0.0  # -1..1 → ±6 dB low shelf


@dataclass(frozen=True)
class Build:
    switch: str = "mxBrown"
    case: str = "aluminum"
    foam: str = "case"
    lube: int = 1  # 0..3
    volume: float = 0.6  # 0..2
    sculpt: Sculpt = field(default_factory=Sculpt)

    def validated(self) -> Build:
        if self.switch not in SWITCHES:
            raise ValueError(f"unknown switch {self.switch!r}; choose one of {', '.join(SWITCHES)}")
        if self.case not in CASES:
            raise ValueError(f"unknown case {self.case!r}; choose one of {', '.join(CASES)}")
        if self.foam not in FOAMS:
            raise ValueError(f"unknown foam {self.foam!r}; choose one of {', '.join(FOAMS)}")
        clamp = lambda v, lo, hi: max(lo, min(hi, float(v)))
        return replace(
            self,
            lube=int(clamp(self.lube, 0, 3)),
            volume=clamp(self.volume, 0, 2),
            sculpt=Sculpt(*(clamp(v, -1, 1) for v in (self.sculpt.pitch, self.sculpt.brightness, self.sculpt.depth))),
        )

    @property
    def pack(self) -> str:
        return SWITCHES[self.switch][0]


_CASE = {
    "aluminum": {"rate": 1.03, "high_shelf_db": 2, "low_shelf_db": -1},
    "plastic": {"low_shelf_db": 1, "high_shelf_db": -0.5},
    "wood": {"rate": 0.95, "low_shelf_db": 3, "high_shelf_db": -3, "damp": 0.12},
    "brass": {"rate": 1.06, "high_shelf_db": 3, "low_shelf_db": -1.5},
}
_FOAM = {
    "none": {},
    "case": {"high_shelf_db": -1.5, "low_shelf_db": 1, "damp": 0.3, "gain_db": -0.5},
    "full": {"high_shelf_db": -4, "low_shelf_db": 1.5, "damp": 0.55, "gain_db": -1, "low_pass_hz": 9000},
}
# Big keys sit on stabilizers and sound lower.
_STAB = {"Space": 0.88, "Enter": 0.93, "NumpadEnter": 0.93, "Backspace": 0.94,
         "ShiftLeft": 0.94, "ShiftRight": 0.94, "Tab": 0.97, "CapsLock": 0.97}


def tone_for(build: Build, code: str) -> Tone:
    t = Tone().stack(**_CASE[build.case]).stack(**_FOAM[build.foam])
    t = t.stack(high_shelf_db=-0.8 * build.lube, gain_db=-0.3 * build.lube, damp=0.05 * build.lube)
    if code in _STAB:
        t = t.stack(rate=_STAB[code])
    s = build.sculpt
    return t.stack(rate=2 ** (s.pitch * 2 / 12), high_shelf_db=s.brightness * 6, low_shelf_db=s.depth * 6)


def slice_for(cfg: dict, code: str, down: bool) -> tuple[float, float] | None:
    """[start, duration] in seconds of a key's press or release in a Mechvibes v2 "single" pack."""
    defs = cfg["definitions"]
    timing = (defs.get(code) or defs.get("KeyA") or {}).get("timing")
    if not timing:
        return None
    a, b = timing[0 if down else 1] if (down or len(timing) > 1) else timing[0]
    return a / 1000, max(0.02, (b - a) / 1000)
