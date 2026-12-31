import type { PickStatus } from '../../lib/contracts'

export type ShortlistFilter = Extract<PickStatus, 'READY' | 'WATCH'> | 'ALL'

export interface ShortlistFilterProps {
  selected: ShortlistFilter
  counts: Record<ShortlistFilter, number>
  onSelect: (filter: ShortlistFilter) => void
}

export function ShortlistFilters({ totalSignalCount, ...props }: ShortlistFilterProps & { totalSignalCount: number }) {
  return (
    <div className="mb-4 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
      <StatusButtons {...props} />
      <p role="status" aria-atomic="true" className="text-xs text-brand-text-dim sm:text-sm">
        {props.selected === 'WATCH' && props.counts.READY === 0 && props.counts.WATCH > 0
          ? 'No READY matches. Showing WATCH candidates with pending checks.'
          : `Showing ${props.counts[props.selected]}/${totalSignalCount} signals`}
      </p>
    </div>
  )
}

function StatusButtons({ selected, counts, onSelect }: ShortlistFilterProps) {
  return (
    <div role="group" aria-label="Shortlist status" className="grid grid-cols-3 gap-1 rounded-xl border border-brand-border bg-brand-bg/60 p-1">
      {(['READY', 'WATCH', 'ALL'] as const).map(value => (
        <button
          key={value}
          type="button"
          aria-pressed={selected === value}
          onClick={() => onSelect(value)}
          className={`flex min-h-11 items-center justify-center gap-1 rounded-lg px-1 py-2 text-xs font-semibold
            transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand-accent sm:gap-2 sm:px-4
            ${selected === value ? 'bg-brand-primary text-brand-bg' : 'text-brand-text hover:bg-white/5'}`}
        >
          {value === 'ALL' ? 'All ranked' : value}
          <span className="font-mono font-bold tabular-nums">{counts[value]}</span>
        </button>
      ))}
    </div>
  )
}
