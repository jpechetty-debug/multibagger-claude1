import { forwardRef, useRef } from 'react'
import { motion } from 'framer-motion'
import { useNavigate } from 'react-router-dom'
import { ShieldAlert, Database } from 'lucide-react'

import type { SignalData } from '../../lib/contracts'
import { Sparkline } from './Sparkline'
import { useSparkline } from '../../lib/useSparkline'

interface SignalCardProps {
  signal: SignalData
  index: number
}

export const SignalCard = forwardRef<HTMLDivElement, SignalCardProps>(function SignalCard(
  { signal, index },
  ref,
) {
  const navigate = useNavigate()
  const isHighConviction = signal.score > 85
  const isMultibagger = signal.action === 'BUY' && signal.score > 90
  const scoreWidth = Math.max(0, Math.min(signal.score, 100))

  const dq = signal.dataQuality ?? 100
  const isReliable = dq >= 90 && signal.freshnessStatus === 'FRESH'
  const hasFlags = (signal.dataQualityFlags ?? '').length > 0
  const evidence = signal.raw
  const tradedValue = evidence.avg_volume_10d == null ? null : signal.price * evidence.avg_volume_10d / 1e7
  const pledge = evidence.pledge_source && evidence.pledge_report_date && evidence.pledge_pct != null
    ? `${evidence.pledge_pct.toLocaleString('en-IN', { maximumFractionDigits: 4 })}% · ${evidence.pledge_report_date.slice(0, 10)}`
    : 'Unverified'
  const percent = (value?: number | null, unit = '%') => value == null ? 'Unavailable' : `${value >= 0 ? '+' : ''}${value.toFixed(1)}${unit}`
  const statementBasis = evidence.quarterly_source === 'screener_in_standalone' ? 'Standalone'
    : evidence.quarterly_source === 'screener_in_consolidated' ? 'Consolidated' : null

  // Sparkline fetch is gated on this inner element's visibility, kept
  // separate from the forwarded `ref` above so the existing forwardRef
  // contract for this component doesn't change.
  const sparklineAnchorRef = useRef<HTMLDivElement>(null)
  const { points } = useSparkline(signal.symbol, sparklineAnchorRef)

  // Within the BUY bucket, conviction tier is real information that was
  // previously computed (isMultibagger) but never surfaced in the badge —
  // every BUY card read identically regardless of how strong the signal was.
  const badgeLabel =
    signal.action === 'BUY' ? (isMultibagger ? 'Strong buy' : 'Buy') : signal.action

  return (
    <motion.div
      ref={ref}
      onClick={() => navigate(`/stock/${signal.symbol}`)}
      layout
      initial={{ opacity: 0, scale: 0.9, y: 30 }}
      animate={{ opacity: 1, scale: 1, y: 0 }}
      transition={{
        delay: 0.2 + index * 0.05,
        type: 'spring',
        stiffness: 200,
        damping: 20,
      }}
      className={`premium-glass-card p-6 group cursor-pointer transition-all duration-300 hover:border-brand-primary/50 ${index % 3 === 0 ? 'mt-4' : 'mt-0'}`}
    >
      <div ref={sparklineAnchorRef}>
        <div className="mb-6 flex items-start justify-between">
          <div>
            <div className="flex items-center gap-2">
              <h3 className="font-display text-2xl font-extrabold tracking-tight leading-none transition-colors group-hover:text-brand-primary">
                {signal.symbol}
              </h3>
              {isMultibagger ? (
                <span className="h-2 w-2 rounded-full bg-brand-primary animate-ping" />
              ) : null}
            </div>
            <p className="mt-1.5 font-mono text-[10px] font-bold uppercase tracking-tight text-brand-text">
              {signal.name}
            </p>
            <p className="mt-1 font-mono text-[9px] font-bold uppercase tracking-widest text-brand-text-dim">
              {signal.sector}
            </p>
          </div>
          <div className="flex flex-col items-end gap-2">
            <div
              className={`rounded border px-2 py-1 text-[10px] font-mono font-bold tracking-tighter shadow-sm ${
                signal.action === 'BUY'
                  ? isMultibagger
                    ? 'border-brand-primary/40 bg-brand-primary/15 text-brand-primary'
                    : 'border-brand-primary/20 bg-brand-primary/10 text-brand-primary'
                  : signal.action === 'WATCH'
                    ? 'border-brand-accent/20 bg-brand-accent/10 text-brand-accent'
                    : 'border-white/5 bg-white/5 text-brand-text-dim'
              }`}
            >
              {badgeLabel}
            </div>
            <div className="text-[9px] text-brand-text-dim font-mono" title={signal.freshnessReason}>
              {signal.freshnessStatus}
              {signal.freshnessAgeDays != null ? ` · ${signal.freshnessAgeDays}d` : ''}
            </div>
            {signal.pickStatus && (
              <div className="text-[10px] font-mono text-right text-brand-text-dim" title={signal.pickReasons?.join(' · ')}>
                {signal.pickStatus === 'READY' ? 'Screen passed' : signal.pickStatus === 'WATCH' ? 'Research candidate' : 'Outside screen'}
                {signal.pickScore != null && ` · ${signal.pickScore.toFixed(1)}`}
              </div>
            )}
            {!signal.buyEligible && (
              <span className="text-[9px] text-brand-rose text-right" title={signal.freshnessReason}>
                {signal.freshnessReason}
              </span>
            )}
            {hasFlags && (
              <div className="flex items-center gap-1 text-[8px] font-mono font-bold uppercase tracking-tighter text-brand-rose bg-brand-rose/10 px-1.5 py-0.5 rounded border border-brand-rose/20">
                <ShieldAlert className="w-2.5 h-2.5" />
                Audit Flagged
              </div>
            )}
          </div>
        </div>

        {signal.pickStatus && signal.pickStatus !== 'READY' && !!signal.pickReasons?.length && (
          <p className="mb-3 text-[11px] leading-relaxed text-brand-accent" title={signal.pickReasons.join(' · ')}>
            {signal.pickReasons.slice(0, 3).join(' · ')}
          </p>
        )}

        <div className="mb-3 flex items-baseline gap-2">
          <span className="font-display text-xl font-medium">
            Rs {signal.price.toLocaleString('en-IN')}
          </span>
          <span
            className={`text-xs font-mono font-bold ${
              signal.changePct >= 0 ? 'text-brand-emerald' : 'text-brand-rose'
            }`}
          >
            {signal.changePct >= 0 ? '+' : ''}
            {signal.changePct.toFixed(2)}%
          </span>
        </div>

        <Sparkline points={points} className="mb-5" />

        {signal.pickStatus && (signal.pickStatus !== 'OUTSIDE_SCREEN' || evidence.quarterly_source) && (
          <dl className="mb-4 space-y-1 border-t border-white/5 pt-3 text-[10px] font-mono text-brand-text-dim">
            <div className="flex justify-between gap-3" title={evidence.price_history_source ?? undefined}>
              <dt>Quote date</dt>
              <dd className="text-brand-text">{evidence.last_price_date?.slice(0, 10) ?? 'Unverified'}{evidence.history_bars_1y != null && ` · ${evidence.history_bars_1y} bars`}</dd>
            </div>
            <div className="flex justify-between gap-3" title="10-session average volume × closing price">
              <dt>Est. daily traded value</dt>
              <dd className="text-brand-text">{tradedValue == null ? 'Unavailable' : `₹${tradedValue.toFixed(2)} cr`}</dd>
            </div>
            <div className="flex justify-between gap-3" title={evidence.pledge_source ? `${evidence.pledge_source} · published ${evidence.pledge_published_date?.slice(0, 10) ?? 'unknown'}` : 'Dated exchange disclosure required'}>
              <dt>Promoter encumbrance</dt>
              <dd className="text-brand-text">{pledge}</dd>
            </div>
            <div className="flex justify-between gap-3 border-t border-white/5 pt-2" title={evidence.quarterly_as_of_date ? `Available ${evidence.quarterly_as_of_date.slice(0, 10)}${evidence.quarterly_date_estimated ? ' (conservative estimated filing date)' : ''}` : 'Dated quarterly report required'}>
              <dt>Reporting quarter</dt>
              <dd className="text-brand-text">{evidence.quarter_end?.slice(0, 10) ?? 'Unverified'}{statementBasis && ` · ${statementBasis}`}</dd>
            </div>
            <div className="flex justify-between gap-3" title="Reported sales and profit after tax compared with the same quarter last year">
              <dt>Sales / PAT YoY</dt>
              <dd className="text-brand-text">{evidence.quarterly_source ? `${percent(evidence.quarterly_sales_yoy)} / ${percent(evidence.earnings_velocity_yoy)}` : 'Unverified'}</dd>
            </div>
            <div className="flex justify-between gap-3" title="Change in YoY growth rates from the previous quarter">
              <dt>Sales / PAT acceleration</dt>
              <dd className="text-brand-text">{percent(evidence.quarterly_sales_acceleration, ' pp')} / {percent(evidence.quarterly_pat_acceleration, ' pp')}</dd>
            </div>
            <div className="flex justify-between gap-3" title="Percentage-point change versus the same quarter last year">
              <dt>Operating / net margin YoY</dt>
              <dd className="text-brand-text">{percent(evidence.quarterly_operating_margin_delta, ' pp')} / {percent(evidence.quarterly_net_margin_delta, ' pp')}</dd>
            </div>
            <div className="flex justify-between gap-3">
              <dt>Quarterly growth score</dt>
              <dd className="text-brand-text">{evidence.quarterly_growth_score == null ? 'Unavailable' : `${evidence.quarterly_growth_score.toFixed(1)}/100`}</dd>
            </div>
          </dl>
        )}

        <div className="space-y-4">
          <div>
            <div className="flex items-center gap-3">
              <div className="relative h-[3px] flex-1 rounded-full bg-brand-bg">
                {/* Fixed reference tick at 100 so a bar's fill length is
                    always readable against the same scale, card to card. */}
                <div className="absolute right-0 top-1/2 h-1.5 w-px -translate-y-1/2 bg-white/10" />
                <motion.div
                  initial={{ width: 0 }}
                  animate={{ width: `${scoreWidth}%` }}
                  className={`h-full rounded-full ${isHighConviction ? 'bg-brand-primary' : 'bg-brand-accent'}`}
                />
              </div>
              <div className="flex items-baseline gap-1">
                <span
                  className={`font-display text-sm font-black tracking-tighter ${
                    isHighConviction ? 'text-brand-primary' : 'text-brand-accent'
                  }`}
                >
                  {Math.round(signal.score)}
                </span>
                <span className="text-[8px] font-mono font-bold text-brand-text-dim uppercase">
                  /100
                </span>
              </div>
            </div>
          </div>

          <div className="flex items-center justify-between pt-2 border-t border-white/5">
            {isReliable ? (
              <p className="text-[8px] font-mono font-bold uppercase tracking-widest text-brand-text-dim">
                Data verified
              </p>
            ) : (
              <div className="flex items-center gap-1.5">
                <div className="p-1 rounded bg-brand-rose/10 text-brand-rose">
                  <ShieldAlert className="w-3 h-3" />
                </div>
                <div>
                  <p className="text-[8px] font-mono font-bold uppercase tracking-widest text-brand-text-dim">
                    Reliability
                  </p>
                  <p className="text-[10px] font-mono font-bold text-brand-rose">{dq}%</p>
                </div>
              </div>
            )}
            <div className="flex items-center gap-1.5 text-right">
              <div>
                <p className="text-[8px] font-mono font-bold uppercase tracking-widest text-brand-text-dim">
                  Source
                </p>
                <p className="text-[10px] font-mono font-bold text-brand-text flex items-center gap-1 justify-end">
                  <Database className="w-2.5 h-2.5 opacity-50" />
                  Quant Engine
                </p>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div
        className={`absolute -bottom-2 -right-2 h-12 w-12 rounded-full blur-xl opacity-20 transition-all duration-500 ${
          isHighConviction ? 'bg-brand-primary' : 'bg-brand-accent'
        }`}
      />
    </motion.div>
  )
})
