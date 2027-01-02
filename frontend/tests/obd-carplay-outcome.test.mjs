import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { mkdtemp, rm } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { build } from 'esbuild'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

const directory = await mkdtemp(fileURLToPath(new URL('../node_modules/.carplay-outcome-', import.meta.url)))
after(() => rm(directory, { recursive: true, force: true }))
const outfile = path.join(directory, 'outcome.mjs')
await build({
  entryPoints: [fileURLToPath(new URL('../src/components/ObdCarPlayOutcome.tsx', import.meta.url))],
  outfile, bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
  external: ['react', 'react/*', '@tanstack/react-query'],
  alias: { '@': fileURLToPath(new URL('../src', import.meta.url)) },
})
const { ObdCarPlayOutcome } = await import(pathToFileURL(outfile))
const mark = { at: '2026-11-27T00:00:00Z', afterIgnitionS: 0 }
const empty = {
  status: 'unknown', ignitionAt: mark.at, observedUntil: mark.at,
  hotspot: null, savedPhoneLease: null, phoneHandshake: null, videoSession: null, helper: null,
}
function render(overrides) {
  const client = new QueryClient()
  client.setQueryData(['obd-carplay-outcome', 'drive'], { ...empty, ...overrides })
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ObdCarPlayOutcome, { driveId: 'drive' })))
}

test('a requested reconnect alone leaves the outcome unknown', () => {
  const html = render({ helper: { ...mark, action: 'waiting_cycle', afterIgnitionS: 109 } })
  assert.match(html, /CarPlay outcome unknown/)
  assert.match(html, /Disconnect and reconnect requested at \+109 s/)
  assert.match(html, /Unobserved/)
})

test('a confirmed handoff labels its estimated decoder time separately from a displayed frame', () => {
  const html = render({ status: 'carplay_video', videoSession: { ...mark, afterIgnitionS: 49.4 } })
  assert.match(html, /Saved phone handshake and ZLink video confirmed/)
  assert.match(html, /ZLink video decoder start \(estimated\)/)
  assert.match(html, /\+49.4 s/)
  assert.match(html, /first frame shown on screen was not measured/)
})

test('an ambiguous ignition has no attributed timeline', () => {
  const html = render({ ignitionAt: null })
  assert.match(html, /could not link this recording to one ignition start/)
  assert.doesNotMatch(html, /Hotspot active/)
})

test('a plan and veto reasons are distinct from requests and handoff', () => {
  const html = render({
    status: 'saved_phone_joined',
    recoveryChecks: [
      { ...mark, stage: 'early', reason: 'handshake', afterIgnitionS: 34.6 },
      { ...mark, stage: 'plan', reason: 'ready', afterIgnitionS: 69.8 },
      { ...mark, stage: 'stalled', reason: 'stalled', afterIgnitionS: 92.2 },
    ],
    retryDue: { ...mark, afterIgnitionS: 102, outsideWindow: true },
  })
  assert.match(html, /No qualifying handshake/)
  assert.match(html, /No confirmed stall/)
  assert.match(html, /\+102 s \(outside the observed drive\)/)
  assert.match(html, /No recorded request/)
  assert.match(html, /CarPlay handoff<\/dt><dd>Unobserved/)
  assert.doesNotMatch(html, /video confirmed/)
})

test('shutdown and cross-ignition decoder summaries have different explanations', () => {
  const html = render({ videoSession: { ...mark, releaseScope: 'shutdown', releaseAfterStopS: 31.462 } })
  assert.match(html, /31.5 s after ignition off/)
  const cross = render({ videoSession: { ...mark, releaseScope: 'cross_ignition' } })
  assert.match(cross, /output cannot be assigned to one drive/)
})

test('a silent probe and vendor projection samples do not imply a working connection', () => {
  const html = render({
    watcherObserved: true,
    recoveryChecks: [{ ...mark, stage: 'silent', reason: 'lease',
      signals: ['saved_missing', 'minute_wait', 'discovery', 'iap_s=7', 'private-identifier'] }],
    projectionSamples: [{ ...mark, active: true, checkpointS: 75, afterIgnitionS: 75 }],
    missedCheckpointsS: [35],
  })
  assert.match(html, /CarPlay outcome unknown/)
  assert.match(html, /Phone identity unverified/)
  assert.match(html, /Extended connection check/)
  assert.match(html, /Socket event about a minute/)
  assert.match(html, /Bluetooth discovery active/)
  assert.match(html, /Apple attempt at ~\+7 s/)
  assert.match(html, /First on at \+75 s/)
  assert.match(html, /Missed checks at 35 s/)
  assert.match(html, /flag alone cannot confirm video/)
  assert.doesNotMatch(html, /private-identifier|video confirmed/)
})

test('observing the app alone leaves the watcher and the phone outcome unconfirmed', () => {
  const html = render({ projectionSamples: [{ ...mark, active: null }] })
  assert.match(html, /Recovery watcher<\/dt><dd>Unconfirmed/)
  assert.match(html, /Vendor projection flag<\/dt><dd>Unknown/)
  assert.doesNotMatch(html, /Saved Wi-Fi address missing|Off when observed/)
  assert.doesNotMatch(render({}), /Vendor projection flag|Phone identity unverified/)
})

test('socket timing alone does not diagnose a failed drive', () => {
  const html = render({ socketWaits: [
    { ...mark, event: 'error', durationS: 60.398 },
    { ...mark, at: '2027-01-02T00:02:00Z', event: 'eof', durationS: 59.719 },
  ] })
  assert.match(html, /Socket error 60.398 s after the Apple attempt/)
  assert.match(html, /Socket closed 59.719 s after the Apple attempt/)
  assert.match(html, /CarPlay outcome unknown/)
})
