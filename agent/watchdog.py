"""The supervisor outside the director: keeps the stream's own processes alive, and the saves safe.

  bin/watchdog            run the loop (its own tmux window `watchdog`, started by bin/up)
  bin/watchdog once       one look, print what it sees, restart nothing

  bin/up [NAME...]        start whatever is missing (all windows, or only these) and the keeper
  bin/up check            every window: running / missing / crash-loop / held, restarts, log age
  bin/up saves            the saves: valid or not, hourly copies, disk and memory
  bin/up hold NAME        do not start NAME again (bin/up, watchdog, keeper) until `bin/up release NAME`
  bin/up down             stop everything (tmux session) and tell the keeper to stay idle
  bin/up keep             the keeper loop (bin/up starts it detached; one at a time)

Why the start is unusual (the 22:05 crash of 2026-12-19): the operator's Claude session runs as a
child of T3 Code, which marks it with the variable T3CODE_CLAUDE_CLI. When that Claude process exits
(an interrupted turn restarts it), T3 SIGKILLs every process that carries the marker. Everything
started from the operator's shell inherited it: tmux, the server, OBS, the display. bin/up therefore
drops the marker, creates the tmux server with setsid, and tells tmux to drop it for new windows.

Three layers:
  - keeper (bin/up keep, detached, outside tmux): when the tmux session or the watchdog is gone or
    the watchdog's heartbeat is old, runs bin/up. At most 3 times in 30 minutes, then the operator.
  - watchdog (this loop, tmux window): every 20 s, a window whose process is gone in two looks is
    started again (at most 3 times in 30 minutes, then runtime/attention.json). The server comes back
    on the newest save that is a complete zip (bin/server). A process that runs but hangs is only
    reported, except the client (disconnected: restarted) and the director (no heartbeat: restarted).
    It never signals a running server, OBS or VOICEVOX and never starts or stops the stream: when OBS
    comes back and the stream was live before, the operator is told to start it.
  - saves: once an hour the newest valid autosave is copied to runtime/server/saves/hourly/ (48 kept);
    disk and memory are checked every 10 minutes.
Log: runtime/logs/watchdog.log; the keeper's: runtime/logs/keeper.log.
"""
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

from . import attention
from .paths import ROOT, RUNTIME, write_atomic

SESSION = "factorio"
LOGS = RUNTIME / "logs"
LOG = LOGS / "watchdog.log"
KEEPER_LOG = LOGS / "keeper.log"
HEARTBEAT = RUNTIME / "director-heartbeat"
OWN_BEAT = RUNTIME / "watchdog-heartbeat"
CLIENT_LOG = LOGS / "client.log"
OBS_LOG = LOGS / "obs.log"
STATE = RUNTIME / "watchdog-state.json"     # starts per window, whether the stream was live, checks
STATE_LOCK = RUNTIME / "watchdog-state.lock"
HOLD = RUNTIME / "up-hold.json"             # windows the operator keeps down (bin/up hold NAME)
DOWN = RUNTIME / "up-down"                  # bin/up down was run: the keeper stays idle
KEEPER_LOCK = RUNTIME / "keeper.lock"
SAVES = RUNTIME / "server" / "saves"
HOURLY = SAVES / "hourly"
MARKER = "T3CODE_CLAUDE_CLI"                # T3 kills every process with this variable when the Claude CLI exits

EVERY = 20
FROZEN = 120          # seconds without a director heartbeat
LIMIT, WINDOW = 3, 1800   # starts of one window in this many seconds before the operator is called
HOURLY_KEEP = 48
DISK_WARN, DISK_ALARM = 10e9, 3e9   # bytes free on the runtime/ file system
MEM_WARN = 3e9
RESOURCES_EVERY = 600


class Window:
    """One tmux window. `pattern` finds its process (pgrep -f); `log` is where it writes: the window
    tees into it when `tee`, else the program writes it itself. `kind` supervisor: started only when
    its state file does not say it was stopped."""

    def __init__(self, name, pattern, command, log, tee=False, grace=60, kind="service", restart=True):
        self.name, self.pattern, self.command, self.log = name, pattern, command, log
        self.tee, self.grace, self.kind, self.restart = tee, grace, kind, restart

    def shell(self):
        """The command run in the window."""
        cmd = f"{self.command} 2>&1 | tee runtime/logs/{self.log}" if self.tee else self.command
        return f"cd {ROOT} && {cmd}"


# In start order. The watchdog restarts all of them but itself (the keeper does that).
WINDOWS = [
    Window("server", r"x64/factorio --start-server", "bin/server", "server.log", tee=True, grace=120),
    Window("voicevox", r"voicevox/linux-cpu-x64/run", "runtime/voicevox/linux-cpu-x64/run --host 127.0.0.1 --port 50021",
           "voicevox.log", tee=True),
    Window("obs", r"^obs ", "DISPLAY=:1 vglrun -d egl obs --disable-shutdown-check --disable-missing-files-check",
           "obs.log", tee=True),
    Window("client", r"x64/factorio --mp-connect", "bin/client", "client.log", tee=True, grace=240),
    Window("narrator", r"agent\.narrator import main", "bin/narrator", "narrator.log", tee=True),
    Window("chatter", r"agent\.chatter import main", "bin/chatter", "chatter.log", tee=True),
    Window("director", r"bin/director", "bin/director", "director.log", grace=120),
    Window("watchdog", r"agent\.watchdog import main", "bin/watchdog", "watchdog.log", restart=False),
    Window("garrison", r"bin/garrison run", "bin/garrison run", "garrison.log", kind="supervisor"),
    Window("arsenal", r"bin/arsenal run", "bin/arsenal run 2>&1 | tee -a runtime/logs/arsenal-window.log",
           "arsenal.log", kind="supervisor"),
    Window("explore", r"agent\.explore run", "bin/explore run 2>&1 | tee -a runtime/logs/explore.log",
           "explore.log", kind="supervisor"),
    Window("census", r"bin/census run", "bin/census run 2>&1 | tee -a runtime/logs/census.log",
           "census.log", kind="supervisor"),
]
BY_NAME = {w.name: w for w in WINDOWS}
# The only windows whose RUNNING process the watchdog may stop (respawn -k / pkill): a hung director,
# a disconnected client. Every other window (the server, OBS, VOICEVOX, the supervisors) is started
# only when its process is gone; restart() refuses otherwise. window -> (pattern, command)
SERVICES = {n: (BY_NAME[n].pattern, BY_NAME[n].command) for n in ("director", "narrator", "chatter", "client")}

CLIENT_DEAD = re.compile(r"MultiplayerManager failed|to\(Disconnected\)|to\(WaitingForUserToSaveOrQuitAfterServerLeft\)"
                         r"|Couldn't establish network communication")
CLIENT_LIVE = re.compile(r"to\(InGame\)")
STREAM_MARK = re.compile(r"==== Streaming (Start|Stop) ")


# --- small helpers ------------------------------------------------------------------------------

def log(text):
    line = f"{time.strftime('%H:%M:%S')} {text}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def clean_env(env=None):
    """The environment for anything started here: without the T3 marker, so that the end of the
    operator's Claude session does not take the stream down with it."""
    env = dict(os.environ if env is None else env)
    env.pop(MARKER, None)
    return env


def sh(*args, timeout=15):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout, cwd=ROOT, env=clean_env())
    except (OSError, subprocess.SubprocessError):
        return None


def pids(pattern):
    r = sh("pgrep", "-f", pattern)
    return [int(p) for p in r.stdout.split()] if r and r.stdout.strip() else []


def alive(pattern):
    return bool(pids(pattern))


def windows():
    r = sh("tmux", "list-windows", "-t", SESSION, "-F", "#W")
    return r.stdout.split() if r and r.returncode == 0 else None


def marked(pid):
    """True when the process carries the T3 marker (it dies with the operator's Claude session)."""
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            return any(v.startswith(MARKER.encode() + b"=") for v in f.read().split(b"\0"))
    except OSError:
        return False


def tmux_server_pid():
    r = sh("tmux", "display-message", "-p", "-t", SESSION, "#{pid}")
    return int(r.stdout.strip()) if r and r.returncode == 0 and r.stdout.strip().isdigit() else None


# --- persisted state (shared by bin/up, the keeper and the watchdog) -----------------------------

class _locked:
    def __enter__(self):
        STATE_LOCK.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(STATE_LOCK, "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)

    def __exit__(self, *exc):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def update_state(change):
    """Read, change (a function of the dict) and write the state file under the lock."""
    with _locked():
        s = load_state()
        change(s)
        write_atomic(STATE, json.dumps(s, indent=1) + "\n")
        return s


def record_start(name, now=None):
    now = now or time.time()

    def change(s):
        starts = [t for t in s.setdefault("starts", {}).get(name, []) if now - t < WINDOW]
        s["starts"][name] = starts + [now]
    update_state(change)


def recent_starts(state, name, now=None):
    now = now or time.time()
    return [t for t in state.get("starts", {}).get(name, []) if now - t < WINDOW]


def holds():
    try:
        return set(json.loads(HOLD.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return set()


def set_hold(name, on):
    names = holds()
    names = names | {name} if on else names - {name}
    write_atomic(HOLD, json.dumps(sorted(names)) + "\n")


def stopped(name, state_dir=None):
    """A supervisor that was stopped on purpose (its state file says so) is not started again."""
    try:
        d = json.loads(((state_dir or RUNTIME) / f"{name}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(d, dict):
        return False
    if d.get("stop") is True:            # bin/arsenal stop, bin/explore stop
        return True
    return name == "garrison" and "pid" in d and d["pid"] is None   # bin/garrison stop clears the pid


def wanted(w, held=None):
    """Whether the window should run: not held by the operator and not a stopped supervisor."""
    if w.name in (holds() if held is None else held):
        return False
    return not (w.kind == "supervisor" and stopped(w.name))


# --- saves --------------------------------------------------------------------------------------

def valid_save(path):
    """A save is usable when the zip opens, every member's CRC is right and the level is in it.
    A save cut short by a crash has no central directory and fails to open."""
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            if not any(n.endswith("/level.dat0") or n.endswith("/level.dat") for n in names):
                return False
            if not any(n.endswith("/level-init.dat") for n in names):
                return False
            return z.testzip() is None
    except (OSError, zipfile.BadZipFile, ValueError, EOFError, RuntimeError):
        return False


def saves_by_age(folder=None):
    folder = Path(folder or SAVES)
    try:
        found = [p for p in folder.glob("*.zip") if p.is_file()]
    except OSError:
        return []
    return sorted(found, key=lambda p: p.stat().st_mtime, reverse=True)


def newest_save(folder=None, report=None):
    """The newest save in the folder that is a complete zip, or None. Skipped ones go to `report`."""
    for p in saves_by_age(folder):
        if valid_save(p):
            return p
        if report is not None:
            report.append(p)
    return None


def hourly_backup(now=None, folder=None, hourly=None, keep=HOURLY_KEEP):
    """Copy the newest valid save to hourly/YYYYmmdd-HH.zip once per clock hour; keep the last `keep`.
    Returns the new copy, or None when this hour has one already (or there is nothing to copy)."""
    now = now or time.time()
    hourly = Path(hourly or HOURLY)
    target = hourly / (time.strftime("%Y%m%d-%H", time.localtime(now)) + ".zip")
    made = None
    if not target.exists():
        src = newest_save(folder)
        if src is not None:
            hourly.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name("." + target.name + ".tmp")
            shutil.copy2(src, tmp)
            os.replace(tmp, target)
            made = target
    old = sorted(hourly.glob("*.zip"), key=lambda p: p.name, reverse=True)[keep:] if hourly.exists() else []
    for p in old:
        try:
            p.unlink()
        except OSError:
            pass
    return made


def resources(root=None):
    """Free disk under runtime/, sizes of saves and logs, memory available and swap used."""
    root = Path(root or RUNTIME)
    du = shutil.disk_usage(root)

    def size(folder):
        try:
            return sum(p.stat().st_size for p in Path(folder).rglob("*") if p.is_file())
        except OSError:
            return 0
    mem = {}
    try:
        for line in open("/proc/meminfo", encoding="ascii"):
            k, v = line.split(":", 1)
            mem[k] = int(v.split()[0]) * 1024
    except (OSError, ValueError):
        pass
    return {"disk_free": du.free, "disk_total": du.total, "saves": size(root / "server" / "saves"),
            "logs": size(root / "logs"), "mem_available": mem.get("MemAvailable"),
            "swap_used": (mem["SwapTotal"] - mem["SwapFree"]) if "SwapTotal" in mem else None,
            "swap_total": mem.get("SwapTotal")}


def check_resources(r):
    """Attention items for a nearly full disk or little free memory."""
    if r["disk_free"] < DISK_ALARM:
        attention.note("watchdog", "disk", f"only {r['disk_free'] / 1e9:.1f} GB free on the disk of runtime/: saves and logs stop soon",
                       "bin/up saves; du -sh runtime/* | sort -h | tail", level="alarm")
    elif r["disk_free"] < DISK_WARN:
        attention.note("watchdog", "disk", f"{r['disk_free'] / 1e9:.1f} GB free on the disk of runtime/", "bin/up saves; du -sh runtime/* | sort -h | tail")
    else:
        attention.clear("watchdog", "disk")
    if r["mem_available"] is not None and r["mem_available"] < MEM_WARN:
        attention.note("watchdog", "memory", f"only {r['mem_available'] / 1e9:.1f} GB memory available", "free -m; ps -eo rss,cmd --sort=-rss | head")
    else:
        attention.clear("watchdog", "memory")


# --- the stream ---------------------------------------------------------------------------------

def stream_mark(text):
    """'start' / 'stop' from the last streaming marker in OBS's log, None when there is none."""
    last = None
    for m in STREAM_MARK.finditer(text):
        last = m.group(1).lower()
    return last


def stream_check(state, obs_running, text, now=None):
    """Remember whether the stream was live; returns an attention text when it was live and is not
    now because OBS went away or came back without it. Never starts anything."""
    now = now or time.time()
    was = state.get("stream", {}).get("live", False)
    mark = stream_mark(text) if obs_running else None
    if mark == "start":
        state["stream"] = {"live": True, "seen": now}
        return None
    if mark == "stop":   # stopped by the operator in this OBS run
        state["stream"] = {"live": False, "seen": now}
        return None
    if not was:
        return None
    since = time.strftime("%H:%M", time.localtime(state["stream"].get("seen", now)))
    if not obs_running:
        return f"OBS is not running; the stream was live (last seen {since}). The watchdog restarts OBS but never the stream"
    return f"OBS restarted and is not streaming; the stream was live until {since}. The operator starts it again"


# --- the client ---------------------------------------------------------------------------------

def client_log_state(text):
    """"dead" when the client's log shows a disconnect after its last join, "live" when it is
    in the game, None when the log says neither."""
    state = None
    for line in text.splitlines():
        if CLIENT_LIVE.search(line):
            state = "live"
        elif CLIENT_DEAD.search(line):
            state = "dead"
    return state


def server():
    """(answers, tick, claude connected) from one tiny RCON call; (False, None, None) on a timeout."""
    from . import rcon
    try:
        out = rcon.lua('local p = game.get_player("Claude") rcon.print(game.tick .. " " .. tostring(p ~= nil and p.connected))',
                       timeout=8).split()
        return True, int(out[0]), out[1] == "true"
    except Exception:
        return False, None, None


# --- starting windows ---------------------------------------------------------------------------

def rotate(path):
    """Keep the previous run's log as NAME.1 (the last lines before a crash are the evidence)."""
    path = Path(path)
    try:
        if path.exists() and path.stat().st_size > 0:
            os.replace(path, path.with_name(path.name + ".1"))
    except OSError:
        pass


def ensure_session():
    """The tmux session, created outside the operator's process tree and without the marker.
    Returns False when tmux cannot be reached."""
    if windows() is not None:
        sh("tmux", "set-environment", "-g", "-u", MARKER)
        return True
    sh("setsid", "-f", "tmux", "new-session", "-d", "-s", SESSION, "-n", "shell")
    for _ in range(50):
        if windows() is not None:
            sh("tmux", "set-environment", "-g", "-u", MARKER)
            return True
        time.sleep(0.1)
    return False


def obs_refresh_later(delay):
    """Re-attach OBS's game capture once the client's display exists (a black stream otherwise)."""
    try:
        subprocess.Popen(f"sleep {int(delay)}; bin/obs refresh", shell=True, cwd=ROOT, env=clean_env(),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass


def start_window(w, names):
    """Start the window's command (respawn when the window is there). Returns the tmux result."""
    if w.tee:
        rotate(LOGS / w.log)
    if w.name in names:
        r = sh("tmux", "respawn-window", "-k", "-t", f"{SESSION}:{w.name}", w.shell())
    else:
        r = sh("tmux", "new-window", "-d", "-t", SESSION, "-n", w.name, w.shell())
    record_start(w.name)
    return r


def up(only=None, out=print):
    """Start every wanted window whose process is not running. Returns the names started."""
    LOGS.mkdir(parents=True, exist_ok=True)
    try:
        DOWN.unlink()
    except OSError:
        pass
    if not ensure_session():
        out("tmux session could not be created")
        return []
    held = holds()
    started = []
    for w in WINDOWS:
        if only and w.name not in only:
            continue
        if alive(w.pattern):
            continue
        if not wanted(w, held):
            out(f"{w.name}: not started ({'held: bin/up release ' + w.name if w.name in held else 'stopped on purpose (its state file)'})")
            continue
        if w.name == "client" and "server" in started:
            time.sleep(8)   # let the server open its port before the client connects
        names = windows() or []
        r = start_window(w, names)
        ok = r is not None and r.returncode == 0
        out(f"{w.name}: started" + ("" if ok else f" (tmux: {(r.stderr.strip() if r else 'no answer')[:100]})"))
        started.append(w.name)
    if "client" in started or "obs" in started:
        obs_refresh_later(25)
    ensure_keeper()
    return started


# --- the keeper ---------------------------------------------------------------------------------

def keeper_running():
    try:
        KEEPER_LOCK.parent.mkdir(parents=True, exist_ok=True)
        with open(KEEPER_LOCK, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    except OSError:
        return False


def ensure_keeper():
    if keeper_running():
        return False
    LOGS.mkdir(parents=True, exist_ok=True)
    with open(KEEPER_LOG, "a") as f:
        subprocess.Popen(["setsid", "-f", "bin/up", "keep"], cwd=ROOT, env=clean_env(),
                         stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT)
    return True


def keeper_decision(session_up, watchdog_alive, beat_age, down, recent):
    """What the keeper does: None, "all" (bin/up), "watchdog" (only the watchdog) or "limit"."""
    if down:
        return None
    if not session_up:
        need = "all"
    elif not watchdog_alive or (beat_age is not None and beat_age > 180):
        need = "watchdog"
    else:
        return None
    return "limit" if len(recent) >= LIMIT else need


def keep():
    lock = open(KEEPER_LOCK, "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("keeper: already running")
        return

    def say(text):   # stdout is runtime/logs/keeper.log (ensure_keeper)
        print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)
    say(f"keeper up (pid {os.getpid()})")
    while True:
        try:
            try:
                beat = time.time() - OWN_BEAT.stat().st_mtime
            except OSError:
                beat = None
            st = load_state()
            wd = BY_NAME["watchdog"]
            what = keeper_decision(windows() is not None, alive(wd.pattern), beat, DOWN.exists(),
                                   recent_starts(st, "keeper"))
            if what == "limit":
                attention.note("watchdog", "keeper", f"the keeper restarted the stack {LIMIT} times in {WINDOW // 60} minutes and waits",
                               "bin/up check; tmux attach -t factorio", level="alarm")
            elif what:
                record_start("keeper")
                if what == "watchdog" and alive(wd.pattern):   # alive but its heartbeat is old: hung
                    say(f"watchdog heartbeat {int(beat)} s old: restarting it")
                    start_window(wd, windows() or [])
                else:
                    say("tmux session gone: bin/up" if what == "all" else "watchdog gone: starting it")
                    up(None if what == "all" else ["watchdog"], out=say)
        except Exception as error:   # the keeper must not die
            say(f"error: {error!r}"[:300])
        time.sleep(30)


# --- the watchdog loop --------------------------------------------------------------------------

def restart(name, state, why, dry=False):
    """Start the window again. Returns True when it was (or would be) done."""
    w = BY_NAME[name]
    if name not in SERVICES and alive(w.pattern):
        return False   # a running server, OBS, VOICEVOX or supervisor is never touched
    recent = recent_starts(load_state(), name)
    if len(recent) >= LIMIT:
        attention.note("watchdog", f"restart:{name}", f"{name} was started {LIMIT} times in {WINDOW // 60} minutes and is down again ({why})",
                       f"bin/up check; tmux attach -t {SESSION}:{name}   # read the error; then: bin/up {name}",
                       level="alarm" if name in ("server", "obs") else "warn")
        return False
    if dry:
        log(f"would restart {name}: {why}")
        return True
    names = windows()
    if names is None:
        attention.note("watchdog", "tmux", f"the tmux session {SESSION} is gone", "bin/up")
        return False
    if name == "client" and alive(w.pattern):
        # The game is a child of bin/client: without this a second client would join as Claude.
        sh("pkill", "-f", w.pattern)
        time.sleep(3)
    r = start_window(w, names)
    state.setdefault("started", {})[name] = time.time()
    if name in ("client", "obs"):
        # OBS loses the game picture when the client's display restarts (a black stream).
        obs_refresh_later(30)
    log(f"restarted {name}: {why}" + ("" if r and r.returncode == 0 else f" (tmux said: {(r.stderr.strip() if r else 'no answer')[:120]})"))
    return True


def look(state, dry=False):
    """One look at everything. Returns the lines of what was seen."""
    now = time.time()
    seen = []
    disk = load_state()
    started = state.setdefault("started", {})
    for name in BY_NAME:   # starts by bin/up or the keeper count for the grace too
        recent = recent_starts(disk, name, now)
        if recent:
            started[name] = max(started.get(name, 0), recent[-1])
    missing = state.setdefault("missing", {})
    answers, tick, connected = server()

    # 1. the server: a hung one is reported, never touched
    if not answers:
        state["silent"] = state.get("silent", 0) + 1
        seen.append(f"server: no RCON answer ({state['silent']} looks)")
        if state["silent"] >= 3 and alive(BY_NAME["server"].pattern):
            attention.note("watchdog", "server", "the game server runs but does not answer RCON (stalled or saving for long). "
                           "The watchdog never touches a running server", "tail -5 runtime/logs/server.log; bin/up check", level="alarm")
    else:
        if state.get("silent", 0) >= 3:
            log("server: answers again")
        state["silent"] = 0
        attention.clear("watchdog", "server")
        last = state.get("tick")
        if last and tick == last[0] and connected:
            if now - last[1] > 120:
                attention.note("watchdog", "tick", f"the game tick stands at {tick} for {int(now - last[1])} s although Claude is connected "
                               "(paused?)", "bin/rcon -l 'rcon.print(tostring(game.tick_paused))'")
        else:
            state["tick"] = (tick, now)
            attention.clear("watchdog", "tick")
        seen.append(f"server: tick {tick}, Claude {'connected' if connected else 'NOT connected'}")

    # 2. processes that are gone
    held = holds()
    for w in WINDOWS:
        if not w.restart:
            continue
        if now - started.get(w.name, 0) < w.grace:
            seen.append(f"{w.name}: just started")
            continue
        if alive(w.pattern):
            missing[w.name] = 0
            attention.clear("watchdog", f"restart:{w.name}")
            seen.append(f"{w.name}: running")
            continue
        if not wanted(w, held):
            missing[w.name] = 0
            seen.append(f"{w.name}: not running (held or stopped on purpose)")
            continue
        missing[w.name] = missing.get(w.name, 0) + 1
        seen.append(f"{w.name}: not running ({missing[w.name]} looks)")
        if missing[w.name] >= 2 and restart(w.name, state, "no process", dry):
            missing[w.name] = 0

    # 3. the client that runs but is not in the game
    client = BY_NAME["client"]
    if now - started.get("client", 0) >= client.grace and alive(client.pattern):
        try:
            said = client_log_state(CLIENT_LOG.read_text(encoding="utf-8", errors="replace")[-200000:])
        except OSError:
            said = None
        out = said == "dead" or (answers and connected is False)
        state["client_out"] = state.get("client_out", 0) + 1 if out else 0
        if out:
            seen.append(f"client: disconnected (log: {said}, server: {'connected' if connected else 'not connected'}; {state['client_out']} looks)")
        if state["client_out"] >= 3 and answers:   # a server that does not answer cannot take it back
            if restart("client", state, f"disconnected (log: {said})", dry):
                state["client_out"] = 0

    # 4. the director that runs but does not move
    director = BY_NAME["director"]
    if now - started.get("director", 0) >= director.grace and alive(director.pattern):
        try:
            age = now - HEARTBEAT.stat().st_mtime
        except OSError:
            age = None   # a director from before the heartbeat: leave it
        if age is not None:
            seen.append(f"director: heartbeat {int(age)} s ago")
            if age > FROZEN and answers:
                restart("director", state, f"no heartbeat for {int(age)} s", dry)

    # 5. the stream: remembered, never started
    try:
        text = OBS_LOG.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    obs_running = alive(BY_NAME["obs"].pattern)
    if not dry:
        box = {}

        def change(s):
            box["warn"] = stream_check(s, obs_running, text, now)
        update_state(change)
        if box["warn"]:
            attention.note("watchdog", "stream", box["warn"], "bin/obs status   # then the operator: bin/obs start", level="alarm")
            seen.append("stream: " + box["warn"])
        else:
            attention.clear("watchdog", "stream")

    # 6. saves and resources
    if not dry:
        try:
            made = hourly_backup(now)
            if made:
                log(f"hourly backup {made.name}")
        except OSError as error:
            log(f"hourly backup failed: {error!r}"[:200])
        if now - state.get("resources", 0) > RESOURCES_EVERY:
            state["resources"] = now
            try:
                check_resources(resources())
            except OSError:
                pass
        if not keeper_running():
            ensure_keeper()
            log("keeper was not running: started")
        try:
            OWN_BEAT.write_text(str(int(now)))
        except OSError:
            pass
    return seen


def main():
    args = sys.argv[1:]
    if args and args[0] in ("-h", "--help"):
        sys.exit(__doc__)
    state = {}
    if args[:1] == ["once"]:
        print("\n".join(look(state, dry=True)))
        return
    log("watchdog started: " + ", ".join(w.name for w in WINDOWS if w.restart)
        + "; a running server, OBS or VOICEVOX is never touched, the stream never started")
    while True:
        try:
            look(state)
        except Exception as error:   # the watchdog itself must not die
            log(f"error: {error!r}"[:300])
        time.sleep(EVERY)


# --- bin/up check and bin/up saves --------------------------------------------------------------

def age_text(seconds):
    if seconds is None:
        return "-"
    seconds = int(seconds)
    return f"{seconds} s" if seconds < 120 else f"{seconds // 60} min" if seconds < 7200 else f"{seconds // 3600} h"


def classify(running, recent, held_or_stopped):
    """running / missing / crash-loop / held for one window."""
    if len(recent) >= LIMIT:
        return "crash-loop"
    if running:
        return "running"
    return "held" if held_or_stopped else "missing"


def check(out=print):
    now = time.time()
    st = load_state()
    names = windows()
    held = holds()
    tmux_pid = tmux_server_pid()
    out(f"tmux session {SESSION}: " + ("missing" if names is None else f"{len(names)} windows"
        + ("" if tmux_pid is None else "; tmux server " + ("CARRIES the T3 marker (dies with the operator's Claude session)" if marked(tmux_pid) else "clean"))))
    out(f"keeper: {'running' if keeper_running() else 'NOT running (bin/up starts it)'}"
        + ("; bin/up down is in force" if DOWN.exists() else ""))
    out(f"{'window':10} {'state':11} {'pid':>8} {'starts/30m':>10} {'log age':>8}  notes")
    bound = 0
    for w in WINDOWS:
        ps = pids(w.pattern)
        recent = recent_starts(st, w.name, now)
        try:
            log_age = now - (LOGS / w.log).stat().st_mtime
        except OSError:
            log_age = None
        notes = []
        if w.name in held:
            notes.append("held")
        elif w.kind == "supervisor" and stopped(w.name):
            notes.append("stopped on purpose")
        if names is not None and w.name not in names and ps:
            notes.append("runs outside its window")
        if any(marked(p) for p in ps):
            notes.append("T3 marker")
            bound += 1
        state = classify(bool(ps), recent, bool(notes[:1]) and notes[0] in ("held", "stopped on purpose"))
        out(f"{w.name:10} {state:11} {(ps[0] if ps else '-'):>8} {len(recent):>10} {age_text(log_age):>8}  {', '.join(notes)}")
    extra = [n for n in (names or []) if n not in BY_NAME and n != "shell"]
    if extra:
        out("other windows (not managed by bin/up): " + ", ".join(extra))
    if bound or (tmux_pid and marked(tmux_pid)):
        out("! processes with the T3 marker are SIGKILLed when the operator's Claude session restarts."
            " Planned restart: docs/ops.md, 'T3 marker'.")


def saves_report(out=print):
    skipped = []
    best = newest_save(report=skipped)
    out(f"bin/server would load: {best.name if best else 'NOTHING VALID (falls back to coop.zip)'}")
    for p in saves_by_age()[:14]:
        mark = "ok " if valid_save(p) else "BAD"
        out(f"  {mark} {time.strftime('%m-%d %H:%M', time.localtime(p.stat().st_mtime))} {p.stat().st_size / 1e6:6.1f} MB  {p.name}")
    hourly = sorted(HOURLY.glob("*.zip")) if HOURLY.exists() else []
    out(f"hourly copies: {len(hourly)} (keep {HOURLY_KEEP})" + (f", {hourly[0].name} .. {hourly[-1].name}" if hourly else ""))
    r = resources()
    out(f"disk: {r['disk_free'] / 1e9:.0f} GB free of {r['disk_total'] / 1e9:.0f} GB; saves {r['saves'] / 1e6:.0f} MB, logs {r['logs'] / 1e6:.0f} MB")
    if r["mem_available"] is not None:
        out(f"memory: {r['mem_available'] / 1e9:.1f} GB available; swap {(r['swap_used'] or 0) / 1e9:.1f} of {(r['swap_total'] or 0) / 1e9:.1f} GB used")


def up_main():
    args = sys.argv[1:]
    cmd = args[0] if args else ""
    if cmd in ("-h", "--help", "help"):
        sys.exit(__doc__)
    if cmd == "check":
        check()
    elif cmd == "saves":
        saves_report()
    elif cmd == "keep":
        keep()
    elif cmd in ("hold", "release") and len(args) == 2 and args[1] in BY_NAME:
        set_hold(args[1], cmd == "hold")
        print(f"{args[1]}: {'held (not started again)' if cmd == 'hold' else 'released'}")
    elif cmd == "down":
        DOWN.parent.mkdir(parents=True, exist_ok=True)
        DOWN.write_text(str(int(time.time())))
        sh("tmux", "kill-session", "-t", SESSION)
        print("session stopped; the keeper stays idle until bin/up")
    else:
        unknown = [a for a in args if a not in BY_NAME]
        if unknown:
            sys.exit(f"unknown window {' '.join(unknown)}; windows: {' '.join(BY_NAME)}\n" + __doc__)
        up(args or None)
        r = sh("tmux", "list-windows", "-t", SESSION, "-F", "#I #W")
        if r and r.returncode == 0:
            print(r.stdout.rstrip())
