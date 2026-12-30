import { describe, expect, it } from 'vitest'
import { startProblem } from './startProblem'

describe('startProblem', () => {
  it('does not call a lost or withheld leg rejected', () => {
    const text = startProblem([
      { ok: false, unknown: true, error: 'timeout' },
      { ok: false, error: 'Not sent: a long leg of this run is not confirmed filled' },
    ])
    expect(text).toContain('1 leg(s) got no reply and may be at the broker')
    expect(text).toContain('1 leg(s) were not sent')
    expect(text).not.toContain('rejected')
  })

  it('still names a rejection, and says nothing when every leg was accepted', () => {
    expect(startProblem([{ ok: false, error: 'margin' }])).toContain('1 leg(s) were rejected')
    expect(startProblem([{ ok: true }])).toBeNull()
  })
})
