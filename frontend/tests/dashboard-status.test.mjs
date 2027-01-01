import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { mkdtemp, rm } from 'node:fs/promises'
import { fileURLToPath, pathToFileURL } from 'node:url'
import path from 'node:path'
import { build } from 'esbuild'
import React from 'react'
import { act, create } from 'react-test-renderer'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'

const directory = await mkdtemp(fileURLToPath(new URL('../node_modules/.dashboard-status-test-', import.meta.url)))
after(() => rm(directory, { recursive: true, force: true }))
await build({
  stdin: {
    contents: `export { default as Dashboard } from '@/pages/Dashboard'; export { ActivityContext, activityIndicators } from '@/lib/activity';`,
    resolveDir: fileURLToPath(new URL('..', import.meta.url)),
    loader: 'tsx',
  },
  outfile: path.join(directory, 'dashboard.mjs'), bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
  external: ['react', 'react/*', 'react-router-dom', '@tanstack/react-query'],
  alias: { '@': fileURLToPath(new URL('../src', import.meta.url)) },
})
const { Dashboard, ActivityContext, activityIndicators } = await import(pathToFileURL(path.join(directory, 'dashboard.mjs')).href)

const hardware = {
  cpu: { model: 'Test CPU', cores: 4 },
  gpu: { name: 'Test GPU' },
  inference: { backend: { available: true, engine: 'OpenVINO', device: 'GPU', accelerated: true } },
  policy: { decode: 'vaapi', decodeReason: null, gpuInferenceDisabled: null },
  notes: [],
}
const cpuFallback = {
  ...hardware,
  inference: { backend: { available: true, engine: 'OpenVINO', device: 'CPU', accelerated: false } },
  policy: { decode: 'software', decodeReason: null, gpuInferenceDisabled: 'CL_OUT_OF_RESOURCES' },
}

function text(node) {
  if (typeof node === 'string') return node
  return node.children.map(text).join('')
}

async function mountDashboard(t, { processing = {}, storage = {}, runtime = hardware, features = [], ingest = {}, archive = {}, overview = {}, fail, cached = false, activityPending = false } = {}) {
  const status = {
    totals: { recordings: 10, journeys: 2, footageBytes: 1000, durationS: 600, plates: 4 },
    processing: { completed: 10, pending: 0, processing: 0, failed: 0, invalid: 0, settling: 0, recordingsToday: 0, throughputPerHour: null, ...processing },
    storage: { usedBytes: 1000, limitBytes: 10000, cleanupEnabled: false, deletionEnabled: false, idleDeleteEnabled: false, parkedDeleteEnabled: false, ...storage },
    latestJourney: null, hardware, features,
  }
  const result = { snapshot: status, asOf: '2026-12-11T04:00:00Z', workerAvailable: true, ...overview }
  const oldFetch = globalThis.fetch
  globalThis.fetch = async url => {
    const { pathname } = new URL(url, 'http://localhost')
    if (pathname === fail) return new Response(JSON.stringify({ detail: 'The test service is unavailable' }), { status: 503 })
    const data = {
      '/api/overview': result,
      '/api/ingest/status': { state: 'offline', unitOnline: false, lastError: null, backlogKnown: true, backlogFiles: 0, lastSuccessTs: null, ...ingest },
      '/api/system/hardware': runtime,
      '/api/jobs': { items: [], page: 1, pages: 0, total: 0 },
    }[pathname]
    assert.notEqual(data, undefined, `Unexpected dashboard request: ${pathname}`)
    return new Response(JSON.stringify(data))
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  if (cached) client.setQueryData(['status', 'overview'], result)
  let root
  t.after(async () => {
    if (root) await act(async () => root.unmount())
    client.clear()
    globalThis.fetch = oldFetch
  })
  const value = activityPending ? activityIndicators({}, {}) : activityIndicators(
    { data: { queued: status.processing.pending, running: status.processing.processing } },
    { data: { workerAvailable: true, backup: { state: 'offline', ...ingest }, archive: { enabled: true, mainWaiting: false, ...archive } } },
  )
  await act(async () => { root = create(React.createElement(QueryClientProvider, { client }, React.createElement(MemoryRouter, null,
    React.createElement(ActivityContext.Provider, { value }, React.createElement(Dashboard))))) })
  for (let n = 0; n < 4; n++) await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
  const banner = root.root.findAllByProps({ 'aria-label': 'System status' })[0]
  if (!banner) return { root, panel: root.root.findByProps({ 'aria-label': 'Live activity' }) }
  const paragraphs = banner.findAllByType('p')
  return {
    root, banner,
    heading: banner.findByType('h2').children.join(''),
    summary: paragraphs[0].children.join(''),
    progress: paragraphs[1] ? text(paragraphs[1]) : undefined,
    action: banner.findAllByType('a').at(-1),
  }
}

test('idle CPU fallback alert explains the warning and opens Advanced diagnostics', async t => {
  const view = await mountDashboard(t, { runtime: cpuFallback })
  assert.equal(view.heading, 'System needs attention')
  assert.match(view.summary, /GPU inference is disabled; using CPU/)
  assert.doesNotMatch(view.summary, /0 recordings queued/)
  assert.equal(view.action.props.href, '/settings?category=advanced')
  assert.equal(view.action.children.join(''), 'View diagnostics')
})

test('idle backup failure explains the error and links directly to Backup', async t => {
  const view = await mountDashboard(t, { ingest: { state: 'error', lastError: 'The transfer failed' } })
  assert.equal(view.heading, 'System needs attention')
  assert.match(view.summary, /last backup attempt reported an error/)
  assert.equal(view.action.props.href, '/backup')
  assert.equal(view.action.children.join(''), 'View backup')
})

test('a disk-space hold on the footage volume is called out even while the car is away', async t => {
  const view = await mountDashboard(t, { ingest: { state: 'ok', spaceHold: true, spaceHoldReason: 'Only 2.0 GB free', backlogFiles: 3, lastSuccessTs: new Date().toISOString() } })
  assert.equal(view.heading, 'System needs attention')
  assert.match(view.summary, /footage disk is below its free-space reserve/)
  assert.equal(view.action.props.href, '/backup')
})

test('failed recordings take priority over hardware and backup warnings and open the failed-recording filter', async t => {
  const view = await mountDashboard(t, { processing: { failed: 1, invalid: 2 }, runtime: cpuFallback, ingest: { state: 'error' } })
  assert.equal(view.summary, '1 recording failed analysis.')
  assert.equal(view.action.props.href, '/recordings?state=failed')
  assert.equal(view.action.children.join(''), 'Review failed recordings')
  assert.ok(view.root.root.findAllByType('a').some(link => link.props.href === '/recordings?state=failed' && JSON.stringify(link.children).includes('failed recordings')))
  assert.equal(view.root.root.findAllByType('a').some(link => link.props.href === '/queue?state=failed'), false)
})

test('unusable recordings open the matching recording filter', async t => {
  const view = await mountDashboard(t, { processing: { invalid: 2 } })
  assert.equal(view.summary, '2 unusable recordings need review.')
  assert.equal(view.action.props.href, '/recordings?state=invalid')
})

test('blocked features name the unavailable feature and reason before opening Settings', async t => {
  const view = await mountDashboard(t, { features: [{ key: 'plates', label: 'Plate recognition', blockedReason: 'Required models are missing.' }] })
  assert.equal(view.summary, 'Plate recognition is unavailable. Required models are missing.')
  assert.equal(view.action.props.href, '/settings')
  assert.equal(view.action.children.join(''), 'Review settings')
})

test('polling failures name the unavailable check and offer the relevant destination', async t => {
  for (const [fail, message, href] of [
    ['/api/system/hardware', 'Could not check the processing runtime.', '/settings?category=advanced'],
    ['/api/ingest/status', 'Could not check backup status.', '/backup'],
    ['/api/jobs', 'Recent processing activity could not be loaded.', '/queue'],
  ]) {
    await t.test(fail, async t => {
      const view = await mountDashboard(t, { fail })
      assert.equal(view.heading, 'System needs attention')
      assert.equal(view.summary, message)
      assert.equal(view.action.props.href, href)
    })
  }
})

test('active or waiting processing keeps the attention reason first and the queue progress second', async t => {
  for (const [processing, progress] of [
    [{ processing: 1, pending: 3 }, '1 stream running · 3 clips waiting'],
    [{ processing: 2, pending: 3 }, '2 streams running · 3 clips waiting'],
    [{ pending: 1 }, '1 recording queued'],
  ]) {
    await t.test(progress, async t => {
      const view = await mountDashboard(t, { processing, runtime: cpuFallback })
      assert.equal(view.heading, 'System needs attention')
      assert.match(view.summary, /GPU inference is disabled; using CPU/)
      assert.equal(view.progress, `Meanwhile: ${progress} · view queue`)
      assert.equal(view.action.props.href, '/settings?category=advanced')
      assert.equal(view.action.children.join(''), 'View diagnostics')
      assert.ok(view.banner.findAllByType('a').some(link => link.props.href === '/queue'))
    })
  }
})

test('live activity distinguishes processing, offline camera and Intel with CPU cooling', async t => {
  const view = await mountDashboard(t, {
    processing: { processing: 2, pending: 3 },
    archive: { running: 2, encoder: 'hevc_vaapi', cpuRetry: { thermalState: 'cooling', temperatureC: 90.3 } },
  })
  const rows = view.panel.findAllByType('a')
  assert.deepEqual(rows.map(row => row.props.href), ['/queue', '/backup', '/settings?category=storage'])
  assert.match(text(rows[0]), /Analysis2 active3 queued/)
  assert.match(text(rows[1]), /Camera backupOffline/)
  assert.match(text(rows[2]), /2 Intel encodesCPU retry cooling · 90°C/)
})

test('cold counts never hide live activity, capacity or a failed refresh', async t => {
  const view = await mountDashboard(t, { overview: { snapshot: null, refreshing: true, volumeFreeBytes: 0, reserveBytes: 5e9 } })
  assert.ok(view.panel)
  const content = text(view.root.root)
  assert.match(content, /0 B free · 5.0 GB backup reserve/)
  assert.doesNotMatch(content, /Available recordings/)
  const stale = await mountDashboard(t, { overview: { refreshFailed: true } })
  assert.match(text(stale.root.root), /last successful counts/)
  assert.match(text(stale.root.root), /Available recordings10/)
})

test('a failed overview request cannot advertise cached deletion controls or a stale worker', async t => {
  const view = await mountDashboard(t, {
    cached: true, fail: '/api/overview', runtime: cpuFallback,
    overview: { workerAvailable: false }, processing: { processing: 2, pending: 3 },
    storage: { usedBytes: 99999, limitBytes: 100, volumeFreeBytes: 0, volumeTotalBytes: 200000,
      reserveBytes: 5000, cleanupEnabled: true, idleDeleteEnabled: true },
  })
  const content = text(view.root.root)
  assert.match(content, /Available recordings10/)
  assert.match(content, /overview request failed/)
  assert.match(content, /Current cleanup and deletion settings are unavailable/)
  assert.doesNotMatch(content, /Report only|Automatic cleanup schedule|Reporting threshold|above the reporting threshold/)
  assert.doesNotMatch(content, /Worker offline|Check the footage mount|Only 0 B free|Meanwhile/)
  assert.equal(view.progress, undefined)
})

test('a count refresh failure preserves live space and policy but hides stale running progress', async t => {
  const view = await mountDashboard(t, {
    overview: { refreshFailed: true }, processing: { processing: 2, pending: 3 },
    storage: { cleanupEnabled: true, deletionEnabled: true, volumeFreeBytes: 0, volumeTotalBytes: 100, reserveBytes: 10 },
  })
  const content = text(view.root.root)
  assert.match(content, /Automatic cleanup schedule: Enabled/)
  assert.match(content, /Size \/ age policy deletion: Enabled/)
  assert.match(view.summary, /Only 0 B free/)
  assert.equal(view.progress, undefined)
})

test('the overview detects a missing worker before counts or activity arrive and keeps backup independent', async t => {
  const cold = await mountDashboard(t, {
    activityPending: true, overview: { snapshot: null, refreshing: true, workerAvailable: false },
  })
  const rows = cold.panel.findAllByType('a').map(text)
  assert.match(rows[0], /Worker offline/)
  assert.match(rows[1], /Checking/)
  assert.match(rows[2], /Worker offline/)
  const loaded = await mountDashboard(t, {
    overview: { workerAvailable: false }, processing: { processing: 1 }, runtime: cpuFallback,
    archive: { running: 2, encoder: 'hevc_vaapi' },
  })
  const content = text(loaded.root.root)
  assert.match(content, /Worker offline/)
  assert.match(content, /Camera backupOffline/)
  assert.doesNotMatch(content, /1 active|Intel encodes|Meanwhile/)
  assert.equal(loaded.progress, undefined)
})

test('the reporting threshold is separate from volume usage', async t => {
  const view = await mountDashboard(t, { storage: {
    usedBytes: 730 * 1024 ** 3, limitBytes: 200 * 1024 ** 3, volumeFreeBytes: 1.84e12,
    volumeTotalBytes: 4e12, reserveBytes: 5e9,
  } })
  assert.equal(view.banner, undefined)
  const bar = view.root.root.findByProps({ 'aria-label': 'Footage volume used' })
  assert.equal(bar.props['aria-valuenow'], 54)
  const contents = text(view.root.root)
  assert.match(contents, /1\.84 TB free/)
  assert.match(contents, /4\.00 TB total · 5\.0 GB backup reserve/)
  assert.match(contents, /Reporting threshold200\.0 GiB530\.0 GiB above/)
  assert.doesNotMatch(text(view.root.root), /365%/)
})

test('zero free space alerts and links to storage, unavailable data never shows a full volume', async t => {
  const full = await mountDashboard(t, { storage: { volumeFreeBytes: 0, volumeTotalBytes: 1000, reserveBytes: 50 } })
  assert.equal(full.heading, 'System needs attention')
  assert.match(full.summary, /Only 0 B free/)
  assert.equal(full.action.props.href, '/settings?category=storage')
  const unknown = await mountDashboard(t)
  assert.match(text(unknown.root.root), /Free space unavailable/)
  assert.equal(unknown.root.root.findAllByProps({ 'aria-label': 'Footage volume used' }).length, 0)
})

test('pause, backup, analysis, cooldown, idle and failures cannot masquerade as one another', () => {
  const idle = { data: { queued: 0, running: 0 } }
  const live = { data: { workerAvailable: true, backup: { state: 'running', phase: 'scanning' }, archive: { enabled: true, mainWaiting: false } } }
  const queue = change => activityIndicators({ data: { ...idle.data, ...change } }, live)[0]
  const archive = change => activityIndicators(idle, { data: { ...live.data, archive: { ...live.data.archive, ...change } } })[2]
  assert.equal(queue({ paused: true }).value, 'Paused')
  assert.equal(queue({ queued: 1, backupPriorityActive: true }).value, 'Waiting for backup')
  assert.equal(queue({}).value, 'Idle')
  assert.equal(activityIndicators({ ...idle, isError: true }, live)[0].value, 'Unavailable')
  assert.equal(activityIndicators(idle, live)[1].value, 'Scanning')
  assert.equal(archive({ paused: true }).value, 'Paused')
  assert.equal(archive({ analysisActive: true }).value, 'Waiting for analysis')
  assert.equal(archive({ backupActive: true }).value, 'Waiting for backup')
  assert.equal(archive({ cpuRetry: { thermalState: 'cooling' } }).value, 'CPU retry cooling')
  assert.equal(archive({ cpuRetry: { enabled: true, running: 1, thermalState: 'cooling' } }).value, 'CPU retry cooling')
  assert.equal(archive({ cpuRetry: { enabled: true, running: 1, thermalState: 'sensor_unavailable' } }).value, 'Sensor unavailable')
  assert.equal(archive({ cpuRetry: { running: 1 } }).value, 'CPU retry active')
  assert.equal(archive({ mainWaiting: true }).value, 'Ready')
  assert.equal(archive({}).value, 'Idle')
  assert.equal(archive({ enabled: false }).value, 'Off')
  assert.equal(activityIndicators(idle, { ...live, isError: true })[2].value, 'Unavailable')
  const lost = activityIndicators(idle, { data: { ...live.data, workerAvailable: false } })
  assert.deepEqual(lost.map(i => i.value), ['Unavailable', 'Scanning', 'Unavailable'])
})
