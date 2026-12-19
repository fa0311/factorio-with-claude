"""Point the stream camera by hand: the director's automatic camera waits meanwhile.

  bin/look X Y [ZOOM] [SECONDS]   glide there and stay (default zoom 0.6, 60 s)
  bin/look auto                   hand the camera back now
"""
import json
import sys
import time

from . import crew
from .paths import RUNTIME

HOLD = RUNTIME / "camera.json"
STREAMER = "Claude"


def look(x, y, zoom=0.6, seconds=60, glide=150):
    HOLD.write_text(json.dumps({"x": x, "y": y, "zoom": zoom, "until": time.time() + seconds}))
    crew.call("look", STREAMER, round(x, 1), round(y, 1), zoom, glide, module="camera")


def auto():
    HOLD.unlink(missing_ok=True)


def main():
    args = sys.argv[1:]
    if args == ["auto"]:
        auto()
    elif len(args) >= 2:
        look(*map(float, args[:4]))
    else:
        print(__doc__)
