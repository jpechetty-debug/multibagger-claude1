import { useEffect, useState } from 'react'
import { motion } from 'framer-motion'
import { TrendingUp, Heart, BarChart3, RefreshCw } from 'lucide-react'
import { Link } from 'react-router-dom'
import { DataFreshnessBadge } from '../metrics/DataFreshnessBadge'
import { useWatchlist } from '../../lib/useWatchlist'
import { api, ApiError } from '../../lib/api'
import type { ScanJob } from '../../lib/contracts'

interface HeaderProps {
  regime?: string
  acceleration?: number
  isForced?: boolean
  isStale?: boolean
  lastUpdated?: string | null
  error?: string | null
}

function formatTimestamp(value: string | null | undefined): string {
  if (!value) {
    return 'pending'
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

export function Header({
  regime = 'UNKNOWN',
  acceleration = 0,
  isForced = false,
  isStale = false,
  lastUpdated,
  error,
}: HeaderProps) {
  return (
    <header className="relative mx-auto flex max-w-[1600px] flex-col justify-between gap-3 px-3 pt-3 sm:px-6 sm:pt-6 lg:flex-row lg:items-center lg:px-8">
      <motion.div
        initial={{ opacity: 0, x: -20 }}
        animate={{ opacity: 1, x: 0 }}
        className="flex flex-col gap-1"
      >
        <div className="flex items-center gap-3">
          <div className="flex h-10 w-10 select-none items-center justify-center rounded-lg bg-brand-primary font-display text-xl font-bold text-brand-bg">
            S
          </div>
          <h1 className="font-display text-lg sm:text-3xl font-extrabold tracking-tight">
            SOVEREIGN
            <span className="ml-2 hidden text-brand-primary sm:inline">v9.5</span>
          </h1>
        </div>
        <p className="hidden pl-1 sm:block font-mono text-[10px] font-bold uppercase tracking-widest text-brand-text-dim">
          Institutional Quant Terminal
        </p>
      </motion.div>

      <motion.div
        initial={{ opacity: 0, x: 20 }}
        animate={{ opacity: 1, x: 0 }}
        className="flex flex-wrap items-center justify-between gap-2 sm:gap-4"
      >
        <div className="group flex items-center gap-2 sm:gap-4 rounded-xl border border-brand-border bg-brand-card/30 backdrop-blur-md px-2 py-1.5 sm:px-4 sm:py-3 transition-all hover:border-brand-primary/30">
          <div className="flex flex-col gap-1 sm:gap-2">
            <span className="text-[8px] font-bold uppercase tracking-tighter text-brand-text-dim">
              Market Regime
            </span>
            <div className="flex items-center gap-2">
              <span className="text-xs font-mono font-bold text-brand-primary">{regime}</span>
              <span className="rounded bg-white/5 px-1 text-[8px] font-bold text-brand-text-dim">
                ACCEL: {regime === 'UNKNOWN' ? '—' : acceleration.toFixed(2)}
              </span>
            </div>
            <div className="flex flex-wrap items-center gap-2 text-[8px] font-mono font-bold uppercase tracking-widest text-brand-text-dim">
              <span>Sync {formatTimestamp(lastUpdated)}</span>
              {isForced ? (
                <span className="rounded bg-brand-accent/10 px-1.5 py-0.5 text-brand-accent">
                  Forced
                </span>
              ) : null}
              {isStale ? (
                <span className="rounded bg-brand-rose/10 px-1.5 py-0.5 text-brand-rose">
                  Stale
                </span>
              ) : null}
            </div>
            {error && (
              <p role="status" className="max-w-52 text-[10px] text-brand-rose" title={error}>
                Regime unavailable or stale · {error}
              </p>
            )}
          </div>
          <div className="hidden h-8 w-8 sm:flex items-center justify-center rounded-full border-2 border-brand-primary/20 transition-transform group-hover:scale-110">
            <TrendingUp className="h-4 w-4 text-brand-primary" />
          </div>
        </div>

        <DataFreshnessBadge />

        <HeaderNavLinks />
      </motion.div>
    </header>
  )
}

function HeaderNavLinks() {
  const { count } = useWatchlist()
  const [jobId, setJobId] = useState<string | null>(() => {
    try { return sessionStorage.getItem('sovereign.scanJobId') } catch { return null }
  })
  const [job, setJob] = useState<ScanJob | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const [scanError, setScanError] = useState<string | null>(null)
  const isScanning = submitting || jobId !== null

  useEffect(() => {
    if (!jobId) return
    let stopped = false
    let timer: ReturnType<typeof setTimeout>
    const clearJob = () => {
      try { sessionStorage.removeItem('sovereign.scanJobId') } catch { /* storage optional */ }
      setJobId(null)
    }
    const poll = async () => {
      try {
        const status = await api.getScanStatus(jobId)
        if (stopped) return
        setJob(status)
        setScanError(null)
        if (['completed', 'partial', 'failed'].includes(status.status)) {
          clearJob()
        } else {
          timer = setTimeout(poll, 3000)
        }
      } catch (err) {
        if (stopped) return
        if (err instanceof ApiError && err.status === 404) {
          setScanError('Scan job no longer available')
          clearJob()
        } else {
          setScanError('Scan status unavailable. Retrying…')
          timer = setTimeout(poll, 5000)
        }
      }
    }
    void poll()
    return () => { stopped = true; clearTimeout(timer) }
  }, [jobId])

  const handleRescan = async () => {
    try {
      setSubmitting(true)
      setScanError(null)
      setJob(null)
      const response = await api.triggerRescan()
      try { sessionStorage.setItem('sovereign.scanJobId', response.task_id) } catch { /* storage optional */ }
      setJobId(response.task_id)
    } catch (err) {
      setScanError(err instanceof Error ? err.message : 'Failed to start scan')
    } finally {
      setSubmitting(false)
    }
  }

  const scanLabel = scanError ?? (job?.status === 'failed' ? job.error || 'Scan failed'
    : job?.status === 'partial' ? `Partial scan · ${job.progress.succeeded}/${job.progress.total}`
      : job?.status === 'completed' ? `Scan complete · ${job.progress.succeeded}`
        : job?.status === 'finalizing' ? 'Saving scan…'
          : job?.status === 'running' && job.progress.total != null
            ? `Scanning ${job.progress.processed}/${job.progress.total}`
            : isScanning ? 'Scan queued…' : '')

  return (
    <div className="absolute right-3 top-3 flex items-center gap-1 sm:static sm:gap-2">
      <button
        onClick={handleRescan}
        disabled={isScanning}
        title={scanLabel || 'Rescan Universe'}
        aria-label="Rescan Universe"
        className="inline-flex items-center gap-1.5 rounded-lg border border-brand-border px-2.5 py-1.5 text-[10px] font-mono font-bold uppercase tracking-widest text-brand-text-dim hover:border-brand-primary/40 hover:text-brand-primary transition-colors touch-target disabled:opacity-50 disabled:cursor-not-allowed"
      >
        <RefreshCw className={`h-3 w-3 ${isScanning ? 'animate-spin text-brand-primary' : ''}`} />
      </button>
      {scanLabel && (
        <span role="status" title={scanLabel} className="max-w-32 truncate text-[10px] text-brand-text-dim">
          {scanLabel}
        </span>
      )}
      <Link
        to="/watchlist"
        className="inline-flex items-center gap-1.5 rounded-lg border border-brand-border px-2.5 py-1.5 text-[10px] font-mono font-bold uppercase tracking-widest text-brand-text-dim hover:border-brand-primary/40 hover:text-brand-primary transition-colors touch-target"
      >
        <Heart className="h-3 w-3" />
        {count > 0 && <span className="text-brand-primary">{count}</span>}
      </Link>
      <Link
        to="/score-report"
        className="inline-flex items-center gap-1.5 rounded-lg border border-brand-border px-2.5 py-1.5 text-[10px] font-mono font-bold uppercase tracking-widest text-brand-text-dim hover:border-brand-primary/40 hover:text-brand-primary transition-colors touch-target"
      >
        <BarChart3 className="h-3 w-3" />
      </Link>
    </div>
  )
}
