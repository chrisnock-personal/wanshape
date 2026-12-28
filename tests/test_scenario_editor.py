"""Unit checks of the scenario editor page (#58): no network, safe embedded data, CLI option."""
import contextlib
import io
import json
import re
import tempfile
import unittest
from pathlib import Path

from wanshape import cli, scenario, scenario_editor
from wanshape.profiles import Direction, Profile

PROFILES = {"good": Profile(name="good", up=Direction(delay="40ms"), down=Direction(delay="40ms"))}
HOSTILE = '''name = "</script><img src=x onerror=alert(1)>"
[[step]]
start = "0s"
duration = "30s"
profile = "good"
'''


class EditorPage(unittest.TestCase):
    def test_page_has_no_network_loads_or_links_out(self):
        page = scenario_editor.render(None, PROFILES)
        self.assertNotRegex(page, r"(?i)(src|href)\s*=\s*[\"']?(https?:|//)")
        self.assertNotRegex(page, r"(?i)url\(\s*[\"']?https?:")
        self.assertNotIn("fetch(", page)
        self.assertNotIn("XMLHttpRequest", page)

    def test_hostile_name_cannot_end_the_data_script(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "h.toml"
            path.write_text(HOSTILE, encoding="utf-8")
            page = scenario_editor.render(scenario.load(path), PROFILES)
        self.assertNotIn("</script><img", page)
        match = re.search(
            r'<script type="application/json" id="wanshape-data">(.*?)</script>', page, re.S)
        self.assertIsNotNone(match)
        data = json.loads(match.group(1))
        self.assertEqual(data["name"], "</script><img src=x onerror=alert(1)>")

    def test_blank_page_starts_with_one_step(self):
        page = scenario_editor.render(None, PROFILES)
        data = json.loads(re.search(r'id="wanshape-data">(.*?)</script>', page, re.S).group(1))
        self.assertEqual(data["steps"], [{"start": "0s", "duration": "60s", "profile": "good"}])
        self.assertEqual(data["name"], "")


class ViewCommand(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_edit_without_a_scenario_writes_a_blank_page(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "edit.html"
            code, out, _ = self.run_cli("view", "--edit", "-o", str(target))
            self.assertEqual(code, 0)
            self.assertIn("wrote", out)
            self.assertIn("wanshape scenario editor", target.read_text(encoding="utf-8"))

    def test_read_only_view_still_needs_a_scenario(self):
        with tempfile.TemporaryDirectory() as d:
            code, _, err = self.run_cli("view", "-o", str(Path(d) / "x.html"))
            self.assertEqual(code, 1)
            self.assertIn("give a scenario file", err)


if __name__ == "__main__":
    unittest.main()
