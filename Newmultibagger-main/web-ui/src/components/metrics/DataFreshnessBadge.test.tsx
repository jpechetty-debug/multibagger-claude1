import { act, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { DataFreshnessResponse } from '../../lib/contracts'
import { api } from '../../lib/api'
import { DataFreshnessBadge } from './DataFreshnessBadge'

vi.mock('../../lib/api', () => ({
  api: { getDataFreshness: vi.fn() },
}))

const response: DataFreshnessResponse = {
  status: 'EXPIRED',
  latest_as_of_date: '2026-11-11',
  age_days: 100,
  source: 'multibaggers',
  data_quality: 22.5,
  scheduled_refresh: { status: 'partial', job_progress: { total: 1358, processed: 1358, succeeded: 1168, failed: 190 } },
  universe_counts: {
    fresh: 0, stale: 0, expired: 305, incomplete: 1053,
    total: 1358, observed: 984, missing: 374, buy_eligible: 0,
  },
  alert_message: 'Active universe coverage degraded',
  buy_block_age_days: 90,
  fresh_max_days: 60,
  stale_max_days: 90,
  available: true,
}

describe('DataFreshnessBadge', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.mocked(api.getDataFreshness).mockReset()
  })
  afterEach(() => vi.useRealTimers())

  it('shows automatic repair progress separately from the full scan', async () => {
    const sample = { ...response, scheduled_refresh: { ...response.scheduled_refresh, automatic: {
      enabled: true, interval_minutes: 15, batch_size: 24, total: 24, processed: 12, failed: 4, status: 'running',
    } } }
    vi.mocked(api.getDataFreshness).mockResolvedValueOnce(sample).mockResolvedValueOnce({
      ...sample, scheduled_refresh: { ...sample.scheduled_refresh,
        automatic: { ...sample.scheduled_refresh.automatic, status: 'partial', processed: 24, saved: 10, failed: 14 } },
    })
    render(<DataFreshnessBadge />)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    fireEvent.focus(screen.getByRole('status'))
    expect(screen.getByText(/Every 15 min/)).toBeInTheDocument()
    expect(screen.getByText(/12\/24 checked/)).toBeInTheDocument()
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
    expect(screen.getByText(/10 saved.*14 unresolved/)).toBeInTheDocument()
    expect(screen.getByText(/1168\/1358 successful/)).toBeInTheDocument()
  })

  it('marks a failed refresh unavailable, retains the prior coverage, and recovers', async () => {
    vi.mocked(api.getDataFreshness)
      .mockResolvedValueOnce(response)
      .mockRejectedValueOnce(new Error('Offline'))
      .mockResolvedValueOnce({ ...response, status: 'FRESH', age_days: 1 })
    render(<DataFreshnessBadge />)
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(screen.getByRole('status')).toHaveTextContent('EXPIRED')
    expect(screen.getByRole('status')).toHaveTextContent('[100D]')
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
    expect(screen.getByRole('status')).toHaveTextContent('Freshness unavailable')
    expect(screen.getByRole('status')).not.toHaveTextContent('[100D]')
    fireEvent.focus(screen.getByRole('status'))
    expect(screen.getByText('Active universe coverage degraded')).toBeInTheDocument()
    expect(screen.getByText(/1168\/1358 successful.*190 failed/)).toBeInTheDocument()
    expect(screen.getByText(/Quarterly freshness: fresh ≤60 days/)).toBeInTheDocument()
    expect(screen.getByText(/0 pass the freshness and price history checks/)).toBeInTheDocument()
    expect(screen.getByText(/Last successful freshness check/)).toBeInTheDocument()
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
    expect(screen.getByRole('status')).toHaveTextContent('FRESH')
    expect(screen.getByRole('status')).toHaveTextContent('[1D]')
  })
})
