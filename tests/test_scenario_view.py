"""The scenario page (#58): a static HTML file, read only, with checks in words."""
import tempfile
import unittest
from pathlib import Path

from wanshape import cli, scenario, scenario_view
from wanshape.profiles import Direction, Profile

GOOD = Profile(name="good", up=Direction(delay="40ms", jitter="5ms"), down=Direction(delay="40ms"))
PROFILES = {"good": GOOD, "outage": Profile(name="outage", up=Direction(loss="100%"))}

SCENARIO = """
name = "call <drops> & comes back"
[[step]]
start = "0s"
duration = "60s"
profile = "good"
[[step]]
start = "90s"
duration = "5s"
profile = "outage"
"""


def page_for(text, profiles=PROFILES):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "s.toml"
        path.write_text(text, encoding="utf-8")
        sc = scenario.load(path)
    errors, notes = scenario.problems(sc, profiles)
    return scenario_view.render(sc, profiles, errors, notes)


class ScenarioPage(unittest.TestCase):
    def test_static_and_escaped(self):
        page = page_for(SCENARIO)
        self.assertNotIn("<script", page)
        self.assertNotIn("<link", page)
        self.assertIn("call &lt;drops&gt; &amp; comes back", page)
        self.assertNotIn("<drops>", page)

    def test_gap_is_said_in_words_and_shaping_comes_from_the_profile(self):
        page = page_for(SCENARIO)
        self.assertIn("Gap from 1 min to 1 min 30 s: no shaping", page)
        self.assertIn("delay 40ms", page)
        self.assertIn("loss 100%", page)

    def test_overlap_is_refused_in_words(self):
        page = page_for(SCENARIO.replace('start = "90s"', 'start = "30s"'))
        self.assertIn("Will not run: step 2 starts at 30 s, before step 1 ends at 1 min", page)

    def test_unknown_profile_is_shown(self):
        page = page_for(SCENARIO.replace('profile = "outage"', 'profile = "nope"'),
                        profiles={"good": GOOD})
        self.assertIn("unknown profile &#x27;nope&#x27;", page)
        self.assertIn("profile not found", page)

    def test_view_command_writes_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "s.toml"
            src.write_text(SCENARIO, encoding="utf-8")
            out = Path(tmp) / "page.html"
            code = cli.main(["view", str(src), "-o", str(out)])
            self.assertEqual(code, 0)
            self.assertTrue(out.read_text(encoding="utf-8").startswith("<!doctype html>"))


if __name__ == "__main__":
    unittest.main()
