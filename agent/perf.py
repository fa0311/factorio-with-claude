"""Server performance: measure UPS and what the scripts cost, and tell supervisors how much room is left.

  bin/perf                 one sample now (UPS over 20 s, RCON round trip, workers by role, path requests)
  bin/perf profile [TICKS] [--parts]  what each Lua module's on_tick and event handlers cost (default
                           300 ticks); --parts: crew's own parts too (inflates crew's total)
  bin/perf run             the logger: a sample every minute, a profile every PROFILE_EVERY samples,
                           into runtime/perf.json (lives in the tmux window `perf`)
  bin/perf show            the last sample and profile from runtime/perf.json
  bin/perf stalls [SECONDS] read the tick 4 times a second (default 60 s): when frames stall and for how long
  bin/perf check [MODULE]  does lua/modules/MODULE.lua (crew) compile in the game (compiled, not run)
  bin/perf unwrap          take the profiling wrappers off every module (after a crash mid-profile)

Governor for the supervisors (reads runtime/perf.json, never the game):
  perf.ups_share()         measured UPS / 60 (1.0 = full speed), None when the logger is not running
  perf.ups_ok()            ups_share() >= UPS_OK (True when there is no fresh data, so nothing blocks on it)
  perf.headroom()          free share of the tick, 0..1 (see below)
  perf.allow(role, now)    workers `role` may have: now + its share of the workers that still fit

How the module costs are measured (Factorio 2.1 has no clock in Lua): a LuaProfiler is restarted and
stopped around each module's on_tick and each event handler, and the sums are printed through
rcon.print (a profiler can only be read as text). The modules live in `storage.claude_source` and are
compiled by the save's boot script; `profile` commits each module again wrapped in a timing shell
(the original source, unchanged, inside), waits, reads the sums and commits the original back. A
module that someone reloads meanwhile is left alone (its new source has no shell). See docs/perf.md.
"""
import json
import re
import sys
import time
from pathlib import Path

from . import rcon
from .paths import RUNTIME, write_atomic

OUT = RUNTIME / "perf.json"
LOG = RUNTIME / "logs" / "perf.log"

TICK_RATE = 60.0          # the game's own speed: UPS is reported as a share of it
WINDOW = 20.0             # seconds of one UPS measurement
EVERY = 60.0              # seconds between samples written to perf.json
PROFILE_EVERY = 10        # samples between two profiles (a profile recompiles every module twice)
PROFILE_TICKS = 300
HISTORY = 24 * 60         # samples kept (one a minute: a day)
FRESH = 3 * EVERY         # older data does not count for the governor

UPS_OK = 57.0 / TICK_RATE    # below this share of full speed nothing new should be added
SCRIPT_SHARE = 0.5           # share of one tick (1/60 s) the scripts may use; the engine needs the rest
# Of the workers that still fit, the share each supervisor may take (the rest is kept spare).
SHARES = {"garrison": 0.3, "explore": 0.3, "arsenal": 0.1, "builder": 0.2}


def log(text):
    line = time.strftime("%H:%M:%S ") + text
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


# --- the game (bounded calls only) -------------------------------------------------------

def _timed(code):
    t0 = time.time()
    out = rcon.lua(code)
    return out, time.time() - t0


def ups(seconds=WINDOW):
    """UPS as game ticks over wall-clock time between two reads (each read's time taken at its
    midpoint), and the larger RCON round trip of the two."""
    t0 = time.time()
    a, rt1 = _timed("rcon.print(game.tick)")
    time.sleep(seconds)
    t2 = time.time()
    b, rt2 = _timed("rcon.print(game.tick)")
    wall = (t2 + rt2 / 2) - (t0 + rt1 / 2)
    rate = (int(b) - int(a)) / wall
    return {"ups": round(rate, 2), "share": round(rate / TICK_RATE, 4), "rtt": round(max(rt1, rt2), 3),
            "tick": int(b)}


# One line per worker: name, command, armed, brave, loop job, player. Path requests in flight and their answers.
CENSUS = r'''
local s = storage.claude and storage.claude.crew
if not s then rcon.print("{}") return end
local out = {paths = 0, stats = s.path_stats, tick = game.tick, workers = {}}
for _ in pairs(s.paths) do out.paths = out.paths + 1 end
for name, w in pairs(s.workers) do
  local e = w.entity
  if e and e.valid then
    local ammo = e.get_inventory(defines.inventory.character_ammo)
    out.workers[name] = {w.cmd and w.cmd.type or "", (ammo and not ammo.is_empty()) and 1 or 0,
      w.brave and 1 or 0, w.loop and 1 or 0, e.player and 1 or 0}
  end
end
rcon.print(helpers.table_to_json(out))
'''


def census():
    raw = json.loads(rcon.lua(CENSUS) or "{}")
    workers = raw.get("workers") or {}
    if isinstance(workers, list):   # an empty Lua table comes back as []
        workers = {}
    return {"paths": raw.get("paths", 0), "path_stats": raw.get("stats") or {}, "workers": workers}


# --- roles ---------------------------------------------------------------------------------

def _pools():
    """[(role, set of names)] from each tool's own name lists, the most specific first."""
    out = []

    def add(role, fn):
        try:
            out.append((role, set(fn())))
        except Exception:  # a tool that does not import is left out, its workers count as "other"
            pass

    def mod(name):
        return __import__(f"agent.{name}", fromlist=["x"])

    add("builder", lambda: mod("build").NAMES)
    add("helper", lambda: mod("build").HELPERS)
    add("hauler", lambda: mod("quartermaster").HAULERS)
    add("assault", lambda: list(mod("assault").NAMES) + list(mod("assault").WAVE_NAMES))
    add("rescue", lambda: mod("sentinel").RESCUE)
    add("arsenal", lambda: mod("arsenal").own_names())
    add("garrison", lambda: [a + b for b in mod("garrison").B for a in mod("garrison").A])
    add("explore", lambda: [a + b for b in mod("explore").B for a in mod("explore").A])
    return out


def classify(workers, pools):
    """{role: count}. workers: {name: [cmd, armed, brave, job, player]} from census()."""
    roles = {}
    for name, w in workers.items():
        role = "player" if w[4] else next((r for r, names in pools if name in names), "other")
        roles[role] = roles.get(role, 0) + 1
    return dict(sorted(roles.items(), key=lambda kv: -kv[1]))


def summarise(workers):
    doing, armed, brave = {}, 0, 0
    for w in workers.values():
        key = w[0] or "idle"
        doing[key] = doing.get(key, 0) + 1
        armed += w[1]
        brave += w[2]
    return {"doing": dict(sorted(doing.items(), key=lambda kv: -kv[1])), "armed": armed, "brave": brave}


# --- profiling -----------------------------------------------------------------------------

HEAD = "-- perf-wrap v1\n"
OPEN, CLOSE = "local __src = [=====[\n", "]=====]\n"
# The shell around a module. Profilers are made on first use (never in on_load, where a client
# that joins while a module is wrapped compiles it): they live outside storage and only time.
FOOT = r'''
local M = load(__src, "=claude/" .. __name, "t")()
local acc, calls, sp, ids = {}, {}, nil, nil
local function timed(key, f)
  return function(e)
    sp = sp or helpers.create_profiler(true)
    sp.reset()
    f(e)
    sp.stop()
    if not acc[key] then acc[key], calls[key] = helpers.create_profiler(true), 0 end
    acc[key].add(sp)
    calls[key] = calls[key] + 1
  end
end
if M.on_tick then M.on_tick = timed("on_tick", M.on_tick) end
if M.events then
  ids = {}
  for k, v in pairs(defines.events) do ids[v] = k end
  for id, h in pairs(M.events) do M.events[id] = timed(ids[id] or tostring(id), h) end
end
M.__perf = function()
  for key, p in pairs(acc) do rcon.print({"", "perf ", __name, " ", key, " ", calls[key], " ", p}) end
end
return M
'''

WRAP = r'''
local HEAD, OPEN, CLOSE, FOOT = %s, %s, %s, %s
local want = {}
for _, n in ipairs(helpers.json_to_table(%s)) do want[n] = true end
local done, skipped = {}, {}
for _, name in ipairs(storage.claude_order) do
  local src = storage.claude_source[name]
  if want[name] and src then
    if src:sub(1, #HEAD) == HEAD then done[#done + 1] = name   -- already wrapped
    elseif storage.claude_buffer[name] or src:find("]=====]", 1, true) then skipped[#skipped + 1] = name
    else
      local ok, err = pcall(function()
        remote.call("claude", "append", name, HEAD .. "local __name = " .. string.format("%%q", name) .. "\n"
          .. OPEN .. src .. CLOSE .. FOOT)
        remote.call("claude", "commit", name)
      end)
      if ok then done[#done + 1] = name else skipped[#skipped + 1] = name .. ":" .. tostring(err) end
    end
  end
end
rcon.print(helpers.table_to_json({tick = game.tick, wrapped = done, skipped = skipped}))
'''

UNWRAP = r'''
local HEAD, OPEN, TAIL = %s, %s, %s
local done = {}
for _, name in ipairs(storage.claude_order) do
  local src = storage.claude_source[name]
  if src and src:sub(1, #HEAD) == HEAD and src:sub(-#TAIL) == TAIL and not storage.claude_buffer[name] then
    local at = src:find(OPEN, 1, true)
    if at then
      local original = src:sub(at + #OPEN, #src - #TAIL)
      local ok = pcall(function()
        remote.call("claude", "append", name, original)
        remote.call("claude", "commit", name)
      end)
      if ok then done[#done + 1] = name end
    end
  end
end
rcon.print(helpers.table_to_json({tick = game.tick, unwrapped = done}))
'''

REPORT = r'''
rcon.print("tick " .. game.tick)
local n = 0
for _ in pairs(storage.claude.crew and storage.claude.crew.workers or {}) do n = n + 1 end
rcon.print("workers " .. n)
for _, name in ipairs(helpers.json_to_table(%s)) do
  pcall(remote.call, "claude", "call", name, "__perf")
end
pcall(remote.call, "claude", "call", "crew", "perf_report")
'''


def _q(text):
    """A Lua string literal for any text (long bracket of a level the text does not contain)."""
    level = 0
    while f"]{'=' * level}]" in text or text.endswith("]" + "=" * level):
        level += 1
    eq = "=" * level
    return f"[{eq}[\n{text}]{eq}]"


def wrap(names):
    return json.loads(rcon.lua(WRAP % (_q(HEAD), _q(OPEN), _q(CLOSE), _q(FOOT), _q(json.dumps(names)))))


def unwrap():
    return json.loads(rcon.lua(UNWRAP % (_q(HEAD), _q(OPEN), _q(CLOSE + FOOT))))


DURATION = re.compile(r"^perf (\S+) (\S+) (\d+) Duration: ([\d.]+)ms$")
PART = re.compile(r"^crewpart (.+) (\d+) Duration: ([\d.]+)ms$")


def parse_report(text):
    """{'tick': N, 'rows': [(module, key, calls, ms)], 'parts': [(section, calls, ms)]} from the
    REPORT output (parts: crew's own timing of each part of its tick, when it has it)."""
    tick, workers, rows, parts = None, None, [], []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("tick "):
            tick = int(line.split()[1])
        if line.startswith("workers "):
            workers = int(line.split()[1])
        m = DURATION.match(line)
        if m:
            rows.append((m.group(1), m.group(2), int(m.group(3)), float(m.group(4))))
        m = PART.match(line)
        if m:
            parts.append((m.group(1), int(m.group(2)), float(m.group(3))))
    return {"tick": tick, "workers": workers, "rows": rows, "parts": parts}


def correct_parts(parts, span):
    """crew's parts with the cost of the timing taken off: each part is one lap, and the "overhead"
    part is a lap with nothing in it, so every part pays its calls x the overhead per call."""
    over = next(((c, ms) for k, c, ms in parts if k == "overhead"), None)
    per = over[1] / over[0] if over and over[0] else 0.0
    out = []
    for k, c, ms in parts:
        if k == "overhead":
            continue
        net = max(0.0, ms - c * per)
        out.append({"section": k, "calls": c, "ms": round(net, 3), "ms_per_tick": round(net / span, 4),
                    "us_per_call": round(net / c * 1000, 2) if c else 0.0})
    out.sort(key=lambda r: -r["ms"])
    return out


def modules():
    return [n for n in json.loads(rcon.lua("rcon.print(helpers.table_to_json(storage.claude_order))")) if n != "hello"]


def profile(ticks=PROFILE_TICKS, names=None, parts=False):
    """Wrap the modules, let `ticks` game ticks pass, read the sums, unwrap. Returns per module and
    handler: calls, total ms, ms per tick (over the ticks that passed). With parts, crew also times
    each part of its tick (chart, defend, flee, each command): that timing itself costs about as
    much as crew does, so the module totals of such a profile are not comparable with others."""
    names = names or modules()
    w = wrap(names)
    start = w["tick"]
    try:
        if parts and "crew" in w["wrapped"]:   # crew times its own parts too (a crew without perf_start says so)
            rcon.lua('pcall(remote.call, "claude", "call", "crew", "perf_start")')
        deadline = time.time() + ticks / TICK_RATE * 4 + 10
        while time.time() < deadline:
            time.sleep(min(2.0, ticks / TICK_RATE / 4))
            if int(rcon.lua("rcon.print(game.tick)")) - start >= ticks:
                break
        raw = parse_report(rcon.lua(REPORT % _q(json.dumps(w["wrapped"]))))
    finally:
        u = unwrap()
    span = max(1, (raw["tick"] or start) - start)
    rows = [{"module": m, "handler": k, "calls": c, "ms": round(ms, 3), "ms_per_tick": round(ms / span, 4)}
            for m, k, c, ms in raw["rows"]]
    rows.sort(key=lambda r: -r["ms"])
    total = sum(r["ms"] for r in rows)
    parts = correct_parts(raw["parts"], span)
    parts.sort(key=lambda r: -r["ms"])
    return {"at": time.time(), "ticks": span, "parts": parts, "workers": raw["workers"], "rows": rows, "crew": parts, "ms_per_tick": round(total / span, 4),
            "tick_share": round(total / span / (1000 / TICK_RATE), 4),
            "wrapped": w["wrapped"], "skipped": w["skipped"], "unwrapped": u["unwrapped"]}


def stalls(seconds=WINDOW, every=0.25, rate=TICK_RATE):
    """Read game.tick every `every` s for `seconds`. A read that comes back late, or after which the
    game gained fewer ticks than the wall clock allows, marks a stall: a frame that took long, most
    often a slow RCON command of some tool (the server runs commands between ticks). Returns
    {"lost": share of the ticks the wall clock allowed that did not happen, "stalls": [[clock,
    seconds lost]]} for stalls longer than three ticks."""
    out, prev = [], None
    end = time.time() + seconds
    first = None
    while time.time() < end:
        t0 = time.time()
        tick = int(rcon.lua("rcon.print(game.tick)"))
        t1 = time.time()
        if first is None:
            first = (t0, tick)
        if prev:
            wall = t1 - prev[0]
            lost = wall - (tick - prev[1]) / rate
            if lost > 3 / rate:
                out.append([time.strftime("%H:%M:%S", time.localtime(t1)), round(lost, 3)])
        prev = (t1, tick)
        time.sleep(max(0.0, every - (time.time() - t0)))
    wall = prev[0] - first[0] if prev and first else 0
    gained = prev[1] - first[1] if prev and first else 0
    return {"seconds": round(wall, 1), "ups": round(gained / wall, 2) if wall else None,
            "lost": round(max(0.0, 1 - gained / (wall * rate)), 4) if wall else None, "stalls": out}


def check(name):
    """Does lua/modules/NAME.lua compile in the game's Lua? The source goes into a scratch buffer
    of the boot script (never committed, emptied again) and is only compiled, not run."""
    from .crew import CHUNK, _lua_value
    from .paths import LUA
    source = (LUA / "modules" / f"{name}.lua").read_text()
    scratch = f"perfcheck-{name}"
    if rcon.lua(f'rcon.print(storage.claude_buffer[ {_lua_value(scratch)} ] == nil)').strip() != "true":
        return "busy: another check is under way"
    try:
        for i in range(0, len(source), CHUNK):
            out = rcon.lua(f'remote.call("claude", "append", {_lua_value(scratch)}, {_lua_value(source[i:i + CHUNK])})')
            if out.strip():
                return out.strip()
        return rcon.lua(f'local f, err = load(storage.claude_buffer[ {_lua_value(scratch)} ], "=claude/{name}", "t") '
                        f'rcon.print(f and "compiles" or err)').strip()
    finally:
        rcon.lua(f'storage.claude_buffer[ {_lua_value(scratch)} ] = nil')


# --- samples and perf.json -----------------------------------------------------------------

def sample(pools=None, seconds=WINDOW):
    """UPS read four times a second over `seconds` (so the stalls are seen too), then the census."""
    t0 = time.time()
    rcon.lua("rcon.print(game.tick)")
    rtt = time.time() - t0
    st = stalls(seconds)
    u = {"ups": st["ups"], "share": round(st["ups"] / TICK_RATE, 4), "rtt": round(rtt, 3), "lost": st["lost"],
         "stalls": st["stalls"]}
    c = census()
    pools = pools if pools is not None else _pools()
    return {"at": time.time(), **u, "paths": c["paths"], "path_stats": c["path_stats"],
            "workers": len(c["workers"]), "roles": classify(c["workers"], pools), **summarise(c["workers"])}


def load_state(path=OUT):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def record(state, s=None, prof=None, history=HISTORY):
    """Add a sample (and a profile) to the state dict perf.json holds."""
    if s:
        state["last"] = s
        state.setdefault("history", []).append(
            {k: s.get(k) for k in ("at", "ups", "lost", "rtt", "workers", "paths")})
        del state["history"][:-history]
    if prof:
        state["profile"] = prof
        state.setdefault("profiles", []).append(
            {"at": prof["at"], "ms_per_tick": prof["ms_per_tick"], "workers": (state.get("last") or {}).get("workers"),
             "top": [[r["module"], r["handler"], r["ms_per_tick"]] for r in prof["rows"][:5]]})
        del state["profiles"][:-history // PROFILE_EVERY]
    return state


# --- the governor ----------------------------------------------------------------------------

def _fresh(state, now=None):
    last = state.get("last")
    if not last or (now or time.time()) - last.get("at", 0) > FRESH:
        return None
    return last


def ups_share(state=None, now=None):
    last = _fresh(state if state is not None else load_state(), now)
    return last and last["share"]


def ups_ok(state=None, now=None):
    """Is the server at full speed (UPS_OK of 60 or better)? True when nothing fresh is known."""
    share = ups_share(state, now)
    return share is None or share >= UPS_OK


def headroom(state=None, now=None):
    """Free share of the tick, 0..1: the smaller of
      - how far UPS is above UPS_OK, as a share of the way from UPS_OK to full speed, and
      - the share of SCRIPT_SHARE of the tick that the measured Lua (last profile) leaves free.
    1.0 when nothing fresh is known (the governor never blocks on a missing logger)."""
    state = state if state is not None else load_state()
    last = _fresh(state, now)
    if not last:
        return 1.0
    speed = (last["share"] - UPS_OK) / (1 - UPS_OK)
    prof = state.get("profile") or {}
    script = 1 - prof.get("tick_share", 0) / SCRIPT_SHARE
    return round(max(0.0, min(1.0, speed, script)), 3)


def per_worker_share(state):
    """Share of the tick one worker costs (crew + endgame + rail, which loop over every worker)."""
    prof, last = state.get("profile") or {}, state.get("last") or {}
    if prof.get("parts"):
        return None   # crew timed its parts: its total carries the timing's own cost
    n = prof.get("workers") or last.get("workers") or 0
    ms = sum(r["ms_per_tick"] for r in prof.get("rows", []) if r["handler"] == "on_tick"
             and r["module"] in ("crew", "endgame", "rail"))
    if not n or not ms:
        return None
    return ms / n / (1000 / TICK_RATE)


def allow(role, now_count, state=None, now=None):
    """How many workers `role` may have: what it has now plus its SHARES part of the workers that fit
    in the free script share of the tick (headroom x SCRIPT_SHARE over one worker's measured share).
    Below UPS_OK the role shrinks in proportion to how far UPS is short of it. Without fresh data
    (or without a profile) the count stays as it is."""
    state = state if state is not None else load_state()
    last = _fresh(state, now)
    if not last:
        return now_count
    if last["share"] < UPS_OK:
        return int(now_count * last["share"] / UPS_OK)
    cost = per_worker_share(state)
    if not cost:
        return now_count
    free = headroom(state, now) * SCRIPT_SHARE   # share of a tick the scripts may still take
    return now_count + int(free / cost * SHARES.get(role, 0.0))


# --- commands --------------------------------------------------------------------------------

def show(s=None, prof=None):
    if s:
        st = s.get("stalls") or []
        print(f"UPS {s['ups']} ({s['share'] * 100:.1f}% of {TICK_RATE:.0f}; {len(st)} stalls of 3+ ticks, "
              f"{sum(x[1] for x in st) * 1000:.0f} ms in them), RCON {s['rtt'] * 1000:.0f} ms, "
              f"{s['workers']} workers ({s['armed']} armed, {s['brave']} brave), "
              f"path requests in flight {s['paths']} (since load: " + ", ".join(
                  f"{k} {v}" for k, v in sorted((s.get("path_stats") or {}).items())) + ")")
        print("  roles: " + ", ".join(f"{k} {v}" for k, v in s["roles"].items()))
        print("  doing: " + ", ".join(f"{k} {v}" for k, v in s["doing"].items()))
    if prof:
        print(f"Lua over {prof['ticks']} ticks with {prof.get('workers')} workers: {prof['ms_per_tick']:.3f} ms/tick "
              f"({prof['tick_share'] * 100:.1f}% of a tick)")
        for r in prof["rows"]:
            print(f"  {r['module']:9} {r['handler']:38} {r['calls']:>6} calls {r['ms']:9.2f} ms "
                  f"{r['ms_per_tick']:7.4f} ms/tick")
        if prof.get("skipped"):
            print("  not measured: " + ", ".join(prof["skipped"]))
        if prof.get("crew"):
            print("  crew inside (the timing's own cost taken off):")
            for r in prof["crew"]:
                print(f"    {r['section']:24} {r['calls']:>7} {r['ms']:9.2f} ms {r['ms_per_tick']:7.4f} ms/tick"
                      f" {r.get('us_per_call', 0):8.2f} us/call")


LOAD_LUA = ('local f, n = game.forces.enemy, 0 for _, k in pairs({"small-biter", "medium-biter", "big-biter", '
            '"behemoth-biter", "small-spitter", "medium-spitter", "big-spitter", "behemoth-spitter"}) do '
            'n = n + f.get_entity_count(k) end local p = game.forces.player '
            'rcon.print(n .. " " .. p.get_entity_count("construction-robot") + p.get_entity_count("logistic-robot"))')


def world_load():
    """(enemy units alive, robots in the air): two counters the game keeps (no search), written on
    every perf line so that the minutes at 53 UPS can be laid beside them (2026-12-21: the server
    falls to 53 for about ten minutes at a time whatever the RCON load is)."""
    try:
        from . import rcon
        a, b = rcon.lua(LOAD_LUA).split()
        return int(a), int(b)
    except Exception:
        return None, None


def run():
    unwrap()   # a crash mid-profile may have left shells on
    state, pools, n = load_state(), _pools(), 0
    log(f"perf: started; a sample every {EVERY:.0f} s, a profile every {PROFILE_EVERY} samples")
    while True:
        began = time.time()
        try:
            s = sample(pools)
            load = world_load()
            prof = profile() if n % PROFILE_EVERY == 0 else None
            record(state, s, prof)
            write_atomic(OUT, json.dumps(state, ensure_ascii=False))
            log(f"UPS {s['ups']} (stalls {len(s['stalls'])}, {s['lost'] * 100:.1f}% lost) RCON {s['rtt'] * 1000:.0f} ms workers {s['workers']} paths {s['paths']} enemies {load[0]} flying {load[1]}" + (f" | Lua {prof['ms_per_tick']:.3f} ms/tick: " + ", ".join(
                    f"{r['module']}.{r['handler']} {r['ms_per_tick']:.3f}" for r in prof["rows"][:4]) if prof else ""))
            n += 1
        except Exception as problem:  # the server restarts, RCON times out: try again next minute
            log(f"perf: {type(problem).__name__}: {problem}")
        time.sleep(max(1.0, EVERY - (time.time() - began)))


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else "sample"
    if cmd == "sample":
        show(sample())
    elif cmd == "profile":
        rest = [a for a in args[1:] if not a.startswith("--")]
        prof = profile(int(rest[0]) if rest else PROFILE_TICKS, parts="--parts" in args)
        show(prof=prof)
    elif cmd == "run":
        run()
    elif cmd == "show":
        state = load_state()
        show(state.get("last"), state.get("profile"))
        print(f"governor: ups_ok {ups_ok(state)}, headroom {headroom(state)}, "
              + ", ".join(f"{r} +{allow(r, 0, state)}" for r in SHARES))
    elif cmd == "stalls":
        r = stalls(float(args[1]) if len(args) > 1 else 60.0)
        print(f"{r['seconds']} s: {r['ups']} UPS, {r['lost'] * 100:.1f}% of the ticks lost; "
              f"{len(r['stalls'])} stalls of 3+ ticks, {sum(x[1] for x in r['stalls']):.2f} s in them")
        for at, lost in r["stalls"]:
            print(f"  {at}  {lost * 1000:.0f} ms")
    elif cmd == "check":
        print(check(args[1] if len(args) > 1 else "crew"))
    elif cmd == "unwrap":
        print(unwrap())
    else:
        sys.exit(__doc__)
