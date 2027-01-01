import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { mkdtemp, rm } from 'node:fs/promises'
import { fileURLToPath, pathToFileURL } from 'node:url'
import path from 'node:path'
import { build } from 'esbuild'
import React from 'react'
import { act, create } from 'react-test-renderer'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'

const directory = await mkdtemp(fileURLToPath(new URL('../node_modules/.detail-state-test-', import.meta.url)))
after(() => rm(directory, { recursive: true, force: true }))
await build({
  stdin: {
    contents: `export { default as PlateDetail } from '@/pages/PlateDetail'; export { default as JourneyDetail } from '@/pages/JourneyDetail'; export { default as RecordingViewer } from '@/pages/RecordingViewer'; export { RecordingVideo } from '@/components/RecordingVideo'; export { default as RouteMap } from '@/components/RouteMap'; export { playbackSignals } from '@/lib/playbackTelemetry'; export { default as Recordings } from '@/pages/Recordings'; export { useTheme } from '@/lib/useTheme';`,
    resolveDir: fileURLToPath(new URL('..', import.meta.url)), loader: 'tsx',
  },
  outfile: path.join(directory, 'details.mjs'), bundle: true, format: 'esm', platform: 'node', jsx: 'automatic',
  external: ['react', 'react/*', 'react-router-dom', '@tanstack/react-query'],
  alias: { '@': fileURLToPath(new URL('../src', import.meta.url)) }, loader: { '.css': 'empty' },
  plugins: [{
    name: 'leaflet-context',
    setup(build) {
      build.onResolve({ filter: /^(leaflet|react-leaflet)$/ }, args => ({ path: args.path, namespace: 'test' }))
      build.onLoad({ filter: /.*/, namespace: 'test' }, args => ({
        contents: args.path === 'leaflet'
          ? 'export default { divIcon: value => value }'
          : `import React from 'react'; export function useMap() { return globalThis.__detailTestMap }; export const MapContainer = ({ children }) => React.createElement('div', null, children); export const Marker = () => null; export const Popup = () => null; export const Polyline = () => null; export const TileLayer = () => null;`,
        loader: 'js',
      }))
    },
  }],
})
const { PlateDetail, JourneyDetail, RecordingViewer, RecordingVideo, RouteMap, playbackSignals, Recordings, useTheme } = await import(pathToFileURL(path.join(directory, 'details.mjs')).href)

test('recording playback retries codec errors once and seeks back to the original position', async t => {
  let root, errors = 0, plays = 0
  await act(async () => { root = create(React.createElement(RecordingVideo, { recordingId: 42, onError: () => { errors++ } })) })
  t.after(() => act(() => root.unmount()))
  const video = () => root.root.findByType('video')
  const element = { currentTime: 12, duration: 60, paused: false, error: { code: 2 }, play: async () => { plays++ } }
  const event = { currentTarget: element }
  await act(async () => video().props.onError(event))
  assert.equal(errors, 1)
  assert.equal(video().props.src, '/stream/42')
  element.error.code = 3
  await act(async () => video().props.onError(event))
  assert.equal(video().props.src, '/stream/42?compatibility=true')
  assert.equal(errors, 1)
  element.currentTime = 0
  await act(async () => video().props.onLoadedMetadata(event))
  assert.equal(element.currentTime, 12)
  assert.equal(plays, 1)
  await act(async () => video().props.onError(event))
  assert.equal(errors, 2)
  element.currentTime = 0
  element.paused = true
  await act(async () => video().props.onLoadedMetadata(event))
  assert.equal(element.currentTime, 12)
  assert.equal(plays, 1, 'manual reload must not replay an old autoplay request')
})

test('HEVC recordings choose a supported stream and recover from audio-only playback', async t => {
  const previous = globalThis.document
  let support = ''
  const probes = []
  globalThis.document = { createElement(tag) {
    assert.equal(tag, 'video')
    return { canPlayType(mime) { probes.push(mime); return support } }
  } }
  const roots = []
  t.after(() => {
    if (previous === undefined) delete globalThis.document
    else globalThis.document = previous
    act(() => { for (const root of roots) root.unmount() })
  })
  async function mount(videoCodec, onError) {
    let root
    await act(async () => {
      root = create(React.createElement(RecordingVideo, { recordingId: 43, videoCodec, onError }))
    })
    roots.push(root)
    return () => root.root.findByType('video')
  }
  const original = '/stream/43'
  const compatible = '/stream/43?compatibility=true'
  assert.equal((await mount('h264'))().props.src, original)
  assert.equal(probes.length, 0)
  assert.equal((await mount('hevc'))().props.src, compatible)
  assert.match(probes[0], /hvc1/)
  support = 'probably'
  let failures = 0
  const video = await mount('hevc', () => { failures++ })
  assert.equal(video().props.src, original)
  await act(async () => video().props.onLoadedMetadata({ currentTarget: { videoWidth: 0, currentTime: 0, paused: true } }))
  assert.equal(video().props.src, compatible)
  assert.equal(failures, 0)
  let paused = false
  await act(async () => video().props.onLoadedMetadata({ currentTarget: { videoWidth: 0, pause() { paused = true } } }))
  assert.equal(failures, 1, 'an audio-only fallback reports a terminal playback failure')
  assert.equal(paused, true)
})

async function settle() {
  for (let n = 0; n < 4; n++) await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)) })
}

const plate = id => ({ id, display_text: `PLATE${id}`, best_confidence: 0.95, notes: `Saved notes for plate ${id}`, observation_count: 60, journey_count: 2, flagged: false, dismissed: false })
const sighting = text => ({ id: 44, recording_id: 11, normalised_text: text, raw_text: text, captured_at: '2026-10-19T01:00:00Z', ocr_confidence: 0.9, detection_confidence: 0.9, t_offset_s: 0, lat: null, lon: null })

async function mountDetail(t, { Component = PlateDetail, route = '/plates/:id', initial = '/plates/1', patchFails = false, correctionId = 2, correctionResponse, mergeResponse, observationsFor = () => [], respond, video } = {}) {
  const requests = []
  const oldFetch = globalThis.fetch
  globalThis.fetch = async (url, init) => {
    const request = new URL(url, 'http://localhost')
    requests.push({ url: request, init })
    if (request.pathname === '/api/settings/display') return new Response('{}')
    if (respond) return respond(request.pathname, init)
    const match = request.pathname.match(/^\/api\/plates\/(\d+)(?:\/(observations|correct|merge))?$/)
    assert.ok(match, `Unexpected request: ${url}`)
    if (match[2] === 'observations') return new Response(JSON.stringify({ items: await observationsFor(Number(match[1])), page: Number(request.searchParams.get('page') ?? 1), pages: 3, total: 60, page_size: 25 }))
    if (match[2] === 'correct') return correctionResponse ?? new Response(JSON.stringify(plate(correctionId)))
    if (match[2] === 'merge') return mergeResponse ?? new Response(JSON.stringify(plate(correctionId)))
    if (init?.method === 'PATCH' && patchFails) return new Response(JSON.stringify({ detail: 'Synthetic notes save failure' }), { status: 503 })
    return new Response(JSON.stringify(plate(Number(match[1]))))
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  let root, navigate, location
  function Observer() { navigate = useNavigate(); location = useLocation(); return null }
  t.after(async () => {
    if (root) await act(async () => root.unmount())
    client.clear()
    globalThis.fetch = oldFetch
  })
  await act(async () => {
    root = create(React.createElement(QueryClientProvider, { client }, React.createElement(MemoryRouter, { initialEntries: [initial] },
      React.createElement(Observer), React.createElement(Routes, null, React.createElement(Route, { path: route, element: React.createElement(Component) })),
    )), { createNodeMock: element => element.type === 'video' ? video : null })
  })
  await settle()
  return {
    root, requests, client,
    get pathname() { return location.pathname },
    input: label => root.root.findByProps({ 'aria-label': label }),
    button: label => root.root.findAllByType('button').find(button => button.children.join('') === label),
    async go(url) { await act(async () => navigate(url)); await settle() },
    async notes(value) { await act(async () => root.root.findByType('textarea').props.onChange({ target: { value } })) },
    async change(label, value) { await act(async () => this.input(label).props.onChange({ target: { value } })) },
    async click(label) { await act(async () => this.button(label).props.onClick()); await settle() },
  }
}

const clip = { id: 1, filename: 'front.ts', started_at: '2026-09-30T00:00:00Z', duration_s: 60, state: 'completed',
  protected: false, warnings: [], size_bytes: 12345, detection_state: 'done', telemetry_state: 'done', plate_state: 'done' }
const point = { t_offset_s: 12, speed_kmh: 92, has_fix: false, quality: {} }

async function mountRecording(t, respond, { initial = '/recordings/1', neighbours = () => Response.json({}), readyState = 4 } = {}) {
  const previous = globalThis.window
  const listeners = new Map()
  globalThis.window = {
    addEventListener(name, listener) { listeners.set(name, listener) },
    removeEventListener(name, listener) { if (listeners.get(name) === listener) listeners.delete(name) },
  }
  const video = {
    currentTime: 0, duration: 60, readyState, error: { code: 2 }, paused: true,
    async play() { this.paused = false },
    pause() { this.paused = true },
    load() { this.currentTime = 0; this.readyState = 0; this.error = null; this.paused = true },
  }
  const view = await mountDetail(t, { Component: RecordingViewer, initial, route: '/recordings/:id', video,
    respond: (url, init) => {
      if (url.endsWith('/telemetry')) return Response.json([point])
      if (url.endsWith('/neighbours')) return neighbours()
      if (url.endsWith('/detections') || url.endsWith('/plates')) return Response.json([])
      return respond(url, init)
    },
  })
  t.after(() => { globalThis.window = previous })
  return {
    ...view, video, snapshot: () => JSON.stringify(view.root.toJSON()),
    get pathname() { return view.pathname },
    async key(key, options = {}) {
      let handled = false
      await act(async () => listeners.get('keydown')({ key, preventDefault() { handled = true }, ...options }))
      return handled
    },
  }
}

test('recording shortcuts leave focused controls alone and navigation recovers from a failed adjacent clip lookup', async t => {
  const previous = globalThis.Element
  globalThis.Element = class {
    constructor(control) { this.control = control }
    closest(selector) { return selector.split(', ').includes(this.control) ? this : null }
  }
  t.after(() => { if (previous === undefined) delete globalThis.Element; else globalThis.Element = previous })
  let fails = true
  const view = await mountRecording(t, () => Response.json(clip), {
    neighbours: () => fails ? Response.json({ detail: 'Lookup unavailable' }, { status: 503 })
      : Response.json({ next: { id: 2, filename: 'next.ts' } }),
  })
  assert.match(view.snapshot(), /Could not load adjacent clips/)
  assert.doesNotMatch(view.snapshot(), /No more footage/)
  assert.equal(await view.key('ArrowRight', { shiftKey: true }), false)
  fails = false
  await view.click('Try again')
  assert.match(view.snapshot(), /Shift\+ArrowRight/)
  assert.match(view.snapshot(), /No more footage/, 'a real missing previous clip can now be reported')
  for (const control of ['button', 'video', 'summary', 'a', 'input', 'select', '[contenteditable]', '[role="switch"]', '[role="button"]']) {
    const target = new Element(control)
    assert.equal(await view.key(' ', { target }), false)
    assert.equal(await view.key('ArrowRight', { target }), false)
    assert.equal(await view.key('ArrowRight', { target, shiftKey: true }), false)
  }
  assert.equal(view.video.paused, true)
  assert.equal(view.video.currentTime, 0)
  assert.equal(await view.key(' ', { isComposing: true }), false)
  assert.equal(await view.key(' '), true)
  assert.equal(await view.key(' ', { repeat: true }), true)
  assert.equal(view.video.paused, false)
  await view.key('k')
  assert.equal(view.video.paused, true)
  await view.key('ArrowRight')
  assert.equal(view.video.currentTime, 5)
  assert.equal(await view.key('ArrowRight', { shiftKey: true }), true)
  assert.equal(view.pathname, '/recordings/2')
})

test('a delayed stream, codec fallback and manual retry retain the requested seek and allow a new selection', async t => {
  const view = await mountRecording(t, () => Response.json(clip), { initial: '/recordings/1?t=12', readyState: 0 })
  const media = () => view.root.root.findByType('video').props
  const video = view.video
  const emit = name => act(async () => media()[name]({ currentTarget: video }))
  assert.match(view.snapshot(), /92 km/)
  video.error = { code: 4 }
  await emit('onError')
  assert.match(media().src, /compatibility=true/)
  video.error = { code: 2 }
  await emit('onError')
  assert.match(view.snapshot(), /Retry at 0:12/)
  await view.click('Try again')
  await emit('onLoadStart')
  await emit('onPause')
  await emit('onTimeUpdate')
  assert.match(view.snapshot(), /Retrying playback/)
  video.readyState = 1
  await emit('onLoadedMetadata')
  assert.equal(video.currentTime, 12)
  assert.doesNotMatch(view.snapshot(), /Retrying playback|Could not play/)
  video.currentTime = 39.75
  video.error = { code: 2 }
  await emit('onError')
  assert.match(view.snapshot(), /Retry at 0:39/)
  await view.click('Try again')
  await emit('onTimeUpdate')
  video.readyState = 1
  await emit('onLoadedMetadata')
  assert.equal(video.currentTime, 39.75, 'a retry must not jump back to the original deep link')
  video.error = { code: 2 }
  await emit('onError')
  await view.go('/recordings/1?t=52')
  await view.click('Try again')
  video.readyState = 1
  await emit('onLoadedMetadata')
  assert.equal(video.currentTime, 52)
  assert.equal(video.paused, true)
})

test('theme and grid remain usable when the browser denies access to localStorage', async t => {
  const previous = new Map(['document', 'window', 'localStorage'].map(key => [key, Object.getOwnPropertyDescriptor(globalThis, key)]))
  let dark
  globalThis.window = { matchMedia: () => ({ matches: true }) }
  globalThis.document = { documentElement: { classList: { toggle: (_, value) => { dark = value } } } }
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, get() { throw new Error('storage denied') } })
  t.after(() => {
    for (const [key, descriptor] of previous) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor)
      else delete globalThis[key]
    }
  })
  function Library() {
    const { toggleTheme } = useTheme()
    return React.createElement(React.Fragment, null, React.createElement('button', { onClick: toggleTheme }, 'Theme'), React.createElement(Recordings))
  }
  function RouteView() { return React.createElement(Library, { key: useLocation().key }) }
  const view = await mountDetail(t, { Component: RouteView, initial: '/recordings', route: '/recordings',
    respond: () => Response.json({ page: 1, pages: 1, items: [], total: 0 }) })
  assert.equal(dark, false)
  assert.equal(view.button('Grid').props['aria-pressed'], true)
  await view.click('Theme')
  await view.click('Table')
  assert.equal(dark, true)
  assert.equal(view.button('Table').props['aria-pressed'], true)
  await view.go('/recordings?page=1')
  assert.equal(view.button('Table').props['aria-pressed'], true)
  assert.equal(dark, true)
})

test('history-only clip retains timeline and data export without exposing unavailable footage actions', async t => {
  const view = await mountRecording(t, () => Response.json({ ...clip, state: 'deleted', file_missing: true }))
  assert.equal(view.root.root.findAllByType('video').length, 0)
  assert.ok(view.button('Reprocess').props.disabled)
  assert.ok(!view.button('Protect clip'))
  assert.match(view.snapshot(), /History only/)
  assert.match(view.snapshot(), /export\.json/)
  assert.doesNotMatch(view.snapshot(), /export\.mp4|Inspect this frame|92 km/)
  await act(async () => view.root.root.findByType('input').props.onChange({ target: { value: '12' } }))
  assert.match(view.snapshot(), /92 km/)
})

test('an earlier read cannot overwrite a confirmed protection update and a failed write never claims success', async t => {
  let delay, fail = true
  const view = await mountRecording(t, (url, init) => {
    if (init.method === 'PATCH') return fail ? Response.json({ detail: 'Write failed' }, { status: 500 })
      : Response.json({ ...clip, protected: true })
    return delay ?? Response.json(clip)
  })
  await view.click('Protect clip')
  assert.match(view.snapshot(), /Write failed/)
  assert.ok(view.button('Protect clip'))
  fail = false
  let resolve
  delay = new Promise(done => { resolve = done })
  const read = view.client.refetchQueries({ queryKey: ['recording', 1] })
  await view.click('Protect clip')
  resolve(Response.json(clip))
  await read
  await settle()
  assert.equal(view.client.getQueryData(['recording', 1]).protected, true)
  assert.ok(view.button('Protected'))
})

test('playback uses the real export position and expires a lone observation on rapid seek, pause and end', async t => {
  const view = await mountRecording(t, () => Response.json(clip))
  const media = () => view.root.root.findByType('video').props
  const event = { currentTarget: view.video }
  assert.match(view.snapshot(), /No telemetry yet/)
  view.video.currentTime = 12
  await act(async () => media().onSeeked(event))
  assert.match(view.snapshot(), /92 km/)
  view.video.currentTime = 55
  const link = {}
  view.root.root.findAllByType('a').find(node => node.props.href?.includes('export.mp4')).props.onClick({ currentTarget: link })
  assert.match(link.href, /start=30&end=60/)
  await act(async () => media().onPause(event))
  assert.match(view.snapshot(), /last sample 43.0s ago/)
  assert.doesNotMatch(view.snapshot(), /92 km/)
  view.video.currentTime = 60
  await act(async () => media().onEnded(event))
  assert.match(view.snapshot(), /last sample 48.0s ago/)
  await act(async () => media().onError(event))
  assert.match(view.snapshot(), /Could not play this recording/)
  assert.doesNotMatch(view.snapshot(), /export\.mp4/)
})

test('journey reprocessing keeps the history and reports skipped members and manual pauses', async t => {
  const history = { ...clip, id: 2, file_missing: true }
  const data = { ...clip, recordings: [clip, history], route: [], recording_count: 2 }
  const view = await mountDetail(t, { Component: JourneyDetail, route: '/journeys/:id', initial: '/journeys/1',
    respond: url => Response.json(url.endsWith('/reprocess') ? { queued: 1, skipped: 1, paused: true } :
      url.includes('/obd/') ? {} : data) })
  await view.click('Reprocess available clips')
  assert.match(JSON.stringify(view.root.toJSON()), /Queued .*1.*Skipped .*1.*Queue paused/)
  assert.equal(view.pathname, '/journeys/1')
  await act(async () => view.client.setQueryData(['journey', 1], current => ({ ...current, recordings: [current.recordings[1]] })))
  await settle()
  assert.equal(view.button('Reprocess available clips').props.disabled, true)
})

test('OBD overlays resolve individual response ages and reject stale, missing and timed-out signals', () => {
  const at = Date.parse(clip.started_at)
  const row = { t: new Date(at + 2000).toISOString(), ecuDataStatus: 'live', vehicleSpeedKmh: 0, engineRpm: 1300,
    engineLoadPct: 40, quality: { transport: 'ok', pidResponseAgeMs: { '0D': 1000, '0C': 0, '04': 250 } } }
  const series = { drive: { gapAnalysis: { pollPlanVersion: 8 } }, samples: [row],
    signalMetadata: [{ name: 'vehicle_speed', pid: '0D', expectedCadenceS: 1 }] }
  const read = (ms, extra = []) => playbackSignals({ ...series, samples: [row, ...extra] }, at + ms)
  assert.equal(read(999).speed.value, null)
  assert.equal(read(1000).speed.value, 0)
  assert.equal(read(1750).load.value, 40)
  assert.equal(read(1750).rpm.value, null)
  assert.equal(read(2000).rpm.value, 1300)
  assert.deepEqual(read(3000).speed, { value: null, ageS: 2 })
  for (const bad of [{ ecuDataStatus: 'last_known' }, { quality: { transport: 'timeout' } }, { quality: { missingPids: [13] } }]) {
    assert.equal(read(2400, [{ ...row, t: new Date(at + 2200).toISOString(), ...bad }]).speed.value, null)
  }
})

test('switching plates clears the previous editor, mutation state and page before the new sightings request', async t => {
  const view = await mountDetail(t, { patchFails: true })
  await view.notes('Draft intended only for plate one')
  await view.change('Correct plate text', 'FIRST')
  await view.change('Target plate ID for merge', '99')
  await view.click('Save notes')
  assert.match(JSON.stringify(view.root.toJSON()), /Synthetic notes save failure/)
  await view.click('Next')
  await view.go('/plates/2')
  assert.equal(view.root.root.findByType('textarea').props.value, 'Saved notes for plate 2')
  assert.equal(view.input('Correct plate text').props.value, '')
  assert.equal(view.input('Target plate ID for merge').props.value, '')
  assert.equal(view.button('Save notes'), undefined)
  assert.doesNotMatch(JSON.stringify(view.root.toJSON()), /Synthetic notes save failure/)
  const sightings = view.requests.filter(request => request.url.pathname === '/api/plates/2/observations')
  assert.equal(sightings.length, 1)
  assert.equal(sightings[0].url.searchParams.get('page'), '1')
  assert.equal(view.requests.filter(request => request.url.pathname === '/api/plates/2' && request.init?.method === 'PATCH').length, 0)
})

test('drafts and sightings page survive navigation within the same plate identity', async t => {
  const view = await mountDetail(t)
  await view.notes('Keep my current draft')
  await view.change('Correct plate text', 'DRAFT')
  await view.change('Target plate ID for merge', '3')
  await view.click('Next')
  await view.go('/plates/1?review=1')
  assert.equal(view.root.root.findByType('textarea').props.value, 'Keep my current draft')
  assert.equal(view.input('Correct plate text').props.value, 'DRAFT')
  assert.equal(view.input('Target plate ID for merge').props.value, '3')
  assert.match(view.root.root.findByProps({ 'aria-label': 'Pagination' }).findAllByType('div')[0].children.join(''), /Page 2 of 3/)
  await view.go('/plates/01')
  assert.equal(view.root.root.findByType('textarea').props.value, 'Keep my current draft', 'canonical IDs name the same entity')
})

test('correcting into an existing plate opens its clean editor and first sightings page', async t => {
  const view = await mountDetail(t)
  await view.notes('Source plate draft')
  await view.click('Next')
  await view.change('Correct plate text', 'EXISTING')
  await view.click('Apply correction')
  assert.equal(view.pathname, '/plates/2')
  assert.equal(view.root.root.findByType('textarea').props.value, 'Saved notes for plate 2')
  assert.equal(view.input('Correct plate text').props.value, '')
  assert.equal(view.requests.find(request => request.url.pathname === '/api/plates/2/observations').url.searchParams.get('page'), '1')
})

for (const operation of ['correction', 'merge']) {
  test(`a ${operation} completing after navigation preserves the new plate and its draft`, async t => {
    let complete
    const response = new Promise(resolve => { complete = resolve })
    const view = await mountDetail(t, operation === 'correction' ? { correctionResponse: response } : { mergeResponse: response })
    await view.change(operation === 'correction' ? 'Correct plate text' : 'Target plate ID for merge', operation === 'correction' ? 'EXISTING' : '2')
    await view.click(operation === 'correction' ? 'Apply correction' : 'Merge into plate')
    await view.go('/plates/3')
    await view.notes('Keep this plate-three draft')
    await act(async () => complete(new Response(JSON.stringify(plate(2)))))
    await settle()
    assert.equal(view.pathname, '/plates/3')
    assert.equal(view.root.root.findByType('textarea').props.value, 'Keep this plate-three draft')
  })
}

test('a late correction refreshes the opened target sightings without discarding its draft', async t => {
  let complete, merged = false
  const correctionResponse = new Promise(resolve => { complete = resolve })
  const view = await mountDetail(t, {
    correctionResponse,
    observationsFor: id => merged && id === 2 ? [sighting('MERGED44')] : [],
  })
  await view.change('Correct plate text', 'EXISTING')
  await view.click('Apply correction')
  await view.go('/plates/2')
  await view.notes('Keep target notes')
  assert.doesNotMatch(JSON.stringify(view.root.toJSON()), /MERGED44/)
  merged = true
  await act(async () => complete(new Response(JSON.stringify(plate(2)))))
  await settle()
  assert.match(JSON.stringify(view.root.toJSON()), /MERGED44/)
  assert.equal(view.root.root.findByType('textarea').props.value, 'Keep target notes')
})

for (const operation of ['correction', 'merge']) test(`an older pending target read cannot hide sightings added by a ${operation}`, async t => {
  let complete, releaseOldRead, targetReads = 0
  const correctionResponse = new Promise(resolve => { complete = resolve })
  const oldTargetRead = new Promise(resolve => { releaseOldRead = resolve })
  const fresh = [sighting('FRESH44')]
  const view = await mountDetail(t, {
    ...(operation === 'correction' ? { correctionResponse } : { mergeResponse: correctionResponse }),
    observationsFor: id => id !== 2 ? [] : ++targetReads === 1 ? oldTargetRead : fresh,
  })
  await view.change(operation === 'correction' ? 'Correct plate text' : 'Target plate ID for merge', operation === 'correction' ? 'EXISTING' : '2')
  await view.click(operation === 'correction' ? 'Apply correction' : 'Merge into plate')
  await view.go('/plates/2')
  await view.notes('Keep target draft')
  await act(async () => complete(new Response(JSON.stringify(plate(2)))))
  await settle()
  await act(async () => releaseOldRead([]))
  await settle()
  assert.match(JSON.stringify(view.root.toJSON()), /FRESH44/)
  assert.equal(view.root.root.findByType('textarea').props.value, 'Keep target draft')
})

test('invalid detail row IDs show a recoverable error without issuing API requests', async t => {
  for (const [Component, collection, title] of [[PlateDetail, 'plates', 'plate'], [JourneyDetail, 'journeys', 'journey'], [RecordingViewer, 'recordings', 'recording']]) {
    await t.test(collection, async t => {
      for (const id of ['not-a-number', '0', '-1', '1.5', '9007199254740992']) {
        await t.test(id, async t => {
          const view = await mountDetail(t, { Component, route: `/${collection}/:id`, initial: `/${collection}/${id}` })
          assert.ok(view.root.root.findAllByProps({ role: 'alert' }).length > 0)
          assert.match(JSON.stringify(view.root.toJSON()), new RegExp(`Invalid ${title} ID`))
          assert.equal(view.root.root.findByType('a').props.href, `/${collection}`)
          assert.deepEqual(view.requests, [])
        })
      }
    })
  }
})

test('route maps preserve panning for unchanged coverage and retain a single-point zoom of sixteen', async t => {
  const oldMap = globalThis.__detailTestMap
  const changes = []
  globalThis.__detailTestMap = { setView: (point, zoom) => changes.push({ point, zoom }), fitBounds: (bounds, options) => changes.push({ bounds, options }) }
  let root
  t.after(async () => {
    if (root) await act(async () => root.unmount())
    if (oldMap === undefined) delete globalThis.__detailTestMap; else globalThis.__detailTestMap = oldMap
  })
  const one = label => [{ lat: -34.8, lon: 138.6, label }]
  await act(async () => { root = create(React.createElement(RouteMap, { markers: one('First label') })) })
  assert.deepEqual(changes, [{ point: [-34.8, 138.6], zoom: 16 }])
  await act(async () => root.update(React.createElement(RouteMap, { markers: one('Updated label, same location') })))
  assert.equal(changes.length, 1)
  const markers = [...one('First'), { lat: -35, lon: 139, label: 'Second' }]
  await act(async () => root.update(React.createElement(RouteMap, { markers })))
  assert.deepEqual(changes[1], { bounds: [[-35, 138.6], [-34.8, 139]], options: { padding: [24, 24] } })
  await act(async () => root.update(React.createElement(RouteMap, { markers: [...markers].reverse().map(marker => ({ ...marker })) })))
  assert.equal(changes.length, 2)
  await act(async () => root.update(React.createElement(RouteMap, { markers: [{ lat: -33, lon: 137, label: 'New location' }] })))
  assert.deepEqual(changes[2], { point: [-33, 137], zoom: 16 })
})
