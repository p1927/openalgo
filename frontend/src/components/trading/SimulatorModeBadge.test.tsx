import { render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { formatSimNow } from '@/hooks/useSimulatorStatus'
import { useBrokerStore } from '@/stores/brokerStore'
import { SimulatorModeBadge } from './SimulatorModeBadge'

describe('the replay badge', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    useBrokerStore.setState({ capabilities: null })
  })

  it('offers replay settings while the simulator status is loading', () => {
    useBrokerStore.setState({ capabilities: { broker_name: 'stock_simulator' } as never })
    vi.spyOn(globalThis, 'fetch').mockImplementation(() => new Promise(() => {}))

    render(<SimulatorModeBadge />, { wrapper: MemoryRouter })

    expect(screen.getByRole('link', { name: 'Replay settings' })).toHaveAttribute(
      'href',
      '/sandbox'
    )
  })

  it('does not offer simulator controls for a real broker', () => {
    useBrokerStore.setState({ capabilities: { broker_name: 'zerodha' } as never })

    render(<SimulatorModeBadge />, { wrapper: MemoryRouter })

    expect(screen.queryByRole('link')).not.toBeInTheDocument()
  })

  it('names the day and time of an explicit replay, which are on the clock', async () => {
    useBrokerStore.setState({ capabilities: { broker_name: 'stock_simulator' } as never })
    const clock = { replay_date: '2026-06-30', sim_now: '2026-06-30T11:00:07.5+05:30' }
    vi.spyOn(globalThis, 'fetch').mockResolvedValue({
      ok: true,
      json: async () => ({ status: 'success', simulator: { mode: 'replay', clock } }),
    } as Response)
    render(<SimulatorModeBadge />, { wrapper: MemoryRouter })
    await waitFor(() => expect(screen.getByText(/2026-06-30 11:00/)).toBeInTheDocument())
    expect(screen.getByRole('link', { name: /REPLAY.*Replay settings/ })).toHaveAttribute(
      'href',
      '/sandbox'
    )
    expect(formatSimNow(clock.sim_now)).toBe('2026-06-30 11:00:07 IST')
  })
})
