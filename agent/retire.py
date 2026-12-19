"""Retire superseded plans: move plans/X.json to runtime/retired/, drop X from
config/plan-graph.json (entries, needs, covers, budget.builder_supply) and from
config/queue-pins.json (first, after, hold). A retired plan is no longer queued, so the
director stops rebuilding it; what it built then stands on no plan's spot and
`bin/build scrap` may take it down (docs/retire.md).

  python3 -m agent.retire [--dry] NAME...        retire those plans (reason: --why="...")
  python3 -m agent.retire [--dry] --stage=a|b    a named stage (STAGES below)
  python3 -m agent.retire list                   what runtime/retired/ holds, with the reasons
  python3 -m agent.retire check [--fix]          retired plans whose file is back in plans/ (a
                                                 generator wrote it again, e.g. `bin/blue all` in
                                                 an autopilot heal); --fix removes those files

Run from the project root. --dry prints what would change and writes nothing. Every retirement
is appended to runtime/retired/log.jsonl (name, time, reason, the needs it cut).
Plans in KEEP_PREFIXES are refused: power, defence and the east switch-over are never retired
by this script (pass --force only on the operator's word).
"""
import json
import pathlib
import shutil
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
GRAPH = ROOT / "config" / "plan-graph.json"
PINS = ROOT / "config" / "queue-pins.json"
PLANS = ROOT / "plans"
RETIRED = ROOT / "runtime" / "retired"
LOG = RETIRED / "log.jsonl"

# Never retired without --force: what the rebuild depends on (power, defence, the builders'
# chain) and plans another agent owns (the east switch-over).
KEEP_PREFIXES = ("power", "coal-nw-", "defense-", "radar-", "x-radar-", "ammo-depot", "v2-", "x-east-",
                 "east-iron-", "coal-2-east", "rocket-feed", "mall-", "builder-", "steel-tap", "robots-",
                 "military-", "returns-")

STAGES = {
    "a": {
        "plans": ["v2-green", "v2-red", "v2-labs", "v2-labs-2",   # superseded by v2-cell-1a/b/c (own labs)
                  "rail-east-iron",                                  # superseded by rail-iron-e
                  "gang-feed-home",                                  # settlers (agent/gang.py) are retired
                  "defense-2-factory"],                              # 8 turrets 94 tiles inside the ring, 0 built
        "families": {
            "returns-": {"class": "supply", "note": "return chests (agent/handin.py); the director asks for them through autopilot.force"},
            "defense-auto-": {"class": "defence", "note": "guard turrets the director orders where enemies reach our buildings (director.guard_spot)"},
        },
    },
    "b": {
        "plans": ["east-iron-1", "east-iron-2", "coal-2-east"],      # superseded by x-east-plant + x-east-trunk
        "add": {
            "x-east-trunk": {"class": "supply", "needs": ["coal-1"], "gives": {},
                             "note": "bin/expand east: east-iron-1's trunk taken over (coal belt, steel row, plate path to lane 59 and the science lane, belt B to mall-1 and the v2 gate)"},
            "x-east-plant": {"class": "supply", "needs": ["x-east-trunk", "east-iron-guard"], "gives": {"iron-plate": 2376},
                             "by": "electric-mining-drill",
                             "note": "bin/expand east: 66 drills, 136 stone furnaces on patch 35 (452,9); replaces east-iron-1/-2 and coal-2-east"},
        },
        "replace_needs": {"east-iron-1": "x-east-trunk", "east-iron-2": "x-east-plant", "coal-2-east": "x-east-plant"},
        "covers": {"east-iron-guard": ["x-east-plant"]},
        "builder_supply": {"east-iron-1": "x-east-plant"},
        "force": True,   # the east switch-over is the other agent's call; the stage is theirs
    },
}


def replacers(names, plans_dir=None):
    """{retired plan: the kept plan whose file says it `replaces` it} (e.g. oil-advanced for
    oil-refinery and oil-chemistry)."""
    out = {}
    for q in sorted((plans_dir or PLANS).glob("*.json")):
        if q.stem in names:
            continue
        for r in json.loads(q.read_text(encoding="utf-8")).get("replaces", []):
            if r in names:
                out.setdefault(r, q.stem)
    return out


def apply(graph, pins, names, stage=None, log=print, replaced=None):
    """Change graph and pins in place for retiring `names`. Returns {plan: [needs cut]}.
    A need on a retired plan becomes, in this order: the stage's replace_needs, the kept plan
    that `replaces` it (whose entry also takes over its needs, tech and missing gives), or the
    retired plan's own needs (so no dependency is lost: what oil-chemistry needed, oil-advanced
    now needs)."""
    stage = stage or {}
    names = list(names)
    plans = graph["plans"]
    replaced = dict(replaced or {})
    old = {n: plans.get(n) or {} for n in names}

    def resolve(x, me, seen=()):
        """What a need on x stands for, seen from plan `me`."""
        if x not in names:
            return [x]
        if x in stage.get("replace_needs", {}):
            return [stage["replace_needs"][x]]
        if replaced.get(x) and replaced[x] != me:
            return [replaced[x]]
        out = []
        for y in old[x].get("needs", []):
            if y not in seen:
                out += resolve(y, me, seen + (x,))
        return out

    for x, r in replaced.items():
        if r in plans and x in old:
            entry = plans[r]
            gives = entry.get("gives") if isinstance(entry.get("gives"), dict) else {}
            for k, v in (old[x].get("gives") or {}).items():
                if k != "covers" and k not in gives:
                    gives[k] = v
                    log(f"plan-graph: {r} gives {k}: {v} (from {x}, which it replaces)")
            entry["gives"] = gives
            tech = list(dict.fromkeys((entry.get("tech") or []) + (old[x].get("tech") or [])))
            if tech != (entry.get("tech") or []):
                log(f"plan-graph: {r} tech {entry.get('tech')} -> {tech} (from {x})")
                entry["tech"] = tech
            if not entry.get("needs"):
                entry["needs"] = []
            entry["needs"] = entry["needs"] + [x]   # resolved to x's own needs below
    cut = {}
    for n in names:
        if plans.pop(n, None) is not None:
            log(f"plan-graph: - {n}")
    for n, entry in stage.get("add", {}).items():
        if n not in plans:
            plans[n] = entry
            log(f"plan-graph: + {n} {json.dumps(entry, ensure_ascii=False)}")
    for prefix, entry in stage.get("families", {}).items():
        graph.setdefault("families", {})
        if prefix not in graph["families"]:
            graph["families"][prefix] = entry
            log(f"plan-graph families: + {prefix}")
    for n, entry in plans.items():
        needs = entry.get("needs")
        if needs and any(x in names for x in needs):
            new = list(dict.fromkeys(y for x in needs for y in resolve(x, n)))
            new = [x for x in new if x != n and x not in names]
            log(f"plan-graph: {n} needs {needs} -> {new}")
            cut[n] = [x for x in needs if x in names]
            entry["needs"] = new
            if not new:
                del entry["needs"]
        covers = (entry.get("gives") or {}).get("covers")
        if isinstance(covers, list) and any(x in names for x in covers):
            new = stage.get("covers", {}).get(n) or [x for x in covers if x not in names]
            log(f"plan-graph: {n} covers {covers} -> {new}")
            entry["gives"]["covers"] = new
    budget = graph.setdefault("budget", {})
    bs = budget.get("builder_supply") or []
    bmap = stage.get("builder_supply", {})
    new_bs = list(dict.fromkeys(bmap.get(x, x) for x in bs if x not in names or x in bmap))
    if new_bs != bs:
        log(f"plan-graph budget.builder_supply: {bs} -> {new_bs}")
        budget["builder_supply"] = new_bs
    for key in ("first", "hold"):
        gone = [x for x in pins.get(key) or [] if x in names]
        if gone:
            pins[key] = [x for x in pins[key] if x not in names]
            log(f"queue-pins {key}: dropped {gone}")
    after = pins.get("after") or {}
    for anchor in list(after):
        if anchor in names:
            log(f"queue-pins after: dropped anchor {anchor} (with {after[anchor]})")
            del after[anchor]
        else:
            gone = [x for x in after[anchor] if x in names]
            if gone:
                after[anchor] = [x for x in after[anchor] if x not in names]
                log(f"queue-pins after[{anchor}]: dropped {gone}")
    return cut


def refused(names, force=False):
    return [] if force else [n for n in names if n.startswith(KEEP_PREFIXES)]


def retire(names, dry=False, why="", stage=None, force=False, log=print):
    bad = refused(names, force or (stage or {}).get("force", False))
    if bad:
        raise SystemExit(f"retire: refusing {bad}: kept kinds (power, defence, builders' chain, east switch-over); --force on the operator's word")
    graph = json.loads(GRAPH.read_text(encoding="utf-8"))
    pins = json.loads(PINS.read_text(encoding="utf-8"))
    missing = [n for n in names if not (PLANS / f"{n}.json").exists() and n not in graph["plans"]]
    for n in missing:
        log(f"{n}: no plan file and no plan-graph entry (already retired?)")
    cut = apply(graph, pins, names, stage, log, replacers(set(names)))
    moved = []
    for n in names:
        src = PLANS / f"{n}.json"
        if src.exists():
            log(f"move plans/{n}.json -> runtime/retired/{n}.json")
            moved.append(n)
            if not dry:
                RETIRED.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(RETIRED / f"{n}.json"))
    if dry:
        log("dry run: nothing written")
        return cut
    GRAPH.write_text(json.dumps(graph, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    PINS.write_text(json.dumps(pins, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    RETIRED.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        for n in names:
            f.write(json.dumps({"plan": n, "time": int(time.time()), "why": why, "moved": n in moved,
                                "cut_from": sorted(p for p, c in cut.items() if n in c)}, ensure_ascii=False) + "\n")
    log("written")
    return cut


def listing():
    reasons = {}
    if LOG.exists():
        for line in LOG.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            reasons[r["plan"]] = r.get("why", "")
    for p in sorted(RETIRED.glob("*.json")) if RETIRED.exists() else []:
        print(f"{p.stem:28} {reasons.get(p.stem, '')}")


def resurrected():
    """Plans retired through this script (log.jsonl) whose file is in plans/ again."""
    if not LOG.exists():
        return []
    names = {json.loads(line)["plan"] for line in LOG.read_text(encoding="utf-8").splitlines() if line.strip()}
    return sorted(n for n in names if (PLANS / f"{n}.json").exists())


def check(fix=False):
    back = resurrected()
    for n in back:
        print(f"{n}: retired, but plans/{n}.json exists again" + (" - removed" if fix else ""))
        if fix:
            (PLANS / f"{n}.json").unlink()
    if not back:
        print("no retired plan is back in plans/")
    return 1 if back and not fix else 0


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    dry = "--dry" in args
    force = "--force" in args
    why = next((a.split("=", 1)[1] for a in args if a.startswith("--why=")), "")
    stage_name = next((a.split("=", 1)[1] for a in args if a.startswith("--stage=")), None)
    names = [a for a in args if not a.startswith("-")]
    if names[:1] == ["list"]:
        return listing()
    if names[:1] == ["check"]:
        sys.exit(check("--fix" in args))
    if stage_name:
        stage = STAGES.get(stage_name)
        if stage is None:
            raise SystemExit(f"retire: no stage {stage_name!r} ({', '.join(STAGES)})")
        return retire(stage["plans"], dry, why or f"stage {stage_name}", stage, force)
    if not names:
        raise SystemExit(__doc__)
    retire(names, dry, why, None, force)


if __name__ == "__main__":
    main()
