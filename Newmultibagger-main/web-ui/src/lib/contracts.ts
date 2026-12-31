export type SignalAction = 'BUY' | 'WATCH' | 'REJECT' | 'DISQUALIFIED'
export type FreshnessStatus = 'FRESH' | 'STALE' | 'EXPIRED' | 'UNKNOWN'
export type PickStatus = 'READY' | 'WATCH' | 'OUTSIDE_SCREEN'
export const PICK_CHECKS = {
  screen: 'Screen evidence',
  earnings: 'Earnings',
  entry: 'Entry setup',
  leadership: 'Leadership',
  risk: 'Risk',
}

export function pendingChecks(stock: { remaining_checks?: string[] | null }) {
  return (stock.remaining_checks ?? []).map(key => PICK_CHECKS[key as keyof typeof PICK_CHECKS] ?? key).join(' · ')
}
export const ENTRY_SETUP_LABELS: Record<string, string> = {
  CONFIRMED_BREAKOUT: 'Confirmed breakout',
  CONFIRMED_PULLBACK: 'Confirmed pullback',
  WAIT_FOR_PULLBACK: 'Wait for pullback',
  WAIT_FOR_VOLUME: 'Wait for volume',
  WAIT_FOR_TREND: 'Wait for trend',
  WAIT_FOR_CONFIRMATION: 'Wait for confirmation',
  WAIT_FOR_SETUP: 'Wait for setup',
  DATA_INCOMPLETE: 'Entry data incomplete',
}

export interface BackendRegimeStatusResponse {
  regime: string
  vix: number
  vix_threshold: number
  momentum_accel: number
  votes: Record<string, unknown>
  is_forced: boolean
  details: Record<string, unknown>
  timestamp: string | null
  stale?: boolean
  error?: string | null
}

export interface BackendStockRecord {
  Symbol?: string
  symbol?: string
  name?: string | null
  company_name?: string | null
  Price?: number | null
  price?: number | null
  Score?: number | null
  score?: number | null
  Sector?: string | null
  sector?: string | null
  Rating?: string | null
  rating?: string | null
  Ret_1M?: number | null
  ret_1m?: number | null
  Conviction_Score?: number | null
  conviction_score?: number | null
  As_Of_Date?: string | null
  as_of_date?: string | null
  signal_action?: SignalAction | null
  freshness_status?: FreshnessStatus | null
  freshness_source_date?: string | null
  freshness_age_days?: number | null
  freshness_reason?: string | null
  buy_eligible?: boolean | null
  pick_status?: PickStatus | null
  pick_rank?: number | null
  pick_score?: number | null
  pick_reasons?: string[] | null
  pick_evidence_ok?: boolean | null
  remaining_checks?: string[] | null
  last_price_date?: string | null
  price_history_source?: string | null
  avg_volume_10d?: number | null
  history_bars_1y?: number | null
  pledge_pct?: number | null
  pledge_report_date?: string | null
  pledge_published_date?: string | null
  pledge_source?: string | null
  quarter_end?: string | null
  quarterly_as_of_date?: string | null
  quarterly_date_estimated?: boolean | null
  quarterly_source?: string | null
  quarterly_growth_score?: number | null
  quarterly_sales_yoy?: number | null
  earnings_velocity_yoy?: number | null
  quarterly_sales_acceleration?: number | null
  quarterly_pat_acceleration?: number | null
  quarterly_operating_margin_delta?: number | null
  quarterly_net_margin_delta?: number | null
  entry_setup?: string | null
  entry_score?: number | null
  leadership_date?: string | null
  sector_peer_count?: number | null
  market_sample_size?: number | null
  sector_rs_percentile?: number | null
  market_rs_percentile?: number | null
  sector_excess_3m_pp?: number | null
  sector_excess_6m_pp?: number | null
  leadership_score?: number | null
  leadership_ok?: boolean | null
  prior_low_20d?: number | null
  setup_stop?: number | null
  setup_downside_pct?: number | null
  breakout_scenario?: number | null
  setup_reward_risk?: number | null
  setup_risk_ok?: boolean | null
  entry_breakout_distance_pct?: number | null
  entry_extension_20d_pct?: number | null
  entry_extension_50d_pct?: number | null
  sma_20?: number | null
  sma_50?: number | null
  sma_200?: number | null
  sma_50_change_20d?: number | null
  prior_high_20d?: number | null
  prior_low_5d?: number | null
  volume_ratio_20d?: number | null
  previous_close?: number | null
  [key: string]: unknown
}

export interface HealthResponse {
  status: string
  timestamp: string
  latency_reference: string
}

export interface MarkdownReportResponse {
  content: string
}

export interface HistoryPoint {
  date: string
  score: number
  price: number
}

export interface ThesisResponse {
  thesis: string
}

export interface ValuationData {
  margin_of_safety: number
  intrinsic_value: number | null
  components: {
    dcf: number | null
    graham: number | null
    epv: number | null
  }
}

export interface MarketRegimeData {
  regime: string
  vix: number
  vixThreshold: number
  momentumAccel: number
  votes: Record<string, unknown>
  isForced: boolean
  details: Record<string, unknown>
  timestamp: string
  stale: boolean
  error?: string | null
}

export interface SignalData {
  symbol: string
  name: string
  price: number
  changePct: number
  score: number
  action: SignalAction
  sector: string
  convictionScore: number
  asOfDate: string | null
  dataQuality: number
  dataQualityFlags: string
  freshnessStatus: FreshnessStatus
  freshnessAgeDays: number | null
  freshnessReason: string
  buyEligible: boolean
  pickStatus?: PickStatus | null
  pickRank?: number | null
  pickScore?: number | null
  pickReasons?: string[]
  raw: BackendStockRecord
}

export interface QuarterlyData {
  quarter: string
  date: string
  revenue: number
  profit: number
  ebitda: number
  margin: number
  ebitda_margin: number
  eps: number | null
  book_value: number | null
  revenue_growth_qoq: number | null
  profit_growth_qoq: number | null
  revenue_growth_yoy: number | null
  profit_growth_yoy: number | null
}

export interface QuarterlyTrend {
  revenue_trend: 'GROWING' | 'DECLINING' | 'FLAT' | 'INSUFFICIENT_DATA'
  profit_trend: 'GROWING' | 'DECLINING' | 'FLAT' | 'INSUFFICIENT_DATA'
  margin_trend: 'EXPANDING' | 'CONTRACTING' | 'STABLE' | 'INSUFFICIENT_DATA'
  consistency: 'HIGH' | 'MEDIUM' | 'LOW' | 'UNKNOWN'
  avg_revenue_growth: number
  avg_profit_growth: number
  avg_margin: number
  quarters_with_growth: number
  total_quarters: number
}

export interface QuarterlyAlert {
  type: 'WARNING' | 'POSITIVE' | 'ERROR'
  message: string
  severity: 'HIGH' | 'MEDIUM' | 'LOW'
}

export interface QuarterlyTimeline {
  symbol: string
  company_name: string
  quarters: QuarterlyData[]
  trends: QuarterlyTrend
  alerts: QuarterlyAlert[]
  timestamp: string
}

export interface DataFreshnessResponse {
  status: FreshnessStatus
  latest_as_of_date: string | null
  age_days: number | null
  source: string
  data_quality: number
  universe_version?: string
  alert_message?: string | null
  buy_block_age_days?: number
  fresh_max_days?: number
  stale_max_days?: number
  available?: boolean
  scheduled_refresh: {
    status: string
    last_scan?: string | null
    age_hours?: number
    next_expected?: string
    job_status?: string
    job_timestamp?: string
    automatic?: {
      enabled: boolean
      interval_minutes?: number
      batch_size?: number
      status?: string
      total?: number | null
      processed?: number
      saved?: number
      failed?: number
      started_at?: string
    }
    job_progress?: {
      total: number | null
      processed: number
      succeeded: number
      failed: number
    }
  }
  universe_counts: {
    fresh: number
    stale: number
    expired: number
    incomplete: number
    total: number
    observed?: number
    missing?: number | null
    buy_eligible?: number
  }
}

export interface ProviderHealthItem {
  name: string
  success_rate: number
  total_calls: number
  last_success: string | null
  last_failure: string | null
  status: 'healthy' | 'degraded' | 'down' | 'unknown'
}

export interface ProviderHealthResponse {
  providers: ProviderHealthItem[]
}

export interface UniverseQualityResponse {
  total_stocks: number
  fresh_count: number
  stale_count: number
  expired_count: number
  incomplete_count: number
  stale_pct: number | null
  alert_active: boolean
  alert_message: string | null
  universe_version?: string
  observed_count?: number
  missing_count?: number | null
  buy_eligible_count?: number
  available?: boolean
}

export interface ScoreDistributionResponse {
  deciles: Record<string, number>
  stats: {
    mean: number
    median: number
    std: number
    min: number
    max: number
    p5: number
    p25: number
    p75: number
    p95: number
  }
  graveyard_count: number
  graveyard_pct: number
  top5_threshold: number
  total: number
  sector_breakdown: Record<string, {
    count: number
    mean: number
    median: number
    min: number
    max: number
    std: number
  }>
}

export interface ScoreExplanationResponse {
  symbol: string
  score: number
  sector: string
  top_positive_drivers: Array<{ factor: string; value: string; impact: string }>
  top_penalties: Array<{ factor: string; value: string; impact: string }>
  active_ceilings: Array<{ name: string; cap: number; active: boolean }>
  checklist_status: {
    items: Record<string, boolean>
    passed: number
    total: number
    grade: string
  }
  missing_factors: string[]
  data_quality: number
  score_delta: {
    previous_score: number
    delta: number
    previous_date: string
    direction: 'UP' | 'DOWN' | 'FLAT'
    reason: string
  } | null
}

export interface CalibrationReportResponse {
  distribution: ScoreDistributionResponse
  sector_distribution: { sectors: Record<string, unknown> }
  calibration_issues: Array<{ severity: string; issue: string; fix: string }>
  top5_rarity_pct: number
  effective_range: string
  health: 'GOOD' | 'NEEDS_ATTENTION' | 'POOR'
  timestamp: string
}

export interface SwingTrade {
  symbol: string
  status: string
  type: string
  risk: string
  date: string
  source_as_of_date?: string | null
  snapshot_age_days?: number | null
  entry_range: [number, number]
  target: number
  target_pct: number
  sl: number
  potential_left_pct: number
  ltp: number
  ltp_change_pct: number
  ret_1m_pct: number
  analysis: string
  score: number
  rating?: string
  data_quality?: number
  market_cap_cr?: number
  f_score?: number | null
  pe_ratio?: number | null
  debt_equity?: number | null
  quality_flags?: string[]
  reward_risk_ratio: number
}

export interface PortfolioState {
  available_capital: number
  total_deployed: number
  risk_per_trade_pct: number
  active_trades_count: number
  max_positions: number
}
export interface SwarmStatusResponse {
  status: 'online' | 'offline' | 'error'
  active_agents?: number
  current_workflow?: string | null
  health?: number
  uptime?: string
  error?: string | null
}

export interface SwarmAlert {
  id: string
  type: string
  sector: string
  label: 'G' | 'B'
  confidence: number
  message: string
  timestamp?: string
}
export interface ScanSubmission {
  status: string
  message: string
  task_id: string
  job_status: ScanJob['status']
  mode: 'asyncio' | 'celery'
  status_url: string
}

export interface ScanJob {
  task_id: string
  status: 'queued' | 'running' | 'finalizing' | 'completed' | 'partial' | 'failed'
  error: string | null
  progress: {
    total: number | null
    processed: number
    succeeded: number
    failed: number
    sample_failures: { symbol: string; error: string | null }[]
  }
  result: { total: number; success: number; failed: number; persisted: number } | null
}


export type ReplayScreen = 'ready' | 'before_risk' | 'score_only'

interface WatchObservation {
  scan_date: string
  quote_date: string | null
  status: PickStatus
  setup: string
  checks: string[]
}

export interface WatchProgress {
  symbol: string
  first_watch: string
  first_ready: string | null
  scan_count: number
  quote_count: number
  previous: WatchObservation | null
  latest: WatchObservation
}

export interface ReadyProgress {
  symbol: string
  decision: string
  entry: string | null
  entry_priced: boolean
  benchmark_entry_priced?: boolean | null
  latest_close_missing?: boolean
  mark?: {
    as_of: string
    stock_entry: number | null
    stock_close: number | null
    benchmark_entry: number | null
    benchmark_close: number | null
    net_pct: number | null
    benchmark_pct: number | null
    excess_pp: number | null
  } | null
  stop_verified: boolean
  windows: {
    sessions: number
    elapsed: number
    status: 'pending' | 'incomplete' | 'complete'
    missing_closes: number
    drawdown_pct: number | null
    stop_breach: string | null
    net_pct: number | null
    benchmark_pct: number | null
    excess_pp: number | null
    loss: boolean | null
    lagged: boolean | null
  }[]
}

export interface ShortlistValidation {
  state: 'missing' | 'unreadable' | 'updated' | 'historical' | 'available'
  captures: { dates: number; rows: number; with_peers: number; latest: string | null } | null
  report: {
    cutoff: string
    last_benchmark_close: string | null
    benchmark: string
    baseline: string
    cost_bps_per_side: number
    coverage_gaps: string[]
    audit: {
      live_screen_rows: number
      replayed_dates: number
      aligned_peer_comparisons: number
      ready_signals: number
      WATCH: number
      watch_entries: Record<string, number>
      watch_progress: WatchProgress[] | null
      ready_progress?: ReadyProgress[] | null
    }
    summary: {
      screen: ReplayScreen
      sessions: number
      signals: number
      pending_dates: number
      incomplete_dates: number
      complete_dates: number
      net_pct: number | null
      benchmark_pct: number | null
      excess_pp: number | null
    }[]
    risk_comparison: {
      sessions: number
      matched_dates: number
      all_filtered_dates: number
      mean_risk_filter_delta_pp: number | null
    }[]
  } | null
}
