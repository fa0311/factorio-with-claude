"""agent/heavy.py: the arithmetic of the tank assault (no game, no runtime/ files).
tests/heavy_facts.json is facts() as the game gave it on 2026-12-21 (evolution 0.73)."""
import json
import math
import pathlib
import unittest
from collections import Counter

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
        for name in ("board", "alight", "drive", "engage"):
            self.assertIn(f"handlers.{name} = ", lua)
        self.assertIn(f"local VEHICLE_VERSION = {h.VEHICLE_VERSION}\n", lua)
        self.assertIn("M.vehicles = function", lua)

    def test_the_rule_spends_no_more_than_the_health_above_the_retreat_line(self):
        hp = F["ent"]["tank"]["hp"]
        self.assertTrue(h.enough(F, {"ok": True, "worst": hp * (1 - h.RETREAT) / h.SAFETY}))
        self.assertFalse(h.enough(F, {"ok": True, "worst": hp * (1 - h.RETREAT) / h.SAFETY + 1}))
        self.assertFalse(h.enough(F, {"ok": False, "worst": 0}))
        self.assertTrue(math.isfinite(h.SAFETY))
