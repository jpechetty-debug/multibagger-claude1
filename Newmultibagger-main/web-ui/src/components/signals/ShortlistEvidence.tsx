import { useEffect, useId, useState } from 'react'
import { BarChart3, ChevronDown, RefreshCcw } from 'lucide-react'
import { Link } from 'react-router-dom'
import { api, getApiErrorMessage } from '../../lib/api'
import { ENTRY_SETUP_LABELS, type ReadyProgress, type ReplayScreen, type ShortlistValidation, type WatchProgress } from '../../lib/contracts'

const screens: Record<ReplayScreen, string> = {
  ready: 'READY shortlist',
  before_risk: 'Before risk check',
  score_only: 'Score-only baseline',
}

const metric = (value: number | null, unit: string) =>
  value == null ? '—' : `${value > 0 ? '+' : ''}${value.toFixed(2)}${unit}`

function WatchTracker({ records, cutoff }: { records: WatchProgress[]; cutoff: string }) {
  const [query, setQuery] = useState('')
  const [changesOnly, setChangesOnly] = useState(false)
  const changed = (item: WatchProgress) => item.previous && (
    item.previous.status !== item.latest.status || item.previous.setup !== item.latest.setup ||
    item.previous.checks.join('\n') !== item.latest.checks.join('\n')
  )
  const shown = records.filter(row => row.symbol.toUpperCase().includes(query.trim().toUpperCase()) &&
    (!changesOnly || changed(row)))
  const ready = records.filter(row => row.first_ready).length
  return (
    <details className="rounded-xl border border-white/10 text-sm">
      <summary className="cursor-pointer px-4 py-3 font-semibold">
        WATCH tracker · {records.length} tracked · {ready} reached READY
      </summary>
      <div className="space-y-3 border-t border-white/10 p-4">
        <p className="text-xs leading-relaxed text-brand-text-dim">
          Each row compares the last two saved scans for that stock. Repeated scans can share a closing price.
          A skipped scan keeps the last recorded status.
        </p>
        <div className="flex flex-wrap items-center gap-4">
          <input type="search" aria-label="Find tracked stock" placeholder="Find ticker" value={query}
            onChange={event => setQuery(event.target.value)}
            className="w-full rounded-lg border border-white/10 bg-brand-bg px-3 py-2 text-sm sm:w-52" />
          <label className="flex items-center gap-2 text-xs">
            <input type="checkbox" checked={changesOnly} onChange={event => setChangesOnly(event.target.checked)} />
            Changes since prior scan
          </label>
        </div>
        <div className="max-h-96 divide-y divide-white/10 overflow-auto">
          {shown.map(({ symbol, first_watch, first_ready, latest, previous, scan_count, quote_count }) => {
            const cleared = previous?.checks.filter(check => !latest.checks.includes(check)) ?? []
            const added = latest.checks.filter(check => !previous?.checks.includes(check))
            const stale = !latest.quote_date || Date.parse(cutoff) - Date.parse(latest.quote_date) > 7 * 86400000
            return (
              <details key={symbol} className="py-3">
                <summary className="cursor-pointer">
                  <span className="ml-1 inline-flex max-w-full flex-wrap items-center gap-x-4 gap-y-1 align-middle">
                    <strong className="font-mono">{symbol}</strong>
                    <span className="text-xs font-semibold text-brand-primary">
                      {previous && previous.status !== latest.status ? `${previous.status} → ` : ''}{latest.status.replaceAll('_', ' ')}
                    </span>
                    <span className="text-xs">{ENTRY_SETUP_LABELS[latest.setup] ?? latest.setup}</span>
                    <span className="text-xs text-brand-text-dim">Scan {latest.scan_date} · Close {latest.quote_date ?? 'unavailable'}</span>
                    {stale && <span className="text-xs text-brand-rose">Refresh quote</span>}
                    {previous?.quote_date && previous.quote_date === latest.quote_date &&
                      <span className="text-xs text-brand-text-dim">Same closing session</span>}
                  </span>
                </summary>
                <div className="mt-3 space-y-2 pl-5 text-xs leading-relaxed text-brand-text-dim">
                  <p>First WATCH {first_watch} · {scan_count} scans · {quote_count} distinct quote dates
                    {first_ready && ` · First READY ${first_ready}`}</p>
                  {previous && <p>Previous scan {previous.scan_date} · {ENTRY_SETUP_LABELS[previous.setup] ?? previous.setup}</p>}
                  {latest.checks.map(check => <p key={check}>
                    <strong className="text-brand-text">{previous && added.includes(check) ? 'New check' : 'Pending'}</strong> · {check}
                  </p>)}
                  {cleared.map(check => <p key={check}>Previous reason removed · {check}</p>)}
                  <Link to={`/stock/${encodeURIComponent(symbol)}`} className="inline-block text-brand-primary hover:underline">
                    Open {symbol} research
                  </Link>
                </div>
              </details>
            )
          })}
          {!shown.length && <p role="status" className="py-3 text-xs text-brand-text-dim">No matching WATCH history.</p>}
        </div>
      </div>
    </details>
  )
}

const closePrice = (value: number | null) => value == null ? '—' :
  value.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

function ReadyMark({ row }: { row: ReadyProgress }) {
  const mark = row.mark
  if (!mark) return null
  const entryDay = mark.as_of === row.entry
  return (
    <div className="my-3 rounded-lg bg-white/5 px-3 py-2 text-xs">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <strong>Since entry · {mark.as_of}</strong>
        {mark.excess_pp != null &&
          <span className={mark.excess_pp < 0 ? 'text-brand-rose' : 'text-brand-text'}>
            Excess {metric(mark.excess_pp, ' pp')}
          </span>}
      </div>
      <div className="mt-2 grid grid-cols-[auto_1fr_auto] gap-x-3 gap-y-1 tabular-nums">
        <span>Stock</span>
        <span>₹{closePrice(mark.stock_entry)}{!entryDay && <> → {closePrice(mark.stock_close)}</>}</span>
        <span>{mark.net_pct != null && `Net ${metric(mark.net_pct, '%')}`}</span>
        <span>Nifty 50</span>
        <span>{closePrice(mark.benchmark_entry)}{!entryDay && <> → {closePrice(mark.benchmark_close)}</>}</span>
        <span>{mark.benchmark_pct != null && metric(mark.benchmark_pct, '%')}</span>
      </div>
      {row.entry_priced && row.benchmark_entry_priced && entryDay &&
        <p className="mt-2 text-brand-text-dim">Entry recorded. Returns begin at the following close.</p>}
      {!entryDay && mark.stock_close == null && <p className="mt-2 text-brand-rose">Missing stock close · {mark.as_of}</p>}
      {!entryDay && mark.benchmark_close == null && <p className="mt-2 text-brand-rose">Missing Nifty 50 close · {mark.as_of}</p>}
    </div>
  )
}

function ReadyTracker({ signals }: { signals: ReadyProgress[] }) {
  return (
    <details className="rounded-xl border border-white/10 text-sm">
      <summary className="cursor-pointer px-4 py-3 font-semibold">
        READY tracker · {signals.length} saved {signals.length === 1 ? 'signal' : 'signals'}
      </summary>
      <div className="max-h-96 space-y-4 overflow-auto px-4 pb-4">
        {signals.map(row => (
          <section key={row.symbol + row.decision} className="border-t border-white/10 pt-3">
            <div className="flex flex-wrap gap-x-4 gap-y-1">
              <strong>{row.symbol}</strong>
              <span>Scan {row.decision}</span>
              <span>{!row.entry ? 'Awaiting next NSE close' : row.entry_priced
                ? `Entry close · ${row.entry}` : `Missing entry close · ${row.entry}`}</span>
              {row.entry && row.benchmark_entry_priced === false &&
                <span className="text-brand-rose">Missing Nifty 50 entry close · {row.entry}</span>}
            </div>
            <ReadyMark row={row} />
            <ul className="mt-2 space-y-1 text-xs text-brand-text-dim">
              {row.windows.map(window => (
                <li key={window.sessions} className="flex flex-wrap gap-x-3 gap-y-1 py-1">
                  <span className="font-mono text-brand-text">{window.elapsed}/{window.sessions} sessions</span>
                  {window.status === 'complete' ? <>
                    <span>Net {metric(window.net_pct, '%')}</span>
                    <span>Nifty 50 {metric(window.benchmark_pct, '%')}</span>
                    <span>Excess {metric(window.excess_pp, ' pp')}</span>
                    {window.loss && <span className="text-brand-rose">Net loss</span>}
                    {window.lagged && <span className="text-brand-rose">Trailed Nifty</span>}
                  </> : <span>{window.status === 'pending' ? 'Pending' : 'Incomplete price match'}</span>}
                  {window.missing_closes > 0 ? <span>{window.missing_closes} missing stock closes</span> :
                    window.drawdown_pct != null && <>
                      <span>Max drawdown {metric(window.drawdown_pct, '%')}</span>
                      <span>{!row.stop_verified ? 'Stop unavailable' : window.stop_breach
                        ? `Closed at or below stop · ${window.stop_breach}` : 'No stop breach'}</span>
                    </>}
                </li>
              ))}
            </ul>
          </section>
        ))}
        <p className="text-xs leading-relaxed text-brand-text-dim">
          Entry uses the next NSE session close. Interim returns use adjusted closes and estimated
          entry and exit costs. Only completed periods contribute to the averages.
          Drawdown measures the largest peak-to-trough
          decline in adjusted closes since entry. A stop breach records a closing observation
          and leaves the fixed exit date intact. Repeat signals may overlap.
        </p>
      </div>
    </details>
  )
}

function ReplayResults({ report }: { report: NonNullable<ShortlistValidation['report']> }) {
  const [screen, setScreen] = useState<ReplayScreen>('ready')
  const rows = report.summary.filter(row => row.screen === screen).sort((a, b) => a.sessions - b.sessions)
  const audit = report.audit
  const hasHistory = rows.some(row => row.complete_dates > 0)
  const paired = report.risk_comparison.filter(item => item.matched_dates > 0 && item.mean_risk_filter_delta_pp != null)

  return (
    <>
      <div className="flex flex-wrap items-center gap-x-6 gap-y-2 text-xs text-brand-text-dim">
        <span>Replay through <strong className="text-brand-text">{report.cutoff}</strong></span>
        <span>{audit.replayed_dates} scan dates replayed</span>
        <span>{audit.aligned_peer_comparisons} peer comparisons</span>
        <span>{audit.WATCH} WATCH signals</span>
        <span>{audit.ready_signals} READY signals</span>
      </div>
      {screen === 'ready' && !!audit.ready_progress?.length &&
        <ReadyTracker signals={audit.ready_progress} />}
      {screen === 'ready' && audit.ready_signals > 0 && audit.ready_progress == null &&
        <p className="text-xs text-brand-text-dim">Replay saved scans to build READY history.</p>}
      {screen === 'ready' && audit.watch_progress == null &&
        <p className="text-xs text-brand-text-dim">Replay saved scans to build WATCH history.</p>}
      {screen === 'ready' && !!audit.watch_progress?.length &&
        <WatchTracker records={audit.watch_progress} cutoff={report.cutoff} />}
      {screen === 'ready' && Object.keys(audit.watch_entries).length > 0 && (
        <div className="flex flex-wrap gap-x-5 gap-y-2 rounded-xl bg-white/5 px-4 py-3 text-xs">
          <span className="font-semibold">WATCH signals awaiting entry</span>
          {Object.entries(audit.watch_entries).map(([setup, count]) => (
            <span className="text-brand-text-dim" key={setup}>
              {ENTRY_SETUP_LABELS[setup] ?? setup} <strong className="ml-1 font-mono text-brand-text">{count}</strong>
            </span>
          ))}
        </div>
      )}
      <div role="group" aria-label="Choose screening rules" className="flex flex-wrap gap-2">
        {(Object.keys(screens) as ReplayScreen[]).map(key => (
          <button key={key} type="button" aria-pressed={key === screen} onClick={() => setScreen(key)}
            className={`rounded-lg border px-3 py-2 text-xs font-semibold ${screen === key
              ? 'border-brand-primary/50 bg-brand-primary/10 text-brand-primary'
              : 'border-white/10 text-brand-text-dim hover:text-brand-text'}`}>
            {screens[key]}
          </button>
        ))}
      </div>
      <p className="text-sm leading-relaxed text-brand-text" role="status">
        {screen === 'score_only' ? report.baseline
          : screen === 'before_risk' ? 'Includes candidates that passed all checks before the stop distance and reward/risk filter.'
            : hasHistory ? 'Each group includes stocks that passed all checks on the scan date.'
              : !audit.live_screen_rows ? 'The archive lacks the inputs needed to reconstruct earlier READY decisions. New scans save these inputs.'
                : !audit.ready_signals ? 'Waiting for the first READY signal with complete historical evidence.'
                  : 'Waiting for a complete holding period with matching stock and benchmark closes.'}
      </p>
      <div className="overflow-x-auto">
        <table className="w-full whitespace-nowrap text-right text-xs tabular-nums">
          <caption className="sr-only">{screens[screen]} returns by holding period</caption>
          <thead className="text-brand-text-dim">
            <tr>{['NSE sessions', 'Complete dates', 'Pending', 'Missing prices', 'Net return', 'Nifty 50', 'Difference'].map((label, i) =>
              <th scope="col" className={`py-2 pr-4 font-medium ${i === 0 ? 'text-left' : ''}`} key={label}>{label}</th>)}</tr>
          </thead>
          <tbody>{rows.map(row => (
            <tr key={row.sessions} className="border-t border-white/10">
              <th scope="row" className="py-3 pr-4 text-left">{row.sessions}</th>
              <td className="pr-4">{row.complete_dates}</td>
              <td className="pr-4">{row.pending_dates}</td>
              <td className="pr-4">{row.incomplete_dates}</td>
              <td className="pr-4">{metric(row.net_pct, '%')}</td>
              <td className="pr-4">{metric(row.benchmark_pct, '%')}</td>
              <td className={`pr-4 font-semibold ${row.excess_pp == null || row.excess_pp === 0 ? '' : row.excess_pp > 0 ? 'text-brand-emerald' : 'text-brand-rose'}`}>
                {metric(row.excess_pp, ' pp')}
              </td>
            </tr>
          ))}</tbody>
        </table>
      </div>
      {screen !== 'score_only' && paired.map(row => (
        <p key={row.sessions} className="text-xs text-brand-text-dim">
          The risk filter changed the {row.sessions}-session average by {metric(row.mean_risk_filter_delta_pp, ' pp')} across {row.matched_dates} matched scan dates.
        </p>
      ))}
      <p className="text-xs leading-relaxed text-brand-text-dim">
        Entry at the next NSE close. Exits use fixed holding periods. Each scan date has equal weight. Holding periods overlap.
        Costs are {report.cost_bps_per_side} basis points per side. Nifty 50 closes through {report.last_benchmark_close ?? '—'}.
        A missing entry or exit price excludes that scan date.
      </p>
      {report.coverage_gaps.length > 0 && <details className="text-xs text-brand-text-dim">
        <summary className="cursor-pointer text-brand-primary">Data gaps ({report.coverage_gaps.length})</summary>
        <ul className="mt-2 list-disc space-y-1 pl-5">{report.coverage_gaps.map(reason => <li key={reason}>{reason}</li>)}</ul>
      </details>}
    </>
  )
}

export function ShortlistEvidence({ lastUpdated }: { lastUpdated: string | null }) {
  const [open, setOpen] = useState(false)
  const [result, setResult] = useState<ShortlistValidation | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [request, setRequest] = useState(0)
  const [running, setRunning] = useState(false)
  const [runError, setRunError] = useState<string | null>(null)
  const id = useId()

  useEffect(() => {
    if (!open) return
    setRunError(null)
    let active = true
    setError(null)
    setResult(null)
    api.getShortlistValidation().then(value => {
      if (active) setResult(value)
    }).catch(err => {
      if (active) setError(getApiErrorMessage(err))
    })
    return () => { active = false }
  }, [open, lastUpdated, request])

  async function rerun() {
    setRunError(null)
    setRunning(true)
    try {
      setResult(await api.replayShortlist())
    } catch (err) {
      setRunError(getApiErrorMessage(err))
    } finally {
      setRunning(false)
    }
  }

  const captures = result?.captures
  return (
    <section className="premium-glass-card mb-6 overflow-hidden text-brand-text" aria-label="Shortlist validation">
      <button type="button" aria-expanded={open} aria-controls={id} onClick={() => setOpen(value => !value)}
        className="flex w-full items-center gap-3 px-5 py-4 text-left text-sm font-semibold hover:bg-white/5">
        <BarChart3 className="h-4 w-4 text-brand-primary" aria-hidden />
        Shortlist performance
        <span className="hidden text-xs font-normal text-brand-text-dim sm:inline">63, 126 and 252 sessions vs Nifty 50</span>
        <ChevronDown className={`ml-auto h-4 w-4 transition-transform ${open ? 'rotate-180' : ''}`} aria-hidden />
      </button>
      <div id={id} hidden={!open} className="space-y-4 border-t border-white/10 p-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-sm text-brand-text-dim">
            {error ? <span role="alert">{error}</span> : !result ? <span role="status">Loading replay…</span>
              : !captures ? 'Live capture counts unavailable'
                : captures.dates === 0 ? 'Waiting for the first versioned shortlist scan.'
                  : `${captures.rows.toLocaleString('en-IN')} records across ${captures.dates} scan ${captures.dates === 1 ? 'date' : 'dates'} · ${captures.with_peers} with saved peers · Latest ${captures.latest}`}
          </span>
          <div className="flex items-center gap-4">
            <button type="button" onClick={rerun} disabled={!result || running}
              className="rounded-lg border border-brand-primary/40 px-3 py-2 text-xs font-semibold text-brand-primary disabled:opacity-50">
              {running ? 'Running replay…' : 'Replay saved scans'}
            </button>
            <button type="button" onClick={() => { setRunError(null); setRequest(value => value + 1) }} disabled={running || (!result && !error)}
            className="inline-flex items-center gap-2 text-xs text-brand-primary disabled:opacity-50">
              <RefreshCcw className="h-3 w-3" aria-hidden />Reload report
            </button>
          </div>
        </div>
        {runError && <p role="alert" className="text-sm text-brand-rose">{runError}</p>}
        {result && result.state !== 'available' && (
          <div className="space-y-2 text-sm text-brand-text-dim" role="status">
            <p>{{
              updated: 'Scan coverage changed since this replay. Run it again to include the latest captures.',
              historical: 'This report covers an earlier date. Automatic replay waits for the next published NSE close.',
              missing: 'Generate the first replay using saved scans and local prices.',
              unreadable: 'The saved replay is incomplete or incompatible. Replay saved scans to regenerate it.',
            }[result.state]}</p>
            <p>To download newer adjusted closes, run this in the application directory.</p>
            <code className="block break-words text-xs text-brand-text">python -m backtest.shortlist_replay --refresh</code>
          </div>
        )}
        {result?.report && <ReplayResults report={result.report} />}
      </div>
    </section>
  )
}
