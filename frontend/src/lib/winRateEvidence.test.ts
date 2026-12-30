import { describe, expect, it } from 'vitest'
import { winRateRange, winRateText } from './winRateEvidence'

describe('win rate evidence', () => {
  it('counts one day of trades as one observation', () => {
    const range = winRateRange(1, [
      '2026-12-01T10:00:00',
      '2026-12-01T11:00:00',
      '2026-12-01T12:00:00',
    ])
    expect(range?.days).toBe(1)
    expect(range && range.low).toBeLessThan(0.5)
    expect(winRateRange(0, [])).toBeNull()
  })

  it('leaves out what is unknown', () => {
    expect(winRateText(1, 0.21, 0.94, 0.75)).toBe(
      '1 day of trades, 95% range 21%–94%, breaks even at 75%'
    )
    expect(winRateText(undefined, null, null, null)).toBe('')
  })
})
