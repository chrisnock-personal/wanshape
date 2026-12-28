# Profiles

`wanshape list` shows them and `wanshape show <name>` prints every setting. Delays are **one-way and apply in each direction**, so the round trip gains twice the delay. Values are starting points for testing, not measurements of any particular network.

## What they do

Measured with `tools/measure-profiles.sh`: an RTP-like UDP stream (50 packets a second for 20 s) echoed across a veth pair in a private namespace, on Fedora's 7.3 kernel, 2026-11-25. "Lost" is the share of probes that didn't come back, so it counts loss in both directions. Bursty loss varies a lot over 20 s, so profiles with a loss model were measured three times and show the range.

| Profile | One-way delay / jitter | Loss each way | Down / up | Round trip, median (p95) | Lost, expected | Lost, measured |
|---|---|---|---|---|---|---|
| `office` | 5 ms / 1 ms | 0 | 100 / 100 mbit | 10.8 ms (13.1) | 0 | 0.0% |
| `dsl` | 15 ms / 2 ms | 0 | 16 / 1 mbit | 31.0 ms (35.5) | 0 | 0.0% |
| `leo-satellite` | 22 ms / 8 ms | bursty, ~0.5% | 100 / 15 mbit | 45.6 ms (63.7) | ~1% | 0.0-3.0% |
| `4g` | 25 ms / 10 ms | 0.1% | 10 / 5 mbit | 52.6 ms (74.3) | 0.2% | 0.0% |
| `transatlantic` | 32 ms / 1 ms | 0 | unlimited | 64.7 ms (67.1) | 0 | 0.0% |
| `wifi-roaming` | 10 ms / 10 ms pareto, correlated | bursty, ~3.2% | 20 / 10 mbit | 17.9 ms (45.2) | ~6.3% | 3.6-8.6% |
| `lte-congested` | 40 ms / 20 ms, released in 5-15 ms slots | bursty, ~1% | 5 / 1 mbit | 106.9 ms (146.8) | ~2% | 2.5% |
| `lossy-sip` | 50 ms / 15 ms | bursty, ~3.8% | 512 / 512 kbit | 106.7 ms (138.3) | ~7.5% | 11.4% |
| `bad-wifi` | 40 ms / 60 ms pareto | 5% | 2 / 1 mbit | 157.9 ms (332.1) | 9.8% | 10.8% |
| `voip-poor` | 100 ms / 30 ms | bursty, ~2% | unlimited | 199.9 ms (274.0) | ~3.9% | 2.3-3.7% |
| `3g` | 150 ms / 30 ms | 1% | 1600 / 768 kbit | 328.8 ms (379.9) | 2.0% | 2.3% |
| `voip-bad` | 200 ms / 60 ms | bursty, ~5.7% | unlimited | 399.3 ms (542.4) | ~11% | 12.9% |
| `2g-edge` | 200 ms / 50 ms | 1% | 200 / 100 kbit | 473.2 ms (551.5) | 2.0% | 2.2% |
| `satellite` | 300 ms / 20 ms | 0.5% | 5 / 1 mbit | 611.1 ms (653.1) | 1.0% | 0.4% |

"Bursty" profiles use netem's Gilbert-Elliott model (`loss_model = "gemodel P R 100% 0%"`): every packet in the bad state is lost, and the average loss is P / (P + R) with bursts of about 1 / R packets. `lte-congested`'s extra delay above 2 x 40 ms comes from slotting: packets wait for the next slot.

## Where the numbers come from

| Profile | Basis |
|---|---|
| `leo-satellite` | Starlink median latency about 45 ms round trip (Ookla, Q1 2025, [Light Reading](https://www.lightreading.com/satellite/starlink-smokes-geo-satellite-operators-in-speed-latency-report)); Starlink's own peak-hour median 25.7 ms ([Starlink](https://starlink.com/updates/network-update)). Loss bursts stand for satellite handovers. |
| `transatlantic` | London-New York about 63.5 ms round trip on a modern route, 54.7 ms physical floor ([Hats Network](https://hatsnet.io/docs/network/latency/pairs/lon-nyc-rtt)). |
| `2g-edge` | Observed EDGE downlink about 100-250 kbit/s ([US DoJ](https://www.justice.gov/atr/wireless-broadband-description-mobile-wireless-data-observed-performances-gsm-technology-family)); 2G round trips in the high hundreds of milliseconds ([High Performance Browser Networking](https://hpbn.co/mobile-networks/)). |
| `voip-poor`, `voip-bad` | ITU-T G.114: below 150 ms one-way most applications aren't significantly affected; 400 ms is the planning limit ([ITU-T G.114](https://www.itu.int/rec/T-REC-G.114/index.html)). `voip-poor` stays under 150 ms one-way, `voip-bad` goes past it. |
| `office`, `4g`, `3g`, `satellite`, `bad-wifi`, `lossy-sip` | The original set: typical values from common experience, to be tuned in use. |
| `dsl`, `wifi-roaming`, `lte-congested` | Illustrative, not from a single source: typical ADSL2+ figures, Wi-Fi roaming as bursty loss with correlated delay, and LTE scheduling as slotting. |

## Not supported: simple loss correlation

netem accepts `loss P CORRELATION`, but on the kernels tested it drops far fewer packets than asked: `loss 3%` dropped 2.8% of 20,000 packets, `loss 3% 25%` dropped 0.03%, and `loss 3% 75%` dropped none. wanshape therefore doesn't offer it. For bursty loss, use `loss_model = "gemodel P R 100% 0%"`, which measured as expected.

## Inline settings and more netem options

**Delay is one-way and applies in each direction**, so `3g` adds about 300 ms to a round trip. "Up" (egress) is traffic from the target; "down" (ingress) is traffic to it. With jitter, netem reorders packets unless the profile says otherwise or you pass `--no-reorder`.

Instead of a profile, give the settings inline: `--delay 150ms [--jitter 30ms] [--distribution normal] [--loss 1% | --loss-model gemodel:1%,25%,100%,0%] [--rate 768kbit]`. Inline settings always need `--delay`; use `--delay 0ms` for loss or a bandwidth cap alone. They apply to both directions. They can't be mixed with `--profile`: wanshape refuses rather than ignore them. Only `--no-reorder` and `--rate-mode` work on top of a profile.

More netem options, as CLI flags (inline settings) or profile fields:

| Flag | Profile field | What it does |
|---|---|---|
| `--delay-correlation 25%` | `delay_correlation` | each delay depends partly on the last, so jitter drifts instead of jumping (needs `--jitter`) |
| `--reorder 25%,50%` | `reorder = "25% 50%"` | send this share of packets at once, ahead of the delayed ones (needs `--delay`) |
| `--duplicate 1%` | `duplicate` | send some packets twice |
| `--corrupt 0.1%` | `corrupt` | flip one bit in some packets |
| `--slot 10ms,30ms` | `slot = "10ms 30ms"` | hold packets and release them in bursts, as Wi-Fi and LTE schedulers do |
| `--seed 42` | `seed` | fixed random seed, for runs you can repeat (needs a recent iproute2: Fedora 44's 6.17 has it, Ubuntu 24.04's 6.1 doesn't) |
| `--raw-netem "ecn"` | `raw` | any other netem arguments, appended as given |
| `--rate-mode accurate` | `rate_mode = "accurate"` (profile level) | HTB enforces the rate and netem adds the rest, instead of netem's own rate |

`--rate-mode accurate` exists because tc-netem(8) warns that netem's own rate is affected by timer granularity. On Fedora's 7.3 kernel the two measured the same (TCP 3.76 vs 3.77 mbit/s at a 4 mbit/s cap, identical UDP loss and jitter), so it's opt-in, for kernels or VMs with coarser timers.

Loss on outgoing traffic behaves like real network loss for both TCP and UDP: measured, TCP retransmitted about as much as with the same loss at the receiver, and UDP lost about the configured share ([measurement](SPIKE-RESULTS.md#loss-on-the-way-out-tcp-and-udp--laptop-2026-11-25)).

## Profiles from measurements

Both commands only read a file and print a profile to review. `--save` appends it to your `profiles.toml` (never overwrites). Nothing is shaped.

`wanshape profile from-ping ping.txt --name site` reads one Linux `ping` run. Ping measures the round trip, so delay and jitter are halved and loss is turned into one-way loss, assuming both directions behave alike.

`wanshape profile from-capture call.pcapng --name site --direction up --delay 40ms` reads RTP from a pcap or pcapng file (encrypted SRTP works too: only the headers are read).

- It shapes only the direction you name; the other is left alone.
- **Loss** comes from missing sequence numbers. If they go missing two or more at a time on average, the profile keeps that as a burst (`loss_model = "gemodel ..."`).
- **Jitter** is the spread of arrival time against the RTP timestamps. It includes any jitter the sender already had.
- **Delay** cannot be seen from a capture at one point, so give it with `--delay` (`0ms` if you only want loss and jitter).
- A pause of 1 s or more with packets missing may be the capture stopping, so it is counted as loss only with `--count-gaps`.
- With several streams it takes the longest and lists others; `--ssrc` picks one. `--clock-rate` is for dynamic payload types it cannot work out.
- Capture at the receiving end: loss after the capture point is not visible.

## Your own profiles

Your own profiles go in `~/.config/wanshape/profiles.toml` and are added to the built-ins (or override them). Under `sudo`, wanshape reads the invoking user's file. Profile names use letters, digits, `.`, `_` and `-`; quote a name with a dot (`[profiles."lte.v2".up]`), or TOML reads it as nested tables. A profile wanshape can't read is skipped with a warning:

```toml
[profiles.my-sip]
description = "Office Wi-Fi with bursty loss"
reorder_on_jitter = false
[profiles.my-sip.up]
delay = "40ms"
jitter = "10ms"
distribution = "normal"
loss_model = "gemodel 1% 25% 100% 0%"
rate = "1mbit"
[profiles.my-sip.down]
delay = "40ms"
jitter = "10ms"
distribution = "normal"
loss_model = "gemodel 1% 25% 100% 0%"
rate = "2mbit"
```
