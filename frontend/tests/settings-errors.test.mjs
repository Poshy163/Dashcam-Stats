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

const directory = await mkdtemp(fileURLToPath(new URL('../node_modules/.settings-errors-test-', import.meta.url)))
after(() => rm(directory, { recursive: true, force: true }))
await build({
  stdin: {
    contents: `export { default as Settings } from '@/pages/Settings'; export { api } from '@/lib/api'; export { clearSettingError, settingsSaveErrors } from '@/lib/settingsErrors'`,
    resolveDir: fileURLToPath(new URL('..', import.meta.url)), loader: 'tsx',
  },
  outfile: path.join(directory, 'settings.mjs'), bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
  external: ['react', 'react/*', 'react-router-dom', '@tanstack/react-query'],
  alias: { '@': fileURLToPath(new URL('../src', import.meta.url)) },
})
const { Settings, api, clearSettingError, settingsSaveErrors } = await import(pathToFileURL(path.join(directory, 'settings.mjs')).href)

const field = (key, label, type, value) => ({
  key, label, type, value, default: value, description: '', minimum: 1, maximum: 60,
  choices: [], unit: null, dangerous: false, requires: null, read_only: false, is_default: false,
})
const categories = () => [
  { key: 'general', label: 'General', description: '', settings: [field('general.timezone', 'Timezone', 'string', 'Australia/Adelaide')] },
  { key: 'scanner', label: 'Scanner', description: '', settings: [field('scanner.interval_minutes', 'Scan interval', 'int', 5)] },
]
const text = node => typeof node === 'string' ? node : (node.children ?? []).map(text).join('')

async function mount(t, initial = 'scanner') {
  const client = new QueryClient({ defaultOptions: { queries: { enabled: false, retry: false, gcTime: Infinity }, mutations: { retry: false } } })
  client.setQueryData(['settings'], categories())
  const originalUpdate = api.settings.update
  const summaryFocus = []
  let root
  await act(async () => {
    root = create(React.createElement(QueryClientProvider, { client },
      React.createElement(MemoryRouter, { initialEntries: [`/settings?category=${initial}`] }, React.createElement(Settings))), {
      createNodeMock: element => element.props.role === 'alert' ? {
        focus: () => summaryFocus.push('focused'), scrollIntoView: () => {},
      } : null,
    })
  })
  t.after(async () => {
    await act(async () => root.unmount())
    client.clear()
    api.settings.update = originalUpdate
  })
  const button = label => root.root.findAll(node => node.type === 'button' && text(node) === label)[0]
  const input = key => root.root.findByProps({ id: `setting-${key.replaceAll('.', '-')}` })
  const edit = async (key, value) => act(async () => input(key).props.onChange({ target: { value } }))
  const click = async label => {
    assert.ok(button(label), `button ${label} exists`)
    await act(async () => { button(label).props.onClick(); await new Promise(resolve => setTimeout(resolve, 0)) })
  }
  const alerts = () => root.root.findAll(node => node.props.role === 'alert')
  return { root, client, button, input, edit, click, alerts, summaryFocus }
}

test('Advanced shows local snapshot scope and never stages a restore on inventory refresh', async t => {
  const oldFetch = globalThis.fetch
  const oldWindow = globalThis.window
  const requests = []
  let prompt, inventory = {
    status: 'available', count: 3, total_bytes: 4194304, latest_bytes: 1048576,
    latest_modified_at: '2026-12-10T10:20:30Z',
  }
  globalThis.window = { confirm: message => { prompt = message; return false } }
  globalThis.fetch = async (url, init) => {
    requests.push([url, init?.method ?? 'GET'])
    return Response.json(url === '/api/system/database' ? { local_backups: inventory } : {})
  }
  t.after(() => { globalThis.fetch = oldFetch; globalThis.window = oldWindow })
  const view = await mount(t, 'advanced')
  await act(async () => {
    view.client.setQueryData(['settings'], [{ key: 'advanced', label: 'Advanced', settings: [] }])
    await new Promise(resolve => setTimeout(resolve, 10))
  })
  const section = () => view.root.root.findByProps({ 'aria-label': 'Backup and recovery' })
  assert.match(text(section()), /1\.00 MiB/)
  assert.match(text(section()), /3 · 4\.00 MiB total/)
  assert.match(text(section()), /exclude footage and media/)
  assert.match(text(section()), /cannot confirm a successful restore, an off-host copy/)
  assert.match(text(section()), /Stage restore for next restart/)
  const target = { files: [{}], value: 'test.db' }
  await act(async () => section().findByType('input').props.onChange({ target }))
  assert.match(prompt, /replace the live database on the next container restart/)
  assert.equal(target.value, '')
  for (const [next, expected] of [
    [{ status: 'available', count: 0 }, /No local SQLite snapshots/],
    [{ status: 'unavailable' }, /inventory unavailable/],
    [{ status: 'external' }, /external database/],
  ]) {
    inventory = next
    await view.click('Refresh inventory')
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 5)) })
    assert.match(text(section()), expected)
  }
  assert.equal(section().findAllByType('input').length, 0)
  assert.equal(section().findAllByType('a').length, 0)
  assert.ok(requests.every(([url, method]) => method === 'GET' && !url.endsWith('/restore')))
})

test('cleanup needs a current three-rule preview and protects edits, failed runs and dangerous resets', async t => {
  const view = await mount(t, 'storage')
  const storage = { key: 'storage', label: 'Storage', settings: [
    { ...field('storage.enable_deletion', 'Actually delete files', 'bool', true), dangerous: true },
    { ...field('storage.delete_idle', 'Delete static clips', 'bool', false), dangerous: true, default: true },
  ] }
  const oldFetch = globalThis.fetch
  const oldWindow = globalThis.window
  t.after(() => { globalThis.fetch = oldFetch; globalThis.window = oldWindow })
  const requests = [], prompts = []
  let confirm = false, stale = true, complete = false, saveDone
  const awaitingSave = new Promise(resolve => { saveDone = resolve })
  globalThis.window = { confirm: message => { prompts.push(message); return confirm } }
  globalThis.fetch = async (url, init) => {
    requests.push(url)
    if (url === '/api/settings/reset') return Response.json([storage])
    if (url === '/api/settings') { await awaitingSave; return Response.json([storage]) }
    const run = url === '/api/retention/run?preview_id=review%2B1'
    assert.ok(run || url === '/api/retention/plan')
    assert.equal(init.method, 'POST')
    if (run && stale) return Response.json({ detail: 'Changed' }, { status: 409 })
    return Response.json({
      bytes_before: 1e6, bytes_limit: 5e5, bytes_to_free: 0, candidates: [], skipped: {},
      would_delete_count: 2, would_free_bytes: 2048, blocked: false, preview_id: 'review+1',
      passes: (complete ? ['size', 'idle', 'parked'] : ['size']).map(rule => ({
        rule, enabled: rule !== 'idle', candidate_count: 1, candidate_bytes: 1024,
        deleted_count: run && rule === 'parked' ? 1 : 0, deleted_bytes: run && rule === 'parked' ? 1024 : 0,
        skipped_count: 0, failed_count: run && rule === 'size' ? 1 : 0,
        blocked: false, blocked_reason: null, dry_run: !run,
      })),
    })
  }
  const wait = async () => act(async () => { await new Promise(resolve => setTimeout(resolve, 5)) })
  view.client.setQueryData(['settings'], [storage])
  await wait()
  const run = () => view.button('Run now')
  const reset = () => view.root.root.findAllByType('button').filter(b => text(b) === 'reset to default')[1]
  await act(async () => reset().props.onClick())
  assert.match(prompts.pop(), /Delete static clips.*permanently delete/)
  assert.equal(requests.length, 0)
  confirm = true
  await act(async () => reset().props.onClick())
  await wait()
  assert.deepEqual(requests, ['/api/settings/reset'])
  assert.equal(run().props.disabled, true)
  await view.click('Preview')
  await wait()
  assert.equal(run().props.disabled, true, 'missing passes prevent a run')
  complete = true
  await view.click('Preview')
  await wait()
  assert.equal(run().props.disabled, false)
  await act(async () => view.input('storage.enable_deletion').props.onChange({ target: { checked: false } }))
  assert.ok(run().props.disabled && view.button('Preview').props.disabled)
  await view.click('Save changes')
  assert.ok(run().props.disabled && view.button('Preview').props.disabled)
  saveDone()
  await wait()
  assert.equal(run().props.disabled, true)
  await view.click('Preview')
  await wait()
  await view.click('Run now')
  await wait()
  assert.equal(requests.at(-1), '/api/retention/run?preview_id=review%2B1')
  assert.match(prompts.at(-1), /Static clips and parked sessions/)
  assert.match(text(view.root.root), /Cleanup preview changed/)
  assert.equal(run().props.disabled, true)
  stale = false
  await view.click('Preview')
  await wait()
  await view.click('Run now')
  await wait()
  assert.match(text(view.root.root), /Recordings removed · 1 · 1.0 KB freed/)
  assert.match(text(view.root.root), /Failed · 1/)
  assert.equal(run().props.disabled, true, 'successful run also consumes its preview')
})

test('targeted reprocessing previews downstream stages and invalidates them on stage change', async t => {
  const view = await mount(t)
  const calls = []
  const original = globalThis.fetch
  t.after(() => { globalThis.fetch = original })
  globalThis.fetch = async (url, init) => {
    assert.equal(init.method, 'POST')
    calls.push([url, JSON.parse(init.body)])
    return Response.json({ matched: 7, skipped: 1, queued: url.endsWith('/preview') ? 0 : 6, stage_counts: { telemetry: 6, detection: 6 }, paused: true })
  }
  const click = async label => { await view.click(label); await act(async () => { await new Promise(resolve => setTimeout(resolve, 5)) }) }
  await click('Preview failed clips')
  assert.deepEqual(calls[0], ['/api/reprocess/preview', { stages: ['everything'], only_failed: true, only_outdated: false }])
  assert.match(text(view.root.root), /detection · 6/)
  await act(async () => view.root.root.findByProps({ 'aria-label': 'Analysis stages to reprocess' }).props.onChange({ target: { value: 'telemetry' } }))
  assert.ok(!view.button('Queue failed clips'))
  await click('Preview outdated clips')
  assert.equal(calls.length, 2)
  assert.deepEqual(calls[1], ['/api/reprocess/preview', { stages: ['telemetry'], only_failed: false, only_outdated: true }])
  await click('Queue outdated clips')
  assert.deepEqual(calls[2], ['/api/reprocess', { stages: ['telemetry'], only_failed: false, only_outdated: true }])
  assert.match(text(view.root.root), /Queued 6 recordings. Skipped 1. The queue remains paused/)
})

test('Storage shows saved HEVC status and confirms lossy replacement before editing', async t => {
  const view = await mount(t, 'storage')
  const key = 'storage.hevc_enabled'
  const intel = 'storage.hevc_intel'
  const parallel = 'storage.hevc_parallel'
  const cpu = 'storage.hevc_cpu_retry'
  const storage = { key: 'storage', label: 'Storage', description: '', settings: [
    { ...field(key, 'Archive', 'bool', false), dangerous: true },
    { ...field(intel, 'Intel encoding', 'bool', true), requires: key },
    { ...field(parallel, 'Parallel encoding', 'bool', true), requires: intel },
    { ...field(cpu, 'Retry skipped front clips with CPU x265', 'bool', false), requires: key },
  ] }
  const oldFetch = globalThis.fetch
  t.after(() => { globalThis.fetch = oldFetch })
  let encoderFields = {}
  globalThis.fetch = async url => {
    assert.equal(url, '/api/retention/hevc')
    return new Response(JSON.stringify({
      enabled: false, paused: false, backup_active: false, analysis_active: false,
      eligible: 31, running: 0, completed: 18, skipped: 1, errors: 0,
      saved_bytes: 1048576, last_reason: 'size_savings',
      ...encoderFields,
    }))
  }
  const status = await api.retention.hevc()
  const show = async changes => {
    await act(async () => {
      view.client.setQueryData(['retention', 'hevc'], { ...status, ...changes })
      await new Promise(resolve => setTimeout(resolve, 0))
    })
  }
  await show({})
  await act(async () => {
    view.client.setQueryData(['settings'], [...categories(), storage])
    await new Promise(resolve => setTimeout(resolve, 0))
  })
  const panel = () => text(view.root.root.findByProps({ 'aria-label': 'H.265 archive' }))
  assert.match(panel(), /Off/)
  assert.match(panel(), /permanently replaces/)
  assert.match(panel(), /Eligible31Active0Converted18Skipped1Errors0Saved1.0 MB/)
  assert.match(panel(), /saved too little space/)
  assert.doesNotMatch(panel(), /Skip and error details/, 'older servers omit the breakdown')
  assert.equal(view.input(intel).props.disabled, true)
  assert.equal(view.input(cpu).props.disabled, true)
  assert.equal(view.input(parallel).props.disabled, true, 'the archive is off even though Intel is selected')
  await act(async () => view.input(key).props.onChange({ target: { checked: true } }))
  assert.equal(view.input(key).props.checked, false)
  assert.match(text(view.root.root), /cannot restore the H.264 originals/)
  await view.click('I understand, apply it')
  assert.equal(view.input(key).props.checked, true)
  assert.equal(view.input(parallel).props.disabled, false)
  await act(async () => view.input(intel).props.onChange({ target: { checked: false } }))
  assert.equal(view.input(parallel).props.disabled, true)
  assert.equal(view.input(cpu).props.disabled, false, 'CPU retries depend only on the archive')
  assert.match(text(view.root.root), /Requires “Intel encoding” to be enabled/)
  await act(async () => view.input(intel).props.onChange({ target: { checked: true } }))
  assert.equal(view.input(parallel).props.disabled, false)
  assert.match(panel(), /Off/, 'an unsaved draft must not claim the server is converting')
  await show({ enabled: true, backupActive: true })
  assert.match(panel(), /Waiting for backup/)
  await show({ enabled: true, analysisActive: true })
  assert.match(panel(), /Waiting for analysis/)
  await show({ enabled: true, paused: true })
  assert.match(panel(), /Queue paused/)
  await show({ enabled: true, running: 1 })
  assert.match(panel(), /Converting/)
  assert.doesNotMatch(panel(), /Intel VAAPI|CPU x265/, 'older servers do not report the encoder')
  encoderFields = { enabled: true, running: 1, encoder: 'hevc_vaapi', intel_completed: 12 }
  await show(await api.retention.hevc())
  assert.match(panel(), /Converting with Intel VAAPI/)
  assert.match(panel(), /Intel VAAPI 12 · CPU x265 6/)
  await show({ enabled: true, running: 1, encoder: 'libx265', intelCompleted: 0 })
  assert.match(panel(), /Converting with CPU x265/)
  assert.match(panel(), /Intel VAAPI 0 · CPU x265 18/)
  await show({ enabled: true, running: 1, encoder: 'hevc_vaapi', analysisActive: true })
  assert.match(panel(), /Waiting for analysis/)
  assert.doesNotMatch(panel(), /Converting/)
  assert.doesNotMatch(panel(), /Estimating|Estimated finish/, 'older servers omit the timing fields')
  await show({ enabled: true, running: 1, etaSamples: 2, etaSeconds: null })
  assert.match(panel(), /Estimating time remaining · 2 of 3 clips timed/)
  encoderFields = { ...encoderFields, eta_samples: 12, eta_encoder: 'hevc_vaapi', eta_seconds: 180000 }
  const active = await api.retention.hevc()
  await show(active)
  assert.match(panel(), /Estimated processing time left · 2 days 2h/)
  assert.match(panel(), /Based on 12 recent Intel VAAPI clips, including skips/)
  assert.match(panel(), /Estimated finish/)
  const updatedAt = view.client.getQueryState(['retention', 'hevc']).dataUpdatedAt
  const time = view.root.root.findByProps({ 'aria-label': 'H.265 archive' }).findByType('time')
  assert.equal(time.props.dateTime, new Date(updatedAt + 180000000).toISOString())
  for (const hold of [{ paused: true }, { backupActive: true }, { analysisActive: true }, { running: 0 }]) {
    await show({ ...active, ...hold })
    assert.match(panel(), /Estimated processing time left/)
    assert.doesNotMatch(panel(), /Estimated finish/)
  }
  await show({ ...active, enabled: false })
  assert.doesNotMatch(panel(), /Estimated finish|Estimated processing time left/)
  await show({ ...active, eligible: 0, running: 0, etaSeconds: 0 })
  assert.match(panel(), /No eligible clips left/)
  assert.doesNotMatch(panel(), /Estimated finish/)

  encoderFields = {
    ...encoderFields, running: 2, parallel_active: true, fallback_active: 0,
    parallel_completed: 8, parallel_fallbacks: 2, eta_parallel: true,
    eta_batches: 2, eta_samples: 4, eta_seconds: null, clips_per_hour: null,
  }
  await show(await api.retention.hevc())
  assert.match(panel(), /Converting with Intel VAAPI · Parallel batch · 2 active/)
  assert.match(panel(), /Low-power Intel · 8 converted · 2 retried with the standard encoder/)
  assert.match(panel(), /Estimating time remaining · 2 of 3 parallel batches timed/)
  assert.doesNotMatch(panel(), /retrying|Estimated finish|clips\/hour/)
  encoderFields = {
    ...encoderFields, encoder: 'mixed', fallback_active: 1, eta_batches: 3,
    eta_samples: 6, eta_seconds: 7200, clips_per_hour: 168,
  }
  const pair = await api.retention.hevc()
  await show(pair)
  assert.match(panel(), /Intel VAAPI and CPU x265 · Parallel batch · 2 active · 1 retrying/)
  assert.match(panel(), /Based on 6 clips in 3 recent parallel batches, including skips/)
  assert.match(panel(), /168 clips\/hour/)
  assert.match(panel(), /Estimated finish/)
  await show({ ...pair, running: 1, encoder: 'libx265' })
  assert.match(panel(), /CPU x265 · Parallel batch · 1 active · 1 retrying/)
  await show({ ...pair, backupActive: true })
  assert.match(panel(), /Waiting for backup/)
  assert.doesNotMatch(panel(), /Parallel batch · 2 active|Estimated finish/)
  await show({ ...active, etaParallel: false, etaBatches: 0, clipsPerHour: 81 })
  assert.match(panel(), /81 clips\/hour/)
  assert.doesNotMatch(panel(), /parallel batches|Parallel batch|retrying/)
  assert.doesNotMatch(panel(), /CPU retry queue/, 'older servers have no second queue')
})

test('Storage groups archive reasons in server order and hides empty groups', async t => {
  const view = await mount(t, 'storage')
  const storage = { key: 'storage', label: 'Storage', description: '', settings: [
    field('storage.hevc_enabled', 'Archive', 'bool', true),
  ] }
  const oldFetch = globalThis.fetch
  t.after(() => { globalThis.fetch = oldFetch })
  globalThis.fetch = async () => new Response(JSON.stringify({
    enabled: true, paused: false, backup_active: false, analysis_active: false,
    eligible: 0, running: 0, completed: 18, skipped: 1256, errors: 12, saved_bytes: 1048576,
    last_reason: 'source_probe_failed',
    skip_reasons: [
      { reason: 'size_savings', count: 1250 }, { reason: 'quality', count: 6 },
    ],
    error_reasons: [
      { reason: 'source_probe_failed', count: 5 }, { reason: 'output_probe_failed', count: 3 },
      { reason: 'quality_check_failed', count: 2 }, { reason: 'RuntimeError', count: 1 },
      { reason: 'unknown', count: 1 },
    ],
  }))
  const status = await api.retention.hevc()
  const show = async (changes = {}) => act(async () => {
    view.client.setQueryData(['settings'], [...categories(), storage])
    view.client.setQueryData(['retention', 'hevc'], { ...status, ...changes })
    await new Promise(resolve => setTimeout(resolve, 0))
  })
  await show()
  const panel = view.root.root.findByProps({ 'aria-label': 'H.265 archive' })
  const details = panel.findByType('details')
  assert.equal(text(details.findByType('summary')), 'Skip and error details')
  assert.ok(!details.props.open)
  assert.deepEqual(details.findAllByType('h4').map(text), ['Skipped clips', 'Errors'])
  assert.deepEqual(details.findAllByType('dt').map(text), [
    'Saved less than 10%', 'Too much detail lost', 'Could not inspect the original',
    'Could not inspect the converted file', 'Could not compare video quality',
    'Processing error', 'Reason unavailable',
  ])
  assert.deepEqual(details.findAllByType('dd').map(text), [
    (1250).toLocaleString(), '6', '5', '3', '2', '1', '1',
  ])
  assert.match(text(panel), /Latest note · Could not inspect the original/)
  await show({ skipReasons: [], errorReasons: [{ reason: 'new_check_failed', count: 1 }] })
  assert.deepEqual(details.findAllByType('h4').map(text), ['Errors'])
  assert.match(text(details), /New check failed/)
  await show({ skipReasons: [], errorReasons: [] })
  assert.equal(panel.findAllByType('details').length, 0)
  await show({ history: {
    windows: [
      { hours: 1, arrivals: 4, completed: 50, skipped: 10, errors: 1, monitoredSeconds: 0, coolingSeconds: 0 },
      { hours: 6, arrivals: 12, completed: 99, skipped: 17, errors: 3, monitoredSeconds: 1200, coolingSeconds: 120 },
    ],
    lastSuccessAt: new Date().toISOString(),
    recentFailures: [{ recordingId: 78, at: new Date().toISOString(), encoder: 'hevc_vaapi', stage: 'comparison',
      category: 'decode_error', exitCode: 0, elapsedS: 0, sourceDecode: 'ok', candidateDecode: 'failed' }],
  } })
  const history = panel.findByProps({ 'aria-label': 'Archive history' })
  assert.equal(history.findByType('a').props.href, '/recordings/78')
  assert.match(text(history), /Last hour4 new clips/)
  assert.match(text(history), /Last 6 hours12 new clips/)
  assert.match(text(history), /2m of 20m monitored/)
  assert.match(text(history), /No CPU cooling data/)
  assert.match(text(history), /Comparison · Decode error · Intel VAAPI · Exit 0 · 0.00s/)
  assert.match(text(history), /Original decode ok · Converted decode failed/)
})

test('Storage shows a separate CPU retry ETA with independent samples, saves and activity', async t => {
  const view = await mount(t, 'storage')
  const key = 'storage.hevc_enabled'
  const cpu = 'storage.hevc_cpu_retry'
  const storage = { key: 'storage', label: 'Storage', description: '', settings: [
    field(key, 'Archive', 'bool', true),
    { ...field(cpu, 'Retry skipped front clips with CPU x265', 'bool', false), requires: key },
  ] }
  const oldFetch = globalThis.fetch
  t.after(() => { globalThis.fetch = oldFetch })
  let thermal = {}
  globalThis.fetch = async () => new Response(JSON.stringify({
    enabled: true, paused: false, backup_active: false, analysis_active: false,
    eligible: 31, running: 2, completed: 18, skipped: 3, errors: 0,
    saved_bytes: 10485760, last_reason: null, encoder: 'hevc_vaapi',
    skip_reasons: [{ reason: 'quality', count: 3 }],
    parallel_active: true, fallback_active: 1, eta_batches: 5, eta_parallel: true,
    eta_samples: 10, eta_seconds: 180000, clips_per_hour: 155,
    cpu_retry: {
      enabled: true, eligible: 3, running: 1, completed: 2, skipped: 1, errors: 0,
      saved_bytes: 1048576, last_reason: 'quality', eta_samples: 3, eta_seconds: 7200,
      clips_per_hour: 2,
      ...thermal,
    },
  }))
  const active = await api.retention.hevc()
  const show = async (changes = {}, retry = {}) => {
    await act(async () => {
      view.client.setQueryData(['retention', 'hevc'], {
        ...active, ...changes, cpuRetry: { ...active.cpuRetry, ...retry },
      })
      await new Promise(resolve => setTimeout(resolve, 0))
    })
  }
  await show({}, { enabled: false, running: 0 })
  await act(async () => {
    view.client.setQueryData(['settings'], [...categories(), storage])
    await new Promise(resolve => setTimeout(resolve, 0))
  })
  const archive = () => text(view.root.root.findByProps({ 'aria-label': 'H.265 archive' }))
  const queue = () => view.root.root.findByProps({ 'aria-label': 'CPU retry queue' })
  const panel = () => text(queue())
  await act(async () => view.input(cpu).props.onChange({ target: { checked: true } }))
  assert.match(panel(), /Off/, 'a draft does not start the retry queue')
  assert.doesNotMatch(panel(), /Estimated finish|Estimated processing time left/)
  await show({}, { etaSamples: 2, etaSeconds: null, clipsPerHour: null })
  assert.match(panel(), /Estimating time remaining · 2 of 3 clips timed/)
  assert.match(archive(), /155 clips\/hour/)
  await show()
  assert.match(archive(), /Main queue · Converting with Intel VAAPI/)
  assert.match(archive(), /Main waiting31Main active2Converted18Skipped3Errors0Saved10\.0 MB/)
  assert.match(panel(), /Converting with CPU x265/)
  assert.match(panel(), /Eligible3Active1Converted2Skipped1Errors0Saved1\.0 MB/)
  assert.match(panel(), /2 clips\/hour/)
  assert.match(panel(), /Based on 3 recent CPU x265 clips/)
  assert.match(panel(), /recent waits between clips/)
  assert.match(panel(), /only the current retry queue/)
  assert.match(archive(), /Skip and error details/)
  assert.doesNotMatch(panel(), /Skip and error details|Assumes uninterrupted processing/)
  assert.match(panel(), /lost too much detail/)
  assert.doesNotMatch(panel(), /parallel|Intel|retrying|155 clips\/hour/i)
  const updatedAt = view.client.getQueryState(['retention', 'hevc']).dataUpdatedAt
  assert.equal(queue().findByType('time').props.dateTime, new Date(updatedAt + 7200000).toISOString())
  await show({}, { windowHours: 2, arrivals: 38, decisions: 13, netPerHour: 12.5, drainEtaSeconds: null })
  assert.match(panel(), /38 potential retries · 13 finished/)
  assert.match(panel(), /No finish date at this rate/)
  assert.match(panel(), /Current queue only/)
  assert.doesNotMatch(panel(), /Estimated finish/)
  await show({}, { windowHours: 2, arrivals: 3, decisions: 7, netPerHour: -2, drainEtaSeconds: 9000 })
  assert.match(panel(), /Estimated finish at the recent arrival rate/)
  assert.equal(queue().findByType('time').props.dateTime, new Date(view.client.getQueryState(['retention','hevc']).dataUpdatedAt + 9000000).toISOString())
  await show({ running: 0, eligible: 0 })
  assert.match(panel(), /Estimated finish/, 'CPU work can outlast the primary queue')
  for (const hold of [{ paused: true }, { backupActive: true }, { analysisActive: true }]) {
    await show(hold)
    assert.match(panel(), /Queue paused|Waiting for backup|Waiting for analysis/)
    assert.doesNotMatch(panel(), /Estimated finish|Converting/)
  }
  await show({ enabled: false })
  assert.match(panel(), /Stopping/)
  assert.doesNotMatch(panel(), /Estimated finish|Estimated processing time left/)
  await show({}, { eligible: 0, running: 0, etaSeconds: 0 })
  assert.match(panel(), /No eligible clips left/)
  assert.doesNotMatch(panel(), /Estimated finish/)
  assert.doesNotMatch(panel(), /CPU worker|°C|cooling/i, 'older servers do not supply thermal data')

  thermal = { worker_limit: 1, temperature_c: 87, thermal_state: 'cooling', pause_c: 86, resume_c: 79 }
  const cooling = (await api.retention.hevc()).cpuRetry
  await show({}, cooling)
  assert.match(panel(), /1 CPU worker · CPU package 87 °C · Pauses at 86 °C · Resumes at 79 °C/)
  assert.match(panel(), /Paused for cooling/)
  assert.match(panel(), /On hold1/)
  assert.doesNotMatch(panel(), /Converting|Estimat|clips\/hour/)
  assert.match(archive(), /Main queue · Converting with Intel VAAPI · Parallel batch · 2 active/)
  assert.match(archive(), /155 clips\/hour/)
  await show({ backupActive: true }, cooling)
  assert.match(panel(), /Waiting for backup/)
  assert.doesNotMatch(panel(), /Paused for cooling|Estimat|clips\/hour/)
  await show({}, { ...cooling, running: 0, thermalState: 'sensor_unavailable', temperatureC: null })
  assert.match(panel(), /Paused · CPU temperature unavailable/)
  assert.doesNotMatch(panel(), /CPU package|Estimat|clips\/hour/)
  await show({}, { ...cooling, thermalState: 'ready', temperatureC: 78 })
  assert.match(panel(), /CPU package 78 °C/)
  assert.match(panel(), /Converting with CPU x265/)
  assert.match(panel(), /Estimated finish/)
  await show({}, { ...cooling, enabled: false, running: 0 })
  assert.match(panel(), /Off/)
  assert.doesNotMatch(panel(), /Paused for cooling|Estimat|clips\/hour/)
})

test('a failed save on another category keeps both drafts and exposes navigation to its invalid field', async t => {
  const view = await mount(t)
  let submitted
  api.settings.update = async values => {
    submitted = values
    throw new Error('scanner.interval_minutes must be at least 1')
  }
  await view.edit('scanner.interval_minutes', '0')
  await view.click('General')
  await view.edit('general.timezone', 'Australia/Sydney')
  await view.click('Save changes')

  assert.deepEqual(submitted, { 'scanner.interval_minutes': 0, 'general.timezone': 'Australia/Sydney' })
  assert.equal(view.input('general.timezone').props.value, 'Australia/Sydney')
  assert.equal(view.alerts().length, 1)
  assert.match(text(view.alerts()[0]), /Your unsaved changes have been kept/)
  assert.match(text(view.alerts()[0]), /scanner.interval_minutes must be at least 1/)
  assert.ok(view.button('Scanner1 error'), 'the other category visibly marks its error')
  assert.equal(view.button('Scanner1 error').props['aria-label'], 'Scanner, 1 error')
  assert.deepEqual(view.summaryFocus, ['focused'], 'the failure summary is brought into keyboard focus')

  const focused = []
  const originalDocument = globalThis.document
  globalThis.document = { getElementById: id => id === 'setting-scanner-interval_minutes' ? {
    matches: () => false, scrollIntoView: () => {}, focus: () => focused.push(id),
  } : null }
  try {
    await view.click('Scanner · Scan interval')
  } finally {
    if (originalDocument === undefined) delete globalThis.document
    else globalThis.document = originalDocument
  }
  assert.deepEqual(focused, ['setting-scanner-interval_minutes'])
  assert.equal(view.input('scanner.interval_minutes').props.value, 0)
  assert.equal(view.input('scanner.interval_minutes').props['aria-invalid'], true)
  assert.match(view.input('scanner.interval_minutes').props['aria-describedby'], /-error/)

  await view.edit('scanner.interval_minutes', '2')
  assert.equal(view.alerts().length, 0, 'editing the invalid field clears its old validation result')
  assert.equal(view.input('scanner.interval_minutes').props['aria-invalid'], false)
  assert.ok(view.button('Scanner'), 'the category badge clears with its field error')
  await view.click('General')
  assert.equal(view.input('general.timezone').props.value, 'Australia/Sydney')
})

test('general save failures remain visible independently of the save footer and discard clears them', async t => {
  const view = await mount(t, 'general')
  api.settings.update = async () => { throw new Error('Could not contact the settings service') }
  await view.edit('general.timezone', 'Australia/Sydney')
  await view.click('Save changes')
  assert.match(text(view.alerts()[0]), /Could not contact the settings service/)
  await view.click('Discard')
  assert.equal(view.alerts().length, 0)
  assert.equal(view.input('general.timezone').props.value, 'Australia/Adelaide')
})

test('read-only and removed fields keep a useful summary without offering an impossible input focus', async t => {
  const view = await mount(t)
  api.settings.update = async () => { throw new Error('scanner.interval_minutes must be at least 1') }
  await view.edit('scanner.interval_minutes', '0')
  await view.click('Save changes')
  const readOnly = categories()
  readOnly[1].settings[0].read_only = true
  await act(async () => { view.client.setQueryData(['settings'], readOnly) })

  const focused = []
  const originalDocument = globalThis.document
  globalThis.document = { getElementById: id => id.endsWith('-field') ? {
    scrollIntoView: () => {}, focus: () => focused.push(id),
  } : { matches: () => true } }
  try {
    await view.click('Scanner · Scan interval')
  } finally {
    if (originalDocument === undefined) delete globalThis.document
    else globalThis.document = originalDocument
  }
  assert.equal(view.input('scanner.interval_minutes').props.disabled, true)
  assert.deepEqual(focused, ['setting-scanner-interval_minutes-field'])

  await act(async () => {
    view.client.setQueryData(['settings'], categories().slice(0, 1))
    await new Promise(resolve => setTimeout(resolve, 0))
  })
  assert.match(text(view.alerts()[0]), /scanner.interval_minutes \(not available in this view\)/)
  assert.equal(view.button('Scanner · Scan interval'), undefined)
})

test('late failure does not mark a newer draft invalid and editing one error preserves the others', () => {
  assert.deepEqual(settingsSaveErrors(
    'scanner.interval_minutes must be positive',
    { 'scanner.interval_minutes': 0 },
    { 'scanner.interval_minutes': 2 },
  ), { _: 'The previous settings save failed. Review your current changes and try again.' })
  assert.deepEqual(settingsSaveErrors(
    'scanner.interval_minutes_extra is invalid',
    { 'scanner.interval_minutes': 0, 'scanner.interval_minutes_extra': 4 },
    { 'scanner.interval_minutes': 0, 'scanner.interval_minutes_extra': 4 },
  ), { 'scanner.interval_minutes_extra': 'scanner.interval_minutes_extra is invalid' })
  assert.deepEqual(clearSettingError({ a: 'invalid a', b: 'invalid b', _: 'request failed' }, 'a'), { b: 'invalid b' })
})

test('backup creation and immutable downloads are separate actions', async t => {
  const oldFetch = globalThis.fetch
  const backup = { id: 'test-abc', size_bytes: 1048576, sha256: 'f'.repeat(64), created_at: '2027-01-01T01:10:00Z' }
  let created = 0
  globalThis.fetch = async (url, init) => {
    if (url === '/api/system/database/backup') {
      assert.equal(init.method, 'POST')
      created += 1
      return Response.json(backup)
    }
    return Response.json(url === '/api/system/database'
      ? { local_backups: { status: 'available', count: 0 }, downloads: created ? [backup] : [] }
      : {})
  }
  t.after(() => { globalThis.fetch = oldFetch })
  const view = await mount(t, 'advanced')
  await act(async () => {
    view.client.setQueryData(['settings'], [{ key: 'advanced', label: 'Advanced', settings: [] }])
    await new Promise(resolve => setTimeout(resolve, 10))
  })
  const section = () => view.root.root.findByProps({ 'aria-label': 'Backup and recovery' })
  assert.equal(section().findAllByType('a').length, 0)
  await view.click('Create database backup')
  await act(async () => { await new Promise(resolve => setTimeout(resolve, 20)) })
  await view.click('Refresh inventory')
  assert.equal(created, 1)
  assert.equal(section().findByType('a').props.href, '/api/system/database/backup/test-abc')
  assert.match(text(section()), /f{64}/)
})
