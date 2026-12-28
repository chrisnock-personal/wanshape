import io
import os
import struct
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from wanshape import cli
from wanshape.from_capture import CaptureError, clock_rate, measure, rtp_streams, to_profile
from wanshape.profiles import _profile_from


def rtp(seq, ts, ssrc=0x1234, pt=0):
    return struct.pack("!BBHII", 0x80, pt, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc) + b"\x55" * 20


def ethernet(payload, sport=40000, dport=40002, vlan=False):
    udp = struct.pack("!HHHH", sport, dport, 8 + len(payload), 0) + payload
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0,
                     bytes([192, 0, 2, 1]), bytes([192, 0, 2, 2])) + udp
    tag = b"\x81\x00\x00\x05" if vlan else b""
    return b"\0" * 12 + tag + b"\x08\x00" + ip


def pcap(frames, link=1):
    out = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 65535, link)
    for at, frame in frames:
        out += struct.pack("<IIII", int(at), round((at % 1) * 1e6), len(frame), len(frame))
        out += frame
    return out


def block(kind, body):
    body += b"\0" * (-len(body) % 4)
    return struct.pack("<II", kind, len(body) + 12) + body + struct.pack("<I", len(body) + 12)


def pcapng(frames):
    out = block(0x0A0D0D0A, struct.pack("<IHHq", 0x1A2B3C4D, 1, 0, -1))
    # Ethernet, with nanosecond timestamps (if_tsresol = 9).
    out += block(1, struct.pack("<HHIHHB3xI", 1, 0, 65535, 9, 1, 9, 0))
    for at, frame in frames:
        ticks = round(at * 1e9)
        out += block(6, struct.pack("<IIIII", 0, ticks >> 32, ticks & 0xFFFFFFFF,
                                    len(frame), len(frame)) + frame)
    return out


def call(count=500, lose=(), late=lambda i: 0.0, seq0=100, ts0=1000, **frame):
    """20 ms G.711 packets; packet i arrives `late(i)` seconds behind schedule."""
    return [(1000 + i * 0.02 + late(i), ethernet(rtp(seq0 + i, ts0 + i * 160), **frame))
            for i in range(count) if i not in lose]


def only_stream(data):
    (stream,) = rtp_streams(io.BytesIO(data))
    return stream


class ReadTests(unittest.TestCase):
    def test_pcap_and_pcapng_give_the_same_stream(self):
        frames = call(50)
        for data in (pcap(frames), pcapng(frames)):
            stream = only_stream(data)
            self.assertEqual(stream.key, ("192.0.2.1", 40000, "192.0.2.2", 40002, 0x1234))
            self.assertEqual(len(stream.packets), 50)
            self.assertAlmostEqual(stream.packets[-1][0] - stream.packets[0][0], 0.98, 3)

    def test_vlan_tags_and_a_cut_off_last_packet(self):
        data = pcap(call(30, vlan=True))[:-7]
        self.assertEqual(len(only_stream(data).packets), 29)

    def test_rtcp_and_other_udp_are_not_streams(self):
        rtcp = struct.pack("!BBHII", 0x80, 200, 6, 0, 0) + b"\0" * 16
        data = pcap([(i, ethernet(rtcp)) for i in range(20)]
                    + [(i, ethernet(b"plain text datagram")) for i in range(20)])
        self.assertEqual(rtp_streams(io.BytesIO(data)), [])

    def test_not_a_capture(self):
        with self.assertRaises(CaptureError):
            rtp_streams(io.BytesIO(b"hello, world"))

    def test_sequence_and_timestamp_wrap_are_not_loss(self):
        stats = measure(only_stream(pcap(call(200, seq0=65500, ts0=2**32 - 800))), 8000)
        self.assertEqual((stats.received, stats.expected, stats.lost), (200, 200, 0))
        self.assertLess(stats.jitter_ms, 0.01)


class MeasureTests(unittest.TestCase):
    def test_single_losses_stay_a_plain_percentage(self):
        stats = measure(only_stream(pcap(call(500, lose={50, 150, 250, 350, 450}))), 8000)
        self.assertEqual((stats.lost, stats.bursts, stats.bursty), (5, 5, False))
        toml, _ = to_profile(stats, "x", "up", 40)
        self.assertIn('loss = "1.00%"', toml)
        self.assertNotIn("loss_model", toml)

    def test_bursts_are_kept_as_a_burst_model(self):
        lose = {*range(100, 105), *range(300, 305)}
        stats = measure(only_stream(pcap(call(500, lose=lose))), 8000)
        self.assertTrue(stats.bursty)
        toml, _ = to_profile(stats, "x", "up", 40)
        # 2 bursts in 490 received packets; 5 packets a burst.
        self.assertIn('loss_model = "gemodel 0.41% 20.00% 100% 0%"', toml)

    def test_jitter_ignores_a_steady_clock_drift(self):
        steady = measure(only_stream(pcap(call(500, late=lambda i: i * 0.0001))), 8000)
        self.assertLess(steady.jitter_ms, 0.01)
        shaky = measure(only_stream(pcap(call(500, late=lambda i: 0.01 * (i % 2)))), 8000)
        self.assertAlmostEqual(shaky.jitter_ms, 5.0, delta=0.1)

    def test_a_long_pause_counts_as_loss_only_when_asked(self):
        frames = call(600, lose=set(range(100, 300)))
        stream = only_stream(pcap(frames))
        left_out, counted = measure(stream, 8000), measure(stream, 8000, count_gaps=True)
        self.assertEqual((left_out.lost, len(left_out.gap_lengths)), (0, 1))
        self.assertEqual(counted.lost, 200)
        self.assertIn("only with --count-gaps", " ".join(to_profile(left_out, "x", "up", 1)[1]))

    def test_reordered_and_repeated_packets_are_not_loss(self):
        frames = call(100)
        frames[10], frames[11] = (frames[10][0], frames[11][1]), (frames[11][0], frames[10][1])
        frames.insert(20, frames[20])
        stats = measure(only_stream(pcap(frames)), 8000)
        self.assertEqual((stats.received, stats.lost), (100, 0))

    def test_dynamic_payload_clock_rate_is_worked_out(self):
        frames = [(i * 0.02, ethernet(rtp(i, i * 960, pt=111))) for i in range(100)]
        self.assertEqual(clock_rate(only_stream(pcap(frames))), 48000)

    def test_only_the_named_direction_is_shaped_and_the_profile_loads(self):
        stats = measure(only_stream(pcap(call(500, late=lambda i: 0.02 * (i % 2)))), 8000)
        for delay in (0, 5, 40):  # jitter larger and smaller than the delay
            toml, _ = to_profile(stats, "lab", "down", delay)
            profile = _profile_from("lab", tomllib.loads(toml)["profiles"]["lab"])
            profile.validate()
            self.assertIsNone(profile.up.delay)
            self.assertEqual(profile.down.delay, f"{delay:.2f}ms")


class CliTests(unittest.TestCase):
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_prints_and_saves_without_shaping(self):
        with tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": home}):
            path = Path(home) / "call.pcap"
            path.write_bytes(pcap(call(500, lose={50}) + call(60, sport=41000)))
            argv = ("profile", "from-capture", str(path), "--name", "site",
                    "--direction", "up", "--delay", "40ms", "--save")
            code, out, err = self.run_cli(*argv)
            self.assertEqual(code, 0, err)
            self.assertIn("[profiles.site.up]", out)
            self.assertIn("also in the capture", err)
            self.assertIn("nothing was shaped", err)
            code, shown, _ = self.run_cli("show", "site")
            self.assertEqual(code, 0)
            self.assertIn("up: delay=40.00ms", shown)
            code, _, err = self.run_cli(*argv)
            self.assertEqual(code, 1)
            self.assertIn("already exists", err)

    def test_clear_errors(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "call.pcap"
            path.write_bytes(pcap(call(20)))
            text = Path(home) / "notes.txt"
            text.write_text("not a capture")
            base = ("--name", "x", "--direction", "up", "--delay")
            for argv, message in (
                ((str(text), *base, "1ms"), "not a pcap"),
                ((str(Path(home) / "none.pcap"), *base, "1ms"), "cannot read"),
                ((str(path), *base, "fast"), "invalid --delay"),
                ((str(path), *base, "1ms", "--ssrc", "zz"), "invalid --ssrc"),
                ((str(path), *base, "1ms", "--ssrc", "0x9"), "no RTP stream"),
            ):
                code, _, err = self.run_cli("profile", "from-capture", *argv)
                self.assertEqual(code, 1, argv)
                self.assertIn(message, err)


if __name__ == "__main__":
    unittest.main()
