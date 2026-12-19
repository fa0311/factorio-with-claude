"""Drive the streamed "Claude" character like a player would.

Walking and hand-mining go through real keyboard and mouse input on the private
display, so viewers see normal play. Crafting, placing and item transfers go through
Lua, but always pay from the character's inventory and respect reach.

  bin/body pos
  bin/body walk X Y
  bin/body mine NAME COUNT          hand-mine the nearest NAME entity within reach
  bin/body craft RECIPE COUNT
  bin/body place ITEM X Y [DIR]     DIR: north|east|south|west
  bin/body put X Y ITEM COUNT       move items from the inventory into the entity at X,Y
  bin/body take X Y                 take everything out of the entity at X,Y
  bin/body inv
"""
import math
import os
import subprocess
import sys
import time

from . import rcon

PLAYER = "Claude"
DISPLAY = os.environ.get("STREAM_DISPLAY", ":2")
SCREEN_CENTRE = (960, 540)
PIXELS_PER_TILE = 32  # at zoom 1
P = f'local p = game.players["{PLAYER}"] '


def _xdo(*args):
    subprocess.run(["xdotool", *args], check=True, env={**os.environ, "DISPLAY": DISPLAY})


def _lua(code):
    return rcon.lua(P + code).strip()


def pos():
    x, y = _lua('rcon.print(p.position.x .. " " .. p.position.y)').split()
    return float(x), float(y)


def walk(x, y, tolerance=0.4, timeout=120):
    """Walk to (x, y) by holding WASD, steering from the position the server reports."""
    held = set()

    def hold(wanted):
        for key in held - wanted:
            _xdo("keyup", key)
        for key in wanted - held:
            _xdo("keydown", key)
        held.clear()
        held.update(wanted)

    deadline = time.time() + timeout
    last, stuck_since = None, time.time()
    try:
        while time.time() < deadline:
            px, py = pos()
            dx, dy = x - px, y - py
            if abs(dx) <= tolerance and abs(dy) <= tolerance:
                return True
            wanted = set()
            if abs(dx) > tolerance:
                wanted.add("d" if dx > 0 else "a")
            if abs(dy) > tolerance:
                wanted.add("s" if dy > 0 else "w")
            if last and math.dist(last, (px, py)) > 0.05:
                stuck_since = time.time()
            elif time.time() - stuck_since > 2:
                # Blocked by something: sidestep along the other axis for a moment.
                side = {"w", "s"} if wanted & {"a", "d"} else {"a", "d"}
                hold({sorted(side)[int(time.time()) % 2]})
                time.sleep(0.5)
                stuck_since = time.time()
            last = (px, py)
            hold(wanted)
            # Near the goal, tap instead of holding so we do not overshoot.
            if max(abs(dx), abs(dy)) < 2:
                time.sleep(0.03)
                hold(set())
            time.sleep(0.03)
        return False
    finally:
        hold(set())


def mine(name, count, timeout=300):
    """Hand-mine `count` items from the nearest `name` entity within reach."""
    _lua("p.zoom = 1")
    have = lambda: int(_lua(f'rcon.print(p.get_main_inventory().get_item_count("{name}"))'))
    start = have()
    deadline = time.time() + timeout
    try:
        while have() - start < count and time.time() < deadline:
            target = _lua(
                f'local es = p.surface.find_entities_filtered{{name="{name}", position=p.position, '
                "radius=p.resource_reach_distance - 0.5} "
                "if #es == 0 then rcon.print('none') else "
                "local e = p.surface.get_closest(p.position, es) "
                "rcon.print(e.position.x - p.position.x .. ' ' .. e.position.y - p.position.y) end"
            )
            if target == "none":
                return have() - start
            dx, dy = (float(v) for v in target.split())
            _xdo(
                "mousemove",
                str(round(SCREEN_CENTRE[0] + dx * PIXELS_PER_TILE)),
                str(round(SCREEN_CENTRE[1] + dy * PIXELS_PER_TILE)),
            )
            _xdo("mousedown", "3")
            time.sleep(1.0)
    finally:
        _xdo("mouseup", "3")
    return have() - start


def craft(recipe, count):
    return int(_lua(f'rcon.print(p.begin_crafting{{recipe="{recipe}", count={count}}})'))


def place(item, x, y, direction="north"):
    """Build `item` from the inventory at (x, y); it must be within build reach."""
    return _lua(
        f'local pos = {{{x}, {y}}} local dir = defines.direction.{direction} '
        f'if p.get_item_count("{item}") < 1 then rcon.print("no item") return end '
        "local d = math.sqrt((pos[1]-p.position.x)^2 + (pos[2]-p.position.y)^2) "
        'if d > p.build_distance then rcon.print("too far") return end '
        f'if not p.surface.can_place_entity{{name="{item}", position=pos, direction=dir, force=p.force}} '
        'then rcon.print("blocked") return end '
        f'p.remove_item{{name="{item}", count=1}} '
        f'local e = p.surface.create_entity{{name="{item}", position=pos, direction=dir, '
        "force=p.force, player=p, raise_built=true} "
        'rcon.print("ok " .. e.position.x .. " " .. e.position.y)'
    )


_ENTITY_AT = (
    "local e = p.surface.find_entities_filtered{{position={{{x}, {y}}}, force=p.force}}[1] "
    'if not e then rcon.print("no entity") return end '
    'if not p.can_reach_entity(e) then rcon.print("too far") return end '
)


def put(x, y, item, count):
    """Move up to `count` of `item` from the inventory into the entity at (x, y)."""
    return _lua(
        _ENTITY_AT.format(x=x, y=y)
        + f'local n = math.min({count}, p.get_item_count("{item}")) '
        'if n == 0 then rcon.print("no item") return end '
        f'local moved = e.insert{{name="{item}", count=n}} '
        f'if moved > 0 then p.remove_item{{name="{item}", count=moved}} end '
        'rcon.print("moved " .. moved)'
    )


def take(x, y):
    """Take everything out of the entity at (x, y) into the inventory."""
    return _lua(
        _ENTITY_AT.format(x=x, y=y)
        + "local got = {} "
        "for i = 1, e.get_max_inventory_index() do local inv = e.get_inventory(i) "
        "if inv and i ~= defines.inventory.fuel then for _, s in pairs(inv.get_contents()) do "
        "local n = p.insert{name=s.name, count=s.count} "
        "if n > 0 then inv.remove{name=s.name, count=n} got[s.name] = (got[s.name] or 0) + n end "
        "end end end rcon.print(serpent.line(got))"
    )


def inventory():
    return _lua(
        "local t = {} for _, s in pairs(p.get_main_inventory().get_contents()) do "
        "t[s.name] = s.count end rcon.print(serpent.line(t))"
    )


def main():
    args = sys.argv[1:]
    if not args:
        sys.exit(__doc__)
    cmd, rest = args[0], args[1:]
    if cmd == "pos":
        print(*pos())
    elif cmd == "walk":
        print("arrived" if walk(float(rest[0]), float(rest[1])) else "timed out", *pos())
    elif cmd == "mine":
        print("mined", mine(rest[0], int(rest[1])))
    elif cmd == "craft":
        print("queued", craft(rest[0], int(rest[1])))
    elif cmd == "place":
        print(place(rest[0], float(rest[1]), float(rest[2]), *rest[3:4]))
    elif cmd == "put":
        print(put(float(rest[0]), float(rest[1]), rest[2], int(rest[3])))
    elif cmd == "take":
        print(take(float(rest[0]), float(rest[1])))
    elif cmd == "inv":
        print(inventory())
    else:
        sys.exit(__doc__)
