import { returnFraction } from './shortlistMetrics'
import { forwardRef, useRef } from 'react'
import { motion } from 'framer-motion'
import { Link } from 'react-router-dom'
import { ArrowUpRight, ChevronDown, ShieldAlert } from 'lucide-react'

import { ENTRY_SETUP_LABELS, pendingChecks, type SignalData } from '../../lib/contracts'
import { Sparkline } from './Sparkline'
import { useSparkline } from '../../lib/useSparkline'

interface SignalCardProps {
  signal: SignalData
  index: number
  expandedLayout?: boolean
}

export const SignalCard = forwardRef<HTMLDivElement, SignalCardProps>(function SignalCard(
  { signal, index, expandedLayout },
  ref,
) {
  const dq = signal.dataQuality
  const isReliable = dq >= 90 && signal.freshnessStatus === 'FRESH'
  const hasFlags = (signal.dataQualityFlags ?? '').length > 0
  const evidence = signal.raw
  const tradedValue = evidence.avg_volume_10d == null ? null : signal.price * evidence.avg_volume_10d / 1e7
  const pledge = evidence.pledge_source && evidence.pledge_report_date && evidence.pledge_pct != null
    ? `${evidence.pledge_pct.toLocaleString('en-IN', { maximumFractionDigits: 4 })}% · ${evidence.pledge_report_date.slice(0, 10)}`
    : 'Unverified'
  const percent = (value?: number | null, unit = '%') => value == null ? 'Unavailable' : `${value >= 0 ? '+' : ''}${value.toFixed(1)}${unit}`
  const entryLabel = evidence.entry_setup ? ENTRY_SETUP_LABELS[evidence.entry_setup] : null
  const priceEvidence = (value?: number | null) => value == null ? '—' : value.toLocaleString('en-IN', { maximumFractionDigits: 2 })
  const statementBasis = evidence.quarterly_source === 'screener_in_standalone' ? 'Standalone'
    : evidence.quarterly_source === 'screener_in_consolidated' ? 'Consolidated' : null

  const sparklineAnchorRef = useRef<HTMLDivElement>(null)
  const { points } = useSparkline(signal.symbol, sparklineAnchorRef)
  const checks = signal.pickStatus === 'WATCH' ? pendingChecks(evidence) : ''
  const reasons = signal.pickReasons?.filter(Boolean) ?? []
  const status = signal.pickStatus
  const ready = status === 'READY'
  const watch = status === 'WATCH'
  const change = (value: unknown) => {
    const fraction = returnFraction(value)
    return fraction == null ? '—' : percent(fraction * 100)
  }
  const growth = (value?: number | null) => evidence.quarterly_source && value != null ? percent(value) : '—'
  const metrics = [
    ['3M return', change(evidence.ret_3m)],
    ['6M return', change(evidence.ret_6m)],
    ['Sales YoY', growth(evidence.quarterly_sales_yoy)],
    ['PAT YoY', growth(evidence.earnings_velocity_yoy)],
  ]

  return (
    <motion.div
      ref={ref}
      layout="position"
      initial={{ opacity: 0, y: 8 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.18, delay: Math.min(index, 5) * 0.025 }}
      className="premium-glass-card group min-w-0 rounded-2xl p-4 focus-within:border-brand-primary hover:border-brand-primary/50 sm:p-5"
    >
      <div ref={sparklineAnchorRef}>
        <div className={expandedLayout ? 'grid gap-x-6 md:grid-cols-2' : ''}>
          <div className="min-w-0">
            <div className="flex items-center justify-between gap-2 text-xs">
              <span className={`rounded-md px-2.5 py-1 font-mono font-bold ${ready
                ? 'bg-brand-emerald/10 text-brand-emerald' : watch ? 'bg-brand-primary/10 text-brand-primary' : 'bg-white/5 text-brand-text-dim'}`}>
                {ready || watch ? status : status ? 'Outside screen' : 'Unclassified'}
              </span>
              <span className="font-mono text-brand-text-dim">
                {signal.pickRank != null && <strong className="text-brand-text">Rank #{signal.pickRank}</strong>}
                {signal.pickScore != null && <span> · Score {signal.pickScore.toFixed(1)}</span>}
              </span>
            </div>
            <div className="mt-4 flex items-start justify-between gap-3">
              <div className="min-w-0">
                <h3 className="break-words font-display text-xl font-bold leading-tight tracking-tight">
                  <Link to={`/stock/${signal.symbol}`} className="after:absolute after:inset-0 focus-visible:outline-brand-primary group-hover:text-brand-primary">
                    {signal.symbol}
                  </Link>
                </h3>
                <p className="mt-1 truncate text-sm" title={signal.name}>{signal.name}</p>
                <p className="truncate text-xs text-brand-text-dim">{signal.sector}</p>
              </div>
              <div className="shrink-0 text-right tabular-nums">
                <p className="text-lg font-bold">₹{priceEvidence(signal.price)}</p>
                <p className="text-xs text-brand-text-dim">Quote date</p>
                <p className="text-xs">{evidence.last_price_date?.slice(0, 10) || 'Unverified'}</p>
              </div>
            </div>

            <Sparkline points={points} className="my-3" />
          </div>
          <div className="min-w-0">
            <dl className="grid grid-cols-2 gap-y-3 border-y border-brand-border py-3">
              {metrics.map(([label, value]) => (
                <div key={label} className="flex items-baseline justify-between gap-1 odd:border-r odd:border-brand-border odd:pr-2 even:pl-2">
                  <dt className="text-xs text-brand-text-dim">{label}</dt>
                  <dd className="text-sm font-semibold tabular-nums">{value}</dd>
                </div>
              ))}
            </dl>

            <div className="my-3 space-y-1 text-sm leading-5">
              {checks && <p className="font-semibold text-brand-primary">Pending checks · {checks}</p>}
              {entryLabel && (ready || watch) && <p className="text-brand-accent">{entryLabel}</p>}
              {reasons.length ? <p>{reasons[0]}</p> : ready ? <p>All screening checks passed.</p>
                : watch && !checks && <p>Pending checks unavailable</p>}
              {!signal.buyEligible && <p className="text-xs text-brand-rose">{signal.freshnessReason}</p>}
              {hasFlags && <p className="flex items-center gap-1 text-xs text-brand-rose"><ShieldAlert size={14} /> Audit flagged</p>}
            </div>
          </div>
        </div>
        <div className="flex items-center justify-between gap-2 text-xs text-brand-text-dim">
          <span title={signal.freshnessReason}>{signal.freshnessStatus}{signal.freshnessAgeDays != null && ` · ${signal.freshnessAgeDays}d`} · {isReliable ? 'High reliability' : `Quality ${dq}%`}</span>
          <span className="inline-flex items-center gap-1 font-semibold text-brand-primary">View stock <ArrowUpRight size={15} /></span>
        </div>

        <details className="relative mt-3 border-t border-brand-border">
          <summary className="flex min-h-11 cursor-pointer list-none items-center justify-between text-sm font-medium hover:text-brand-primary">
            Screening evidence <ChevronDown size={16} aria-hidden />
          </summary>
          {reasons.length > 1 && <p className="mb-2 text-xs leading-relaxed">{reasons.slice(1).join(' · ')}</p>}
          <div className="flex flex-wrap justify-between gap-2 text-xs text-brand-text-dim">
            <span>Model action · {signal.action}</span>
            <span>Model score · {Math.round(signal.score)}/100</span>
            <span>1M return · {change(evidence.ret_1m ?? evidence.Ret_1M)}</span>
            <span>Data quality · {dq}%</span>
          </div>
          <dl className="mt-3 space-y-1 border-t border-white/5 pt-3 text-xs font-mono text-brand-text-dim">
            <div className="flex justify-between gap-3 [&>dd]:text-right" title={evidence.price_history_source ?? undefined}>
              <dt>Price history</dt>
              <dd className="text-brand-text">{evidence.history_bars_1y == null ? 'Unverified' : `${evidence.history_bars_1y} bars`}</dd>
            </div>
            <div className="flex justify-between gap-3 [&>dd]:text-right" title="10-session average volume × closing price">
              <dt>Est. daily traded value</dt>
              <dd className="text-brand-text">{tradedValue == null ? 'Unavailable' : `₹${tradedValue.toFixed(2)} cr`}</dd>
            </div>
            <div className="flex justify-between gap-3 [&>dd]:text-right" title={evidence.pledge_source ? `${evidence.pledge_source} · published ${evidence.pledge_published_date?.slice(0, 10) ?? 'unknown'}` : 'Dated exchange disclosure required'}>
              <dt>Promoter encumbrance</dt>
              <dd className="text-brand-text">{pledge}</dd>
            </div>
            <div className="flex justify-between gap-3 [&>dd]:text-right border-t border-white/5 pt-2" title={evidence.quarterly_as_of_date ? `Available ${evidence.quarterly_as_of_date.slice(0, 10)}${evidence.quarterly_date_estimated ? ' (conservative estimated filing date)' : ''}` : 'Dated quarterly report required'}>
              <dt>Reporting quarter</dt>
              <dd className="text-brand-text">{evidence.quarter_end?.slice(0, 10) ?? 'Unverified'}{statementBasis && ` · ${statementBasis}`}</dd>
            </div>
            <div className="flex justify-between gap-3 [&>dd]:text-right" title="Reported sales and profit after tax compared with the same quarter last year">
              <dt>Sales / PAT YoY</dt>
              <dd className="text-brand-text">{evidence.quarterly_source ? `${percent(evidence.quarterly_sales_yoy)} / ${percent(evidence.earnings_velocity_yoy)}` : 'Unverified'}</dd>
            </div>
            <div className="flex justify-between gap-3 [&>dd]:text-right" title="Change in YoY growth rates from the previous quarter">
              <dt>Sales / PAT acceleration</dt>
              <dd className="text-brand-text">{percent(evidence.quarterly_sales_acceleration, ' pp')} / {percent(evidence.quarterly_pat_acceleration, ' pp')}</dd>
            </div>
            <div className="flex justify-between gap-3 [&>dd]:text-right" title="Percentage-point change versus the same quarter last year">
              <dt>Operating / net margin YoY</dt>
              <dd className="text-brand-text">{percent(evidence.quarterly_operating_margin_delta, ' pp')} / {percent(evidence.quarterly_net_margin_delta, ' pp')}</dd>
            </div>
            <div className="flex justify-between gap-3 [&>dd]:text-right">
              <dt>Quarterly growth score</dt>
              <dd className="text-brand-text">{evidence.quarterly_growth_score == null ? 'Unavailable' : `${evidence.quarterly_growth_score.toFixed(1)}/100`}</dd>
            </div>
            <div className="flex justify-between gap-3 [&>dd]:text-right border-t border-white/5 pt-2" title="20-, 50- and 200-session simple moving averages with complete windows">
              <dt>20 / 50 / 200 SMA</dt>
              <dd className="text-brand-text">{priceEvidence(evidence.sma_20)} / {priceEvidence(evidence.sma_50)} / {priceEvidence(evidence.sma_200)}</dd>
            </div>
            <div className="flex justify-between gap-3 [&>dd]:text-right" title="Close versus the highest intraday price of the previous 20 trading sessions">
              <dt>20-session resistance</dt>
              <dd className="text-brand-text">{priceEvidence(evidence.prior_high_20d)} · {percent(evidence.entry_breakout_distance_pct)}</dd>
            </div>
            <div className="flex justify-between gap-3 [&>dd]:text-right" title="Latest volume divided by average volume of the previous 20 sessions">
              <dt>Volume confirmation</dt>
              <dd className="text-brand-text">{evidence.volume_ratio_20d == null ? 'Unavailable' : `${evidence.volume_ratio_20d.toFixed(2)}×`}</dd>
            </div>
            <div className="flex justify-between gap-3 [&>dd]:text-right">
              <dt>Entry quality score</dt>
              <dd className="text-brand-text">{evidence.entry_score == null ? 'Unavailable' : `${evidence.entry_score.toFixed(1)}/100`}</dd>
            </div>
            {signal.pickStatus !== 'OUTSIDE_SCREEN' && <>
              <div className="flex justify-between gap-3 [&>dd]:text-right border-t border-white/5 pt-2">
                <dt>Breakout reward / risk</dt>
                <dd className="text-brand-text">{evidence.setup_reward_risk == null ? 'Unavailable' : `${evidence.setup_reward_risk.toFixed(2)}× · ${evidence.setup_risk_ok ? 'Pass' : 'Review'}`}</dd>
              </div>
              {evidence.setup_stop != null && <>
                <div className="flex justify-between gap-3 [&>dd]:text-right">
                  <dt>Stop / downside from close</dt>
                  <dd className="text-brand-text">₹{priceEvidence(evidence.setup_stop)} / {evidence.setup_downside_pct?.toFixed(2)}%</dd>
                </div>
                <div className="flex justify-between gap-3 [&>dd]:text-right">
                  <dt>Prior 20-session low / high</dt>
                  <dd className="text-brand-text">₹{priceEvidence(evidence.prior_low_20d)} / ₹{priceEvidence(evidence.prior_high_20d)}</dd>
                </div>
                <div className="flex justify-between gap-3 [&>dd]:text-right">
                  <dt>One range above high</dt>
                  <dd className="text-brand-text">₹{priceEvidence(evidence.breakout_scenario)}</dd>
                </div>
                <div className="leading-relaxed">
                  <dt className="sr-only">Risk screen assumptions</dt>
                  <dd>Scenario assumes a breakout. Stop uses the lower of close minus 2 ATR and the prior 5-session low minus 0.5 ATR. Requires downside ≤8% and reward ≥2× risk.</dd>
                </div>
              </>}
            </>}
            {signal.pickStatus !== 'OUTSIDE_SCREEN' && (
              <div className="flex justify-between gap-3 [&>dd]:text-right border-t border-white/5 pt-2" title="Average of 3- and 6-month sector and universe percentiles. Both must reach 70 and peers must outperform on average.">
                <dt>Leadership · {evidence.leadership_date ?? 'NSE'}</dt>
                <dd className="text-brand-text">{evidence.leadership_score == null ? 'Unavailable' : `${evidence.leadership_score.toFixed(1)}/100 · ${evidence.leadership_ok ? 'Confirmed' : 'Pending'}`}</dd>
              </div>
            )}
            {evidence.leadership_score != null && <>
              <div className="flex justify-between gap-3 [&>dd]:text-right">
                <dt>Sector / universe percentile</dt>
                <dd className="text-brand-text">{evidence.sector_rs_percentile?.toFixed(1)} / {evidence.market_rs_percentile?.toFixed(1)}</dd>
              </div>
              <div className="flex justify-between gap-3 [&>dd]:text-right" title="Median return of other sector stocks minus the tracked universe median, in percentage points">
                <dt>Sector lead · 3M / 6M</dt>
                <dd className="text-brand-text">{percent(evidence.sector_excess_3m_pp, ' pp')} / {percent(evidence.sector_excess_6m_pp, ' pp')}</dd>
              </div>
              <div className="flex justify-between gap-3 [&>dd]:text-right">
                <dt>Peers / tracked universe</dt>
                <dd className="text-brand-text">{evidence.sector_peer_count} / {evidence.market_sample_size}</dd>
              </div>
            </>}
          </dl>
        </details>
      </div>
    </motion.div>
  )
})
