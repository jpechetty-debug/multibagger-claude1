import {
  Suspense,
  lazy,
  startTransition,
  useCallback,
  useDeferredValue,
  useEffect,
  useRef,
  useState,
} from 'react'
import { Header } from './components/layout/Header'
import { Routes, Route } from 'react-router-dom'
import type { ShortlistFilter } from './components/signals/ShortlistFilters'
import { SignalGrid } from './components/signals/SignalGrid'
import { ScreenerGrid } from './components/signals/ScreenerGrid'
import { SwingTradeGrid } from './components/signals/SwingTradeGrid'
import { StrategyIntelligence } from './components/signals/StrategyIntelligence'
import ResearchDashboard from './components/research/ResearchDashboard'
import { FloorDock } from './components/layout/FloorDock'
import { api, getApiErrorMessage } from './lib/api'
import type { MarketRegimeData, SignalData } from './lib/contracts'

const StockDetail = lazy(() =>
  import('./pages/StockDetail').then((module) => ({ default: module.StockDetail })),
)

const WatchlistPage = lazy(() =>
  import('./pages/Watchlist').then((module) => ({ default: module.Watchlist })),
)

const ScoreReportPage = lazy(() =>
  import('./pages/ScoreReport').then((module) => ({ default: module.ScoreReport })),
)

function RouteFallback() {
  return (
    <div className="flex min-h-[60vh] items-center justify-center p-8 font-mono text-xs font-bold uppercase tracking-widest text-brand-primary">
      Loading terminal node...
    </div>
  )
}

export default function App() {
  const [activeTab, setActiveTab] = useState('Signals')
  const [signals, setSignals] = useState<SignalData[]>([])
  const [regime, setRegime] = useState<MarketRegimeData | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [regimeError, setRegimeError] = useState<string | null>(null)
  const requestSequence = useRef(0)
  const hasStockData = useRef(false)
  const [searchTerm, setSearchTerm] = useState('')
  const [lastUpdated, setLastUpdated] = useState<string | null>(null)
  const [highReliabilityOnly, setHighReliabilityOnly] = useState(false)
  const [selectedStatus, setSelectedStatus] = useState<ShortlistFilter | null>(null)

  const deferredSearchTerm = useDeferredValue(searchTerm)
  const normalizedSearchTerm = deferredSearchTerm.trim().toLowerCase()

  const loadData = useCallback(async (mode: 'initial' | 'refresh' = 'refresh') => {
    const requestId = ++requestSequence.current
    const isCurrent = () => requestId === requestSequence.current
    if (mode === 'initial' && !hasStockData.current) {
      setLoading(true)
    } else {
      setRefreshing(true)
    }

    const stockRequest = api.getStocks().then((stockData) => {
      if (!isCurrent()) return
      hasStockData.current = true
      startTransition(() => {
        setSignals(stockData)
        setErrorMessage(null)
        setLastUpdated(new Date().toISOString())
      })
    }).catch((error) => {
      if (isCurrent()) setErrorMessage(getApiErrorMessage(error))
    }).finally(() => {
      if (isCurrent()) {
        setLoading(false)
        setRefreshing(false)
      }
    })

    const regimeRequest = api.getRegime().then((regimeData) => {
      if (!isCurrent()) return
      setRegime(previous =>
        regimeData.stale && !regimeData.timestamp && !regimeData.isForced && previous
          ? previous
          : regimeData
      )
      setRegimeError(regimeData.error || (regimeData.stale ? 'Regime data is stale' : null))
    }).catch((error) => {
      if (isCurrent()) setRegimeError(getApiErrorMessage(error))
    })

    await Promise.allSettled([stockRequest, regimeRequest])
  }, [])

  useEffect(() => {
    void loadData('initial')
    const interval = setInterval(() => {
      void loadData('refresh')
    }, 30000)

    return () => {
      ++requestSequence.current
      clearInterval(interval)
    }
  }, [loadData])

  // Honor the server's whole-universe momentum-growth ranking.
  const TOP_N = 150
  const top150 = [...signals]
    .sort((a, b) => (a.pickRank ?? Infinity) - (b.pickRank ?? Infinity) || b.score - a.score)
    .slice(0, TOP_N)

  const matches = top150.filter((signal) => {
    const matchesSearch = normalizedSearchTerm
      ? signal.symbol.toLowerCase().includes(normalizedSearchTerm) ||
        signal.name.toLowerCase().includes(normalizedSearchTerm) ||
        signal.sector.toLowerCase().includes(normalizedSearchTerm)
      : true

    const matchesReliability = highReliabilityOnly ? signal.dataQuality >= 90 && signal.freshnessStatus === 'FRESH' : true

    return matchesSearch && matchesReliability
  })
  const counts = {
    READY: matches.filter(signal => signal.pickStatus === 'READY').length,
    WATCH: matches.filter(signal => signal.pickStatus === 'WATCH').length,
    ALL: matches.length,
  }
  const selected = selectedStatus ?? (counts.READY ? 'READY' : counts.WATCH ? 'WATCH' : 'ALL')
  const filteredSignals = selected === 'ALL' ? matches : matches.filter(signal => signal.pickStatus === selected)
  const shortlist = { selected, counts, onSelect: setSelectedStatus }

  return (
    <div className="min-h-screen bg-brand-bg text-brand-text font-sans selection:bg-brand-primary/30 selection:text-brand-primary grainy">
      {regime?.regime === 'BLACK' && (
        <div className="hazard-pattern border-b-2 border-brand-rose p-2 text-center text-[10px] font-black uppercase tracking-[0.2em] text-brand-rose animate-pulse">
          {regimeError || regime.stale ? 'Last reported critical volatility' : 'CRITICAL VOLATILITY: Market halted by Risk Governor'} (VIX {regime.vix})
        </div>
      )}

      <Header
        regime={regime?.regime}
        acceleration={regime?.momentumAccel ?? 0}
        isForced={regime?.isForced ?? false}
        isStale={Boolean(regime?.stale || regimeError)}
        lastUpdated={regime?.timestamp || null}
        error={regimeError}
      />

      <Routes>
        <Route path="/" element={
          <>
            {activeTab === 'Signals' && (
              <SignalGrid
                signals={filteredSignals}
                totalSignalCount={top150.length}
                searchTerm={searchTerm}
                loading={loading}
                isRefreshing={refreshing}
                error={errorMessage}
                lastUpdated={lastUpdated}
                onRetry={() => void loadData('initial')}
                onSearch={setSearchTerm}
                highReliabilityOnly={highReliabilityOnly}
                onToggleReliability={setHighReliabilityOnly}
                shortlist={shortlist}
              />
            )}
            {activeTab === 'Screener' && (
              <ScreenerGrid
                signals={filteredSignals}
                totalSignalCount={top150.length}
                searchTerm={searchTerm}
                loading={loading}
                isRefreshing={refreshing}
                error={errorMessage}
                lastUpdated={lastUpdated}
                onRetry={() => void loadData('initial')}
                onSearch={setSearchTerm}
                highReliabilityOnly={highReliabilityOnly}
                onToggleReliability={setHighReliabilityOnly}
                shortlist={shortlist}
              />
            )}
            {activeTab === 'Swing Trades' && (
              <>
                <StrategyIntelligence />
                <SwingTradeGrid />
              </>
            )}
            {activeTab === 'Research' && (
              <ResearchDashboard />
            )}
            <FloorDock
              activeTab={activeTab}
              onTabChange={setActiveTab}
            />
          </>
        } />
        <Route
          path="/stock/:symbol"
          element={
            <Suspense fallback={<RouteFallback />}>
              <StockDetail />
            </Suspense>
          }
        />
        <Route
          path="/watchlist"
          element={
            <Suspense fallback={<RouteFallback />}>
              <WatchlistPage />
            </Suspense>
          }
        />
        <Route
          path="/score-report"
          element={
            <Suspense fallback={<RouteFallback />}>
              <ScoreReportPage />
            </Suspense>
          }
        />
      </Routes>

      <div className="fixed top-[20%] -left-16 w-64 h-64 bg-brand-primary/10 rounded-full blur-[120px] pointer-events-none" />
      <div className="fixed bottom-0 -right-16 w-96 h-96 bg-brand-secondary/10 rounded-full blur-[150px] pointer-events-none" />
    </div>
  )
}
