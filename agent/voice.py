"""Speak text in Zundamon's voice (VOICEVOX engine) into the stream's audio sink.

  bin/voice start          start the VOICEVOX engine (idempotent)
  bin/voice say こんにちは   speak, waiting until playback ends

Credit required wherever the audio is published: "VOICEVOX:ずんだもん".
"""
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

from .paths import RUNTIME

ENGINE = "http://127.0.0.1:50021"
SPEAKER = 3  # ずんだもん (ノーマル)
SINK = os.environ.get("STREAM_SINK", "factorio")
SPEED = 1.15


def _post(path, body=b"", **params):
    url = f"{ENGINE}{path}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(
        url, data=body, method="POST", headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def running():
    try:
        urllib.request.urlopen(f"{ENGINE}/version", timeout=2)
        return True
    except OSError:
        return False


def start():
    if running():
        return
    log = open(RUNTIME / "logs" / "voicevox.log", "ab")
    subprocess.Popen(
        [str(RUNTIME / "voicevox/linux-cpu-x64/run"), "--host", "127.0.0.1", "--port", "50021"],
        stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
    for _ in range(60):
        if running():
            return
        time.sleep(1)
    raise RuntimeError("VOICEVOX engine did not start")


def speak(text):
    """Synthesize and play. Lines queue up behind a lock so they never overlap."""
    query = json.loads(_post("/audio_query", text=text, speaker=SPEAKER))
    query["speedScale"] = SPEED
    wav = _post("/synthesis", json.dumps(query).encode(), speaker=SPEAKER)
    with open(RUNTIME / "voice.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            f.write(wav)
            f.flush()
            subprocess.run(["paplay", f"--device={SINK}", f.name], check=True)


def speak_in_background(text):
    """Return at once; a detached process does the speaking."""
    subprocess.Popen(
        [sys.executable, "-c", "import sys; from agent.voice import speak; speak(sys.argv[1])", text],
        cwd=str(RUNTIME.parent), stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def main():
    args = sys.argv[1:]
    if args[:1] == ["start"]:
        start()
        print("engine running")
    elif args[:1] == ["say"] and len(args) > 1:
        speak(" ".join(args[1:]))
    else:
        sys.exit(__doc__)
