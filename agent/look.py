"""Point the stream camera by hand: the automatic camera (agent/cameraman.py) waits meanwhile.

  bin/look X Y [ZOOM] [SECONDS] [LABEL]   glide there and stay (default zoom 0.6, 60 s); LABEL is
                                          what the HUD says is on screen (default: Claudeが選んだ場所)
  bin/look --force X Y ...                the same, even where the stream sees no live picture
  bin/look auto                           hand the camera back now

Like the cameraman, bin/look shows only live ground: a view that hangs over chunks out of radar
range (the map's old picture) or uncharted ones (black) is zoomed in or slid toward visible
ground, with a warning; when nothing near the point is visible it warns and does not move
(--force moves anyway).
"""
import json
import sys
import time

from .paths import RUNTIME

HOLD = RUNTIME / "camera.json"
STREAMER = "Claude"


def look(x, y, zoom=0.6, seconds=60, glide=150, label=None, force=False, fit=None, move=None, say=print):
    """Returns the (x, y, zoom) shown, or None when it did not move."""
    from . import cameraman
    framed = (fit or cameraman.fit)(x, y, zoom)
    if framed is None:
        if not force:
            say(f"warning: nothing near ({x:.0f}, {y:.0f}) is in radar range or charted: the stream would show "
                "the map's old picture or black. Not moved (bin/look --force to go anyway).")
            return None
        say(f"warning: ({x:.0f}, {y:.0f}) is out of sight; moving anyway (--force)")
    else:
        fx, fy, fz, note = framed
        if note == "unknown":
            say("warning: the game did not say what it sees there; moving as asked")
        elif note and not force:
            say(f"warning: ({x:.0f}, {y:.0f}) at zoom {zoom} hangs over ground out of sight; "
                f"showing ({fx:.0f}, {fy:.0f}) at zoom {fz} instead ({note})")
            x, y, zoom = fx, fy, fz
    hold = {"x": x, "y": y, "zoom": zoom, "until": time.time() + seconds}
    if label:
        hold["label"] = label
    HOLD.write_text(json.dumps(hold, ensure_ascii=False))
    (move or cameraman._look)(round(x, 1), round(y, 1), zoom, glide)
    return x, y, zoom


def auto():
    HOLD.unlink(missing_ok=True)


def main():
    args = sys.argv[1:]
    force = "--force" in args
    args = [a for a in args if a != "--force"]
    if args == ["auto"]:
        auto()
    elif len(args) >= 2:
        numbers = [a for a in args[:4] if _number(a)]
        label = " ".join(args[len(numbers):]) or None
        if look(*map(float, numbers), label=label, force=force) is None:
            sys.exit(1)
    else:
        print(__doc__)


def _number(text):
    try:
        float(text)
        return True
    except ValueError:
        return False
