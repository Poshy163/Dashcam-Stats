import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { mkdtemp, rm } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { build } from 'esbuild'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

const directory = await mkdtemp(fileURLToPath(new URL('../node_modules/.receiver-health-', import.meta.url)))
after(() => rm(directory, { recursive: true, force: true }))
const outfile = path.join(directory, 'receiver.mjs')
await build({
  entryPoints: [fileURLToPath(new URL('../src/components/ReceiverHealth.tsx', import.meta.url))],
  outfile, bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
  external: ['react', 'react/*'],
  alias: { '@': fileURLToPath(new URL('../src', import.meta.url)) },
})
const { ReceiverHealth } = await import(pathToFileURL(outfile))
const at = '2027-01-01T05:00:00Z'
const sample = {
  unitOnline: true, ignitionState: 'off', state: 'idle',
  radioInventory: {
    state: 'partial', stale: false, observedAt: at,
    values: { android: '13', btCrashes: 0, driver: '5.15.123rc', country: 'GB', hci: '5.0' },
  },
  startupWatcher: {
    state: 'mismatch', versionCode: 41, watcherVersionCode: 39, ageSeconds: 0, checkedAt: at,
  },
}
const render = (status, requestFailed = false) =>
  renderToStaticMarkup(React.createElement(ReceiverHealth, { status, requestFailed }))

test('shows actual zero counters separately from unavailable fields and distinguishes watcher builds', () => {
  const html = render(sample)
  assert.match(html, /partial/)
  assert.match(html, /5\.15\.123rc/)
  assert.match(html, /Bluetooth<\/dt><dd[^>]*>0</)
  assert.match(html, /Firmware<\/dt><dd[^>]*>—</)
  assert.match(html, /Startup guard mismatch/)
  assert.match(html, /installed build 41/)
  assert.match(html, /watcher build 39/)
  assert.match(html, /heartbeat age at check 0s/)
})

test('offline, expired and failed refresh samples stay historical', () => {
  for (const html of [
    render({ ...sample, unitOnline: false }),
    render({ ...sample, unitObservationFresh: false }),
    render(sample, true),
    render({ ...sample, radioInventory: { ...sample.radioInventory, stale: true, state: 'unavailable' } }),
  ]) {
    assert.match(html, /Historical readings only/)
    assert.match(html, /Last parked sample/)
  }
  assert.match(render({ ...sample, unitOnline: false }), /Last startup guard check/)
})

test('old servers and disabled ingestion do not gain a misleading health indicator', () => {
  assert.equal(render({}), '')
  assert.equal(render({ ...sample, state: 'disabled' }), '')
  assert.match(render({ radioInventory: { state: 'unknown', values: {} } }), /Awaiting a parked check/)
})
