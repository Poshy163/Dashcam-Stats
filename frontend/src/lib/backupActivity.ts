import type { OBDLoggerEvent } from './api'
import type { Paginated } from './types'

export type ActivityPage = Paginated<OBDLoggerEvent> & { restarted?: boolean }

export function eventKey(event: OBDLoggerEvent) {
  // A tab can be open while an older server image is being replaced.
  return event.id ?? `${event.buildGitSha}-${event.sequence}-${event.occurredAt}`
}

export function nextActivityPage(page: ActivityPage) {
  if (page.items.length >= page.total || !page.pageSize) return null
  // New events can move the oldest row partway through an offset page.
  return Math.max(2, Math.floor(page.items.length / page.pageSize) + 1)
}

export function mergeActivity(previous: ActivityPage | undefined, incoming: ActivityPage): ActivityPage {
  if (!previous) return incoming
  const refresh = incoming.page === 1
  if (refresh && previous.items.length <= previous.pageSize) return incoming
  if (!refresh && incoming.page > (nextActivityPage(previous) ?? 0)) {
    // A large sync or retention pruning reset the view while this request was pending.
    return previous
  }
  const [first, second] = refresh ? [incoming, previous] : [previous, incoming]
  const ids = new Set(first.items.map(eventKey))
  const tail = second.items.filter(event => !ids.has(eventKey(event)))
  if (refresh && tail.length === second.items.length) {
    // Do not silently bridge a gap after a large import.
    return { ...incoming, restarted: true }
  }
  // Retention drops oldest entries. Trim the tail to the latest reported total.
  return { ...first, total: incoming.total, items: [...first.items, ...tail].slice(0, incoming.total), restarted: false }
}
