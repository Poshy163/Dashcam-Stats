import { useContext } from 'react'
import { Link } from 'react-router-dom'
import { ActivityContext, type Indicator } from '@/lib/activity'
import { cn } from '@/lib/cn'

const dots = {
  busy: 'bg-cyan shadow-glow-cyan',
  hold: 'bg-state-warn',
  fault: 'bg-state-error',
  normal: 'bg-content-faint',
}

export function ActivityDot({ tone }: Pick<Indicator, 'tone'>) {
  return <span aria-hidden className={cn('inline-block h-2 w-2 shrink-0 rounded-full', dots[tone])} />
}

export function ActivityPanel() {
  const indicators = useContext(ActivityContext)
  return (
    <section aria-label="Live activity" className="card grid divide-y divide-border sm:grid-cols-3 sm:divide-x sm:divide-y-0">
      {indicators.map(({ label, to, value, tone, detail }) => (
        <Link key={to} to={to} className="group flex min-w-0 items-center justify-between gap-2 px-4 py-3 hover:bg-surface-sunken sm:px-5 sm:py-4">
          <div className="min-w-0 grow">
            <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 sm:block">
              <div className="flex items-center gap-2 text-xs font-medium text-content-muted">
                <ActivityDot tone={tone} />{label}
              </div>
              <div className="tabular text-sm font-semibold tracking-tight sm:mt-1.5 sm:text-lg">{value}</div>
            </div>
            {detail && <div className="tabular mt-1 text-right text-xs text-content-muted sm:text-left">{detail}</div>}
          </div>
          <svg aria-hidden className="h-4 w-4 shrink-0 text-content-faint group-hover:text-accent" viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth="1.7">
            <path d="m8 5 5 5-5 5" strokeLinecap="round" strokeLinejoin="round" />
          </svg>
        </Link>
      ))}
    </section>
  )
}
