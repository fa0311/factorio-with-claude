"""Point the stream camera by hand: the automatic camera (agent/cameraman.py) waits meanwhile.

  bin/look X Y [ZOOM] [SECONDS] [LABEL]   glide there and stay (default zoom 0.6, 60 s); LABEL is
                                          what the HUD says is on screen (default: Claudeが選んだ場所)
  bin/look auto                           hand the camera back now
"""
import json
import sys
import time

from . import crew
from .paths import RUNTIME

HOLD = RUNTIME / "camera.json"
STREAMER = "Claude"


def look(x, y, zoom=0.6, seconds=60, glide=150, label=None):
    hold = {"x": x, "y": y, "zoom": zoom, "until": time.time() + seconds}
    if label:
        hold["label"] = label
    HOLD.write_text(json.dumps(hold, ensure_ascii=False))
    crew.call("look", STREAMER, round(x, 1), round(y, 1), zoom, glide, module="camera")


def auto():
    HOLD.unlink(missing_ok=True)


def main():
    args = sys.argv[1:]
    if args == ["auto"]:
        auto()
    elif len(args) >= 2:
        numbers = [a for a in args[:4] if _number(a)]
        label = " ".join(args[len(numbers):]) or None
        look(*map(float, numbers), label=label)
    else:
        print(__doc__)


def _number(text):
    try:
        float(text)
        return True
    except ValueError:
        return False
