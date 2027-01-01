import { useId, useMemo, useRef, useState } from 'react'
import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import type { PointerEvent as ReactPointerEvent } from 'react'

import Spinner from '@/components/Spinner'
import { ObdLifecycleBadge, ObdLifecycleExplanation, ObdLifecycleReason } from '@/components/ObdLifecycle'
import { ObdAppEventTimeline } from '@/components/ObdAppEventTimeline'
import { ObdPollTiming } from '@/components/ObdPollTiming'
import { ObdRecordingGaps } from '@/components/ObdRecordingGaps'
import { ObdCameraGps } from '@/components/ObdCameraGps'
import { ObdIgnitionCoverage } from '@/components/ObdIgnitionCoverage'
import { ObdCarPlayOutcome } from '@/components/ObdCarPlayOutcome'
import ObdFaultSummary from '@/components/ObdFaultSummary'
import { EmptyState, ErrorState, PageHeader, Pagination, StatTile } from '@/components/ui'
import { api, type OBDBattery, type OBDSeriesSample } from '@/lib/api'
import { formatDateTime, formatDateTimeMillis, formatDuration, formatRelative, formatSpeed, formatTime, utcInputValue } from '@/lib/format'
import { formatFuelEconomy } from '@/lib/obdFuelEconomy'
import { listPage, sameList } from '@/lib/listFilters'
import { buildSignalTimings, deriveDrivingStats, signalSegments } from '@/lib/obdSignalTiming'
import type { SignalTimeline } from '@/lib/obdSignalTiming'

/** One metric drawn against elapsed drive time. */
interface Series {
  label: string
  /** Tailwind text colour; the SVG strokes with currentColor so the theme decides. */
  colorClass: string
  values: (number | null)[]
  unit?: string
  /**
   * The backend signal this trace came from, used to look its poll cadence up in
   * `signal_metadata`.
   *
   * It is a name rather than a number because the number used to be written out at each
   * call site, and the medium-tier traces that were missed — throttle, MAF, timing advance,
   * both fuel estimates — silently fell back to the fast-tier 5 s and were drawn as
   * unconnected dots: their real 15 s spacing was three times the bridge that fallback
   * allows. The cadence is the logger's own fact and is now only ever read from it.
   */
  signal?: string
  provenance?: 'measured' | 'derived'
}

const CHART_W = 720
const CHART_H = 200
const PAD_L = 44
const PAD_R = 10
const PAD_T = 10
const PAD_B = 22

/** Only for a trace the poll plan does not name; every real signal carries its own. */
const DEFAULT_CADENCE_S = 5

function formatTick(value: number, span?: number): string {
  // Decimals follow the axis range, not the value's size: a 12.1–12.9 V axis labelled
  // to whole volts reads 13/13/13/12, which is four gridlines and two numbers.
  const scale = span ?? Math.abs(value)
  if (Math.abs(value) >= 1000) return Math.round(value).toLocaleString()
  if (scale >= 20) return value.toFixed(0)
  if (scale >= 2) return value.toFixed(1)
  return value.toFixed(2)
}

function formatElapsed(seconds: number): string {
  const total = Math.max(0, Math.round(seconds))
  const m = Math.floor(total / 60)
  const s = total % 60
  return `${m}:${String(s).padStart(2, '0')}`
}

const CONFIDENCE_NOTE: Record<string, string> = {
  settled: 'settled reading',
  provisional: 'taken soon after shutdown',
  single_reading: 'one reading only',
}

/**
 * The battery, as far as one voltage reading can honestly describe it.
 *
 * Deliberately two separate statements rather than one number. While the engine runs the
 * alternator owns the bus, so the reading describes the *charging system* and says nothing
 * about how full the battery is — a battery at 40% and one at 100% both sit at ~14 V while
 * being charged. Only a reading taken with the engine off belongs to the battery itself.
 *
 * The uncertainty is shown, not hidden: the adapter quantises to 0.1 V, which in the middle
 * of the charge curve is worth about seven points, so a bare percentage would imply a
 * precision the hardware cannot deliver.
 */
function BatteryCard({ battery }: { battery: OBDBattery }) {
  const soc = battery.stateOfCharge
  const charging = battery.charging
  const tone =
    soc == null
      ? 'text-content-muted'
      : soc.percent >= 80
        ? 'text-state-ok'
        : soc.percent >= 50
          ? 'text-state-warn'
          : 'text-state-error'
  const barTone =
    soc == null
      ? 'bg-content-faint'
      : soc.percent >= 80
        ? 'bg-state-ok'
        : soc.percent >= 50
          ? 'bg-state-warn'
          : 'bg-state-error'
  const chargingTone =
    charging?.state === 'healthy'
      ? 'text-state-ok'
      : charging?.state == null
        ? 'text-content-muted'
        : 'text-state-warn'

  return (
    <section className="card p-4 sm:p-5">
      <div className="flex flex-wrap items-baseline gap-2">
        <h2 className="font-medium">Battery</h2>
        <span className="text-xs text-content-faint">
          estimated from the adapter&rsquo;s voltage reading
        </span>
      </div>

      <div className="mt-4 grid gap-5 lg:grid-cols-2">
        <div>
          <div className="text-xs text-content-faint">State of charge</div>
          {soc ? (
            <>
              <div className={`mt-1 flex items-baseline gap-2 ${tone}`}>
                <span className="tabular text-3xl font-semibold">{soc.percent}%</span>
                <span className="text-sm">&plusmn;{soc.uncertaintyPct.toFixed(0)}</span>
              </div>
              <div
                className="mt-2 h-2 w-full overflow-hidden rounded-full bg-surface-muted"
                role="img"
                aria-label={`Battery about ${soc.percent} percent charged`}
              >
                <div
                  className={`h-full rounded-full ${barTone}`}
                  style={{ width: `${Math.max(2, Math.min(100, soc.percent))}%` }}
                />
              </div>
              <div className="mt-2 text-sm text-content-muted">{soc.summary}</div>
              <dl className="mt-3 grid grid-cols-2 gap-2 text-xs">
                <div>
                  <dt className="text-content-faint">Resting voltage</dt>
                  <dd className="tabular mt-0.5">{soc.restingV.toFixed(2)} V</dd>
                </div>
                <div>
                  <dt className="text-content-faint">Confidence</dt>
                  <dd className="mt-0.5">
                    {CONFIDENCE_NOTE[soc.confidence] ?? soc.confidence}
                    {soc.restDurationS > 0 && (
                      <span className="text-content-faint">
                        {' '}
                        · {formatDuration(soc.restDurationS)} at rest
                      </span>
                    )}
                  </dd>
                </div>
              </dl>
              {!soc.engineOffConfirmed && (
                <div className="mt-2 text-xs text-state-warn">
                  The engine was assumed off from the voltage alone — RPM was not sampled at
                  that moment.
                </div>
              )}
            </>
          ) : (
            <div className="mt-1 text-sm text-content-muted">
              {battery.stateOfChargeUnavailableReason ??
                'No reading was taken with the engine off, so state of charge cannot be derived.'}
            </div>
          )}
        </div>

        <div>
          <div className="text-xs text-content-faint">Charging system</div>
          {charging ? (
            <>
              <div className={`mt-1 flex items-baseline gap-2 ${chargingTone}`}>
                <span className="tabular text-3xl font-semibold">
                  {charging.typicalV.toFixed(1)} V
                </span>
                <span className="text-sm capitalize">{charging.state}</span>
              </div>
              <div className="mt-2 text-sm text-content-muted">{charging.summary}</div>
              <dl className="mt-3 grid grid-cols-2 gap-2 text-xs">
                <div>
                  <dt className="text-content-faint">While running</dt>
                  <dd className="tabular mt-0.5">
                    {charging.minV.toFixed(1)} – {charging.maxV.toFixed(1)} V
                  </dd>
                </div>
                <div>
                  <dt className="text-content-faint">Cranking dip</dt>
                  <dd className="tabular mt-0.5">
                    {battery.crankingDipV != null
                      ? `${battery.crankingDipV.toFixed(1)} V`
                      : 'Not captured'}
                  </dd>
                </div>
              </dl>
            </>
          ) : (
            <div className="mt-1 text-sm text-content-muted">
              The engine never ran during this drive, so there is nothing to say about the
              alternator.
            </div>
          )}
        </div>
      </div>
    </section>
  )
}

type ChartProps = {
  title: string
  unit: string
  elapsedS: number[]
  /** Original sample timestamps, so the tooltip can name the wall-clock moment. */
  timesIso: string[]
  series: Series[]
  /** Signal name to poll cadence, straight from the drive's own `signal_metadata`. */
  cadences: Record<string, number>
  downsampled: boolean
  signalTimings?: Record<string, SignalTimeline>
  windowBounds?: { startS?: number; endS?: number }
}

function chartGeometry({
  elapsedS, timesIso, series, cadences, downsampled, signalTimings, windowBounds,
}: Omit<ChartProps, 'title' | 'unit'>) {
  // The logger's cadence for this trace, or the fast-tier default when a series is drawn
  // from something the poll plan does not name (a locally derived trace, say).
  const cadenceOf = (item: Series) =>
    (item.signal ? cadences[item.signal] : undefined) ?? DEFAULT_CADENCE_S
  const legacyTiming: SignalTimeline = { timesIso, elapsedS, basis: timesIso.map(() => 'legacy_row'), breakBefore: elapsedS.map(() => false) }
  const timingOf = (item: Series): SignalTimeline => item.signal && signalTimings?.[item.signal] ? signalTimings[item.signal]! : legacyTiming
  const valueFor = (item: Series, index: number): number | null => {
    const timing = timingOf(item)
    const value = item.values[index]
    return value != null && Number.isFinite(value) && timing.elapsedS[index] != null && Number.isFinite(timing.elapsedS[index]) && timing.timesIso[index] != null ? value : null
  }
  const drawn = series.filter((s) => s.values.some((v) => v != null))
  const firstRow = elapsedS[0]
  const lastRow = elapsedS[elapsedS.length - 1]
  if (drawn.length === 0 || firstRow == null || lastRow == null) return null
  // Reply times from different signals can interleave. Sort the measured
  // observations once, then binary search instead of scanning on every move.
  const readings: { time: number; index: number }[] = []
  let rawMin = Infinity
  let max = -Infinity
  const summaries = drawn.map((signal) => {
    const timing = timingOf(signal)
    let low = Infinity
    let high = -Infinity
    let last = 0
    let lastAt: number | null = null
    for (const [index, time] of timing.elapsedS.entries()) {
      const value = valueFor(signal, index)
      if (time == null || value == null) continue
      readings.push({ time, index })
      low = Math.min(low, value)
      high = Math.max(high, value)
      last = value
      lastAt = time
    }
    if (lastAt == null) return null
    rawMin = Math.min(rawMin, low)
    max = Math.max(max, high)
    return { min: low, max: high, last, lastAt }
  })
  if (!readings.length) return { unavailable: true } as const
  readings.sort((a, b) => a.time - b.time)
  const tFirst = windowBounds?.startS ?? Math.min(firstRow, readings[0]!.time)
  const tLast = windowBounds?.endS ?? Math.max(lastRow, readings[readings.length - 1]!.time)
  let min = rawMin
  if (min === max) {
    min -= 1
    max += 1
  }
  const span = max - min
  min -= span * 0.06
  max += span * 0.06
  // A speed axis that dips to −2.8 km/h invents readings the car never produced.
  if (rawMin >= 0 && min < 0) min = 0

  const domain = tLast - tFirst || 1
  const x = (t: number) => PAD_L + ((t - tFirst) / domain) * (CHART_W - PAD_L - PAD_R)
  const y = (v: number) => PAD_T + (1 - (v - min) / (max - min)) * (CHART_H - PAD_T - PAD_B)

  const gridValues = [0, 1, 2, 3].map((i) => min + ((max - min) * i) / 3)
  const tickTimes = [0, 0.25, 0.5, 0.75, 1].map((f) => tFirst + domain * f)

  // Not every metric arrives every cycle. Connect only across the explicit logger-plan
  // cadence plus its fixed tolerance: sparse traces cannot teach the UI that a long outage
  // was normal. Anything left isolated is drawn as a measured dot.
  const segments = (item: Series) => {
    const timing = timingOf(item)
    const lines: string[] = []
    const dots: [number, number][] = []
    for (const indices of signalSegments(item.values, timing, cadenceOf(item), downsampled)) {
      if (indices.length > 1) lines.push(indices.map((index) => `${x(timing.elapsedS[index]!).toFixed(1)},${y(item.values[index]!).toFixed(1)}`).join(' '))
      else if (indices[0] != null) dots.push([x(timing.elapsedS[indices[0]]!), y(item.values[indices[0]]!)])
    }
    // Separate moves keep outages open. A zero-length stroke with round
    // caps is a single dot, so even sampled windows retain every extreme.
    if (dots.length + lines.length > 64) {
      return {
        linePath: lines.map((points) => `M${points}`).join(''),
        dotPath: dots.map(([cx, cy]) => `M${cx.toFixed(1)},${cy.toFixed(1)}h0`).join(''),
        lines: [], dots: [],
      }
    }
    return { lines, dots, linePath: '', dotPath: '' }
  }

  const nearest = (time: number) => {
    let lo = 0
    let hi = readings.length
    while (lo < hi) {
      const mid = (lo + hi) >>> 1
      if (readings[mid]!.time < time) lo = mid + 1
      else hi = mid
    }
    const left = readings[lo - 1]
    const right = readings[lo]
    if (!left) return right!.index
    if (!right || time - left.time <= right.time - time) return left.index
    return right.index
  }
  const traces = drawn.map((item, index) => ({ item, summary: summaries[index], ...segments(item) }))
  return { unavailable: false, traces, drawn, x, y, min, max, tFirst, tLast, domain,
    gridValues, tickTimes, nearest, cadenceOf, timingOf, valueFor } as const
}

/**
 * Full-resolution windows show nulls and cadence gaps as breaks. A sampled window uses
 * separate points because omitted readings cannot establish continuity. Pointer moves
 * (mouse or the head unit's touchscreen) pin the nearest sample and show its values;
 * `touch-action: pan-y` keeps vertical page scrolling alive while a finger scrubs.
 */
export function TimeChart({
  title,
  unit,
  elapsedS,
  timesIso,
  series,
  cadences,
  downsampled,
  signalTimings,
  windowBounds,
}: ChartProps) {
  const selectionId = useId()
  const svgRef = useRef<SVGSVGElement>(null)
  const [hover, setHover] = useState<number | null>(null)
  const [tableOpen, setTableOpen] = useState(false)
  const [tablePage, setTablePage] = useState(1)

  const geometry = useMemo(() => chartGeometry({
    elapsedS, timesIso, series, cadences, downsampled, signalTimings, windowBounds,
  }), [elapsedS, timesIso, series, cadences, downsampled, signalTimings, windowBounds])
  if (!geometry) return null
  if (geometry.unavailable) return <EmptyState title={`${title}: response times unavailable`} description="Values with missing or invalid reply timing are not shown at the row timestamp." />
  const { traces, drawn, x, y, min, max, tFirst, tLast, domain,
    gridValues, tickTimes, nearest, cadenceOf, timingOf, valueFor } = geometry
  const observationLabel = (item: Series, index: number) => {
    const timing = timingOf(item)
    const at = timing.timesIso[index]
    if (valueFor(item, index) == null || at == null) return item.values[index] == null ? 'Unavailable' : 'Response time unavailable'
    const basis = timing.basis[index]
    return `${basis === 'reply_completion' ? 'Reply completed' : basis === 'row_recorded' ? 'Row recorded' : 'Legacy row time'} ${formatDateTimeMillis(at)}`
  }

  const onPointerMove = (event: ReactPointerEvent<SVGSVGElement>) => {
    const svg = svgRef.current
    if (!svg) return
    const rect = svg.getBoundingClientRect()
    if (rect.width <= 0) return
    const t = tFirst + (((event.clientX - rect.left) / rect.width) * CHART_W - PAD_L) * (domain / (CHART_W - PAD_L - PAD_R))
    // A valid reply can be saved after a selected window ends. Select the nearest
    // actual plotted reply, rather than searching the row timestamps outside that window.
    setHover(nearest(t))
  }

  const hoverT = hover == null ? null : drawn.map((signal) => valueFor(signal, hover) == null ? null : timingOf(signal).elapsedS[hover]).find((at) => at != null) ?? null
  const hoverClock = hover != null ? formatDateTime(timesIso[hover]) : null
  const tooltipTitle = hoverT != null ? `Row saved ${hoverClock}` : ''
  // Never silently substitute a nearby reading. A null is a null at this sample; the
  // cadence-aware line is presentation only and carries no invented point value.
  const tooltipRows =
    hover != null
      ? drawn.map((s) => ({
          label: s.label,
          colorClass: s.colorClass,
          value: valueFor(s, hover),
          at: timingOf(s).elapsedS[hover] ?? null,
          observed: observationLabel(s, hover),
          provenance: s.provenance ?? 'measured',
          unit: s.unit ?? unit,
        }))
      : []
  const tooltipW =
    12 +
    6.4 *
      Math.max(
        8,
        tooltipTitle.length,
        ...tooltipRows.map(
          (row) =>
            Math.max(`${row.label} ${row.value != null ? formatTick(row.value) : '—'} ${row.unit} ${row.provenance}`.length, row.observed.length),
        ),
      )
  const tooltipH = 16 + tooltipRows.length * 26
  const tooltipX =
    hoverT != null ? (x(hoverT) > PAD_L + (CHART_W - PAD_L - PAD_R) * 0.62 ? x(hoverT) - tooltipW - 8 : x(hoverT) + 8) : 0

  return (
    <section className="card p-4 sm:p-5">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="section-title">{title}</h2>
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-content-muted">
          {traces.map(({ item: s, summary }) => {
            if (!summary) return <span key={s.label}>{s.label}: response times unavailable</span>
            const { min: lo, max: hi, last, lastAt } = summary
            const stale =
              !downsampled && lastAt != null && tLast - lastAt > cadenceOf(s) * 1.5
            const seriesUnit = s.unit ?? unit
            return (
              <span key={s.label} className="flex items-center gap-1.5">
                <span className={`h-0.5 w-4 rounded-full bg-current ${s.colorClass}`} />
                {s.label}
                <span className="tabular text-content-faint">
                  {downsampled ? 'shown ' : ''}{formatTick(lo)}–{formatTick(hi)}, {downsampled ? 'last shown' : 'last'} {formatTick(last)} {seriesUnit} at{' '}
                  {lastAt != null ? formatElapsed(lastAt) : '—'}
                  {stale && <span className="ml-1 text-state-warn">stale</span>}
                </span>
              </span>
            )
          })}
        </div>
      </div>
      <svg
        ref={svgRef}
        viewBox={`0 0 ${CHART_W} ${CHART_H}`}
        className="mt-3 w-full"
        style={{ touchAction: 'pan-y' }}
        role="img"
        aria-label={`${title} over the drive`}
        onPointerMove={onPointerMove}
        onPointerLeave={() => setHover(null)}
      >
        {gridValues.map((v) => (
          <g key={v}>
            <line
              x1={PAD_L}
              x2={CHART_W - PAD_R}
              y1={y(v)}
              y2={y(v)}
              className="stroke-border"
              strokeWidth={1}
            />
            <text
              x={PAD_L - 6}
              y={y(v) + 3}
              textAnchor="end"
              fontSize={10}
              fill="currentColor"
              className="text-content-faint"
            >
              {formatTick(v, max - min)}
            </text>
          </g>
        ))}
        {tickTimes.map((t) => (
          <text
            key={t}
            x={x(t)}
            y={CHART_H - 6}
            textAnchor="middle"
            fontSize={10}
            fill="currentColor"
            className="text-content-faint"
          >
            {formatElapsed(t)}
          </text>
        ))}
        {traces.map(({ item: s, lines, dots, linePath, dotPath }) => {
          return (
            <g key={s.label} className={s.colorClass}>
              {linePath && <path d={linePath} fill="none" stroke="currentColor" strokeWidth={1.75} strokeLinejoin="round" strokeLinecap="round" />}
              {dotPath && <path d={dotPath} fill="none" stroke="currentColor" strokeWidth={5} strokeLinecap="round" />}
              {lines.map((points, i) => (
                <polyline
                  key={i}
                  points={points}
                  fill="none"
                  stroke="currentColor"
                  strokeWidth={1.75}
                  strokeLinejoin="round"
                  strokeLinecap="round"
                />
              ))}
              {dots.map(([cx, cy], i) => (
                <circle key={`dot-${i}`} cx={cx} cy={cy} r={2.5} fill="currentColor" />
              ))}
            </g>
          )
        })}
        {hover != null && hoverT != null && (
          <g pointerEvents="none">
            <line
              x1={x(hoverT)}
              x2={x(hoverT)}
              y1={PAD_T}
              y2={CHART_H - PAD_B}
              className="stroke-content-faint"
              strokeWidth={1}
              strokeDasharray="3 3"
            />
            {tooltipRows.map(
              (row) =>
                row.value != null && (
                  <circle
                    key={row.label}
                    cx={x(row.at!)}
                    cy={y(row.value)}
                    r={3}
                    fill="currentColor"
                    className={row.colorClass}
                  />
                ),
            )}
            <rect
              x={tooltipX}
              y={PAD_T}
              width={tooltipW}
              height={tooltipH}
              rx={4}
              className="fill-surface-raised stroke-border"
              strokeWidth={1}
            />
            <text
              x={tooltipX + 6}
              y={PAD_T + 12}
              fontSize={10}
              fontWeight={600}
              fill="currentColor"
              className="text-content"
            >
              {tooltipTitle}
            </text>
            {tooltipRows.map((row, i) => (
              <g key={row.label}><text
                x={tooltipX + 6}
                y={PAD_T + 25 + i * 26}
                fontSize={10}
                fill="currentColor"
                className={row.colorClass}
              >
                {row.label} {row.value != null ? `${formatTick(row.value)} ${row.unit}` : '—'} ·{' '}
                {row.provenance}
              </text><text x={tooltipX + 6} y={PAD_T + 37 + i * 26} fontSize={10} fill="currentColor" className="text-content-muted">{row.observed}</text></g>
            ))}
          </g>
        )}
      </svg>
      <div className="mt-3 space-y-2">
        <label htmlFor={selectionId} className="label">Inspect {title.toLowerCase()} samples with arrow keys</label>
        <input id={selectionId} className="w-full accent-accent" type="range" min={0} max={elapsedS.length - 1} step={1} value={hover ?? 0} onChange={(event) => setHover(Number(event.target.value))} aria-valuetext={drawn.map((signal) => `${signal.label}: ${valueFor(signal, hover ?? 0) == null ? 'unavailable' : `${formatTick(valueFor(signal, hover ?? 0)!)} ${signal.unit ?? unit}`}; ${observationLabel(signal, hover ?? 0)}`).join('; ')} />
        <p className="text-xs text-content-muted" aria-live="polite">{drawn.map((signal) => `${signal.label}: ${valueFor(signal, hover ?? 0) == null ? 'unavailable' : `${formatTick(valueFor(signal, hover ?? 0)!)} ${signal.unit ?? unit}`} · ${observationLabel(signal, hover ?? 0)}`).join(' · ')}</p>
      </div>
      <details className="mt-3" onToggle={(event) => setTableOpen(event.currentTarget.open)}>
        <summary className="cursor-pointer text-sm font-medium">Sample values ({elapsedS.length.toLocaleString()} shown)</summary>
        {tableOpen && <div className="overflow-x-auto"><table className="mt-2 w-full text-left text-xs">
          <caption className="sr-only">{title} values and individual response times; a serialized row does not establish simultaneous measurements.</caption>
          <thead><tr><th scope="col" className="p-2">Row saved</th>{drawn.map((signal) => <th scope="col" key={signal.label} className="p-2">{signal.label} ({signal.unit ?? unit})</th>)}</tr></thead>
          <tbody>{timesIso.slice((Math.min(tablePage, Math.ceil(timesIso.length / 25)) - 1) * 25, Math.min(tablePage, Math.ceil(timesIso.length / 25)) * 25).map((time, offset) => {
            const index = (Math.min(tablePage, Math.ceil(timesIso.length / 25)) - 1) * 25 + offset
            return <tr key={`${time}-${index}`} className="border-t border-border"><th scope="row" className="whitespace-nowrap p-2 font-normal">{formatDateTime(time)}</th>
              {drawn.map((signal) => <td key={signal.label} className="p-2">{valueFor(signal, index) == null ? 'Unavailable' : formatTick(valueFor(signal, index)!)}
                <div className="mt-1 whitespace-nowrap text-content-faint">{observationLabel(signal, index)}</div></td>)}</tr>
          })}</tbody></table><Pagination page={Math.min(tablePage, Math.ceil(timesIso.length / 25))} pages={Math.ceil(timesIso.length / 25)} total={timesIso.length} onChange={setTablePage} /></div>}
      </details>
    </section>
  )
}

/** Time-in-band bars, e.g. how much of the drive was spent in each speed range. */
function BandBars({ title, bands }: { title: string; bands: { label: string; seconds: number }[] }) {
  const total = bands.reduce((sum, band) => sum + band.seconds, 0)
  if (total <= 0) return null
  return (
    <section className="card p-4 sm:p-5">
      <h2 className="section-title">{title}</h2>
      <div className="mt-3 space-y-2">
        {bands.map((band) => {
          const share = band.seconds / total
          return (
            <div key={band.label} className="flex items-center gap-3 text-xs">
              <span className="w-24 shrink-0 text-content-muted">{band.label}</span>
              <div className="h-3 min-w-0 flex-1 overflow-hidden rounded-full bg-surface-sunken">
                <div
                  className="h-full rounded-full bg-accent"
                  style={{ width: `${Math.max(share * 100, band.seconds > 0 ? 1 : 0)}%` }}
                />
              </div>
              <span className="tabular w-28 shrink-0 text-right text-content-faint">
                {formatDuration(band.seconds)} · {Math.round(share * 100)}%
              </span>
            </div>
          )
        })}
      </div>
    </section>
  )
}

const metric = (samples: OBDSeriesSample[], pick: (s: OBDSeriesSample) => number | null) =>
  samples.map(pick)

function chartSeries(samples: OBDSeriesSample[]): { title: string; unit: string; series: Series[] }[] {
  // Instantaneous L/100 km is meaningless while (nearly) stopped — the divisor is the
  // speed — so the trace only claims the moving parts of the drive.
  const movingConsumption = samples.map((s) =>
    s.vehicleSpeedKmh != null && s.vehicleSpeedKmh >= 5 ? s.estimatedFuelConsumptionL100km : null,
  )

  return [
    { title: 'Speed', unit: 'km/h', series: [
      {
        label: 'Vehicle speed',
        colorClass: 'text-accent',
        values: metric(samples, (s) => s.vehicleSpeedKmh),
        signal: 'vehicle_speed',
      },
    ] },
    { title: 'Engine RPM', unit: 'rpm', series: [
      {
        label: 'RPM',
        colorClass: 'text-accent',
        values: metric(samples, (s) => s.engineRpm),
        signal: 'engine_rpm',
      },
    ] },
    { title: 'Temperatures', unit: '°C', series: [
      {
        label: 'Coolant',
        colorClass: 'text-state-error',
        values: metric(samples, (s) => s.coolantTemperatureC),
        signal: 'coolant_temperature',
      },
      {
        label: 'Intake air',
        colorClass: 'text-accent',
        values: metric(samples, (s) => s.intakeAirTemperatureC),
        signal: 'intake_air_temperature',
      },
    ] },
    { title: 'Adapter voltage', unit: 'V', series: [
      {
        label: 'Voltage',
        colorClass: 'text-state-ok',
        values: metric(samples, (s) => s.adapterVoltageV),
        signal: 'adapter_voltage',
      },
    ] },
    { title: 'Load and throttle', unit: '%', series: [
      {
        label: 'Engine load',
        colorClass: 'text-accent',
        values: metric(samples, (s) => s.engineLoadPct),
        signal: 'engine_load',
      },
      {
        label: 'Throttle',
        colorClass: 'text-state-warn',
        values: metric(samples, (s) => s.throttlePositionPct),
        signal: 'throttle_position',
      },
    ] },
    { title: 'Fuel trims', unit: '%', series: [
      {
        label: 'Short term',
        colorClass: 'text-accent',
        values: metric(samples, (s) => s.shortTermFuelTrimPct),
        signal: 'short_term_fuel_trim_bank_1',
      },
      {
        label: 'Long term',
        colorClass: 'text-state-warn',
        values: metric(samples, (s) => s.longTermFuelTrimPct),
        signal: 'long_term_fuel_trim_bank_1',
      },
    ] },
    { title: 'Fuel rate', unit: 'L/h', series: [
      {
        label: 'Estimated fuel rate',
        colorClass: 'text-accent',
        values: metric(samples, (s) => s.estimatedFuelRateLH),
        signal: 'estimated_fuel_rate',
        provenance: 'derived',
      },
    ] },
    { title: 'Consumption while moving', unit: 'L/100 km', series: [
      {
        label: 'Est. consumption (5+ km/h)',
        colorClass: 'text-accent',
        values: movingConsumption,
        signal: 'estimated_fuel_consumption',
        provenance: 'derived',
      },
    ] },
    { title: 'Oxygen sensors', unit: 'V', series: [
      {
        label: 'Sensor 1',
        colorClass: 'text-accent',
        values: metric(samples, (s) => s.oxygenSensor1VoltageV),
        signal: 'oxygen_sensor_1_voltage',
      },
      {
        label: 'Sensor 2',
        colorClass: 'text-state-warn',
        values: metric(samples, (s) => s.oxygenSensor2VoltageV),
        signal: 'oxygen_sensor_2_voltage',
      },
    ] },
    { title: 'Mass air flow and timing', unit: 'g/s · °', series: [
      {
        label: 'MAF',
        colorClass: 'text-accent',
        values: metric(samples, (s) => s.massAirFlowGS),
        signal: 'mass_air_flow',
        unit: 'g/s',
      },
      {
        label: 'Timing advance',
        colorClass: 'text-state-warn',
        values: metric(samples, (s) => s.timingAdvanceDeg),
        signal: 'timing_advance',
        unit: '°',
      },
    ] },
  ]
}

export default function ObdDriveDetail() {
  const { driveId } = useParams()
  const [params, setParams] = useSearchParams()
  const start = params.get('start') || undefined
  const end = params.get('end') || undefined
  const diagnosticPage = listPage(params.get('diagnostic_page'))
  const query = useQuery({
    // The first diagnostic page is already in the series response. Keep it
    // attached to the sampled window and fetch later pages independently.
    queryKey: ['obd-drive', driveId, start, end],
    queryFn: () => api.obd.driveSeries(driveId ?? '', { start, end, maxPoints: 2000, diagnosticPage: 1, diagnosticPageSize: 100 }),
    enabled: Boolean(driveId),
  })
  const diagnosticKey = ['obd-diagnostics', driveId, start, end] as const
  const diagnosticQuery = useQuery({
    queryKey: [...diagnosticKey, diagnosticPage],
    queryFn: () => api.obd.driveDiagnostics(driveId ?? '', { start, end, diagnosticPage, diagnosticPageSize: 100 }),
    enabled: Boolean(driveId) && diagnosticPage > 1,
    placeholderData: (previous, previousQuery) => {
      if (diagnosticPage === 1) return undefined
      if (previous && sameList(diagnosticKey, previousQuery?.queryKey)) return previous
      if (!query.data) return undefined
      const { diagnostics, diagnosticTotal, diagnosticPages } = query.data
      return { diagnostics, diagnosticPage: 1, diagnosticTotal, diagnosticPages }
    },
  })
  const pageData = diagnosticPage === 1 ? query.data : diagnosticQuery.data
  const diagnostics = pageData?.diagnostics ?? []
  const loadingPage = diagnosticPage > 1 && diagnosticQuery.isPlaceholderData ? diagnosticPage : undefined
  const appEvents = useInfiniteQuery({
    queryKey: ['obd-app-events', driveId],
    queryFn: ({ pageParam }) => api.obd.events({ driveId, page: pageParam, pageSize: 100 }),
    initialPageParam: 1,
    getNextPageParam: (lastPage) =>
      lastPage.page < lastPage.pages ? lastPage.page + 1 : undefined,
    enabled: Boolean(driveId),
  })
  const appEventItems = appEvents.data?.pages.flatMap((page) => page.items) ?? []
  const appEventTotal = appEvents.data?.pages[0]?.total ?? 0

  const timesIso = useMemo(() => query.data?.samples.map((sample) => sample.t) ?? [], [query.data?.samples])
  const plots = useMemo(() => chartSeries(query.data?.samples ?? []), [query.data?.samples])
  const elapsedS = useMemo(() => {
    const samples = query.data?.samples ?? []
    const first = samples[0]
    if (!first) return []
    const t0 = Date.parse(query.data?.drive.startedAt ?? first.t)
    return samples.map((s) => (Date.parse(s.t) - t0) / 1000)
  }, [query.data])

  // Signal name to poll cadence, taken from the drive's own metadata. This is per-drive
  // rather than a constant on purpose: the cadences belong to the poll plan the logger was
  // running at the time, and an older drive is entitled to different ones.
  const cadences = useMemo(() => {
    const out: Record<string, number> = {}
    for (const signal of query.data?.signalMetadata ?? []) {
      out[signal.name] = signal.expectedCadenceS
    }
    return out
  }, [query.data])
  const pollPlanVersion = query.data?.drive.gapAnalysis?.pollPlanVersion ?? 7
  const nominalCycleS = query.data?.drive.gapAnalysis?.nominalCycleS ?? (pollPlanVersion === 8 ? 3 : 5)
  const signalTimings = useMemo(() => buildSignalTimings(query.data?.samples ?? [], {
    pollPlanVersion, nominalCycleS, startedAt: query.data?.drive.startedAt ?? '', start, end,
  }), [query.data, pollPlanVersion, nominalCycleS, start, end])
  const windowBounds = useMemo(() => {
    const origin = Date.parse(query.data?.drive.startedAt ?? '')
    return { startS: start ? (Date.parse(start) - origin) / 1_000 : undefined, endS: end ? (Date.parse(end) - origin) / 1_000 : undefined }
  }, [query.data, start, end])
  const derived = useMemo(() => deriveDrivingStats(
    start || end ? [] : query.data?.samples ?? [], signalTimings, cadences, nominalCycleS, query.data?.sampling?.downsampled === true,
  ), [query.data, signalTimings, cadences, nominalCycleS, start, end])

  if (query.isLoading) return <Spinner label="Loading drive…" className="py-24" />
  if (query.isError) return <div className="space-y-4"><ErrorState error={query.error} retry={() => query.refetch()} />{(start || end || diagnosticPage > 1) && <button className="btn" onClick={() => setParams({})}>Clear drive filters</button>}</div>
  if (!query.data) return null
  const { drive, journey, samples, battery } = query.data
  const downsampled = query.data.sampling?.downsampled === true
  return (
    <div className="space-y-4 pb-6">
      <PageHeader
        title={`Drive · ${formatDateTime(drive.startedAt)}`}
        subtitle={
          <>
            {formatTime(drive.startedAt)} – {formatTime(drive.finishedAt)} · {drive.vehicleId}
            <span className="ml-2"><ObdLifecycleBadge status={drive.lifecycleStatus} /></span>
          </>
        }
        actions={
          <>
            {journey && (
              <Link to={`/journeys/${journey.id}`} className="btn">
                {journey.title ? `Journey: ${journey.title}` : 'View journey footage'}
              </Link>
            )}
            {drive.bundleDownloadUrl && (
              <a className="btn" href={drive.bundleDownloadUrl} download={drive.bundleFilename}>
                Download verified bundle
              </a>
            )}
            <Link to="/obd" className="btn">
              All drives
            </Link>
          </>
        }
      />

      <section className="card p-4 sm:p-5">
        <div className="flex flex-wrap items-center gap-2">
          <ObdLifecycleBadge status={drive.lifecycleStatus} />
          {drive.interruptionReason && (
            <span className="text-sm text-content-muted">
              <ObdLifecycleReason status={drive.lifecycleStatus} reason={drive.interruptionReason} />
            </span>
          )}
          <span className="ml-auto text-xs text-content-faint">
            Summary {drive.processingStatus} · derived from {drive.summarySource === 'derived' ? 'samples' : drive.summarySource}
          </span>
        </div>
        <ObdLifecycleExplanation status={drive.lifecycleStatus} />
        {pollPlanVersion === 8 && <p className="mt-2 text-sm text-content-muted">3-second polling trial: speed, RPM and air flow target a three-second cycle. Other signals keep their own cadence. Recorded replies are sequential, not simultaneous.</p>}
        {(drive.interruptionReason === 'poll_trial_fallback' || drive.stopReason === 'poll_trial_fallback') && <p className="mt-2 text-sm text-state-warn">The 3-second trial stopped; the 5-second baseline is selected for the next connection. Any baseline recording uses a separate drive; this drive keeps its original cadence.</p>}
        {pollPlanVersion !== 8 && drive.startReason === 'poll_trial_fallback' && <p className="mt-2 text-sm text-content-muted">5-second baseline selected after the 3-second trial stopped.</p>}
        <dl className="mt-4 grid gap-3 text-sm sm:grid-cols-2 lg:grid-cols-4">
          <div>
            <dt className="text-xs text-content-faint">Drive started</dt>
            <dd className="mt-0.5 tabular">{formatDateTime(drive.startedAt)}</dd>
          </div>
          <div>
            <dt className="text-xs text-content-faint">Effective end</dt>
            <dd className="mt-0.5 tabular">{formatDateTime(drive.finishedAt)}</dd>
          </div>
          <div>
            <dt className="text-xs text-content-faint">First OBD sample</dt>
            <dd className="mt-0.5 tabular">
              {drive.firstSampleAt ? formatDateTime(drive.firstSampleAt) : 'No valid sample'}
            </dd>
          </div>
          <div>
            <dt className="text-xs text-content-faint">Last valid sample</dt>
            <dd className="mt-0.5 tabular">
              {drive.lastSampleAt ? formatDateTime(drive.lastSampleAt) : 'No valid sample'}
            </dd>
          </div>
          <div>
            <dt className="text-xs text-content-faint">Last successful OBD response</dt>
            <dd className="mt-0.5 tabular">
              {drive.lastSuccessfulResponseAt
                ? formatDateTime(drive.lastSuccessfulResponseAt)
                : 'Not recorded'}
            </dd>
          </div>
          <div>
            <dt className="text-xs text-content-faint">Termination observed</dt>
            <dd className="mt-0.5 tabular">
              {drive.finalizationObservedAt
                ? formatDateTime(drive.finalizationObservedAt)
                : 'Not recorded'}
            </dd>
          </div>
          <div>
            <dt className="text-xs text-content-faint">Bluetooth disconnects</dt>
            <dd className="mt-0.5 tabular">{drive.connectionLossCount.toLocaleString()}</dd>
          </div>
          <div>
            <dt className="text-xs text-content-faint">Transport gaps within this recording</dt>
            <dd className="mt-0.5 tabular">
              {formatDuration(
                drive.gapAnalysis?.transport.totalGapDurationS ?? drive.missingDataDurationS,
              )}
            </dd>
          </div>
          <div>
            <dt className="text-xs text-content-faint">Export / backup</dt>
            <dd className="mt-0.5">
              {drive.exportStatus} · {drive.backupStatus} · {drive.storageStatus}
              {drive.storedAt ? ` ${formatRelative(drive.storedAt)}` : ''}
            </dd>
          </div>
        </dl>
        {(drive.bundleError || drive.lastProcessingError || drive.validationWarnings.length > 0) && (
          <div className="mt-4 space-y-1 rounded-md bg-state-warn/10 p-3 text-xs text-state-warn">
            {drive.bundleError && <p>{drive.bundleError}</p>}
            {drive.lastProcessingError && <p>{drive.lastProcessingError}</p>}
            {drive.validationWarnings.map((warning) => (
              <p key={warning}>{warning}</p>
            ))}
          </div>
        )}
      </section>

      <ObdFaultSummary
        data={diagnosticPage === 1 ? query.data : {
          ...query.data, diagnostics: [], diagnosticPage, ...pageData,
        }}
        filtered={Boolean(start || end)}
      />

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-6">
        <StatTile label="Duration" value={formatDuration(drive.durationS)} />
        <StatTile
          label="Distance"
          value={drive.distanceKm != null ? `${drive.distanceKm.toFixed(1)} km` : '—'}
        />
        <StatTile
          label="Average speed"
          value={formatSpeed(drive.averageSpeedKmh)}
          hint={
            derived.movingAverageKmh != null
              ? `${formatSpeed(derived.movingAverageKmh)} while moving`
              : undefined
          }
        />
        <StatTile label="Top speed" value={formatSpeed(drive.maximumSpeedKmh)} />
        <StatTile
          label="Estimated fuel used"
          value={drive.estimatedFuelUsedL != null ? `${drive.estimatedFuelUsedL.toFixed(2)} L` : '—'}
          hint={formatFuelEconomy(drive)}
        />
        <StatTile
          label="Samples"
          value={drive.sampleCount.toLocaleString()}
          hint={
            drive.receivedSamplePercentage != null
              ? `${Math.round(drive.receivedSamplePercentage)}% of expected`
              : undefined
          }
          tone={drive.errorCount > 0 ? 'warn' : 'default'}
        />
      </div>

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-6">
        <StatTile
          label="Idle time"
          value={formatDuration(drive.idleDurationS)}
          hint={
            derived.stoppedShare != null
              ? `stopped ${Math.round(derived.stoppedShare * 100)}% of the drive`
              : undefined
          }
        />
        <StatTile
          label="Average RPM"
          value={drive.averageRpm != null ? Math.round(drive.averageRpm).toLocaleString() : '—'}
          hint={
            drive.maximumRpm != null
              ? `peak ${Math.round(drive.maximumRpm).toLocaleString()}`
              : undefined
          }
        />
        <StatTile
          label="Peak engine load"
          value={
            drive.maximumEngineLoadPct != null ? `${Math.round(drive.maximumEngineLoadPct)}%` : '—'
          }
        />
        <StatTile
          label="Hardest acceleration"
          value={
            derived.maxAccelKmhS != null ? `${derived.maxAccelKmhS.toFixed(1)} km/h/s` : '—'
          }
          hint={
            derived.maxBrakeKmhS != null
              ? `hardest braking ${derived.maxBrakeKmhS.toFixed(1)} km/h/s`
              : undefined
          }
        />
        <StatTile
          label="Coolant warm-up"
          value={derived.warmupS != null ? formatDuration(derived.warmupS) : '—'}
          hint={
            drive.maximumCoolantTemperatureC != null
              ? `peak ${Math.round(drive.maximumCoolantTemperatureC)}°C`
              : undefined
          }
        />
        <StatTile
          label="Gaps within this recording"
          value={
            drive.gapCount > 0 ? drive.gapCount.toLocaleString() : 'none'
          }
          hint={
            drive.longestGapS != null
              ? `longest ${formatDuration(drive.longestGapS)} · ${
                  drive.dataCompletenessPercentage != null
                    ? `${drive.dataCompletenessPercentage.toFixed(1)}% signal coverage`
                    : 'coverage unavailable'
                }`
              : undefined
          }
          tone={
            drive.gapCount > 0 ? 'warn' : 'default'
          }
        />
      </div>

      <ObdRecordingGaps drive={drive} />
      <ObdCarPlayOutcome driveId={drive.driveId} />
      <ObdCameraGps driveId={drive.driveId} />
      <ObdIgnitionCoverage driveId={drive.driveId} />
      {drive.producerMissingDataDurationS != null && <p className="text-xs text-content-muted">
        Camera-reported missing time: {formatDuration(drive.producerMissingDataDurationS)}.
        {' '}This uses the camera&apos;s own definition and can differ from the server&apos;s within-recording gap threshold.
      </p>}
      {battery && <BatteryCard battery={battery} />}

      {drive.gapAnalysis && (
        <section className="card overflow-x-auto">
          <div className="border-b border-border p-3">
            <h2 className="section-title">Signal cadence and gaps</h2>
            <p className="mt-1 text-xs text-content-muted">
              Expected cadence comes from logger poll plan v{drive.gapAnalysis.pollPlanVersion};
              tier spacing is not counted as missing data.
            </p>
          </div>
          <table className="w-full min-w-[52rem] text-sm">
            <thead className="border-b border-border text-left text-xs text-content-muted">
              <tr>
                <th className="p-2 font-medium">Signal</th>
                <th className="p-2 font-medium">Source</th>
                <th className="p-2 font-medium">Cadence</th>
                <th className="p-2 font-medium">Observed / expected</th>
                <th className="p-2 font-medium">Coverage</th>
                <th className="p-2 font-medium">p95 / max</th>
                <th className="p-2 font-medium">Gaps</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {drive.gapAnalysis.signals
                .filter((signal) => signal.supported || signal.observationCount > 0)
                .map((signal) => (
                  <tr key={signal.name}>
                    <td className="p-2">
                      {signal.label}
                      {signal.pid && <span className="ml-1 text-xs text-content-faint">PID {signal.pid}</span>}
                    </td>
                    <td className="p-2 text-content-muted">
                      {signal.provenance} · {signal.tier}
                    </td>
                    <td className="tabular p-2">{signal.tier === 'static' ? 'Carried value; not polled each row' : formatDuration(signal.expectedCadenceS)}</td>
                    <td className="tabular p-2">
                      {signal.receivedObservationCount.toLocaleString()} /{' '}
                      {signal.expectedObservationCount.toLocaleString()}
                    </td>
                    <td className="tabular p-2">
                      {signal.coveragePercentage != null
                        ? `${signal.coveragePercentage.toFixed(1)}%`
                        : '—'}
                    </td>
                    <td className="tabular p-2">
                      {signal.p95CadenceS != null ? signal.p95CadenceS.toFixed(1) : '—'} /{' '}
                      {signal.maximumCadenceS != null ? signal.maximumCadenceS.toFixed(1) : '—'} s
                    </td>
                    <td className="tabular p-2">
                      {signal.gapCount}
                      {signal.missingObservationCount > 0
                        ? ` · ${signal.missingObservationCount} missing reads`
                        : ''}
                    </td>
                  </tr>
                ))}
            </tbody>
          </table>
        </section>
      )}

      <form className="card flex flex-wrap items-end gap-3 p-3" key={`${start ?? ''}-${end ?? ''}`} onSubmit={(event) => {
        event.preventDefault()
        const fields = new FormData(event.currentTarget)
        const next = new URLSearchParams(params)
        for (const key of ['start', 'end']) { const value = String(fields.get(key) ?? ''); if (value) next.set(key, new Date(`${value}Z`).toISOString()); else next.delete(key) }
        next.delete('diagnostic_page')
        setParams(next)
      }}>
        <label><span className="label mb-1 block">From (UTC)</span><input className="input" type="datetime-local" step="1" name="start" defaultValue={utcInputValue(start, 'second')} /></label>
        <label><span className="label mb-1 block">To (UTC)</span><input className="input" type="datetime-local" step="1" name="end" defaultValue={utcInputValue(end, 'second')} /></label>
        <button className="btn" type="submit">Apply time window</button>
        <button className="btn" type="button" onClick={() => setParams({})}>Whole drive</button>
        <p className="hint w-full">Drive totals describe the complete drive. Charts show the selected time window; displayed timestamps use the configured camera timezone.</p>
        <p className="hint w-full">Each signal uses its recorded reply-completion time when available. Legacy rows without reply ages retain their row time; invalid or missing new timing stays unavailable. Fuel-per-distance estimates combine speed and air-flow replies taken in sequence.</p>
      </form>
      {(downsampled || start || end) && <p className="card p-3 text-sm" role="status">{downsampled ? `Showing ${samples.length.toLocaleString()} representative samples of ${query.data.sampling?.totalSampleCount.toLocaleString()}. Points preserve selected extrema, but omitted readings and gaps cannot be reconstructed from this view.` : 'Showing a time window of the drive.'} Adjacent-sample driving statistics are unavailable in this view. Download the original bundle for every sample.</p>}
      {samples.length < 2 ? (
        <EmptyState
          title="Not enough samples to chart"
          description="This drive holds fewer than two samples."
        />
      ) : (
        <>
          <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
            {plots.map((plot) => (
              <TimeChart
                key={`${driveId}-${start}-${end}-${plot.title}`}
                {...plot}
                elapsedS={elapsedS}
                timesIso={timesIso}
                cadences={cadences}
                signalTimings={signalTimings}
                windowBounds={windowBounds}
                downsampled={downsampled}
              />
            ))}
          </div>

          {!downsampled && !start && !end && <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
            <BandBars title="Time at speed" bands={derived.speedBands} />
            <BandBars title="Time at RPM" bands={derived.rpmBands} />
          </div>}
        </>
      )}

      {diagnosticPage > 1 && diagnosticQuery.isPending && (
        <Spinner label="Loading diagnostic events…" className="py-8" />
      )}
      {diagnosticPage > 1 && diagnosticQuery.isError && (
        <section className="card space-y-3 p-4">
          <h2 className="section-title">Diagnostic events</h2>
          <ErrorState title="Could not load diagnostic events" error={diagnosticQuery.error} retry={() => diagnosticQuery.refetch()} />
          <button className="btn" onClick={() => {
            const next = new URLSearchParams(params)
            next.delete('diagnostic_page')
            setParams(next)
          }}>First diagnostic page</button>
        </section>
      )}
      {pageData && (diagnostics.length > 0 || (pageData.diagnosticTotal ?? 0) > 0) && (
        <div className="card" aria-busy={loadingPage !== undefined}>
          <div className="border-b border-border p-3">
            <h2 className="section-title">Diagnostic events</h2>
          </div>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[36rem] text-sm">
              <thead className="border-b border-border text-left text-xs text-content-muted">
                <tr>
                  <th className="p-2 font-medium">Observed</th>
                  <th className="p-2 font-medium">Kind</th>
                  <th className="p-2 font-medium">Detail</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {diagnostics.map((event, i) => (
                  <tr key={`${pageData.diagnosticPage}-${i}`} className="hover:bg-surface-sunken">
                    <td className="tabular p-2 text-content-muted">
                      {event.observedAt ? formatTime(event.observedAt) : '—'}
                    </td>
                    <td className="p-2">{event.kind.replace(/_/g, ' ')}</td>
                    <td className="p-2 text-xs text-content-muted">
                      {event.kind === 'poll_timing' ? (
                        <ObdPollTiming payload={event.payload} />
                      ) : event.kind === 'parser_failure' &&
                        typeof event.payload.category === 'string' && event.payload.category.startsWith('downstream_o2_') &&
                        typeof event.payload.message === 'string' ? (
                        event.payload.message
                      ) : (
                        <code className="[overflow-wrap:anywhere]">{JSON.stringify(event.payload)}</code>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <Pagination
            page={pageData.diagnosticPage ?? diagnosticPage}
            loadingPage={loadingPage}
            pages={pageData.diagnosticPages ?? 1}
            total={pageData.diagnosticTotal ?? diagnostics.length}
            onChange={(page) => {
              const next = new URLSearchParams(params)
              next.set('diagnostic_page', String(page))
              setParams(next)
            }}
          />
        </div>
      )}

      {(appEvents.isPending || appEvents.isError || appEventItems.length > 0) && (
        <section className="card overflow-hidden" aria-label="App-owned drive activity">
          <div className="border-b border-border p-4">
            <h2 className="section-title">Logger lifecycle</h2>
            <p className="mt-1 text-xs text-content-muted">
              First-sample, handoff, export, and receipt timings recorded by the head-unit app
              for this drive.
            </p>
          </div>
          <div className="p-4">
            {appEvents.isPending ? (
              <Spinner label="Loading logger lifecycle" className="py-8" />
            ) : appEvents.isError ? (
              <ErrorState error={appEvents.error} retry={() => appEvents.refetch()} />
            ) : (
              <>
                <ObdAppEventTimeline events={appEventItems} linkDrives />
                {appEventTotal > 0 && (
                  <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-border pt-4 text-xs text-content-faint">
                    <span>
                      Showing {appEventItems.length.toLocaleString()} of{' '}
                      {appEventTotal.toLocaleString()} retained drive events
                    </span>
                    {appEvents.hasNextPage && (
                      <button
                        type="button"
                        className="btn"
                        disabled={appEvents.isFetchingNextPage}
                        onClick={() => appEvents.fetchNextPage()}
                      >
                        {appEvents.isFetchingNextPage ? 'Loading…' : 'Load earlier activity'}
                      </button>
                    )}
                  </div>
                )}
              </>
            )}
          </div>
        </section>
      )}
    </div>
  )
}
