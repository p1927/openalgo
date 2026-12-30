import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { SymbolData } from '@/lib/MarketDataManager'
import { FEED_QUIET_MS, useFeedQuiet } from './useFeedQuiet'

describe('useFeedQuiet', () => {
  afterEach(() => vi.useRealTimers())

  it('turns quiet on its own when no further price comes, and back on the next one', () => {
    vi.useFakeTimers()
    const at = (lastUpdate: number) =>
      new Map([['NSE:X', { symbol: 'X', exchange: 'NSE', data: {}, lastUpdate } as SymbolData]])
    const { result, rerender } = renderHook(({ data }) => useFeedQuiet(data), {
      initialProps: { data: new Map<string, SymbolData>() },
    })
    expect(result.current).toBe(true)
    rerender({ data: at(Date.now()) })
    expect(result.current).toBe(false)
    act(() => vi.advanceTimersByTime(FEED_QUIET_MS + 1))
    expect(result.current).toBe(true)
    rerender({ data: at(Date.now()) })
    expect(result.current).toBe(false)
  })
})
