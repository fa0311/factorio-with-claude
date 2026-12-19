"""Offline tests for agent/guards.py: every lint rule and every run-time rule on a hand-made
case. Nothing here reads or writes runtime/, config/ or plans/ of the project, and nothing
talks to the game: the flow model gets a temporary plans folder, an in-memory map and a fixed
prototype table; attention.json lives in a temporary directory."""
import json
import shutil
import sqlite3
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

from agent import attention, guards as G, integrate, oil, rcon

PROTOS = {
    "transport-belt": {"type": "transport-belt", "w": 1, "h": 1, "electric": False},
    "splitter": {"type": "splitter", "w": 2, "h": 1, "electric": False},
    "inserter": {"type": "inserter", "w": 1, "h": 1, "electric": True},
    "long-handed-inserter": {"type": "inserter", "w": 1, "h": 1, "electric": True},
    "assembling-machine-1": {"type": "assembling-machine", "w": 3, "h": 3, "electric": True},
    "assembling-machine-2": {"type": "assembling-machine", "w": 3, "h": 3, "electric": True},
    "stone-furnace": {"type": "furnace", "w": 2, "h": 2, "electric": False},
    "small-electric-pole": {"type": "electric-pole", "w": 1, "h": 1, "electric": False, "supply": 2.5, "wire": 7.5},
    "iron-chest": {"type": "container", "w": 1, "h": 1, "electric": False},
    "gun-turret": {"type": "ammo-turret", "w": 2, "h": 2, "electric": False},
    "radar": {"type": "radar", "w": 3, "h": 3, "electric": True},
    "lab": {"type": "lab", "w": 3, "h": 3, "electric": True},
    "offshore-pump": {"type": "offshore-pump", "w": 1, "h": 2, "electric": False},
    "not-a-thing": None,
}
for _p in PROTOS.values():
    if _p:
        _p["fluidboxes"] = {}
RAW_RECIPES = {
    "iron-gear-wheel": {"energy": 1, "ingredients": [["item", "iron-plate", 2, 0]], "products": [["item", "iron-gear-wheel", 1, 0]]},
    "engine-unit": {"energy": 10, "ingredients": [["item", "iron-gear-wheel", 1, 0]], "products": [["item", "engine-unit", 1, 0]]},
}
RECIPES = {"iron-gear-wheel": {"seconds": 1, "in": {"iron-plate": 2}, "out": {"iron-gear-wheel": 1}},
           "engine-unit": {"seconds": 10, "in": {"iron-gear-wheel": 1}, "out": {"engine-unit": 1}},
           "stone-brick": {"seconds": 3.2, "in": {"stone": 2}, "out": {"stone-brick": 1}}}
SPEEDS = {"machines": {"assembling-machine-1": 0.5, "assembling-machine-2": 0.75, "stone-furnace": 1},
          "inserters": {"inserter": 0.84, "long-handed-inserter": 1.2},
          "belts": {"transport-belt": 7.5, "splitter": 7.5}, "drill": 0.5}


def ent(item, x, y, **kw):
    return dict(item=item, x=x, y=y, **kw)


def plan(name, *ents, **kw):
    return dict(name=name, entities=list(ents), **kw)


def row(name, kind, x, y, w=1, h=1, force="player"):
    """A standing entity the way world.db has it."""
    return (name, kind, x, y, x - w / 2 + 0.1, y - h / 2 + 0.1, x + w / 2 - 0.1, y + h / 2 - 0.1, force)


def design(plans, **kw):
    kw.setdefault("protos", PROTOS)
    kw.setdefault("recipes", RECIPES)
    kw.setdefault("speeds", SPEEDS)
    return G.Design({p["name"]: p for p in plans}, **kw)


def rules(found):
    return [f["rule"] for f in found]


class FakeMap:
    """What integrate.Model asks of world.World: the entity and machine tables and the ore."""

    def __init__(self, standing=()):
        self.ore = {}
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("create table entity(name text, type text, x real, y real, dir int, force text);"
                              "create table machine(x real, y real, recipe text);")
        for r in standing:
            self.db.execute("insert into entity values (?, ?, ?, ?, 0, ?)", (r[0], r[1], r[2], r[3], r[8]))


class WithModel(unittest.TestCase):
    """A Design whose flow model is agent/integrate.py's own, built on temporary files."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factorio-guards-"))
        (self.root / "plans").mkdir()
        self.map = FakeMap()
        self.patches = [
            mock.patch.object(oil, "PLANS", self.root / "plans"),
            mock.patch.object(integrate, "PLANS", self.root / "plans"),
            mock.patch.object(integrate, "LEDGER", self.root / "config" / "interfaces.json"),
            mock.patch.object(integrate, "GRAPH", self.root / "config" / "plan-graph.json"),
            mock.patch.object(G, "ACCEPT", self.root / "config" / "lint-accept.json"),
            mock.patch.object(G, "PINS", self.root / "config" / "queue-pins.json"),
            mock.patch.object(oil.PROTOS, "data", {"entities": dict(PROTOS), "recipes": dict(RAW_RECIPES)}),
            mock.patch.object(oil.PROTOS, "need", lambda *a, **k: None),
            mock.patch("agent.world.World", lambda: self.map),
            mock.patch.object(rcon, "lua", mock.Mock(side_effect=AssertionError("RCON in a test"))),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.root, ignore_errors=True)

    def design(self, *plans, **kw):
        for p in plans:
            (self.root / "plans" / f"{p['name']}.json").write_text(json.dumps(p))
        return design(plans, **kw)

    # A gear assembler at (1.5, 1.5): an input inserter north of it, an output inserter south.
    def gear_cell(self, machine="assembling-machine-1", fed=True, taken=True):
        ents = [ent(machine, 1.5, 1.5, recipe="iron-gear-wheel"), ent("inserter", 1.5, -0.5, drop="south")]
        if fed:
            ents.append(ent("iron-chest", 1.5, -1.5, put={"iron-plate": 100}))
        else:
            ents.append(ent("transport-belt", 1.5, -1.5, dir="east"))
        if taken:
            ents += [ent("inserter", 1.5, 3.5, drop="south"), ent("iron-chest", 1.5, 4.5)]
        return ents


# --- files and the queue ------------------------------------------------------------------------

class Files(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="factorio-guards-"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_empty_and_broken_files_are_named(self):
        (self.dir / "empty.json").write_text("")
        (self.dir / "half.json").write_text('{"name": "half", "entities": [')
        (self.dir / "list.json").write_text("[1, 2]")
        (self.dir / "nox.json").write_text('{"name": "nox", "entities": [{"item": "inserter", "x": 1}]}')
        (self.dir / "good.json").write_text(json.dumps(plan("good", ent("inserter", 0.5, 0.5))))
        plans, bad = G.read_plans(self.dir)
        self.assertEqual(list(plans), ["good"])
        self.assertEqual(sorted(bad), ["empty.json", "half.json", "list.json", "nox.json"])
        self.assertIn("empty", bad["empty.json"])
        self.assertIn("parse", bad["half.json"])

    def test_rule_reports_bad_files_and_queue_without_file(self):
        d = design([plan("good", ent("inserter", 0.5, 0.5)), plan("hollow")], queue=["good", "ghost", "half"],
                   bad={"half.json": "does not parse"})
        found = G.rule_plan_file(d)
        self.assertEqual(sorted(f["plan"] for f in found), ["ghost", "half", "hollow"])
        self.assertTrue(all(f["level"] == "E" for f in found))

    def test_wrong_name_inside(self):
        d = design([dict(plan("a", ent("inserter", 0.5, 0.5)), name="b")])
        d.plans = {"a": d.plans.pop("b")}
        self.assertIn("named 'b'", G.rule_plan_file(d)[0]["text"])

    def test_git_deleted_plan(self):
        text = " D plans/blue-labs.json\nD  plans/gone.json\n M plans/ok.json\n?? plans/new.json\n"
        found = G.rule_git_plans(None, porcelain=text, temps=[".x.json.123.tmp"])
        self.assertEqual([f["plan"] for f in found], ["blue-labs", "gone", "x"])
        self.assertEqual([f["level"] for f in found], ["E", "E", "W"])
        self.assertEqual(G.rule_git_plans(None, porcelain=" M plans/ok.json\n", temps=[]), [])


class Sanity(unittest.TestCase):
    def check(self, *ents):
        return G.rule_plan_sanity(design([plan("p", *ents)]))

    def test_clean_plan(self):
        self.assertEqual(self.check(ent("inserter", 0.5, 0.5, drop="south"), ent("assembling-machine-1", 2.5, 2.5, recipe="iron-gear-wheel"),
                                    ent("gun-turret", 6.0, 6.0), ent("splitter", 10.0, 0.5, dir="north"),
                                    ent("splitter", 12.5, 3.0, dir="east")), [])

    def test_off_grid(self):
        self.assertIn("half-tile", self.check(ent("inserter", 0.25, 0.5))[0]["text"])

    def test_parity(self):
        self.assertIn("parity", self.check(ent("inserter", 1.0, 0.5))[0]["text"])
        self.assertIn("parity", self.check(ent("gun-turret", 6.5, 6.0))[0]["text"])

    def test_unknown_item_and_recipe(self):
        found = self.check(ent("warp-drive", 0.5, 0.5), ent("not-a-thing", 2.5, 0.5),
                           ent("assembling-machine-1", 5.5, 5.5, recipe="unobtainium"))
        self.assertEqual(len(found), 3)
        self.assertIn("unknown item", found[0]["text"])
        self.assertIn("no entity", found[1]["text"])
        self.assertIn("unknown recipe", found[2]["text"])

    def test_duplicate_and_overlap(self):
        found = self.check(ent("inserter", 0.5, 0.5), ent("small-electric-pole", 0.5, 0.5),
                           ent("assembling-machine-1", 5.5, 5.5), ent("inserter", 6.5, 6.5))
        self.assertIn("duplicate position", found[0]["text"])
        self.assertIn("overlaps", found[1]["text"])

    def test_bad_direction(self):
        self.assertIn("bad direction", self.check(ent("inserter", 0.5, 0.5, drop="up"))[0]["text"])

    def test_many_of_a_kind_are_counted(self):
        found = self.check(*[ent("inserter", 0.25 + k, 0.5) for k in range(10)])
        self.assertEqual(len(found), 4)
        self.assertIn("7 more", found[-1]["text"])


class Queue(unittest.TestCase):
    def world(self, done=()):
        w = mock.Mock()
        w.tech = {"oil": {"done": "oil" in done}}
        return w

    def test_queue_and_graph_must_match(self):
        d = design([plan("a", ent("inserter", 0.5, 0.5)), plan("defense-ring-n", ent("gun-turret", 4.0, 4.0))],
                   queue=["a", "defense-ring-n"],
                   graph={"plans": {"b": {}}, "families": {"defense-ring-": {}}})
        with mock.patch.object(G, "PINS", Path("/nonexistent/pins.json")):
            found = G.rule_queue_graph(d)
        self.assertEqual([(f["plan"], f["level"]) for f in found], [("a", "W"), ("b", "W")])

    def test_entry_nobody_queues_is_worth_knowing(self):
        d = design([plan("a", ent("inserter", 0.5, 0.5)), plan("b", ent("inserter", 2.5, 0.5)), plan("c", ent("inserter", 4.5, 0.5))],
                   queue=["a"], graph={"plans": {"a": {}, "b": {}, "c": {"tech": ["oil"]}}}, world=self.world())
        with mock.patch.object(G, "PINS", Path("/nonexistent/pins.json")):
            found = G.rule_queue_graph(d)
        self.assertEqual([(f["plan"], f["level"]) for f in found], [("b", "I")])

    def test_need_queued_later_deadlocks(self):
        a, b, c = (plan(n, ent("inserter", 0.5 + 2 * k, 0.5)) for k, n in enumerate("abc"))
        graph = {"plans": {"a": {"needs": ["b"]}, "b": {}, "c": {"needs": ["a", "zzz"]}}}
        found = G.rule_needs_order(design([a, b, c], queue=["a", "b", "c"], graph=graph))
        self.assertEqual([(f["plan"], "queued after" in f["text"]) for f in found], [("a", True), ("c", False)])
        self.assertEqual(G.rule_needs_order(design([a, b], queue=["b", "a"], graph=graph)), [])

    def test_need_that_stands_is_fine(self):
        a, b = plan("a", ent("inserter", 0.5, 0.5)), plan("b", ent("inserter", 2.5, 0.5))
        d = design([a, b], queue=["a"], graph={"plans": {"a": {"needs": ["b"]}, "b": {}}},
                   standing=[row("inserter", "inserter", 2.5, 0.5)])
        self.assertEqual(G.rule_needs_order(d), [])

    def test_missing_research_warns(self):
        d = design([plan("a", ent("inserter", 0.5, 0.5))], graph={"plans": {"a": {"tech": ["oil"]}}}, world=self.world())
        self.assertEqual([(f["rule"], f["level"]) for f in G.rule_needs_order(d)], [("needs-order", "W")])


# --- ground -------------------------------------------------------------------------------------

class Ground(unittest.TestCase):
    def test_two_plans_on_one_tile(self):
        a = plan("a", ent("assembling-machine-1", 1.5, 1.5))
        b = plan("b", ent("inserter", 2.5, 2.5), ent("inserter", 10.5, 2.5))
        found = G.rule_overlap(design([a, b]))
        self.assertEqual([(f["rule"], f["plan"]) for f in found], [("overlap", "b")])
        self.assertIn("a", found[0]["text"])

    def test_shared_belt_is_one_entity_unless_turned(self):
        a = plan("a", ent("transport-belt", 0.5, 0.5, dir="east"))
        self.assertEqual(G.rule_overlap(design([a, plan("b", ent("transport-belt", 0.5, 0.5, dir="east"))])), [])
        found = G.rule_overlap(design([a, plan("b", ent("transport-belt", 0.5, 0.5, dir="north"))]))
        self.assertIn("faces east in a and north in b", found[0]["text"])

    def test_replace_and_replaces_are_meant(self):
        a = plan("a", ent("inserter", 0.5, 0.5))
        self.assertEqual(G.rule_overlap(design([a, plan("b", ent("small-electric-pole", 0.5, 0.5, replace=True))])), [])
        d = design([a, plan("b", ent("small-electric-pole", 0.5, 0.5), replaces=["a"])], scope=["a", "b"])
        self.assertEqual(G.rule_overlap(d), [])

    def test_only_the_scope_counts(self):
        a, b = plan("a", ent("inserter", 0.5, 0.5)), plan("b", ent("small-electric-pole", 0.5, 0.5))
        self.assertEqual(G.rule_overlap(design([a, b], queue=["a"])), [])

    def test_hand_placed_pole_blocks_a_plan(self):
        p = plan("p", ent("transport-belt", 0.5, 0.5, dir="east"), ent("transport-belt", 1.5, 0.5, dir="east"))
        d = design([p], standing=[row("small-electric-pole", "electric-pole", 1.5, 0.5)])
        found = G.rule_occupied(d)
        self.assertEqual(len(found), 1)
        self.assertIn("no plan owns", found[0]["text"])
        self.assertIn("bin/build scrap 1 0 2 1", found[0]["fix"])
        self.assertEqual((found[0]["x"], found[0]["y"]), (1.5, 0.5))

    def test_what_stands_as_planned_or_gets_cleared_is_fine(self):
        p = plan("p", ent("transport-belt", 0.5, 0.5, dir="east"), ent("inserter", 2.5, 0.5), ent("inserter", 4.5, 0.5),
                 ent("assembling-machine-2", 8.5, 8.5), ent("inserter", 12.5, 0.5, replace=True))
        d = design([p], standing=[row("transport-belt", "transport-belt", 0.5, 0.5), row("tree-01", "tree", 2.5, 0.5, force="neutral"),
                                  row("big-rock", "simple-entity", 4.5, 0.5, force="neutral"),
                                  row("assembling-machine-1", "assembling-machine", 8.5, 8.5, 3, 3),
                                  row("iron-chest", "container", 12.5, 0.5)])
        self.assertEqual(G.rule_occupied(d), [])

    def test_wreck_other_plan_and_water(self):
        p = plan("p", ent("inserter", 0.5, 0.5), ent("inserter", 4.5, 0.5), ent("inserter", 8.5, 0.5), ent("offshore-pump", 20.5, 1.0))
        other = plan("old", ent("iron-chest", 4.5, 0.5))
        d = design([p, other], queue=["p"], water={(8, 0), (20, 0), (20, 1)},
                   standing=[row("crash-site-spaceship-wreck-big-2", "simple-entity-with-owner", 0.5, 0.5, force="neutral"),
                             row("iron-chest", "container", 4.5, 0.5)])
        found = G.rule_occupied(d)
        self.assertEqual(len(found), 3)
        self.assertIn("--wrecks", found[0]["fix"])
        self.assertIn("of old (not queued)", found[1]["text"])
        self.assertIn("on water", found[2]["text"])

    def test_a_ghost_is_no_obstacle(self):
        p = plan("p", ent("gun-turret", 1.0, 1.0), ent("inserter", 4.5, 0.5))
        d = design([p], standing=[row("entity-ghost", "entity-ghost", 1.0, 1.0, 2, 2),
                                  row("entity-ghost", "entity-ghost", 4.5, 0.5)])
        self.assertEqual(G.rule_occupied(d), [])

    def test_unbuilt_entity_by_a_nest(self):
        p = plan("p", ent("inserter", 0.5, 0.5), ent("inserter", 100.5, 0.5))
        far = plan("far", ent("inserter", 200.5, 0.5))
        d = design([p, far], nests=[(110, 0, 40)], standing=[row("inserter", "inserter", 0.5, 0.5)])
        found = G.rule_nest(d)
        self.assertEqual([(f["rule"], f["plan"]) for f in found], [("nest", "p")])
        self.assertIn("(110,0)", found[0]["text"])
        built = design([p], nests=[(110, 0, 40)], standing=[row("inserter", "inserter", 100.5, 0.5)])
        self.assertEqual(G.rule_nest(built), [])

    def test_many_hits_are_counted(self):
        p = plan("p", *[ent("inserter", 0.5 + k, 0.5) for k in range(7)])
        d = design([p], standing=[row("iron-chest", "container", 0.5 + k, 0.5) for k in range(7)])
        found = G.rule_occupied(d)
        self.assertEqual(len(found), 5)
        self.assertIn("3 more", found[-1]["text"])


class Power(unittest.TestCase):
    ENGINE = ("steam-engine", "generator", 0.5, 3.5, -1.0, 1.0, 2.0, 6.0, "player")

    def poles(self, name, xs, y=0.5):
        return plan(name, *[ent("small-electric-pole", x, y) for x in xs])

    def test_island(self):
        d = design([self.poles("near", [7.5, 14.5]), self.poles("far", [60.5, 66.5])],
                   standing=[row("small-electric-pole", "electric-pole", 0.5, 0.5), self.ENGINE])
        found = G.rule_poles(d)
        self.assertEqual([(f["rule"], f["plan"]) for f in found], [("pole-island", "far")])
        self.assertIn("2 poles", found[0]["text"])

    def test_power_through_a_plan_queued_later(self):
        late, early = self.poles("bridge", [7.5, 14.5]), self.poles("end", [21.5])
        standing = [row("small-electric-pole", "electric-pole", 0.5, 0.5), self.ENGINE]
        found = G.rule_poles(design([early, late], queue=["end", "bridge"], standing=standing))
        self.assertEqual([(f["rule"], f["plan"]) for f in found], [("power-order", "end")])
        self.assertIn("bridge", found[0]["text"])
        self.assertEqual(G.rule_poles(design([early, late], queue=["bridge", "end"], standing=standing)), [])

    def test_standing_island(self):
        d = design([], standing=[row("small-electric-pole", "electric-pole", 0.5, 0.5), self.ENGINE,
                                 row("small-electric-pole", "electric-pole", 5.5, 0.5),
                                 row("small-electric-pole", "electric-pole", 40.5, 0.5)])
        found = G.rule_poles(d)
        self.assertEqual(rules(found), ["standing-island"])
        self.assertEqual(found[0]["x"], 40.5)

    def test_a_plan_pole_reaching_only_a_dark_standing_pole_is_an_island(self):
        d = design([self.poles("p", [45.5])], standing=[row("small-electric-pole", "electric-pole", 0.5, 0.5), self.ENGINE,
                                                         row("small-electric-pole", "electric-pole", 40.5, 0.5)])
        self.assertEqual(sorted(rules(G.rule_poles(d))), ["pole-island", "standing-island"])

    def test_unpowered(self):
        p = plan("p", ent("small-electric-pole", 0.5, 0.5), ent("inserter", 2.5, 0.5), ent("inserter", 9.5, 0.5),
                 ent("assembling-machine-1", 3.5, 3.5), ent("transport-belt", 30.5, 0.5))
        found = G.rule_unpowered(design([p]))
        self.assertEqual(len(found), 1)
        self.assertIn("1 electric entities", found[0]["text"])
        self.assertEqual(found[0]["x"], 9.5)


# --- the flow model -----------------------------------------------------------------------------

class Flow(WithModel):
    def test_consumer_without_supply(self):
        d = self.design(plan("p", *self.gear_cell(fed=False)))
        found = G.rule_consumer(d)
        self.assertEqual([(f["rule"], f["level"], f["plan"]) for f in found], [("consumer", "E", "p")])
        self.assertIn("get no iron-plate", found[0]["text"])
        self.assertEqual((found[0]["x"], found[0]["y"]), (1.5, 1.5))

    def test_consumer_with_supply(self):
        self.assertEqual(G.rule_consumer(self.design(plan("p", *self.gear_cell()))), [])

    def test_supply_from_another_queued_plan_counts(self):
        cell = self.gear_cell()
        d = self.design(plan("machines", *[e for e in cell if e["item"] != "iron-chest" or "put" not in e]),
                        plan("chests", *[e for e in cell if e.get("put")]))
        self.assertEqual(G.rule_consumer(d), [])

    def test_furnace_without_stone_belt(self):
        # The brick furnaces of today: fuel arrives, nothing to smelt does.
        d = self.design(plan("brick", ent("stone-furnace", 1.0, 1.0), ent("inserter", 0.5, -0.5, drop="south"),
                             ent("iron-chest", 0.5, -1.5, put={"coal": 50})))
        found = G.rule_consumer(d)
        self.assertEqual(len(found), 1)
        self.assertIn("nothing to smelt", found[0]["text"])

    def test_producer_nobody_takes_from(self):
        d = self.design(plan("p", *self.gear_cell(taken=False)))
        found = G.rule_producer(d)
        self.assertEqual([(f["rule"], f["level"]) for f in found], [("producer", "W")])
        self.assertEqual(G.rule_producer(self.design(plan("p", *self.gear_cell()))), [])

    def test_integrate_rows_become_findings(self):
        d = self.design(plan("p", ent("inserter", 0.5, 0.5, drop="south"), ent("transport-belt", 5.5, 5.5, dir="east"),
                             ent("transport-belt", 6.5, 5.5, dir="east")), graph={"plans": {"p": {}}})
        found = G.rule_integrate(d)
        self.assertEqual(sorted(set(rules(found))), ["empty-belt", "loose-end"])
        loose = [f for f in found if f["rule"] == "loose-end"]
        self.assertEqual((loose[0]["x"], loose[0]["y"]), (0.5, 0.5))

    def test_gate_item_nobody_makes(self):
        world = mock.Mock()
        world.handmade = lambda item: None if item in ("engine-unit", "iron-plate") else {
            "enabled": True, "makes": {item: 1}, "ing": [("iron-plate", 1)]}
        world.recipes = {"engine-unit": {"enabled": True}}
        plates = {"iron-plate": 1000}
        ents = [ent("assembling-machine-1", 1.5, 1.5, recipe="engine-unit"), ent("inserter", 1.5, 3.5, drop="south"),
                ent("iron-chest", 1.5, 4.5)]
        user = plan("pumps", ent("engine-unit", 20.5, 20.5))
        protos = dict(PROTOS, **{"engine-unit": PROTOS["iron-chest"]})
        with mock.patch.object(oil.PROTOS, "data", {"entities": protos, "recipes": dict(RAW_RECIPES)}):
            d = self.design(plan("engines", *ents), user, world=world, protos=protos, depot=plates)
            found = G.rule_gate(d)
            self.assertEqual([(f["rule"], f["plan"]) for f in found], [("gate", "pumps")])
            self.assertIn("no depot chest", found[0]["text"])
            # A depot chest that the engine assembler fills opens the gate; so does stock.
            d = self.design(plan("engines", *ents), user, world=world, protos=protos, depot=plates,
                            depots=[{"item": "engine-unit", "chest": [1.5, 4.5], "stand": [1.5, 6.5]}])
            self.assertEqual(G.rule_gate(d), [])
            d = self.design(plan("engines", *ents), user, world=world, protos=protos, depot=plates,
                            depots=[{"item": "engine-unit", "chest": [30.5, 4.5], "stand": [1.5, 6.5]}])
            self.assertIn("no inserter", G.rule_gate(d)[0]["text"])
            d = self.design(plan("engines", *ents), user, world=world, protos=protos, depot=dict(plates, **{"engine-unit": 5}))
            self.assertEqual(G.rule_gate(d), [])

    def test_gate_hand_crafting_goes_down_to_plates(self):
        world = mock.Mock()
        world.handmade = lambda item: {"enabled": True, "makes": {"inserter": 1}, "ing": [("iron-plate", 3)]} if item == "inserter" else None
        world.recipes = {}
        d = design([plan("p", ent("inserter", 0.5, 0.5), ent("inserter", 1.5, 0.5))], world=world, depot={"iron-plate": 4})
        self.assertEqual(G.builder_leaves(d, Counter({"inserter": 2})), Counter({"iron-plate": 2}))


class Throughput(WithModel):
    def test_one_inserter_caps_a_fast_assembler(self):
        # assembling-machine-2: 0.75 crafts/s x 2 plates = 90/min; one inserter brings 50/min.
        d = self.design(plan("p", *self.gear_cell("assembling-machine-2")))
        found = G.rule_inserter_throughput(d)
        self.assertEqual(len(found), 1)
        self.assertIn("56%", found[0]["text"])
        self.assertIn("bring 50/min of iron-plate", found[0]["text"])

    def test_two_inserters_are_enough(self):
        cell = self.gear_cell("assembling-machine-2") + [ent("inserter", 0.5, -0.5, drop="south"),
                                                           ent("iron-chest", 0.5, -1.5, put={"iron-plate": 100})]
        self.assertEqual(G.rule_inserter_throughput(self.design(plan("p", *cell))), [])

    def test_slow_assembler_is_fine(self):
        # assembling-machine-1: 0.5 x 2 = 60/min in, 30/min out against 50/min inserters -> 84 % in.
        found = G.rule_inserter_throughput(self.design(plan("p", *self.gear_cell())))
        self.assertEqual(len(found), 1)
        self.assertIn("84%", found[0]["text"])

    def test_speeds_come_from_the_cache_not_the_code(self):
        d = self.design(plan("p", *self.gear_cell("assembling-machine-2")),
                        speeds=dict(SPEEDS, inserters={"inserter": 2.31}))
        self.assertEqual(G.rule_inserter_throughput(d), [])
        d = self.design(plan("p", *self.gear_cell("assembling-machine-2")), speeds=dict(SPEEDS, inserters={}))
        self.assertEqual(G.rule_inserter_throughput(d), [])       # unknown speed: no guess

    def row(self, machines):
        """A chest feeds a belt through one inserter; `machines` gear assemblers take from it."""
        ents = [ent("iron-chest", -0.5, -2.5, put={"iron-plate": 100}), ent("inserter", -0.5, -1.5, drop="south")]
        ents += [ent("transport-belt", x + 0.5, -0.5, dir="east") for x in range(-1, 4 * machines)]
        for k in range(machines):
            ents += [ent("inserter", 4 * k + 1.5, 0.5, drop="south"), ent("assembling-machine-1", 4 * k + 1.5, 2.5, recipe="iron-gear-wheel"),
                     ent("inserter", 4 * k + 1.5, 4.5, drop="south"), ent("iron-chest", 4 * k + 1.5, 5.5)]
        return plan("row", *ents)

    def test_row_fed_by_one_inserter_starves_its_end(self):
        # 3 machines x 50/min (their own inserters) against one feeding inserter of 50/min.
        found = G.rule_belt_runs(self.design(self.row(3)))
        self.assertEqual(rules(found), ["row-feed"])
        self.assertIn("3 machines take up to 151/min of iron-plate", found[0]["text"])
        self.assertIn("about 2 of 3 starve", found[0]["text"])

    def test_row_with_one_machine_is_fed(self):
        self.assertEqual(G.rule_belt_runs(self.design(self.row(1))), [])

    def test_belt_lane_limit(self):
        speeds = dict(SPEEDS, belts={"transport-belt": 0.5}, inserters={"inserter": 0.84})
        found = G.rule_belt_runs(self.design(self.row(2), speeds=speeds))
        self.assertIn("belt-throughput", rules(found))
        text = next(f["text"] for f in found if f["rule"] == "belt-throughput")
        self.assertIn("both lanes of the belt carry 60/min", text)


class Defence(unittest.TestCase):
    def rings(self):
        cells = {(x, y) for x in range(-10, 11) for y in range(-10, 11)}
        edge = [c for c in cells if max(abs(c[0]), abs(c[1])) == 10]
        return [{"cells": cells, "edge": edge}]

    def test_depth(self):
        self.assertEqual(G.inside(self.rings(), 200, 0), 0.0)
        self.assertAlmostEqual(G.inside(self.rings(), 2, 2), 40, delta=4)

    def test_turrets_and_radars_inside(self):
        p = plan("defense-1", ent("gun-turret", 2.0, 2.0), ent("gun-turret", 34.0, 2.0), ent("radar", 1.5, 9.5),
                 ent("radar", 37.5, 9.5), ent("radar", 201.5, 1.5))
        d = design([p], standing=[row("gun-turret", "ammo-turret", 2.0, 2.0, 2, 2), row("radar", "radar", -19.5, -19.5, 3, 3)])
        found = G.rule_defence_inside(d, self.rings(), 22)
        self.assertEqual([(f["plan"], f["text"].split(" inside")[0]) for f in found],
                         [("(standing)", "1 x radar"), ("defense-1", "1 x gun-turret"), ("defense-1", "1 x radar")])
        self.assertIn("pickup", found[1]["fix"])
        self.assertNotIn("unbuilt", found[1]["text"])
        self.assertIn("unbuilt", found[2]["text"])


# --- the lint as a whole ------------------------------------------------------------------------

class Lint(WithModel):
    def test_run_sorts_folds_and_filters(self):
        ents = [ent("inserter", 0.25 + k, 20.5) for k in range(2)] + self.gear_cell(fed=False)
        d = self.design(plan("p", *ents), plan("q", ent("inserter", 30.5, 30.5)), graph={"plans": {"p": {}, "q": {}}})
        with mock.patch.object(G, "rule_git_plans", lambda d: []), mock.patch.object(G, "rule_tidy", lambda d: []), \
                mock.patch.object(G, "rule_defence_inside", lambda d: []):
            checks = [(getattr(G, fn.__name__), r, m) for fn, r, m in G.CHECKS]
            with mock.patch.object(G, "CHECKS", checks):
                found = G.run(d)
                self.assertEqual(found, sorted(found, key=lambda f: G.ORDER[f["level"]]))
                self.assertIn("plan-sanity", rules(found))
                self.assertIn("consumer", rules(found))
                self.assertTrue(all(f["rule"] in G.RULES for f in found))
                only = G.run(d, only={"consumer"})
                self.assertEqual(rules(only), ["consumer"])
                self.assertEqual({f["plan"] for f in G.run(d, names=["q"], only={"unpowered"})}, {"q"})

    def test_a_broken_checker_does_not_hide_the_others(self):
        d = self.design(plan("p", ent("inserter", 0.25, 0.5)))
        boom = mock.Mock(side_effect=RuntimeError("boom"), __name__="rule_boom")
        with mock.patch.object(G, "CHECKS", [(boom, ("consumer",), True), (G.rule_plan_sanity, ("plan-sanity",), False)]):
            found = G.run(d)
        self.assertEqual(sorted(rules(found)), ["lint", "plan-sanity"])

    def test_fold_counts(self):
        many = [G.finding("overlap", "p", f"n{k}") for k in range(5)] + [G.finding("overlap", "q", "one")]
        out = G.folded(many, 2)
        self.assertEqual([f["n"] for f in out], [1, 4, 1])
        self.assertIn("+3 more", out[1]["text"])

    def test_accept_list(self):
        fs = [G.finding("producer", "p", "belt ends at (1, 2)"), G.finding("producer", "q", "belt ends at (3, 4)")]
        self.assertEqual([f["plan"] for f in G.accepted(fs, [{"rule": "producer", "match": "p belt ends", "why": "meant"}])], ["q"])

    def test_line_has_rule_plan_position_and_command(self):
        text = G.line(G.finding("overlap", "p", "two things", 1.5, -2.5, fix="bin/oil check p"))
        self.assertTrue(text.startswith("E overlap"))
        self.assertIn("(1.5,-2.5)", text)
        self.assertTrue(text.endswith("=> bin/oil check p"))

    def test_gate_for_the_scheduler(self):
        d = self.design(plan("good", ent("small-electric-pole", 0.5, 0.5)), plan("bad", ent("inserter", 0.25, 9.5)),
                        standing=[row("small-electric-pole", "electric-pole", 3.5, 0.5)])
        self.assertEqual(list(G.gate(["good", "bad"], d)), ["bad"])

    def test_exit_status(self):
        for found, code in (([G.finding("overlap", "p", "x")], 1), ([G.finding("producer", "p", "x")], 0), ([], 0)):
            with mock.patch.object(G, "lint", lambda *a, **k: found), mock.patch("sys.argv", ["lint"]), \
                    mock.patch("builtins.print"), self.assertRaises(SystemExit) as stop:
                G.main()
            self.assertEqual(stop.exception.code, code)

    def test_every_rule_is_documented(self):
        for fn, ids, _ in G.CHECKS:
            for rule in ids:
                self.assertIn(rule, G.RULES)
        for rule in G.GATE_RULES:
            self.assertIn(rule, G.RULES)


class Offline(unittest.TestCase):
    def test_no_rcon_inside_and_everything_restored(self):
        data = {"entities": {"inserter": PROTOS["inserter"]}, "recipes": {}}
        sent = mock.Mock(return_value="{}")
        with mock.patch.object(oil.PROTOS, "data", data), mock.patch.object(rcon, "lua", sent):
            with G.offline():
                self.assertIsNone(oil.PROTOS.entity("never-heard-of"))
                self.assertIsNone(oil.PROTOS.recipe("nor-this"))
                with self.assertRaises(ConnectionError):
                    rcon.lua("rcon.print(1)")
            self.assertIs(rcon.lua, sent)
            self.assertNotIn("never-heard-of", data["entities"])
            self.assertNotIn("need", vars(oil.PROTOS))
        sent.assert_not_called()


# --- run time -----------------------------------------------------------------------------------

def snap(**kw):
    base = {"now": 10000.0, "status": None, "log": [], "db_age": 5, "todo": [], "need": Counter(), "depot": Counter(),
            "depot_items": set(), "dry": [], "power": None, "research": "plastics", "queue": ["plastics", "next"],
            "eta": 600, "workers": 2, "techs_left": 5}
    base.update(kw)
    return base


class Runtime(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="factorio-guards-"))
        self.patches = [mock.patch.object(attention, "FILE", self.root / "attention.json"),
                        mock.patch.object(attention, "LOCK", self.root / "attention.lock"),
                        mock.patch.object(G, "LOG", self.root / "director.log"),
                        mock.patch.object(G, "LINT_OUT", self.root / "lint.json"),
                        mock.patch.object(G, "AUTO", self.root / "autopilot.json"),
                        mock.patch.object(G.subprocess, "Popen", mock.Mock(side_effect=AssertionError("no child in tests"))),
                        mock.patch.object(rcon, "lua", mock.Mock(side_effect=AssertionError("RCON in a test")))]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_same_worker_error_escalates_with_position(self):
        log = [(k * 30, "あやめ stopped (walk: blocked); restarting the job") for k in range(6)]
        s = snap(log=log, status={"あやめ": {"x": -24.2, "y": 0.4, "error": "walk: blocked"}})
        found = G.rt_repeat(s, {})
        self.assertEqual([f["id"] for f in found], ["repeat:あやめ"])
        self.assertIn("at (-24,0)", found[0]["text"])
        self.assertIn("6 times", found[0]["text"])
        self.assertIn("bin/look -24 0", found[0]["command"])
        self.assertIn("bin/tidy stuck", found[0]["command"])

    def test_a_few_errors_or_old_ones_do_not(self):
        self.assertEqual(G.rt_repeat(snap(log=[(k * 30, "あやめ stopped (walk: blocked); restarting the job") for k in range(4)]), {}), [])
        old = [(700 + k, "あやめ stopped (walk: blocked); restarting the job") for k in range(9)]
        self.assertEqual(G.rt_repeat(snap(log=old), {}), [])
        mixed = [(k, f"w{k} stopped (walk: blocked); restarting the job") for k in range(9)]
        self.assertEqual(G.rt_repeat(snap(log=mixed), {}), [])

    def test_failing_part_and_blocked_spot(self):
        log = [(k * 10, "error in foreman: KeyError('x')") for k in range(5)]
        log += [(k * 10, "build blue-labs: cannot build: cannot place transport-belt at -20.5,-131.5 (lab)") for k in range(3)]
        found = G.rt_repeat(snap(log=log), {})
        self.assertEqual(sorted(f["id"] for f in found), ["repeat:part:foreman", "repeat:place:-20.5,-131.5"])
        place = next(f for f in found if "place" in f["id"])
        self.assertEqual((place["x"], place["y"]), (-20.5, -131.5))
        self.assertIn("bin/integrate at -21 -132", place["command"])

    def test_nobody_building(self):
        todo = [{"plan": "a", "left": 12, "buildable": True, "gate": ("coal", 24, 168)},
                {"plan": "b", "left": 3, "buildable": True, "gate": None}]
        quiet = [(400, "build a: 2 builders placing 10, 2 left for later"), (20, "ammo: hauler loops updated")]
        found = G.rt_idle(snap(todo=todo, log=quiet), {})
        self.assertEqual([f["id"] for f in found], ["idle"])
        self.assertIn("2 buildable plans", found[0]["text"])
        self.assertIn("coal 24/168", found[0]["text"])
        busy = [(100, "build a: 2 builders placing 10, 2 left for later")]
        self.assertEqual(G.rt_idle(snap(todo=todo, log=busy), {}), [])
        self.assertEqual(G.rt_idle(snap(todo=[], log=quiet), {}), [])
        locked = [dict(todo[0], buildable=False)]
        self.assertEqual(G.rt_idle(snap(todo=locked, log=quiet), {}), [])

    def test_nobody_building_with_a_log_that_never_built(self):
        todo = [{"plan": "a", "left": 12, "buildable": True, "gate": None}]
        mem, log = {}, [(5, "roster loaded: 2 workers")]
        self.assertEqual(G.rt_idle(snap(todo=todo, log=log), mem), [])
        self.assertEqual(len(G.rt_idle(snap(todo=todo, log=log, now=10000.0 + 301), mem)), 1)

    def test_research(self):
        mem = {}
        self.assertEqual(G.rt_research(snap(research=None, queue=[]), mem), [])
        found = G.rt_research(snap(research=None, queue=[], now=10000.0 + 120), mem)
        self.assertEqual([f["id"] for f in found], ["research"])
        self.assertIn("bin/techplan queue", found[0]["command"])
        self.assertEqual(G.rt_research(snap(), mem), [])
        dry = G.rt_research(snap(queue=["plastics"], eta=120), mem)
        self.assertEqual([f["id"] for f in dry], ["research-dry"])
        self.assertEqual(G.rt_research(snap(queue=["plastics"], eta=3000), mem), [])
        self.assertEqual(G.rt_research(snap(research=None, queue=[], techs_left=0), {}), [])

    def test_gate_that_does_not_move(self):
        mem = {}
        todo = [{"plan": "oil-west", "left": 5, "buildable": True, "gate": ("engine-unit", 0, 20)}]
        self.assertEqual(G.rt_gate(snap(todo=todo), mem), [])
        self.assertEqual(G.rt_gate(snap(todo=todo, now=10000.0 + 600), mem), [])
        found = G.rt_gate(snap(todo=todo, now=10000.0 + 901), mem)
        self.assertEqual([f["id"] for f in found], ["gate:oil-west:engine-unit"])
        self.assertIn("engine-unit 0/20", found[0]["text"])
        moved = [dict(todo[0], gate=("engine-unit", 3, 20))]
        self.assertEqual(G.rt_gate(snap(todo=moved, now=10000.0 + 1000), mem), [])
        self.assertEqual(G.rt_gate(snap(todo=[], now=10000.0 + 1100), mem), [])
        self.assertEqual(mem["gates"], {})

    def test_depot_at_zero(self):
        mem = {}
        s = dict(depot_items={"iron-gear-wheel", "stone"}, depot=Counter({"stone": 50}), need=Counter({"iron-gear-wheel": 40, "stone": 10}))
        self.assertEqual(G.rt_depot(snap(**s), mem), [])
        found = G.rt_depot(snap(now=10000.0 + 200, **s), mem)
        self.assertEqual([f["id"] for f in found], ["depot:iron-gear-wheel"])
        s["need"] = Counter()
        self.assertEqual(G.rt_depot(snap(now=10000.0 + 400, **s), mem), [])

    def test_turret_without_ammunition(self):
        mem = {}
        self.assertEqual(G.rt_turrets(snap(dry=[(16.0, -183.0)]), mem), [])
        found = G.rt_turrets(snap(dry=[(16.0, -183.0), (2.0, 2.0)], now=10000.0 + 301), mem)
        self.assertEqual(len(found), 1)
        self.assertIn("1 turrets", found[0]["text"])
        self.assertEqual((found[0]["x"], found[0]["y"]), (16.0, -183.0))
        self.assertIn("bin/quartermaster status", found[0]["command"])
        self.assertEqual(G.rt_turrets(snap(dry=[], now=10000.0 + 400), mem), [])
        self.assertEqual(mem["dry"], {})

    def test_power(self):
        self.assertEqual(G.rt_power(snap(power=(10000, 18000)), {}), [])
        found = G.rt_power(snap(power=(17000, 18000)), {})
        self.assertIn("94%", found[0]["text"])
        self.assertEqual(G.rt_power(snap(power=None), {}), [])

    def test_stale_database(self):
        self.assertEqual(G.rt_stale(snap(), {}), [])
        self.assertEqual([f["id"] for f in G.rt_stale(snap(db_age=600), {})], ["world-db"])
        broken = G.rt_stale(snap(db_age=None, db_error="OperationalError"), {})
        self.assertEqual(broken[0]["level"], "error")

    def test_read_log_takes_the_window_and_wraps_midnight(self):
        import time
        now = time.mktime((2026, 12, 19, 0, 1, 0, 0, 0, -1))
        (self.root / "director.log").write_text("23:59:30 before midnight\n00:00:50 just now\n12:00:00 long ago\nno clock\n", encoding="utf-8")
        self.assertEqual(G.read_log(now=now, window=600), [(90, "before midnight"), (10, "just now")])
        self.assertEqual(G.read_log(self.root / "missing.log", now=now), [])

    def test_runtime_writes_attention_and_clears_it(self):
        state = {}
        hot = snap(power=(17500, 18000), db_age=900)
        found = G.runtime(state, snap=hot, lint_every=None)
        self.assertEqual(sorted(f["id"] for f in found), ["power", "world-db"])
        items = attention.items()
        self.assertEqual(sorted((i["source"], i["id"]) for i in items), [("guards", "power"), ("guards", "world-db")])
        self.assertTrue(all(i["command"] for i in items))
        attention.note("director", "research", "someone else's item", "bin/techplan")
        G.runtime(state, snap=snap(power=(17500, 18000)), lint_every=None)
        self.assertEqual(sorted((i["source"], i["id"]) for i in attention.items()), [("director", "research"), ("guards", "power")])
        G.runtime(state, snap=snap(), lint_every=None)
        self.assertEqual([(i["source"], i["id"]) for i in attention.items()], [("director", "research")])

    def test_runtime_keeps_its_own_timer(self):
        state = {}
        with mock.patch.object(G, "snapshot", mock.Mock(return_value=snap())) as shot:
            G.runtime(state, now=100.0, lint_every=None)
            G.runtime(state, now=110.0, lint_every=None)
            G.runtime(state, now=131.0, lint_every=None)
        self.assertEqual(shot.call_count, 2)

    def test_a_broken_rule_is_reported_not_raised(self):
        with mock.patch.object(G, "RUNTIME_RULES", [mock.Mock(side_effect=KeyError("x"), __name__="rt_boom"), G.rt_power]):
            found = G.runtime({}, snap=snap(power=(17500, 18000)), lint_every=None, write=False)
        self.assertEqual([f["id"] for f in found], ["broken:rt_boom", "power"])
        self.assertEqual(attention.items(), [])

    def test_lint_result_becomes_one_item(self):
        mem = {"lint": {"errors": 3, "by_rule": {"overlap": 2, "gate": 1},
                        "findings": [{"plan": "blue-labs", "text": "2 tiles shared with blue-pack"}]}, "lint_next": 1e12}
        found = G.lint_watch(mem, 100.0)
        self.assertEqual([f["id"] for f in found], ["lint"])
        self.assertIn("3 errors", found[0]["text"])
        self.assertEqual(found[0]["command"], "bin/lint --errors")


class Tiers(unittest.TestCase):
    ON = {"fast-transport-belt", "fast-inserter", "steel-furnace", "assembling-machine-2"}

    def test_weak_tier_flags_machines_below_the_best_not_belts(self):
        started = plan("started", ent("transport-belt", 0.5, 0.5, dir="east"), ent("transport-belt", 1.5, 0.5, dir="east"),
                       ent("inserter", 3.5, 0.5, drop="east"))
        fresh = plan("fresh", ent("assembling-machine-1", 10.5, 10.5, recipe="iron-gear-wheel"),
                     ent("inserter", 12.5, 12.5, drop="east"), ent("long-handed-inserter", 13.5, 12.5, drop="east"))
        d = design([started, fresh], standing=[row("transport-belt", "transport-belt", 0.5, 0.5)], enabled=self.ON)
        found = {(f["plan"], f["level"], f["text"].split(" not ")[0]) for f in G.rule_weak_tier(d)}
        self.assertEqual(found, {("fresh", "E", "1 x assembling-machine-1")})    # belts, inserters: by need
        started["entities"].append(ent("stone-furnace", 20.0, 20.0))
        d = design([started], standing=[row("transport-belt", "transport-belt", 0.5, 0.5)],
                   enabled=self.ON)
        self.assertEqual([(f["level"], f["text"].split(" not ")[0]) for f in G.rule_weak_tier(d)], [("W", "1 x stone-furnace")])

    def test_weak_tier_needs_the_research(self):
        p = plan("p", ent("assembling-machine-1", 1.5, 1.5, recipe="iron-gear-wheel"))
        self.assertEqual(G.rule_weak_tier(design([p], enabled={"fast-inserter"})), [])
        self.assertEqual(G.rule_weak_tier(design([p])), [])

    @staticmethod
    def furnaces(n, furnace="stone-furnace"):
        """n furnaces in a column, each with an inserter dropping east onto one belt going south:
        all of them load the belt's far lane."""
        ents = []
        for k in range(n):
            y = 2 * k
            ents += [ent(furnace, 1.0, y + 1.0), ent("inserter", 2.5, y + 0.5, drop="east")]
        ents += [ent("transport-belt", 3.5, y + 0.5, dir="south") for y in range(2 * n)]
        return ents

    def test_lane_capacity_counts_the_furnace_that_stands(self):
        from agent import smelting
        cap = smelting.furnaces_per_lane("stone-furnace")
        ok = plan("ok", *self.furnaces(cap))
        self.assertEqual(G.rule_lane_capacity(design([ok])), [])
        over = plan("over", *self.furnaces(cap + 1))
        self.assertEqual(rules(G.rule_lane_capacity(design([over]))), ["lane-capacity"])
        steel = [row("steel-furnace", "furnace", 1.0, 2 * k + 1.0, 2, 2) for k in range(cap)]
        found = G.rule_lane_capacity(design([ok], standing=steel))
        self.assertEqual(rules(found), ["lane-capacity"])
        self.assertEqual(found[0]["level"], "E")


if __name__ == "__main__":
    unittest.main()
