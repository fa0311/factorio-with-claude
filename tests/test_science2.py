"""agent/science2.py: the purple and yellow templates keep the Bus rules, the fluid risers and
columns pair up within the game's reach, the link meets the two packs head-on at a T and feeds
every lab band. Offline: no runtime/, config/ or RCON."""
import unittest

from agent import science2 as s


class FakeWorld:
    def __init__(self):
        self.ore, self.solid, self.wild, self.water = {}, {}, set(), set()

    def buildable(self, x, y):
        return (x, y) not in self.solid


class Template(unittest.TestCase):
    def order(self, t):
        keys = list(t["raw"])
        for recipe, _, opt in t["rows"]:
            if recipe not in keys:
                keys.append(recipe)
        return {k: i for i, k in enumerate(keys)}

    def test_lanes_exist_before_use(self):
        for kind, t in s.TEMPLATES.items():
            made = set(t["raw"])
            for recipe, inputs, opt in t["rows"]:
                used = list(inputs.values()) + list(opt.get("feeder", {}).get("inputs", {}).values())
                for k in used:
                    self.assertIn(k, made, f"{kind}: {recipe} takes {k} before a lane carries it")
                made.add(recipe)
            self.assertEqual(t["rows"][-1][0], t["pack"], kind)

    def test_far_belt_lane_lies_beyond_the_near_one(self):
        # Bus rule: N1's lane west of N2's, S2's west of S1's (else the branch hits a splitter).
        for kind, t in s.TEMPLATES.items():
            at = self.order(t)
            for recipe, inputs, _ in t["rows"]:
                if "N1" in inputs and "N2" in inputs:
                    self.assertLess(at[inputs["N1"]], at[inputs["N2"]], f"{kind} {recipe}")
                if "S1" in inputs and "S2" in inputs:
                    self.assertLess(at[inputs["S2"]], at[inputs["S1"]], f"{kind} {recipe}")

    def test_fluid_rows_leave_the_north_port_free(self):
        # the port in front of the machine is the far north inserter's tile: no N2 belt there
        for kind, t in s.TEMPLATES.items():
            for recipe, inputs, opt in t["rows"]:
                if opt.get("fluid"):
                    self.assertNotIn("N2", inputs, f"{kind} {recipe}")
                    self.assertIn(opt["fluid"], s.FLUIDS)

    def test_four_belts_at_most(self):
        for kind, t in s.TEMPLATES.items():
            for recipe, inputs, opt in t["rows"]:
                self.assertLessEqual(len(inputs) + 1, 4, f"{kind} {recipe}")

    def test_items_of(self):
        self.assertEqual(s.items_of("copper-plate@b"), ["copper-plate"])
        self.assertEqual(s.items_of(s.BAT_STEEL), ["battery", "steel-plate"])


class Pipes:
    """Records what _column and _fluid_row lay."""

    def __init__(self):
        self.pipes, self.held = {}, set()

    def lay_pipe(self, t, fluid, item="pipe", dir="north"):
        assert t not in self.pipes, t
        self.pipes[t] = (item, dir)
        return True

    def line(self, a, b, fluid):
        step = 1 if b[0] >= a[0] else -1
        for x in range(a[0], b[0] + step, step):
            self.lay_pipe((x, a[1]), fluid)


class Fluids(unittest.TestCase):
    def pairs_ok(self, pipes):
        """Every pipe-to-ground facing south (entrance, going north) has a partner facing north
        within reach above it and nothing of ours between."""
        for (x, y), (item, d) in pipes.items():
            if item == "pipe-to-ground" and d == "south":
                for k in range(1, 11):
                    other = pipes.get((x, y - k))
                    if other:
                        self.assertEqual(other, ("pipe-to-ground", "north"), (x, y, k))
                        break
                else:
                    self.fail(f"no partner for {(x, y)}")

    def test_column_reaches_its_top(self):
        for top in (-1, -9, -10, -11, -37, -150):
            p = Pipes()
            s._column(p, 0, 0, top, "lubricant")
            ys = sorted(y for _, y in p.pipes)
            self.pairs_ok(p.pipes)
            self.assertEqual(ys[-1], 0)
            # the tile at the top is a plain pipe or the exit of a pair: the header joins it
            self.assertIn(p.pipes[(0, top)], [("pipe", "north"), ("pipe-to-ground", "north")])

    def test_fluid_row(self):
        p = Pipes()
        s._fluid_row(p, -30, 5, -100, "sulfuric-acid", -40, 0)
        self.pairs_ok(p.pipes)
        for i in range(5):
            x = -30 + 3 * i + 1
            self.assertEqual(p.pipes[(x, -98)], ("pipe-to-ground", "south"))   # in front of the port
            self.assertEqual(p.pipes[(x, -101)], ("pipe-to-ground", "north"))  # under N1, N2 (rows -99, -100)
            self.assertEqual(p.pipes[(x, -102)], ("pipe", "north"))            # the header
        self.assertEqual(p.pipes[(-40, -102)], ("pipe", "north"))
        self.assertNotIn((-30 + 3 * 4 + 2, -102), p.pipes)                       # ends at the last riser


class Link(unittest.TestCase):
    def test_t_and_bands(self):
        inlets = [(22, 89), (22, 101), (19, 113)]
        q = s.link({"purple": (0, 120), "yellow": (40, 60)}, inlets, name="test-science2-link", save=False,
                   world=FakeWorld(), reserve=[])
        self.assertEqual(q.problems, [])
        at = {(int(e["x"] - 0.5), int(e["y"] - 0.5)): e for e in q.entities if e["item"] != "splitter"}
        cx, yt = 17, 87
        self.assertEqual(at[(cx, yt)]["dir"], "south")
        self.assertEqual(at[(cx - 1, yt)]["dir"], "east")      # purple side-loads from the west
        self.assertEqual(at[(cx + 1, yt)]["dir"], "west")      # yellow from the east
        self.assertNotIn((cx, yt - 1), at)                     # nothing feeds the T from behind
        self.assertEqual(sum(e["item"] == "splitter" for e in q.entities), len(inlets) - 1)
        for ix, iy in inlets:
            self.assertEqual(at[(ix, iy)]["dir"], "east")


if __name__ == "__main__":
    unittest.main()
