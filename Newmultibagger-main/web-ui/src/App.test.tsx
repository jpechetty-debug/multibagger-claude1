import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { describe, expect, it, beforeEach, vi } from 'vitest'

import App from './App'
import { api } from './lib/api'
import type { MarketRegimeData, SignalData } from './lib/contracts'

vi.mock('./components/metrics/Heartbeat', () => ({
  Heartbeat: () => <div data-testid="heartbeat-card">Heartbeat</div>,
}))

vi.mock('./lib/api', () => {
  const api = {
    getStocks: vi.fn(),
    getRegime: vi.fn(),
    getHealth: vi.fn(),
    getReport: vi.fn(),
    getDataFreshness: vi.fn(),
  }

  return {
    api,
    ApiError: class ApiError extends Error {
      status: number

      constructor(message: string, status: number) {
        super(message)
        this.status = status
      }
    },
    getApiErrorMessage: (error: unknown) =>
      error instanceof Error && error.message
        ? error.message
        : 'Unable to reach the Sovereign backend.',
  }
})

const sampleRegime: MarketRegimeData = {
  regime: 'BULLISH',
  vix: 13.2,
  vixThreshold: 18,
  momentumAccel: 1.25,
  votes: { trend: 'up' },
  isForced: false,
  details: { source: 'model' },
  timestamp: '2026-04-03T10:00:00Z',
  stale: false,
}

const sampleSignals: SignalData[] = [
  {
    symbol: 'INFY.NS',
    name: 'Infosys',
    price: 1450.5,
    changePct: 8.4,
    score: 92,
    action: 'BUY',
    sector: 'Technology',
    convictionScore: 77,
    asOfDate: '2026-04-02',
    raw: { symbol: 'INFY.NS' },
    dataQuality: 95,
    dataQualityFlags: '',
    freshnessStatus: 'FRESH',
    freshnessAgeDays: 1,
    freshnessReason: 'Within BUY window',
    buyEligible: true,
  },
  {
    symbol: 'HDFCBANK.NS',
    name: 'HDFC Bank',
    price: 1682.1,
    changePct: 2.6,
    score: 84,
    action: 'WATCH',
    sector: 'Financials',
    convictionScore: 64,
    asOfDate: '2026-04-02',
    raw: { symbol: 'HDFCBANK.NS' },
    dataQuality: 98,
    dataQualityFlags: '',
    freshnessStatus: 'FRESH',
    freshnessAgeDays: 1,
    freshnessReason: 'Within BUY window',
    buyEligible: true,
  },
]

function renderApp() {
  return render(
    <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <App />
    </MemoryRouter>,
  )
}

describe('App', () => {
  const getStocksMock = vi.mocked(api.getStocks)
  const getRegimeMock = vi.mocked(api.getRegime)
  const getHealthMock = vi.mocked(api.getHealth)
  const getDataFreshnessMock = vi.mocked(api.getDataFreshness)

  beforeEach(() => {
    getStocksMock.mockReset()
    getRegimeMock.mockReset()
    getHealthMock.mockReset()
    getDataFreshnessMock.mockReset()
    getHealthMock.mockResolvedValue({
      status: 'ok',
      timestamp: '2026-04-03T10:00:00Z',
      latency_reference: 'stubbed',
    })
    getDataFreshnessMock.mockResolvedValue({
      status: 'FRESH',
      latest_as_of_date: '2026-04-03',
      age_days: 0,
      source: 'test',
      data_quality: 98,
      scheduled_refresh: {
        status: 'recent',
        age_hours: 1,
      },
      universe_counts: {
        fresh: 2,
        stale: 0,
        expired: 0,
        incomplete: 0,
        total: 2,
      },
    })
  })

  it('renders live signal data and regime metadata after a successful load', async () => {
    getStocksMock.mockResolvedValue(sampleSignals)
    getRegimeMock.mockResolvedValue(sampleRegime)

    renderApp()

    expect(await screen.findByText('Infosys')).toBeInTheDocument()
    expect(screen.getByText('HDFC Bank')).toBeInTheDocument()
    expect(screen.getByText('BULLISH')).toBeInTheDocument()
    expect(screen.getByText('Showing 2/2 signals')).toBeInTheDocument()
    expect(screen.queryByText('Retry sync')).not.toBeInTheDocument()
  })

  it('defaults to the server shortlist and lets the user review the broader feed', async () => {
    getStocksMock.mockResolvedValue([
      { ...sampleSignals[0], pickStatus: 'OUTSIDE_SCREEN', pickRank: 2, score: 99 },
      { ...sampleSignals[1], pickStatus: 'WATCH', pickRank: 1, pickScore: 77, pickReasons: ['Quote date unavailable'] },
    ])
    getRegimeMock.mockResolvedValue(sampleRegime)
    renderApp()

    expect(await screen.findByText('HDFC Bank')).toBeInTheDocument()
    expect(screen.queryByText('Infosys')).not.toBeInTheDocument()
    expect(screen.getByText('Quote date unavailable')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Show all ranked stocks' }))
    const infosys = await screen.findByText('Infosys')
    expect(screen.getByText('HDFC Bank').compareDocumentPosition(infosys) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('shows an error banner and recovers after retrying', async () => {
    getStocksMock
      .mockRejectedValueOnce(new Error('Backend offline'))
      .mockResolvedValueOnce(sampleSignals)
    getRegimeMock.mockResolvedValue(sampleRegime)

    renderApp()

    expect(await screen.findByText('Backend offline')).toBeInTheDocument()

    fireEvent.click(screen.getAllByRole('button', { name: /retry sync/i })[0])

    expect(await screen.findByText('Infosys')).toBeInTheDocument()
    await waitFor(() => {
      expect(screen.queryByText('Backend offline')).not.toBeInTheDocument()
    })
  })

  it('shows stock data even when the market-regime request fails', async () => {
    getStocksMock.mockResolvedValue(sampleSignals)
    getRegimeMock.mockRejectedValue(new Error('Regime service unreachable'))
    renderApp()
    expect(await screen.findByText('Infosys')).toBeInTheDocument()
    expect(screen.getByText(/Regime unavailable or stale.*Regime service unreachable/i)).toBeInTheDocument()
    expect(screen.getByText('UNKNOWN')).toBeInTheDocument()
    expect(screen.getByText('Sync pending')).toBeInTheDocument()
    expect(screen.getByText('Showing 2/2 signals')).toBeInTheDocument()
  })

  it('renders stock signals before a slow regime request settles', async () => {
    let resolveRegime!: (regime: MarketRegimeData) => void
    getStocksMock.mockResolvedValue(sampleSignals)
    getRegimeMock.mockReturnValue(new Promise(resolve => { resolveRegime = resolve }))
    renderApp()
    expect(await screen.findByText('Infosys')).toBeInTheDocument()
    expect(screen.getByText('Sync pending')).toBeInTheDocument()
    await act(async () => { resolveRegime(sampleRegime) })
    expect(screen.getByText('BULLISH')).toBeInTheDocument()
  })

  it('keeps the last successful signals and regime when a retry only partially succeeds', async () => {
    getStocksMock.mockResolvedValueOnce(sampleSignals).mockRejectedValueOnce(new Error('Stock refresh failed'))
    getRegimeMock.mockRejectedValueOnce(new Error('Regime failed')).mockResolvedValueOnce(sampleRegime)
    renderApp()
    expect(await screen.findByText('Infosys')).toBeInTheDocument()
    // A regime error does not create a stock retry banner. Use the screener's refresh button.
    fireEvent.click(screen.getByRole('button', { name: 'Screener' }))
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    expect(await screen.findByText('Stock refresh failed')).toBeInTheDocument()
    expect(screen.getByText('BULLISH')).toBeInTheDocument()
    expect(screen.getByText('Infosys')).toBeInTheDocument()
    expect(screen.queryByText(/Regime unavailable or stale/)).not.toBeInTheDocument()
  })

  it('preserves a known regime when the backend returns a stale response without a timestamp', async () => {
    getStocksMock.mockResolvedValue(sampleSignals)
    getRegimeMock.mockResolvedValueOnce(sampleRegime).mockResolvedValueOnce({
      ...sampleRegime, regime: 'UNKNOWN', timestamp: '', stale: true, error: 'Provider unavailable',
    })
    renderApp()
    expect(await screen.findByText('BULLISH')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Screener' }))
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    expect(await screen.findByText(/Regime unavailable or stale.*Provider unavailable/)).toBeInTheDocument()
    expect(screen.getByText('BULLISH')).toBeInTheDocument()
    expect(screen.getByText('Infosys')).toBeInTheDocument()
  })

  it('filters the signal grid and shows the empty-search state', async () => {
    getStocksMock.mockResolvedValue(sampleSignals)
    getRegimeMock.mockResolvedValue(sampleRegime)

    renderApp()

    expect(await screen.findByText('Infosys')).toBeInTheDocument()

    fireEvent.change(screen.getByLabelText('Filter signal grid'), {
      target: { value: 'energy' },
    })

    expect(await screen.findByText('No matches for "energy"')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /clear/i }))

    await waitFor(() => {
      expect(screen.queryByText('No matches for "energy"')).not.toBeInTheDocument()
    })
    expect(screen.getByText('HDFC Bank')).toBeInTheDocument()
  })
})
