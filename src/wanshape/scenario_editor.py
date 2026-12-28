"""An editable scenario page (#58): one self-contained HTML file, no server, no network loads.

`wanshape view --edit -o page.html` writes it. The page edits the steps, chooses profiles (the
built-in ones and the user's own), opens a scenario TOML file and saves it back as TOML that
`wanshape play` accepts. The checks (overlaps, gaps, unknown profiles, times) run live in the page
and mirror `scenario.problems`; a saved file is checked again by `play`.

Everything the user types or a file holds is put on the page as text, never as HTML.
"""
from __future__ import annotations

import json

from . import scenario_view

_EXTRA_CSS = """
.c0{--c:#8be0b4}.c1{--c:#F5D08A}.c2{--c:#F5A3A8}.c3{--c:#9CC8F5}.c4{--c:#C8A6F0}.c5{--c:#F0B6D8}
.seg{background:var(--c)}
.bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;
justify-content:space-between;margin-bottom:12px}
.legend::before{content:"";display:inline-block;width:10px;height:10px;border-radius:2px;
margin-right:5px;background:var(--c);vertical-align:middle}
button{font:inherit;font-weight:600;border-radius:8px;border:1px solid var(--border);
background:var(--surface2);color:var(--text);padding:9px 14px;cursor:pointer}
button.primary{background:var(--accent);border-color:var(--accent);color:#0C1424}
button:disabled{opacity:.5;cursor:default}
.row{display:grid;grid-template-columns:52px 1fr 1fr 2fr auto;gap:8px;align-items:end;padding:8px 0;
border-bottom:1px solid var(--border)}
label{font-size:12px;color:var(--muted);display:block}
.in{display:block;width:100%;margin-top:3px;background:var(--bg);border:1px solid var(--border);
border-radius:8px;color:var(--text);padding:8px 10px;font:inherit;min-height:40px}
.in[aria-invalid="true"]{outline:2px solid var(--bad)}
.n{padding-bottom:9px;color:var(--muted)}
.tag{font-size:12px;color:var(--muted)}
.hint{font-size:12px;color:var(--muted);margin-top:3px;min-height:1em}
.err{font-size:12px;color:var(--bad);margin-top:3px}
.wide-line{grid-column:1/-1}
code{background:var(--bg);border-radius:6px;padding:3px 7px;overflow-wrap:anywhere}
.name{min-width:0;flex:1 1 220px}
.file{position:relative;overflow:hidden}
.file input{position:absolute;inset:0;opacity:0;cursor:pointer;width:100%;height:100%}
@media(max-width:699px){.row{grid-template-columns:1fr 1fr}.n{grid-column:1/-1;padding:0}
.row .wide{grid-column:1/-1}.row button{grid-column:1/-1}.bar button{flex:1}}
"""

_SCRIPT = r"""
(function () {
"use strict";
var DATA = JSON.parse(document.getElementById("wanshape-data").textContent);
var PROFILES = DATA.profiles;
var PALETTE = 6;
var UNITS = {s: 1, m: 60, h: 3600};
var TIME = /^(\d+(?:\.\d+)?)(s|m|h)?$/;
var state = {name: DATA.name, steps: DATA.steps.slice()};
var rows = [];
var $ = function (id) { return document.getElementById(id); };
var el = function (tag, cls, text) {
  var n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
};

function fmt(seconds) {
  var h = Math.floor(seconds / 3600), rest = seconds % 3600;
  var m = Math.floor(rest / 60), s = rest % 60;
  var parts = [];
  if (h) parts.push(h + " h");
  if (m) parts.push(m + " min");
  if (s) parts.push(s + " s");
  return parts.length ? parts.join(" ") : "0 s";
}
function quoted(text) { return "'" + text + "'"; }

// Same rules as scenario._seconds, but a fraction of a second is refused rather than rounded.
function parseTime(raw, label, allowZero) {
  var text = String(raw).trim();
  var m = TIME.exec(text);
  if (!m) return {error: label + ": " + quoted(text) + " is not a time (use 0s, 90s, 5m or 1h)"};
  var value = Number(m[1]) * UNITS[m[2] || "s"];
  if (!Number.isInteger(value)) return {error: label + ": use whole seconds"};
  if (value === 0 && !allowZero) return {error: label + ": must be more than 0"};
  return {value: value};
}

function compute() {
  var errors = [], notes = [], valid = [], total = 0;
  if (!state.steps.length) errors.push("add at least one step");
  state.steps.forEach(function (st, i) {
    var n = i + 1, ok = true;
    var start = parseTime(st.start, "step " + n + " start", true);
    var dur = parseTime(st.duration, "step " + n + " duration", false);
    st.error = {};
    if (start.error) { st.error.start = start.error; ok = false; }
    if (dur.error) { st.error.duration = dur.error; ok = false; }
    if (!st.profile) { st.error.profile = "choose a profile"; ok = false; }
    else if (PROFILES.indexOf(st.profile) < 0) {
      st.error.profile = "unknown profile " + quoted(st.profile);
      errors.push("step " + n + ": unknown profile " + quoted(st.profile));
    }
    if (ok) {
      valid.push({number: n, start: start.value, end: start.value + dur.value,
        profile: st.profile});
    }
    total = Math.max(total, ok ? start.value + dur.value : 0);
  });
  var ordered = valid.slice().sort(function (a, b) {
    return a.start - b.start || a.number - b.number;
  });
  // Colours go by first use along the timeline, so the profiles in use get different colours.
  var colour = new Map();
  ordered.forEach(function (cur) {
    if (!colour.has(cur.profile)) colour.set(cur.profile, colour.size % PALETTE);
  });
  ordered.forEach(function (cur, i) {
    if (i > 0) {
      var prev = ordered[i - 1];
      if (cur.start < prev.end) {
        errors.push("step " + cur.number + " starts at " + fmt(cur.start) +
          ", before step " + prev.number + " ends at " + fmt(prev.end) + ": the steps overlap");
      } else if (cur.start > prev.end) {
        notes.push({gap: true, from: prev.end, to: cur.start,
          text: "gap from " + fmt(prev.end) + " to " + fmt(cur.start) + ": no shaping"});
      }
    }
  });
  return {errors: errors, notes: notes, valid: valid, ordered: ordered, total: total,
    colour: colour};
}

function tomlString(text) {
  var map = {
    "\\": "\\\\", "\"": "\\\"", "\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f"
  };
  return "\"" + text.replace(/[\\"\u0000-\u001f\u007f]/g, function (c) {
    if (map[c]) return map[c];
    return "\\u" + ("0000" + c.charCodeAt(0).toString(16)).slice(-4);
  }) + "\"";
}

function toToml() {
  var out = [];
  // An empty name is left out, so play falls back to the file name as it does for any file.
  if (state.name && state.name.trim()) out.push("name = " + tomlString(state.name));
  state.steps.forEach(function (st) {
    out.push("", "[[step]]",
      "start = " + tomlString(String(st.start).trim()),
      "duration = " + tomlString(String(st.duration).trim()),
      "profile = " + tomlString(st.profile));
  });
  return out.join("\n").replace(/^\n/, "") + "\n";
}

// A reader for the scenario file format: [[step]] tables with start, duration and profile, and
// a top-level name. Anything else is refused with the line, so nothing is changed silently.
function stripComment(s) {
  var q = null, esc = false;
  for (var i = 0; i < s.length; i++) {
    var c = s[i];
    if (q === "\"") {
      if (esc) esc = false; else if (c === "\\") esc = true; else if (c === "\"") q = null;
      continue;
    }
    if (q === "'") { if (c === "'") q = null; continue; }
    if (c === "\"" || c === "'") { q = c; continue; }
    if (c === "#") return s.slice(0, i);
  }
  return s;
}
function parseValue(raw, line) {
  var text = raw.trim();
  var fail = function (msg) { throw new Error("line " + (line + 1) + ": " + msg); };
  if (text[0] === "\"") {
    var map = {"\"": "\"", "\\": "\\", n: "\n", t: "\t", r: "\r", b: "\b", f: "\f"};
    var out = "", esc = false, i = 1, closed = false;
    for (; i < text.length; i++) {
      var c = text[i];
      if (esc) {
        if (c === "u" || c === "U") {
          var n = c === "u" ? 4 : 8, hex = text.substr(i + 1, n);
          if (hex.length !== n || !/^[0-9a-fA-F]+$/.test(hex)) fail("bad unicode escape");
          out += String.fromCodePoint(parseInt(hex, 16));
          i += n;
        } else if (map[c] !== undefined) {
          out += map[c];
        } else {
          fail("bad escape \\" + c);
        }
        esc = false;
      } else if (c === "\\") {
        esc = true;
      } else if (c === "\"") {
        closed = true;
        break;
      } else {
        out += c;
      }
    }
    if (!closed) fail("unclosed string");
    if (text.slice(i + 1).trim() !== "") fail("unexpected text after the value");
    return out;
  }
  if (text[0] === "'") {
    var j = text.indexOf("'", 1);
    if (j < 0) fail("unclosed string");
    if (text.slice(j + 1).trim() !== "") fail("unexpected text after the value");
    return text.slice(1, j);
  }
  if (/^[+-]?\d+(\.\d+)?$/.test(text)) return Number(text);
  fail("value not supported by the editor: " + text);
}
function timeText(value, label) {
  if (typeof value === "number") return String(value);
  if (typeof value === "string") return value;
  throw new Error(label + ": use a time such as 0s, 90s, 5m or 1h");
}
function parseScenario(text) {
  var lines = text.split(/\r?\n/), name = "", steps = [], cur = null;
  for (var i = 0; i < lines.length; i++) {
    var s = stripComment(lines[i]).trim();
    if (!s) continue;
    if (s === "[[step]]") { cur = {line: i}; steps.push(cur); continue; }
    if (s[0] === "[") {
      throw new Error("line " + (i + 1) + ": only [[step]] tables are supported by the editor");
    }
    var m = /^([A-Za-z_][A-Za-z0-9_-]*)\s*=\s*(.+)$/.exec(s);
    if (!m) throw new Error("line " + (i + 1) + ": not a key = value line");
    var key = m[1], value = parseValue(m[2], i);
    if (!cur) {
      if (key !== "name") throw new Error("line " + (i + 1) + ": unknown key " + key);
      if (typeof value !== "string") throw new Error("name must be text");
      name = value;
      continue;
    }
    if (["start", "duration", "profile"].indexOf(key) < 0) {
      throw new Error("step " + steps.length + ": unknown key " + key);
    }
    cur[key] = value;
  }
  if (!steps.length) throw new Error("the file needs at least one [[step]] table");
  return {
    name: name,
    steps: steps.map(function (st, k) {
      ["start", "duration", "profile"].forEach(function (key) {
        if (st[key] === undefined) throw new Error("step " + (k + 1) + ": missing " + key);
      });
      if (typeof st.profile !== "string" || !st.profile) {
        throw new Error("step " + (k + 1) + ": profile must be a profile name");
      }
      return {
        start: timeText(st.start, "step " + (k + 1) + " start"),
        duration: timeText(st.duration, "step " + (k + 1) + " duration"),
        profile: st.profile
      };
    })
  };
}

function setMessage(kind, parts) {
  var box = $("checks");
  box.textContent = "";
  parts.forEach(function (p) {
    var node = el("p", kind === "good" ? "good" : "msg " + p.kind, p.text);
    box.appendChild(node);
  });
}

function colourClass(c, profile) { return "c" + c.colour.get(profile); }

function refresh() {
  var c = compute();
  var total = Math.max(c.total, 1);
  var tl = $("timeline");
  tl.textContent = "";
  var cursor = 0;
  c.ordered.forEach(function (cur) {
    if (cur.start > cursor) {
      var g = el("div", "gap");
      g.style.left = (cursor / total * 100) + "%";
      g.style.width = ((cur.start - cursor) / total * 100) + "%";
      tl.appendChild(g);
    }
    var seg = el("div", "seg " + colourClass(c, cur.profile), String(cur.number));
    seg.style.left = (cur.start / total * 100) + "%";
    seg.style.width = ((cur.end - cur.start) / total * 100) + "%";
    seg.title = cur.number + ". " + cur.profile;
    tl.appendChild(seg);
    cursor = Math.max(cursor, cur.end);
  });
  if (cursor < total) {
    var tail = el("div", "gap");
    tail.style.left = (cursor / total * 100) + "%";
    tail.style.width = ((total - cursor) / total * 100) + "%";
    tl.appendChild(tail);
  }
  $("axis-end").textContent = fmt(Math.round(total));
  // Legend: the profiles in use, in timeline order, each with the colour its bars use.
  var used = [];
  c.ordered.forEach(function (v) { if (used.indexOf(v.profile) < 0) used.push(v.profile); });
  var legend = $("legend");
  legend.textContent = "";
  used.forEach(function (p, k) {
    if (k) legend.appendChild(document.createTextNode(" \u00b7 "));
    legend.appendChild(el("span", "legend " + colourClass(c, p), p));
  });
  $("summary").textContent =
    state.steps.length + " step(s), " + fmt(Math.round(c.total)) + " in all";
  rows.forEach(function (r, i) {
    var st = state.steps[i];
    if (!st) return;
    r.start.setAttribute("aria-invalid", st.error && st.error.start ? "true" : "false");
    r.duration.setAttribute("aria-invalid", st.error && st.error.duration ? "true" : "false");
    r.profile.setAttribute("aria-invalid", st.error && st.error.profile ? "true" : "false");
    var s = parseTime(st.start, "", true), d = parseTime(st.duration, "", false);
    r.readout.textContent = (s.value !== undefined && d.value !== undefined)
      ? "runs " + fmt(s.value) + " to " + fmt(s.value + d.value) + " (" + fmt(d.value) + ")" : "";
    var msgs = [];
    if (st.error) {
      ["start", "duration", "profile"].forEach(function (k) {
        if (st.error[k]) msgs.push(st.error[k]);
      });
    }
    r.err.textContent = msgs.join(" \u00b7 ");
  });
  var parts = c.errors.map(function (e) { return {kind: "bad", text: "Will not run: " + e}; });
  c.notes.forEach(function (g) { parts.push({kind: "warn", text: g.text}); });
  if (!c.errors.length) {
    var ready = c.notes.length ? "No overlaps and no unknown profiles."
      : "Ready to run. No gaps or overlaps.";
    parts.unshift({kind: "good", text: ready});
  }
  setMessage("", parts);
  $("save").disabled = c.errors.length > 0;
  return c;
}

function stepRow(i) {
  var st = state.steps[i];
  var row = el("div", "row");
  row.appendChild(el("span", "n", "Step " + (i + 1)));
  var mk = function (label, key) {
    var lab = el("label", "");
    lab.appendChild(document.createTextNode(label));
    var input = el("input", "in");
    input.type = "text";
    input.value = st[key];
    input.setAttribute("aria-label", "Step " + (i + 1) + " " + label.toLowerCase());
    input.addEventListener("input", function () { st[key] = input.value; refresh(); });
    lab.appendChild(input);
    row.appendChild(lab);
    return input;
  };
  var start = mk("Starts at", "start");
  var duration = mk("Lasts", "duration");
  var lab = el("label", "wide", "Profile");
  var select = el("select", "in");
  select.setAttribute("aria-label", "Step " + (i + 1) + " profile");
  var names = PROFILES.slice();
  if (st.profile && names.indexOf(st.profile) < 0) names.push(st.profile);
  if (!st.profile) names.unshift("");
  names.forEach(function (p) {
    var opt = el("option", "", p || "choose a profile");
    if (PROFILES.indexOf(p) < 0 && p) opt.textContent = p + " (unknown)";
    opt.value = p;
    select.appendChild(opt);
  });
  select.value = st.profile;
  select.addEventListener("change", function () { st.profile = select.value; refresh(); });
  lab.appendChild(select);
  row.appendChild(lab);
  var remove = el("button", "", "Remove");
  remove.type = "button";
  remove.setAttribute("aria-label", "Remove step " + (i + 1));
  remove.addEventListener("click", function () {
    state.steps.splice(i, 1);
    renderRows();
    refresh();
  });
  row.appendChild(remove);
  var readout = el("div", "hint");
  var err = el("div", "err");
  var wrap = el("div", "wide-line");
  wrap.appendChild(readout);
  wrap.appendChild(err);
  row.appendChild(wrap);
  rows[i] = {start: start, duration: duration, profile: select, readout: readout, err: err};
  return row;
}

function renderRows() {
  var box = $("steps");
  box.textContent = "";
  rows = [];
  state.steps.forEach(function (_st, i) { box.appendChild(stepRow(i)); });
}

function addStep() {
  var c = compute();
  var next = c.total;
  state.steps.push({start: String(next), duration: "60", profile: PROFILES[0] || ""});
  renderRows();
  refresh();
}

function slug(name) {
  return (name || "scenario").toLowerCase().replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "") || "scenario";
}

function save() {
  var c = refresh();
  if (c.errors.length) {
    setMessage("", [{kind: "bad", text: "Will not save yet: fix the problems above first."}].concat(
      c.errors.map(function (e) { return {kind: "bad", text: e}; })));
    return;
  }
  var file = slug(state.name) + ".toml";
  var blob = new Blob([toToml()], {type: "application/toml;charset=utf-8"});
  var url = URL.createObjectURL(blob);
  var a = el("a");
  a.href = url;
  a.download = file;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  var box = $("checks");
  box.textContent = "";
  var p = el("p", "good", "Saved as " + file + ". Run it with: ");
  p.appendChild(el("code", "", "wanshape play " + file + " my-container"));
  box.appendChild(p);
}

function openFile(event) {
  var file = event.target.files && event.target.files[0];
  event.target.value = "";
  if (!file) return;
  var reader = new FileReader();
  reader.onload = function () {
    try {
      var loaded = parseScenario(String(reader.result));
      state.name = loaded.name;
      state.steps = loaded.steps;
      $("name").value = state.name;
      renderRows();
      refresh();
    } catch (e) {
      setMessage("", [{kind: "bad", text: "Could not open that file: " + e.message}]);
    }
  };
  reader.onerror = function () {
    setMessage("", [{kind: "bad", text: "Could not read that file."}]);
  };
  reader.readAsText(file);
}

$("name").value = state.name;
$("name").addEventListener("input", function (e) { state.name = e.target.value; });
$("add").addEventListener("click", addStep);
$("save").addEventListener("click", save);
$("open").addEventListener("change", openFile);
renderRows();
refresh();
})();
"""


def _data(scenario, profiles: dict) -> dict:
    names = sorted(profiles)
    if scenario is None:
        steps = [{"start": "0s", "duration": "60s", "profile": names[0] if names else ""}]
        name = ""
    else:
        name = scenario.name
        steps = [{"start": f"{s.start}s", "duration": f"{s.duration}s", "profile": s.profile}
                 for s in sorted(scenario.steps, key=lambda s: (s.start, s.number))]
    return {"name": name, "profiles": names, "steps": steps,
            "shaping": {n: scenario_view._shaping(profiles[n]) for n in names}}


def _json_for_script(data: dict) -> str:
    """JSON that cannot end the script element or open a tag."""
    text = json.dumps(data, ensure_ascii=False)
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


def render(scenario, profiles: dict) -> str:
    """The editor page. `scenario` may be None for an empty page."""
    data = _data(scenario, profiles)
    title = "wanshape scenario editor"
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>{scenario_view._CSS}{_EXTRA_CSS}</style>
<body>
<div class="bar">
<div class="name"><label for="name">Scenario name</label>
<input class="in" id="name" type="text" maxlength="200"></div>
<div style="display:flex;gap:8px;flex-wrap:wrap">
<label class="file button-like" style="display:block">
<button type="button" tabindex="-1">Open a file</button>
<input id="open" type="file" accept=".toml,text/plain" aria-label="Open a scenario file"></label>
<button type="button" class="primary" id="save">Save scenario file</button>
</div></div>
<p class="muted" id="summary"></p>
<div class="card"><h2>Timeline</h2><div class="timeline" id="timeline"></div>
<div class="axis"><span>0 s</span><span id="axis-end"></span></div>
<p class="tag" id="legend"></p></div>
<div class="card"><h2>Steps</h2><div id="steps"></div>
<p style="margin-top:10px"><button type="button" id="add">+ Add a step</button></p></div>
<div class="card"><h2>Checks</h2><div id="checks" aria-live="polite"></div></div>
<p class="tag">Works offline. Nothing is sent anywhere: open the file, edit, save it, then run
<code>wanshape play FILE CONTAINER</code>.</p>
<script type="application/json" id="wanshape-data">{_json_for_script(data)}</script>
<script>{_SCRIPT}</script>
</body></html>
"""
