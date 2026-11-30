#!/usr/bin/env bash
# One command: voice -> score -> render (every format) -> loudness master.
#   reel/build.sh reel-01        # vertical
#   reel/build.sh reel-02        # vertical + wide (16:9)
set -euo pipefail
ID="${1:-reel-02}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
PUB="$ROOT/studio/public/$ID"
case "$ID" in
  reel-01) COMPS=(Reel01) ;;
  reel-02) COMPS=(Reel02Vertical Reel02Wide) ;;
  *) echo "unknown reel $ID" >&2; exit 1 ;;
esac

cd "$ROOT/tts"
[ -d .venv ] || { uv venv -q --python 3.11 .venv && uv pip install -q --python .venv/bin/python -r requirements.txt; }
.venv/bin/python make_voice.py "$ROOT/script/$ID.json" "$PUB"
if [ "$ID" = reel-01 ]; then .venv/bin/python make_score.py "$PUB"; else .venv/bin/python make_score.py "$PUB" "$ROOT/script/$ID.json"; fi

cd "$ROOT/studio"
[ -d node_modules ] || npm ci
npx tsc --noEmit
master() {  # two-pass loudness: -14 LUFS integrated, oversampled limiter (true peak <= -2 dBTP)
  local IN="$1" OUT="$2" J M
  J=$(ffmpeg -hide_banner -i "$IN" -af loudnorm=I=-14:TP=-2:LRA=11:print_format=json -f null - 2>&1 | sed -n '/^{/,/^}/p')
  M=$(echo "$J" | python3 -c "import json,sys;d=json.load(sys.stdin);print(f\"measured_I={d['input_i']}:measured_TP={d['input_tp']}:measured_LRA={d['input_lra']}:measured_thresh={d['input_thresh']}:offset={d['target_offset']}\")")
  ffmpeg -v error -y -i "$IN" -c:v copy \
    -af "loudnorm=I=-14:TP=-2:LRA=11:${M}:linear=true,aresample=192000,alimiter=limit=0.7:attack=0.5:release=60:level=false,aresample=48000" \
    -c:a aac -b:a 256k -ar 48000 -movflags +faststart "$OUT"
  ffmpeg -hide_banner -i "$OUT" -af loudnorm=I=-14:TP=-1:print_format=summary -f null - 2>&1 | grep -E "Integrated|True Peak"
}
for C in "${COMPS[@]}"; do
  npx remotion render src/index.ts "$C" "out/$ID-$C-raw.mp4" --codec=h264 --crf=16 --audio-bitrate=320k --log=error
  master "out/$ID-$C-raw.mp4" "out/$ID-$C-final.mp4"
  echo "-> $ROOT/studio/out/$ID-$C-final.mp4"
done
