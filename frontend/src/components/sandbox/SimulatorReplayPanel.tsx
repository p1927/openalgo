import { useEffect, useRef, useState } from 'react'
import { API_BASE_URL } from '@/api/basePath'
import { fetchCSRFToken } from '@/api/client'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { formatSimNow, useSimulatorStatus } from '@/hooks/useSimulatorStatus'
import { showToast } from '@/utils/toast'

/** NSE simulator (historical replay) controls on the Sandbox page. */
export function SimulatorReplayPanel() {
  // One poll path for /sandbox/api/simulator/status (D306): the same hook the trade
  // views use. A failed poll is shown, never swallowed.
  const { status: simStatus, setStatus: setSimStatus, error: simError } = useSimulatorStatus()
  const [simDate, setSimDate] = useState('')
  const [simSpeed, setSimSpeed] = useState('2')
  const [simEvalMode, setSimEvalMode] = useState('continuous')
  const [simWeekMode, setSimWeekMode] = useState(true)
  // Off by default: a replay that wraps closes open positions at the last price seen, so an
  // option expiring on the replayed day never settles. Parked on the close, it does.
  const [simRepeat, setSimRepeat] = useState(false)
  const [simSaving, setSimSaving] = useState(false)
  const [simStepping, setSimStepping] = useState(false)
  const simFormDirty = useRef(false)

  // Keep the form in step with the simulator until the user starts editing it.
  useEffect(() => {
    if (!simStatus || simFormDirty.current) return
    const clock = simStatus.clock || {}
    // A stopped simulator's clock has no date: offer the day it was on, not a blank Apply refuses.
    const day = clock.replay_date ?? simStatus.listing_window?.replay_date
    if (day) setSimDate(String(day))
    if (clock.speed != null) setSimSpeed(String(clock.speed))
    if (typeof clock.stepped === 'boolean') setSimEvalMode(clock.stepped ? 'stepped' : 'continuous')
    // Else the box reads unchecked while the running replay wraps, and the next Apply turns repeat off.
    if (typeof clock.loop === 'boolean') setSimRepeat(clock.loop)
    if (typeof simStatus.week_mode === 'boolean') setSimWeekMode(simStatus.week_mode)
  }, [simStatus])

  const saveSimulator = async () => {
    setSimSaving(true)
    try {
      const csrf = await fetchCSRFToken()
      const response = await fetch(`${API_BASE_URL}/sandbox/api/simulator/config`, {
        method: 'POST',
        credentials: 'include',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': csrf,
        },
        body: JSON.stringify({
          replay_date: simDate,
          replay_time: '09:15',
          replay_speed: simSpeed,
          replay_loop: simRepeat,
          eval_mode: simEvalMode,
          week_mode: simWeekMode,
          week_days_count: 5,
        }),
      })
      const data = await response.json()
      if (response.ok && data.status === 'success') {
        setSimStatus(data.simulator)
        simFormDirty.current = false
        if (data.master_contract_refresh === 'started') {
          showToast.success('Replay updated — rebuilding symbol master contract', 'analyzer')
        } else if (data.master_contract_refresh === 'failed') {
          showToast.error(
            'Replay updated, but the symbol master contract rebuild failed — the option chain may be empty',
            'analyzer'
          )
        } else {
          showToast.success('Simulator replay updated', 'analyzer')
        }
      } else {
        showToast.error(data.message || 'Failed to update simulator', 'analyzer')
      }
    } catch {
      showToast.error('Failed to update simulator', 'analyzer')
    } finally {
      setSimSaving(false)
    }
  }

  const applyDemoPreset = () => {
    simFormDirty.current = true
    setSimWeekMode(true)
    setSimSpeed('2')
    setSimEvalMode('continuous')
    const weekDates = (simStatus?.week_dates || []) as string[]
    if (weekDates.length > 0) {
      setSimDate(String(weekDates[weekDates.length - 1]))
    }
  }

  const applyLastWeekPreset = () => {
    simFormDirty.current = true
    setSimWeekMode(true)
    setSimSpeed('2')
    setSimEvalMode('continuous')
    const weekDates = (simStatus?.week_dates || []) as string[]
    if (weekDates.length > 0) {
      setSimDate(String(weekDates[0]))
    }
  }

  const stepSimulator = async (minutes = 5) => {
    setSimStepping(true)
    try {
      const csrf = await fetchCSRFToken()
      const response = await fetch(`${API_BASE_URL}/sandbox/api/simulator/step`, {
        method: 'POST',
        credentials: 'include',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': csrf,
        },
        body: JSON.stringify({ minutes }),
      })
      const data = await response.json()
      if (response.ok && data.status === 'success') {
        setSimStatus(data.simulator)
        showToast.success(`Advanced sim to ${data.sim_now || 'next step'}`, 'analyzer')
      } else {
        showToast.error(data.message || 'Step failed', 'analyzer')
      }
    } catch {
      showToast.error('Failed to step simulator', 'analyzer')
    } finally {
      setSimStepping(false)
    }
  }

  const simClock = (simStatus?.clock || {}) as Record<string, string | number | boolean>
  const simIsStepped = simEvalMode === 'stepped' || simClock.stepped === true
  const weekDates = (simStatus?.week_dates || simClock.week_dates || []) as string[]
  // A frozen or stopped clock must say so; speed and mode alone read as a running replay.
  const simState =
    simClock.completed === true ? ' · day finished' : simClock.paused === true ? ' · paused' : ''

  return (
    <Card className="m-3">
      <CardHeader>
        <CardTitle>NSE Simulator (Historical Replay)</CardTitle>
      </CardHeader>
      <CardContent className="grid gap-4 md:grid-cols-4">
        <div>
          <Label htmlFor="sim-date">Replay date</Label>
          {weekDates.length > 0 && simWeekMode ? (
            <Select
              value={simDate}
              onValueChange={(v) => {
                simFormDirty.current = true
                setSimDate(v)
              }}
            >
              <SelectTrigger id="sim-date">
                <SelectValue placeholder="Pick trading day" />
              </SelectTrigger>
              <SelectContent>
                {weekDates.map((d) => (
                  <SelectItem key={d} value={d}>
                    {d}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          ) : (
            <Input
              id="sim-date"
              type="date"
              value={simDate}
              onChange={(e) => {
                simFormDirty.current = true
                setSimDate(e.target.value)
              }}
            />
          )}
          {/* Off: any recorded day. On: the picker holds only the last week, which rotates. */}
          <div className="mt-2 flex items-center gap-2">
            <Checkbox
              id="sim-week-mode"
              checked={simWeekMode}
              onCheckedChange={(v) => {
                simFormDirty.current = true
                setSimWeekMode(v === true)
              }}
            />
            <Label htmlFor="sim-week-mode">Rotate the last week</Label>
          </div>
          <div className="mt-2 flex items-center gap-2">
            <Checkbox
              id="sim-repeat"
              checked={simRepeat}
              onCheckedChange={(v) => {
                simFormDirty.current = true
                setSimRepeat(v === true)
              }}
            />
            <Label htmlFor="sim-repeat">Start again when it ends (positions do not settle)</Label>
          </div>
        </div>
        <div>
          <Label htmlFor="sim-speed">Speed (x)</Label>
          {/* Trade docs/DECISIONS.md D19: replay speed is 1x, 2x or 5x only. */}
          <Select
            value={simSpeed}
            onValueChange={(v) => {
              simFormDirty.current = true
              setSimSpeed(v)
            }}
          >
            <SelectTrigger id="sim-speed">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {['1', '2', '5'].map((s) => (
                <SelectItem key={s} value={s}>
                  {s}x
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <div>
          <Label>Eval mode</Label>
          <Select
            value={simEvalMode}
            onValueChange={(v) => {
              simFormDirty.current = true
              setSimEvalMode(v)
            }}
          >
            <SelectTrigger>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="continuous">continuous</SelectItem>
              <SelectItem value="stepped">stepped</SelectItem>
            </SelectContent>
          </Select>
        </div>
        <div className="flex items-end gap-2 flex-wrap">
          <Button variant="secondary" onClick={applyLastWeekPreset}>
            Last week (rotate)
          </Button>
          <Button variant="secondary" onClick={applyDemoPreset}>
            Latest day (2x)
          </Button>
          <Button onClick={saveSimulator} disabled={simSaving}>
            {simSaving ? 'Saving…' : 'Apply replay'}
          </Button>
          {simIsStepped ? (
            <Button variant="outline" onClick={() => stepSimulator(5)} disabled={simStepping}>
              {simStepping ? 'Stepping…' : 'Step +5 min'}
            </Button>
          ) : null}
        </div>
        <p className="text-text-2 text-xs md:col-span-4">
          Applying another replay day, or stopping the replay, closes open paper positions at their
          last price and cancels resting orders and GTTs.
        </p>
        {simError ? (
          <Alert variant="destructive" className="md:col-span-4">
            <AlertDescription>Simulator status unavailable: {simError}</AlertDescription>
          </Alert>
        ) : null}
        {!simError && simStatus?.mode === 'off' ? (
          <Alert className="md:col-span-4">
            <AlertDescription>
              Simulator stopped: no replay is running and there are no simulator quotes. Apply
              replay to start one.
            </AlertDescription>
          </Alert>
        ) : null}
        {!simError && simStatus?.mode !== 'off' && simStatus?.clock ? (
          <Alert className="md:col-span-4">
            <AlertDescription>
              SIM · {formatSimNow(simClock.sim_now as string | undefined)} · speed{' '}
              {String(simClock.speed ?? simSpeed)}x
              {simIsStepped
                ? ' · stepped (clock frozen until Step or watch tick)'
                : ' · continuous'}
              {simState}
              {simWeekMode && weekDates.length > 0
                ? ` · week rotation (${weekDates.join(' → ')})`
                : ''}
              {simStatus?.data_watermark
                ? ` · data through ${String(simStatus.data_watermark)}`
                : ''}
              {simStatus?.active_expiry ? ` · expiry ${String(simStatus.active_expiry)}` : ''}
            </AlertDescription>
          </Alert>
        ) : null}
      </CardContent>
    </Card>
  )
}
