import { describe, expect, it } from 'vitest'
import { filledNotice } from './terminal'

describe('the fill toast', () => {
  const fmt = (p: number) => p.toFixed(2)

  it('states the price it was told', () => {
    expect(filledNotice('BUY', 10, 250.5, fmt)).toBe('filled: BUY 10 @ 250.50')
  })

  it('shows no price rather than 0.00 when none was stated', () => {
    expect(filledNotice('SELL', 75, 0, fmt)).toBe('filled: SELL 75')
  })
})
