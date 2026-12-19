"""agent/garrison.py: names, the log, the arithmetic, posts, the order of filling. No game, no files."""
import math
import unittest

from agent import garrison as g

FACTS = {
    "evo": 0.18, "run": 9.0,
    "smg": {"range": 18, "cooldown": 6},
    "bonus": {"dmg": 0.2, "speed": 0.3},
    "ammo": {"firearm-magazine": {"dmg": 5, "enabled": True}, "piercing-rounds-magazine": {"dmg": 8, "enabled": True}},
    "units": {"small-biter": {"hp": 15, "speed": 0.2}, "medium-biter": {"hp": 75, "phys": [4, 0.1], "speed": 0.24},
              "big-biter": {"hp": 375, "phys": [8, 0.1], "speed": 0.23}},
    "spawner": {"small-biter": [[0, 0.3], [0.6, 0]], "medium-biter": [[0.2, 0], [0.6, 0.3], [0.7, 0.1]],
                "big-biter": [[0.5, 0], [1, 0.4]]},
}


def square(ring, x0, y0, side, step=4):
    pts = []
    for i in range(0, side, step):
        pts += [(x0 + i, y0), (x0 + side, y0 + i), (x0 + side - i, y0 + side), (x0, y0 + side - i)]
    return [{"x": float(x), "y": float(y), "ring": ring} for x, y in pts]


class Names(unittest.TestCase):
    def test_given_names_only_and_no_collision(self):
        taken = g.other_names()
        mine = g.names(600, taken)
        self.assertEqual(len(mine), 600)
        self.assertEqual(len(set(mine)), 600)
        self.assertFalse(set(mine) & taken)
        for n in mine:
            self.assertRegex(n, r"^[ぁ-ゖ]+$")   # hiragana: no digits, no role words

    def test_skips_taken(self):
        first = g.names(3)
        self.assertNotIn(first[0], g.names(3, taken=[first[0]]))


class Log(unittest.TestCase):
    LINES = [
        "22:09:04 sentinel: gun-turret at -386,-422 under attack by small-biter (98% health left)",
        "22:09:04 sentinel: lost 1 gun-turret near -386,-422 to small-biter; rebuilding from defense-ring-out-m24-m23",
        "22:09:58 enemies near: 18 at -393,-494, 17 at -380,-486, 1 at -402,-405, 2 at 533,63",
        "22:10:28 sentinel: a worker died at -356,-405 (small-biter)",
        "22:10:30 sentinel: attack group of 54 set off from -436,-508",
        "garbage",
    ]

    def test_parse(self):
        ev = g.parse_lines(self.LINES)
        self.assertEqual([e["kind"] for e in ev], ["hit", "lost", "near", "near", "near", "near", "died", "group"])
        self.assertEqual((ev[1]["x"], ev[1]["y"], ev[1]["n"]), (-386, -422, 1))

    def test_pack_and_window(self):
        ev = g.parse_lines(self.LINES)
        self.assertEqual(g.pack_size(ev), 54)
        self.assertEqual(g.pack_size([e for e in ev if e["kind"] == "near"]), 35)   # 18 + 17 together
        now = 22 * 3600 + 30 * 60
        self.assertEqual(len(g.recent(ev, now, 3600)), len(ev))
        self.assertEqual(len(g.recent(ev, now + 2 * 3600, 3600)), 0)
        self.assertEqual(len(g.recent(ev, 10, 3600)), 0)   # after midnight


class Arithmetic(unittest.TestCase):
    def test_small_biters(self):
        a = g.arithmetic(FACTS, 54)
        self.assertAlmostEqual(a["rate"], 13.0)
        self.assertEqual(a["units"]["small-biter"]["bullets"], 3)
        self.assertAlmostEqual(a["approach"], 16 / 12)
        self.assertAlmostEqual(a["need"], 54 * 3 / (13 * 16 / 12))
        self.assertEqual(a["strong"], math.ceil(a["need"] * g.MARGIN))
        self.assertGreaterEqual(a["squad"] * g.OVERLAP, a["need"] * g.MARGIN)

    def test_medium_biters_need_piercing(self):
        fire = g.arithmetic(FACTS, 54, evo=0.3)
        pierce = g.arithmetic(FACTS, 54, evo=0.3, ammo="piercing-rounds-magazine")
        self.assertEqual(fire["units"]["medium-biter"]["bullets"], 42)     # (6 - 4) x 0.9 = 1.8 a bullet
        self.assertEqual(pierce["units"]["medium-biter"]["bullets"], 15)
        self.assertGreater(fire["squad"], 2 * pierce["squad"])
        self.assertGreater(fire["squad"], 4 * g.arithmetic(FACTS, 54)["squad"])   # the count follows the threat

    def test_mix(self):
        self.assertEqual(g.mix(FACTS["spawner"], 0.1), {"small-biter": 1.0})
        m = g.mix(FACTS["spawner"], 0.3)
        self.assertAlmostEqual(m["medium-biter"], 0.075 / 0.225)
        self.assertNotIn("big-biter", m)

    def test_kit(self):
        self.assertEqual(g.kit(FACTS)["iron"], 30 + 40 + 4 * g.MAGS)
        self.assertEqual(g.kit(FACTS, evo=0.25)["mags"], g.MAGS_MEDIUM)
        k = g.kit(FACTS, piercing=True)
        self.assertEqual((k["steel"], k["copper"]), (g.MAGS, 5 + 2 * g.MAGS))
        self.assertLess(g.low_mark(20), 20)


class Posts(unittest.TestCase):
    def setUp(self):
        self.arith = g.arithmetic(FACTS, 54)
        self.points = square(0, 0, 0, 200) + square(1, -400, -400, 80)
        self.centres = [(100, 100), (-360, -360)]
        # Turrets stand along the base's north side only.
        self.turrets = [(float(x), 0.0) for x in range(0, 201, 10)]

    def posts(self, events=(), nests=()):
        return g.make_posts([dict(p) for p in self.points], self.centres, self.turrets, list(events), self.arith, nests, near=120, run=90)

    def test_posts_only_where_no_turret_reaches_and_twice_covered(self):
        posts = self.posts()
        line = [p for p in posts if not p.get("reserve")]
        for p in self.points:
            covered = any(math.dist(t, (p["x"], p["y"])) <= g.TURRET_RANGE for t in self.turrets)
            near = sum(1 for q in line if q["ring"] == p["ring"] and math.dist((q["x"], q["y"]), (p["x"], p["y"])) <= g.REACH)
            if covered:
                continue
            self.assertGreaterEqual(near, g.OVERLAP, p)
        north = [q for q in line if q["ring"] == 0 and q["y"] == 0 and 30 < q["x"] < 170]
        self.assertEqual(north, [])   # the turrets hold that side

    def test_attacked_ring_first_and_entrance_is_strong(self):
        ev = [{"t": 0, "kind": "lost", "x": -400, "y": -360, "n": 4}, {"t": 0, "kind": "hit", "x": -400, "y": -362, "n": 1}]
        posts = self.posts(ev)
        self.assertEqual(posts[0]["ring"], 1)
        self.assertTrue(posts[0]["strong"])
        self.assertEqual(posts[0]["size"], self.arith["strong"])
        self.assertLess(math.dist((posts[0]["x"], posts[0]["y"]), (-400, -360)), 2 * g.REACH)
        calm = self.posts()
        self.assertEqual(calm[0]["ring"], 0)   # otherwise the base before the outposts

    def test_the_fresh_attack_comes_first(self):
        # An hour ago ring 1 lost a lot; ring 0 is losing a little right now.
        now = 23 * 3600
        ev = [{"t": now - 3000, "kind": "lost", "x": -400, "y": -360, "n": 10},
              {"t": now - 30, "kind": "lost", "x": 0, "y": 150, "n": 3}, {"t": now - 20, "kind": "lost", "x": 0, "y": 154, "n": 2}]
        posts = [dict(p) for p in self.points]
        out = g.make_posts(posts, self.centres, self.turrets, ev, self.arith, (), 120, 90, now_s=now)
        self.assertEqual(out[0]["ring"], 0)
        self.assertTrue(out[0]["strong"])
        self.assertLess(math.dist((out[0]["x"], out[0]["y"]), (0, 152)), 2 * g.REACH)
        self.assertAlmostEqual(g.age_weight({"t": now - g.FRESH}, now), 0.5)
        self.assertAlmostEqual(g.age_weight({"t": 86400 - 300}, 300), 0.5)   # across midnight

    def test_turret_covered_stretch_gets_posts_when_attacked(self):
        ev = [{"t": 0, "kind": "lost", "x": 100, "y": 0, "n": 2}]
        line = [p for p in self.posts(ev) if not p.get("reserve")]
        self.assertTrue([q for q in line if q["ring"] == 0 and q["y"] == 0 and 60 < q["x"] < 140])

    def test_stretch_facing_a_nest_is_dense(self):
        posts = self.posts(nests=[{"x": 100, "y": 400}])
        hot = [p for p in posts if p.get("hot")]
        self.assertTrue(hot)
        self.assertTrue(all(p["y"] == 200 for p in hot))   # the south side faces it
        self.assertTrue(all(p["size"] == self.arith["strong"] for p in hot))

    def test_reserve_stands_within_a_run(self):
        posts = self.posts()
        stands = {p["id"]: p for p in posts if p.get("reserve")}
        self.assertGreater(len([s for s in stands.values() if s["ring"] == 0]), 1)   # a 200-tile base needs several
        for p in posts:
            if not p.get("reserve"):
                r = stands[p["res"]]
                self.assertLessEqual(math.dist((p["x"], p["y"]), (r["x"], r["y"])), 90 + 1.5 * g.REACH)

    def test_extent_and_hot_nests(self):
        self.assertAlmostEqual(g.extent_of(self.points), math.hypot(600, 600))
        nests = [{"x": 0, "y": 0, "cloud_gap": 1, "distance": 900}, {"x": 0, "y": 0, "cloud_gap": 9, "distance": 100},
                 {"x": 0, "y": 0, "cloud_gap": 9, "distance": 900}]
        self.assertEqual(len(g.hot_nests(nests, 800)), 2)


class Filling(unittest.TestCase):
    def posts(self):
        return [{"id": "a", "ring": 0, "x": 0, "y": 0, "size": 30, "res": "r"}, {"id": "b", "ring": 0, "x": 20, "y": 0, "size": 30, "res": "r"},
                {"id": "r", "ring": 0, "x": 10, "y": 10, "size": 0, "reserve": True}]

    def test_every_post_before_any_full_squad_and_reserve_share(self):
        want = g.wanted(self.posts(), {})
        first = want[:16]
        self.assertEqual(first.count("a"), 6)
        self.assertEqual(first.count("b"), 6)
        self.assertEqual(want.count("a"), 30)
        line = len([w for w in want if w != "r"])
        self.assertAlmostEqual(want.count("r") / (line + want.count("r")), g.RESERVE, delta=0.02)
        self.assertEqual(g.force(self.posts()), 75)

    def test_entrance_under_attack_gets_three_packs_first(self):
        posts = self.posts()
        posts.insert(1, {"id": "c", "ring": 0, "x": 40, "y": 0, "size": 30, "res": "r"})
        posts[0]["strong"] = posts[2]["strong"] = True   # a and b are entrances under attack, c is not
        want = g.wanted(posts, {})
        line = [w for w in want if w != "r"]
        self.assertEqual(line[:12], ["a"] * 6 + ["b"] * 6)    # every entrance to 1x ...
        self.assertEqual(line[12:36].count("c"), 0)          # ... then to 3x, before the quiet post
        self.assertEqual(line[36:42], ["c"] * 6)

    def test_counts_and_bad_posts(self):
        posts = self.posts()
        posts[0]["bad"] = True
        want = g.wanted(posts, {"b": 29, "r": 20})
        self.assertEqual(want, ["b"])
        self.assertEqual(len(g.wanted(self.posts(), {}, limit=5)), 5)

    def test_scale(self):
        posts = g.scale(self.posts(), 300)
        self.assertGreaterEqual(g.force(posts), 300)

    def test_doubling(self):
        post = {"id": "a", "size": 6, "lost_at": [0, 100]}
        self.assertFalse(g.doubled(post, 200))
        post["lost_at"].append(300)
        self.assertTrue(g.doubled(post, 300))
        self.assertEqual((post["size"], post["doubled"], post["lost_at"]), (12, 1, []))
        post["lost_at"] = [0, 1, 2]
        self.assertFalse(g.doubled(post, 2 + g.LOSS_WINDOW + 1))   # old losses do not count

    def test_adopt_keeps_doubled_squads(self):
        old = [{"id": "0:0,0", "ring": 0, "x": 0, "y": 0, "size": 48, "doubled": 1, "lost": 3}]
        new = [{"id": "0:8,0", "ring": 0, "x": 8, "y": 0, "size": 24}, {"id": "0:90,0", "ring": 0, "x": 90, "y": 0, "size": 24}]
        self.assertEqual(g.adopt(old, new), {"0:0,0": "0:8,0"})
        self.assertEqual((new[0]["size"], new[0]["lost"], new[1]["size"]), (48, 3, 24))


class Focus(unittest.TestCase):
    def test_focus_post_and_pull(self):
        posts = [{"id": "3:238,286", "ring": 3, "x": 238, "y": 286, "size": 70, "strong": True},
                 {"id": "2:-400,-400", "ring": 2, "x": -400, "y": -400, "size": 70, "strong": True},
                 {"id": "r2:-390,-390", "ring": 2, "x": -390, "y": -390, "reserve": True, "size": 0},
                 {"id": "r3:220,287", "ring": 3, "x": 220, "y": 287, "reserve": True, "size": 0}]
        fp = g.focus_post({"x": 245, "y": 310, "size": 50}, posts)
        self.assertEqual((fp["ring"], fp["res"], fp["strong"]), (3, "r3:220,287", True))
        fighters = {"a": {"post": "3:238,286", "state": "hold", "at": [238, 286]},      # near: goes
                    "b": {"post": "2:-400,-400", "state": "hold", "at": [-400, -400]},  # holds an entrance far off: stays
                    "c": {"post": "r2:-390,-390", "state": "hold", "at": [-390, -390]},  # far reserve: goes
                    "d": {"post": "2:-400,-400", "state": "march", "at": [0, 0]},        # marching: goes
                    "e": {"post": "3:238,286", "state": "kit", "at": [0, 0]}}            # still crafting: stays
        self.assertEqual(g.pull(fighters, fp, 10, posts + [fp]), ["a", "d", "c"])
        self.assertEqual(g.pull(fighters, fp, 1, posts + [fp]), ["a"])


class Budget(unittest.TestCase):
    def test_share_of_income_capped_by_stock_over_the_floor(self):
        self.assertAlmostEqual(g.budget_step(0, 2500, 10000, 60, 0.4, 1200), 1000)
        self.assertAlmostEqual(g.budget_step(8000, 2500, 10000, 60, 0.4, 1200), 8800)
        self.assertAlmostEqual(g.budget_step(-500, 2500, 10000, 30, 0.4, 1200), 0)   # resupply went ahead of the budget
        self.assertAlmostEqual(g.budget_step(500, 2500, 1000, 60, 0.4, 1200), 0)    # below the builders' floor: nothing

    def test_share_rises_to_reach_the_goal_in_the_hour(self):
        self.assertAlmostEqual(g.share_for(1500, 400, 400, 230), g.SHARE)           # reached: the least share
        self.assertAlmostEqual(g.share_for(1500, 0, 400, 230), g.SHARE_MAX)        # 1533/min wanted: capped
        self.assertAlmostEqual(g.share_for(10000, 100, 400, 230), 300 * 230 / 60 / 10000 if 300 * 230 / 60 / 10000 > g.SHARE else g.SHARE)
        self.assertAlmostEqual(g.share_for(2000, 100, 400, 230), min(g.SHARE_MAX, max(g.SHARE, 300 * 230 / 60 / 2000)))


class Orders(unittest.TestCase):
    SITE = {"iron": {"chest": [450.5, -9.5], "stand": [449.5, -9.5]}, "copper": {"chest": [-32.5, -17.5], "stand": [-33, -15.5]},
            "steel": {"chest": [24.5, -40.5], "stand": [25.5, -40.5]}}

    def test_kit_orders(self):
        post = {"id": "2:-400,-400", "ring": 2, "x": -400.0, "y": -400.0}
        cmds = g.kit_orders(self.SITE, g.kit(FACTS), post, (-399.0, -401.0))
        kinds = [c["type"] for c in cmds]
        self.assertEqual(kinds[:4], ["walk", "take", "walk", "take"])
        self.assertLess(kinds.index("arm"), len(kinds) - 1 - kinds[::-1].index("walk"))   # armed before the march
        self.assertEqual(kinds[-g.HOLDS:], ["wait"] * g.HOLDS)
        self.assertEqual(sum(c["count"] for c in cmds if c["type"] == "take" and c["item"] == "iron-plate"), 150)
        self.assertIn({"type": "craft", "recipe": "firearm-magazine", "count": g.MAGS}, cmds)
        pierce = g.kit_orders(self.SITE, g.kit(FACTS, piercing=True), post, (0, 0))
        self.assertIn({"type": "craft", "recipe": "piercing-rounds-magazine", "count": g.MAGS}, pierce)

    def test_pick_site_takes_the_shortest_walk_and_keeps_the_floor(self):
        depots = {"copper": [{"chest": [0, 0], "stand": [0, 1], "n": 500}], "steel": [],
                  "iron": [{"chest": [400, 0], "stand": [400, 1], "n": 5000}, {"chest": [-50, 0], "stand": [-50, 1], "n": 320},
                           {"chest": [-60, 0], "stand": [-60, 1], "n": 200}]}
        k = g.kit(FACTS)
        post = {"x": -400, "y": -300}
        self.assertEqual(g.pick_site(depots, k, post)["iron"]["chest"], [-50, 0])
        self.assertEqual(g.pick_site(depots, k, post, bad={(-50, 0)})["iron"]["chest"], [400, 0])
        self.assertIsNone(g.pick_site(depots, g.kit(FACTS, piercing=True), post))   # no steel chest

    def test_spots_spread(self):
        post = {"x": 0.0, "y": 0.0}
        spots = {g.spot_of(post, i) for i in range(12)}
        self.assertEqual(len(spots), 12)
        self.assertTrue(all(math.hypot(*s) < 5 for s in spots))


if __name__ == "__main__":
    unittest.main()
