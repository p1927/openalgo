import { renderHook, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  replayTickMs,
  type SimulatorClock,
  useReadTime,
  useReplayRewinds,
  useSimulatorStatus,
} from './useSimulatorStatus'

const ok = (simulator: object) =>
  ({ ok: true, json: async () => ({ status: 'success', simulator }) }) as Response

describe('useSimulatorStatus', () => {
  afterEach(() => vi.restoreAllMocks())

  it('reports an error instead of keeping a stale status when a poll fails', async () => {
    const fetchMock = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(ok({ mode: 'live' }))
      .mockResolvedValue({ ok: false, status: 503, json: async () => ({}) } as Response)
    const { result } = renderHook(() => useSimulatorStatus({ pollMs: 20 }))
    await waitFor(() => expect(result.current.status?.mode).toBe('live'))
    await waitFor(() => expect(result.current.error).toMatch(/503/))
    expect(fetchMock).toHaveBeenCalled()
  })

  it('a non-success body is an error, and a later good poll clears it', async () => {
    vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce({
        ok: true,
        json: async () => ({ status: 'error', message: 'no replay' }),
      } as Response)
      .mockResolvedValue(ok({ mode: 'replay' }))
    const { result } = renderHook(() => useSimulatorStatus({ pollMs: 300 }))
    await waitFor(() => expect(result.current.error).toBe('no replay'))
    await waitFor(() => expect(result.current.error).toBeNull())
    expect(result.current.status?.mode).toBe('replay')
  })
})

describe('useReplayRewinds', () => {
  it('bumps on another day or a step back, not on the clock running on', () => {
    const at = (day: string, time: string) => ({
      replay_date: day,
      sim_now: `${day}T${time}+05:30`,
    })
    const { result, rerender } = renderHook(({ clock }) => useReplayRewinds(clock), {
      initialProps: { clock: at('2026-07-01', '10:30:00') as SimulatorClock | null },
    })
    const moveTo = (day: string, time: string) => {
      rerender({ clock: at(day, time) })
      return result.current
    }
    expect(result.current).toBe(0)
    expect(moveTo('2026-07-01', '10:40:00')).toBe(0)
    expect(moveTo('2026-07-01', '10:39:50')).toBe(0)
    expect(moveTo('2026-07-01', '10:00:00')).toBe(1)
    expect(moveTo('2026-06-26', '11:00:00')).toBe(2)
    rerender({ clock: null })
    expect(result.current).toBe(2)
  })
})

describe('useReadTime', () => {
  it("is the replay's time at the read, and holds while no read lands", () => {
    const first = new Date(2026, 11, 30, 17, 24)
    const { result, rerender } = renderHook(({ at, now }) => useReadTime(at, now), {
      initialProps: { at: first, now: undefined as string | undefined },
    })
    expect(result.current).toBe(first.toLocaleTimeString())
    rerender({ at: first, now: '2026-06-30T09:15:00+05:30' })
    expect(result.current).toBe('SIM 09:15:00')
    rerender({ at: first, now: '2026-06-30T09:20:00+05:30' })
    expect(result.current).toBe('SIM 09:15:00')
    rerender({ at: new Date(first.getTime() + 1000), now: '2026-06-30T09:20:00+05:30' })
    expect(result.current).toBe('SIM 09:20:00')
  })
})

describe('replayTickMs', () => {
  it('gives a replayed tick its own instant and leaves a live one to the caller', () => {
    expect(replayTickMs({ simulated: true, timestamp: 1751773500000 })).toBe(1751773500000)
    expect(replayTickMs({ simulated: false, timestamp: 1751773500000 })).toBeNull()
    expect(replayTickMs({ simulated: true, timestamp: '2026-07-06T09:15:00+05:30' })).toBeNull()
  })
})
