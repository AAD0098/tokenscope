"""The Hermes DESKTOP half (desktop/plugin.js): static contract checks.

The Electron app cannot run here, so this proves what a text read can: a default-exported HermesPlugin with the right id,
the two contributions (a /tokenscope page and a sidebar row right under Kanban), only allow-listed imports, the Hermes
host's own admission lint (hermes_cli/plugin_validate_desktop.py, skipped when no checkout), and the product rules
(proxy, not billing; no dollar figures). The runtime registration is covered by tests/desktop/runtime-registration.test.tsx.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SRC = (REPO / "desktop" / "plugin.js").read_text(encoding="utf-8")
AGENT = Path(os.environ.get("HERMES_AGENT_DIR", Path.home() / "AppData/Local/hermes/hermes-agent"))
KANBAN_NAV_ORDER = 50  # apps/desktop/src/plugins/kanban/plugin.tsx


def test_default_export_is_the_tokenscope_plugin():
    assert re.search(r"export default \{\s*id: 'tokenscope',", SRC)
    assert "register(ctx)" in SRC


def test_registers_a_page_and_a_nav_row_right_under_kanban():
    assert re.search(r"area: 'routes',[^}]*path: '/tokenscope'", SRC)
    nav = re.search(r"area: 'sidebar\.nav', order: (\d+), data: \{([^}]*)\}", SRC)
    assert nav, "no sidebar.nav contribution"
    # the registry sorts ascending; the first integer above Kanban's order is the row directly beneath it
    assert int(nav.group(1)) == KANBAN_NAV_ORDER + 1
    assert "label: 'TokenScope'" in nav.group(2) and "path: '/tokenscope'" in nav.group(2) and "codicon: 'graph'" in nav.group(2)


def test_imports_stay_inside_the_sdk_allowlist():
    specs = re.findall(r"^import [^\n]*? from '([^']+)'", SRC, re.M)
    assert specs and all(s == "@hermes/plugin-sdk" or s == "react" or s.startswith("react/") for s in specs), specs
    assert not re.search(r"\bimport\(|\beval\(|new Function\(|<script", SRC)


def test_reads_only_the_plugins_own_routes_via_ctx_rest():
    assert "ctx.rest(path)" in SRC and "fetch(" not in SRC and "hermesDesktop" not in SRC
    for route in ("recommendations", "context", "overview", "tools", "waste", "windows"):
        assert f'useApi("{route}' in SRC


def test_product_rules_survive_the_port():
    assert "proxy, not billing" in SRC and "up to" in SRC.lower() and "CCE (code search) calls" in SRC
    assert not re.search(r"\$\s?\d|\bsavings?\b.*\bsave\b|USD|dollar", SRC)
    assert "prefers-reduced-motion" in SRC
    # colours come from the desktop's tokens, not invented hex values
    start = SRC.index("const CSS = `") + len("const CSS = `")
    css = SRC[start:SRC.index("\n`\n", start)]
    assert "var(--ui-text-primary)" in css and "var(--ui-text-secondary)" in css and "var(--ui-bg-card)" in css
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b", css)


def test_host_admission_lint_is_clean():
    if not (AGENT / "hermes_cli" / "plugin_validate_desktop.py").is_file():
        pytest.skip("no Hermes checkout")
    sys.path.insert(0, str(AGENT))
    try:
        from hermes_cli.plugin_validate_desktop import desktop_review_findings, desktop_surface_findings
    finally:
        sys.path.remove(str(AGENT))
    assert desktop_surface_findings(SRC) == []
    assert desktop_review_findings(SRC) == []


def test_web_dashboard_tab_sits_after_kanban():
    manifest = json.loads((REPO / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["tab"] == {"path": "/tokenscope", "position": "after:kanban"}


def test_safe_maps_null_and_undefined_to_empty():
    assert re.search(r'const safe = \(s\) => \{\s*const t = String\(s == null \? "" : s\)', SRC)  # == null: null AND undefined


def test_every_server_string_goes_through_safe():
    for bad in (r", first\.title\)", r"(?<!safe\()first\.action\)", r", r\.title\)", r"(?<!safe\()\br\.action\)", r"h\(\"p\", null, d\.\w*note\)",
                r"\}, c\.profile\)", r"\+ c\.profile \+", r"\+ p\.profile \+", r"\}, r\[nameKey\]\)", r"\}, name\)", r"\}, n\)"):
        assert not re.search(bad, SRC), bad


@pytest.mark.parametrize("path", ["desktop/plugin.js", "dashboard/dist/index.js"])
def test_pages_stay_in_the_active_profile_unless_the_user_picks_combined(path):
    """Both pages describe "this profile's" usage: neither may send all=1 or a profile name; combining is a toggle that
    only appears when the server says the host allows it, and switching scope drops the previous scope's report."""
    src = (REPO / path).read_text(encoding="utf-8")
    code = re.sub(r"//[^\n]*", "", src)
    assert "all=1" not in code and "profile=" not in code
    assert src.count('"scope=combined"') == 1 and "combined_available" in src and "Profiles to include" in src
    # On a scope switch the previous scope's report is never kept; a remembered payload is painted only for the scope
    # this mount's own /context answer reported (behaviour: test_use_api_behaviour.py).
    assert "(p.scope === scope && p.data) || null" in src and "whoOf(rem) === verified" in src
    assert re.search(r'const url = "/" \+ path \+ \(scope === "combined"', src)


@pytest.mark.parametrize("path", ["desktop/plugin.js", "dashboard/dist/index.js"])
def test_revisits_paint_remembered_data_and_revalidate_without_persisting_it(path):
    """Reopening paints the last payload from memory (never storage), a stale server answer (data_age_s) is followed
    by one refresh=1 request that joins the server's recomputation, the Refresh button asks for refresh=1, and a
    payload is painted only for the profile the server just confirmed."""
    src = (REPO / path).read_text(encoding="utf-8")
    code = re.sub(r"//[^\n]*", "", src)
    assert "localStorage" not in code and "sessionStorage" not in code and "indexedDB" not in code
    assert "const lastPayload = new Map()" in code and "LAST_MAX" in code
    assert 'typeof data.data_age_s === "number"' in code and code.count('"refresh=1"') == 2
    assert "seqOf.get(url) === my" in code  # a late answer never replaces a newer remembered one


@pytest.mark.parametrize("path", ["desktop/plugin.js", "dashboard/dist/index.js"])
def test_primary_sections_are_requested_before_the_analytics(path):
    """context, overview and windows read only the ledger; the four scan-backed analytics wait until those answered,
    so a large history never queues the first paint behind them in the same server process."""
    src = (REPO / path).read_text(encoding="utf-8")
    assert "if (wait) return" in src and "[url, nonce, scope, wait]" in src
    assert 'const held = ![ctx, ov, win].every((r) => r.n === nonce && r.phase !== "loading");' in src
    for name in ("recommendations", "tools", "waste", "optimise"):
        assert re.search(r'useApi\("' + name + r'\?days=" \+ DAYS, nonce, scope, held, verified\)', src), name
    for name in ("context", "overview", "windows"):
        assert not re.search(r'useApi\("' + name + r'[^)]*held\)', src), name
