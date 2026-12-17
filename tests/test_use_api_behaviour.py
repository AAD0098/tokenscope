"""Behaviour of both pages' `useApi` and section wiring, run under Node on a minimal hook runtime (no React needed).

The page module stays loaded while the host switches its active profile, so remembered payloads must never be painted
for a profile the server did not just confirm; late answers must not overwrite newer ones; and the scan-backed
analytics must not be requested before the primary sections answered. Skipped when `node` is not on PATH."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not on PATH")

HARNESS = r"""
const SRC = %(src)s, HOOKS = %(hooks)s;

// A one-component hook runtime: enough for useState/useEffect with deps, cleanup and re-render on setState.
function runtime() {
  let states = [], effects = [], si = 0, ei = 0, pending = [], dirty = false;
  const useState = (init) => { const i = si++; if (!(i in states)) states[i] = typeof init === "function" ? init() : init;
    return [states[i], (v) => { states[i] = typeof v === "function" ? v(states[i]) : v; dirty = true; }]; };
  const useEffect = (fn, deps) => { const i = ei++, prev = effects[i];
    if (!prev || deps.some((d, k) => !Object.is(d, prev.deps[k])))
      pending.push(() => { if (prev && prev.cleanup) prev.cleanup(); effects[i] = { deps, cleanup: fn() }; }); };
  let comp, out;
  const render = () => { for (let n = 0; n < 50; n++) { si = 0; ei = 0; dirty = false; pending = []; out = comp();
    pending.forEach((f) => f()); if (!dirty) return out; } throw new Error("render loop"); };
  return { useState, useEffect, mount(c) { comp = c; return render(); }, render,
           unmount() { effects.forEach((e) => e && e.cleanup && e.cleanup()); } };
}

// A fake server: every request waits until the test answers it.
const reqs = [];
const server = (u) => new Promise((resolve) => reqs.push({ u, resolve }));
const API = "/api/plugins/tokenscope/";
const SDK = { fetchJSON: (p) => server("/" + p.slice(API.length)) };
let rt;
const make = new Function("useState", "useEffect", "rest", "SDK", "API",
  SRC + "\nreturn (nonce, scope, DAYS) => { " + HOOKS + " return { ctx, ov, win, tools }; };");
const page = make((x) => rt.useState(x), (f, d) => rt.useEffect(f, d), server, SDK, API);

const tick = () => new Promise((r) => setTimeout(r, 0));
const scopeOf = (p) => ({ mode: "profile", profile: p, combined_available: false });
const answer = async (pred, body) => { const i = reqs.findIndex((r) => pred(r.u)); if (i < 0) throw new Error("no request " + pred);
  const [r] = reqs.splice(i, 1); r.resolve(body); await tick(); return rt.render(); };
const is = (name) => (u) => u.startsWith("/" + name);
const open = () => { rt = runtime(); return rt.mount(() => page(0, "profile", 7)); };
const results = {};

(async () => {
  // 1. Profile a, everything answered, then the tab closes.
  let v = open();
  results.analytics_before_primaries = reqs.filter((r) => is("tools")(r.u)).length;
  v = await answer(is("context"), { scope: scopeOf("a"), who: "a" });
  v = await answer(is("overview"), { scope: scopeOf("a"), who: "a-ov" });
  v = await answer(is("windows"), { scope: scopeOf("a"), who: "a-win" });
  results.analytics_after_primaries = reqs.filter((r) => is("tools")(r.u)).length;
  v = await answer(is("tools"), { scope: scopeOf("a"), who: "a-tools" });
  while (reqs.length) reqs.pop().resolve({ scope: scopeOf("a") });
  await tick(); rt.unmount();

  // 2. Reopen, same profile: nothing painted before /context confirms it; then the remembered payloads at once.
  v = open();
  results.same_before_ctx = [v.ov.data, v.tools.data];
  v = await answer(is("context"), { scope: scopeOf("a"), who: "a" });
  results.same_after_ctx = [v.ov.data && v.ov.data.who, v.tools.data && v.tools.data.who];
  while (reqs.length) reqs.pop().resolve({ scope: scopeOf("a"), who: "a-late" });
  await tick(); rt.render(); rt.unmount();

  // 3. The host switched to profile b while the module stayed loaded: profile a's payloads are never painted.
  v = open();
  results.switch_before_ctx = [v.ov.data, v.win.data, v.tools.data];
  v = await answer(is("context"), { scope: scopeOf("b"), who: "b" });
  results.switch_after_ctx = [v.ov.data, v.win.data, v.tools.data];
  v = await answer(is("overview"), { scope: scopeOf("b"), who: "b-ov" });
  results.switch_own_answer = v.ov.data && v.ov.data.who;
  while (reqs.length) reqs.pop().resolve({ scope: scopeOf("b"), who: "b-rest" });
  await tick(); rt.render(); rt.unmount();

  // 4. A late answer to an older request never replaces a newer remembered payload.
  v = open();                                  // request 1 for /windows, left pending
  const old = reqs.find((r) => is("windows")(r.u));
  reqs.splice(reqs.indexOf(old), 1);
  rt.unmount();
  v = open();                                  // request 2
  v = await answer(is("context"), { scope: scopeOf("b"), who: "b" });
  v = await answer(is("windows"), { scope: scopeOf("b"), who: "win-new" });
  old.resolve({ scope: scopeOf("b"), who: "win-old" }); await tick();
  while (reqs.length) reqs.pop().resolve({ scope: scopeOf("b") });
  await tick(); rt.render(); rt.unmount();
  v = open();
  v = await answer(is("context"), { scope: scopeOf("b"), who: "b" });
  results.after_race = v.win.data && v.win.data.who;
  console.log(JSON.stringify(results));
})().catch((e) => { console.error(e && e.stack || e); process.exit(1); });
"""


def extract(path):
    src = (REPO / path).read_text(encoding="utf-8")
    start = src.index("const lastPayload = new Map();")
    end = re.search(r"\n\s*return s;\n\s*}\n", src[start:])
    assert end, "useApi not found"
    body = src[start:start + end.end()]
    lines = src.splitlines()
    i = next(k for k, line in enumerate(lines) if 'const ctx = useApi("context"' in line)
    j = next(k for k in range(i, len(lines)) if "opt = useApi(" in lines[k])
    return body, "\n".join(lines[i:j + 1])


@pytest.mark.parametrize("path", ["desktop/plugin.js", "dashboard/dist/index.js"])
def test_use_api_isolates_profiles_orders_answers_and_stages_requests(path, tmp_path):
    body, hooks = extract(path)
    script = tmp_path / "harness.mjs"
    script.write_text(HARNESS % {"src": json.dumps(body), "hooks": json.dumps(hooks)}, encoding="utf-8")
    out = subprocess.run([str(NODE), str(script)], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    r = json.loads(out.stdout.strip().splitlines()[-1])
    assert r["analytics_before_primaries"] == 0 and r["analytics_after_primaries"] == 1
    assert r["same_before_ctx"] == [None, None]
    assert r["same_after_ctx"] == ["a-ov", "a-tools"]
    assert r["switch_before_ctx"] == [None, None, None]
    assert r["switch_after_ctx"] == [None, None, None]
    assert r["switch_own_answer"] == "b-ov"
    assert r["after_race"] == "win-new"
