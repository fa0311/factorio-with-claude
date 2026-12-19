"""agent/gang.py: where the settlers stand, what they are told, and the numbers. No game, no files."""
import math
import unittest

from agent import gang


def field(kind="iron-ore", x1=0, y1=0, x2=30, y2=20, amount=1000):
    return {(x, y): (kind, amount) for x in range(x1, x2) for y in range(y1, y2)}


PATCH = [{"id": 1, "name": "iron-ore", "amount": 600000, "x1": 0, "y1": 0, "x2": 30, "y2": 20, "cx": 15, "cy": 10}]


def squares(p):
    x, y = round(p[0] - 1), round(p[1] - 1)
    return {(x, y), (x + 1, y), (x, y + 1), (x + 1, y + 1)}


class Layout(unittest.TestCase):
    def test_everything_is_in_reach_and_on_free_ground(self):
        blocked = {(x, y) for x in range(0, 30) for y in (5, 6, 7)}          # a row of drills
        blocked |= {(x, 12) for x in range(0, 30)}                            # a planned belt
        ground = gang.Ground(field(), blocked)
        gangs = gang.plan_gangs(ground, PATCH, "iron", 20)
        self.assertGreaterEqual(sum(len(g["stands"]) for g in gangs), 15)
        seen = set()
        for g in gangs:
            self.assertEqual(len(g["furnaces"]), math.ceil(1.6 * len(g["stands"])))
            for s in g["stands"]:
                tile = (math.floor(s[0]), math.floor(s[1]))
                self.assertNotIn(tile, blocked)
                self.assertNotIn(tile, seen)
                seen.add(tile)
                for f in g["furnaces"]:
                    self.assertLessEqual(math.dist(s, f), gang.FURNACE_REACH)
                    self.assertLess(gang.FURNACE_REACH, gang.FEED)
                for c in g["chests"]:
                    self.assertLessEqual(math.dist(s, c), gang.CHEST_REACH)
                self.assertTrue(ground.reach(tile, "iron-ore"))
            for f in g["furnaces"]:
                for t in squares(f):
                    self.assertNotIn(t, blocked)
                    self.assertNotIn(t, seen)
                    seen.add(t)
            for c in g["chests"] + [g["depot_stand"]]:
                tile = (math.floor(c[0]), math.floor(c[1]))
                self.assertNotIn(tile, blocked)
                self.assertNotIn(tile, seen)
                seen.add(tile)
            self.assertLessEqual(math.dist(g["chests"][0], g["depot_stand"]), 1.01)

    def test_nests_are_kept_away_from(self):
        ground = gang.Ground(field(), nests=[(15 + gang.NEST_GAP, 10)])
        gangs = gang.plan_gangs(ground, PATCH, "iron", 200)
        self.assertTrue(gangs)
        for g in gangs:
            self.assertGreaterEqual(math.dist(g["centre"], (15 + gang.NEST_GAP, 10)), gang.NEST_GAP - 9)
        self.assertEqual(gang.plan_gangs(gang.Ground(field(), nests=[(15, 10)]), PATCH, "iron", 5), [])

    def test_poor_or_walled_in_ground_is_left(self):
        self.assertEqual(gang.plan_gangs(gang.Ground(field(amount=10)), PATCH, "iron", 5), [])
        walls = {(x, y) for x in range(-12, 42) for y in range(-12, 32) if not (10 <= x < 20 and 5 <= y < 15)}
        self.assertEqual(gang.plan_gangs(gang.Ground(field(), walls), PATCH, "iron", 5), [])

    def test_a_second_plan_keeps_off_the_first(self):
        ground = gang.Ground(field())
        first = gang.plan_gangs(ground, PATCH, "iron", 5)
        second = gang.plan_gangs(ground, PATCH, "iron", 5)
        a = {tuple(t) for g in first for t in g["tiles"]} | {(math.floor(s[0]), math.floor(s[1])) for g in first for s in g["stands"]}
        b = {tuple(t) for g in second for t in g["tiles"]} | {(math.floor(s[0]), math.floor(s[1])) for g in second for s in g["stands"]}
        self.assertTrue(first and second)
        self.assertFalse(a & b)

    def test_coal_gang_has_no_furnaces_and_stone_gang_fewer(self):
        coal = gang.plan_gangs(gang.Ground(field("coal")), [dict(PATCH[0], name="coal")], "coal", 5)
        self.assertEqual(coal[0]["furnaces"], [])
        self.assertTrue(coal[0]["chests"])
        stone = gang.plan_gangs(gang.Ground(field("stone")), [dict(PATCH[0], name="stone")], "stone", 5)
        self.assertEqual(len(stone[0]["furnaces"]), math.ceil(0.8 * len(stone[0]["stands"])))

    def test_side_stand_is_the_nearest_rich_free_tile(self):
        ore = field("stone", 100, 0, 110, 10)
        ground = gang.Ground(ore, {(100, y) for y in range(10)})
        s = gang.side_stand(ground, "stone", (0, 5), 300)
        self.assertEqual(s[0], 101.5)
        other = gang.side_stand(ground, "stone", (0, 5), 300, [(101, math.floor(s[1]))])
        self.assertNotEqual(other, s)
        self.assertIsNone(gang.side_stand(ground, "coal", (0, 5), 300))


class Jobs(unittest.TestCase):
    def setUp(self):
        self.g = gang.plan_gangs(gang.Ground(field()), PATCH, "iron", 5)[0]

    def test_a_round_does_not_walk_and_ends_in_the_chest(self):
        stand = self.g["stands"][1]
        cmds = gang.cycle(self.g, stand)
        self.assertEqual([c["type"] for c in cmds][:4], ["walk", "mine", "collect", "feed"])
        self.assertEqual((cmds[0]["x"], cmds[0]["y"]), stand)      # a no-op when it stands there
        self.assertEqual(cmds[1], {"type": "mine", "name": "iron-ore", "count": gang.K})
        self.assertEqual((cmds[3]["x"], cmds[3]["y"], cmds[3]["radius"]), (*stand, gang.FEED))
        self.assertTrue(all(c["type"] == "store" and c["item"] == "iron-plate" and c["skip"] for c in cmds[4:]))
        self.assertGreaterEqual(len(gang.work(self.g, stand)), gang.HIGH)
        self.assertEqual(cmds[1]["count"], gang.K)

    def test_the_founder_mines_only_what_is_missing(self):
        g, stand = self.g, self.g["stands"][0]
        cmds = gang.found(g, stand, (50.5, 50.5), g["furnaces"], {})
        self.assertEqual(cmds[1], {"type": "mine", "name": "stone", "count": 5 * len(g["furnaces"])})
        self.assertEqual(cmds[2]["count"], len(g["furnaces"]))
        self.assertEqual(sum(1 for c in cmds if c["type"] == "place"), len(g["furnaces"]))
        cmds = gang.found(g, stand, (50.5, 50.5), g["furnaces"][:2], {"stone-furnace": 1, "stone": 3})
        self.assertEqual(cmds[1]["count"], 2)
        self.assertEqual(cmds[2]["count"], 1)
        cmds = gang.found(g, stand, (50.5, 50.5), g["furnaces"][:2], {"stone-furnace": 2})
        self.assertEqual([c["type"] for c in cmds], ["walk", "place", "place"])

    def test_the_chest_is_made_from_eight_plates(self):
        cmds = gang.chest_errand(self.g, self.g["stands"][0], self.g["chests"][0])
        self.assertEqual([c["type"] for c in cmds], ["craft", "walk", "place"])
        cmds = gang.chest_errand(self.g, self.g["stands"][0], self.g["chests"][0], source=(3.5, 3.5))
        self.assertEqual(cmds[1]["count"], 8)
        self.assertTrue(cmds[1]["need"])

    def test_the_coal_carrier_brings_more_than_the_furnaces_burn(self):
        n = gang.coal_numbers((120.5, 10.5), [self.g])
        burnt = n["furnaces"] * gang.COAL_PER_FURNACE_S * n["seconds"]
        self.assertGreater(n["count"], burnt)
        self.assertGreaterEqual(n["keep"] * n["furnaces"], burnt)
        cmds = gang.coal_work((120.5, 10.5), [self.g], first=True)
        self.assertEqual([c["type"] for c in cmds][:4], ["walk", "mine", "walk", "refuel"])
        self.assertEqual(cmds[1]["count"], 12 * n["furnaces"])
        cmds = gang.coal_work((120.5, 10.5), [self.g], first=True, have=500)
        self.assertEqual([c["type"] for c in cmds][:3], ["walk", "walk", "refuel"])   # it has the coal
        with self.assertRaises(ValueError):
            gang.coal_numbers((120.5, 10.5), [self.g] * 4)

    def test_the_carrier_takes_the_plates_home(self):
        home = {"stand": (5.5, -53.5), "chests": [(6.5, -53.5), (6.5, -52.5)]}
        cmds = gang.coal_round((120.5, 10.5), [self.g], 100, 40, home)
        kinds = [c["type"] for c in cmds]
        self.assertEqual(kinds.count("take"), len(self.g["chests"]))
        self.assertEqual(kinds[-3:], ["walk", "store", "store"])
        self.assertTrue(all(c["item"] == "iron-plate" for c in cmds if c["type"] in ("take", "store")))
        self.assertNotIn("take", [c["type"] for c in gang.coal_round((120.5, 10.5), [self.g], 100, 40)])

    def test_numbers(self):
        n = gang.numbers("iron")
        self.assertEqual(n["furnaces"], 8)
        self.assertAlmostEqual(n["product"], 29.4)
        self.assertAlmostEqual(gang.numbers("stone")["product"], 14.7)
        self.assertEqual(gang.numbers("coal")["furnaces"], 0)

    def test_names_are_unique_and_skip_the_taken(self):
        got = gang.names(300, {"あきお"})
        self.assertEqual(len(set(got)), 300)
        self.assertNotIn("あきお", got)

    def test_rate(self):
        h = [[0, 0, 0, 0, 5], [60, 3600, 140, 0, 5], [120, 7200, 290, 0, 5]]
        self.assertAlmostEqual(gang.rate(h, 60, 2), 150)
        self.assertIsNone(gang.rate(h[:1], 60, 2))


if __name__ == "__main__":
    unittest.main()
