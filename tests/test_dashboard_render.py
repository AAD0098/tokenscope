"""Renders the v2 tab inside the real (isolated) Hermes dashboard with Playwright.

The host, its auth, theme and the plugin assets are real. The v2 JSON routes are fed by a route intercept with invented
payloads in the shape of docs/dashboard-v2-api.md (the backend itself is covered by test_dashboard_v2.py), so every
state -- ok, empty, unavailable, error, unreachable, limit known/unknown -- can be produced on demand. One test hits
the real routes unmocked. Set TOKENSCOPE_EVIDENCE=1 to keep screenshots in tests/test_dashboard_evidence/ (fixture data only).
Needs `playwright` + a Chromium it can launch.
"""
from __future__ import annotations

import copy
import json
import os
import time
from pathlib import Path

import pytest

from test_dashboard_integration import HOST, TOKEN, dashboard  # noqa: F401  (fixture re-export)

sync_api = pytest.importorskip("playwright.sync_api")
pytestmark = pytest.mark.skipif(HOST is None, reason="no Hermes checkout / interpreter with host dependencies")

EVIDENCE = Path(os.environ.get("TOKENSCOPE_EVIDENCE_DIR") or Path(__file__).with_name("test_dashboard_evidence"))
SIZES = {"1440": (1440, 900), "1024": (1024, 800), "768": (768, 900), "390": (390, 844)}
KEEP = os.environ.get("TOKENSCOPE_EVIDENCE") == "1"

CONTRAST_JS = """() => {
  const cv = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
  const rgba = s => { cv.clearRect(0,0,1,1); cv.fillStyle = '#000'; cv.fillStyle = s; cv.fillRect(0,0,1,1); const d = cv.getImageData(0,0,1,1).data; return [d[0], d[1], d[2], d[3]/255]; };
  const lum = c => { const [r,g,b] = c.map(v => { v/=255; return v<=.03928 ? v/12.92 : ((v+.055)/1.055)**2.4; }); return .2126*r+.7152*g+.0722*b; };
  const bgOf = el => { for (let e = el; e; e = e.parentElement) { const c = rgba(getComputedStyle(e).backgroundColor); if (c[3] > .5) return c; } return [0,0,0,1]; };
  const out = [];
  document.querySelectorAll('.ts-page :is(p, dt, dd, th, td, h1, h2, h3, button, summary, .ts-tag, .ts-conf)').forEach(el => {
    if (!el.textContent.trim() || !el.offsetParent || el.closest('.ts-sr')) return;
    const bg = bgOf(el); let fg = rgba(getComputedStyle(el).color);
    fg = fg.slice(0,3).map((v,i) => v*fg[3] + bg[i]*(1-fg[3]));
    const a = lum(fg), b = lum(bg);
    out.push({cls: el.className || el.tagName, text: el.textContent.slice(0,24), ratio: (Math.max(a,b)+.05)/(Math.min(a,b)+.05)});
  });
  return out;
}"""

PERIOD = {"calls": 357, "weighted": 5_434_511, "prev_weighted": 2_439_363, "change_pct": 123,
          "by_model": [["model-a", 61], ["model-b", 23], ["model-c", 15]],
          "by_profile": [["default", 49], ["coder", 37], ["reviewer", 6]],
          "by_project": [["no project (home folder)", 79], ["project-x", 13], ["project-y", 2]]}
CHAT_SOON = {"cap": 160_000, "handoff_soon": 120_000, "handoff_now": 150_000, "stale_s": 21_600}
NO_LIMIT = {"limit": "unknown", "pct_of_limit": "unknown", "background_budget_pct": "unknown"}
OK = {
    "overview": {"status": "ok", "scope": {"mode": "profile", "profile": "default", "combined_available": False}, "label": "proxy, not billing", "week_days": 7, "today": PERIOD,
                 "week": {**PERIOD, "calls": 4776, "weighted": 112_664_445, "prev_weighted": None, "change_pct": None}},
    "recommendations": {"status": "ok", "scope": {"mode": "profile", "profile": "default", "combined_available": False}, "days": 7, "label": "proxy, not billing", "note": "rule-based from measured data; no savings are promised",
                        "recommendations": [
                            {"rank": 1, "kind": "home_folder", "title": "Most usage comes from chats opened in the home folder", "confidence": "measured",
                             "evidence": {"home_folder_share_pct": 87, "weighted_units": 98_038_016, "label": "proxy, not billing"},
                             "action": "Open chats inside the project folder so context and tools stay scoped to it."},
                            {"rank": 2, "kind": "tool_reread", "title": "One tool dominates re-read context", "confidence": "estimate",
                             "evidence": {"tool": "terminal", "reread_tokens": 76_188_565, "share_pct": 59, "upper_bound": True},
                             "action": "Ask this tool for narrower results, or move its output out of the chat."},
                            {"rank": 3, "kind": "idle_gap_cache_rebuilds", "title": "Chats left idle had to rebuild their cache", "confidence": "measured",
                             "evidence": {"rebuilds": 20, "cache_write_tokens": 4_910_451, "worst_gap": ">1h"},
                             "action": "Hand off or batch the work so a session is not left idle past the cache lifetime."}]},
    "context": {**CHAT_SOON, "status": "handoff soon", "context_tokens": 127_000, "cap": 160_000, "pct": 79, "session": "f90963eb", "profile": "default", "chats": [
        {**CHAT_SOON, "profile": "default", "main": True, "status": "handoff soon", "context_tokens": 127_000, "pct": 79, "session": "f90963eb", "age_s": 240, "started_at": time.time() - 240},
        {**CHAT_SOON, "profile": "coder", "main": False, "status": "ok", "context_tokens": 41_000, "pct": 26, "session": "a1b2c3d4", "age_s": 5400, "started_at": time.time() - 5400},
        {**CHAT_SOON, "profile": "frontend", "main": False, "status": "idle", "context_tokens": 205_000, "pct": 128, "session": "0f0e0d0c", "age_s": 90_000, "started_at": time.time() - 90_000},
        {**CHAT_SOON, "profile": "researcher", "main": False, "status": "idle", "context_tokens": 224_000, "pct": 140, "session": "0f0e0d0d", "age_s": 400_000, "started_at": time.time() - 400_000}]},
    "tools": {"status": "ok", "days": 7, "note": "result tokens = chars/4 (estimate)", "terminal_note": "family = first command word only",
              "tool_results": 4396, "bounded_results": 50, "cce_calls": 2, "cce_calls_terminal": 2, "cce_calls_mcp": 0,
              "tools": [{"tool": "terminal", "calls": 2335, "result_tokens": 1_787_830, "reread_tokens": 76_188_565, "max_result_tokens": 13_204, "upper_bound_calls": 2309, "upper_bound": True},
                        {"tool": "read_file", "calls": 291, "result_tokens": 672_700, "reread_tokens": 3_100_000, "max_result_tokens": 9000, "upper_bound_calls": 0, "upper_bound": False}],
              "terminal_families": [{"family": "cat", "calls": 262, "result_tokens": 565_624, "reread_tokens": 26_702_217, "upper_bound_calls": 262, "upper_bound": True}]},
    "waste": {"status": "ok", "days": 7, "heuristic_note": "unreferenced results are a heuristic", "estimate_note": "tokens are chars/4 or ledger counts: estimates",
              "findings": [{"what": "idle gap cache rebuilds", "kind": "idle_gap_cache_rebuilds", "count": 20, "tokens": 4_910_451, "worst": ">1h", "heuristic": False,
                            "fix": "hand off / batch work so the session does not sit idle past the cache lifetime"},
                           {"what": "unreferenced large results", "kind": "unreferenced_large_results_heuristic", "count": 3, "tokens": 90_000, "worst": "read_file", "heuristic": True,
                            "fix": "limit output before it enters context"}]},
    "windows": {"status": "ok", "label": "proxy, not billing", "interactive_reserve": 0.25, "note": "x",
                "routes": {"route-with-limit": {"5h": {"used": 3_000_000, "peak_in_data": 9_000_000, "limit": 10_000_000, "pct_of_limit": 30, "background_budget_pct": 45},
                                                "week": {"used": 60_000_000, "peak_in_data": 60_000_000, "limit": 100_000_000, "pct_of_limit": 60, "background_budget_pct": 15}},
                           "route-no-limit": {"5h": {"used": 73_677, "peak_in_data": 374_008, **NO_LIMIT},
                                              "week": {"used": 950_289, "peak_in_data": 950_289, **NO_LIMIT}}}},
}
ROUTES = list(OK)


def payloads(**over):
    out = copy.deepcopy(OK)
    out.update(over)
    return out


def shot(page, name, width):
    if KEEP:
        EVIDENCE.mkdir(exist_ok=True)
        page.set_viewport_size({"width": page.viewport_size["width"], "height": 3600})  # the host scrolls an inner pane: grow it to capture all
        page.locator(".ts-page").screenshot(path=str(EVIDENCE / f"v2-{name}-{width}.png"))


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def _answer(payload):
    body = json.dumps(payload)
    return lambda route, _request=None: route.fulfill(status=200, content_type="application/json", body=body)


def open_page(browser, base, size, data=None, fail=()):
    """data: {route: payload} intercepts those routes (None = real backend). fail: routes answered with HTTP 500."""
    ctx = browser.new_context(viewport={"width": size[0], "height": size[1]})
    page = ctx.new_page()
    # The disposable server uses TOKEN. Seed the slot a Hermes launch link fills for this tab.
    session_key = "hermes.webapp.session.v1:" + json.dumps([base, ""], separators=(",", ":"))
    page.add_init_script(f"if (location.origin === {json.dumps(base)}) "
                         f"sessionStorage.setItem({json.dumps(session_key)}, {json.dumps(TOKEN)});")
    problems = []
    page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: problems.append(str(e)))
    for route in ROUTES:
        if route in fail:
            page.route(f"**/api/plugins/tokenscope/{route}*", lambda r: r.fulfill(status=500, body="{}"))
        elif data is not None:
            page.route(f"**/api/plugins/tokenscope/{route}*", _answer(data[route]))
    page.goto(base + "/tokenscope")
    page.wait_for_selector(".ts-page h1")
    page.wait_for_function("!document.querySelector('.ts-page').matches('[aria-busy=true]')")
    if page.get_by_role("button", name="No thanks").count():  # host telemetry banner (throwaway home only)
        page.get_by_role("button", name="No thanks").click()
    return ctx, page, problems


def assert_sane(page, problems, width, ignore=()):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), f"horizontal scroll at {width}"
    stray = page.evaluate("""() => [...document.querySelectorAll('.ts-page *')].filter(e => !e.closest('.ts-scroll') &&
        getComputedStyle(e).position !== 'absolute' && e.getBoundingClientRect().right > window.innerWidth + 1).map(e => e.className || e.tagName)""")
    assert stray == [], stray
    bad = [c for c in page.evaluate(CONTRAST_JS) if c["ratio"] < 4.5]
    assert not bad, bad[:5]
    assert [p for p in problems if "favicon" not in p.lower() and not any(i in p for i in ignore)] == []


@pytest.mark.parametrize("width", SIZES)
def test_ok_state(dashboard, browser, width):
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES[width], OK)
    text = page.inner_text(".ts-page")
    # answer first: recommendation #1 title, its evidence, badges
    assert "Profile default only." in page.locator(".ts-head").inner_text() and page.locator("[aria-label='Profiles to include']").count() == 0  # the scope the server reported
    assert "Where your Hermes usage goes (proxy)" in page.locator(".ts-h1").inner_text() and "allowance" not in text
    # a hand-off is the top-line signal: the context card leads, the duplicate recommendation is not repeated
    order = page.evaluate("[...document.querySelectorAll('.ts-top > section')].map(e => e.className)")
    assert "ts-ctx-sec" in order[0] and "ts-first-sec" in order[1], order
    assert "79%" in page.locator(".ts-ctx-main").inner_text() and "Hand off soon" in text and "Your main chat" in text
    assert "127,000 of 160,000 tokens" in text and "Hand off from 75% (120K); at once from 94% (150K)." in text
    others = page.locator(".ts-ctx-others").inner_text()
    assert "128% of the 160K cap" in others and "140% of the 160K cap" in others and "idle, last active 25 h ago" in others
    assert "Hand off now" not in text and page.locator(".ts-ctx-others li[data-idle=true]").count() == 2  # idle chats never run hot
    assert "Context used in your chats" in text and "Context left" not in text
    assert "Do this: Write a handoff note" in text
    assert page.locator("[role=meter][aria-label='Context used in your main chat']").get_attribute("aria-valuenow") == "79"
    assert page.locator(".ts-first-title").inner_text().endswith("opened in the home folder")  # context rec absent from the list
    assert "87%" in text and "Measured" in text and "Estimate" in text and text.count("Do this:") >= 4
    assert page.locator(".ts-first-sec .ts-rest li").count() == 2  # ranks 2 and 3
    rest = page.locator(".ts-first-sec .ts-rest").inner_text()
    assert "up to" in rest and "can exceed your total usage" in rest  # upper-bound re-read: labelled and explained
    # usage defaults to the 7-day window of the recommendations, and says so
    assert "Last 7 days" in text and "Showing the last 7 days" in text and "4,776" in text and "112.7M" in text
    assert "proxy, not billing" in text and "no project (home folder)" in text and "79%" in text
    # tools, terminal split, CCE stat; waste; windows
    assert "CCE (code search) calls: 2" in text and "Terminal, by command" in text and "Re-read" in text
    assert "Unreferenced large results" in text and "heuristic" in text and "Fix:" in text
    assert "Idle gap cache rebuilds" not in page.locator("section[aria-labelledby=ts-waste]").inner_text()  # already listed up top
    assert text.count("Limit unknown") == 1 and "tokenscope/limits.json" in text and "25% is reserved for interactive use" in text
    assert page.locator("[role=meter]").count() == 6  # four chats + the two windows that have a limit
    assert "Switches this section only" in page.locator("section[aria-labelledby=ts-usage]").inner_text()
    assert "$" not in text and "saving" not in text.lower().replace("no savings are promised", "")
    shot(page, "ok", width)
    assert_sane(page, problems, width)
    ctx.close()


def test_week_toggle(dashboard, browser):
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES["1440"], OK)
    assert page.get_by_role("button", name="Last 7 days").get_attribute("aria-pressed") == "true"  # default matches the recommendations
    text = page.inner_text(".ts-page")
    assert "4,776" in text and "112.7M" in text and "no earlier data to compare" in text
    page.get_by_role("button", name="Last 24 hours").click()
    assert page.get_by_role("button", name="Last 24 hours").get_attribute("aria-pressed") == "true"
    text = page.inner_text(".ts-page")
    assert "357" in text and "5.4M" in text and "+123%" in text and "5.4M vs 2.4M in the 24 hours before" in text and "Showing the last 24 hours" in text
    assert "vs yesterday" not in text
    page.get_by_role("button", name="Last 7 days").focus()
    page.keyboard.press("Shift+Tab")
    assert page.evaluate("document.activeElement.textContent") == "Last 24 hours"  # native buttons: keyboard reachable
    assert_sane(page, problems, "1440")
    ctx.close()


@pytest.mark.parametrize("status,words", [("unavailable", "could not be loaded where the dashboard runs"), ("error", "could not be computed")])
@pytest.mark.parametrize("width", ["1440", "390"])
def test_unavailable_and_error_states(dashboard, browser, width, status, words):
    data = {r: {"status": status, "issues": ["x raised ValueError"]} for r in ROUTES}
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES[width], data)
    text = page.inner_text(".ts-page")
    assert text.count(words) >= 6 and "What to do first" in text
    assert page.locator("[role=meter]").count() == 0  # no invented figures
    shot(page, status, width)
    assert_sane(page, problems, width)
    ctx.close()


def test_unreachable_api(dashboard, browser):
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES["390"], OK, fail=ROUTES)
    assert page.inner_text(".ts-page").count("Could not reach the dashboard") == 6
    assert_sane(page, problems, "390", ignore=("500",))  # the failed requests are the point of the test
    ctx.close()


@pytest.mark.parametrize("width", ["1440", "390"])
def test_empty_state(dashboard, browser, width):
    empty = payloads(
        overview={**OK["overview"], "today": {**PERIOD, "calls": 0}, "week": {**PERIOD, "calls": 0}},
        recommendations={**OK["recommendations"], "recommendations": []},
        context={**CHAT_SOON, "status": "unknown", "context_tokens": None, "pct": None, "session": None, "profile": None, "chats": []},
        tools={**OK["tools"], "tool_results": 0, "tools": [], "terminal_families": []},
        waste={**OK["waste"], "findings": []}, windows={**OK["windows"], "routes": {}})
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES[width], empty)
    text = page.inner_text(".ts-page")
    for s in ("No change is suggested", "Not measured yet", "No model calls recorded in the last 7 days", "No tool results recorded",
              "No waste patterns found", "No routes with recorded usage"):
        assert s in text, s
    assert "Unknown" in text and page.locator("[role=meter]").get_attribute("aria-valuenow") is None  # unknown is not 0%
    shot(page, "empty", width)
    assert_sane(page, problems, width)
    ctx.close()


def test_limit_known_shows_percent_and_reserve(dashboard, browser):
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES["1024"], OK)
    text = page.inner_text(".ts-page")
    assert "3M of 10M (30%)" in text and "60M of 100M (60%)" in text and "background work may use up to 45%" in text
    assert page.locator("[role=meter][aria-label='Last 5 hours used']").first.get_attribute("aria-valuenow") == "30"
    ctx.close()


@pytest.mark.parametrize("status,label,pct,tokens", [("handoff now", "Hand off now", 95, 152_000), ("ok", "OK", 20, 32_000)])
def test_context_statuses(dashboard, browser, status, label, pct, tokens):
    main = {**OK["context"]["chats"][0], "status": status, "pct": pct, "context_tokens": tokens}
    data = payloads(context={**OK["context"], "status": status, "pct": pct, "context_tokens": tokens, "chats": [main]})
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES["1440"], data)
    assert label in page.locator(".ts-ctx-sec").inner_text()
    assert page.evaluate("document.querySelector('.ts-ctx-sec').classList.contains('ts-ctx-hot')") == (status != "ok")
    assert_sane(page, problems, "1440")
    ctx.close()


def test_real_routes_unmocked(dashboard, browser):
    """The isolated host's throwaway home has no v2 data; whatever the real backend answers must render without errors."""
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES["1440"])
    text = page.inner_text(".ts-page")
    assert "Could not reach the dashboard" not in text and "What to do first" in text
    assert "Use the local CLI for shared outcomes and experiments." in text
    assert_sane(page, problems, "1440")
    ctx.close()


@pytest.mark.parametrize("theme", ["Ros", "Mono", "Cyberpunk"])
def test_other_host_themes(dashboard, browser, theme):
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES["1440"], OK)
    page.get_by_role("button", name="Switch theme").click()
    page.get_by_text(theme, exact=False).first.click()
    page.wait_for_timeout(400)
    shot(page, f"theme-{theme.lower()}", "1440")
    assert_sane(page, problems, "1440")
    ctx.close()


def test_over_100_percent_names_the_cap_and_clamps_the_bar(dashboard, browser):
    main = {**OK["context"]["chats"][0], "status": "handoff now", "pct": 128, "context_tokens": 205_000}
    data = payloads(context={**OK["context"], "status": "handoff now", "pct": 128, "context_tokens": 205_000, "chats": [main]})
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES["390"], data)
    text = page.locator(".ts-ctx-sec").inner_text()
    assert "128" in text and "of the 160K cap" in text and "not a hard limit" in text and "past the compression cap" in text and "nearly full" not in text and "205,000 of 160,000 tokens" in text
    meter = page.locator("[role=meter][aria-label='Context used in your main chat']")
    assert meter.get_attribute("aria-valuenow") == "100" and "128% of the 160,000 token cap" in meter.get_attribute("aria-valuetext")
    assert page.evaluate("document.querySelector('.ts-ctx-sec .ts-meter-fill').getBoundingClientRect().width <= document.querySelector('.ts-ctx-sec .ts-meter').getBoundingClientRect().width")
    assert_sane(page, problems, "390")
    ctx.close()


def test_stale_main_does_not_run_hot_and_a_client_clock_decides(dashboard, browser):
    old = {**OK["context"]["chats"][0], "status": "handoff now", "pct": 95, "context_tokens": 152_000, "age_s": 5, "started_at": time.time() - 8 * 3600}
    data = payloads(context={**OK["context"], "status": "handoff now", "pct": 95, "chats": [old]})  # server status/age are stale on purpose
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES["1440"], data)
    text = page.locator(".ts-ctx-sec").inner_text()
    assert "Hand off now" not in text and "Do this" not in text and "idle, last active 8 h ago" in text
    assert not page.evaluate("document.querySelector('.ts-ctx-sec').classList.contains('ts-ctx-hot')")
    assert_sane(page, problems, "1440")
    ctx.close()


def test_null_windows_missing_reserve_and_nan_percent(dashboard, browser):
    win = {**OK["windows"], "routes": {"a": {"5h": None, "week": {"used": 5, "peak_in_data": 5, "limit": 10, "pct_of_limit": None}}, "b": None}}
    del win["interactive_reserve"]
    bad = {**OK["context"]["chats"][1], "pct": None, "context_tokens": None}
    data = payloads(windows=win, context={**OK["context"], "chats": [OK["context"]["chats"][0], bad]})
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES["1024"], data)
    text = page.inner_text(".ts-page")
    assert "Interactive reserve not reported" in text and "NaN" not in text and "undefined" not in text
    assert_sane(page, problems, "1024")
    ctx.close()


@pytest.mark.parametrize("width", ["1440", "390"])
def test_waste_collapses_to_one_line_when_everything_is_listed(dashboard, browser, width):
    kinds = [f["kind"] for f in OK["waste"]["findings"]]
    recs = [{**OK["recommendations"]["recommendations"][0], "kind": k, "rank": i + 1} for i, k in enumerate(kinds)]
    data = payloads(recommendations={**OK["recommendations"], "recommendations": recs})
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES[width], data)
    assert page.locator("section[aria-labelledby=ts-waste]").count() == 0
    one = page.locator(".ts-oneline")
    assert "none beyond what is listed under What to do first" in one.inner_text() and one.bounding_box()["height"] < 60
    shot(page, "waste-listed", width)
    assert_sane(page, problems, width)
    ctx.close()


def test_hidden_context_rec_renumbers_from_one(dashboard, browser):
    main = {**OK["context"]["chats"][0], "status": "ok", "pct": 20, "context_tokens": 32_000}
    recs = [{"rank": 1, "kind": "context", "title": "Hand off the chat", "confidence": "measured", "evidence": {}, "action": "x"},
            *[{**r, "rank": r["rank"] + 1} for r in OK["recommendations"]["recommendations"]]]
    data = payloads(context={**OK["context"], "status": "ok", "pct": 20, "context_tokens": 32_000, "chats": [main]},
                    recommendations={**OK["recommendations"], "recommendations": recs})
    ctx, page, problems = open_page(browser, dashboard["base"], SIZES["1440"], data)
    assert page.locator(".ts-first .ts-rank").inner_text() == "1" and "Recommendation 1:" in page.locator(".ts-first-title").inner_text()
    assert page.locator(".ts-first-title").inner_text().endswith("home folder") and "Hand off the chat" not in page.inner_text(".ts-page")
    assert page.locator(".ts-first-sec .ts-rest .ts-rank").all_inner_texts() == ["2", "3"]
    ctx.close()
