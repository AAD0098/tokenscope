// @vitest-environment jsdom
// Runtime-registration proof for desktop/plugin.js through the Desktop app's real loader pipeline.
// Not run by pytest: copy into <hermes-agent>/apps/desktop/src/contrib/ and run
//   TS_PLUGIN=<repo>/desktop/plugin.js node_modules/.bin/vitest run src/contrib/runtime-registration.test.tsx
// then delete the copy. Fixtures are the invented payloads of tests/test_dashboard_render.py (OK), JSON-dumped.
import { readFileSync } from 'node:fs'

import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type * as HermesModule from '@/hermes'

import { registry } from './registry'
import { loadRuntimePlugin, unloadRuntimePlugin } from './runtime-loader'
import { routeBlobImportsToDataUrls } from './runtime-loader.test-helpers'

const OK = {"overview": {"status": "ok", "scope": {"mode": "profile", "profile": "default", "combined_available": false}, "label": "proxy, not billing", "week_days": 7, "today": {"calls": 357, "weighted": 5434511, "prev_weighted": 2439363, "change_pct": 123, "by_model": [["model-a", 61], ["model-b", 23], ["model-c", 15]], "by_profile": [["default", 49], ["coder", 37], ["reviewer", 6]], "by_project": [["no project (home folder)", 79], ["project-x", 13], ["project-y", 2]]}, "week": {"calls": 4776, "weighted": 112664445, "prev_weighted": null, "change_pct": null, "by_model": [["model-a", 61], ["model-b", 23], ["model-c", 15]], "by_profile": [["default", 49], ["coder", 37], ["reviewer", 6]], "by_project": [["no project (home folder)", 79], ["project-x", 13], ["project-y", 2]]}}, "recommendations": {"status": "ok", "scope": {"mode": "profile", "profile": "default", "combined_available": false}, "days": 7, "label": "proxy, not billing", "note": "rule-based from measured data; no savings are promised", "recommendations": [{"rank": 1, "kind": "home_folder", "title": "Most usage comes from chats opened in the home folder", "confidence": "measured", "evidence": {"home_folder_share_pct": 87, "weighted_units": 98038016, "label": "proxy, not billing"}, "action": "Open chats inside the project folder so context and tools stay scoped to it."}, {"rank": 2, "kind": "tool_reread", "title": "One tool dominates re-read context", "confidence": "estimate", "evidence": {"tool": "terminal", "reread_tokens": 76188565, "share_pct": 59, "upper_bound": true}, "action": "Ask this tool for narrower results, or move its output out of the chat."}, {"rank": 3, "kind": "idle_gap_cache_rebuilds", "title": "Chats left idle had to rebuild their cache", "confidence": "measured", "evidence": {"rebuilds": 20, "cache_write_tokens": 4910451, "worst_gap": ">1h"}, "action": "Hand off or batch the work so a session is not left idle past the cache lifetime."}]}, "context": {"cap": 160000, "handoff_soon": 120000, "handoff_now": 150000, "stale_s": 21600, "status": "handoff soon", "context_tokens": 127000, "pct": 79, "session": "f90963eb", "profile": "default", "chats": [{"cap": 160000, "handoff_soon": 120000, "handoff_now": 150000, "stale_s": 21600, "profile": "default", "main": true, "status": "handoff soon", "context_tokens": 127000, "pct": 79, "session": "f90963eb", "age_s": 240, "started_at": 1796994101.4734116}, {"cap": 160000, "handoff_soon": 120000, "handoff_now": 150000, "stale_s": 21600, "profile": "coder", "main": false, "status": "ok", "context_tokens": 41000, "pct": 26, "session": "a1b2c3d4", "age_s": 5400, "started_at": 1796988941.4734135}, {"cap": 160000, "handoff_soon": 120000, "handoff_now": 150000, "stale_s": 21600, "profile": "frontend", "main": false, "status": "idle", "context_tokens": 205000, "pct": 128, "session": "0f0e0d0c", "age_s": 90000, "started_at": 1796904341.4734142}, {"cap": 160000, "handoff_soon": 120000, "handoff_now": 150000, "stale_s": 21600, "profile": "researcher", "main": false, "status": "idle", "context_tokens": 224000, "pct": 140, "session": "0f0e0d0d", "age_s": 400000, "started_at": 1796594341.4734147}]}, "tools": {"status": "ok", "days": 7, "note": "result tokens = chars/4 (estimate)", "terminal_note": "family = first command word only", "tool_results": 4396, "bounded_results": 50, "cce_calls": 2, "cce_calls_terminal": 2, "cce_calls_mcp": 0, "tools": [{"tool": "terminal", "calls": 2335, "result_tokens": 1787830, "reread_tokens": 76188565, "max_result_tokens": 13204, "upper_bound_calls": 2309, "upper_bound": true}, {"tool": "read_file", "calls": 291, "result_tokens": 672700, "reread_tokens": 3100000, "max_result_tokens": 9000, "upper_bound_calls": 0, "upper_bound": false}], "terminal_families": [{"family": "cat", "calls": 262, "result_tokens": 565624, "reread_tokens": 26702217, "upper_bound_calls": 262, "upper_bound": true}]}, "waste": {"status": "ok", "days": 7, "heuristic_note": "unreferenced results are a heuristic", "estimate_note": "tokens are chars/4 or ledger counts: estimates", "findings": [{"what": "idle gap cache rebuilds", "kind": "idle_gap_cache_rebuilds", "count": 20, "tokens": 4910451, "worst": ">1h", "heuristic": false, "fix": "hand off / batch work so the session does not sit idle past the cache lifetime"}, {"what": "unreferenced large results", "kind": "unreferenced_large_results_heuristic", "count": 3, "tokens": 90000, "worst": "read_file", "heuristic": true, "fix": "limit output before it enters context"}]}, "windows": {"status": "ok", "label": "proxy, not billing", "interactive_reserve": 0.25, "note": "x", "routes": {"route-with-limit": {"5h": {"used": 3000000, "peak_in_data": 9000000, "limit": 10000000, "pct_of_limit": 30, "background_budget_pct": 45}, "week": {"used": 60000000, "peak_in_data": 60000000, "limit": 100000000, "pct_of_limit": 60, "background_budget_pct": 15}}, "route-no-limit": {"5h": {"used": 73677, "peak_in_data": 374008, "limit": "unknown", "pct_of_limit": "unknown", "background_budget_pct": "unknown"}, "week": {"used": 950289, "peak_in_data": 950289, "limit": "unknown", "pct_of_limit": "unknown", "background_budget_pct": "unknown"}}}}}
const calls: string[] = []
let mode: 'fail' | 'ok' = 'ok'

vi.mock('@/hermes', async importActual => ({
  ...(await importActual<typeof HermesModule>()),
  pluginRest: async (id: string, path: string) => {
    calls.push(id + path)

    if (mode === 'fail') {
      throw new Error('HTTP 404')
    }

    return (OK as Record<string, unknown>)[path.replace(/^\//, '').split('?')[0]]
  }
}))

const source = () => readFileSync(process.env.TS_PLUGIN!, 'utf8')
const page = () => registry.getArea('routes').find(c => (c.data as { path?: string })?.path === '/tokenscope')!
const navRow = () => registry.getArea('sidebar.nav').find(c => (c.data as { path?: string })?.path === '/tokenscope')

afterEach(() => {
  cleanup()
  unloadRuntimePlugin('tokenscope')
})

describe('tokenscope desktop half', () => {
  it('registers a page and a nav row after Kanban and renders the v2 content', async () => {
    const restore = routeBlobImportsToDataUrls()

    try {
      expect(await loadRuntimePlugin(source(), 'tokenscope')).toBe('tokenscope')
      expect(navRow()?.order).toBe(51)
      expect((navRow()?.data as { label: string }).label).toBe('TokenScope')
      render((page() as unknown as { render: () => never }).render())
      await screen.findByText('Where your Hermes usage goes (proxy)')
      await screen.findByText(/Profile default only\./)
      expect(screen.queryByRole('group', { name: 'Profiles to include' })).toBeNull()  // no combined choice unless the host allows it
      await screen.findByText('Most usage comes from chats opened in the home folder')
      await screen.findByText('Hand off soon')
      await screen.findByText(/CCE \(code search\) calls/)
      await screen.findByText('Subscription windows')
      expect(calls.every(c => c.startsWith('tokenscope/') && !/all=|profile=|scope=/.test(c))).toBe(true)
      expect(document.body.textContent).not.toMatch(/\$\d/)
      unloadRuntimePlugin('tokenscope')
      expect(navRow()).toBeUndefined()
      expect(document.getElementById('tokenscope-desktop-style')).toBeNull()
    } finally {
      restore()
    }
  })

  it('shows an error state in every section when the backend half is off', async () => {
    mode = 'fail'
    const restore = routeBlobImportsToDataUrls()

    try {
      await loadRuntimePlugin(source(), 'tokenscope')
      render((page() as unknown as { render: () => never }).render())
      await waitFor(() => expect(screen.getAllByRole('alert').length).toBeGreaterThanOrEqual(5))
      expect(screen.getAllByRole('alert')[0].textContent).toMatch(/Could not reach TokenScope/)
    } finally {
      mode = 'ok'
      restore()
    }
  })
})
