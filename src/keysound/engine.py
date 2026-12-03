"""Pack loading, per-key rendering with the build's tone, and a low-latency mixer."""

from __future__ import annotations

import json
import logging
import random
import time
from collections import deque
from dataclasses import replace
from importlib.resources import files
from pathlib import Path

import numpy as np
import soundfile as sf

from .tone import Build, Tone, slice_for, tone_for

PACKS_DIR = Path(str(files("keysound") / "packs"))
VARIANTS = (0.985, 1.0, 1.015)  # small pitch spread so repeats don't sound robotic
MAX_VOICES = 24
IDLE_PAUSE_SECONDS = 5.0
STALL_SECONDS = 2.5
TARGET_LOUDNESS = 0.05  # typical keystroke level of every pack, about where the Cherry packs sit
PEAK_CEILING = 1.0
LIMIT = 0.8  # the mixer turns its gain down when the sum would go past this
KNEE = 0.8  # soft clip above this catches what the limiter's 1 ms attack lets through
ATTACK_FRAMES = 48
RELEASE_SECONDS = 0.15
PACE_SECONDS = 1.0  # memory of the typing-rate estimate
PACE_EASY = 5.0  # presses per second below which nothing changes
PACE_FAST = 14.0  # presses per second where the softening reaches PACE_MAX_DB
PACE_MAX_DB = 3.5

log = logging.getLogger("keysound")


def _biquad(kind: str, f0: float, sr: int, gain_db: float = 0.0, q: float = 0.707):
    """RBJ cookbook coefficients (the same filters Web Audio's BiquadFilterNode uses)."""
    a_lin = 10 ** (gain_db / 40)
    w0 = 2 * np.pi * f0 / sr
    cos, sin = np.cos(w0), np.sin(w0)
    if kind == "lowpass":
        alpha = sin / (2 * q)
        b = [(1 - cos) / 2, 1 - cos, (1 - cos) / 2]
        a = [1 + alpha, -2 * cos, 1 - alpha]
    else:  # shelves with slope S = 1
        alpha = sin / 2 * np.sqrt(2)
        sq = 2 * np.sqrt(a_lin) * alpha
        if kind == "lowshelf":
            b = [a_lin * ((a_lin + 1) - (a_lin - 1) * cos + sq), 2 * a_lin * ((a_lin - 1) - (a_lin + 1) * cos),
                 a_lin * ((a_lin + 1) - (a_lin - 1) * cos - sq)]
            a = [(a_lin + 1) + (a_lin - 1) * cos + sq, -2 * ((a_lin - 1) + (a_lin + 1) * cos),
                 (a_lin + 1) + (a_lin - 1) * cos - sq]
        else:
            b = [a_lin * ((a_lin + 1) + (a_lin - 1) * cos + sq), -2 * a_lin * ((a_lin - 1) + (a_lin + 1) * cos),
                 a_lin * ((a_lin + 1) + (a_lin - 1) * cos - sq)]
            a = [(a_lin + 1) - (a_lin - 1) * cos + sq, 2 * ((a_lin - 1) - (a_lin + 1) * cos),
                 (a_lin + 1) - (a_lin - 1) * cos - sq]
    return np.array(b) / a[0], np.array(a) / a[0]


def _response(coeffs: tuple[np.ndarray, np.ndarray], n_fft: int) -> np.ndarray:
    """Complex frequency response of one biquad on the rfft bins."""
    b, a = coeffs
    z1 = np.exp(-1j * np.pi * np.arange(n_fft // 2 + 1) / (n_fft // 2))  # z^-1
    return (b[0] + b[1] * z1 + b[2] * z1 * z1) / (a[0] + a[1] * z1 + a[2] * z1 * z1)


def apply_biquads(x: np.ndarray, filters: list[tuple[np.ndarray, np.ndarray]]) -> np.ndarray:
    """Run x through a cascade of biquads via FFT. Same result as direct-form IIR filtering
    (phase included) as long as the impulse response dies out within the padding, which
    holds for these low-Q shelves and lowpass. Avoids scipy, whose import alone costs ~7 s CPU."""
    n = len(x)
    n_fft = 1 << max(4, (2 * n - 1).bit_length())
    h = np.ones(n_fft // 2 + 1, np.complex128)
    for f in filters:
        h *= _response(f, n_fft)
    return np.fft.irfft(np.fft.rfft(x, n_fft) * h, n_fft)[:n]


def render(samples: np.ndarray, src_sr: int, start: float, dur: float, tone: Tone,
           variant: float = 1.0, out_sr: int | None = None) -> np.ndarray:
    """Cut one key's slice, resample to out_sr with the pitch shift folded in, then apply EQ,
    lowpass, damping and gain. Mono float32 out."""
    out_sr = out_sr or src_sr
    a = int(start * src_sr)
    if a >= len(samples):
        return np.zeros(0, np.float32)
    clip = samples[a : min(len(samples), a + int(dur * src_sr))].astype(np.float64)
    rate = min(2.0, max(0.5, tone.rate * variant))
    step = rate * src_sr / out_sr  # source samples per output sample
    n_out = max(1, int(len(clip) / step))
    clip = np.interp(np.arange(n_out) * step, np.arange(len(clip)), clip)
    clip = apply_biquads(clip, [
        _biquad("lowshelf", 250, out_sr, tone.low_shelf_db),
        _biquad("highshelf", 3500, out_sr, tone.high_shelf_db),
        _biquad("lowpass", min(tone.low_pass_hz, out_sr * 0.45), out_sr),
    ])
    env = np.full(n_out, min(1.4, 10 ** (tone.gain_db / 20)))
    if tone.damp > 0.01:
        env *= np.exp(np.linspace(0, -tone.damp * 4, n_out))
    fade = min(n_out, int(0.002 * out_sr))  # avoid a click at the cut
    if fade:
        env[-fade:] *= np.linspace(1, 0, fade)
    return (clip * env).astype(np.float32)


class Pack:
    def __init__(self, name: str, root: Path = PACKS_DIR):
        d = root / name
        self.cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
        if self.cfg.get("definition_method") != "single":
            raise ValueError(f"{name}: only Mechvibes 'single' packs are supported")
        data, self.sr = sf.read(d / self.cfg["audio_file"], dtype="float32", always_2d=True)
        self.samples = data.mean(axis=1)
        self.samples *= normalize_gain(self.samples, self.sr, self.cfg)


def normalize_gain(samples: np.ndarray, sr: int, cfg: dict) -> float:
    """Gain that brings a pack's typical keystroke to TARGET_LOUDNESS (loudest 10 ms RMS,
    median over keystrokes) without its loud keystrokes passing PEAK_CEILING."""
    spans = {tuple(t[:2]) for d in cfg["definitions"].values() for t in d.get("timing") or ()}
    w = max(1, int(0.01 * sr))
    loud, peaks = [], []
    for a, b in spans:
        c = samples[int(a * sr / 1000) : int(b * sr / 1000)].astype(np.float64)
        if len(c) >= w:
            e = np.concatenate(([0.0], np.cumsum(c * c)))
            loud.append(np.sqrt(max(0.0, (e[w:] - e[:-w]).max()) / w))
            peaks.append(np.abs(c).max())
    if not loud or np.median(loud) <= 0:
        return 1.0
    return float(min(TARGET_LOUDNESS / np.median(loud), PEAK_CEILING / np.percentile(peaks, 99)))


class Voicebank:
    """Renders each (key, press/release, variant) once per build, on first use."""

    def __init__(self, build: Build, sr: int, root: Path = PACKS_DIR):
        self.build = build
        self.pack = Pack(build.pack, root)
        self.out_sr = sr
        self._cache: dict[tuple[str, bool, float], np.ndarray] = {}

    def get(self, code: str, down: bool) -> np.ndarray | None:
        variant = random.choice(VARIANTS)
        key = (code, down, variant)
        hit = self._cache.get(key)
        if hit is None:
            sl = slice_for(self.pack.cfg, code, down)
            if sl is None:
                return None
            hit = render(self.pack.samples, self.pack.sr, *sl, tone_for(self.build, code), variant, self.out_sr)
            self._cache[key] = hit
        return hit


class Mixer:
    """Sums active voices inside the audio callback. Other threads only append to a deque.

    Keeps itself alive: the stream is paused while idle, restarted on the next key, and
    reopened when it stops getting callbacks (PipeWire restart, resume from suspend)."""

    def __init__(self, sr: int = 48000, blocksize: int = 256, open_stream=None):
        self.sr = sr
        self.blocksize = blocksize
        self._pending: deque[tuple[np.ndarray, float]] = deque()
        self._voices: list[list] = []
        self._stream = None
        self._open = open_stream or self._open_portaudio
        self._last_play = 0.0
        self._last_callback = 0.0
        self.reopens = 0
        self._gain = 1.0
        self._release = 1 - np.exp(-blocksize / (RELEASE_SECONDS * sr))

    def _open_portaudio(self, reinit: bool):
        import sounddevice as sd

        if reinit:  # re-enumerate devices; PortAudio caches them from startup
            sd._terminate()
            sd._initialize()
        return sd.OutputStream(samplerate=self.sr, channels=2, dtype="float32", blocksize=self.blocksize,
                               latency="low", callback=self.callback)

    def start(self):
        self._stream = self._open(False)
        self._stream.start()
        self._last_play = self._last_callback = time.monotonic()

    def reopen(self, why: str) -> bool:
        log.warning("reopening audio stream: %s", why)
        self.reopens += 1
        self._close()
        for reinit in (False, True):
            try:
                self._stream = self._open(reinit)
                self._stream.start()
                self._last_callback = time.monotonic()
                return True
            except Exception as e:  # noqa: BLE001 - PortAudioError and friends; retried on next tick
                log.warning("audio open failed (reinit=%s): %s", reinit, e)
                self._close()
        return False

    def tick(self, after: float = IDLE_PAUSE_SECONDS, stall: float = STALL_SECONDS) -> None:
        """Called about once a second from the daemon loop."""
        st = self._stream
        now = time.monotonic()
        if st is None:
            self.reopen("no stream")
            return
        if not st.active:
            return
        if now - self._last_callback > stall:
            self.reopen(f"no audio callback for {now - self._last_callback:.1f}s")
        elif not self._voices and not self._pending and now - self._last_play > after:
            # Callbacks cost ~1.5% of a core even when silent; restarting takes ~0.3 ms.
            st.stop()

    def _close(self):
        st, self._stream = self._stream, None
        if st is not None:
            for fn in (st.stop, st.close):
                try:
                    fn()
                except Exception:  # noqa: BLE001, S110 - a dead stream may refuse; we drop it anyway
                    pass

    def stop(self):
        self._close()

    def play(self, samples: np.ndarray, gain: float):
        if not len(samples):
            return
        self._pending.append((samples, gain))
        self._last_play = time.monotonic()
        st = self._stream
        if st is not None and not st.active:  # paused while idle; no stream at all is tick()'s job
            try:
                st.start()
                self._last_callback = time.monotonic()
            except Exception as e:  # noqa: BLE001 - PortAudioError and friends
                self.reopen(f"restart failed: {e}")

    def mix(self, frames: int) -> np.ndarray:
        while self._pending:
            s, g = self._pending.popleft()
            self._voices.append([s, 0, g])
        del self._voices[:-MAX_VOICES]
        out = np.zeros(frames, np.float32)
        alive = []
        for v in self._voices:
            s, pos, g = v
            chunk = s[pos : pos + frames]
            out[: len(chunk)] += chunk * g
            v[1] = pos + frames
            if v[1] < len(s):
                alive.append(v)
        self._voices = alive
        return self._limit(out)

    def _limit(self, out: np.ndarray) -> np.ndarray:
        peak = float(np.abs(out).max(initial=0.0))
        target = min(1.0, LIMIT / peak) if peak > 0 else 1.0
        g0 = self._gain
        g1 = target if target < g0 else g0 + (target - g0) * self._release
        ramp = np.full(len(out), g1, np.float32)
        n = len(out) if g1 >= g0 else min(len(out), ATTACK_FRAMES)
        ramp[:n] = np.linspace(g0, g1, n, endpoint=False)
        self._gain = g1
        out *= ramp
        over = np.abs(out) > KNEE
        if over.any():
            x = out[over]
            out[over] = np.sign(x) * (KNEE + (1 - KNEE) * np.tanh((np.abs(x) - KNEE) / (1 - KNEE)))
        return out

    def callback(self, outdata, frames, _time, _status):
        self._last_callback = time.monotonic()
        if not self._voices and not self._pending:  # idle: the common case
            outdata.fill(0)
            return
        mono = self.mix(frames)
        outdata[:, 0] = mono
        outdata[:, 1] = mono


DEMO = ["KeyH", "KeyE", "KeyL", "KeyL", "KeyO", "Space", "KeyW", "KeyO", "KeyR", "KeyL", "KeyD", "Backspace", "Enter"]


def demo_clip(build: Build, sr: int = 48000, root: Path = PACKS_DIR) -> np.ndarray:
    """A short typed phrase rendered offline into one clip, so previewing needs no timers."""
    bank = Voicebank(build, sr, root)
    rng = random.Random(7)
    events, t = [], 0.05
    for code in DEMO:
        events.append((t, code, True))
        events.append((t + 0.07 + rng.uniform(0, 0.03), code, False))
        t += 0.13 + rng.uniform(0, 0.06) + (0.15 if code in ("Space", "Enter") else 0)
    out = np.zeros(int((t + 0.5) * sr), np.float32)
    for at, code, down in events:
        s = bank.get(code, down)
        if s is not None:
            i = int(at * sr)
            out[i : i + len(s)] += s[: len(out) - i]
    mixer = Mixer(sr)
    mixer.play(out, build.volume)
    blocks = -(-len(out) // mixer.blocksize)
    return np.concatenate([mixer.mix(mixer.blocksize) for _ in range(blocks)])[: len(out)]


class Pacer:
    """Turns keystrokes down a little while typing fast. Leaky count of recent presses, so the
    gain moves a bit per press, never between presses, and needs no timer to recover."""

    def __init__(self):
        self.rate = 0.0  # presses per second, decayed to self._at
        self._at = 0.0

    def _decay(self, now: float) -> None:
        self.rate *= np.exp(-max(0.0, now - self._at) / PACE_SECONDS)
        self._at = now

    def gain(self, now: float) -> float:
        self._decay(now)
        x = min(1.0, max(0.0, (self.rate - PACE_EASY) / (PACE_FAST - PACE_EASY)))
        return float(10 ** (-PACE_MAX_DB * x * x * (3 - 2 * x) / 20))

    def press(self, now: float) -> float:
        self._decay(now)
        self.rate += 1 / PACE_SECONDS
        return self.gain(now)


class Engine:
    def __init__(self, build: Build, sr: int = 48000, root: Path = PACKS_DIR):
        self.mixer = Mixer(sr)
        self.root = root
        self.muted = False  # user toggle
        self.allowed = True  # output policy, e.g. only_headphones
        self.soften = True  # soften_fast setting
        self.pacer = Pacer()
        self._bank = Voicebank(build, sr, root)
        self._mouse_bank: Voicebank | None = None  # None: clicks use the keyboard's bank

    @property
    def build(self) -> Build:
        return self._bank.build

    def set_build(self, build: Build, mouse_switch: str = ""):
        """Swap in the banks for build and the click's switch together, or keep both old ones if a pack fails."""
        bank = self._bank if build == self.build else Voicebank(build, self.mixer.sr, self.root)
        same = not mouse_switch or mouse_switch == build.switch
        mouse = None if same else Voicebank(replace(build, switch=mouse_switch), self.mixer.sr, self.root)
        self._bank, self._mouse_bank = bank, mouse

    def set_mouse_switch(self, switch: str):
        """Give clicks their own switch, keeping the keyboard's case, foam and sculpt; "" = none."""
        self.set_build(self.build, switch)

    def key(self, code: str, down: bool, gain: float = 1.0):
        self._play(self._bank, code, down, gain)

    def click(self, code: str, gain: float):
        if self._mouse_bank is None:
            self.key(code, True, gain)
        else:
            self._play(self._mouse_bank, code, True, gain)

    def _play(self, bank: Voicebank, code: str, down: bool, gain: float):
        if self.muted or not self.allowed:
            return
        now = time.monotonic()
        pace = self.pacer.press(now) if down else self.pacer.gain(now)
        s = bank.get(code, down)
        if s is not None:
            jitter = 10 ** (random.uniform(-1.5, 1.5) / 20)
            self.mixer.play(s, self._bank.build.volume * gain * jitter * (pace if self.soften else 1.0))
