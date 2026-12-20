"""agent/heavy.py: the arithmetic of the tank assault (no game, no runtime/ files).
tests/heavy_facts.json is facts() as the game gave it on 2026-12-21 (evolution 0.73)."""
import json
import math
import pathlib
import tempfile
import unittest
from collections import Counter
from unittest import mock

from agent import assault as a
from agent import heavy as h

F = json.loads((pathlib.Path(__file__).parent / "heavy_facts.json").read_text())
SV = {  # the nest at (-290,-666) as surveyed on 2026-12-21
    "spawners": [{"name": "biter-spawner", "x": -282.5, "y": -679.5, "hp": 1892.1},
                 {"name": "spitter-spawner", "x": -288.5, "y": -659.5, "hp": 1892.1},
                 {"name": "spitter-spawner", "x": -298.5, "y": -657.5, "hp": 1892.1}],
    "worms": [{"name": "medium-worm-turret", "x": -290.4, "y": -678.4, "hp": 500, "range": 30},
              {"name": "small-worm-turret", "x": -292.2, "y": -674.4, "hp": 200, "range": 25},
              {"name": "small-worm-turret", "x": -288.9, "y": -672.5, "hp": 200, "range": 25},
              {"name": "small-worm-turret", "x": -292.6, "y": -671.6, "hp": 200, "range": 25},
              {"name": "small-worm-turret", "x": -278.1, "y": -668.9, "hp": 200, "range": 25},
              {"name": "small-worm-turret", "x": -293, "y": -665, "hp": 200, "range": 25},
              {"name": "medium-worm-turret", "x": -284.4, "y": -664.6, "hp": 500, "range": 30},
              {"name": "medium-worm-turret", "x": -281.2, "y": -665.8, "hp": 500, "range": 30},
              {"name": "small-worm-turret", "x": -293.3, "y": -661.5, "hp": 200, "range": 25}],
    "units": {"medium-biter": 2, "big-biter": 4, "big-spitter": 13, "medium-spitter": 7},
    "evolution": 0.7329, "destroy_factor": 0.002}


def sv():
    return json.loads(json.dumps(SV))


class Damage(unittest.TestCase):
    def test_flat_resistance_never_takes_a_hit_to_nothing(self):
        self.assertAlmostEqual(h.resisted(14.4, [8, 0.1]), 5.76)
        self.assertAlmostEqual(h.resisted(15, [15, 0.6]), 0.5 * 0.4)      # 1 / (15 - 15 + 2), then the percent
        self.assertAlmostEqual(h.resisted(10, None), 10)

    def test_machine_gun_with_the_research_of_today(self):
        w = h.weapon(F, "mg")
        self.assertAlmostEqual(w["rate"], 31.5)                            # 15 a second, shooting speed +110%
        self.assertEqual(w["range"], 20)
        self.assertAlmostEqual(h.shot(F, w, "big-biter"), 5.76)            # 8 x 1.8 - 8, 10% off
        self.assertAlmostEqual(h.dps(F, w, "biter-spawner"), 332, delta=1)
        self.assertAlmostEqual(h.kill_seconds(F, w, "biter-spawner", 1900, 1.2), 5.75, delta=0.1)

    def test_cannon_outranges_a_medium_worm_and_piercing_beats_firearm(self):
        self.assertGreater(h.weapon(F, "cannon")["range"], F["cf"]["range"]["medium-worm-turret"])
        self.assertGreater(h.dps(F, h.weapon(F, "mg"), "big-biter"), 5 * h.dps(F, h.weapon(F, "mg-plain"), "big-biter"))

    def test_what_the_enemy_does_to_a_tank(self):
        self.assertAlmostEqual(h.unit_on_tank(F, "big-biter"), 10.3, delta=0.1)   # (30 - 15) x 0.4 every 35 ticks
        self.assertLess(h.unit_on_tank(F, "medium-biter"), 1)
        self.assertAlmostEqual(h.unit_on_tank(F, "big-spitter"), 36 * 0.3 * h.SPLASH * 0.6, delta=0.1)
        self.assertAlmostEqual(h.worm_on_tank(F, "medium-worm-turret"), 36 * 0.3, delta=0.1)
        self.assertTrue(h.melee(F, "big-biter"))
        self.assertFalse(h.melee(F, "big-spitter"))
        self.assertGreater(h.tank_room(F, "big-biter"), 8)

    def test_poison(self):
        self.assertEqual(h.poison_dps(F), 16)                              # 8 every 30 ticks
        self.assertTrue(h.breathes("small-worm-turret"))
        self.assertFalse(h.breathes("biter-spawner"))

    def test_compare_has_every_weapon_against_every_target(self):
        rows = h.compare_rows(F, 1900)
        self.assertEqual(len(rows), len(h.WEAPONS))
        for _, rng, cells in rows:
            self.assertGreater(rng, 0)
            self.assertEqual(set(cells), set(h.TARGETS))


class Fight(unittest.TestCase):
    def test_one_tank_loses_and_more_tanks_take_less(self):
        one, two, four = (h.fight(F, sv(), n, h.CAPSULES) for n in (1, 2, 4))
        self.assertFalse(h.enough(F, one))
        self.assertTrue(two["ok"] and four["ok"])
        self.assertLess(four["seconds"], two["seconds"])
        self.assertLess(four["worst"], two["worst"])
        self.assertEqual(four["left"], 0)

    def test_poison_shortens_the_fight(self):
        dry, wet = h.fight(F, sv(), 3, 0), h.fight(F, sv(), 3, h.CAPSULES)
        self.assertLess(wet["damage"], dry["damage"])
        self.assertLessEqual(wet["capsules"], 3 * h.CAPSULES)
        self.assertEqual(dry["capsules"], 0)

    def test_size_is_the_fewest_tanks_that_are_enough(self):
        n, r = h.size(F, sv(), h.CAPSULES)
        self.assertTrue(h.enough(F, r))
        self.assertEqual(r["tanks"], n)
        if n > 1:
            self.assertFalse(h.enough(F, h.fight(F, sv(), n - 1, h.CAPSULES)))

    def test_the_survey_is_not_changed(self):
        s = sv()
        h.fight(F, s, 2, 5)
        self.assertEqual(s, SV)

    def test_tour_is_nearest_first(self):
        self.assertEqual([i for i, _ in h.tour([(10, 0), (1, 0), (5, 0)], (0, 0))], [1, 2, 0])

    def test_carry(self):
        r = {"magazines": 950, "tanks": 2}
        self.assertEqual(h.magazines_each(r), 1000)                       # its share twice, in stacks
        self.assertEqual(h.magazines_each({"magazines": 10, "tanks": 4}), h.MAGS_MIN)
        self.assertEqual(h.magazines_each({"magazines": 10 ** 6, "tanks": 1}), h.MAGS_MAX)
        self.assertGreaterEqual(h.fuel_each(F, "solid-fuel", 100, 60), 20)
        self.assertGreater(h.fuel_each(F, "coal", 2000, 600), h.fuel_each(F, "solid-fuel", 2000, 600))


class Ground(unittest.TestCase):
    def test_deploy_is_beyond_our_last_building_on_quiet_free_ground(self):
        pts = h.line_points((0, 0), (0, -80))
        self.assertEqual(len(pts), 11)
        rows = [{"ours": i <= 4, "free": i != 6, "near": i >= 9} for i in range(11)]
        i, problem = h.pick_deploy(pts, rows, 2)
        self.assertEqual((i, problem), (7, None))                          # 6 is not free
        rows = [{"ours": i <= 4, "free": i != 4, "near": i >= 5} for i in range(11)]
        self.assertEqual(h.pick_deploy(pts, rows, 2)[0], 3)                # none beyond: the last free one among ours
        self.assertIsNone(h.pick_deploy(pts, [{"ours": True, "free": False, "near": False}] * 11, 2)[0])

    def test_spots_stand_side_by_side_across_the_way(self):
        s = h.spots((0, 0), (0, -50), 3)
        self.assertEqual([p[1] for p in s], [0, 0, 0])
        self.assertEqual(sorted(p[0] for p in s), [-6, 0, 6])

    def test_drive_commands_pass_the_waypoints_and_stop_at_the_goal(self):
        cmds = h.drive_cmds([(1, 2), (3, 4)], (5, 6))
        self.assertEqual([c["type"] for c in cmds], ["drive"] * 3)
        self.assertTrue(cmds[0]["pass"] and cmds[1]["pass"])
        self.assertNotIn("pass", cmds[2])


def info(chests):
    rec = {"tank": {"enabled": True, "categories": ["crafting"], "makes": 1, "energy": 5,
                    "ingredients": [["steel-plate", 50], ["iron-gear-wheel", 15], ["advanced-circuit", 10], ["engine-unit", 32]]},
           "engine-unit": {"enabled": True, "categories": ["advanced-crafting"], "makes": 1, "energy": 10,
                           "ingredients": [["steel-plate", 1]]},
           "piercing-rounds-magazine": {"enabled": True, "categories": ["crafting"], "makes": 1, "energy": 6,
                                        "ingredients": [["steel-plate", 1]]}}
    return {"stock": chests, "recipes": rec}


class Kits(unittest.TestCase):
    FULL = {"piercing-rounds-magazine": 2000, "repair-pack": 200, "submachine-gun": 4, "solid-fuel": 100,
            "poison-capsule": 40}

    def test_a_made_tank_is_taken_and_a_missing_one_is_crafted_from_parts(self):
        chests = [dict(self.FULL, tank=1, **{"steel-plate": 100, "iron-gear-wheel": 30, "advanced-circuit": 20, "engine-unit": 64})]
        kits, problem = h.kits_for(info(chests), 2, 400, "solid-fuel", 20, 10)
        self.assertIsNone(problem)
        self.assertEqual(kits[0].takes[(0, "tank")], 1)
        self.assertEqual(kits[1].crafts["tank"], 1)
        self.assertEqual(kits[1].takes[(0, "engine-unit")], 32)
        cmds = h.kit_cmds(kits[1], [{"chest": [1.5, 2.5], "stand": [1.5, 3.5]}])
        self.assertEqual(cmds[0]["type"], "walk")
        self.assertEqual(cmds[-1], {"type": "arm"})
        self.assertIn({"type": "craft", "recipe": "tank", "count": 1}, cmds)

    def test_engines_are_not_made_by_hand_and_magazines_are_not_crafted(self):
        _, problem = h.kits_for(info([dict(self.FULL, **{"steel-plate": 100, "iron-gear-wheel": 30, "advanced-circuit": 20})]),
                                1, 400, "solid-fuel", 20, 10)
        self.assertIn("engine-unit", problem)
        short = dict(self.FULL, tank=1, **{"piercing-rounds-magazine": 100, "steel-plate": 900})
        _, problem = h.kits_for(info([short]), 1, 400, "solid-fuel", 20, 10)
        self.assertIn("made", problem)

    def test_fuel_is_the_best_the_chests_hold(self):
        self.assertEqual(h.pick_fuel(Counter({"coal": 5, "solid-fuel": 1})), "solid-fuel")
        self.assertIsNone(h.pick_fuel(Counter()))


class Wiring(unittest.TestCase):
    def test_driver_names_are_nobody_elses(self):
        from agent import build, explore, garrison, quartermaster, sentinel
        others = set(build.NAMES) | set(build.HELPERS) | set(quartermaster.HAULERS) | set(sentinel.RESCUE) \
            | set(explore.pool()) | {x + y for x in garrison.A for y in garrison.B} | set(a.NAMES) | set(a.WAVE_NAMES)
        self.assertEqual(len(set(h.NAMES)), len(h.NAMES))
        self.assertGreaterEqual(len(h.NAMES), h.MAX_TANKS)
        self.assertEqual(set(h.NAMES) & others, set())

    def test_the_crew_module_has_the_handlers_this_tool_orders(self):
        lua = (pathlib.Path(h.ROOT) / "lua" / "modules" / "crew.lua").read_text(encoding="utf-8")
        for name in ("board", "alight", "drive", "engage", "hold", "need"):
            self.assertIn(f"handlers.{name} = ", lua)
        self.assertIn(f"local VEHICLE_VERSION = {h.VEHICLE_VERSION}\n", lua)
        self.assertIn("M.vehicles = function", lua)

    def test_the_rule_spends_no_more_than_the_health_above_the_retreat_line(self):
        hp = F["ent"]["tank"]["hp"]
        self.assertTrue(h.enough(F, {"ok": True, "worst": hp * (1 - h.RETREAT) / h.SAFETY}))
        self.assertFalse(h.enough(F, {"ok": True, "worst": hp * (1 - h.RETREAT) / h.SAFETY + 1}))
        self.assertFalse(h.enough(F, {"ok": False, "worst": 0}))
        self.assertTrue(math.isfinite(h.SAFETY))


MAG = h.MAG


class Magazines(unittest.TestCase):
    def test_a_tank_needs_its_share_of_the_fight_with_the_safety_factor(self):
        self.assertEqual(h.need_each({"magazines": 217, "tanks": 4}), math.ceil(217 / 4 * h.MAG_SAFETY))

    def test_carry_gives_the_need_first_and_names_the_number_missing(self):
        each, short = h.carry(4 * (82 + h.OWN_MAGS) - 30, 4, 82, 400)
        self.assertEqual((each, short), ([82] * 4, 30))
        each, short = h.carry(4 * (82 + h.OWN_MAGS), 4, 82, 400)
        self.assertEqual((each, short), ([82] * 4, 0))
        each, short = h.carry(1200, 4, 82, 400)                            # more in the chests: shared out
        self.assertEqual((each, short), ([280] * 4, 0))
        self.assertEqual(h.carry(10 ** 5, 4, 82, 400)[0], [400] * 4)       # never beyond the full load

    def test_a_standing_tank_with_rounds_needs_fewer(self):
        each, short = h.carry(82 + 2 * h.OWN_MAGS, 2, 82, 400, [{"rounds": 100}])
        self.assertEqual((each, short), ([0, 82], 0))

    def test_the_magazines_are_the_first_thing_a_driver_takes_and_are_checked(self):
        chests = [{"steel-plate": 100, "iron-gear-wheel": 30, "advanced-circuit": 20, "engine-unit": 64, "repair-pack": 80,
                   "submachine-gun": 2, "solid-fuel": 40, "poison-capsule": 20}, {MAG: 500}]
        kits, problem = h.kits_for(info(chests), 1, 300, "solid-fuel", 20, 10)
        self.assertIsNone(problem)
        where = [{"chest": [1.5, 2.5], "stand": [1.5, 3.5]}, {"chest": [9.5, 2.5], "stand": [9.5, 3.5]}]
        cmds = h.kit_cmds(kits[0], where, need=82)
        self.assertEqual([c["type"] for c in cmds[:3]], ["walk", "take", "need"])
        self.assertEqual((cmds[1]["item"], cmds[1]["count"], cmds[1]["need"]), (MAG, 300 + h.OWN_MAGS, False))
        self.assertEqual(cmds[2], {"type": "need", "item": MAG, "count": 82})
        first_craft = next(i for i, c in enumerate(cmds) if c["type"] == "craft")
        self.assertTrue(all(c.get("item") != MAG for c in cmds[3:]))
        self.assertGreater(first_craft, 2)
        # everything else must be complete, but repair packs (shared with the menders: what is there)
        self.assertTrue(all(c["need"] for c in cmds[3:] if c["type"] == "take" and c["item"] != "repair-pack"))
        self.assertEqual(h.ammo_cmds(kits[0], where, 82), cmds[:3])
        self.assertEqual(h.rest_cmds(kits[0], where), cmds[3:])

    def test_a_driver_of_a_standing_tank_takes_no_tank_and_no_parts(self):
        chests = [dict(Kits.FULL, **{"steel-plate": 100, "iron-gear-wheel": 30, "advanced-circuit": 20, "engine-unit": 64})]
        kits, problem = h.kits_for(info(chests), 2, [0, 300], "solid-fuel", 20, 10, standing=[{"x": 1, "y": 2, "rounds": 100}])
        self.assertIsNone(problem)
        self.assertNotIn("tank", kits[0].need)
        self.assertEqual(kits[0].crafts, Counter())
        self.assertEqual(kits[0].takes[(0, MAG)], h.OWN_MAGS)
        self.assertEqual(kits[1].crafts["tank"], 1)

    def test_ready_wants_every_driver_in_a_tank_with_rounds(self):
        ok = {"a": {"car": {"rounds": 60}}, "b": {"car": {"rounds": 55}}}
        self.assertIsNone(h.ready(ok, 55))
        self.assertIn("0 rounds", h.ready({"a": {"car": {"rounds": 0}}}, 0))
        self.assertIn("54 rounds", h.ready(dict(ok, b={"car": {"rounds": 54}}), 55))
        self.assertIn("not in a tank", h.ready({"a": {"x": 1, "y": 1}}, 55))


class Parks(unittest.TestCase):
    U = (0.0, 1.0)      # home is to the south

    def test_tanks_without_a_driver_nearest_the_deploy_point_are_used_again(self):
        tanks = [{"x": 50, "y": 0}, {"x": 3, "y": 0, "driver": True}, {"x": 10, "y": 0}, {"x": -4, "y": 0}]
        self.assertEqual([t["x"] for t in h.reusable(tanks, (0, 0), 2)], [-4, 10])
        self.assertEqual(h.reusable([], (0, 0), 2), [])

    def test_parks_need_free_ground_a_walkable_stand_and_room(self):
        cands = h.park_candidates((0, -100), (0, -300), self.U, 2)
        self.assertEqual(len(cands), 12)
        self.assertEqual(sorted(cands, key=lambda q: math.dist(q, (0, -100))), cands)
        free = [{"free": True, "near": False}] * len(cands)
        walk = [{"walk": True}] * len(cands)
        parks, problem = h.pick_parks(cands, free, walk, 2)
        self.assertEqual((parks, problem), (cands[:2], None))
        no_stand = [{"walk": i != 0} for i in range(len(cands))]             # the stand of the first is in a wood
        self.assertEqual(h.pick_parks(cands, free, no_stand, 2)[0], cands[1:3])
        taken = [{"free": i != 1, "near": i == 2} for i in range(len(cands))]
        self.assertEqual(h.pick_parks(cands, taken, walk, 2)[0], [cands[0], cands[3]])
        parks, problem = h.pick_parks(cands, free, walk, 2, taken=[(cands[0][0] + 1, cands[0][1])])   # a tank stands there
        self.assertNotIn(cands[0], parks)
        parks, problem = h.pick_parks(cands, [{"free": False}] * len(cands), walk, 2)
        self.assertIn("only 0 of 2", problem)
        for a_, b_ in zip(*[iter(h.pick_parks(cands, free, walk, 6)[0])] * 2):
            self.assertGreaterEqual(math.dist(a_, b_), h.PARK_APART)

    def test_the_stand_is_three_tiles_on_the_home_side(self):
        self.assertEqual(h.stand_of((10, -100), self.U), (10, -97))

    def test_no_walk_aims_at_the_tank_itself(self):
        plan = {"parks": [(5, -90), (0, -100)], "old": [{"x": 5, "y": -90}], "u": self.U, "via": [(1, -150)]}
        board = {"type": "board", "ammo": MAG}
        old = h.deploy_cmds(0, plan, board, (0, -300))
        self.assertEqual([c["type"] for c in old], ["walk", "board"])   # the drive out is ordered for all at once
        self.assertGreaterEqual(old[0]["radius"], 5)                        # near the tank, not onto it
        new = h.deploy_cmds(1, plan, board, (0, -300))
        self.assertEqual([c["type"] for c in new], ["walk", "place", "board"])
        self.assertEqual((new[0]["x"], new[0]["y"]), (0, -97))
        self.assertEqual((new[2]["x"], new[2]["y"]), (0, -100))             # board walks the last tiles itself


STATE = {"nest": [-83, -441], "centre": [-83, -441], "names": ["a", "b", "c", "d"], "deploy": [0, -250], "rally": [-70, -380],
         "homes": {"a": [0, -250], "b": [6, -250], "c": [12, -250], "d": [18, -250]},
         "board": {"type": "board", "fuel": "solid-fuel", "ammo": MAG, "capsule": None}}


class WayHome(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(h.safepath, "load", return_value=[(-83.0, -441.0, 80), (-40.0, -320.0, 40)])
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_driver_in_a_tank_drives_home_and_gets_out_and_never_walks(self):
        rows = {"a": {"x": -70, "y": -380, "car": {"hp": 900}, "doing": "hold"}}
        cmds = h.home_orders(rows, STATE, [{"x": -70, "y": -380, "driver": True}])["a"]
        self.assertEqual({c["type"] for c in cmds}, {"drive", "alight"})
        self.assertEqual(cmds[-1], {"type": "alight"})
        self.assertEqual((cmds[-2]["x"], cmds[-2]["y"]), (0, -250))
        self.assertGreater(len(cmds), 2)                                    # round the other nest on the way
        for c in cmds[:-2]:
            self.assertGreaterEqual(math.dist((c["x"], c["y"]), (-40, -320)), 40)

    def test_a_driver_on_foot_beside_its_tank_far_out_gets_in_first(self):
        rows = {"a": {"x": -70, "y": -380}, "b": {"x": -66, "y": -380}}
        tanks = [{"x": -68, "y": -381, "driver": False}]
        got = h.home_orders(rows, STATE, tanks)
        self.assertEqual([c["type"] for c in got["a"]][:2], ["board", "drive"])
        self.assertEqual(got["a"][-1], {"type": "alight"})
        self.assertEqual(got["b"], [])                                      # one tank, one driver: the other holds

    def test_a_driver_on_foot_at_home_holds_for_the_pick_up(self):
        rows = {"a": {"x": 1, "y": -247}, "b": {"x": 8, "y": -40}}
        got = h.home_orders(rows, STATE, [{"x": 0, "y": -250, "driver": False}])
        self.assertEqual(got, {"a": [], "b": []})

    def test_last_orders_pick_up_every_tank_beside_a_driver_and_report_the_rest(self):
        rows = {"a": {"x": 1, "y": -247}, "b": {"x": 8, "y": -40}, "c": {"x": -200, "y": -300, "car": {"hp": 5}}}
        tanks = [{"x": 0, "y": -250, "driver": False}, {"x": 30, "y": -246, "driver": False}, {"x": -200, "y": -300, "driver": True}]
        with mock.patch.object(h, "DEPOTS", [{"item": "returns", "chest": [4.5, -31.5], "stand": [3.5, -31.5], "returns": True},
                                              {"item": "iron-plate", "chest": [9.5, -31.5], "stand": [9.5, -30.5]}]):
            orders, left = h.last_orders(rows, tanks)
        self.assertEqual(orders["a"][0], {"type": "unbuild", "x": 0, "y": -250, "name": "tank"})
        self.assertEqual([c["type"] for c in orders["a"]], ["unbuild", "walk", "store", "leave"])
        self.assertEqual([c["type"] for c in orders["b"]], ["walk", "store", "leave"])
        self.assertEqual([c["type"] for c in orders["c"]][:2], ["alight", "unbuild"])   # the drive failed: out, tank in the pocket
        self.assertEqual(left, [tanks[1]])

    def test_a_holding_driver_is_idle_for_the_tool(self):
        self.assertTrue(h.idle({"doing": "hold", "queued": 0}))
        self.assertTrue(h.idle({}))
        self.assertFalse(h.idle({"doing": "hold", "queued": 2}))
        self.assertFalse(h.idle({"doing": "walk", "queued": 0}))

    def test_orders_end_in_a_hold_and_the_first_walk_goes_round_the_nests(self):
        sent = []
        with mock.patch.object(h.crew, "order", side_effect=lambda n, cmds, rep: sent.append((n, cmds, rep))):
            h.order("a", [{"type": "walk", "x": -40, "y": -250, "radius": 1}], at=(-40, -400))
            h.order("b", [{"type": "leave"}], hold=False)
        name, cmds, replace = sent[0]
        self.assertTrue(replace)
        self.assertEqual(cmds[-1]["type"], "hold")
        self.assertGreater(len(cmds), 2)
        for c in cmds[:-2]:
            self.assertTrue(c["via"])
            self.assertGreaterEqual(math.dist((c["x"], c["y"]), (-40, -320)), 40)
        self.assertEqual(sent[1][1], [{"type": "leave"}])


class Game:
    """The game as run() and go_home() see it: drivers that do what they are ordered at once."""

    def __init__(self, short=None, rounds=300):
        self.rows, self.orders, self.tanks, self.short, self.rounds = {}, [], [], short, rounds

    def spawn(self, name, x, y, color=None):
        self.rows[name] = {"x": x, "y": y, "hp": 250, "queued": 0}
        return "ok"

    def status(self):
        return dict(self.rows)

    def call(self, fn, *args, **kw):
        if fn == "vehicle_version":
            return f"ok {h.VEHICLE_VERSION}"
        if fn == "vehicles":
            return json.dumps({n: self.rows[n] for n in args[0]["names"] if n in self.rows})
        raise AssertionError(fn)

    def order(self, name, cmds, replace=False, loop=False):
        self.orders.append((name, cmds))
        r = self.rows[name]
        r.pop("error", None)
        r["doing"] = None
        for c in cmds:
            kind = c["type"]
            if kind == "need" and name == self.short:
                r["error"] = f"need: 37 {MAG} missing (has 45 of 82)"
                return "ok"
            if kind == "place":
                self.tanks.append({"x": c["x"], "y": c["y"], "hp": 2000, "fuel": 0, "rounds": 0, "driver": False})
            if kind == "board":
                tank = min(self.tanks, key=lambda t: math.dist((t["x"], t["y"]), (c["x"], c["y"])))
                tank["driver"], r["tank"] = True, tank
                r["car"] = {"hp": 2000, "rounds": self.rounds}
            if kind in ("walk", "drive"):
                r["x"], r["y"] = c["x"], c["y"]
                if r.get("car"):
                    r["tank"]["x"], r["tank"]["y"] = c["x"], c["y"]
            if kind == "engage":
                r["result"] = {"why": "clear"}
            if kind == "alight" and r.pop("car", None):
                r["tank"]["driver"] = False
            if kind == "unbuild":
                self.tanks[:] = [t for t in self.tanks if math.dist((t["x"], t["y"]), (c["x"], c["y"])) > 0.1]
            if kind == "leave":
                del self.rows[name]
                return "ok"
            if kind == "hold":
                r["doing"] = "hold"
        return "ok"


class Run(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = pathlib.Path(self.tmp.name)
        self.said = []
        chests = [dict(Kits.FULL, **{"steel-plate": 200, "iron-gear-wheel": 60, "advanced-circuit": 40, "engine-unit": 128})]
        kits, problem = h.kits_for(info(chests), 2, [300, 300], "solid-fuel", 20, 10, standing=[{"x": 6, "y": -250, "rounds": 0}])
        self.assertIsNone(problem)
        self.plan = {"nest": (-83.0, -441.0), "c": (-83.0, -441.0), "u": (0.0, 1.0), "rally": (-70.0, -380.0),
                     "rallies": [(-73.0, -380.0), (-67.0, -380.0)], "deploy": (0.0, -250.0),
                     "old": [{"x": 6, "y": -250, "rounds": 0}], "parks": [(6.0, -250.0), (0.0, -250.0)], "via": [],
                     "tanks": 2, "result": {"magazines": 110, "tanks": 2}, "capsules": 10, "fuel": "solid-fuel",
                     "need": 82, "kits": kits, "chests": [{"chest": [1.5, 2.5], "stand": [1.5, 3.5]}], "problems": []}
        self.game = Game()
        self.game.tanks.append({"x": 6, "y": -250, "hp": 2000, "fuel": 0, "rounds": 0, "driver": False})
        for target, value in ((h, {"STATE": d / "heavy.json", "TANKS": d / "tanks.json", "crew": self.game,
                                   "log": self.said.append, "draft": lambda *a, **k: self.plan, "describe": lambda p: True,
                                   "standing": lambda pts, margin=0: [dict(t) for t in self.game.tanks],
                                   "DEPOTS": [{"item": "returns", "chest": [4.5, -31.5], "stand": [3.5, -31.5], "returns": True}]}),
                              (h.safepath, {"load": lambda: []}), (h.time, {"sleep": lambda s: None}),
                              (h.A, {"survey": lambda x, y: {"spawners": [], "worms": []}})):
            for key, v in value.items():
                patch = mock.patch.object(target, key, v)
                patch.start()
                self.addCleanup(patch.stop)

    def kinds(self, name):
        return [[c["type"] for c in cmds] for n, cmds in self.game.orders if n == name]

    def test_a_run_short_of_magazines_ends_before_anything_is_crafted(self):
        self.game.short = h.NAMES[1]
        self.assertFalse(h.run((-83.0, -441.0), (5, -13)))
        all_kinds = [k for n, cmds in self.game.orders for k in (c["type"] for c in cmds)]
        self.assertNotIn("craft", all_kinds)
        self.assertNotIn("place", all_kinds)
        self.assertNotIn("board", all_kinds)
        text = "\n".join(self.said)
        self.assertIn(f"37 {MAG} missing", text)
        self.assertIn("nothing was crafted", text)
        self.assertEqual(self.game.rows, {})                                # both went home and left
        self.assertEqual(len(json.loads(h.TANKS.read_text())["tanks"]), 1)  # the old tank still stands, on record
        self.assertFalse(h.STATE.exists())

    def test_a_tank_without_rounds_at_the_rally_point_withdraws_before_round_one(self):
        self.game.rounds = 0
        self.assertFalse(h.run((-83.0, -441.0), (5, -13)))
        text = "\n".join(self.said)
        self.assertIn("0 rounds at the rally point", text)
        self.assertNotIn("round 1", text)
        for name in h.NAMES[:2]:                                            # from the rally: drive, out; then pick up, never a walk from the seat
            self.assertIn(["drive", "alight", "hold"], self.kinds(name))
            self.assertEqual(self.kinds(name)[-1][0], "unbuild")
        self.assertEqual(self.game.tanks, [])
        self.assertIn("no tank is left standing", text)

    def test_a_full_run_uses_the_standing_tank_fights_and_brings_every_tank_home(self):
        self.assertTrue(h.run((-83.0, -441.0), (5, -13)))
        first, second = h.NAMES[:2]
        self.assertEqual(self.kinds(first)[0], ["walk", "take", "need", "hold"])     # magazines before all else
        self.assertNotIn("place", self.kinds(first)[1])                              # the standing tank: no tank set down
        self.assertNotIn("craft", self.kinds(first)[1])
        self.assertIn("place", self.kinds(second)[1])
        self.assertTrue(all(k[-1] in ("hold", "leave") for n, _ in self.game.orders for k in [self.kinds(n)[-1]]))
        self.assertTrue(all(cmds[-1]["type"] in ("hold", "leave") for _, cmds in self.game.orders))
        self.assertIn(["engage", "hold"], self.kinds(first))
        self.assertEqual(self.game.tanks, [])
        self.assertEqual(self.game.rows, {})
        self.assertEqual(json.loads(h.TANKS.read_text())["tanks"], [])
