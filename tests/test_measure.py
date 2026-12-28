"""wanshape measure (#59): asked vs measured figures, verdict wording and a loopback probe."""

import socket
import threading
import time

from wanshape import measure
from wanshape.cli import main
from wanshape.profiles import Direction, Profile


def profile(up: Direction, down: Direction, name: str = "test") -> Profile:
    return Profile(name=name, up=up, down=down)


def test_asked_round_trip_adds_both_delays_and_combines_loss():
    a = measure.asked(profile(Direction(delay="10ms", loss="1%"), Direction(delay="15ms", loss="1%")))
    assert a.delay_ms == 25
    assert a.loss_pct == 1.99           # 1 - 0.99 * 0.99


def test_a_loss_model_is_not_compared_as_a_percentage():
    a = measure.asked(profile(Direction(delay="10ms", loss_model="gemodel 1% 25% 100% 0%"), Direction()))
    assert a.loss_pct is None


def test_summary_counts_lost_probes_and_the_median():
    m = measure.summarize(10, [10.0, 12.0, 11.0, 13.0, 50.0, 12.0, 11.0, 10.0, 14.0])
    assert m.loss_pct == 10.0
    assert m.median_ms == 12.0
    assert m.p95_ms == 50.0


def test_no_replies_give_no_median_and_full_loss():
    m = measure.summarize(5, [])
    assert m.median_ms is None and m.loss_pct == 100.0


def test_delay_verdict_is_in_words_within_and_outside_the_tolerance():
    assert measure.verdict_delay(25, 27.0) == "Within 5 ms"
    assert measure.verdict_delay(25, 60.0) == "35 ms over the asked delay"
    assert measure.verdict_delay(25, 10.0) == "15 ms under the asked delay"
    assert measure.verdict_delay(25, None) == "No reply to time"


def test_loss_verdict_names_the_limit():
    assert measure.verdict_loss(2.0, 3.0) == "Loss 3 % over the 2 % limit"
    assert measure.verdict_loss(2.0, 1.0) == "Loss 1 % within the 2 % limit"
    assert measure.verdict_loss(None, 4.0) == "Loss 4 % (loss model, not compared)"


def test_the_table_has_one_row_per_profile_with_the_verdict():
    rows = [["lossy", "50 ms", "2 %", "51.2 ms", "3 %", "Within 5 ms; Loss 3 % over the 2 % limit"]]
    text = measure.table(rows)
    assert text.splitlines()[0].startswith("step")
    assert "Loss 3 % over the 2 % limit" in text


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_probe_against_a_loopback_echo_loses_nothing():
    port = _free_port()
    stop = threading.Event()
    t = threading.Thread(target=measure.echo, args=("127.0.0.1", port, stop.is_set), daemon=True)
    t.start()
    # Wait until the echo is bound and answering, so the first probe is not lost to startup.
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and measure.probe("127.0.0.1", port, count=1, settle_s=0.1).median_ms is None:
        time.sleep(0.05)
    try:
        m = measure.probe("127.0.0.1", port, count=50, interval_s=0.005, settle_s=0.5)
    finally:
        stop.set()
        t.join(timeout=2)
    assert m.sent == 50
    assert m.loss_pct == 0.0
    assert m.median_ms is not None and m.median_ms < 50


def test_probe_with_nothing_listening_reports_loss_without_crashing():
    m = measure.probe("127.0.0.1", _free_port(), count=10, interval_s=0.001, settle_s=0.2)
    assert m.loss_pct == 100.0
    assert m.median_ms is None


def test_measure_rejects_a_target_without_a_port(capsys):
    assert main(["measure", "no-port-here", "lossy-sip"]) != 0
    assert "HOST:PORT" in capsys.readouterr().err


def test_measure_rejects_an_unknown_profile(capsys):
    assert main(["measure", "127.0.0.1:9", "no-such-profile"]) != 0
    assert "unknown profile" in capsys.readouterr().err
