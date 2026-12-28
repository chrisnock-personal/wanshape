"""Real-browser check of the scenario page (#58) at desktop and phone widths.

Needs Playwright with a Chromium build. The unit job has no Playwright, so this module skips
there; the browser CI job installs it and runs this file, where a missing browser fails.
Set CHROMIUM to a chromium binary to use one that is already installed.
"""
import os
import tempfile
import unittest
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # the unit job runs without Playwright
    sync_playwright = None

from wanshape import scenario, scenario_view
from wanshape.profiles import Direction, Profile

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


def build_page(directory, text=SCENARIO, name="page.html"):
    path = Path(directory) / "s.toml"
    path.write_text(text, encoding="utf-8")
    sc = scenario.load(path)
    errors, notes = scenario.problems(sc, PROFILES)
    out = Path(directory) / name
    out.write_text(scenario_view.render(sc, PROFILES, errors, notes), encoding="utf-8")
    return out


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class ScenarioPageBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.page = build_page(cls._tmp.name)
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

    def _shot(self, name):
        return os.path.join(os.environ.get("SHOTS_DIR", self._tmp.name), name)

    def _open(self, width):
        page = self.browser.new_page(viewport={"width": width, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(self.page.as_uri())
        return page, errors

    def _check_common(self, page, errors, width):
        self.assertEqual(errors, [], f"page errors at {width}px")
        self.assertLessEqual(
            page.evaluate("document.documentElement.scrollWidth"),
            page.evaluate("document.documentElement.clientWidth"),
            f"sideways scroll at {width}px",
        )
        self.assertGreaterEqual(page.locator(".timeline .seg").count(), 2)
        self.assertEqual(page.locator(".timeline .gap").count(), 1)
        self.assertIn("Gap from 1 min to 1 min 30 s: no shaping", page.inner_text("body"))
        self.assertIn("Read-only view", page.inner_text("body"))
        self.assertEqual(page.locator("script").count(), 0)

    def test_desktop_1280_shows_table_and_timeline(self):
        page, errors = self._open(1280)
        try:
            self._check_common(page, errors, 1280)
            self.assertTrue(page.locator(".tbl").is_visible())
            self.assertFalse(page.locator(".phone-rows").is_visible())
            page.screenshot(path=self._shot("view-1280.png"), full_page=True)
        finally:
            page.close()

    def test_phone_390_shows_rows_and_fits(self):
        page, errors = self._open(390)
        try:
            self._check_common(page, errors, 390)
            self.assertFalse(page.locator(".tbl").is_visible())
            self.assertTrue(page.locator(".phone-rows").is_visible())
            page.screenshot(path=self._shot("view-390.png"), full_page=True)
        finally:
            page.close()


    def test_phone_360_shows_rows_and_fits(self):
        page, errors = self._open(360)
        try:
            self._check_common(page, errors, 360)
            self.assertFalse(page.locator(".tbl").is_visible())
            self.assertTrue(page.locator(".phone-rows").is_visible())
        finally:
            page.close()

    def test_problem_page_shows_the_error_and_fits_each_width(self):
        # A step with an unknown profile: the page shows "Will not run" and must still fit.
        bad = SCENARIO.replace('profile = "outage"', 'profile = "missing"')
        bad_page = build_page(self._tmp.name, text=bad, name="problem.html").as_uri()
        for width in (360, 390, 1280):
            with self.subTest(width=width):
                page = self.browser.new_page(viewport={"width": width, "height": 900})
                errors = []
                page.on("pageerror", lambda e, errs=errors: errs.append(str(e)))
                try:
                    page.goto(bad_page)
                    self.assertEqual(errors, [], f"page errors at {width}px")
                    self.assertTrue(page.locator(".msg.bad").first.is_visible())
                    self.assertIn("Will not run", page.inner_text("body"))
                    self.assertIn("Read-only view", page.inner_text("body"))
                    self.assertLessEqual(
                        page.evaluate("document.documentElement.scrollWidth"),
                        page.evaluate("document.documentElement.clientWidth"),
                        f"sideways scroll at {width}px",
                    )
                finally:
                    page.close()


if __name__ == "__main__":
    unittest.main()
