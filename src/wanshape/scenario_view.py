"""A read-only page of a scenario (#58).

It shows the timeline, the steps, and what is wrong with them, in words.

The page is one self-contained HTML file: no scripts, no web server, no links out.
It shows the file as it is; to change a scenario, edit the TOML file and write the page again.
"""
from __future__ import annotations

import html

from . import scenario as sc_mod

_CSS = """
:root{--bg:#0C1424;--surface:#131E33;--surface2:#1A2742;--border:#33415f;--text:#EAF1FB;
--muted:#9fb0cc;--accent:#6AA8F5;--good:#8be0b4;--warn:#F5D08A;--bad:#F5A3A8;--badbg:#2e1518;
--warnbg:#2a2312}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font:14px/1.45 system-ui,sans-serif;min-width:0;
padding:16px 18px}
h1{font-size:18px;margin-bottom:4px}h2{font-size:15px;margin-bottom:8px}
.muted{color:var(--muted)}
.card{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:14px;
margin-bottom:12px;min-width:0}
.timeline{position:relative;height:44px;background:var(--surface2);border-radius:8px;
overflow:hidden;margin:8px 0}
.seg{position:absolute;top:0;bottom:0;background:var(--accent);color:#0C1424;font-weight:700;
font-size:13px;display:flex;align-items:center;justify-content:center;
border-right:2px solid var(--bg);overflow:hidden;white-space:nowrap}
.gap{position:absolute;top:0;bottom:0;
background:repeating-linear-gradient(45deg,var(--surface2) 0 6px,var(--surface) 6px 12px)}
.axis{display:flex;justify-content:space-between;font-size:12px;color:var(--muted)}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:8px 6px;border-bottom:1px solid var(--border);vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:12px}
.tw{overflow-x:auto}
.bad{color:var(--bad)}.warn{color:var(--warn)}.good{color:var(--good)}
.msg{padding:8px 10px;border-radius:8px;margin-top:6px}
.msg.bad{background:var(--badbg)}.msg.warn{background:var(--warnbg)}
.phone-rows{display:none}
@media(max-width:699px){.tbl{display:none}.phone-rows{display:block}
.phone-rows div{border-bottom:1px solid var(--border);padding:8px 0}}
"""


def _fmt(seconds: int) -> str:
    return sc_mod._fmt(seconds)


def _shaping(profile) -> str:
    """The profile's settings in words, from the profile file (numbers as written there)."""
    if profile is None:
        return "profile not found"
    parts = []
    for label, direction in (("out", profile.up), ("in", profile.down)):
        args = direction.netem_args(False) if direction else []
        if args:
            parts.append(f"{label}: " + " ".join(args))
    return "; ".join(parts) if parts else "no shaping"


def render(scenario, profiles: dict, errors: list[str], notes: list[str]) -> str:
    total = max(scenario.total, 1)
    ordered = sorted(scenario.steps, key=lambda s: (s.start, s.number))
    gaps = []
    segs, cursor = [], 0
    for step in ordered:
        if step.start > cursor:
            gaps.append((cursor, step.start))
            gap_left = cursor / total * 100
            gap_width = (step.start - cursor) / total * 100
            segs.append(f'<div class="gap" '
                        f'style="left:{gap_left:.4f}%;width:{gap_width:.4f}%"></div>')
        left, width = step.start / total * 100, step.duration / total * 100
        label = html.escape(f"{step.number}. {step.profile}")
        segs.append(f'<div class="seg" style="left:{left:.4f}%;width:{width:.4f}%" '
                    f'title="{label}">{label}</div>')
        cursor = max(cursor, step.end)
    if cursor < total:
        gaps.append((cursor, total))
    segs_html = "".join(segs)

    rows, phone = [], []
    for step in ordered:
        prof = profiles.get(step.profile)
        shaping = html.escape(_shaping(prof))
        when = f"{_fmt(step.start)} to {_fmt(step.end)}"
        rows.append(f"<tr><td>{step.number}</td><td>{html.escape(when)}</td><td>{_fmt(step.duration)}</td>"
                    f"<td>{html.escape(step.profile)}</td><td>{shaping}</td></tr>")
        phone.append(f"<div><b>{step.number}. {html.escape(step.profile)}</b><br>"
                     f"<span class=\"muted\">{html.escape(when)} ({_fmt(step.duration)})</span>"
                     f"<br>{shaping}</div>")

    msgs = []
    for e in errors:
        msgs.append(f'<p class="msg bad">Will not run: {html.escape(e)}</p>')
    for start, end in gaps:
        msgs.append(f'<p class="msg warn">Gap from {html.escape(_fmt(start))} to '
                    f'{html.escape(_fmt(end))}: no shaping</p>')
    for n in notes:
        if not n.startswith("gap "):
            msgs.append(f'<p class="msg warn">{html.escape(n)}</p>')
    if not errors:
        msgs.append('<p class="good">No overlaps and no unknown profiles.</p>')
    title = html.escape(scenario.name)
    axis = f'<div class="axis"><span>0 s</span><span>{html.escape(_fmt(total))}</span></div>'
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>wanshape scenario: {title}</title><style>{_CSS}</style>
<body>
<h1>{title}</h1>
<p class="muted">{len(scenario.steps)} step(s), {html.escape(_fmt(scenario.total))} in all.
Read-only view: edit the scenario file to change it.</p>
<div class="card"><h2>Timeline</h2><div class="timeline">{segs_html}</div>{axis}</div>
<div class="card"><h2>Steps</h2>
<div class="tw tbl"><table><thead><tr><th>#</th><th>When</th><th>Length</th><th>Profile</th>
<th>Shaping</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
<div class="phone-rows">{''.join(phone)}</div></div>
<div class="card"><h2>Checks</h2>{''.join(msgs)}</div>
</body></html>
"""
