#!/usr/bin/env bash
# One command: voice -> score -> render -> loudness master.  Usage: reel/build.sh [reel-01]
set -euo pipefail
ID="${1:-reel-01}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
PUB="$ROOT/studio/public/$ID"
cd "$ROOT/tts"
[ -d .venv ] || { uv venv -q --python 3.11 .venv && uv pip install -q --python .venv/bin/python -r requirements.txt; }
.venv/bin/python make_voice.py "$ROOT/script/$ID.json" "$PUB"
.venv/bin/python make_score.py "$PUB"
cd "$ROOT/studio"
[ -d node_modules ] || npm ci
npx tsc --noEmit
npx remotion render src/index.ts Reel01 "out/$ID-raw.mp4" --codec=h264 --crf=16 --audio-bitrate=320k --log=error
# two-pass loudness: -14 LUFS integrated, oversampled limiter for true peak <= -1.5 dBTP
J=$(ffmpeg -hide_banner -i "out/$ID-raw.mp4" -af loudnorm=I=-14:TP=-1.5:LRA=11:print_format=json -f null - 2>&1 | sed -n '/^{/,/^}/p')
M=$(echo "$J" | python3 -c "import json,sys;d=json.load(sys.stdin);print(f\"measured_I={d['input_i']}:measured_TP={d['input_tp']}:measured_LRA={d['input_lra']}:measured_thresh={d['input_thresh']}:offset={d['target_offset']}\")")
ffmpeg -v error -y -i "out/$ID-raw.mp4" -c:v copy \
  -af "loudnorm=I=-14:TP=-1.5:LRA=11:${M}:linear=true,aresample=192000,alimiter=limit=0.79:attack=1:release=60:level=false,aresample=48000" \
  -c:a aac -b:a 256k -ar 48000 -movflags +faststart "out/$ID-final.mp4"
ffmpeg -hide_banner -i "out/$ID-final.mp4" -af loudnorm=I=-14:TP=-1:print_format=summary -f null - 2>&1 | grep -E "Integrated|True Peak"
echo "-> $ROOT/studio/out/$ID-final.mp4"
