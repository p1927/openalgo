import { describe, expect, it } from 'vitest'
import { orderStatusPill } from './strategyLook'

describe('orderStatusPill', () => {
  it('never draws a word it does not know as working or done', () => {
    for (const word of ['unknown', 'queued', 'pending approval', 'weird', '']) {
      expect(orderStatusPill(word)).toBe('status-unknown')
    }
    expect(orderStatusPill('complete')).toBe('status-done')
    expect(orderStatusPill('trigger_pending')).toBe('status-working')
    expect(orderStatusPill('expired')).toBe('status-off')
  })
})
