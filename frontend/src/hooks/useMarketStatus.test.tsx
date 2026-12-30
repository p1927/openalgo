import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook } from '@/test/test-utils'
import { useMarketStatus } from './useMarketStatus'

vi.mock('@/api/client', () => ({ fetchCSRFToken: async () => 'token' }))

const at = (ist: string) => new Date(`${ist}+05:30`).getTime()

/** The server answers with the IST day it is asked on: that day's session and that year's holidays. */
function serve() {
  return vi.fn(async (url: string) => {
    const day = new Date(Date.now() + 19_800_000).toISOString().slice(0, 10)
    const body = url.endsWith('/timings')
      ? {
          status: 'success',
          today: day,
          market_status: [
            { exchange: 'NSE', start_time: at(`${day}T09:15:00`), end_time: at(`${day}T15:30:00`) },
          ],
        }
      : {
          status: 'success',
          data: day.startsWith('2027')
            ? [
                {
                  date: '2027-01-26',
                  closed_exchanges: ['NSE'],
                  open_exchanges: [],
                },
              ]
            : [],
        }
    return new Response(JSON.stringify(body), { headers: { 'content-type': 'application/json' } })
  })
}

describe('useMarketStatus on a tab left open', () => {
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('reads the new day and the new year after midnight IST', async () => {
    vi.useFakeTimers()
    vi.setSystemTime(at('2026-12-31T15:00:00'))
    vi.stubGlobal('fetch', serve())
    const { result } = renderHook(() => useMarketStatus())
    await act(() => vi.advanceTimersByTimeAsync(10))
    expect(result.current.isMarketOpen('NSE')).toBe(true)

    // 1 January 10:00: the tab was never reloaded.
    vi.setSystemTime(at('2027-01-01T09:59:00'))
    await act(() => vi.advanceTimersByTimeAsync(60_000))
    expect(result.current.isMarketOpen('NSE')).toBe(true)

    vi.setSystemTime(at('2027-01-26T09:59:00'))
    await act(() => vi.advanceTimersByTimeAsync(60_000))
    expect(result.current.isMarketOpen('NSE')).toBe(false)
  })
})
