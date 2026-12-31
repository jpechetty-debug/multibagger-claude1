import type { ReactNode } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import {
  AlertTriangle,
  Inbox,
  LoaderCircle,
  RefreshCcw,
  Search,
  Database,
} from 'lucide-react'

import { SignalCard } from './SignalCard'
import { Heartbeat } from '../metrics/Heartbeat'
import type { SignalData } from '../../lib/contracts'
import { ShortlistFilters, type ShortlistFilterProps } from './ShortlistFilters'
import { ShortlistEvidence } from './ShortlistEvidence'

interface SignalGridProps {
  signals: SignalData[]
  totalSignalCount: number
  searchTerm: string
  loading: boolean
  isRefreshing: boolean
  error: string | null
  lastUpdated: string | null
  onRetry: () => void
  onSearch: (term: string) => void
  highReliabilityOnly: boolean
  onToggleReliability: (val: boolean) => void
  shortlist: ShortlistFilterProps
}

function formatTimestamp(value: string | null): string {
  if (!value) {
    return 'Awaiting first sync'
  }

  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) {
    return value
  }

  return parsed.toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

function SignalGridStatus({
  icon,
  title,
  message,
  actionLabel,
  onAction,
}: {
  icon: ReactNode
  title: string
  message: string
  actionLabel?: string
  onAction?: () => void
}) {
  return (
    <motion.div
      initial={{ opacity: 0, y: 20 }}
      animate={{ opacity: 1, y: 0 }}
      className="premium-glass-card p-8 border-dashed border-brand-border flex min-h-[280px] flex-col items-center justify-center gap-4 text-center col-span-full"
    >
      <div className="w-14 h-14 rounded-2xl bg-white/5 flex items-center justify-center text-brand-primary">
        {icon}
      </div>
      <div className="space-y-2 max-w-md">
        <h3 className="font-display text-2xl font-black tracking-tight">{title}</h3>
        <p className="text-sm text-brand-text-dim leading-relaxed">{message}</p>
      </div>
      {actionLabel && onAction ? (
        <button
          type="button"
          onClick={onAction}
          className="mt-2 inline-flex items-center gap-2 rounded-xl border border-brand-primary/30 bg-brand-primary/10 px-4 py-2 text-xs font-mono font-bold uppercase tracking-widest text-brand-primary transition-colors hover:border-brand-primary/60 hover:bg-brand-primary/15"
        >
          <RefreshCcw className="h-3.5 w-3.5" />
          {actionLabel}
        </button>
      ) : null}
    </motion.div>
  )
}

function SignalCardSkeleton({ index }: { index: number }) {
  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ delay: 0.15 + index * 0.04 }}
      className={`premium-glass-card p-6 min-h-[240px] ${index % 3 === 0 ? 'mt-4' : 'mt-0'}`}
    >
      <div className="animate-pulse space-y-5">
        <div className="flex justify-between items-start">
          <div className="space-y-3">
            <div className="h-6 w-28 rounded bg-white/10" />
            <div className="h-3 w-20 rounded bg-white/5" />
          </div>
          <div className="h-6 w-14 rounded bg-white/5" />
        </div>
        <div className="space-y-2">
          <div className="h-7 w-32 rounded bg-white/10" />
          <div className="h-3 w-16 rounded bg-white/5" />
        </div>
        <div className="space-y-3 pt-10">
          <div className="h-[2px] w-full rounded bg-white/5" />
          <div className="h-4 w-12 rounded bg-white/10" />
        </div>
      </div>
    </motion.div>
  )
}

export function SignalGrid({
  signals,
  totalSignalCount,
  searchTerm,
  loading,
  isRefreshing,
  error,
  lastUpdated,
  onRetry,
  onSearch,
  highReliabilityOnly,
  onToggleReliability,
  shortlist,
}: SignalGridProps) {
  const hasSearch = searchTerm.trim().length > 0
  const isEmptyUniverse = !loading && totalSignalCount === 0
  const single = signals.length === 1 && !loading
  const isEmptySearch = !loading && totalSignalCount > 0 && signals.length === 0

  return (
    <main className="mx-auto max-w-[1600px] px-3 pt-4 sm:px-6 sm:pt-6 lg:px-8">
      <section className="mb-4">
        <div className="flex flex-wrap items-end justify-between gap-1 sm:gap-3">
          <div>
            <h2 className="font-display text-xl font-bold tracking-tight sm:text-3xl">Momentum & growth shortlist</h2>
            <p className="mt-1 text-sm text-brand-text-dim">3–12 months · Top 150 by pick rank</p>
          </div>
          <div className="flex items-center gap-2 text-xs text-brand-text-dim">
            {loading ? <LoaderCircle className="h-4 w-4 animate-spin" /> : isRefreshing && <RefreshCcw className="h-4 w-4 animate-spin" />}
            <span>{loading ? 'Loading' : isRefreshing ? 'Refreshing' : error ? 'Sync failed' : `Last sync ${formatTimestamp(lastUpdated)}`}</span>
          </div>
        </div>

          {error ? (
            <div className="mt-5 flex flex-col gap-4 rounded-2xl border border-brand-rose/20 bg-brand-rose/5 px-4 py-4 lg:flex-row lg:items-center lg:justify-between">
              <div className="flex items-start gap-3">
                <AlertTriangle className="mt-0.5 h-4 w-4 text-brand-rose" />
                <p className="text-sm leading-relaxed text-brand-text">
                  {error}
                </p>
              </div>
              <button
                type="button"
                onClick={onRetry}
                className="inline-flex items-center gap-2 rounded-xl border border-brand-rose/30 px-4 py-2 text-xs font-mono font-bold uppercase tracking-widest text-brand-rose transition-colors hover:border-brand-rose/60 hover:bg-brand-rose/10 touch-target"
              >
                <RefreshCcw className="h-3.5 w-3.5" />
                Retry sync
              </button>
            </div>
          ) : null}
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <label className="relative min-w-0 flex-[1_1_11rem]">
            <Search className="absolute left-3 top-3.5 h-4 w-4 text-brand-text-dim" aria-hidden />
            <input
              aria-label="Filter signal grid"
              type="text"
              value={searchTerm}
              placeholder="Ticker, company or sector"
              disabled={loading && totalSignalCount === 0}
              onChange={event => onSearch(event.target.value)}
              className="h-11 w-full rounded-xl border border-brand-border bg-brand-card pl-9 pr-3 text-sm focus:border-brand-primary"
            />
            {hasSearch && <button type="button" className="absolute right-0 top-0 h-11 px-3 text-xs text-brand-primary"
              onClick={() => onSearch('')}>Clear</button>}
          </label>
          <button
            type="button"
            aria-label="High reliability"
            aria-pressed={highReliabilityOnly}
            onClick={() => onToggleReliability(!highReliabilityOnly)}
            title="Fresh source data and data quality of at least 90%"
            className={`inline-flex h-11 items-center gap-2 rounded-xl border px-2 text-sm sm:px-4 ${highReliabilityOnly
              ? 'border-brand-primary bg-brand-primary/10 text-brand-primary' : 'border-brand-border text-brand-text'}`}
          >
            <Database size={15} /> <span className="hidden sm:inline">High reliability</span><span className="sm:hidden">Reliable</span>
          </button>
        </div>
      </section>

      <ShortlistEvidence lastUpdated={lastUpdated} />
      {!loading && totalSignalCount > 0 && (
        <ShortlistFilters {...shortlist} totalSignalCount={totalSignalCount} />
      )}

      <div className={`grid grid-cols-1 items-start gap-4 ${single
        ? 'xl:grid-cols-[minmax(0,1fr)_320px]' : 'md:grid-cols-2 lg:grid-cols-3 2xl:grid-cols-4'}`}>

        {loading ? (
          Array.from({ length: 6 }).map((_, index) => (
            <SignalCardSkeleton key={`signal-skeleton-${index}`} index={index} />
          ))
        ) : null}

        {!loading && !isEmptyUniverse && !isEmptySearch ? (
          <AnimatePresence mode="popLayout">
            {signals.map((signal, index) => (
              <SignalCard
                key={signal.symbol}
                signal={signal}
                expandedLayout={single}
                index={index}
              />
            ))}
          </AnimatePresence>
        ) : null}

        {isEmptyUniverse ? (
          <SignalGridStatus
            icon={<Inbox className="h-6 w-6" />}
            title={error ? "Signal feed unavailable" : "No live signals returned"}
            message={error ? "The stock request failed. Try syncing again." : "The backend returned an empty signal universe."}
            actionLabel="Retry sync"
            onAction={onRetry}
          />
        ) : null}

        {isEmptySearch ? (
          <SignalGridStatus
            icon={<Search className="h-6 w-6" />}
            title={hasSearch ? `No matches for "${searchTerm.trim()}"` : `No ${shortlist.selected} matches`}
            message={shortlist.counts.ALL ? "Open All ranked to review the other matches." : highReliabilityOnly
              ? "Clear the reliability filter to include more stocks." : "Try another ticker, company or sector."}
            actionLabel={shortlist.counts.ALL ? "Show all ranked stocks" : highReliabilityOnly ? "Clear reliability filter" : undefined}
            onAction={shortlist.counts.ALL ? () => shortlist.onSelect('ALL') : highReliabilityOnly ? () => onToggleReliability(false) : undefined}
          />
        ) : null}

        <div className={single ? '' : 'col-span-full'}>
          <Heartbeat />
        </div>
      </div>
    </main>
  )
}
