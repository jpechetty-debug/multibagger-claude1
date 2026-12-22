import { useEffect, useState } from 'react'
import { motion } from 'framer-motion'
import { Activity, ShieldCheck, Zap } from 'lucide-react'

import { api } from '../../lib/api'
import { type SwarmStatusResponse, type SwarmAlert } from '../../lib/contracts'

export function Heartbeat() {
  const [latency, setLatency] = useState<number | null>(null)
  const [isHealthy, setIsHealthy] = useState(true)
  const [swarmStatus, setSwarmStatus] = useState<SwarmStatusResponse | null>(null)
  const [recentAlert, setRecentAlert] = useState<SwarmAlert | null>(null)
  const [swarmError, setSwarmError] = useState(false)
  const [alertsError, setAlertsError] = useState(false)

  useEffect(() => {
    let isCancelled = false
    let healthPending = false
    let swarmPending = false

    const checkLatency = async () => {
      if (healthPending) return
      healthPending = true
      const start = performance.now()
      try {
        await api.getHealth()
        const end = performance.now()
        if (!isCancelled) {
          setLatency(Math.round(end - start))
          setIsHealthy(true)
        }
      } catch {
        if (!isCancelled) {
          setLatency(null)
          setIsHealthy(false)
        }
      } finally {
        healthPending = false
      }
    }

    const checkSwarm = async () => {
      if (swarmPending) return
      swarmPending = true
      const status = api.getSwarmStatus().then(data => {
        if (!isCancelled) {
          setSwarmStatus(data)
          setSwarmError(false)
        }
      }).catch(() => { if (!isCancelled) setSwarmError(true) })
      const alerts = api.getSwarmAlerts().then(data => {
        if (!isCancelled) {
          setRecentAlert(data[0] ?? null)
          setAlertsError(false)
        }
      }).catch(() => { if (!isCancelled) setAlertsError(true) })
      await Promise.allSettled([status, alerts])
      swarmPending = false
    }

    void checkLatency()
    void checkSwarm()
    const interval = setInterval(() => {
      void checkLatency()
      void checkSwarm()
    }, 5000)

    return () => {
      isCancelled = true
      clearInterval(interval)
    }
  }, [])

  return (
    <motion.div
      initial={{ opacity: 0, y: 20 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ delay: 0.1 }}
      className="premium-glass-card flex h-full flex-col justify-between border-l-4 border-l-brand-primary p-6 transition-all group hover:border-l-brand-primary"
    >
      <div>
        <div className="mb-4 flex items-center justify-between">
          <span className="text-[10px] font-mono font-bold uppercase tracking-widest text-brand-text-dim">
            Neural Heartbeat
          </span>
          <Activity
            className={`h-4 w-4 ${isHealthy ? 'animate-pulse text-brand-primary' : 'text-brand-rose'}`}
          />
        </div>
        <div className="flex items-baseline gap-2">
          <span className="font-display text-5xl font-black tracking-tighter">
            {latency === null ? '--' : latency.toFixed(1)}
          </span>
          <span className="text-sm font-mono font-bold text-brand-text-dim">ms</span>
        </div>
      </div>
      <div className="mt-8">
        <div className="h-1 w-full overflow-hidden rounded-full bg-brand-bg">
          <motion.div
            initial={{ width: 0 }}
            animate={{ width: isHealthy ? '100%' : '35%' }}
            className={`h-full ${isHealthy ? 'bg-brand-accent shadow-[0_0_10px_rgba(0,255,163,0.5)]' : 'bg-brand-rose'}`}
          />
        </div>
        <div className="mt-2 flex justify-between font-mono text-[9px] font-bold uppercase text-brand-text-dim">
          <span>{isHealthy ? 'Feed Integrity' : 'Feed Degraded'}</span>
          <span className={isHealthy ? 'text-brand-primary' : 'text-brand-rose'}>
            {isHealthy ? 'Online' : 'Retrying'}
          </span>
        </div>
      </div>

      {/* Swarm Intelligence Overlay */}
      <div className="mt-6 border-t border-brand-bg pt-4">
        <div className="flex items-center justify-between mb-2">
          <div className="flex items-center gap-2">
            <ShieldCheck className={`h-3 w-3 ${swarmStatus?.status === 'online' ? 'text-brand-primary' : 'text-brand-text-dim'}`} />
            <span className="text-[9px] font-mono font-bold uppercase text-brand-text-dim">
              Swarm: {swarmStatus?.status || 'unknown'}{swarmError ? ' (status unavailable)' : ''}
            </span>
          </div>
          {swarmStatus?.active_agents && (
            <span className="text-[9px] font-mono text-brand-primary">
              {swarmStatus.active_agents} AGENTS
            </span>
          )}
        </div>
        
        {alertsError && <p className="text-[9px] text-brand-rose">Swarm alerts unavailable{recentAlert ? ' · showing last alert' : ''}</p>}
        {recentAlert ? (
          <div className="rounded border border-brand-primary/20 bg-brand-primary/5 p-2">
            <div className="flex items-center gap-2">
              <Zap className="h-3 w-3 text-brand-primary" />
              <span className="text-[10px] font-bold text-brand-primary uppercase">
                {recentAlert.type}
              </span>
            </div>
            <p className="mt-1 text-[9px] leading-tight text-brand-text line-clamp-2">
              {recentAlert.message}
            </p>
          </div>
        ) : (
          <div className="text-[9px] font-mono text-brand-text-dim italic">
            Waiting for regime signals...
          </div>
        )}
      </div>

    </motion.div>
  )
}
