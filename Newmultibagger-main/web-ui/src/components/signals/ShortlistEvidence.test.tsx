import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '../../lib/api'
import type { ShortlistValidation } from '../../lib/contracts'
import { ShortlistEvidence } from './ShortlistEvidence'

vi.mock('../../lib/api', () => ({
  api: { getShortlistValidation: vi.fn(), replayShortlist: vi.fn() },
  getApiErrorMessage: (err: Error) => err.message,
}))

const data: ShortlistValidation = {
  state: 'available',
  captures: { dates: 0, rows: 0, with_peers: 0, latest: null },
  report: {
    cutoff: '2026-12-28', last_benchmark_close: '2026-12-24', benchmark: '^NSEI',
    baseline: 'Ten highest archived scores.', cost_bps_per_side: 10, coverage_gaps: [],
    audit: { live_screen_rows: 0, replayed_dates: 0, aligned_peer_comparisons: 0, ready_signals: 0, WATCH: 0, watch_entries: {}, watch_progress: [] },
    summary: [
      { screen: 'ready', sessions: 63, signals: 0, complete_dates: 0, pending_dates: 0,
        incomplete_dates: 0, net_pct: null, benchmark_pct: null, excess_pp: null },
      { screen: 'score_only', sessions: 63, signals: 10, complete_dates: 1, pending_dates: 0,
        incomplete_dates: 0, net_pct: -3.88, benchmark_pct: -2.63, excess_pp: -1.25 },
    ],
    risk_comparison: [],
  },
}

const toggle = () => fireEvent.click(screen.getByRole('button', { name: /Shortlist performance/ }))

describe('shortlist validation', () => {
  beforeEach(() => vi.resetAllMocks())

  it('keeps the READY observation pending until the next close and matured horizon', async () => {
    const item = {
      symbol: 'FIRST.NS', decision: '2026-12-28', entry: null, entry_priced: false, stop_verified: true,
      windows: [63, 126, 252].map(sessions => ({
        sessions, elapsed: 0, status: 'pending' as const, missing_closes: 0, drawdown_pct: null,
        stop_breach: null, net_pct: null, benchmark_pct: null, excess_pp: null, loss: null, lagged: null,
      })),
    }
    const unmatched = {
      ...item, symbol: 'SECOND.NS', decision: '2026-12-24', entry: '2026-12-28',
      entry_priced: true, benchmark_entry_priced: false,
    }
    const tracked = {
      ...item, symbol: 'THIRD.NS', decision: '2026-12-22', entry: '2026-12-23',
      entry_priced: true, benchmark_entry_priced: true,
      windows: item.windows.map(window => ({ ...window, elapsed: 2 })),
      mark: {
        as_of: '2026-12-28', stock_entry: 100, stock_close: 105, benchmark_entry: 20000,
        benchmark_close: 20200, net_pct: 4.79, benchmark_pct: 1, excess_pp: 3.79,
      },
    }
    vi.mocked(api.getShortlistValidation).mockResolvedValue({
      ...data, report: { ...data.report!, audit: {
        ...data.report!.audit, ready_signals: 3, ready_progress: [item, unmatched, tracked],
      } },
    })
    render(<ShortlistEvidence lastUpdated={null} />)
    toggle()
    fireEvent.click(await screen.findByText(/READY tracker/))
    expect(screen.getByText('Awaiting next NSE close')).toBeInTheDocument()
    expect(screen.getByText('Missing Nifty 50 entry close · 2026-12-28')).toBeInTheDocument()
    expect(screen.getAllByText('0/63 sessions')).toHaveLength(2)
    expect(screen.getByText('Since entry · 2026-12-28')).toBeInTheDocument()
    expect(screen.getByText('Net +4.79%')).toBeInTheDocument()
    expect(screen.getByText('Excess +3.79 pp')).toBeInTheDocument()
    expect(screen.getByText('2/63 sessions')).toBeInTheDocument()
    expect(screen.queryByText('Net loss')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Score-only baseline' }))
    expect(screen.queryByText('FIRST.NS')).toBeNull()
  })

  it('loads on demand and separates the score baseline from the READY shortlist', async () => {
    vi.mocked(api.getShortlistValidation).mockResolvedValue(data)
    render(<ShortlistEvidence lastUpdated={null} />)
    expect(api.getShortlistValidation).not.toHaveBeenCalled()
    toggle()
    expect(await screen.findByText(/earlier READY/)).toBeInTheDocument()
    expect(screen.getAllByText('—')).toHaveLength(3)
    expect(screen.queryByText('-3.88%')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Score-only baseline' }))
    expect(screen.getByText('-3.88%')).toBeInTheDocument()
    expect(screen.getByText('-1.25 pp')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'READY shortlist' }))
    expect(screen.queryByText('-1.25 pp')).toBeNull()
  })

  it('compares WATCH scans, keeps stale quotes visible and filters to changes', async () => {
    const quote = '2026-12-18'
    const prior = { status: 'WATCH' as const, scan_date: '2026-12-21', quote_date: quote,
      setup: 'WAIT_FOR_VOLUME', checks: ['Volume below 1.5×'] }
    const stock = { symbol: 'ONE.NS', first_watch: prior.scan_date, first_ready: null, previous: prior,
      latest: { ...prior, scan_date: '2026-12-22' }, scan_count: 2, quote_count: 1 }
    vi.mocked(api.getShortlistValidation).mockResolvedValue({
      ...data, report: { ...data.report!, audit: { ...data.report!.audit, live_screen_rows: 4,
        watch_progress: [stock, { ...stock, symbol: 'TWO.NS', first_ready: '2026-12-22',
          latest: { ...stock.latest, quote_date: '2026-12-22', status: 'READY', setup: 'CONFIRMED_BREAKOUT', checks: [] },
          quote_count: 2 }] } },
    })
    render(<MemoryRouter><ShortlistEvidence lastUpdated={null} /></MemoryRouter>)
    toggle()
    fireEvent.click(await screen.findByText(/WATCH tracker/))
    expect(screen.getByText('Same closing session')).toBeInTheDocument()
    expect(screen.getByText('Refresh quote')).toBeInTheDocument()
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'one' } })
    expect(screen.queryByText('TWO.NS')).toBeNull()
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: '' } })
    fireEvent.click(screen.getByRole('checkbox'))
    expect(screen.queryByText('ONE.NS')).toBeNull()
    fireEvent.click(screen.getByText('TWO.NS'))
    expect(screen.getByText(/Previous reason removed/)).toHaveTextContent('Volume below 1.5×')
    expect(screen.getByRole('link')).toHaveAttribute('href', '/stock/TWO.NS')
  })

  it('shows new scan evidence independently of saved returns', async () => {
    vi.mocked(api.getShortlistValidation).mockResolvedValue({
      ...data, state: 'updated', captures: { dates: 2, rows: 20, with_peers: 2, latest: '2026-12-28' },
    })
    render(<ShortlistEvidence lastUpdated={null} />)
    toggle()
    expect(await screen.findByText(/20 records/)).toBeInTheDocument()
    expect(screen.getByText(/Scan coverage changed/)).toBeInTheDocument()
  })

  it('replays on an explicit click and replaces the outdated report', async () => {
    vi.mocked(api.getShortlistValidation).mockResolvedValue({ ...data, state: 'updated' })
    vi.mocked(api.replayShortlist).mockResolvedValue({
      ...data,
      report: {
        ...data.report!,
        audit: { ...data.report!.audit, live_screen_rows: 4, WATCH: 4, watch_entries: { WAIT_FOR_VOLUME: 4 } },
      },
    })
    render(<ShortlistEvidence lastUpdated={null} />)
    toggle()
    await screen.findByText(/Scan coverage changed/)
    expect(api.replayShortlist).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Replay saved scans' }))
    await waitFor(() => expect(screen.queryByText(/Scan coverage changed/)).toBeNull())
    expect(api.replayShortlist).toHaveBeenCalledTimes(1)
    expect(screen.getByText('4 WATCH signals')).toBeInTheDocument()
    expect(screen.getByText(/Wait for volume/)).toBeInTheDocument()
  })

  it('recovers from a failed request and shows missing report instructions', async () => {
    vi.mocked(api.getShortlistValidation).mockRejectedValueOnce(new Error('Offline'))
      .mockResolvedValueOnce({ state: 'missing', captures: null, report: null })
    render(<ShortlistEvidence lastUpdated={null} />)
    toggle()
    expect(await screen.findByRole('alert')).toHaveTextContent('Offline')
    fireEvent.click(screen.getByRole('button', { name: 'Reload report' }))
    expect(await screen.findByText(/Generate the first replay/)).toBeInTheDocument()
    expect(screen.queryByRole('table')).toBeNull()
  })
})
