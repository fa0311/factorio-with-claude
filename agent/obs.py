"""Configure and control OBS over obs-websocket.

  bin/obs setup     build the scene, encoder and YouTube settings (idempotent)
  bin/obs start     start streaming
  bin/obs stop      stop streaming
  bin/obs status    show stream state
  bin/obs refresh   re-attach the game capture (after the client or its display restarted)

Needs the obsws-python package (installed in runtime/venv).
"""
import sys

from .paths import OVERLAY, SECRETS

SCENE = "Factorio"
GAME, AUDIO, PANEL, TEXT = "Game", "Game audio", "Thought panel", "Thought text"
PANEL_X, PANEL_Y, PANEL_W, LINE_H, PAD = 286, 24, 1300, 46, 16


def connect():
    import obsws_python as obs

    password = (SECRETS / "obs-websocket-password").read_text().strip()
    return obs.ReqClient(host="127.0.0.1", port=4455, password=password, timeout=10)


def _ensure_input(client, name, kind, settings):
    existing = {i["inputName"] for i in client.get_input_list().inputs}
    if name in existing:
        client.set_input_settings(name, settings, overlay=True)
    else:
        client.create_input(SCENE, name, kind, settings, True)


def _item_id(client, name):
    return client.get_scene_item_id(SCENE, name).scene_item_id


def setup():
    client = connect()
    if SCENE not in {s["sceneName"] for s in client.get_scene_list().scenes}:
        client.create_scene(SCENE)
    client.set_current_program_scene(SCENE)
    client.set_video_settings(numerator=60, denominator=1, base_width=1920, base_height=1080,
                              out_width=1920, out_height=1080)

    # Only the private display and the Factorio-only sink are ever captured.
    _ensure_input(client, GAME, "xshm_input_v2",
                  {"advanced": True, "server": ":2", "screen": 0, "show_cursor": True})
    _ensure_input(client, AUDIO, "pulse_output_capture", {"device_id": "factorio.monitor"})
    _ensure_input(client, PANEL, "color_source_v3",
                  {"color": 0xB8000000, "width": PANEL_W, "height": LINE_H + 2 * PAD})
    OVERLAY.mkdir(parents=True, exist_ok=True)
    text_file = OVERLAY / "thought.txt"
    text_file.touch()
    _ensure_input(client, TEXT, "text_ft2_source_v2", {
        "from_file": True, "text_file": str(text_file),
        "font": {"face": "Noto Sans CJK JP", "style": "Bold", "size": 32, "flags": 1},
        "antialiasing": True, "outline": False, "drop_shadow": False,
    })
    client.set_scene_item_transform(SCENE, _item_id(client, GAME), {
        "positionX": 0, "positionY": 0, "boundsType": "OBS_BOUNDS_STRETCH",
        "boundsWidth": 1920, "boundsHeight": 1080, "boundsAlignment": 0,
    })
    client.set_scene_item_transform(SCENE, _item_id(client, PANEL),
                                    {"positionX": PANEL_X, "positionY": PANEL_Y})
    client.set_scene_item_transform(SCENE, _item_id(client, TEXT),
                                    {"positionX": PANEL_X + 24, "positionY": PANEL_Y + PAD})

    # Drop anything else that could capture the desktop or a microphone.
    keep = {GAME, AUDIO, PANEL, TEXT, "HUD panel", "HUD text"}
    for item in client.get_input_list().inputs:
        if item["inputName"] not in keep:
            client.remove_input(item["inputName"])

    for category, name, value in [
        ("Output", "Mode", "Simple"),
        ("SimpleOutput", "StreamEncoder", "nvenc"),
        ("SimpleOutput", "VBitrate", "9000"),
        ("SimpleOutput", "ABitrate", "160"),
        ("Output", "Reconnect", "true"),
        ("Output", "RetryDelay", "2"),
        ("Output", "MaxRetries", "1000"),
        ("Audio", "SampleRate", "48000"),
    ]:
        client.set_profile_parameter(category, name, value)
    client.set_stream_service_settings("rtmp_common", {
        "service": "YouTube - RTMPS",
        "server": "rtmps://a.rtmps.youtube.com:443/live2",
        "key": (SECRETS / "youtube-key").read_text().strip(),
    })
    print("scene and stream settings applied")


def show_thought(lines):
    """Resize the panel to the text, or hide both when there is nothing to show."""
    client = connect()
    visible = bool(lines)
    if visible:
        client.set_input_settings(PANEL, {"height": LINE_H * len(lines) + 2 * PAD}, overlay=True)
    for name in (PANEL, TEXT):
        client.set_scene_item_enabled(SCENE, _item_id(client, name), visible)


def status():
    s = connect().get_stream_status()
    return (f"active={s.output_active} reconnecting={s.output_reconnecting} "
            f"time={s.output_timecode} skipped={s.output_skipped_frames}/{s.output_total_frames} "
            f"congestion={s.output_congestion:.2f} bytes={s.output_bytes}")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "setup":
        setup()
    elif cmd == "start":
        connect().start_stream()
        print("stream starting")
    elif cmd == "stop":
        connect().stop_stream()
        print("stream stopping")
    elif cmd == "refresh":
        # The game display (:2) is opened by the client after OBS starts; the capture source
        # then shows nothing (a black stream) until its settings are applied again.
        import time
        client = connect()
        for cursor in (False, True):
            client.set_input_settings(GAME, {"advanced": True, "server": ":2", "screen": 0, "show_cursor": cursor}, True)
            time.sleep(1)
        print("game capture refreshed")
    elif cmd == "status":
        print(status())
    else:
        sys.exit(__doc__)
