import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import path from 'path'
import { chartNumbersInIndia } from './vite/chartNumbers'
import { dashboardNumbersInIndia } from './vite/dashboardNumbers'

// https://vite.dev/config/
// Backend origin the dev-server proxy rules below forward to. Hardcoded to
// the real `trade dev` port (5001) by default so normal dev/`trade dev`
// usage is unchanged -- override with OPENALGO_BACKEND_URL to point a
// second, independently-launched Vite dev server (e.g. for an isolated
// scratch/E2E-test OpenAlgo backend on its own port) without touching this
// file. See `.claude/backlog/items/2026-09-05-openalgo-e2e-order-placement-and-deep-chain-coverage.md`
// for the scratch-instance E2E suite that needs this.
const BACKEND_URL = process.env.OPENALGO_BACKEND_URL || 'http://localhost:5001'

export default defineConfig(({ command }) => ({
  // Serve this SPA under the gateway path /apps/openalgo/ — but only for the
  // BUILD (`vite build`, `command === 'build'`). The prebuilt dist/ bundle
  // is served by Flask at both the bare origin (`:5001/`) and the gateway
  // prefix (`:8080/apps/openalgo/...`) via a Flask middleware that strips
  // `/apps/openalgo/` server-side before routing — but that stripping only
  // rewrites what Flask sees, not the browser's actual URL, so the SPA's
  // `<BrowserRouter>` (no `basename` set — it assumes it always runs at
  // root) only works because Flask always serves the *document* at root
  // and merely serves *assets* under the prefix. Setting `base` makes the
  // emitted asset paths prefix-aware so the browser resolves them under
  // either host: with default Vite base `/`, asset paths come out as
  // `/assets/index-...js`, which 404s when served under the gateway.
  //
  // The dev server (`vite`/`vite dev`, `command === 'serve'`, launched by
  // stack_start_openalgo_ui in scripts/stack_lib.sh for `trade dev`) has no
  // build-time asset-prefix problem to solve — it serves modules on demand.
  // But it DOES enforce `base` on the document itself: hitting bare `/`
  // 302-redirects to `/apps/openalgo/`, which breaks the same basename-less
  // router (the SPA's own NotFound route renders, since `BrowserRouter`
  // doesn't recognize `/apps/openalgo/` as a known path). Keeping `base: '/'`
  // in dev serves the document at root, matching how Flask already does it,
  // so `trade dev`'s Vite server can be embedded the same way Flask is.
  base: command === 'build' ? '/apps/openalgo/' : '/',
  plugins: [
    react(),
    tailwindcss(),
    dashboardNumbersInIndia(),
    chartNumbersInIndia(),
    // No build-time compression plugin. The .br/.gz variants it used to emit
    // were force-committed with frontend/dist/ by CI, and because compressed
    // output can be neither deflated nor delta-compressed by git, they grew
    // into two thirds of the repository history and tripled clone times.
    // utils/precompress_assets.py regenerates the gzip variants at app
    // startup instead, from the tracked raw assets, in about 30ms once warm.
  ],
  // plotly.js-dist-min's UMD wrapper has an unguarded `global.matchMedia`
  // reference. Vite 8 no longer shims Node's `global` in the browser, so the
  // /tools pages that load Plotly (StrategyBuilder, MaxPain, OI Tracker, etc.)
  // threw "global is not defined". Map `global` to the browser `globalThis`.
  define: {
    global: 'globalThis',
  },
  // Vite 8 pre-bundles dependencies for its dev server without running plugin
  // transforms on them, so the dashboard library would skip its locale switch,
  // and react-components' charts get theirs from the pre-bundling plugins. An
  // excluded package's own dependencies are not discovered, so recharts is
  // named, else react-redux inside it loads a CommonJS shim the browser cannot.
  optimizeDeps: {
    exclude: ['@openuidev/dashboard-library'],
    include: ['@openuidev/dashboard-library > recharts'],
    rolldownOptions: {
      plugins: [chartNumbersInIndia()],
    },
  },
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
      '@openuidev/devtools': path.resolve(__dirname, './src/lib/agent/openuiDevtoolsStub.ts'),
      'lucide-react/dynamicIconImports.mjs': path.resolve(
        __dirname,
        './src/lib/agent/viewIcons.ts'
      ),
    },
  },
  server: {
    port: 5173,
    proxy: {
      // Anchored: a bare '/api' key is a prefix match, which also sent the `/apikey` PAGE to Flask
      // (its built bundle, whose `/apps/openalgo/` assets 404 on the dev server).
      '^/api(/|$)': {
        target: BACKEND_URL,
        changeOrigin: true,
      },
      // `/apikey` is both a page and the data route: only the JSON read and the writes go to Flask.
      '^/apikey$': {
        target: BACKEND_URL,
        changeOrigin: true,
        bypass: (req) => {
          if (req.method === 'GET' && req.headers.accept !== 'application/json') return req.url
        },
      },
      // Data routes that are not under `/<blueprint>/api/`. Each is a path no page uses; without its
      // entry the dev server answers with index.html and the screen fails to load (Playground,
      // sandbox P&L) or the action does nothing.
      '^/(apikey/mode|playground/(api-key|endpoints|collections)|sandbox/(update|reset|mypnl/(api|export))|settings/analyze-mode|security/stats|logs/(export|\\?)|(traffic|latency|analyzer)/export|samco/ip-status)': {
        target: BACKEND_URL,
        changeOrigin: true,
      },
      '/socket.io': {
        target: BACKEND_URL,
        ws: true,
      },
      '/auth': {
        target: BACKEND_URL,
        changeOrigin: true,
      },
      // Setup.tsx's one-time setup-wizard POST goes to a bare `/setup`
      // (see blueprints/core.py's `core_bp.route("/setup", methods=["POST"])`)
      // rather than under `/auth` or `/api`, so neither of those proxy
      // entries covers it. Without this, the request resolves against Vite
      // itself (no such route there) and 404s -- a genuinely fresh scratch
      // instance's setup wizard silently fails through the UI, even though
      // curling the same path straight at Flask works.
      //
      // `/setup` is ALSO a React Router page route (blueprints/react_app.py's
      // `@react_bp.route("/setup")` only exists so Flask doesn't 404 a direct
      // page load before falling through to the SPA), the same collision the
      // blueprint-api regex below documents for `/search`/`/sandbox`/etc. --
      // proxying the bare path unconditionally would send the page's own GET
      // navigation to Flask's `serve_react_app()` catch-all too, which hands
      // back the *built* `dist/index.html` (asset paths prefixed
      // `/apps/openalgo/`, per the `base` comment above) instead of Vite's
      // dev shell, breaking the page load. `bypass` lets only the POST
      // through to Flask; any other method is left for Vite to serve
      // normally.
      '/setup': {
        target: BACKEND_URL,
        changeOrigin: true,
        bypass: (req) => {
          if (req.method !== 'POST') return req.url
        },
      },
      // stock_simulator's connect URL is a relative `/stock_simulator/callback`
      // (see utils/broker_login.py) rather than an absolute HOST_SERVER one,
      // so the browser stays on whatever origin actually served the
      // broker-select page instead of losing its session cookie on a
      // cross-host jump. When the dev shell has switched this pane to this
      // Vite server (see stack/ui-shell/shell.js's devOrigin probe), that
      // relative URL resolves against Vite itself, which has no such
      // route -- it falls through to the SPA's own NotFound page instead of
      // reaching Flask. Proxy it through like `/auth` above so it works
      // under both topologies.
      '/stock_simulator/callback': {
        target: BACKEND_URL,
        changeOrigin: true,
      },
      // Every blueprint's data-fetch routes live at `/<blueprint>/api/*`
      // (e.g. `/search/api/expiries`, `/sandbox/api/simulator/status`,
      // `/gex/api/gex-data`) — but the SAME top-level prefixes (`/search`,
      // `/sandbox`, `/gex`, ...) also name real React Router pages, so they
      // can't be wholesale-proxied like `/api`/`/auth` above without
      // breaking a full-page load/refresh of those routes (Vite would hand
      // the document request to Flask instead of serving the dev SPA shell).
      // No page route in this app ever has "api" as its second path
      // segment, so matching on that literal is a safe, collision-free way
      // to proxy just the fetch traffic. Without this, every one of these
      // calls resolves against the Vite dev server itself (no such route
      // there), which silently returns the SPA's index.html instead of
      // JSON — the request "succeeds" with no console error, and whatever
      // state it was meant to populate just never arrives.
      //
      // `(?!src/)` excludes the app's own source tree: `src/api/client.ts`
      // and `src/api/auth.ts` match `/[^/]+/api/.*` just as well as a real
      // blueprint route does ("src" satisfies `[^/]+`, then literal
      // "/api/"). Without the exclusion, Vite proxies those two module
      // requests to Flask instead of serving them as source; Flask has no
      // route for them and falls through to its SPA catch-all, handing
      // back `index.html` (200, text/html) where the browser expected
      // JavaScript. That trips strict MIME checking on the module script,
      // aborts the whole module graph before `main.tsx` ever runs, and the
      // app renders as a blank page — deterministically, not a timing race.
      '^/(?!src/)[^/]+/api/.*': {
        target: BACKEND_URL,
        changeOrigin: true,
      },
      '/updates': {
        target: 'http://localhost:5000',
        changeOrigin: true,
      },
      // User indicator modules are served by Flask from strategies/indicators,
      // never bundled, so the dev server has to pass them through too.
      '/custom-indicators': {
        target: BACKEND_URL,
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: 'dist',
    sourcemap: false,
    // Plotly core can legitimately produce a large shared chart chunk.
    // Keep the limit high enough for that known vendor cost while still
    // flagging any new app-code chunk that drifts above 1MB.
    chunkSizeWarningLimit: 1100,
    rollupOptions: {
      output: {
        // Split the stable framework libs into their own long-cached chunk
        // so an app-code change doesn't bust react/router/query for returning
        // users, and the browser can fetch vendor + page chunks in parallel.
        // Vite already splits the heavy charting libs (plotly, openalgo-charts)
        // automatically. An icon that several pages use would be a chunk of its
        // own, over a hundred of a few hundred bytes each, so those share one.
        // The first group to match a module keeps it, with what it imports.
        codeSplitting: {
          groups: [
            {
              name: 'react-vendor',
              test: /[\\/]node_modules[\\/](react|react-dom|react-router|react-router-dom|scheduler)[\\/]/,
            },
            { name: 'tanstack', test: /tanstack[\\/]react-query/ },
            { name: 'icons', test: /[\\/]node_modules[\\/]lucide-react[\\/]/, minShareCount: 2 },
          ],
        },
      },
    },
  },
}))
