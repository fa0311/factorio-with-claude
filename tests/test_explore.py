"""agent/explore.py: the chunk grid, routes around danger, claims, the governor. No game, no files."""
import math
import unittest

from agent import explore
from agent.explore import Field, Governor, centre


def square(k):
    return [(i, j) for i in range(-k, k + 1) for j in range(-k, k + 1)]


class Grid(unittest.TestCase):
    def test_frontier_is_the_uncharted_rim(self):
        f = Field(reach=10000)
        f.add_charted(square(2))
        self.assertEqual(len(f.frontier), 20)
        self.assertIn((3, 0), f.frontier)
        self.assertNotIn((3, 3), f.frontier)  # diagonal only
        f.add_charted([(3, 0)])
        self.assertNotIn((3, 0), f.frontier)
        self.assertIn((4, 0), f.frontier)

    def test_reach_bounds_the_frontier(self):
        f = Field(reach=100, base=(0.0, 0.0))
        f.add_charted(square(2))
        self.assertTrue(all(math.dist(centre(c), (0, 0)) <= 100 for c in f.frontier))
        n = len(f.frontier)
        f.set_reach(10000)
        self.assertGreater(len(f.frontier), n)

    def test_route_goes_around_a_nest_and_a_lake(self):
        f = Field(reach=10000)
        f.add_danger("n", 16 * 32, 0, 116, "nest")
        path = f.route((0, 0), (32, 0))
        self.assertIsNotNone(path)
        for c in path:
            self.assertGreater(math.dist(centre(c), (16 * 32, 0)), 116)
        f.walls |= {(5, j) for j in range(-40, 41)}
        self.assertTrue(all(c not in f.walls for c in f.route((0, 0), (10, 0))))

    def test_no_route_into_danger_but_always_out_of_it(self):
        f = Field(reach=10000)
        f.add_danger("g", 16, 16, 150, "grave")
        self.assertIsNone(f.route((10, 10), (0, 0)))
        out = f.route((1, 0), (10, 10))
        self.assertIsNotNone(out)
        first_free = next(i for i, c in enumerate(out) if c not in f.blocked)
        self.assertTrue(all(c not in f.blocked for c in out[first_free:]))   # out once, never back in
        depth = [math.dist(centre(c), (16, 16)) for c in out[:first_free + 1]]
        self.assertEqual(depth, sorted(depth))                               # straight away from the grave

    def test_enclosed_goal_gives_up_quickly(self):
        f = Field(reach=10000)
        f.walls = {(i, j) for i in range(18, 23) for j in range(-2, 3)} - {(20, 0)}
        self.assertIsNone(f.route((0, 0), (20, 0)))


class Picking(unittest.TestCase):
    def setUp(self):
        self.f = Field(reach=100000, base=(0.0, 0.0))
        self.f.add_charted(square(5))

    def test_nearest_open_outward_chunk(self):
        here = centre((5, 0))
        c, path = explore.pick(self.f, here, set(), floor=0)
        self.assertEqual(c, (6, 0))
        self.assertEqual(path[0], (5, 0))

    def test_claims_keep_scouts_apart(self):
        here = centre((5, 0))
        taken = explore.claim_zone([(6, 0)])
        c, _ = explore.pick(self.f, here, taken, floor=0)
        self.assertGreater(max(abs(c[0] - 6), abs(c[1])), explore.SPACING)

    def test_never_inward(self):
        here = centre((5, 0))
        floor = math.dist(here, (0, 0)) - 96
        for _ in range(20):
            c, _ = explore.pick(self.f, here, set(), floor)
            self.assertGreaterEqual(math.dist(centre(c), (0, 0)), floor)
            self.f.add_charted([c])

    def test_danger_and_dead_chunks_are_never_goals(self):
        self.f.add_danger("n", *centre((6, 0)), 116, "nest")
        self.f.dead.add((0, 6))
        for _ in range(30):
            c, _ = explore.pick(self.f, centre((5, 0)), set(), 0)
            if c is None:
                break
            self.assertNotIn(c, self.f.blocked)
            self.assertNotEqual(c, (0, 6))
            self.f.frontier.discard(c)

    def test_orders_start_brave(self):
        orders = explore.walk_orders([(0, 0), (1, 0), (2, 0)])
        self.assertEqual(orders[0], {"type": "brave"})
        self.assertEqual([o["type"] for o in orders[1:]], ["walk"] * 2)
        self.assertEqual(len(explore.walk_orders([(0, 0)])), 2)


class Danger(unittest.TestCase):
    def test_grave_radius_grows_by_half_per_grave(self):
        graves = []
        radii = []
        for _ in range(6):
            r = explore.grave_radius((0, 0), graves)
            radii.append(r)
            graves.append([0, 0, r, 0])
        self.assertEqual(radii[:3], [100.0, 150.0, 225.0])
        self.assertEqual(radii[-1], explore.GRAVE_R_MAX)
        self.assertEqual(explore.grave_radius((1000, 0), graves), 100.0)

    def test_kill_zones_cluster(self):
        zones = explore.kill_zones([[0, 0, 100, 1], [50, 0, 150, 2], [900, 0, 100, 3]])
        self.assertEqual([z["deaths"] for z in zones], [2, 1])
        self.assertEqual(zones[0]["radius"], 150)

    def test_muster_points_move_out_of_danger(self):
        f = Field(reach=100000, base=(0.0, 0.0))
        f.add_charted(square(40))
        f.add_danger("n", 620, 0, 116, "nest")
        points = explore.muster_points(f, 620)
        self.assertEqual(len(points), explore.MUSTER_POINTS)
        for p in points:
            self.assertNotIn(explore.cell_of(p), f.blocked)
            self.assertGreaterEqual(math.dist(p, (0, 0)), 619)

    def test_provoked_needs_graves_near_the_base_and_losses(self):
        import time
        now = time.time()
        stamp = time.strftime("%H:%M:%S", time.localtime(now - 60))
        lines = [f"{stamp} sentinel: 2 lost entities stand again, 0 still missing"]
        state = {"muster": 620, "graves": [[500, 0, 100, now - 100]] * 3}
        self.assertIn("2 buildings", explore.provoked(state, now, lines))
        self.assertIsNone(explore.provoked(state, now, []))
        state["graves"] = [[3000, 0, 100, now - 100]] * 3
        self.assertIsNone(explore.provoked(state, now, lines))


class Health(unittest.TestCase):
    def run_windows(self, gov, ups, rt, alive, windows=1, waiting=0):
        events, tick, now = [], 0, 0.0
        gov.sample(tick, now, rt, alive, waiting)
        for _ in range(windows):
            now += 21
            tick += int(ups * 21)
            events.append(gov.sample(tick, now, rt, alive() if callable(alive) else alive, waiting))
        return events

    def test_doubles_while_healthy_and_full(self):
        g = Governor(64, 512)
        self.assertEqual(self.run_windows(g, 60, 0.01, 60), ["grow"])
        self.assertEqual(g.cap, 128)
        self.assertEqual(self.run_windows(g, 60, 0.01, 60), [None])   # not yet filled: no blind growth
        g2 = Governor(256, 512)
        self.run_windows(g2, 60, 0.01, 500, windows=1)
        self.assertEqual(g2.cap, 512)

    def test_halves_on_low_ups_or_slow_rcon(self):
        g = Governor(512, 512)
        self.assertEqual(self.run_windows(g, 55, 0.01, 400), ["throttle"])
        self.assertEqual(g.cap, 200)
        g = Governor(512, 512)
        self.assertEqual(self.run_windows(g, 60, 0.4, 300), ["throttle"])
        self.assertEqual(g.cap, 150)

    def test_slow_server_while_scanning_slows_the_scan_first(self):
        g = Governor(256, 512)
        g.sample(0, 0.0, 0.01, 200, 0, True)
        self.assertEqual(g.sample(int(55 * 21), 21.0, 0.01, 200, 0, True), "slow-scan")
        self.assertEqual(g.cap, 256)
        self.assertGreater(g.scan_pace, explore.SCAN_PACE)
        g.scan_pace = explore.SCAN_PACE_MAX   # the scan is as slow as it goes: now the scouts
        self.assertEqual(g.sample(int(55 * 42), 42.0, 0.01, 200, 0, True), "throttle")
        self.assertEqual(g.cap, 100)

    def test_holds_when_chunks_wait_for_generation(self):
        g = Governor(64, 512)
        self.assertEqual(self.run_windows(g, 60, 0.01, 60, waiting=200), [None])
        self.assertEqual(g.cap, 64)


class Sides(unittest.TestCase):
    def test_no_path_closes_one_side_only(self):
        f = Field(reach=10000)
        f.add_charted(square(3))
        goal = (4, 0)
        f.fail_side(goal, centre((3, 0)))               # from the west: lake
        self.assertTrue(f.walled_from(goal, centre((3, 0))))
        self.assertFalse(f.walled_from(goal, centre((4, -3))))   # from the north still open
        self.assertNotIn(goal, f.dead)
        f.fail_side(goal, centre((4, -3)))
        f.fail_side(goal, centre((4, 3)))
        self.assertIn(goal, f.dead)

    def test_nest_clearance_never_below_100(self):
        self.assertGreaterEqual(explore.NEST_R_MIN, 100)
        f = Field(reach=10000)
        f.add_charted(square(4))
        f.add_danger("n", 200.0, 16.0, explore.NEST_R, "nest")
        shut = explore.blocking(f, {"a": {"x": 200, "y": 16}, "b": {"x": -2000, "y": 0}})
        self.assertEqual(len(shut), 1)
        self.assertEqual((shut[0]["x"], shut[0]["y"]), (200, 16))


class Finds(unittest.TestCase):
    def row(self, x, amount, nest=300):
        return {"amount": amount, "x": x, "y": 0, "dist": abs(x), "bearing": "E", "nest": nest, "grave": None, "partial": False}

    def test_each_patch_announced_once_per_resource(self):
        tables = {"iron-ore": [self.row(1000, 3_000_000), self.row(1050, 2_000_000), self.row(500, 500_000)],
                  "copper-ore": [self.row(1000, 2_000_000)], "uranium-ore": [self.row(-800, 300_000)],
                  "stone": [self.row(0, 9_000_000)]}
        announced = [[5, 0]]   # an old iron entry at (500, 0)
        found = explore.new_finds(tables, announced)
        self.assertEqual(sorted(r for r, _ in found), ["copper-ore", "iron-ore", "uranium-ore"])
        self.assertEqual(explore.new_finds(tables, announced), [])
        self.assertEqual(explore.bearing_ja("NNW"), "北北西")

    def test_goal_needs_iron_copper_coal_uranium_oil(self):
        big = [self.row(i * 500, 2_000_000) for i in range(10)]
        tables = {"iron-ore": big, "copper-ore": big, "coal": big[:5]}
        self.assertFalse(explore.goal_all(tables, 10))
        tables["uranium-ore"] = [self.row(0, 200_000)]
        tables["crude-oil"] = [self.row(0, 50_000, nest=50)]
        self.assertFalse(explore.goal_all(tables, 10))   # the only oil field sits by a nest
        tables["crude-oil"].append(self.row(900, 50_000))
        self.assertTrue(explore.goal_all(tables, 10))


class Parsing(unittest.TestCase):
    def test_poll_reply(self):
        text = "t 1000\nw あやこ 10 -20 walk 3 \nw ゆうこ -5 7 - 0 walk: no path to 16,48\nc 3 -4\nn 3 -4 100 -120 2 5\ng 7"
        tick, workers, cells, nests, waiting = explore.parse_poll(text)
        self.assertEqual(tick, 1000)
        self.assertEqual(workers["あやこ"]["doing"], "walk")
        self.assertEqual(workers["ゆうこ"]["error"], "walk: no path to 16,48")
        self.assertEqual(cells, [(3, -4)])
        self.assertEqual(nests[0]["worms"], 5)
        self.assertEqual(waiting, 7)
        self.assertEqual(explore.parse_cleared(text + "\nx 5 -9\nx 1"), [(5, -9)])

    def test_goal_counts_only_patches_clear_of_nests(self):
        patches = [{"name": "iron-ore", "amount": 2_000_000, "cx": i * 500.0, "cy": 0.0, "dist": i * 500.0,
                    "bearing": "E", "nest_dist": 50 if i < 3 else 300, "partial": 0} for i in range(12)]
        counts, big, iron = explore.patch_summary(patches, graves=[[0, 0, 100, 0]])
        self.assertEqual(big["iron-ore"], 12)
        self.assertFalse(explore.goal_met(iron, 10))
        self.assertTrue(explore.goal_met(iron, 9))

    def test_names_are_given_names(self):
        for n in explore.pool()[:50]:
            self.assertRegex(n, r"^[ぁ-ゖ]{3}$")


if __name__ == "__main__":
    unittest.main()
