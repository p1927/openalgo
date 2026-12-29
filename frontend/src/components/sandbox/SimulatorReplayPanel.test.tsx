import { fireEvent, render, screen, waitFor } from '@testing-library/react'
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

describe('SimulatorReplayPanel past day', () => {
  afterEach(() => vi.restoreAllMocks())

  it('takes any day once the last-week rotation is switched off', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      ok({
        mode: 'replay',
        week_mode: true,
        week_dates: ['2026-09-30'],
        clock: { replay_date: '2026-09-30' },
      })
    )
    render(<SimulatorReplayPanel />)
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Rotate the last week' }))
    const day = screen.getByLabelText('Replay date')
    fireEvent.change(day, { target: { value: '2026-09-10' } })
    fireEvent.click(screen.getByRole('button', { name: 'Apply replay' }))
    await waitFor(() => {
      const post = fetchSpy.mock.calls.find(([url]) => String(url).endsWith('/simulator/config'))
      expect(JSON.parse(String(post?.[1]?.body))).toMatchObject({
        replay_date: '2026-09-10',
        week_mode: false,
        replay_loop: false,
      })
    })
  })
})

describe('SimulatorReplayPanel repeat box', () => {
  afterEach(() => vi.restoreAllMocks())

  it('shows whether the running replay repeats', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      ok({ mode: 'replay', clock: { replay_date: '2026-09-24', loop: true } })
    )
    render(<SimulatorReplayPanel />)
    await waitFor(() =>
      expect(screen.getByRole('checkbox', { name: /Start again when it ends/ })).toBeChecked()
    )
  })
})

describe('SimulatorReplayPanel clock state', () => {
  afterEach(() => vi.restoreAllMocks())

  const show = (simulator: object) => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(ok(simulator))
    render(<SimulatorReplayPanel />)
  }

  it('says the replay is paused', async () => {
    show({ mode: 'replay', clock: { sim_now: '2026-09-25T09:15:00', paused: true } })
    await screen.findByText(/SIM · 2026-09-25T09:15:00.*paused/)
  })

  it('says the replayed day is finished', async () => {
    show({ mode: 'replay', clock: { sim_now: '2026-09-25T15:30:00', completed: true } })
    await screen.findByText(/SIM · .*day finished/)
  })

  it('says the simulator is stopped instead of showing a clock', async () => {
    show({ mode: 'off', clock: { sim_now: '2026-09-25T09:15:16', paused: true } })
    await screen.findByText(/Simulator stopped/)
    expect(screen.queryByText(/SIM · /)).toBeNull()
  })
})

describe('SimulatorReplayPanel after a stop', () => {
  afterEach(() => vi.restoreAllMocks())

  it('keeps the last replayed day in the date box', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      ok({ mode: 'off', clock: {}, listing_window: { replay_date: '2026-09-24' } })
    )
    render(<SimulatorReplayPanel />)
    await waitFor(() => expect(screen.getByLabelText('Replay date')).toHaveValue('2026-09-24'))
  })
})

describe('SimulatorReplayPanel warning', () => {
  afterEach(() => vi.restoreAllMocks())

  it('says a day change closes paper positions', () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(ok({ mode: 'replay', clock: {} }))
    render(<SimulatorReplayPanel />)
    expect(screen.getByText(/closes open paper positions/)).toBeInTheDocument()
  })
})
