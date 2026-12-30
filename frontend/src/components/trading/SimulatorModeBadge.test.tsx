import { render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { formatSimNow } from '@/hooks/useSimulatorStatus'
import { useBrokerStore } from '@/stores/brokerStore'
import { SimulatorModeBadge } from './SimulatorModeBadge'

describe('the replay badge', () => {
  afterEach(() => vi.restoreAllMocks())

  it('names the day and time of an explicit replay, which are on the clock', async () => {
    useBrokerStore.setState({ capabilities: { broker_name: 'stock_simulator' } as never })
    const clock = { replay_date: '2026-06-30', sim_now: '2026-06-30T11:00:07.5+05:30' }
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({ status: 'success', simulator: { mode: 'replay', clock } }),
    } as Response)
    render(<SimulatorModeBadge />)
    await waitFor(() => expect(screen.getByText(/2026-06-30 11:00/)).toBeInTheDocument())
    expect(formatSimNow(clock.sim_now)).toBe('2026-06-30 11:00:07 IST')
  })
})
