"""Read `wanshape status --watch` text from stdin and check that the first
qdisc's "Sent N bytes" counter grows from one refresh to the next.

    ws status --watch --count 3 --interval 1s TARGET | python3 watch_check.py
"""

import re
import sys

blocks = re.split(r"^wanshape status --watch, .*$", sys.stdin.read(), flags=re.M)[1:]
sent = []
for block in blocks:
    match = re.search(r"Sent (\d+) bytes", block)
    if not match:
        sys.exit(f"no counters in a refresh:\n{block}")
    sent.append(int(match.group(1)))
if len(sent) < 2:
    sys.exit(f"expected at least 2 refreshes, got {len(sent)}")
if any(b <= a for a, b in zip(sent, sent[1:], strict=False)):
    sys.exit(f"counters did not grow between refreshes: {sent}")
print(" -> ".join(map(str, sent)))
