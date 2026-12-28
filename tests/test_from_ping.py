import io
import os
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from wanshape import cli
from wanshape.from_ping import MIN_SAMPLES, parse, to_profile
from wanshape.profiles import _profile_from

SAMPLE = """PING 192.0.2.10 (192.0.2.10) 56(84) bytes of data.
64 bytes from 192.0.2.10: icmp_seq=1 ttl=64 time=20.1 ms
64 bytes from 192.0.2.10: icmp_seq=2 ttl=64 time=22.4 ms
64 bytes from 192.0.2.10: icmp_seq=4 ttl=64 time=25.0 ms
64 bytes from 192.0.2.10: icmp_seq=5 ttl=64 time=21.0 ms
64 bytes from 192.0.2.10: icmp_seq=5 ttl=64 time=21.0 ms (DUP!)
64 bytes from 192.0.2.10: icmp_seq=6 ttl=64 time=40.2 ms
--- 192.0.2.10 ping statistics ---
6 packets transmitted, 5 received, DUP: 1, 16.6667% packet loss, time 5004ms
"""


class ParseTests(unittest.TestCase):
    def test_counts_replies_and_ignores_duplicates(self):
        stats = parse(SAMPLE)
        self.assertEqual(stats.received, 5)
        self.assertEqual(stats.sent, 6)

    def test_loss_from_sent_and_received(self):
        self.assertAlmostEqual(parse(SAMPLE).round_trip_loss(), 1 / 6)

    def test_no_replies_is_an_error(self):
        with self.assertRaises(ValueError):
            parse("PING x\n--- x ping statistics ---\n")


class ProfileTextTests(unittest.TestCase):
    def test_delay_is_half_the_median_and_loss_is_one_way(self):
        toml, _ = to_profile(parse(SAMPLE), "lab-test")
        self.assertIn('delay = "11.20ms"', toml)  # median 22.4 ms, halved
        self.assertIn('loss = "8.71%"', toml)     # 1 - sqrt(1 - 1/6)

    def test_warns_on_few_samples_and_halving(self):
        _, warnings = to_profile(parse(SAMPLE), "lab-test")
        self.assertTrue(any(str(MIN_SAMPLES) in w for w in warnings))
        self.assertTrue(any("halved" in w for w in warnings))

    def test_generated_block_loads_as_a_valid_profile(self):
        toml, _ = to_profile(parse(SAMPLE), "lab-test")
        profile = _profile_from("lab-test", tomllib.loads(toml)["profiles"]["lab-test"])
        profile.validate()


class CliTests(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_prints_toml_and_saves_nothing_by_default(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            src = Path(tmp) / "ping.txt"
            src.write_text(SAMPLE)
            code, out, _ = self.run_cli(
                "profile", "from-ping", str(src), "--name", "lab-test")
            self.assertEqual(code, 0)
            self.assertIn("[profiles.lab-test]", out)
            self.assertFalse((Path(tmp) / "wanshape" / "profiles.toml").exists())

    def test_save_appends_and_refuses_to_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
            src = Path(tmp) / "ping.txt"
            src.write_text(SAMPLE)
            argv = ("profile", "from-ping", str(src), "--name", "lab-test", "--save")
            code, _, _ = self.run_cli(*argv)
            self.assertEqual(code, 0)
            saved = (Path(tmp) / "wanshape" / "profiles.toml").read_text()
            self.assertIn("[profiles.lab-test.up]", saved)
            code, _, err = self.run_cli(*argv)
            self.assertNotEqual(code, 0)
            self.assertIn("already exists", err)

    def test_rejects_bad_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "ping.txt"
            src.write_text(SAMPLE)
            code, _, err = self.run_cli("profile", "from-ping", str(src), "--name", "bad name")
            self.assertNotEqual(code, 0)
            self.assertIn("invalid profile name", err)

    def test_rejects_dotted_name(self):
        # A dot would write [profiles.a.b], which TOML reads as nested tables.
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "ping.txt"
            src.write_text(SAMPLE)
            code, _, err = self.run_cli("profile", "from-ping", str(src), "--name", "lab.one")
            self.assertNotEqual(code, 0)
            self.assertIn("invalid profile name", err)
            self.assertNotIn("Traceback", err)


if __name__ == "__main__":
    unittest.main()
