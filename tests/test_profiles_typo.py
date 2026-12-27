"""A misspelled table in profiles.toml is reported, not silently ignored (#62)."""
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from wanshape.profiles import load_profiles

TYPO = '[profile.4g.up]\ndelay = "900ms"\n[profile.4g.down]\ndelay = "900ms"\n'


def user_profiles(text):
    with tempfile.TemporaryDirectory() as cfg:
        (Path(cfg) / "wanshape").mkdir()
        (Path(cfg) / "wanshape" / "profiles.toml").write_text(text)
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": cfg}), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            return load_profiles(), err.getvalue()


class ProfilesTypoTests(unittest.TestCase):
    def test_misspelled_table_is_named_and_the_built_in_is_kept(self):
        profiles, err = user_profiles(TYPO)
        self.assertIn("ignoring profile", err)
        self.assertIn("only table read here is [profiles]", err)
        self.assertIn("profile", err)
        self.assertIn("[profiles]", err)
        self.assertEqual(profiles["4g"].up.delay, "25ms")  # built-in value, as before

    def test_correct_table_gives_no_warning(self):
        profiles, err = user_profiles('[profiles.4g.up]\ndelay = "900ms"\n')
        self.assertEqual(err, "")
        self.assertEqual(profiles["4g"].up.delay, "900ms")

    def test_profiles_that_is_not_a_table_is_reported(self):
        profiles, err = user_profiles('profiles = "nope"\n')
        self.assertIn("[profiles] in", err)
        self.assertIn("must be a table", err)
        self.assertIn("3g", profiles)


if __name__ == "__main__":
    unittest.main()
