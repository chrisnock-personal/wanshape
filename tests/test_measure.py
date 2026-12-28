"""wanshape measure (#59): asked vs measured figures, verdict wording and a loopback probe.

Written as unittest so the CI unit job (which does not install pytest) runs them.
"""

import contextlib
import io
import socket
import threading
import time
import unittest
from unittest import mock

from wanshape import measure
from wanshape.cli import main
from wanshape.profiles import Direction, Profile


def profile(up: Direction, down: Direction, name: str = "test") -> Profile:
    return Profile(name=name, up=up, down=down)


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _run(argv: list[str]) -> tuple[int, str]:
    err = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
        code = main(argv)
    return code, err.getvalue()


class AskedTests(unittest.TestCase):
    def test_asked_round_trip_adds_both_delays_and_combines_loss(self):
        a = measure.asked(profile(Direction(delay="10ms", loss="1%"),
                                  Direction(delay="15ms", loss="1%")))
        self.assertEqual(a.delay_ms, 25)
        self.assertEqual(a.loss_pct, 1.99)  # 1 - 0.99 * 0.99

    def test_a_loss_model_is_not_compared_as_a_percentage(self):
        a = measure.asked(profile(Direction(delay="10ms", loss_model="gemodel 1% 25% 100% 0%"),
                                  Direction()))
        self.assertIsNone(a.loss_pct)


class SummaryAndVerdictTests(unittest.TestCase):
    def test_summary_counts_lost_probes_and_the_median(self):
        m = measure.summarize(10, [10.0, 12.0, 11.0, 13.0, 50.0, 12.0, 11.0, 10.0, 14.0])
        self.assertEqual(m.loss_pct, 10.0)
        self.assertEqual(m.median_ms, 12.0)
        self.assertEqual(m.p95_ms, 50.0)

    def test_no_replies_give_no_median_and_full_loss(self):
        m = measure.summarize(5, [])
        self.assertIsNone(m.median_ms)
        self.assertEqual(m.loss_pct, 100.0)

    def test_delay_verdict_is_in_words_within_and_outside_the_tolerance(self):
        self.assertEqual(measure.verdict_delay(25, 27.0), "Within 5 ms")
        self.assertEqual(measure.verdict_delay(25, 60.0), "35 ms over the asked delay")
        self.assertEqual(measure.verdict_delay(25, 10.0), "15 ms under the asked delay")
        self.assertEqual(measure.verdict_delay(25, None), "No reply to time")

    def test_loss_verdict_names_the_limit(self):
        self.assertEqual(measure.verdict_loss(2.0, 3.0), "Loss 3 % over the 2 % limit")
        self.assertEqual(measure.verdict_loss(2.0, 1.0), "Loss 1 % within the 2 % limit")
        self.assertEqual(measure.verdict_loss(None, 4.0), "Loss 4 % (loss model, not compared)")

    def test_a_loss_at_the_asked_rate_is_not_over_because_of_sampling_noise(self):
        # 1 % asked, 500 datagrams: a path that really loses 1 % can read about 1.9 % by chance.
        self.assertEqual(measure.verdict_loss(1.0, 1.9, sent=500),
                         "Loss 1.9 % within the 1 % limit")
        self.assertGreater(measure.loss_margin_pct(1.0, 500), 1.0)

    def test_a_loss_well_above_the_sampling_noise_is_still_over(self):
        self.assertEqual(measure.verdict_loss(1.0, 3.0, sent=500),
                         "Loss 3 % over the 1 % limit")

    def test_no_asked_loss_means_no_margin(self):
        self.assertEqual(measure.loss_margin_pct(0.0, 500), 0.0)
        self.assertEqual(measure.verdict_loss(0.0, 0.2, sent=500),
                         "Loss 0.2 % over the 0 % limit")

    def test_the_margin_shrinks_with_more_datagrams(self):
        self.assertLess(measure.loss_margin_pct(1.0, 5000), measure.loss_margin_pct(1.0, 500))

    def test_the_table_has_one_row_per_profile_with_the_verdict(self):
        rows = [["lossy", "50 ms", "2 %", "51.2 ms", "3 %",
                 "Within 5 ms; Loss 3 % over the 2 % limit"]]
        text = measure.table(rows)
        self.assertTrue(text.splitlines()[0].startswith("step"))
        self.assertIn("Loss 3 % over the 2 % limit", text)


class ProbeTests(unittest.TestCase):
    def test_probe_against_a_loopback_echo_loses_nothing(self):
        port = _free_port()
        stop = threading.Event()
        t = threading.Thread(target=measure.echo, args=("127.0.0.1", port, stop.is_set),
                             daemon=True)
        t.start()
        # Wait until the echo is bound and answering, so the first probe is not lost to startup.
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and \
                measure.probe("127.0.0.1", port, count=1, settle_s=0.1).median_ms is None:
            time.sleep(0.05)
        try:
            m = measure.probe("127.0.0.1", port, count=50, interval_s=0.005, settle_s=0.5)
        finally:
            stop.set()
            t.join(timeout=2)
        self.assertEqual(m.sent, 50)
        self.assertEqual(m.loss_pct, 0.0)
        self.assertIsNotNone(m.median_ms)
        self.assertLess(m.median_ms, 50)

    def test_probe_with_nothing_listening_reports_loss_without_crashing(self):
        m = measure.probe("127.0.0.1", _free_port(), count=10, interval_s=0.001, settle_s=0.2)
        self.assertEqual(m.loss_pct, 100.0)
        self.assertIsNone(m.median_ms)


class MeasureCommandTests(unittest.TestCase):
    def test_measure_rejects_a_target_without_a_port(self):
        code, err = _run(["measure", "no-port-here", "lossy-sip"])
        self.assertNotEqual(code, 0)
        self.assertIn("HOST:PORT", err)

    def test_measure_rejects_an_unknown_profile(self):
        code, err = _run(["measure", "127.0.0.1:9", "no-such-profile"])
        self.assertNotEqual(code, 0)
        self.assertIn("unknown profile", err)

    def test_measure_rejects_a_port_above_65535(self):
        code, err = _run(["measure", "127.0.0.1:70000", "lossy-sip"])
        self.assertNotEqual(code, 0)
        self.assertIn("1 to 65535", err)

    def test_measure_rejects_a_zero_count(self):
        code, err = _run(["measure", "127.0.0.1:9", "lossy-sip", "--count", "0"])
        self.assertNotEqual(code, 0)
        self.assertIn("--count must be at least 1", err)

    def test_measure_rejects_a_negative_interval(self):
        code, err = _run(["measure", "127.0.0.1:9", "lossy-sip", "--interval-ms", "-5"])
        self.assertNotEqual(code, 0)
        self.assertIn("--interval-ms must be more than 0", err)

    def test_measure_reports_a_host_that_does_not_resolve(self):
        def no_such_host(*args, **kwargs):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

        with mock.patch.object(socket, "getaddrinfo", side_effect=no_such_host):
            code, err = _run(["measure", "no-such-host.example:9", "lossy-sip"])
        self.assertNotEqual(code, 0)
        self.assertIn("cannot resolve", err)
        self.assertNotIn("Traceback", err)


if __name__ == "__main__":
    unittest.main()
