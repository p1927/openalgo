import { beforeEach, describe, expect, it, vi } from 'vitest'
import { renderHook, waitFor } from '@/test/test-utils'
import { useLivePrice } from './useLivePrice'

/**
 * The closed-position branch.
 *
 * `useLivePrice` freezes an item's REST values when its quantity is zero, so a
 * closed position's realized P&L percentage does not drift as the market moves.
 * `quantity` is optional on `PriceableItem`, and `item.quantity || 0` read the
 * same zero for "this position is closed" and "this is not a position at all",
 * which silently froze every watchlist row at its REST price.
 *
 * The gate is now on the field being present. These tests pin both readings,
 * because this hook also prices Positions and Holdings and nothing else covered
 * it.
 */
const marketData = new Map<
  string,
  { data: { ltp: number; simulated?: boolean; stale?: boolean }; lastUpdate: number }
>()
const market = { open: true }

vi.mock('./useMarketData', () => ({
  useMarketData: () => ({
    data: marketData,
    isConnected: true,
    isAuthenticated: true,
    isPaused: false,
    isFallbackMode: false,
    error: null,
  }),
}))

vi.mock('./useMarketStatus', () => ({
  useMarketStatus: () => ({
    isMarketOpen: () => market.open,
    isAnyMarketOpen: () => market.open,
  }),
}))

vi.mock('@/stores/authStore', () => ({
  useAuthStore: () => ({ apiKey: 'k' }),
}))

vi.mock('@/api/trading', () => ({
  tradingApi: {
    getMultiQuotes: vi.fn(async () => ({
      status: 'success',
      results: [{ symbol: 'RELIANCE', exchange: 'NSE', data: { ltp: 1300, prev_close: 1280 } }],
    })),
  },
}))

describe('useLivePrice closed-position gate', () => {
  beforeEach(() => {
    market.open = true
    marketData.clear()
    marketData.set('NSE:RELIANCE', { data: { ltp: 1350 }, lastUpdate: Date.now() })
  })

  it('takes live prices for an item that carries no quantity at all', async () => {
    // A watchlist row. Not a position, so it must never be frozen.
    const { result } = renderHook(() =>
      useLivePrice([{ symbol: 'RELIANCE', exchange: 'NSE' }], { enabled: true })
    )

    await waitFor(() => expect(result.current.data[0].ltp).toBe(1350))
  })

  it('keeps the REST values for a position that has been closed', async () => {
    // quantity is present and zero, which is what "closed" means here.
    const { result } = renderHook(() =>
      useLivePrice([{ symbol: 'RELIANCE', exchange: 'NSE', quantity: 0, ltp: 1000 }], {
        enabled: true,
      })
    )

    await waitFor(() => expect(result.current.data).toHaveLength(1))
    expect(result.current.data[0].ltp).toBe(1000)
  })

  it('takes replay ticks while the real market is closed, and only replay ticks', async () => {
    market.open = false
    const position = [{ symbol: 'RELIANCE', exchange: 'NSE', quantity: 5, ltp: 1000 }]
    const real = renderHook(() => useLivePrice(position, { useMultiQuotesFallback: false }))
    expect(real.result.current.data[0].ltp).toBe(1000)

    marketData.set('NSE:RELIANCE', { data: { ltp: 1350, simulated: true }, lastUpdate: Date.now() })
    const replay = renderHook(() => useLivePrice(position, { useMultiQuotesFallback: false }))
    expect(replay.result.current.data[0].ltp).toBe(1350)
    expect(replay.result.current.isLive).toBe(true)
    marketData.set('NSE:RELIANCE', { data: { ltp: 1350 }, lastUpdate: Date.now() })
    replay.rerender()
    expect(replay.result.current.isLive).toBe(false)
  })

  it('takes live prices for an open position', async () => {
    const { result } = renderHook(() =>
      useLivePrice([{ symbol: 'RELIANCE', exchange: 'NSE', quantity: 5, ltp: 1000 }], {
        enabled: true,
      })
    )

    await waitFor(() => expect(result.current.data[0].ltp).toBe(1350))
  })
})

describe('useLivePrice stale mark (replay)', () => {
  beforeEach(() => {
    market.open = true
    marketData.clear()
    marketData.set('NSE:RELIANCE', {
      data: { ltp: 1350, stale: true },
      lastUpdate: Date.now(),
    })
  })

  it('says the price is old, and still marks the position on it', async () => {
    const { result } = renderHook(() =>
      useLivePrice(
        [{ symbol: 'RELIANCE', exchange: 'NSE', quantity: 2, average_price: 1300, pnl: 0 }],
        { enabled: true }
      )
    )

    await waitFor(() => expect(result.current.data[0].stale).toBe(true))
    expect(result.current.data[0].pnl).toBe(100)
  })
})
