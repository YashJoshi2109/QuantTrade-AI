"""Original cinematic score + sound effects for a reel, synthesised from scratch.

Everything is generated here (oscillators, filtered noise, a small reverb), so
the audio is fully owned: no licences, no attribution, no Content ID claims.

Reads segments.json (from make_voice.py) so hits land on the cuts and the music
ducks under the narration.

Usage:  .venv/bin/python make_score.py ../studio/public/reel-01
Writes: music.wav (ducked bed), sfx.wav (whooshes, impacts, ticks), both 48 kHz stereo.
"""
import json
import sys
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import butter, lfilter, sosfilt

SR = 48000
TAIL_S = 2.2          # end card holds after the last word
BPM = 84
rng = np.random.default_rng(7)


def t_axis(n):
    return np.arange(n) / SR


def lp(x, hz, order=2):
    return sosfilt(butter(order, hz, "low", fs=SR, output="sos"), x)


def hp(x, hz, order=2):
    return sosfilt(butter(order, hz, "high", fs=SR, output="sos"), x)


def bp(x, lo, hi, order=2):
    return sosfilt(butter(order, [lo, hi], "band", fs=SR, output="sos"), x)


def env(n, a, d, s, r, sustain_level=0.7):
    a, d, r = int(a * SR), int(d * SR), int(r * SR)
    s = max(0, n - a - d - r)
    e = np.concatenate([np.linspace(0, 1, a, endpoint=False), np.linspace(1, sustain_level, d, endpoint=False),
                        np.full(s, sustain_level), np.linspace(sustain_level, 0, r)])
    return np.pad(e, (0, max(0, n - len(e))))[:n]


def reverb(x, mix=0.25, size=1.0):
    """Small Schroeder reverb (4 combs + 2 allpasses)."""
    out = np.zeros_like(x)
    for d_ms, g in [(29.7, .805), (37.1, .827), (41.1, .783), (43.7, .764)]:
        d = int(d_ms * size * SR / 1000)
        out += lfilter([1], np.r_[1, np.zeros(d - 1), -g], x)
    out /= 4
    for d_ms, g in [(5.0, .7), (1.7, .7)]:
        d = int(d_ms * SR / 1000)
        out = lfilter(np.r_[-g, np.zeros(d - 1), 1], np.r_[1, np.zeros(d - 1), -g], out)
    return (1 - mix) * x + mix * out


def place(buf, sig, at_s, gain=1.0):
    i = int(at_s * SR)
    if i >= len(buf):
        return
    j = min(len(buf), i + len(sig))
    buf[i:j] += sig[: j - i] * gain


def saw(f, n, detune=0.0):
    t = t_axis(n)
    return 2 * ((t * f * (1 + detune)) % 1) - 1


def note(f, dur, kind="pad"):
    n = int(dur * SR)
    if kind == "pad":
        x = sum(saw(f, n, d) for d in (-0.006, 0, 0.007)) / 3
        return lp(x, 900) * env(n, 1.2, 0.5, 0, 1.4, 0.8)
    if kind == "pluck":
        x = saw(f, n) * np.exp(-t_axis(n) * 7)
        return lp(x, 2600) * env(n, 0.004, 0.1, 0, 0.25, 0.5)
    raise ValueError(kind)


def midi(m):
    return 440 * 2 ** ((m - 69) / 12)


def impact(dur=2.2):
    n = int(dur * SR)
    t = t_axis(n)
    boom = np.sin(2 * np.pi * (48 * np.exp(-t * 2.2) + 32) * t) * np.exp(-t * 2.4)
    crack = hp(rng.standard_normal(n), 1800) * np.exp(-t * 45) * 0.3          # dry: reverb on noise = hiss
    return lp(reverb(boom * 0.95, 0.35, 1.6), 2500) + crack


def riser(dur):
    n = int(dur * SR)
    t = t_axis(n)
    k = (t / dur) ** 2.2
    noise = rng.standard_normal(n)
    sweep = np.zeros(n)
    for a, b in zip(range(0, n, 2400), range(2400, n + 2400, 2400)):   # stepped band sweep
        c = 300 + 6000 * k[min(a, n - 1)]
        sweep[a:b] = bp(noise[a:b], c * 0.7, min(c * 1.3, 20000))
    tone = np.sin(2 * np.pi * (110 + 330 * k) * t) * 0.25
    return (sweep * 0.6 + tone) * k


def whoosh(dur=0.55, up=True):
    n = int(dur * SR)
    t = t_axis(n)
    shape = np.sin(np.pi * t / dur) ** 2
    x = rng.standard_normal(n)
    lo, hi = (500, 4000) if up else (3000, 300)
    out = np.zeros(n)
    for a in range(0, n, 1200):
        c = lo + (hi - lo) * (a / n)
        out[a:a + 1200] = bp(x[a:a + 1200], c * 0.6, min(c * 1.6, 20000))
    return out * shape * 0.7


def tick(f=2400):
    n = int(0.06 * SR)
    t = t_axis(n)
    return np.sin(2 * np.pi * f * t) * np.exp(-t * 90) * 0.5


def main_cues(out, seg, script_segments):
    """Cue-driven score for story reels: each script segment has a `cue`
    (dark | tension | riser | impact | product | resolve | end)."""
    cue = {s["id"]: s.get("cue", "product") for s in script_segments}
    segs = seg["segments"]
    total = seg["durationMs"] / 1000 + TAIL_S
    n = int(total * SR)
    music, sfx = np.zeros(n), np.zeros(n)
    beat = 60 / BPM
    sub_n = int(0.5 * SR)
    sub = np.sin(2 * np.pi * 45 * t_axis(sub_n)) * np.exp(-t_axis(sub_n) * 6)
    first = lambda c: next(s for s in segs if cue[s["id"]] == c)        # noqa: E731
    start_of = lambda c: first(c)["startMs"] / 1000                      # noqa: E731
    has = lambda c: any(cue[s["id"]] == c for s in segs)                 # noqa: E731
    impact_t = start_of("impact") if has("impact") else start_of("product")

    # Act 1: dark drone (A minor) under dark/tension/riser, sub pulse quickens in tension
    drone = sum(note(midi(m), impact_t + 0.6, "pad") for m in (33, 40, 45)) * 0.5
    place(music, drone, 0)
    for s in segs:
        c = cue[s["id"]]
        a, b = s["startMs"] / 1000, s["endMs"] / 1000
        if c in ("dark",):
            for k in np.arange(a, b, beat): place(music, sub, k, 0.5)
        if c == "tension":                                   # double-time pulse + ticking clock + dissonant pad
            for k in np.arange(a, b, beat / 2): place(music, sub, k, 0.45)
            for k in np.arange(a, b, beat / 2): place(sfx, tick(1800), k, 0.18)
            place(music, note(midi(46), b - a + 0.8, "pad") * 0.25, a)  # Bb over A: tension
    if has("riser"):
        r0 = start_of("riser")
        place(music, riser(max(1.5, impact_t - r0)), r0, 0.7)
    place(sfx, impact(), impact_t - 0.02, 1.0)
    if has("impact"):                                     # glow chord bridges the reveal into Act 2
        a = impact_t
        b = start_of("product") if has("product") else a + 3
        place(music, sum(note(midi(m - 12), b - a + 1.2, "pad") for m in (57, 64, 69, 72)) * 0.34, a + 0.1)

    # Act 2: progression + arpeggio from the first product beat to the end
    prog = [(57, 60, 64), (53, 57, 60), (48, 52, 55), (55, 59, 62)]       # Am F C G
    t0 = (start_of("product") if has("product") else impact_t + 1) - 0.25
    t_end = total - 0.2
    bar = 4 * beat
    ci, t = 0, t0
    resolve_t = start_of("resolve") if has("resolve") else t_end
    while t < t_end - 0.5:
        chord = prog[ci % len(prog)] if t < resolve_t else (48, 52, 55)  # resolve home to C
        dur = min(2 * bar, t_end - t)
        place(music, sum(note(midi(m - 12), dur + 1.0, "pad") for m in chord) * 0.32, t)
        place(music, note(midi(chord[0] - 24), dur + 0.6, "pad") * 0.45, t)
        for i, step in enumerate(np.arange(t, t + dur - 0.05, beat / 2)):
            m = chord[[0, 1, 2, 1][i % 4]] + (12 if i % 8 >= 4 else 0)
            place(music, note(midi(m), 0.45, "pluck"), step, 0.2)
        for k in np.arange(t, t + dur - 0.05, beat):
            place(music, sub, k, 0.3)
        t += dur
        ci += 1
    if has("end"):
        place(sfx, impact(2.6), start_of("end") - 0.05, 0.8)

    # whooshes into every beat after the first, UI ticks on product beats
    for s in segs[1:]:
        place(sfx, whoosh(0.5, up=True), s["startMs"] / 1000 - 0.35, 0.45)
    for s in segs:
        if cue[s["id"]] == "product":
            for j in range(3):
                place(sfx, tick(2200 + 300 * j), s["startMs"] / 1000 + 0.9 + 0.35 * j, 0.3)
    return music, sfx, n, total


def main(out_dir, script_path=None):
    out = Path(out_dir)
    seg = json.loads((out / "segments.json").read_text())
    if script_path:
        music, sfx, n, total = main_cues(out, seg, json.loads(Path(script_path).read_text())["segments"])
        return finish(out, seg, music, sfx, n, total)
    segs = {s["id"]: s for s in seg["segments"]}
    total = seg["durationMs"] / 1000 + TAIL_S
    n = int(total * SR)
    music, sfx = np.zeros(n), np.zeros(n)
    s = lambda k: segs[k]["startMs"] / 1000  # noqa: E731
    e = lambda k: segs[k]["endMs"] / 1000    # noqa: E731
    beat = 60 / BPM

    # ── Act 1 (hook, gate): dark drone + slow sub pulse, A minor ────────────────
    reveal = s("turn")
    drone = sum(note(midi(m), reveal + 0.6, "pad") for m in (33, 40, 45)) * 0.5
    place(music, drone, 0)
    sub_n = int(0.5 * SR)
    sub = np.sin(2 * np.pi * 45 * t_axis(sub_n)) * np.exp(-t_axis(sub_n) * 6)
    for k in np.arange(0.4, reveal - 0.3, beat):
        place(music, sub, k, 0.55)
    place(music, riser(2.6), reveal - 2.6, 0.75)          # builds into "Until now"

    # ── Reveal: impact + glow chord ────────────────────────────────────────────
    place(sfx, impact(), reveal - 0.02, 1.0)
    # ── Act 2 (product): brighter progression + pluck arpeggio, 2 bars per chord ─
    prog = [(57, 60, 64), (53, 57, 60), (48, 52, 55), (55, 59, 62)]   # Am  F  C  G
    t0 = s("copilot") - 0.25
    t_end = total - 0.2
    bar = 4 * beat
    ci, t = 0, t0
    while t < t_end - 0.5:
        chord = prog[ci % len(prog)]
        dur = min(2 * bar, t_end - t)
        place(music, sum(note(midi(m - 12), dur + 1.0, "pad") for m in chord) * 0.32, t)
        place(music, note(midi(chord[0] - 24), dur + 0.6, "pad") * 0.45, t)       # bass
        for i, step in enumerate(np.arange(t, t + dur - 0.05, beat / 2)):          # 8th-note arp
            m = chord[[0, 1, 2, 1][i % 4]] + (12 if i % 8 >= 4 else 0)
            place(music, note(midi(m), 0.45, "pluck"), step, 0.22)
        for k in np.arange(t, t + dur - 0.05, beat):                               # soft pulse
            place(music, sub, k, 0.35)
        t += dur
        ci += 1
    place(sfx, impact(2.6), s("close") - 0.05, 0.8)                                  # end-card hit

    # ── Cuts: whooshes into each product scene, ticks on UI chips ───────────────
    for k in ("gate", "copilot", "research", "markets", "backtest", "close"):
        place(sfx, whoosh(0.5, up=True), s(k) - 0.35, 0.55)
    for k in ("copilot", "research", "markets", "backtest"):
        for j in range(3):
            place(sfx, tick(2200 + 300 * j), s(k) + 0.9 + 0.35 * j, 0.35)

    return finish(out, seg, music, sfx, n, total)


def finish(out, seg, music, sfx, n, total):
    # ── Duck the music under the narration (-9 dB, 120 ms attack / 350 ms release)
    gain = np.ones(n)
    for sg in seg["segments"]:
        a, b = int(sg["startMs"] / 1000 * SR), int(sg["endMs"] / 1000 * SR)
        gain[a:b] = 10 ** (-9 / 20)
    smooth = lfilter([1 - 0.9997], [1, -0.9997], gain)              # ~70 ms one-pole
    music = reverb(music, 0.22, 1.3) * smooth
    fade = np.ones(n)
    fo = int(1.4 * SR)
    fade[-fo:] = np.linspace(1, 0, fo)
    music *= fade

    for name, x, width in (("music", music, 0.012), ("sfx", sfx, 0.004)):
        x = x / (np.max(np.abs(x)) + 1e-9) * 0.85
        d = int(width * SR)                                           # Haas widening
        stereo = np.stack([x, np.r_[np.zeros(d), x[:-d]]], axis=1)
        sf.write(out / f"{name}.wav", stereo.astype(np.float32), SR, subtype="PCM_24")
    print(f"score {total:.2f}s -> music.wav, sfx.wav")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
