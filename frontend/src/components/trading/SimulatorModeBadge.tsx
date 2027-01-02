import { Link } from 'react-router'
import { formatSimNow, useSimulatorStatus } from '@/hooks/useSimulatorStatus'
import { cn } from '@/lib/utils'
import { useBrokerStore } from '@/stores/brokerStore'

/** Keep the data mode visible and let the simulator trader open replay controls. */
export function SimulatorModeBadge() {
  const isSimulator = useBrokerStore(
    (state) => state.capabilities?.broker_name === 'stock_simulator'
  )
  const { status, available, error } = useSimulatorStatus({ pollMs: 5000, enabled: isSimulator })

  if (!isSimulator) return null

  let label = 'Replay settings'
  let detail = 'Open the Stock Simulator replay controls in Sandbox'
  let tone = 'border-muted-foreground/40 text-muted-foreground'
  let replayDay: string | undefined
  let replayTime: string | undefined

  if (error) {
    label = 'SIM STATUS UNKNOWN'
    detail = error
    tone = 'border-loss/40 bg-loss-soft text-loss'
  } else if (available && status) {
    switch (status.mode) {
      case 'live':
        label = 'LIVE'
        tone = 'border-profit/40 bg-profit-soft text-profit'
        break
      case 'off':
        label = 'SIM STOPPED'
        detail = 'Market is closed and replay is stopped. Open replay controls in Sandbox.'
        break
      case 'replay':
        label = 'REPLAY'
        tone = 'border-warning/40 bg-warning-soft text-warning'
        // A manually started replay puts the date on the clock.
        replayDay = status.replay_date ?? status.clock?.replay_date ?? undefined
        replayTime = /^\d{4}-\d{2}-\d{2} (\d{2}:\d{2})/.exec(
          formatSimNow(status.clock?.sim_now)
        )?.[1]
        if (status.reason === 'market_closed_fallback') {
          detail =
            'Market is closed, showing the most recently recorded day. Open replay controls in Sandbox.'
        }
        break
    }
  }

  return (
    <Link
      to="/sandbox"
      title={detail}
      className={cn(
        'flex min-h-6 shrink-0 items-center gap-1.5 rounded border px-2 py-0.5 text-xs font-medium underline decoration-current/45 underline-offset-2 hover:decoration-current focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring',
        tone
      )}
    >
      {label}
      {replayDay ? (
        <span className="hidden xl:inline">
          {' '}
          {replayDay}
          {replayTime ? ` ${replayTime}` : ''}
        </span>
      ) : null}
      {label !== 'Replay settings' && <span className="sr-only"> · Replay settings</span>}
    </Link>
  )
}
