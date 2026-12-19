#!/usr/bin/env bash
# Stream the Factorio window (video + game audio) to YouTube Live.
# The stream key is read from .youtube-key, or from the file named by YOUTUBE_KEY_FILE.
set -euo pipefail
cd "$(dirname "$0")"
export DISPLAY="${DISPLAY:-:1}"

key_file="${YOUTUBE_KEY_FILE:-.youtube-key}"
key="$(tr -d '[:space:]' < "$key_file")"

win="$(xdotool search --onlyvisible --class factorio | head -n1)"
[ -n "$win" ] || { echo "Factorio window not found" >&2; exit 1; }
eval "$(xdotool getwindowgeometry --shell "$win")"
# x11grab needs even dimensions for yuv420p.
WIDTH=$((WIDTH / 2 * 2))
HEIGHT=$((HEIGHT / 2 * 2))

audio_source="${AUDIO_SOURCE:-$(pactl get-default-sink).monitor}"

exec ffmpeg -hide_banner -loglevel warning -stats \
  -f x11grab -framerate 30 -video_size "${WIDTH}x${HEIGHT}" -i "${DISPLAY}+${X},${Y}" \
  -f pulse -i "$audio_source" \
  -c:v h264_nvenc -preset p5 -b:v 4500k -maxrate 4500k -bufsize 9000k -g 60 -pix_fmt yuv420p \
  -c:a aac -b:a 128k -ar 44100 \
  -f flv "rtmp://a.rtmp.youtube.com/live2/${key}"
