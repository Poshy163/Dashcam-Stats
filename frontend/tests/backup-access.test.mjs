import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { mkdtemp, rm } from 'node:fs/promises'
import { fileURLToPath, pathToFileURL } from 'node:url'
import path from 'node:path'
import { build } from 'esbuild'
import React from 'react'
import { act, create } from 'react-test-renderer'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'

const directory = await mkdtemp(fileURLToPath(new URL('../node_modules/.backup-access-test-', import.meta.url)))
after(() => rm(directory, { recursive: true, force: true }))
await build({
  entryPoints: [fileURLToPath(new URL('../src/pages/Backup.tsx', import.meta.url))],
  outfile: path.join(directory, 'backup.mjs'), bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
  external: ['react', 'react/*', 'react-router-dom', '@tanstack/react-query'],
  alias: { '@': fileURLToPath(new URL('../src', import.meta.url)) },
})
const { default: Backup } = await import(pathToFileURL(path.join(directory, 'backup.mjs')).href)

const idle = {
  state: 'idle', phase: 'idle', unit_online: false, files_total: 0, files_done: 0,
  bytes_total: 0, bytes_done: 0, throughput_mbs: 0, speed_mbs_recent: 0,
  backlog_known: false, backlog_files: 0, backlog_bytes: 0,
}
const bundle = (id, state = 'stored') => ({
  id, drive_id: `retained-drive-${id}`, drive_started_at: '2026-10-01T04:00:00Z',
  sample_count: 20, state, metadata_trusted: true,
  last_error: state === 'failed' ? 'Retained archive needs validation' : null,
})
const paginated = (items, page = 1, pages = 1, total = items.length) => ({ items, page, pages, total, page_size: 10 })
const button = (root, label) => root.root.findAllByType('button').find(node => node.children.join('') === label)
const text = root => JSON.stringify(root.toJSON())
async function flush() {
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
}

async function mount(t, {
  entry = '/backup', getStatus = () => idle, getBundles = () => paginated([bundle(11)]), eventStream,
  getRadioStatus = () => ({ quieting_enabled: false, transition: null }),
  history = [{ id: 90, started_at: '2026-10-01T04:00:00Z', state: 'ok', files_transferred: 2, bytes_transferred: 100 }],
  getObdStatus = () => ({ stored_drive_count: 11, failed_count: 1, copy_throughput_mbs: 0, event_stream: eventStream }),
  onCancel = () => ({ cancelled: true }),
  getEvents = () => paginated([]),
} = {}) {
  const requests = []
  const oldFetch = globalThis.fetch
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity }, mutations: { retry: false } } })
  globalThis.fetch = async (url, init = {}) => {
    const request = new URL(url, 'http://localhost')
    requests.push({ url: request, method: init.method ?? 'GET' })
    let body
    switch (request.pathname) {
      case '/api/ingest/status': body = await getStatus(); break
      case '/api/unit-logs/temperature/advisory': body = { state: 'missing', observed_at: null, soc_c: null }; break
      case '/api/ingest/radio-status': body = await getRadioStatus(); break
      case '/api/ingest/cancel': body = await onCancel(); break
      case '/api/ingest/history': body = typeof history === 'function' ? history(Number(request.searchParams.get('page') || 1)) : paginated(history); break
      case '/api/obd/status': body = await getObdStatus(); break
      case '/api/system/info': body = { version: 'main', source_revision: 'abcdef0123456789' }; break
      case '/api/unit-logs/temperature': body = { source: 'retained_carplay_timing', sensor: 'soc-thmzone', hours: 24, range_start: '2026-10-01T00:00:00Z', range_end: '2026-10-02T00:00:00Z', bucket_s: 300, gap_threshold_s: 90, latest: null, minimum_c: null, maximum_c: null, unique_observation_count: 0, source_row_count: 0, input_truncated: false, output_truncated: false, truncated: false, points: [] }; break
      case '/api/obd/bundles': body = getBundles(Number(request.searchParams.get('page'))); break
      case '/api/obd/events': body = await getEvents(request.searchParams); break
      case '/api/obd/bundles/1/validate': body = { valid: true, bundle: bundle(1) }; break
      default: throw new Error(`Unexpected request ${request.pathname}`)
    }
    return new Response(JSON.stringify(body), { status: 200 })
  }
  function Location() {
    return React.createElement('output', { id: 'location' }, useLocation().search)
  }
  let root
  await act(async () => {
    root = create(React.createElement(QueryClientProvider, { client }, React.createElement(MemoryRouter, { initialEntries: [entry] }, React.createElement(Backup), React.createElement(Location))))
  })
  t.after(async () => { await act(async () => root.unmount()); client.clear(); globalThis.fetch = oldFetch })
  await flush()
  return { root, client, requests }
}

test('transfer history separates measured receive speed and whole-run speed for old and partial runs', async t => {
  const row = { id: 90, started_at: '2026-10-01T04:00:00Z', state: 'ok', files_transferred: 2, bytes_transferred: 100, throughput_mbs_avg: 98 }
  const { root } = await mount(t, { history: [
    { ...row, end_to_end_mbs: 3.72, footage_receive_mbs: null },
    { ...row, id: 91, state: 'partial', end_to_end_mbs: 8.21, footage_receive_mbs: 15.14 },
    { ...row, id: 92, state: 'error', end_to_end_mbs: 0, footage_receive_mbs: null },
  ] })
  const table = root.root.findAllByType('table').find(node =>
    node.findAllByType('th').some(th => th.children.join('') === 'Transfer speed'))
  const data = table.findAllByType('tbody')[0].findAllByType('tr')
  const rates = data.map(tr => tr.findAllByType('td')[4].findAllByType('div').map(div => div.children.join('')))
  assert.deepEqual(rates, [['Overall 3.7 MB/s', 'Receiving —'], ['Overall 8.2 MB/s', 'Receiving 15.1 MB/s'], ['Overall 0.0 MB/s', 'Receiving —']])
})

const radioWarning = 'radio restoration remains pending and will be retried'
const radioStop = { ...idle, state: 'partial', last_error: radioWarning, last_stop_reason: 'radio_recovery', last_radio_recovery_pending: true }
const radioRun = {
  id: 3, started_at: '2026-10-01T06:00:00Z', finished_at: '2026-10-01T06:02:00Z', state: 'partial', error: radioWarning,
  accounting: {
    footage_saved_files: 4, footage_saved_bytes: 1024, footage_remaining_files: 0, footage_remaining_bytes: 0,
    stop_reason: 'radio_recovery', radio_recovery_pending: true, obd_failed: 0,
  },
}
const restoredRadio = { restore_verified: true, disable_attempted: true, baseline: 'on' }
const recovered = {
  active: false, recovery_required: false, phase: 'complete', bluetooth: restoredRadio, hotspot: restoredRadio,
  created_at: '2026-10-01T06:00:15Z', completed_at: '2026-10-01T06:03:00Z',
  obd_logger: { quiesce_attempted: true, quiesce_verified: true, resume_attempted: true, resume_verified: true },
}

test('a fully saved batch shows its original recovery stop and the later radio and logger confirmation', async t => {
  const { root, client } = await mount(t, {
    getStatus: () => radioStop, history: [radioRun, { ...radioRun, id: 2 }],
    getRadioStatus: () => ({ quieting_enabled: true, transition: recovered }),
  })
  const status = () => root.root.findByProps({ label: 'Status' }).props
  assert.equal(status().value, 'Footage saved')
  assert.match(status().hint, /Radios and OBD logger verified after the transfer/)
  assert.match(text(root), /Radio recovery was pending at finish/)
  assert.doesNotMatch(text(root), /Partly copied|Last attempt reported a problem|will be retried|None confirmed in recent transfers/)
  const rows = root.root.findAllByType('tr').filter(row => row.findAllByType('div').some(node => node.children.includes('Radio recovery was pending at finish.')))
  assert.deepEqual(rows.map(row => row.findAllByType('div').some(node => node.children.includes(status().hint))), [true, false])
  const initial = client.getQueryData(['ingest-radio-status'])
  for (const change of [
    { createdAt: '2026-10-01T05:59:59Z' }, { createdAt: '2026-10-01T06:02:01Z' },
    { completedAt: '2026-10-01T06:01:58Z' }, { completedAt: null }, { createdAt: 'invalid' },
    { obdLogger: null }, { obdLogger: { ...initial.transition.obdLogger, resumeVerified: false } },
    { bluetooth: { ...initial.transition.bluetooth, restoreVerified: false } },
  ]) {
    await act(async () => client.setQueryData(['ingest-radio-status'], { ...initial, transition: { ...initial.transition, ...change } }))
    await flush()
    assert.equal(status().value, 'Footage saved')
    assert.match(status().hint, /No later confirmation/)
    assert.doesNotMatch(text(root), /verified after the transfer/)
  }
})

test('unknown or remaining footage, empty transfers and true failures stay partial even when radios recover', async t => {
  const { root, client } = await mount(t, {
    getStatus: () => radioStop, history: [radioRun],
    getRadioStatus: () => ({ quieting_enabled: true, transition: recovered }),
  })
  const initial = client.getQueryData(['ingest-history'])
  const run = initial.items[0]
  for (const change of [
    { footageRemainingFiles: null }, { footageRemainingFiles: 2 }, { footageRemainingBytes: 1 },
    { footageSavedFiles: 0 }, { obdFailed: 1 }, { stopReason: 'failure' },
  ]) {
    await act(async () => client.setQueryData(['ingest-history'], { ...initial, items: [{ ...run, accounting: { ...run.accounting, ...change } }] }))
    await flush()
    assert.equal(root.root.findByProps({ label: 'Status' }).props.value, 'Partly copied')
  }
  const error = `disk full; ${radioWarning}`
  await act(async () => {
    client.setQueryData(['ingest-history'], { ...initial, items: [{ ...run, error }] })
    client.setQueryData(['ingest-status'], current => ({ ...current, lastError: error }))
  })
  await flush()
  assert.equal(root.root.findByProps({ label: 'Status' }).props.value, 'Partly copied')
  assert.match(text(root), /Last attempt reported a problem/)
  assert.match(text(root), /disk full/)
})

test('offline summary uses footage saved on partial runs, keeps historical recovery separate and stays current on older pages', async t => {
  const accounting = {
    last_inventory_at: '2026-10-01T06:00:00Z', footage_saved_files: 4, footage_saved_bytes: 1024,
    footage_remaining_files: 3, footage_remaining_bytes: 2048, stop_reason: 'sleep_deadline', radio_recovery_pending: true,
  }
  const partial = { id: 3, started_at: '2026-10-01T06:00:00Z', finished_at: '2026-10-01T06:02:00Z', state: 'partial', accounting }
  const complete = { ...partial, id: 2, state: 'ok', finished_at: '2026-10-01T05:00:00Z', accounting: {
    ...accounting, stop_reason: null, radio_recovery_pending: false, footage_remaining_files: 0,
  } }
  const old = { ...complete, id: 1, state: 'partial', accounting: { ...accounting, stop_reason: 'unit_reboot' } }
  const { root, client } = await mount(t, {
    history: page => paginated(page === 1 ? [partial, complete] : [old], page, 2, 3),
    getStatus: () => ({ ...idle, state: 'offline', last_error: 'window ended', last_stop_reason: 'sleep_deadline', last_radio_recovery_pending: true }),
    getRadioStatus: () => ({ quieting_enabled: true, transition: recovered }),
  })
  assert.equal(root.root.findByProps({ label: 'Last known remaining' }).props.value, '2.0 KB')
  assert.match(root.root.findByProps({ label: 'Last copied' }).props.hint, /Stopped for scheduled sleep/)
  assert.match(text(root), /Radios and OBD logger verified after the transfer/)
  assert.doesNotMatch(text(root), /Last attempt reported a problem|None confirmed in recent transfers/)
  await act(async () => button(root, 'Next').props.onClick())
  await flush()
  assert.match(text(root), /Head unit restart detected/)
  assert.equal(root.root.findByProps({ label: 'Last known remaining' }).props.value, '2.0 KB')
  await act(async () => client.setQueryData(['ingest-status'], current => ({ ...current, lastStopReason: 'failure' })))
  await flush()
  assert.match(text(root), /Last attempt reported a problem/)
})

test('an OBD-only success cannot replace the last confirmed footage save', async t => {
  const run = { state: 'ok', finished_at: '2026-10-01T04:00:00Z', files_transferred: 1 }
  const { root } = await mount(t, {
    getStatus: () => ({ ...idle, last_success_ts: run.finished_at }),
    history: [
      { ...run, id: 2, accounting: { footage_saved_files: 0, footage_remaining_files: 0, obd_duplicates: 1 } },
      { ...run, id: 1, state: 'partial', finished_at: '2026-10-01T03:00:00Z', accounting: { footage_saved_files: 1, stop_reason: 'ignition_on' } },
    ],
  })
  assert.match(root.root.findByProps({ label: 'Last copied' }).props.hint, /Stopped for ignition/)
  assert.match(text(root), /None confirmed in recent transfers/)
})

test('an acknowledged stop stays disabled through shutdown, then prevents a new pull until recovery settles', async t => {
  let current = { ...idle, state: 'running', phase: 'transferring' }
  let transition = {
    phase: 'restoring_radios', active: true, recovery_required: true,
    bluetooth: { baseline: 'on', disable_attempted: true, restore_verified: false },
    hotspot: { baseline: 'on', disable_attempted: true, restore_verified: false },
    obd_logger: { quiesce_attempted: true, resume_attempted: true, resume_verified: false },
  }
  const { root, client, requests } = await mount(t, {
    getStatus: () => current,
    getRadioStatus: () => ({ quieting_enabled: true, transition }),
    onCancel: () => { current = { ...current, cancellation_requested: true }; return { cancelled: true } },
  })
  await act(async () => button(root, 'Cancel').props.onClick())
  await flush()
  assert.equal(button(root, 'Stopping…').props.disabled, true)
  assert.equal(root.root.findByProps({ label: 'Status' }).props.value, 'Stopping backup')
  assert.match(text(root), /stop request is acknowledged/)
  assert.equal(requests.filter(({ url }) => url.pathname === '/api/ingest/cancel').length, 1)

  current = { ...current, state: 'cancelled', phase: 'idle', cancellation_requested: false }
  await act(async () => { await client.refetchQueries({ queryKey: ['ingest-status'] }) })
  await flush()
  assert.match(text(root), /Backup stopped/)
  assert.match(text(root), /Logger resumption is not confirmed yet/)
  assert.equal(button(root, 'Pull now').props.disabled, true)

  transition = {
    ...transition, active: false, recovery_required: false, phase: 'complete',
    bluetooth: { ...transition.bluetooth, restore_verified: true },
    hotspot: { ...transition.hotspot, restore_verified: true },
    obd_logger: { ...transition.obd_logger, resume_verified: true },
  }
  await act(async () => { await client.refetchQueries({ queryKey: ['ingest-radio-status'] }) })
  await flush()
  assert.equal(button(root, 'Pull now').props.disabled, false)
  assert.match(text(root), /logger was verified resumed/)
})

test('a reloaded page reads an existing stop request and a failed request can be retried', async t => {
  await t.test('server stop acknowledgement survives a fresh page', async t => {
    const { root } = await mount(t, { getStatus: () => ({ ...idle, state: 'running', cancellation_requested: true }) })
    assert.equal(button(root, 'Stopping…').props.disabled, true)
    assert.match(text(root), /stop request is acknowledged/)
  })
  await t.test('request failure is visible and does not claim acknowledgement', async t => {
    const { root } = await mount(t, {
      getStatus: () => ({ ...idle, state: 'running' }),
      onCancel: () => { throw new Error('Stop request failed') },
    })
    await act(async () => button(root, 'Cancel').props.onClick())
    await flush()
    assert.match(text(root), /Could not cancel the backup/)
    assert.equal(button(root, 'Cancel').props.disabled, false)
    assert.doesNotMatch(text(root), /stop request is acknowledged/)
  })
})

test('an offline dashcam cannot leave the summary claiming a live ECU connection', async t => {
  const { root, requests } = await mount(t, {
    getObdStatus: () => ({ logger: { state: 'ecu_online', ecu_connected: true, updated_at_utc: new Date().toISOString() } }),
  })
  assert.equal(requests.some(({ url }) => url.pathname === '/api/system/info'), false)
  await act(async () => disclosure(root, 'OBD telemetry').props.onToggle({ currentTarget: { open: true } }))
  await flush()
  const tile = root.root.findByProps({ label: 'Logger state' })
  assert.equal(tile.props.value, 'Dashcam offline')
  assert.equal(tile.props.tone, 'default')
  assert.ok(requests.some(({ url }) => url.pathname === '/api/obd/events' && url.searchParams.get('kind') === 'ingest.webhook'))
  assert.match(text(root), /abcdef012345/)
})

test('stored-bundle pagination reaches and validates older failures while preserving other URL parameters', async t => {
  const { root, requests } = await mount(t, {
    entry: '/backup?debug=1',
    getBundles: page => paginated([bundle(page === 1 ? 11 : 1, page === 1 ? 'stored' : 'failed')], page, 2, 11),
  })
  assert.match(text(root), /retained-drive-11/)
  assert.equal(button(root, 'Previous').props.disabled, true)
  await act(async () => button(root, 'Next').props.onClick())
  await flush()
  assert.match(text(root), /retained-drive-1/)
  assert.match(text(root), /Retained archive needs validation/)
  assert.equal(root.root.findByProps({ id: 'location' }).children.join(''), '?debug=1&bundle_page=2')
  assert.ok(requests.some(({ url }) => url.pathname === '/api/obd/bundles' && url.searchParams.get('page') === '2'))
  await act(async () => button(root, 'Validate').props.onClick())
  await flush()
  assert.ok(requests.some(({ url, method }) => url.pathname === '/api/obd/bundles/1/validate' && method === 'POST'))
  assert.match(text(root), /OBD bundle validated/)
  await act(async () => button(root, 'Previous').props.onClick())
  await flush()
  assert.equal(root.root.findByProps({ id: 'location' }).children.join(''), '?debug=1')
  assert.match(text(root), /retained-drive-11/)
})

test('invalid bundle bookmarks load the first page and empty old pages retain a way back', async t => {
  for (const value of ['bad', '0', '-1', '1.5', '1000000001']) {
    await t.test(`invalid page ${value}`, async t => {
      const { requests } = await mount(t, { entry: `/backup?bundle_page=${value}` })
      const calls = requests.filter(({ url }) => url.pathname === '/api/obd/bundles')
      assert.equal(calls[0].url.searchParams.get('page'), '1', value)
    })
  }
  const { root } = await mount(t, { entry: '/backup?bundle_page=9', getBundles: page => paginated([], page, 1, 0) })
  assert.match(text(root), /No stored OBD bundles on this page/)
  assert.equal(button(root, 'Previous').props.disabled, false)
  await act(async () => button(root, 'Previous').props.onClick())
  await flush()
  assert.equal(root.root.findByProps({ id: 'location' }).children.join(''), '')
})

test('failed background status refresh retains independent sections and marks cached progress stale until retry succeeds', async t => {
  let fail = false
  const running = { ...idle, state: 'running', phase: 'transferring', speed_mbs_recent: 6 }
  const { root, client } = await mount(t, { getStatus: () => { if (fail) throw new Error('Status temporarily unavailable'); return running } })
  assert.equal(root.root.findByProps({ label: 'Speed' }).props.value, '6.0 MB/s')
  fail = true
  await act(async () => { await client.refetchQueries({ queryKey: ['ingest-status'] }) })
  await flush()
  assert.match(text(root), /Could not refresh backup status/)
  assert.match(text(root), /Showing last known backup values/)
  assert.match(text(root), /retained-drive-11/)
  assert.match(text(root), /Head-unit activity/)
  assert.match(text(root), /Recent transfers/)
  assert.ok(button(root, 'Recover stored bundles'))
  assert.equal(root.root.findByProps({ label: 'Status' }).props.value, 'Status unavailable')
  assert.equal(root.root.findByProps({ label: 'Speed' }).props.value, '—')
  assert.equal(root.root.findAllByProps({ role: 'progressbar' }).length, 0)
  assert.ok(button(root, 'Cancel'), 'cancellation remains reachable for a previously running transfer')
  fail = false
  await act(async () => button(root, 'Try again').props.onClick())
  await flush()
  assert.doesNotMatch(text(root), /Showing last known backup values/)
  assert.equal(root.root.findByProps({ label: 'Speed' }).props.value, '6.0 MB/s')
})

test('initial status failure keeps stored data reachable and blocks starting a backup from unknown state', async t => {
  const { root } = await mount(t, { getStatus: () => { throw new Error('Status unavailable') } })
  assert.match(text(root), /Could not refresh backup status/)
  assert.match(text(root), /retained-drive-11/)
  assert.match(text(root), /Head-unit activity/)
  assert.equal(button(root, 'Pull now').props.disabled, true)
  assert.equal(root.root.findByProps({ label: 'Last copied' }).props.value, '—')
  assert.doesNotMatch(text(root), /Showing last known backup values/)
})

test('retained activity cleanup is visible without promising an immediate new sync', async t => {
  const { root } = await mount(t, { eventStream: { sync_active: true, sync_phase: 'cleanup_pending', sync_age_s: 180, last_error: 'timeout' } })
  assert.match(text(root), /Activity sync is waiting for cleanup/)
  assert.match(text(root), /Running for 3m/)
  assert.match(text(root), /after the current attempt finishes/)
  assert.match(text(root), /retained-drive-11/)
  assert.doesNotMatch(text(root), /will retry next visit/)
})

test('activity mirror health follows backend phases and disappears after completion', async t => {
  const { root, client } = await mount(t, { eventStream: { sync_active: true, sync_phase: 'reading', sync_age_s: 2 } })
  assert.match(text(root), /Reading the activity snapshot/)
  await act(async () => client.setQueryData(['obd-status'], current => ({ ...current, eventStream: { syncActive: true, syncPhase: 'storing', syncAgeS: 3 } })))
  await flush()
  assert.match(text(root), /Saving the activity snapshot/)
  await act(async () => client.setQueryData(['obd-status'], current => ({ ...current, eventStream: { syncActive: false, syncPhase: 'idle', lastError: null } })))
  await flush()
  assert.doesNotMatch(text(root), /Reading the activity snapshot|Saving the activity snapshot|waiting for cleanup/)
})


const timedRun = {
  ...idle, state: 'running', phase: 'transferring', started_at: '2026-10-01T05:00:00Z',
  unit_online: true, unit_observation_fresh: true, unit_observation_age_s: 0, unit_observation_ttl_s: 10,
  ignition_state: 'off', sleep_countdown_source: 'estimated', sleep_countdown_remaining_s: 120,
  sleep_countdown_valid_for_s: 10,
}

test('stop acknowledgement does not revive a stale timer, clear a refresh failure or leak to the next run', async t => {
  let current = timedRun
  let pending
  const { root, client } = await mount(t, { getStatus: () => pending ?? current })
  const timer = () => root.root.findByProps({ label: 'Estimated sleep' }).props.value
  const key = ['ingest-status']
  const observed = Date.now() - 20_000
  await act(async () => {
    client.setQueryData(key, client.getQueryData(key), { updatedAt: observed })
  })
  await flush()
  assert.equal(timer(), 'Unknown')
  const { promise, reject } = Promise.withResolvers()
  pending = promise
  await act(async () => button(root, 'Cancel').props.onClick())
  await flush()
  assert.equal(button(root, 'Stopping…').props.disabled, true)
  assert.equal(client.getQueryState(key).dataUpdatedAt, observed)
  assert.equal(client.getQueryData(key).cancellationRequested, undefined)
  assert.equal(timer(), 'Unknown')
  await act(async () => reject(new Error('No new camera reading')))
  await flush()
  assert.match(text(root), /Could not refresh backup status/)
  assert.equal(timer(), 'Unknown')
  assert.equal(client.getQueryState(key).dataUpdatedAt, observed)
  pending = null
  current = { ...timedRun, started_at: '2026-10-01T05:05:00Z', unit_observation_fresh: false }
  await act(async () => client.refetchQueries({ queryKey: key }))
  await flush()
  assert.equal(button(root, 'Cancel').props.disabled, false)
  assert.equal(timer(), 'Unknown')
  current = { ...current, unit_observation_fresh: true }
  await act(async () => client.refetchQueries({ queryKey: key }))
  await flush()
  assert.equal(timer(), '2m')
})

test('sleep ticks update the live readout without redrawing transfer or bundle rows', async t => {
  let now = Date.now()
  const originalNow = Date.now
  const originalInterval = globalThis.setInterval
  const callbacks = []
  Date.now = () => now
  globalThis.setInterval = (callback, ms) => {
    if (ms !== 1000) return originalInterval(callback, ms)
    callbacks.push(callback)
    return -callbacks.length
  }
  t.after(() => { Date.now = originalNow; globalThis.setInterval = originalInterval })
  const { root } = await mount(t, { getStatus: () => timedRun })
  const rows = () => root.root.findAllByType('tr').map(row => row.props)
  const previous = rows()
  assert.equal(previous.length, 4)
  assert.equal(callbacks.length, 1)
  const estimate = () => root.root.findByProps({ label: 'Estimated sleep' }).props.value
  assert.equal(estimate(), '2m')
  now += 5000
  await act(async () => callbacks[0]())
  assert.equal(estimate(), '1m 55s')
  rows().forEach((row, index) => assert.equal(row, previous[index]))
})

function disclosure(root, label) {
  return root.root.findAllByType('details').find(node => node.findByType('summary').children.includes(label))
}

test('recent transfers precede collapsed diagnostics and deep links expose their selected history', async t => {
  const { root } = await mount(t, { entry: '/backup?transfer_page=2&bundle_page=2' })
  const body = text(root)
  assert.ok(body.indexOf('Last transfer') < body.indexOf('Recent transfers'))
  assert.ok(body.indexOf('Recent transfers') < body.indexOf('Device and diagnostics'))
  assert.equal(disclosure(root, 'Recent transfers').props.open, true)
  assert.equal(disclosure(root, 'Stored OBD bundles').props.open, true)
  assert.ok(!disclosure(root, 'Head-unit activity').props.open)
  const actions = root.root.findAllByType('span').find(node => node.children[0] === 'Actions')
  assert.match(actions.parent.props.className, /relative/)
  for (const table of root.root.findAllByType('table')) {
    const labels = table.findAllByType('td').map(cell => cell.props['data-label'])
    assert.ok(labels.every(Boolean), 'every stacked cell carries its column heading on a phone')
  }
})

test('only the open, newest activity page polls, preserving six loaded pages across inserts and retries', async t => {
  let total = 280, fail = false
  const calls = []
  const getEvents = params => {
    if (params.get('kind')) return paginated([])
    const page = Number(params.get('page'))
    calls.push(page)
    if (fail) throw new Error('Temporarily unavailable')
    const size = Number(params.get('page_size'))
    // Deliberately identical producer fields. Distinct row IDs must survive a merge.
    const items = Array.from({ length: Math.min(size, total - (page - 1) * size) }, (_, index) => {
      const id = total - (page - 1) * size - index
      return {
        id, sequence: 1, build_git_sha: 'abcdef', occurred_at: '2026-10-01T05:00:00Z',
        received_at: '2026-10-01T05:01:00Z', kind: 'app.boot', level: 'info',
        outcome: 'ok', app_version_name: '1', metrics: {},
      }
    })
    return { items, page, total, page_size: size, pages: Math.ceil(total / size) }
  }
  const { root, client } = await mount(t, { getEvents })
  const toggle = async open => {
    await act(async () => disclosure(root, 'Head-unit activity').props.onToggle({ currentTarget: { open } }))
    await flush()
  }
  const queryKey = ['obd-app-events', 'backup']
  const refresh = async () => {
    await act(async () => client.refetchQueries({ queryKey }))
    await flush()
  }
  const loadEarlier = async () => {
    await act(async () => button(root, 'Load earlier activity').props.onClick())
    await flush()
  }
  const check = length => {
    const ids = client.getQueryData(queryKey).items.map(item => item.id)
    assert.deepEqual(ids, Array.from({ length }, (_, index) => total - index))
    assert.equal(root.root.findByProps({ 'aria-label': 'OBD app activity' }).findAllByType('li').length, length)
  }
  assert.deepEqual(calls, [])
  await toggle(true)
  for (let page = 2; page <= 6; page++) await loadEarlier()
  assert.deepEqual(calls, [1, 2, 3, 4, 5, 6])
  check(240)
  total += 1
  await refresh()
  assert.deepEqual(calls, [1, 2, 3, 4, 5, 6, 1])
  check(241)
  fail = true
  await loadEarlier()
  assert.match(text(root), /Could not load earlier activity/)
  check(241)
  fail = false
  await loadEarlier()
  check(280)
  await loadEarlier()
  check(281)
  assert.equal(button(root, 'Load earlier activity'), undefined)
  total += 50
  await refresh()
  check(40)
  assert.match(text(root), /no longer overlap/)
  total += 1 // A second import lands after the poll but before the second page arrives.
  await loadEarlier()
  assert.deepEqual(calls.slice(-2), [2, 1])
  check(80)
  await toggle(false)
  const count = calls.length
  await refresh()
  assert.equal(calls.length, count)
})
