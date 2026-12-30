import { render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { PayoffCard } from './PayoffCard'

const replay = vi.hoisted(() => ({ simNow: undefined as string | undefined }))
vi.mock('@/hooks/useSimulatorStatus', () => ({ useReplaySimNow: () => replay.simNow }))

// The maths and the chart have their own tests: what matters here is the day they are asked for.
const computePayoff = vi.hoisted(() =>
  vi.fn((..._args: unknown[]): never => {
    throw new Error('stub')
  })
)
vi.mock('@/lib/strategyMath', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/strategyMath')>()),
  computePayoff,
}))

const SPEC = {
  spot: 24000,
  legs: [
    {
      symbol: 'NIFTY30JUN2624000CE',
      side: 'BUY',
      optionType: 'CE',
      strike: 24000,
      lots: 1,
      lotSize: 75,
      price: 100,
      expiryTs: Date.parse('2026-06-30T15:30:00+05:30') / 1000,
    },
  ],
}

describe('PayoffCard days to expiry', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-09-15T10:00:00+05:30'))
    replay.simNow = undefined
    computePayoff.mockClear()
  })
  afterEach(() => vi.useRealTimers())

  it("counts them from the machine's clock when nothing is replaying", () => {
    render(<PayoffCard spec={SPEC} />)
    expect(computePayoff.mock.calls[0][2]).toBe(0)
  })

  it('counts them from the replay clock under a replay', () => {
    replay.simNow = '2026-06-28T15:30:00+05:30'
    render(<PayoffCard spec={SPEC} />)
    expect(computePayoff.mock.calls[0][2]).toBe(2)
  })
})
