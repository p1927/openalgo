import { useEffect, useRef, useState } from 'react'
import { API_BASE_URL } from '@/api/basePath'
import { useBrokerStore } from '@/stores/brokerStore'

export interface SimulatorClock {
  replay_date?: string
  sim_now?: string
  speed?: number
  stepped?: boolean
  session_open?: boolean
  loop?: boolean
}

export interface SimulatorStatus {
  mode?: string
  reason?: string
  replay_date?: string | null
  clock?: SimulatorClock
  hf_replay?: boolean
  week_mode?: boolean
  week_dates?: string[]
  data_watermark?: string | null
  active_expiry?: string | null
  listing_window?: { replay_date?: string | null } | null
  /** The pass the sandbox runs orders under: a replay's run id, 'fallback', or 'live'. */
  replay_pass?: string
}

interface UseSimulatorStatusOptions {
  /** Poll interval in ms (default 1000). Set 0 to fetch once only. */
  pollMs?: number
  enabled?: boolean
}

export function useSimulatorStatus(options: UseSimulatorStatusOptions = {}) {
  const { pollMs = 1000, enabled = true } = options
  const [status, setStatus] = useState<SimulatorStatus | null>(null)
  const [available, setAvailable] = useState(false)
  // Set while the last poll failed, so a caller shows the status as unknown
  // instead of the last good value (a stale LIVE/REPLAY label is a wrong one).
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!enabled) return

    let cancelled = false

    const fetchStatus = async () => {
      try {
        const response = await fetch(`${API_BASE_URL}/sandbox/api/simulator/status`, {
          credentials: 'include',
        })
        if (!response.ok) throw new Error(`simulator status HTTP ${response.status}`)
        const data = await response.json()
        if (cancelled) return
        if (data.status !== 'success') throw new Error(data.message || 'simulator status not ok')
        setAvailable(true)
        setError(null)
        setStatus(data.simulator as SimulatorStatus)
      } catch (err) {
        if (cancelled) return
        setError(err instanceof Error ? err.message : 'simulator status unavailable')
      }
    }

    fetchStatus()
    if (pollMs <= 0)
      return () => {
        cancelled = true
      }

    const id = setInterval(fetchStatus, pollMs)
    return () => {
      cancelled = true
      clearInterval(id)
    }
  }, [enabled, pollMs])

  return { status, setStatus, available, error, clock: status?.clock ?? null }
}

/** The replay's `sim_now` while the stock simulator is replaying, else undefined. */
export function useReplaySimNow(): string | undefined {
  const enabled = useBrokerStore((s) => s.capabilities?.broker_name === 'stock_simulator')
  const { status } = useSimulatorStatus({ enabled })
  return status?.mode === 'replay' ? status.clock?.sim_now : undefined
}

/** Bumps when the replayed day moves to another one, so a page holding that day's expiry list
 * loads it again. The first status seen is not a change, unless it was a stopped simulator: a page
 * opened then holds no day's list, so the day that starts counts. */
export function useReplayDayChanges(): number {
  const enabled = useBrokerStore((s) => s.capabilities?.broker_name === 'stock_simulator')
  const { status } = useSimulatorStatus({ pollMs: 5000, enabled })
  const [changes, setChanges] = useState(0)
  const seen = useRef('')
  const day =
    status?.mode === 'replay'
      ? String(status.clock?.replay_date ?? '')
      : status?.mode === 'off'
        ? 'off'
        : ''
  useEffect(() => {
    if (!day || (day === 'off' && seen.current)) return
    if (day !== 'off' && seen.current && seen.current !== day) setChanges((n) => n + 1)
    seen.current = day
  }, [day])
  return changes
}

/** Bumps when the replay clock moves to another day or back in time (a restart, a seek, a new
 * pass), so a chart holding bars it has read loads them again. The first clock seen is not a change.
 * A small step back (a speed change) is ignored. */
export function useReplayRewinds(clock: SimulatorClock | null): number {
  const [rewinds, setRewinds] = useState(0)
  const seen = useRef<{ day: string; at: number } | null>(null)
  useEffect(() => {
    const at = simNowEpochSec(clock)
    if (at === null) return
    const day = String(clock?.replay_date ?? '')
    const last = seen.current
    seen.current = { day, at }
    if (last && (last.day !== day || last.at - at > 60)) setRewinds((n) => n + 1)
  }, [clock])
  return rewinds
}

/** `clock.sim_now` (ISO, IST) as epoch seconds, for feeding TradingTerminal's
 * setTimeSource() so replayed charts don't stamp candles with wall-clock
 * time. Null when the simulator isn't reporting a clock. */
export function simNowEpochSec(clock: SimulatorClock | null): number | null {
  if (!clock?.sim_now) return null
  const ms = Date.parse(clock.sim_now)
  return Number.isFinite(ms) ? Math.floor(ms / 1000) : null
}

/** A replayed tick's own instant (epoch ms), else null: the caller's clock then applies. */
export function replayTickMs(data: { simulated?: boolean; timestamp?: unknown } | undefined) {
  return data?.simulated && typeof data.timestamp === 'number' ? data.timestamp : null
}

/** `sim_now` (ISO, IST) as "2026-06-30 11:00:00 IST"; anything else is shown as it came. */
export function formatSimNow(simNow: string | undefined): string {
  const m = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})(\.\d+)?\+05:30$/.exec(simNow ?? '')
  return m ? `${m[1]} ${m[2]} IST` : (simNow ?? '—')
}

/** When a read landed, on the market's clock: "SIM 09:15:00" under a replay (`simNow` set), else
 * this machine's time. Held from the moment of the read, so it stops when the reads do.
 * ponytail: the clock is the last status poll, so it can trail by one poll times the replay speed. */
export function useReadTime(
  at: Date | null,
  simNow: string | undefined,
  live: (at: Date) => string = (d) => d.toLocaleTimeString()
): string {
  const read = at?.getTime()
  const [stamp, setStamp] = useState({ read, simNow })
  // The first clock can arrive after the first read.
  if (stamp.read !== read || (!stamp.simNow && simNow)) setStamp({ read, simNow })
  if (!at) return '-'
  if (!simNow) return live(at)
  const held = stamp.simNow ?? simNow
  return `SIM ${/T(\d{2}:\d{2}:\d{2})/.exec(held)?.[1] ?? held}`
}
