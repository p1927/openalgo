import { expect, test, type Browser } from '@playwright/test'
import { ensureAuthenticated } from './fixtures/live-backend-auth'

/**
 * Real (non-mocked) E2E coverage for openalgo/frontend's actual trading
 * screens — order placement, positions, option chain, strategy builder.
 * See `.claude/backlog/items/2026-08-28-openalgo-e2e-trading-surface.md`
 * for why these had zero coverage before this file, and
 * `e2e/fixtures/live-backend-auth.ts` for the safety contract this suite
 * depends on (stock_simulator broker only — never a real broker).
 *
 * This suite requires a REAL running backend + frontend, unlike the other
 * 4 specs in this directory (which only need `npm run dev`'s frontend and
 * never authenticate). Point it at an isolated scratch OpenAlgo instance:
 *   - its own SQLite DB files (fresh — the /setup wizard runs once)
 *   - `.env` with `VALID_BROKERS='stock_simulator'`
 *   - backend on the port this project's baseURL proxies to (5001 by
 *     default per `frontend/vite.config.ts` — override both the backend
 *     port (`OPENALGO_BACKEND_URL` for the Vite dev-server proxy) and this
 *     suite's target (`PLAYWRIGHT_BASE_URL` in
 *     `playwright.config.ts`; there is no separate web-server port variable) to run against an independently-launched
 *     scratch instance without colliding with a real `trade dev` on 5001)
 *
 * Master-contract + tick-data plumbing: run this suite through
 * `scripts/openalgo_e2e_scratch_stack.py` (Trade root), which starts a private
 * `stock_simulator` (own state dir and replay clock), a private OpenAlgo (own DBs, `.env` via
 * `OPENALGO_ENV_FILE`, `VALID_BROKERS='stock_simulator'`) and its own Vite server on free ports,
 * then runs this file. The master contract is built from the HF replay parquet bundle
 * (`NSE_REPLAY_DATA_ROOT`, read-only) and quotes come from that private simulator, so nothing
 * shared with `trade dev`/`trade release` is read or mutated.
 *
 * Authenticates ONCE in `beforeAll` and shares the resulting storage state
 * across every test in this file, rather than logging in per-test — partly
 * for speed, but mainly because the real backend's own
 * `LOGIN_RATE_LIMIT_MIN = "5 per minute"` throttle (a real security control,
 * not a test artifact) trips after only a handful of fresh logins in quick
 * succession.
 *
 * Opt-in: the whole suite skips unless `OPENALGO_E2E_LIVE_BACKEND` is set.
 * The ci.yml `frontend-e2e` job runs plain `npm run e2e` and starts only the
 * frontend dev server, with no authenticated backend, so there it reports as
 * skipped instead of failing on login. It stays a local/nightly check: the replay
 * parquet it needs is ~2 GB and not checked in. Run it via:
 *   python scripts/openalgo_e2e_scratch_stack.py   (from the Trade root)
 */

async function loginStorageState(browser: Browser, baseURL: string | undefined) {
  const context = await browser.newContext({ baseURL })
  const page = await context.newPage()
  await ensureAuthenticated(page)
  const storageState = await context.storageState()
  await context.close()
  return storageState
}

test.describe('Trading surface (live sandbox backend)', () => {
  // `storageState` below re-authenticates once per TEST by default, which is
  // fine under a single worker but races under this project's default
  // `fullyParallel` config: multiple workers each open a fresh
  // browser/setup/login/broker-connect sequence against the same freshly
  // created scratch account at the same time, and the real backend's own
  // session/DB writes aren't safe against that (confirmed 2026-09-05: this
  // file's 5 tests pass reliably with `--workers=1` but flake under the
  // default worker count with a `waitForURL('**/dashboard')` timeout mid
  // setup/login). `mode: 'serial'` keeps this file's tests on one worker
  // without needing a separate CI-only `workers: 1` override for the whole
  // suite.
  test.describe.configure({ mode: 'serial' })

  // Opt-in only. This suite needs a real, authenticated scratch backend (see
  // the file header). Plain `npm run e2e` includes ci.yml's frontend-e2e job,
  // which starts only the Vite dev server. There the suite reports as
  // skipped, visibly, rather than failing on the /login redirect.
  test.skip(
    !process.env.OPENALGO_E2E_LIVE_BACKEND,
    'needs a live scratch OpenAlgo backend: set OPENALGO_E2E_LIVE_BACKEND=1 (see file header)'
  )

  // Log in once per worker and reuse the state: `storageState` as a fixture runs per TEST, and six
  // logins inside a minute trip the backend's LOGIN_RATE_LIMIT_MIN ("5 per minute").
  let loggedIn: ReturnType<typeof loginStorageState> | undefined
  test.use({
    storageState: async ({ browser, baseURL }, use) => {
      loggedIn ??= loginStorageState(browser, baseURL)
      await use(await loggedIn)
    },
  })

  test('positions screen loads real backend data', async ({ page }) => {
    await page.goto('/positions')
    await page.waitForLoadState('domcontentloaded')

    // Real backend call — no route mocking. A fresh sandbox account has
    // no open positions, so assert the real empty-state OR a real table,
    // whichever the backend actually returns, rather than asserting one
    // fixed shape (which would only be true for a fresh instance).
    const table = page.locator('table')
    const emptyState = page.getByText(/no (open )?positions/i)
    await expect(table.or(emptyState).first()).toBeVisible({ timeout: 15000 })

    // Real broker/mode chrome from the actual sandbox session — proves this
    // rendered from a genuinely authenticated, broker-connected backend call
    // rather than a static/error shell.
    await expect(page.getByTestId('navbar-row').getByText('stock_simulator')).toBeVisible()

    // No client-side crash / unhandled rejection surfaced as a visible error
    // boundary.
    await expect(page.getByText(/something went wrong/i)).toHaveCount(0)
  })

  test('trading (charting terminal) screen reaches an authenticated, connected state', async ({
    page,
  }) => {
    const consoleErrors: string[] = []
    page.on('console', (msg) => {
      if (msg.type() === 'error') consoleErrors.push(msg.text())
    })

    await page.goto('/trading')
    await page.waitForLoadState('domcontentloaded')

    // Real backend calls: /api/websocket/apikey + /api/websocket/config.
    // A logged-in, broker-connected session always has an API key
    // (auto-generated at /setup), so the "no API key" empty state must
    // NOT appear — if it does, the real auth/broker-connect chain above
    // silently failed.
    await expect(page.getByText(/no api key found for charting/i)).toHaveCount(0, {
      timeout: 15000,
    })

    // The chart toolbar's symbol search (ChartPane.tsx) is real chrome present once the terminal
    // mounts. (An older "Layout" text selector no longer exists in the toolbar.)
    await expect(page.getByRole('button', { name: 'Search symbol' })).toBeVisible({ timeout: 15000 })

    const seriousErrors = consoleErrors.filter(
      (e) => !/favicon|ResizeObserver|Websocket.*reconnect/i.test(e)
    )
    expect(seriousErrors, `Unexpected console errors: ${seriousErrors.join('\n')}`).toEqual([])
  })

  test('option chain screen renders a real strike ladder with live prices', async ({ page }) => {
    // Playwright pages are real, focused browser tabs (unlike this suite's
    // own debugging via the Claude Browser MCP pane, which reports
    // document.visibilityState as 'hidden' even when focused) — the app's
    // polling hooks gate on page visibility (`pauseWhenHidden`), so a real
    // Playwright run is the only way this ever fetches at all.
    await page.bringToFront()
    await page.goto('/optionchain')
    await page.waitForLoadState('domcontentloaded')

    await expect(page.getByText(/something went wrong/i)).toHaveCount(0)

    // Real backend call (NIFTY/NFO is the default underlying/exchange) —
    // wait for the real strike ladder to render rather than just the empty
    // loading spinner. A real chain has an ATM-highlighted strike row and
    // numeric CE/PE prices sourced from the scratch instance's real master
    // contract + the shared stock_simulator service's live replay quotes.
    const strikeCell = page.locator('td', { hasText: /^\d{4,6}(\.\d+)?$/ }).first()
    await expect(strikeCell).toBeVisible({ timeout: 20000 })

    // At least one real, positive LTP rendered somewhere in the CE/PE
    // columns — proves actual quote data flowed through, not just empty
    // dashes for every leg.
    const ceOrPePrice = page.locator('td, div').filter({ hasText: /^\d+\.\d{2}$/ })
    await expect(ceOrPePrice.first()).toBeVisible({ timeout: 20000 })
  })

  test('option chain: places a real sandbox BUY order via the CE Buy button', async ({
    page,
  }) => {
    await page.bringToFront()
    await page.goto('/optionchain')
    await page.waitForLoadState('domcontentloaded')

    const strikeCell = page.locator('td', { hasText: /^\d{4,6}(\.\d+)?$/ }).first()
    await expect(strikeCell).toBeVisible({ timeout: 20000 })

    // The per-leg Buy/Sell "B"/"S" buttons only reveal on hover of their
    // containing row (see OptionChainRow's `group-hover:opacity-100`) — find
    // the row that owns the first visible strike cell and hover it, then
    // click its CE "B" (Buy) button.
    const row = strikeCell.locator('xpath=ancestor::tr[1]')
    await row.hover()
    const buyButton = row.getByRole('button', { name: 'B' }).first()
    await expect(buyButton).toBeVisible({ timeout: 5000 })
    await buyButton.click()

    // PlaceOrderDialog opens with a real symbol/quote — assert its header
    // shows the real (non-mocked) quote fetched for this leg before
    // submitting, then place a MARKET BUY order (the default price type)
    // through OpenAlgo's own Analyzer/sandbox paper-fill engine — never a
    // real broker (see openalgo/CLAUDE.md's stock_simulator invariant).
    const dialog = page.getByRole('dialog')
    await expect(dialog).toBeVisible({ timeout: 10000 })
    const submitButton = dialog.getByRole('button', { name: /Place BUY Order/i })
    await expect(submitButton).toBeEnabled({ timeout: 10000 })
    await submitButton.click()

    // Dialog closes on a successful fill; a failure would leave it open
    // with a toast error instead.
    await expect(dialog).toBeHidden({ timeout: 15000 })

    // Confirm the real fill actually landed — Orderbook shows the new
    // order, and Positions reflects the resulting open position. Both are
    // real backend reads against the same sandbox account, not assertions
    // on client-side state alone.
    await page.goto('/orderbook')
    await page.waitForLoadState('domcontentloaded')
    await expect(page.getByText('BUY').first()).toBeVisible({ timeout: 15000 })

    await page.goto('/positions')
    await page.waitForLoadState('domcontentloaded')
    await expect(page.locator('table')).toBeVisible({ timeout: 15000 })
  })

  test('trading: places a real sandbox BUY order via the chart canvas BUY button', async ({
    page,
  }) => {
    // The replay bundle records intraday bars only for the indices (quote-only, no orders), so
    // chart a tradable equity on the daily interval, where its recorded day exists.
    // CNC, not the default MIS: the sandbox refuses MIS after its 15:15 square-off, and the
    // replay clock loops through the session, so MIS would pass or fail by time of day.
    await page.addInitScript(() => {
      localStorage.setItem('oa-trading-p0-interval', 'D')
      localStorage.setItem('oa-trading-p0-product', 'CNC')
    })
    await page.goto('/trading')
    await page.waitForLoadState('domcontentloaded')

    // Load a symbol the scratch master contract has (the SELL/qty/BUY panel only exists for a
    // tradable symbol): Search symbol -> type -> Enter loads the highlighted row.
    await page.getByRole('button', { name: 'Search symbol' }).click()
    await page.getByRole('textbox', { name: 'Search symbol' }).fill('RELIANCE')
    await page.locator('button[data-idx="0"]').click()

    // The panel is drawn on the chart's canvas, not the DOM, so click by coordinates relative to
    // the canvas box. The geometry mirrors terminal.ts (BuySellButtons scale 0.72, margin 14/44,
    // top-left) and openalgo-charts' layout: button 74, qty chip 40, height 42 (all x scale),
    // 1px gaps, origin at the plot's top-left.
    const canvas = page.locator('canvas').last()
    await expect(canvas).toBeVisible({ timeout: 20000 })
    const scale = 0.72
    const buyX = 14 + 74 * scale + 40 * scale + 2 + (74 * scale) / 2
    const buyY = 44 + (42 * scale) / 2
    await page.waitForTimeout(3000) // let the first bars + mark price paint the panel
    await canvas.click({ position: { x: buyX, y: buyY } })

    // One-Click is off by default, so the canvas BUY opens the same ticket the option chain uses.
    const dialog = page.getByRole('dialog')
    await expect(dialog).toBeVisible({ timeout: 10000 })
    const submitButton = dialog.getByRole('button', { name: /Place BUY Order/i })
    await expect(submitButton).toBeEnabled({ timeout: 10000 })
    await submitButton.click()
    await expect(dialog).toBeHidden({ timeout: 15000 })

    // Confirm the fill through fresh backend reads, as the option-chain order test does.
    await page.goto('/orderbook')
    await page.waitForLoadState('domcontentloaded')
    await expect(page.getByText('RELIANCE').first()).toBeVisible({ timeout: 15000 })
    await page.goto('/positions')
    await page.waitForLoadState('domcontentloaded')
    await expect(page.getByText('RELIANCE').first()).toBeVisible({ timeout: 15000 })
  })

  test('strategy builder: resolves a real chain and adds a leg at the live ATM strike', async ({
    page,
  }) => {
    await page.bringToFront()
    await page.goto('/strategybuilder')
    await page.waitForLoadState('domcontentloaded')

    await expect(page.getByText(/something went wrong/i)).toHaveCount(0)

    // StrategyBuilder shows a marketing/empty-state landing page until a
    // strategy exists — start one from a real template rather than driving
    // the draw-mode canvas, so this test exercises the manual leg builder
    // (ManualLegBuilder.tsx) wired to the real, live-resolved option chain.
    const getStarted = page.getByRole('button', { name: /new strategy|get started|start building/i })
    if (await getStarted.first().isVisible({ timeout: 5000 }).catch(() => false)) {
      await getStarted.first().click()
    }

    // "Add Buy" only enables once the manual leg builder has resolved a
    // real contract for the currently-selected underlying/expiry/strike
    // (`canAdd` in ManualLegBuilder.tsx) — i.e. once the same real
    // master-contract + live-quote data the option chain test above
    // exercised has round-tripped through this screen's own chain-resolution
    // path too.
    const addBuyButton = page.getByRole('button', { name: /Add Buy/i })
    await expect(addBuyButton).toBeVisible({ timeout: 20000 })
    await expect(addBuyButton).toBeEnabled({ timeout: 20000 })
    await addBuyButton.click()

    // A leg backed by a real contract shows the real per-lot size (NIFTY's
    // is 65 — see trade_integrations.stock_simulator.master_contract's
    // UNDERLYING_META, the single source of truth this screen's multiplier
    // auto-fill reads from) rather than a placeholder value.
    await expect(page.getByText(/65/).first()).toBeVisible({ timeout: 15000 })
  })
})
