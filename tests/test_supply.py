"""agent.supply on a synthetic map: the splitter taps, their sizes from proportions, the
chests' stands and power. No game, no world.db, nothing in runtime/, config/ or plans/
(tests.fakes.Sandbox gives Plan a temporary plans folder and an empty map)."""
import math
import unittest

from agent import supply
from tests.fakes import FakeWorld, Sandbox, footprint, inserter_ends, pole_groups, powered, tile_map

BELTS = ("transport-belt", "underground-belt", "splitter")


def bus():
    """The three bus lanes at the head (x 8, 11, 14) as standing belts."""
    return {(x, y): "transport-belt" for x in (8, 11, 14) for y in range(-60, -23)}


class Sizes(unittest.TestCase):
    def test_branch_and_inserters_follow_the_share(self):
        s = supply.sizes("iron-plate", 0, "1/2")
        self.assertEqual(s["branch_per_min"], supply.BELT_PER_MIN // 2)
        self.assertEqual(s["for_intake"], math.ceil(supply.BELT_PER_MIN / 2 / supply.FAST_SWINGS))
        self.assertEqual(s["chests"], s["for_intake"])
        self.assertEqual(supply.sizes("iron-plate", 0, "3/4")["branch_per_min"], supply.BELT_PER_MIN * 3 // 4)

    def test_chests_hold_the_hour(self):
        hold = supply.chest_holds()
        self.assertEqual(supply.sizes("iron-plate", 10 * hold, "1/2")["chests"], 10)
        self.assertEqual(supply.sizes("iron-plate", 10 * hold + 1, "1/2")["chests"], 11)

    def test_never_shrinks_below_what_stands(self):
        self.assertEqual(supply.sizes("iron-plate", 0, "1/2", standing=12)["chests"], 12)


class Layout(unittest.TestCase):
    def lay(self, item, want, share="1/2", solid=None):
        world = FakeWorld(solid=solid if solid is not None else bus())
        with Sandbox(world):
            return supply.layout(item, want, share, world)

    def test_iron_tap_is_a_splitter_upstream_of_the_rows(self):
        p = self.lay("iron-plate", 8)
        self.assertEqual(p.problems, [])
        split = [e for e in p.entities if e["item"] == "splitter"]
        self.assertEqual(len(split), 1)
        self.assertEqual((split[0]["x"], split[0]["y"], split[0]["dir"]), (9.0, -36.5, "north"))
        self.assertTrue(split[0]["replace"])
        # no inserter of the plan touches the lane: they all pick up from the branch row
        t = supply.TAPS["iron-plate"]
        for e in p.entities:
            if e["item"] == "fast-inserter":
                pick, drop = inserter_ends(e)
                self.assertEqual(pick[1], t["row"])
                self.assertGreater(pick[0], 14)

    def test_chests_are_fed_powered_and_reachable(self):
        p = self.lay("iron-plate", 12)
        tiles = tile_map(p)
        poles = [e for e in p.entities if e["item"] == "small-electric-pole"]
        ins = [e for e in p.entities if e["item"] == "fast-inserter"]
        self.assertEqual(len(p.depots), 12)
        self.assertEqual(len(ins), 12)
        self.assertEqual(len(pole_groups(poles)), 1)
        for e in ins:
            self.assertTrue(powered(p, e, poles), e)
            pick, drop = inserter_ends(e)
            self.assertIn(tiles[pick]["item"], BELTS)
            self.assertEqual(tiles[drop]["item"], "iron-chest")
        stands = set()
        for d in p.depots:
            st = (math.floor(d["stand"][0]), math.floor(d["stand"][1]))
            self.assertNotIn(st, tiles, d)
            self.assertNotIn(st, stands)
            stands.add(st)
            self.assertLessEqual(math.dist(d["stand"], d["chest"]), 8)

    def test_branch_crosses_the_lanes_underground(self):
        p = self.lay("iron-plate", 4)
        ug = sorted((e["x"], e["ug"]) for e in p.entities if e["item"] == "underground-belt")
        self.assertEqual(ug, [(10.5, "input"), (15.5, "output")])
        for x in (11, 14):   # the lanes are not touched
            self.assertNotIn((x, supply.TAPS["iron-plate"]["split"] - 1), tile_map(p))

    def test_copper_tap_fits_beside_the_iron_tap(self):
        world = FakeWorld(solid=bus())
        with Sandbox(world) as box:
            iron = supply.layout("iron-plate", 18, "1/2", world)
            iron.save(depots=iron.depots)
            copper = supply.layout("copper-plate", 4, "1/2", world)
        self.assertEqual(copper.problems, [])
        self.assertEqual(len(copper.depots), 4)
        a = set(tile_map(iron)) | {tuple(map(math.floor, d["stand"])) for d in iron.depots}
        b = set(tile_map(copper))
        self.assertFalse(a & b)

    def test_three_quarters_needs_the_old_chest_gone(self):
        solid = bus()
        solid[(9, -36)] = "iron-chest"
        self.assertTrue(any("iron-chest" in q for q in self.lay("iron-plate", 4, "3/4", solid).problems))
        del solid[(9, -36)]
        p = self.lay("iron-plate", 4, "3/4", solid)
        self.assertEqual(p.problems, [])
        self.assertEqual(sum(1 for e in p.entities if e["item"] == "splitter"), 2)

    def test_quarter_is_refused(self):
        self.assertTrue(self.lay("iron-plate", 4, "1/4").problems)

    def test_branch_never_side_loads_onto_a_belt(self):
        t = supply.TAPS["copper-plate"]
        solid = bus()
        solid[(t["x"][1] + 1, t["row"])] = "transport-belt"
        p = self.lay("copper-plate", 99, "1/2", solid)
        self.assertTrue(any("side-load" in q for q in p.problems))


if __name__ == "__main__":
    unittest.main()
