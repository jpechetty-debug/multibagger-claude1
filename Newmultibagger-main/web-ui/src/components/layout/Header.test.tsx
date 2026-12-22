import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { Header } from './Header'
import { api } from '../../lib/api'
import type { ScanJob } from '../../lib/contracts'

vi.mock('../metrics/DataFreshnessBadge', () => ({ DataFreshnessBadge: () => null }))
vi.mock('../../lib/useWatchlist', () => ({ useWatchlist: () => ({ count: 0 }) }))
vi.mock('../../lib/api', () => ({
  api: { triggerRescan: vi.fn(), getScanStatus: vi.fn() },
  ApiError: class extends Error { status = 500 },
}))

const queuedResponse = {
  status: 'accepted', message: 'Rescan initiated', task_id: 'scan-1',
  job_status: 'queued' as const, mode: 'asyncio' as const, status_url: '/api/scan/scan-1',
}

function job(status: ScanJob['status'], processed: number, succeeded: number): ScanJob {
  return {
    task_id: 'scan-1', status, error: null, result: null,
    progress: { total: 3, processed, succeeded, failed: processed - succeeded, sample_failures: [] },
  }
}

describe('Header scan job tracking', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    sessionStorage.clear()
  })

  it('keeps scanning active until the tracked job reaches a terminal state', async () => {
    vi.mocked(api.triggerRescan).mockResolvedValue(queuedResponse)
    vi.mocked(api.getScanStatus)
      .mockResolvedValueOnce(job('running', 1, 1))
      .mockResolvedValueOnce(job('partial', 3, 2))
    render(<MemoryRouter><Header /></MemoryRouter>)
    const button = screen.getByRole('button', { name: 'Rescan Universe' })
    fireEvent.click(button)
    expect(await screen.findByText('Scanning 1/3')).toBeInTheDocument()
    expect(button).toBeDisabled()
    expect(sessionStorage.getItem('sovereign.scanJobId')).toBe('scan-1')
    expect(await screen.findByText('Partial scan · 2/3', {}, { timeout: 5000 })).toBeInTheDocument()
    await waitFor(() => expect(button).toBeEnabled())
    expect(sessionStorage.getItem('sovereign.scanJobId')).toBeNull()
    expect(api.getScanStatus).toHaveBeenCalledWith('scan-1')
  })

  it('displays a submission error and allows another attempt', async () => {
    vi.mocked(api.triggerRescan).mockRejectedValue(new Error('Local task consumer is unavailable'))
    render(<MemoryRouter><Header /></MemoryRouter>)
    const button = screen.getByRole('button', { name: 'Rescan Universe' })
    fireEvent.click(button)
    expect(await screen.findByText('Local task consumer is unavailable')).toBeInTheDocument()
    expect(button).toBeEnabled()
    expect(api.getScanStatus).not.toHaveBeenCalled()
  })
})
