import unittest

from agent import retire


def graph():
    return {
        "plans": {
            "oil-east": {},
            "oil-water": {},
            "oil-refinery": {"needs": ["oil-east"], "tech": ["oil-processing"], "gives": {}},
            "oil-chemistry": {"needs": ["oil-refinery", "oil-water"], "gives": {"plastic-bar": 60}},
            "oil-advanced": {"needs": ["oil-chemistry"], "gives": {}},
            "blue-circuit": {"needs": ["oil-chemistry", "mine"]},
            "mine": {},
            "pack": {"needs": ["blue-circuit"]},
            "lab": {"needs": ["pack"]},
            "guard": {"gives": {"covers": ["pack", "mine"]}},
        },
        "budget": {"builder_supply": ["mine", "pack"]},
    }


class Retire(unittest.TestCase):
    def test_replacer_takes_over_needs_and_gives(self):
        g, pins = graph(), {"first": ["pack"], "hold": [], "after": {"mine": ["pack"], "pack": ["lab"]}}
        retire.apply(g, pins, ["oil-refinery", "oil-chemistry", "pack"], log=lambda *_: None,
                     replaced={"oil-refinery": "oil-advanced", "oil-chemistry": "oil-advanced"})
        p = g["plans"]
        self.assertNotIn("oil-chemistry", p)
        self.assertEqual(sorted(p["oil-advanced"]["needs"]), ["oil-east", "oil-water"])
        self.assertEqual(p["oil-advanced"]["gives"]["plastic-bar"], 60)
        self.assertIn("oil-processing", p["oil-advanced"]["tech"])
        self.assertEqual(p["blue-circuit"]["needs"], ["oil-advanced", "mine"])
        # a need on a retired plan with no replacer becomes that plan's own needs
        self.assertEqual(p["lab"]["needs"], ["blue-circuit"])
        self.assertEqual(p["guard"]["gives"]["covers"], ["mine"])
        self.assertEqual(g["budget"]["builder_supply"], ["mine"])
        self.assertEqual(pins["first"], [])
        self.assertEqual(pins["after"], {"mine": []})

    def test_kept_kinds_are_refused(self):
        self.assertEqual(retire.refused(["power-2", "defense-1-ne", "factory", "returns-3"]),
                         ["power-2", "defense-1-ne", "returns-3"])
        self.assertEqual(retire.refused(["power-2"], force=True), [])


if __name__ == "__main__":
    unittest.main()
