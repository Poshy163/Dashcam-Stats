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

test('Storage shows saved HEVC status and confirms lossy replacement before editing', async t => {
  const view = await mount(t, 'storage')
  const key = 'storage.hevc_enabled'
  const intel = 'storage.hevc_intel'
  const parallel = 'storage.hevc_parallel'
  const storage = { key: 'storage', label: 'Storage', description: '', settings: [
    { ...field(key, 'Archive', 'bool', false), dangerous: true },
    { ...field(intel, 'Intel encoding', 'bool', true), requires: key },
    { ...field(parallel, 'Parallel encoding', 'bool', true), requires: intel },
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
  assert.equal(view.input(intel).props.disabled, true)
  assert.equal(view.input(parallel).props.disabled, true, 'the archive is off even though Intel is selected')
  await act(async () => view.input(key).props.onChange({ target: { checked: true } }))
  assert.equal(view.input(key).props.checked, false)
  assert.match(text(view.root.root), /cannot restore the H.264 originals/)
  await view.click('I understand, apply it')
  assert.equal(view.input(key).props.checked, true)
  assert.equal(view.input(parallel).props.disabled, false)
  await act(async () => view.input(intel).props.onChange({ target: { checked: false } }))
  assert.equal(view.input(parallel).props.disabled, true)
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
