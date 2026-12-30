import { describe, expect, it } from 'vitest'
import { legsShape, type StrategyLeg } from './strategyMath'

const leg = (o: Partial<StrategyLeg>) =>
  ({
    side: 'SELL',
    lots: 1,
    lotSize: 65,
    expiry: '05JAN27',
    strike: 24000,
    optionType: 'CE',
    active: true,
    ...o,
  }) as StrategyLeg

describe('legsShape (a plan max loss applies only to its own legs)', () => {
  const short = leg({})
  const hedge = leg({ side: 'BUY', strike: 24200 })

  it('changes when the hedge is removed, switched off or resized', () => {
    const planned = legsShape([short, hedge])
    expect(legsShape([short])).not.toBe(planned)
    expect(legsShape([short, { ...hedge, active: false }])).not.toBe(planned)
    expect(legsShape([short, { ...hedge, lots: 2 }])).not.toBe(planned)
  })

  it('ignores order and price', () => {
    expect(legsShape([hedge, { ...short, price: 99 }])).toBe(legsShape([short, hedge]))
  })
})
