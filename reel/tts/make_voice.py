"""Voiceover for a reel script, with word timestamps for captions.

Local, open-source TTS (Kokoro-82M, Apache-2.0): commercial use is allowed and
nothing leaves this machine. Each script segment is synthesised separately so
scene cuts line up with the narration exactly.

Usage:  .venv/bin/python make_voice.py ../script/reel-01.json ../studio/public/reel-01
Writes: voice.wav (48 kHz mono), captions.json (Remotion Caption[]),
        segments.json ([{id, scene, text, startMs, endMs}])
"""
import json
import sys
import warnings
from pathlib import Path

import numpy as np
import soundfile as sf

warnings.filterwarnings("ignore")
from kokoro import KPipeline  # noqa: E402

SR = 24000
OUT_SR = 48000
GAP_MS = {"hook": 260, "gate": 180, "turn": 520}   # pause AFTER a segment; default below
DEFAULT_GAP_MS = 320
LEAD_IN_MS = 120


def main(script_path: str, out_dir: str) -> None:
    script = json.loads(Path(script_path).read_text())
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    cfg = script["voice"]
    pipe = KPipeline(lang_code="a", repo_id="hexgrad/Kokoro-82M")
    if isinstance(cfg["voice"], dict):          # weighted blend, e.g. {"am_michael": 0.7, "am_onyx": 0.3}
        voice = sum(w * pipe.load_voice(name) for name, w in cfg["voice"].items())
    else:
        voice = cfg["voice"]

    chunks = [np.zeros(int(SR * LEAD_IN_MS / 1000), dtype=np.float32)]
    t_ms = float(LEAD_IN_MS)
    captions, segments = [], []
    for seg in script["segments"]:
        seg_start = t_ms
        for r in pipe(seg["text"], voice=voice, speed=cfg.get("speed", 1.0)):
            audio = r.audio.numpy().astype(np.float32)
            for tok in (r.tokens or []):
                if tok.start_ts is None or tok.end_ts is None or not tok.text.strip():
                    continue
                word = tok.text.strip()
                start = t_ms + tok.start_ts * 1000
                end = t_ms + tok.end_ts * 1000
                if word in {",", ".", "!", "?", ";", ":"} and captions:
                    captions[-1]["text"] += word          # punctuation sticks to the previous word
                    continue
                captions.append({"text": " " + word, "startMs": round(start), "endMs": round(end),
                                 "timestampMs": round((start + end) / 2), "confidence": 1})
            chunks.append(audio)
            t_ms += len(audio) / SR * 1000
        segments.append({"id": seg["id"], "scene": seg["scene"], "text": seg["text"],
                         "startMs": round(seg_start), "endMs": round(t_ms)})
        gap = seg.get("pauseMs", GAP_MS.get(seg["id"], DEFAULT_GAP_MS))
        chunks.append(np.zeros(int(SR * gap / 1000), dtype=np.float32))
        t_ms += gap

    voice_audio = np.concatenate(chunks)
    peak = float(np.max(np.abs(voice_audio)))
    if not np.isfinite(peak) or peak == 0:
        raise SystemExit("voice synthesis produced silence or NaN")
    voice_audio = voice_audio / peak * 0.89                 # -1 dBFS headroom; loudness is set in the mix
    # resample 24k -> 48k (linear is fine for speech headroom; ffmpeg does the final SRC)
    x = np.arange(len(voice_audio))
    xi = np.linspace(0, len(voice_audio) - 1, len(voice_audio) * 2)
    sf.write(out / "voice.wav", np.interp(xi, x, voice_audio).astype(np.float32), OUT_SR, subtype="PCM_24")
    (out / "captions.json").write_text(json.dumps(captions, indent=1))
    (out / "segments.json").write_text(json.dumps({"durationMs": round(t_ms), "segments": segments}, indent=1))
    print(f"voice {t_ms/1000:.2f}s, {len(captions)} words, {len(segments)} segments -> {out}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
