import { createContext } from 'react'
import type { LiveActivity } from './api'
import type { QueueStats } from './types'

type Tone = 'normal' | 'busy' | 'hold' | 'fault'
export type Indicator = { label: string; to: string; value: string; detail: string; tone: Tone }
type State = Pick<Indicator, 'value' | 'detail' | 'tone'>
type Reading<T> = { data?: T; isError: boolean }

const state = (value: string, detail = '', tone: Tone = 'normal'): State => ({ value, detail, tone })
const unavailable = state('Unavailable', 'Check service status', 'fault')
const checking = state('Checking…')

function analysis(q: Reading<QueueStats>, live: Reading<LiveActivity>): State {
  if (q.isError) return unavailable
  if (live.data?.workerAvailable === false && !live.isError) return state('Unavailable', 'Worker offline', 'fault')
  if (!q.data) return checking
  const { paused, backupPriorityActive, running, queued } = q.data
  const waiting = queued.toLocaleString() + ' queued'
  if (running) return state(running + ' active', paused ? 'Pausing · ' + waiting : waiting, 'busy')
  if (paused) return state('Paused', waiting, 'hold')
  if (backupPriorityActive && queued) return state('Waiting for backup', waiting, 'hold')
  if (queued) return state(waiting, 'Waiting to start', 'hold')
  return state('Idle', 'Queue clear')
}

function camera(backup: LiveActivity['backup']): State {
  if (backup.state === 'disabled') return state('Off')
  if (backup.cancellationRequested) return state('Stopping', 'Finishing transfer', 'hold')
  if (backup.state === 'unauthorized') return state('Unauthorised', 'Check connection', 'fault')
  if (backup.spaceHold) return state('Storage hold', 'Check free space', 'fault')
  if (backup.state === 'running') {
    const phase = backup.phase === 'idle' ? 'Running' : backup.phase
    return state(phase.charAt(0).toUpperCase() + phase.slice(1), 'Backup in progress', 'busy')
  }
  if (backup.state === 'error') return state('Last run failed', backup.unitOnline ? 'Connected' : 'Offline', 'fault')
  if (!backup.unitOnline) return state('Offline', 'Awaiting connection')
  if (backup.wifiBandHold) return state('Waiting for Wi-Fi', 'Connected', 'hold')
  if (backup.radioQuietingHold) return state('Radio hold', 'Connected', 'hold')
  return state('Connected', 'No active transfer')
}

function archive(h: LiveActivity['archive']): State {
  if (!h) return unavailable
  const cpu = h.cpuRetry
  if (!h.enabled) return h.running || cpu?.running ? state('Stopping', '', 'hold') : state('Off')
  const heat = cpu?.temperatureC == null ? '' : Math.round(cpu.temperatureC) + '°C'
  const retry = cpu?.thermalState === 'cooling' ? 'CPU retry cooling'
    : cpu?.enabled && cpu.thermalState === 'sensor_unavailable' ? 'Sensor unavailable'
    : cpu?.running ? (cpu.running === 1 ? '1 CPU retry' : cpu.running + ' CPU retries') : ''
  const detail = [retry, heat].filter(Boolean).join(' · ')
  if (h.paused) return state('Paused', detail, 'hold')
  if (h.backupActive) return state('Waiting for backup', detail, 'hold')
  if (h.analysisActive) return state('Waiting for analysis', detail, 'hold')
  if (h.running) {
    const encoder = h.encoder === 'hevc_vaapi' ? 'Intel ' : h.encoder === 'libx265' ? 'CPU ' : ''
    const label = h.running + ' ' + encoder + (h.running === 1 ? 'encode' : 'encodes')
    return state(label, [h.fallbackActive ? 'Fallback' : '', detail].filter(Boolean).join(' · '), 'busy')
  }
  if (cpu?.thermalState === 'cooling' || (cpu?.enabled && cpu.thermalState === 'sensor_unavailable')) {
    return state(retry, heat, 'hold')
  }
  if (cpu?.running) return state('CPU retry active', heat, 'busy')
  return state(h.mainWaiting == null ? 'Not encoding' : h.mainWaiting ? 'Ready' : 'Idle', heat)
}

export function activityIndicators(q: Reading<QueueStats>, live: Reading<LiveActivity>): [Indicator, Indicator, Indicator] {
  const status = live.isError ? unavailable : checking
  const current = live.isError ? undefined : live.data
  return [
    { label: 'Analysis', to: '/queue', ...analysis(q, live) },
    { label: 'Camera backup', to: '/backup', ...(current?.backup ? camera(current.backup) : status) },
    { label: 'H.265 archive', to: '/settings?category=storage', ...(current ? archive(current.workerAvailable ? current.archive : null) : status) },
  ]
}

export const ActivityContext = createContext<Indicator[]>(activityIndicators({ isError: false }, { isError: false }))
