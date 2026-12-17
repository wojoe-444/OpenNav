#!/usr/bin/env node
/**
 * Offline regression check for the built viewer (opennav/viewer/static).
 *
 * Serves the built app on 127.0.0.1 with a stub API (a fixture comparison and
 * isochrone), opens the compare and isochrone views in headless Chrome or Edge
 * with every non-loopback host made unresolvable, records every request the
 * page makes through the DevTools protocol, and fails if any request leaves
 * loopback or a view does not draw. Also runs one control with a remote
 * basemap selected, to prove the check would catch a remote request.
 *
 *   npm run check:offline                  # after npm run build
 *   node scripts/check-offline.mjs --shots out/   # also save screenshots
 *
 * Needs Node 22+ (global WebSocket) and Chrome/Edge/Chromium; set CHROME_PATH
 * to pick one. No network access is needed or used.
 */
import { spawn } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
// OPENNAV_STATIC points the check at another build (e.g. an older one, for comparison).
const STATIC = path.resolve(process.env.OPENNAV_STATIC ?? path.resolve(here, '../../opennav/viewer/static'))
const args = process.argv.slice(2)
const shotsDir = args.includes('--shots') ? path.resolve(args[args.indexOf('--shots') + 1]) : null

const TYPES = { '.html': 'text/html', '.js': 'text/javascript', '.mjs': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml', '.woff2': 'font/woff2', '.png': 'image/png' }

// --- fixture API ------------------------------------------------------------

const A = [33.749, -84.388]
const B = [33.7735, -84.3655]
function line(from, to, bend) {
  const pts = []
  for (let i = 0; i <= 20; i++) {
    const t = i / 20
    pts.push([from[0] + (to[0] - from[0]) * t + Math.sin(Math.PI * t) * bend, from[1] + (to[1] - from[1]) * t])
  }
  return pts
}
function route(summary, geometry) {
  return {
    summary, duration_s: 900, static_duration_s: 840, traffic_delay_s: 60, distance_m: 4200, distance_mi: 2.6,
    labels: [], warnings: [], traffic_note: null, congestion: [], geometry,
    steps: [{ instruction: `Take ${summary}`, distance_m: 4200, distance_mi: 2.6, duration_s: 900, static_duration_s: 840, maneuver: null, road: summary, notes: [], geometry }],
  }
}
function result(provider, routes) {
  return { provider, departure: '2026-01-07T08:00:00', origin_resolved: 'A', destination_resolved: 'B', fetched_at: null, comparison_note: null, routes }
}
const official = line(A, B, 0.004)
const modeled = line(A, B, -0.004)
const COMPARISON = {
  case: { id: 'fixture', origin: 'A', destination: 'B', departure: 'Wed 08:00', timezone: 'America/New_York', notes: '', observed: {} },
  model: 'opennav', models: ['opennav'],
  official: result('official', [route('Official St', official)]),
  modeled: result('opennav', [route('Modeled Ave', modeled)]),
  model_seconds: 0.1,
  score: { total: 72, metrics: { overlap: 0.5 }, details: {}, matches: [] },
  score_weights: { overlap: 100 },
  divergence: { modeled_only: [{ length_m: 1500, geometry: modeled.slice(4, 16) }], official_only: [{ length_m: 1500, geometry: official.slice(4, 16) }] },
}
function ring(c, r) {
  const pts = []
  for (let i = 0; i <= 24; i++) {
    const a = (i / 24) * 2 * Math.PI
    pts.push([c[1] + r * Math.cos(a) * 1.2, c[0] + r * Math.sin(a)])
  }
  return [pts]
}
function isochrones(body) {
  const o = body?.origins?.[0] ?? A
  const thresholds = body?.thresholds?.length ? body.thresholds : [10, 20]
  return {
    type: 'FeatureCollection', warnings: [], point_bands: null,
    features: thresholds.map((m, i) => ({ type: 'Feature', geometry: { type: 'Polygon', coordinates: ring(o, 0.03 * (i + 1)) }, properties: { minutes: m, origin_index: 0 } })),
  }
}
const API = {
  'GET /api/health': () => ({ ok: true, data_dir: 'fixture', models: ['opennav'] }),
  'GET /api/cases': () => [{ id: 'fixture', origin: 'A', destination: 'B', departure: 'Wed 08:00', has_truth: true, truth_files: [], scores: { opennav: 72 } }],
  'GET /api/cases/fixture': () => COMPARISON,
  'POST /api/isochrones': (body) => isochrones(body),
}

function startServer() {
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, 'http://127.0.0.1')
    let body = ''
    req.on('data', (c) => (body += c))
    req.on('end', () => {
      if (url.pathname.startsWith('/api/')) {
        const h = API[`${req.method} ${url.pathname}`]
        const json = h ? h(body ? JSON.parse(body) : null) : { error: 'no route' }
        res.writeHead(h ? 200 : 404, { 'Content-Type': 'application/json' })
        return res.end(JSON.stringify(json))
      }
      let file = path.join(STATIC, decodeURIComponent(url.pathname))
      if (!file.startsWith(STATIC) || !existsSync(file) || url.pathname === '/') file = path.join(STATIC, 'index.html')
      res.writeHead(200, { 'Content-Type': TYPES[path.extname(file)] ?? 'application/octet-stream' })
      res.end(readFileSync(file))
    })
  })
  return new Promise((ok) => server.listen(0, '127.0.0.1', () => ok(server)))
}

// --- browser ----------------------------------------------------------------

function findChrome() {
  const env = process.env.CHROME_PATH
  const candidates = [
    env,
    'C:/Program Files/Google/Chrome/Application/chrome.exe',
    'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/microsoft-edge',
  ]
  return candidates.find((c) => c && existsSync(c))
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function launch(exe) {
  const profile = mkdtempSync(path.join(os.tmpdir(), 'opennav-offline-'))
  const proc = spawn(exe, [
    '--headless=new', '--no-first-run', '--no-default-browser-check',
    // No GPU on CI runners: render WebGL2 in software. Chrome 137+ only falls back to
    // SwiftShader when it is explicitly allowed, so MapLibre would otherwise fail with
    // "WebGL2 is required".
    '--use-angle=swiftshader', '--enable-unsafe-swiftshader',
    '--disable-background-networking', '--disable-component-update', '--disable-sync', '--disable-features=Translate,OptimizationHints,MediaRouter',
    // Belt and braces: even if the app asked for a remote host, it could not resolve.
    '--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1',
    '--remote-debugging-port=0', `--user-data-dir=${profile}`, '--window-size=1280,800', 'about:blank',
  ], { stdio: ['ignore', 'ignore', 'pipe'] })
  const wsUrl = await new Promise((ok, fail) => {
    let err = ''
    proc.stderr.on('data', (d) => {
      err += d
      const m = /DevTools listening on (ws:\/\/\S+)/.exec(err)
      if (m) ok(m[1])
    })
    proc.on('exit', () => fail(new Error(`browser exited: ${err.slice(0, 500)}`)))
    setTimeout(() => fail(new Error('browser did not start')), 20000)
  })
  return { proc, profile, wsUrl }
}

function cdp(wsUrl) {
  const ws = new WebSocket(wsUrl)
  let id = 0
  const pending = new Map()
  const listeners = []
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data)
    if (msg.id && pending.has(msg.id)) {
      const { ok, fail } = pending.get(msg.id)
      pending.delete(msg.id)
      if (msg.error) fail(new Error(msg.error.message))
      else ok(msg.result)
    } else for (const l of listeners) l(msg)
  }
  const send = (method, params = {}, sessionId) =>
    new Promise((ok, fail) => {
      pending.set(++id, { ok, fail })
      ws.send(JSON.stringify({ id, method, params, sessionId }))
    })
  return new Promise((ok) => (ws.onopen = () => ok({ send, on: (l) => listeners.push(l), close: () => ws.close() })))
}

async function openPage(client, base, setup) {
  const { targetId } = await client.send('Target.createTarget', { url: 'about:blank' })
  const { sessionId } = await client.send('Target.attachToTarget', { targetId, flatten: true })
  const s = (m, p) => client.send(m, p, sessionId)
  const requests = []
  const errors = []
  client.on((msg) => {
    if (msg.sessionId !== sessionId) return
    if (msg.method === 'Network.requestWillBeSent') requests.push(msg.params.request.url)
    if (msg.method === 'Runtime.exceptionThrown') errors.push(msg.params.exceptionDetails.exception?.description ?? msg.params.exceptionDetails.text)
  })
  await s('Network.enable')
  await s('Runtime.enable')
  await s('Page.enable')
  // Seed localStorage on our origin before the app reads it.
  await s('Page.navigate', { url: `${base}/favicon.svg` })
  await sleep(300)
  await s('Runtime.evaluate', { expression: `localStorage.clear(); ${setup ?? ''}` })
  const evaluate = async (expression) => (await s('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true })).result.value
  return { s, requests, errors, evaluate, close: () => client.send('Target.closeTarget', { targetId }) }
}

async function waitFor(page, expression, ms = 10000) {
  const end = Date.now() + ms
  while (Date.now() < end) {
    if (await page.evaluate(expression)) return true
    await sleep(150)
  }
  return false
}

async function shot(page, name) {
  if (!shotsDir) return
  mkdirSync(shotsDir, { recursive: true })
  const { data } = await page.s('Page.captureScreenshot', { format: 'png' })
  writeFileSync(path.join(shotsDir, `${name}.png`), Buffer.from(data, 'base64'))
}

function offLoopback(urls) {
  return urls.filter((u) => {
    if (u.startsWith('data:') || u.startsWith('blob:') || u === 'about:blank') return false
    try {
      return !['127.0.0.1', 'localhost', '[::1]'].includes(new URL(u).hostname)
    } catch {
      return true
    }
  })
}

// --- scenarios --------------------------------------------------------------

const theme = (t) => `localStorage.setItem('opennav.theme', '${t}');`
const scenarios = [
  {
    name: 'compare-light',
    hash: '#/compare?case=fixture',
    setup: theme('light'),
    // Both routes drawn as SVG paths, and the offline grid's degree labels present.
    ready: `document.querySelectorAll('.leaflet-overlay-pane path').length >= 4 && [...document.querySelectorAll('.leaflet-marker-pane span')].some(e => e.textContent.endsWith('°'))`,
  },
  { name: 'compare-dark', hash: '#/compare?case=fixture', setup: `${theme('dark')} localStorage.setItem('opennav.basemap.v2', 'osm');`, ready: `document.querySelectorAll('.leaflet-overlay-pane path').length >= 4` },
  {
    name: 'compare-split',
    hash: '#/compare?case=fixture&map=split',
    setup: theme('light'),
    ready: `document.querySelectorAll('.leaflet-container').length >= 2 && document.querySelectorAll('.leaflet-overlay-pane path').length >= 4`,
  },
  {
    name: 'isochrones',
    hash: '#/isochrones',
    setup: `${theme('light')} localStorage.setItem('opennav.isochrones.online', '1');`,
    ready: `document.querySelector('.leaflet-container') && [...document.querySelectorAll('.leaflet-marker-pane span')].some(e => e.textContent.endsWith('°'))`,
    // Drop an origin with a map click, then run.
    act: `(() => { const c = document.querySelector('.leaflet-container'); const r = c.getBoundingClientRect();
      for (const t of ['mousedown','mouseup','click']) c.dispatchEvent(new MouseEvent(t, { bubbles: true, clientX: r.left + r.width / 2, clientY: r.top + r.height / 2 }));
      return true })()`,
    then: `[...document.querySelectorAll('button')].find(b => /^\\s*(run|compute)/i.test(b.textContent) && !b.disabled)?.click(); true`,
    after: `document.querySelectorAll('.leaflet-pane canvas').length > 0 && performance.getEntriesByType('resource').some(e => e.name.includes('/api/isochrones'))`,
  },
  // Control: a remote basemap must be caught, or the check proves nothing.
  ...['muted', 'osm'].map(style => ({
    name: style === 'osm' ? 'control-remote-basemap' : 'control-vector-basemap',
    hash: '#/compare?case=fixture',
    setup: `${theme('light')} localStorage.setItem('opennav.layersOpen', '1');`,
    ready: `document.querySelector('#basemap')?.value === 'offline' && document.querySelectorAll('.leaflet-overlay-pane path').length >= 4`,
    act: `(() => { const el = document.querySelector('#basemap'); el.value = '${style}'; el.dispatchEvent(new Event('change', { bubbles: true })); })()`,
    after: `document.querySelector('#basemap')?.value === '${style}'`,
    expectRemote: true,
  })),
]

async function main() {
  if (!existsSync(path.join(STATIC, 'index.html'))) throw new Error(`no build at ${STATIC}; run npm run build`)
  const exe = findChrome()
  if (!exe) {
    console.error('SKIP: no Chrome/Edge/Chromium found (set CHROME_PATH)')
    process.exit(2)
  }
  const server = await startServer()
  const base = `http://127.0.0.1:${server.address().port}`
  const browser = await launch(exe)
  const client = await cdp(browser.wsUrl)
  let failed = false
  try {
    for (const sc of scenarios) {
      const page = await openPage(client, base, sc.setup)
      const t0 = Date.now()
      await page.s('Page.navigate', { url: `${base}/${sc.hash}` })
      let ok = await waitFor(page, sc.ready)
      const readyMs = Date.now() - t0
      if (ok && sc.act) {
        await page.evaluate(sc.act)
        await sleep(400)
        if (sc.then) {
          await page.evaluate(sc.then)
        }
        ok = await waitFor(page, sc.after)
      }
      await sleep(800) // let any late tile/style/font requests show up
      await shot(page, sc.name)
      const remote = offLoopback(page.requests)
      const pass = ok && (sc.expectRemote ? remote.length > 0 : remote.length === 0) && page.errors.length === 0
      failed ||= !pass
      const note = sc.expectRemote ? `remote requests caught: ${remote.length} (expected > 0)` : `remote requests: ${remote.length}`
      console.log(`${pass ? 'PASS' : 'FAIL'} ${sc.name}: drawn=${ok} ready=${readyMs}ms requests=${page.requests.length} ${note}`)
      if (!pass) {
        for (const u of remote.slice(0, 10)) console.log(`  remote: ${u}`)
        for (const e of page.errors.slice(0, 5)) console.log(`  error: ${e}`)
      }
      await page.close()
    }
  } finally {
    client.close()
    browser.proc.kill()
    server.close()
    await sleep(300)
    try {
      rmSync(browser.profile, { recursive: true, force: true })
    } catch {
      // the browser may still hold the profile on Windows; it is a temp dir
    }
  }
  process.exit(failed ? 1 : 0)
}

main().catch((e) => {
  console.error(e)
  process.exit(1)
})
