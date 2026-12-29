import { render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SimulatorReplayPanel } from './SimulatorReplayPanel'

const ok = (simulator: object) =>
  ({ ok: true, json: async () => ({ status: 'success', simulator }) }) as Response

describe('SimulatorReplayPanel', () => {
  afterEach(() => vi.restoreAllMocks())

  it('drops the last SIM line once a status poll fails', async () => {
    vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(ok({ mode: 'replay', clock: { sim_now: '2026-07-02T09:30:00' } }))
      .mockResolvedValue({ ok: false, status: 503, json: async () => ({}) } as Response)
    render(<SimulatorReplayPanel />)
    await screen.findByText(/SIM · 2026-07-02T09:30:00/)
    await screen.findByText(/Simulator status unavailable/, undefined, { timeout: 3000 })
    await waitFor(() => expect(screen.queryByText(/SIM · /)).toBeNull())
  })
})
