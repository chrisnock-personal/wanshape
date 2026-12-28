"""Real-browser checks of the scenario editor (#58) at desktop and phone widths.

Needs Playwright with a Chromium build; the unit job has no Playwright, so this module skips there.
Set CHROMIUM to a chromium binary to use one that is already installed. The page is checked with
stubbed profiles and invented scenario data only.
"""
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # the unit job runs without Playwright
    sync_playwright = None

from wanshape import scenario, scenario_editor
from wanshape.profiles import Direction, Profile, load_profiles

ROOT = Path(__file__).resolve().parents[1]

PROFILES = {
    "good": Profile(name="good", up=Direction(delay="40ms"), down=Direction(delay="40ms")),
    "outage": Profile(name="outage", up=Direction(loss="100%")),
}
SCENARIO = """
name = "call with a gap"
[[step]]
start = "0s"
duration = "60s"
profile = "good"
[[step]]
start = "90s"
duration = "5s"
profile = "outage"
"""
SAVE_SCENARIO = """
name = "commute"
[[step]]
start = "0s"
duration = "60s"
profile = "office"
[[step]]
start = "90s"
duration = "5s"
profile = "4g"
"""
HOSTILE = '''name = "<img src=x onerror=alert(1)></script>"
[[step]]
start = "0s"
duration = "30s"
profile = "<b>bad</b>"
'''


def build_page(directory, scenario_text=None, profiles=PROFILES):
    sc = None
    if scenario_text is not None:
        path = Path(directory) / "s.toml"
        path.write_text(scenario_text, encoding="utf-8")
        sc = scenario.load(path)
    out = Path(directory) / "editor.html"
    out.write_text(scenario_editor.render(sc, profiles), encoding="utf-8")
    return out


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class ScenarioEditorBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.page = build_page(cls._tmp.name, SCENARIO)
        cls.hostile = Path(cls._tmp.name) / "hostile.toml"
        cls.hostile.write_text(HOSTILE, encoding="utf-8")
        cls._pw = sync_playwright().start()
        launch = {"headless": True}
        if os.environ.get("CHROMIUM"):
            launch["executable_path"] = os.environ["CHROMIUM"]
        cls.browser = cls._pw.chromium.launch(**launch)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._pw.stop()
        cls._tmp.cleanup()

    def _open(self, width, path=None):
        page = self.browser.new_page(viewport={"width": width, "height": 900}, accept_downloads=True)
        errors, requests = [], []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("request", lambda r: requests.append(r.url))
        page.goto((path or self.page).as_uri())
        page.wait_for_selector("#steps .row")
        return page, errors, requests

    def _checks_text(self, page):
        return page.inner_text("#checks")

    def _check_common(self, page, errors, requests):
        self.assertEqual(errors, [], "page raised errors")
        for url in requests:
            self.assertTrue(url.startswith("file:"), f"page loaded {url}")
        self.assertLessEqual(
            page.evaluate("document.documentElement.scrollWidth"),
            page.evaluate("window.innerWidth") + 1, "page scrolls sideways")

    def test_renders_both_widths_with_no_network_and_no_sideways_scroll(self):
        for width in (1100, 390):
            with self.subTest(width=width):
                page, errors, requests = self._open(width)
                self.assertEqual(page.locator("#steps .row").count(), 2)
                self.assertIn("No overlaps and no unknown profiles", self._checks_text(page))
                self.assertIn("gap from 1 min to 1 min 30 s: no shaping", self._checks_text(page))
                page.screenshot(path=os.path.join(self._tmp.name, f"editor-{width}.png"), full_page=True)
                self._check_common(page, errors, requests)
                page.close()

    def test_live_overlap_and_gap_checks_follow_edits(self):
        page, errors, requests = self._open(1100)
        page.get_by_label("Step 2 starts at").fill("30s")
        self.assertIn("step 2 starts at 30 s, before step 1 ends at 1 min", self._checks_text(page))
        self.assertTrue(page.locator("button#save").is_disabled())
        page.get_by_label("Step 2 starts at").fill("120s")
        self.assertIn("gap from 1 min to 2 min: no shaping", self._checks_text(page))
        self.assertFalse(page.locator("button#save").is_disabled())
        self._check_common(page, errors, requests)
        page.close()

    def test_add_and_remove_steps(self):
        page, errors, requests = self._open(390)
        page.click("#add")
        self.assertEqual(page.locator("#steps .row").count(), 3)
        self.assertEqual(page.get_by_label("Step 3 starts at").input_value(), "95")
        page.click("[aria-label='Remove step 3']")
        self.assertEqual(page.locator("#steps .row").count(), 2)
        self._check_common(page, errors, requests)
        page.close()

    def test_opened_file_with_hostile_text_is_shown_as_text(self):
        page, errors, requests = self._open(1100)
        page.set_input_files("#open", str(self.hostile))
        page.wait_for_function("document.querySelectorAll('#steps .row').length === 1")
        self.assertEqual(page.evaluate("document.querySelectorAll('img').length"), 0)
        self.assertEqual(page.input_value("#name"), "<img src=x onerror=alert(1)></script>")
        self.assertIn("unknown profile '<b>bad</b>'", self._checks_text(page))
        self.assertTrue(page.locator("button#save").is_disabled())
        self._check_common(page, errors, requests)
        page.close()

    def test_blocked_save_makes_no_download(self):
        page, errors, requests = self._open(1100)
        page.get_by_label("Step 2 starts at").fill("30s")
        downloads = []
        page.on("download", lambda d: downloads.append(d))
        page.evaluate("document.getElementById('save').disabled = false")
        page.click("#save")
        page.wait_for_timeout(300)
        self.assertEqual(downloads, [])
        self.assertIn("Will not save yet", self._checks_text(page))
        page.close()

    def test_save_then_play_dry_run_accepts_the_file(self):
        # play checks profile names against the real built-in and user profiles, so use those here.
        built_in_page = build_page(self._tmp.name, SAVE_SCENARIO, profiles=load_profiles())
        for width in (1100, 390):
            with self.subTest(width=width):
                page, errors, requests = self._open(width, built_in_page)
                page.get_by_label("Step 2 starts at").fill("120s")
                page.get_by_label("Step 2 lasts").fill("10s")
                page.get_by_label("Scenario name").fill("Commute: \"A\" \\ B")
                with page.expect_download() as info:
                    page.click("#save")
                saved = Path(self._tmp.name) / f"saved-{width}.toml"
                info.value.save_as(str(saved))
                data = tomllib.loads(saved.read_text(encoding="utf-8"))
                self.assertEqual(data["name"], 'Commute: "A" \\ B')
                self.assertEqual([s["profile"] for s in data["step"]], ["office", "4g"])
                self.assertEqual(scenario.load(saved).name, 'Commute: "A" \\ B')
                env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
                result = subprocess.run(
                    [sys.executable, str(ROOT / "bin" / "wanshape"), "play", str(saved), "my-container", "--dry-run"],
                    capture_output=True, text=True, env=env, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self._check_common(page, errors, requests)
                page.close()


if __name__ == "__main__":
    unittest.main()
